# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# The OpenJD release train (.github/workflows/release_train.yml): one polling run moves a release through
# openjd-rs -> openjd-model -> openjd-sessions -> {openjd-cli, deadline-cloud-worker-agent}.
#
# Every run reads the whole state from GitHub, PyPI and crates.io, so every step is idempotent and nothing is
# stored between runs. A person merges every PR.
#   edge     opens one bump PR per child, on a fresh release-train/bump-<hash> branch, once no parent is settling.
#   merged   dispatches the child's own Release: Bump after its bump PR is merged.
#   kickoff  in the 24 hours after the weekly epoch, dispatches Release: Bump of each repository with something
#            releasable (semantic-release --print-tag), unless a parent or its own bump is still in flight.
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

KICKOFF_WEEKDAY = 0  # Monday
KICKOFF_HOUR_UTC = 15
KICKOFF_TTL = timedelta(hours=24)
WAIT_FOR_RUN_S = 60.0
WAIT_POLL_S = 5.0
CLOSED_PAGES = 5  # closed PRs are read newest update first, at most this many pages of 100

BRANCH_PREFIX = "release-train/bump-"
BUMP_WORKFLOW = "release_bump.yml"
PUBLISH_WORKFLOW = "release_publish.yml"
SELF_WORKFLOW = "release_train.yml"
KICKOFF_TITLE = "Release train kickoff"
TOKEN = "CI_TOKEN"
TOKEN_AWS_DEADLINE = "CI_TOKEN_AWS_DEADLINE"
CRATES = ("openjd-expr", "openjd-model", "openjd-sessions")
CARGO_TOML = "rust-bindings/Cargo.toml"
PYPROJECT = "pyproject.toml"
RUST_FILES = (CARGO_TOML, "Cargo.lock", "THIRD-PARTY-LICENSES.txt")
CARGO_ABOUT = "0.9.3"
ORDER = ("rs", "model", "sessions", "cli", "wa")
RELEASE_PR = re.compile(r"chore\(release\): (\d+\.\d+\.\d+)")
VERSION_TAG = re.compile(r"\d+\.\d+\.\d+")
PRINT_TAG = re.compile(r"v?\d{1,9}\.\d{1,9}\.\d{1,9}(?:-[0-9A-Za-z.-]{1,60})?")
# The Release: Bump step that runs `semantic-release --strict version` (in the shared reusable bump workflow), and
# what that command prints when it exits 2 because nothing is releasable.
VERSION_STEP = "NextSemver"
NO_RELEASE = re.compile(r"No release will be made, \S+ has already been released!")
ANSI = re.compile(r"\x1b\[[0-9;]*m")
Json = dict[str, Any]

# -- config -----------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Repo:
    key: str
    owner: str
    name: str
    branch: str
    package: str
    parents: tuple[str, ...]
    token_env: str

    @property
    def full(self) -> str:
        return f"{self.owner}/{self.name}"


@dataclass(frozen=True)
class Config:
    repos: dict[str, Repo]
    prereleases: bool = False  # whether a GitHub prerelease counts as a release
    pypi: bool = True  # whether a Python parent must be on PyPI before a child bumps to it


OJD, AWSD, ML = "OpenJobDescription", "aws-deadline", "mainline"
# key: upstream owner, name, branch, package, parents
UPSTREAM: dict[str, tuple[str, str, str, str, str]] = {
    "rs": (OJD, "openjd-rs", "main", "openjd-rs", ""),
    "model": (OJD, "openjd-model-for-python", ML, "openjd-model", "rs"),
    "sessions": (OJD, "openjd-sessions-for-python", ML, "openjd-sessions", "model"),
    "cli": (OJD, "openjd-cli", ML, "openjd-cli", "sessions,model"),
    "wa": (AWSD, "deadline-cloud-worker-agent", ML, "deadline-cloud-worker-agent", "sessions"),
}
CONFIG_KEYS = {"owners", "branches", "prereleases", "pypi"}
OWNER_NAME = re.compile(r"[A-Za-z0-9._-]+")
BRANCH_NAME = re.compile(r"[A-Za-z0-9._/-]+")


def config(text: str = "") -> Config:
    """The train's repositories with upstream defaults, changed by the JSON object `text` (the RELEASE_TRAIN_CONFIG
    variable): {"owners": {upstream owner: owner}, "branches": {repository name: branch}, "prereleases": bool,
    "pypi": bool}. Every key is optional. Anything else is a ValueError: an unknown key, an
    owner or branch that is not a plain name, a flag that is not a JSON boolean."""
    doc: Any = json.loads(text) if text.strip() else {}
    if not isinstance(doc, dict):
        raise ValueError("RELEASE_TRAIN_CONFIG must be a JSON object")
    if set(doc) - CONFIG_KEYS:
        raise ValueError(f"RELEASE_TRAIN_CONFIG takes an object with keys {sorted(CONFIG_KEYS)}")
    owners: dict[str, str] = _names(doc, "owners", {OJD, AWSD}, OWNER_NAME)
    branches: dict[str, str] = _names(
        doc, "branches", {u[1] for u in UPSTREAM.values()}, BRANCH_NAME
    )
    repos: dict[str, Repo] = {}
    for key, (owner, name, branch, package, parents) in UPSTREAM.items():
        token: str = TOKEN_AWS_DEADLINE if owner == AWSD else TOKEN
        up: tuple[str, ...] = tuple(filter(None, parents.split(",")))
        branch = branches.get(name, branch)
        repos[key] = Repo(key, owners.get(owner, owner), name, branch, package, up, token)
    flags: tuple[bool, bool] = (_flag(doc, "prereleases", False), _flag(doc, "pypi", True))
    return Config(repos, *flags)


def _names(doc: Json, field: str, keys: set[str], name: re.Pattern[str]) -> dict[str, str]:
    """`doc[field]`: an object from some of `keys` to names matching `name`, never holding `..`."""
    value: Any = doc.get(field, {})
    if not isinstance(value, dict):
        raise ValueError(f"RELEASE_TRAIN_CONFIG {field} must be an object")
    for k, v in value.items():
        if k not in keys:
            raise ValueError(
                f"RELEASE_TRAIN_CONFIG {field} has unknown key {k!r}; known: {sorted(keys)}"
            )
        if not isinstance(v, str) or not name.fullmatch(v) or ".." in v:
            raise ValueError(
                f"RELEASE_TRAIN_CONFIG {field}.{k} must match {name.pattern} without '..'"
            )
    return value


def _flag(doc: Json, field: str, default: bool) -> bool:
    value: Any = doc.get(field, default)
    if not isinstance(value, bool):
        raise ValueError(f"RELEASE_TRAIN_CONFIG {field} must be true or false")
    return value


def parse_time(text: Any) -> datetime:
    return datetime.fromisoformat(str(text).replace("Z", "+00:00")).astimezone(UTC)


def _iso(t: datetime) -> str:
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


# -- HTTP: GitHub, crates.io, PyPI ------------------------------------------------------------------------------


class ApiError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None  # fetch() follows a redirect itself, so a token never goes to another host


_OPEN: Callable[..., Any] = urllib.request.build_opener(_NoRedirect()).open
Api = Callable[..., Any]  # (method, path, body=None) -> the JSON answer, or the text of a job log


def fetch(
    method: str,
    url: str,
    headers: dict[str, str] | None = None,
    body: Any = None,
    opener: Callable[..., Any] = _OPEN,
    hops: int = 3,
) -> str:
    """One HTTPS request; the answer as text. A GET is retried 3 times on a 5xx, 429 or connection error, and
    follows a redirect without the headers when it leaves the host (a job log is served from a signed storage
    URL). A write is sent once: one answered with an error may still have landed, and a second dispatch would
    start a second Release: Bump."""
    sent: dict[str, str] = {"User-Agent": "openjd-release-train", **(headers or {})}
    data: bytes | None = json.dumps(body).encode() if body is not None else None
    shown: str = f"{method} {urllib.parse.urlsplit(url).path}"
    attempts: int = 3 if method == "GET" else 1
    for attempt in range(1, attempts + 1):
        try:
            req = urllib.request.Request(url, data=data, method=method, headers=sent)
            with opener(req, timeout=30) as resp:
                return str(resp.read().decode("utf-8", "replace"))
        except urllib.error.HTTPError as e:
            to: str | None = e.headers.get("Location") if e.headers else None
            if method == "GET" and e.code in (301, 302, 303, 307, 308) and to and hops > 0:
                nxt: str = urllib.parse.urljoin(url, to)
                same: bool = urllib.parse.urlsplit(nxt).netloc == urllib.parse.urlsplit(url).netloc
                return fetch("GET", nxt, headers if same else {}, None, opener, hops - 1)
            if (e.code < 500 and e.code != 429) or attempt == attempts:
                raise ApiError(e.code, f"{shown}: HTTP {e.code}") from None
        except (urllib.error.URLError, OSError) as e:
            if attempt == attempts:
                raise ApiError(0, f"{shown}: {type(e).__name__}") from None
        time.sleep(2.0 * attempt)
    raise AssertionError("unreachable")


def github(token: str, opener: Callable[..., Any] = _OPEN) -> Api:
    """The GitHub REST API with one token."""
    auth: dict[str, str] = {
        "Authorization": f"Bearer {token}",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    auth["Accept"] = "application/vnd.github+json"

    def call(method: str, path: str, body: Any = None) -> Any:
        text: str = fetch(method, f"https://api.github.com{path}", auth, body, opener)
        return text if path.endswith("/logs") else json.loads(text) if text.strip() else None

    return call


class Registry:
    """crates.io and PyPI, read anonymously."""

    def newest_crate(self, crate: str) -> tuple[str, datetime]:
        url: str = f"https://crates.io/api/v1/crates/{crate}"
        doc: Json = json.loads(fetch("GET", url, {"Accept": "application/json"}))
        version: str = str(doc["crate"]["max_stable_version"])
        made: list[str] = [
            v["created_at"] for v in doc.get("versions") or [] if v.get("num") == version
        ]
        return version, parse_time(made[0]) if made else datetime.now(UTC)

    def pypi_upload(self, package: str, version: str) -> datetime | None:
        """The earliest upload time of `package` `version` on PyPI, None while PyPI does not serve it."""
        try:
            url: str = f"https://pypi.org/pypi/{package}/{version}/json"
            doc: Json = json.loads(fetch("GET", url, {"Accept": "application/json"}))
        except ApiError as e:
            if e.status == 404:
                return None
            raise
        return min(
            (parse_time(u["upload_time_iso_8601"]) for u in doc.get("urls") or []), default=None
        )


# -- pins: located by requirement name, rewritten on their own line -------------------------------------------

_CLAUSE = re.compile(r"(===|==|~=|!=|<=|>=|<|>)(\s*)([^\s,;]+)")
_REQUIREMENT = re.compile(
    r"\s*([A-Za-z0-9][A-Za-z0-9._-]*)\s*(?:\[[^\]]*\])?\s*([^;]*?)\s*(?:;.*)?"
)


def _norm(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def ver(text: str) -> tuple[int, ...]:
    """A release version X.Y.Z (or X.Y, X) as a comparable tuple."""
    parts: list[int] = [int(p) for p in text.strip().split(".")]
    return tuple(parts + [0] * (3 - len(parts)))


def find_python(text: str, name: str) -> tuple[str, str] | None:
    """`name`'s requirement in pyproject.toml's [project] dependencies: (the requirement, its version spec)."""
    for req in tomllib.loads(text).get("project", {}).get("dependencies", []):
        match = _REQUIREMENT.fullmatch(req)
        if match and _norm(match.group(1)) == _norm(name):
            return req, match.group(2)
    return None


def set_python(text: str, name: str, spec: str) -> str:
    """`text` with `name`'s version spec replaced on the one line holding its requirement; nothing else changes."""
    req: str = (find_python(text, name) or ("", ""))[0]
    match = _REQUIREMENT.fullmatch(req)
    lines: list[str] = text.splitlines(keepends=True)
    hits: list[int] = [
        i
        for i, line in enumerate(lines)
        if not line.lstrip().startswith("#") and (f'"{req}"' in line or f"'{req}'" in line)
    ]
    if not req or match is None or len(hits) != 1:
        raise RuntimeError(f"cannot find the one line of the {name} requirement in {PYPROJECT}")
    lines[hits[0]] = lines[hits[0]].replace(
        req, req[: match.start(2)] + spec + req[match.end(2) :], 1
    )
    return "".join(lines)


def find_cargo(text: str, crate: str) -> str | None:
    """A `crate = "x.y.z"` requirement in Cargo.toml's [dependencies] (caret semantics)."""
    dep: Any = tomllib.loads(text).get("dependencies", {}).get(crate)
    return dep if isinstance(dep, str) else None


def set_cargo(text: str, crate: str, version: str) -> str:
    line = re.compile(r"^(" + re.escape(crate) + r'[ \t]*=[ \t]*")[^"]*(")', re.MULTILINE)
    if find_cargo(text, crate) is None or len(line.findall(text)) != 1:
        raise RuntimeError(f"{crate} is not one plain dependency line in {CARGO_TOML}")
    return line.sub(lambda m: m.group(1) + version + m.group(2), text)


def _clause(spec: str, op: str, new: str | None = None) -> str:
    """The version of `spec`'s `op` clause, or with `new`: `spec` with only that version replaced."""
    for c in _CLAUSE.finditer(spec):
        if c.group(1) == op:
            return c.group(3) if new is None else spec[: c.start(3)] + new + spec[c.end(3) :]
    raise ValueError(f"{spec!r} has no {op} clause")


def model_pins(current: dict[str, str], newest: dict[str, str]) -> dict[str, str]:
    """The bindings' crate requirements: each moves to the newest crates.io release, a patch included."""
    return {
        c: newest[c] if c in newest and ver(newest[c]) > ver(s) else s for c, s in current.items()
    }


def sessions_pin(spec: str, newest: str) -> str:
    """`>= A.B,< A.B+1`: on a newer openjd-model minor, both bounds move to it."""
    n: tuple[int, ...] = ver(newest)
    if n[:2] <= ver(_clause(spec, ">="))[:2]:
        return spec
    return _clause(_clause(spec, ">=", f"{n[0]}.{n[1]}"), "<", f"{n[0]}.{n[1] + 1}")


def cli_pin(spec: str, newest: str) -> str:
    """Only the upper bound moves, to `< newest.minor + 1`, once it excludes the newest release."""
    n: tuple[int, ...] = ver(newest)
    return spec if n < ver(_clause(spec, "<")) else _clause(spec, "<", f"{n[0]}.{n[1] + 1}")


def wa_pins(
    sessions_spec: str, model_spec: str, newest_sessions: str, model_at_tag: str
) -> tuple[str, str]:
    """`openjd-sessions == X.Y.Z` on any newer sessions release; the openjd-model range is the one sessions X.Y.Z
    itself requires (kept as written when the two ranges are equal)."""
    newer: bool = ver(newest_sessions) > ver(_clause(sessions_spec, "=="))
    same: bool = _clauses(model_spec) == _clauses(model_at_tag)
    sessions: str = _clause(sessions_spec, "==", newest_sessions) if newer else sessions_spec
    return sessions, model_spec if same else model_at_tag


def _clauses(spec: str) -> set[str]:
    return {re.sub(r"\s", "", c) for c in spec.split(",")}


def branch_name(targets: dict[str, str]) -> str:
    text: str = "\n".join(sorted(f"{name}={req}" for name, req in targets.items()))
    return BRANCH_PREFIX + hashlib.sha256(text.encode()).hexdigest()[:8]


# -- poll helpers -----------------------------------------------------------------------------------------------


def epoch(runs: list[Json], now: datetime, kickoff_now: bool) -> datetime:
    """E: the latest weekly kickoff time, or the start of a later (non-dry) kickoff run; this run's own start when
    it is a kickoff run."""
    slot: datetime = (now - timedelta(days=(now.weekday() - KICKOFF_WEEKDAY) % 7)).replace(
        hour=KICKOFF_HOUR_UTC, minute=0, second=0, microsecond=0
    )
    if slot > now:
        slot -= timedelta(days=7)
    starts: list[datetime] = [
        parse_time(r["run_started_at"]) for r in runs if r.get("display_title") == KICKOFF_TITLE
    ]
    return max([slot, *[s for s in starts if s <= now], *([now] if kickoff_now else [])])


def releasable(
    code: int, out: str, err: str, exists: Callable[[str], bool], on_branch: Callable[[str], bool]
) -> bool:
    """`semantic-release version --print-tag`'s answer: releasable when the printed tag does not exist yet. A tag
    that exists off this branch fails closed (releasing would reuse it, skipping could hide HEAD's changes).
    """
    if code != 0:
        lines: list[str] = err.strip().splitlines()
        raise RuntimeError(
            f"semantic-release exited {code}: {lines[-1][:300] if lines else 'no output'}"
        )
    printed: list[str] = [line.strip() for line in out.splitlines() if line.strip()]
    tag: str = printed[-1] if printed else ""
    if not PRINT_TAG.fullmatch(tag):
        raise RuntimeError(f"semantic-release printed no release tag ({tag[:80]!r})")
    if exists(tag) and not on_branch(tag):
        raise RuntimeError(
            f"tag {tag} exists but is not on the release branch; resolve the tag by hand"
        )
    return not exists(tag)


# -- tools run on a repository's code ---------------------------------------------------------------------------


def _run(
    args: list[str], cwd: Path | None = None, check: bool = True
) -> subprocess.CompletedProcess[str]:
    # Tools run on the repositories' own code without any token or webhook.
    env: dict[str, str] = {
        k: v for k, v in os.environ.items() if not re.search("TOKEN|WEBHOOK|^GIT_", k)
    }
    env["GIT_TERMINAL_PROMPT"] = "0"
    proc = subprocess.run(
        args, cwd=cwd, env=env, capture_output=True, text=True, check=False, timeout=900
    )
    if check and proc.returncode != 0:
        tail: list[str] = proc.stderr.strip().splitlines()
        raise RuntimeError(
            f"{Path(args[0]).name} {args[1]} failed: {tail[-1][:300] if tail else proc.returncode}"
        )
    return proc


def _clone(repo: Repo, into: Path, full_history: bool) -> Path:
    depth: list[str] = ["--filter=blob:none"] if full_history else ["--depth", "1"]
    url: str = f"https://github.com/{repo.full}.git"
    _run(["git", "clone", "--quiet", *depth, "--branch", repo.branch, url, str(into)])
    return into


def check_release(repo: Repo) -> bool:
    """Whether the default branch holds a release by the repository's own semantic-release."""
    with tempfile.TemporaryDirectory(prefix="release-train-") as tmp:
        work: Path = _clone(repo, Path(tmp) / "repo", full_history=True)
        venv: Path = Path(tmp) / "venv"
        _run([sys.executable, "-m", "venv", str(venv)])
        pip, release = str(venv / "bin" / "pip"), str(venv / "bin" / "semantic-release")
        _run([pip, "install", "--quiet", "-r", str(work / "requirements-release.txt")])
        proc = _run([release, "version", "--print-tag"], work, check=False)

        def git(*args: str) -> bool:
            return _run(["git", *args], work, check=False).returncode == 0

        return releasable(
            proc.returncode,
            proc.stdout,
            proc.stderr,
            lambda t: git("rev-parse", "--quiet", "--verify", f"refs/tags/{t}^{{commit}}"),
            lambda t: git("merge-base", "--is-ancestor", f"refs/tags/{t}", "HEAD"),
        )


def rust_bump(repo: Repo, crates: dict[str, str]) -> dict[str, str]:
    """The bindings' Cargo.toml, Cargo.lock and THIRD-PARTY-LICENSES.txt with `crates` (name -> version) moved:
    each requirement set, `cargo update -p` per crate, then the license file regenerated."""
    with tempfile.TemporaryDirectory(prefix="release-train-") as tmp:
        work: Path = _clone(repo, Path(tmp) / "repo", full_history=False)
        text: str = (work / CARGO_TOML).read_text(encoding="utf-8")
        for crate, version in crates.items():
            text = set_cargo(text, crate, version)
        (work / CARGO_TOML).write_text(text, encoding="utf-8")
        for crate in crates:
            _run(["cargo", "update", "--quiet", "-p", crate], work)
        if shutil.which("cargo-about") is None:
            # The cargo-about binary needs the cli feature.
            _run(
                [
                    "cargo",
                    "install",
                    "--quiet",
                    "cargo-about",
                    "--version",
                    CARGO_ABOUT,
                    "--locked",
                    "--features",
                    "cli",
                ]
            )
        _run(["bash", "scripts/check_third_party_licenses.sh", "--update"], work)
        return {rel: (work / rel).read_text(encoding="utf-8") for rel in RUST_FILES}


# -- the train --------------------------------------------------------------------------------------------------


@dataclass
class State:
    """What one repository looks like this run (fetched once; updated by this run's own actions)."""

    releases: list[Json]
    open_prs: list[Json]
    closed_prs: list[Json]
    bump_runs: list[Json]
    publish_runs: list[Json]
    busy: bool = False  # this run dispatched Release: Bump or opened a train PR


def _now() -> datetime:
    return datetime.now(UTC)


@dataclass
class Train:
    cfg: Config
    api: Callable[[str], Api]  # the GitHub API with the token in this environment variable
    registry: Registry
    dry: bool = False
    own_repo: str = ""  # this workflow's repository and run
    run_id: int = 0
    kickoff_now: bool = False
    now: Callable[[], datetime] = _now
    sleep: Callable[[float], None] = time.sleep
    check: Callable[[Repo], bool] = check_release
    bump_rust: Callable[[Repo, dict[str, str]], dict[str, str]] = rust_bump
    T: datetime = field(default_factory=_now)
    E: datetime = field(default_factory=_now)
    log: list[str] = field(default_factory=list)
    _st: dict[str, State] = field(default_factory=dict)
    _targets: dict[str, dict[str, str] | None] = field(default_factory=dict)
    _user: dict[str, Json] = field(default_factory=dict)
    _noop: dict[tuple[str, int], bool] = field(default_factory=dict)

    # -- reads --

    def repo(self, key: str) -> Repo:
        return self.cfg.repos[key]

    def get(self, key: str, path: str) -> Any:
        return self.api(self.repo(key).token_env)("GET", f"/repos/{self.repo(key).full}{path}")

    def say(self, text: str) -> None:
        self.log.append(text)
        print(text)

    def st(self, key: str) -> State:
        if key not in self._st:

            def runs(wf: str) -> list[Json]:
                path: str = f"/actions/workflows/{wf}/runs?per_page=30"
                return [] if key == "rs" else list(self.get(key, path)["workflow_runs"])

            self._st[key] = State(
                [x for x in self.get(key, "/releases?per_page=50") if self._admitted(x)],
                list(self.get(key, "/pulls?state=open&per_page=100")),
                self._closed_prs(key),
                runs(BUMP_WORKFLOW),
                runs(PUBLISH_WORKFLOW),
            )
        return self._st[key]

    def _closed_prs(self, key: str) -> list[Json]:
        """Closed PRs, newest update first, until the page is older than the newest merged train PR
        seen (a train PR merged later was updated later, so it cannot be further down)."""
        out: list[Json] = []
        query: str = "state=closed&sort=updated&direction=desc&per_page=100"
        for page in range(1, CLOSED_PAGES + 1):
            prs: list[Json] = self.get(key, f"/pulls?{query}&page={page}")
            out += prs
            merged: list[datetime] = [parse_time(p["merged_at"]) for p in out if _merged_train(p)]
            if len(prs) < 100:
                break
            last: datetime = parse_time(prs[-1].get("updated_at") or prs[-1]["created_at"])
            if merged and last < max(merged):
                break
        return out

    def _admitted(self, rel: Json) -> bool:
        return (
            not rel.get("draft")
            and bool(rel.get("published_at"))
            and (self.cfg.prereleases or not rel.get("prerelease"))
        )

    def _own_pr(self, key: str, pr: Json) -> bool:
        return (
            str(((pr.get("head") or {}).get("repo") or {}).get("full_name", "")).lower()
            == self.repo(key).full.lower()
        )

    def train_prs(self, key: str, state: str) -> list[Json]:
        prs: list[Json] = self.st(key).open_prs if state == "open" else self.st(key).closed_prs
        return [p for p in prs if _train_ref(p) and self._own_pr(key, p)]

    def open_train_pr(self, key: str) -> Json | None:
        return max(self.train_prs(key, "open"), key=lambda p: int(p["number"]), default=None)

    def is_release_pr(self, key: str, pr: Json) -> bool:
        if key == "rs":
            return str(pr["head"]["ref"]).startswith("release-plz-")
        return bool(RELEASE_PR.fullmatch(str(pr["title"]))) and self._own_pr(key, pr)

    def release_pr_open(self, key: str) -> bool:
        return any(self.is_release_pr(key, p) for p in self.st(key).open_prs)

    def newest_merged_train_pr(self, key: str) -> Json | None:
        merged: list[Json] = [p for p in self.train_prs(key, "closed") if p.get("merged_at")]
        return max(merged, key=lambda p: parse_time(p["merged_at"]), default=None)

    def newest(self, key: str) -> tuple[str, datetime] | None:
        """A parent's newest release (version, release time): crates.io for openjd-rs, else as GitHub shows it."""
        if key == "rs":
            return max((self.registry.newest_crate(c) for c in CRATES), key=lambda x: x[1])
        found: list[tuple[tuple[int, ...], str, datetime]] = [
            (ver(r["tag_name"]), str(r["tag_name"]), parse_time(r["published_at"]))
            for r in self.st(key).releases
            if VERSION_TAG.fullmatch(str(r["tag_name"]))
        ]
        return max(found)[1:] if found else None

    def content(self, key: str, path: str, ref: str) -> str:
        doc: Json = self.get(key, f"/contents/{path}?ref={urllib.parse.quote(ref, safe='')}")
        return base64.b64decode(str(doc["content"])).decode("utf-8")

    def pins(self, key: str, ref: str) -> dict[str, str]:
        """Every openjd pin of `key` at `ref`, by requirement name."""
        if key == "model":
            text: str = self.content(key, CARGO_TOML, ref)
            found: dict[str, str | None] = {c: find_cargo(text, c) for c in CRATES}
        else:
            text = self.content(key, PYPROJECT, ref)
            names: list[str] = (
                ["openjd-sessions", "openjd-model"] if key in ("cli", "wa") else ["openjd-model"]
            )
            found = {n: (find_python(text, n) or (None, None))[1] for n in names}
        if missing := [n for n, spec in found.items() if spec is None]:
            raise RuntimeError(f"{self.repo(key).name} pins no {', '.join(missing)}")
        return {n: str(spec) for n, spec in found.items()}

    def wanted(self, key: str, current: dict[str, str]) -> dict[str, str]:
        if key == "model":
            return model_pins(current, {c: self.registry.newest_crate(c)[0] for c in CRATES})
        out: dict[str, str] = dict(current)
        sessions: tuple[str, datetime] | None = (
            self.newest("sessions") if key != "sessions" else None
        )
        model: tuple[str, datetime] | None = self.newest("model")
        if key == "sessions" and model:
            out["openjd-model"] = sessions_pin(current["openjd-model"], model[0])
        elif key == "cli":
            if sessions:
                out["openjd-sessions"] = cli_pin(current["openjd-sessions"], sessions[0])
            if model:
                out["openjd-model"] = cli_pin(current["openjd-model"], model[0])
        elif key == "wa" and sessions:
            at_tag: tuple[str, str] | None = find_python(
                self.content("sessions", PYPROJECT, sessions[0]), "openjd-model"
            )
            if at_tag is None:
                raise RuntimeError(f"openjd-sessions {sessions[0]} pins no openjd-model")
            out["openjd-sessions"], out["openjd-model"] = wa_pins(
                current["openjd-sessions"], current["openjd-model"], sessions[0], at_tag[1]
            )
        return out

    def targets(self, key: str) -> dict[str, str] | None:
        """The child's full openjd pin set the train wants, or None when its default branch already has it."""
        if key not in self._targets:
            current: dict[str, str] = self.pins(key, self.repo(key).branch)
            want: dict[str, str] = self.wanted(key, current)
            self._targets[key] = want if want != current else None
        return self._targets[key]

    def released_after(self, key: str, pr: Json) -> bool:
        for rel in self.st(key).releases:
            if parse_time(rel["published_at"]) >= parse_time(pr["merged_at"]):
                cmp: Json = self.get(key, f"/compare/{pr['merge_commit_sha']}...{rel['tag_name']}")
                if cmp.get("status") in ("ahead", "identical"):
                    return True
        return False

    def noop_bump(self, key: str, run: Json) -> bool:
        """Whether a completed Release: Bump run released nothing: it succeeded without opening a release PR, or
        `semantic-release --strict version` failed it with "No release will be made" (exit 2). Any other end, or
        a log that cannot be read, is not a no-op."""
        cache: tuple[str, int] = (key, int(run["id"]))
        if cache not in self._noop:
            st: State = self.st(key)
            if run.get("conclusion") == "success":
                self._noop[cache] = not any(
                    self.is_release_pr(key, p)
                    and parse_time(p["created_at"]) >= parse_time(run["created_at"])
                    for p in st.open_prs + st.closed_prs
                )
            else:
                self._noop[cache] = run.get("conclusion") == "failure" and self._no_release(
                    key, int(run["id"])
                )
        return self._noop[cache]

    def _no_release(self, key: str, run_id: int) -> bool:
        try:
            jobs: list[Json] = self.get(
                key, f"/actions/runs/{run_id}/jobs?filter=latest&per_page=100"
            )["jobs"]
            failed: list[Json] = [
                j for j in jobs if j.get("conclusion") not in ("success", "skipped")
            ]
            for job in failed:
                steps: list[Any] = [
                    s.get("name")
                    for s in job.get("steps") or []
                    if s.get("conclusion") == "failure"
                ]
                if len(steps) != 1 or steps[0] != VERSION_STEP:
                    return False
                if not NO_RELEASE.search(
                    ANSI.sub("", str(self.get(key, f"/actions/jobs/{job['id']}/logs")))
                ):
                    return False
            return bool(failed)
        except ApiError as e:
            self.say(f"{key}: cannot read Release: Bump run {run_id} ({e}); treated as not a no-op")
            return False

    def settling(self, key: str) -> bool:
        if key == "rs":
            return False  # crates are read from crates.io; its always-open release-plz PR holds nothing
        st: State = self.st(key)
        if st.busy or self.release_pr_open(key) or self.open_train_pr(key):
            return True
        if any(r.get("status") != "completed" for r in st.bump_runs + st.publish_runs):
            return True
        if self.repo(key).parents and self.targets(key) is not None:
            return True
        if (m := self.newest_merged_train_pr(key)) is None:
            return False
        return not self.released_after(key, m) and not self.noop_bump_after(key, m)

    def noop_bump_after(self, key: str, merged: Json) -> bool:
        """A completed Release: Bump run after `merged` was merged released nothing (see noop_bump)."""
        return any(
            parse_time(r["created_at"]) > parse_time(merged["merged_at"])
            and r.get("status") == "completed"
            and self.noop_bump(key, r)
            for r in self.st(key).bump_runs
        )

    def ancestors(self, key: str) -> set[str]:
        return {a for p in self.repo(key).parents for a in {p} | self.ancestors(p)}

    def user(self, key: str) -> Json:
        """The token's user (read once per token)."""
        token: str = self.repo(key).token_env
        if token not in self._user:
            self._user[token] = dict(self.api(token)("GET", "/user"))
        return self._user[token]

    def human_touched(self, key: str, pr: Json) -> bool:
        login: str = self.user(key)["login"]
        commits: list[Json] = self.get(key, f"/pulls/{pr['number']}/commits?per_page=100")
        return any(str((c.get("author") or {}).get("login", "")) != login for c in commits)

    # -- writes --

    def write(self, key: str, what: str, method: str, path: str, body: Any = None) -> Any:
        if self.dry:
            return self.say(f"{key}: dry run, would {what}")
        self.say(f"{key}: {what}")
        r: Repo = self.repo(key)
        return self.api(r.token_env)(method, f"/repos/{r.full}{path}", body)

    def close(self, key: str, pr: Json, why: str) -> None:
        n: int = int(pr["number"])
        comment: Json = {"body": f"Closed by the release train: {why}."}
        self.write(key, f"comment on #{n}: {why}", "POST", f"/issues/{n}/comments", comment)
        self.write(key, f"close #{n}", "PATCH", f"/pulls/{n}", {"state": "closed"})
        self.delete_branch(key, str(pr["head"]["ref"]))

    def delete_branch(self, key: str, branch: str) -> None:
        try:
            self.write(key, f"delete branch {branch}", "DELETE", f"/git/refs/heads/{branch}")
        except ApiError as e:
            if e.status not in (404, 422):  # already gone
                raise

    def branch_exists(self, key: str, branch: str) -> bool:
        try:
            self.get(key, f"/git/ref/heads/{branch}")
        except ApiError as e:
            if e.status == 404:
                return False
            raise
        return True

    def title(self, key: str, tgt: dict[str, str], changed: list[str]) -> str:
        if key == "model":
            return f"chore(deps): bump openjd-rs crates ({', '.join(f'{c} {tgt[c]}' for c in changed)})"
        if key == "sessions":
            return f"feat!: Require openjd-model {_clause(tgt['openjd-model'], '>=')}"
        if key == "cli":
            caps: list[str] = [f"{n} < {_clause(tgt[n], '<')}" for n in tgt if n in changed]
            return f"chore(deps): allow {' and '.join(caps)}"
        sessions, model = _clause(tgt["openjd-sessions"], "=="), _clause(tgt["openjd-model"], ">=")
        return f"chore(deps): bump openjd-sessions to {sessions} and openjd-model to {model}"

    def open_bump_pr(self, key: str, tgt: dict[str, str]) -> Json:
        """A fresh branch from the base head with one commit of only the pin files, and its PR."""
        r: Repo = self.repo(key)
        branch: str = branch_name(tgt)
        if self.branch_exists(key, branch):
            self.delete_branch(key, branch)  # a partial step of an earlier run
        current: dict[str, str] = self.pins(key, r.branch)
        changed: dict[str, str] = {n: v for n, v in tgt.items() if v != current.get(n)}
        if key == "model":
            files: dict[str, str] = self.bump_rust(r, changed)
        else:
            text: str = self.content(key, PYPROJECT, r.branch)
            for name, spec in changed.items():
                text = set_python(text, name, spec)
            files = {PYPROJECT: text}
        title: str = self.title(key, tgt, list(changed))
        body: str = "The release train moves these pins to the newest parent releases:\n\n"
        body += "\n".join(f"- `{n}`: `{current.get(n, '')}` -> `{v}`" for n, v in changed.items())
        if key == "wa":
            body += "\n\nThe comment above the openjd-sessions pin is not updated by the train."
        body += "\n\nMerge with this title as the squash subject; the train then runs this repository's Release: Bump."
        if self.dry:
            paths: str = ", ".join(sorted(files))
            self.say(f"{key}: dry run, would open {branch} from {r.branch}: {title} ({paths})")
            return {"number": 0, "head": {"ref": branch}}
        call, base = self.api(r.token_env), f"/repos/{r.full}"
        login: str = str(self.user(key)["login"])
        email: str = f"{self.user(key)['id']}+{login}@users.noreply.github.com"
        head: str = str(self.get(key, f"/git/ref/heads/{r.branch}")["object"]["sha"])
        tree: Json = {"base_tree": self.get(key, f"/git/commits/{head}")["tree"]["sha"]}
        tree["tree"] = [
            {"path": p, "mode": "100644", "type": "blob", "content": files[p]}
            for p in sorted(files)
        ]
        message: str = f"{title}\n\n{body}\n\nSigned-off-by: {login} <{email}>"
        commit: Json = {
            "message": message,
            "parents": [head],
            "author": {"name": login, "email": email},
        }
        commit["tree"] = call("POST", f"{base}/git/trees", tree)["sha"]
        sha: str = call("POST", f"{base}/git/commits", commit)["sha"]
        call("POST", f"{base}/git/refs", {"ref": f"refs/heads/{branch}", "sha": sha})
        pr: Json = {"title": title, "head": branch, "base": r.branch, "body": body}
        pr = call("POST", f"{base}/pulls", pr)
        self.say(f"{key}: opened #{pr['number']} {title}")
        self.st(key).open_prs.append(pr)  # so the rest of this run sees its branch in use
        self.st(key).busy = True
        return pr

    def dispatch(self, key: str) -> None:
        before: set[int] = {int(x["id"]) for x in self.st(key).bump_runs}
        branch: str = self.repo(key).branch
        path: str = f"/actions/workflows/{BUMP_WORKFLOW}/dispatches"
        self.write(key, f"dispatch Release: Bump on {branch}", "POST", path, {"ref": branch})
        self.st(key).busy = True
        if not self.dry:
            self.wait_for_run(key, before)

    def wait_for_run(self, key: str, before: set[int]) -> bool:
        """Poll the run list until the dispatched run shows up (up to 60 s), so the next run sees it."""
        waited: float = 0.0
        while True:
            runs: Json = self.get(key, f"/actions/workflows/{BUMP_WORKFLOW}/runs?per_page=10")
            if any(int(x["id"]) not in before for x in runs["workflow_runs"]):
                return True
            if waited >= WAIT_FOR_RUN_S:
                self.say(f"{key}: the dispatched Release: Bump run did not show up within 60 s")
                return False
            self.sleep(WAIT_POLL_S)
            waited += WAIT_POLL_S

    # -- the steps --

    def edge(self, key: str) -> str:
        if waiting := [p for p in self.repo(key).parents if self.settling(p)]:
            return f"waiting for {', '.join(waiting)}"
        tgt: dict[str, str] | None = self.targets(key)
        pr: Json | None = self.open_train_pr(key)
        if tgt is None:
            if pr is not None and not self.human_touched(key, pr):
                self.close(key, pr, "the pins are already updated")
                self.close_others(key, pr, "the pins are already updated")
                return f"closed #{pr['number']}"
            return "pins current"
        if self.cfg.pypi:
            missing: list[str] = []
            for p in self.repo(key).parents:
                n: tuple[str, datetime] | None = None if p == "rs" else self.newest(p)
                if n and self.registry.pypi_upload(self.repo(p).package, n[0]) is None:
                    missing.append(p)
            if missing:
                return f"waiting for {', '.join(missing)} on PyPI"
        branch: str = branch_name(tgt)
        if pr is None:
            path: str = f"/pulls?state=closed&head={self.repo(key).owner}:{branch}&per_page=100"
            if any(not p.get("merged_at") and self._own_pr(key, p) for p in self.get(key, path)):
                return f"{branch} was declined by a human"
            new: Json = self.open_bump_pr(key, tgt)
            return "dry run" if self.dry else f"opened #{new['number']}"
        if self.pins(key, str(pr["head"]["sha"])) == tgt:
            self.close_others(key, pr, f"superseded by #{pr['number']}")
            return f"#{pr['number']} is current"
        if not self.human_touched(key, pr):
            new = self.open_bump_pr(key, tgt)
            self.close(key, pr, f"superseded by #{new['number']}")
            self.close_others(key, pr, f"superseded by #{new['number']}")
            return f"superseded #{pr['number']} by #{new['number']}"
        self.close_others(key, pr, f"superseded by #{pr['number']}")
        return f"#{pr['number']} is stale and human-touched"

    def close_others(self, key: str, keep: Json, why: str) -> None:
        """Close every open train PR older than `keep` that no person has changed."""
        for other in self.train_prs(key, "open"):
            if int(other["number"]) < int(keep["number"]) and not self.human_touched(key, other):
                self.close(key, other, why)

    def release_merged(self, key: str) -> str:
        """After a train PR is merged: delete its branch (the repository may not delete head branches on merge)
        unless an open PR uses it, then dispatch Release: Bump once."""
        if (m := self.newest_merged_train_pr(key)) is None:
            return ""
        st, branch = self.st(key), str(m["head"]["ref"])
        if all(p["head"]["ref"] != branch for p in st.open_prs) and self.branch_exists(key, branch):
            self.delete_branch(key, branch)
        if self.release_pr_open(key) or st.busy or self.released_after(key, m):
            return ""
        if any(parse_time(x["created_at"]) > parse_time(m["merged_at"]) for x in st.bump_runs):
            return ""
        self.dispatch(key)
        return f"dispatched Release: Bump for merged #{m['number']}"

    def kickoff(self, key: str) -> str:
        st: State = self.st(key)
        if key == "rs":
            return ""
        if (
            self.T > self.E + KICKOFF_TTL
            or st.busy
            or any(parse_time(x["published_at"]) >= self.E for x in st.releases)
            or any(parse_time(x["created_at"]) >= self.E for x in st.bump_runs)
        ):
            return ""
        waiting: list[str] = sorted(a for a in self.ancestors(key) - {"rs"} if self.settling(a))
        own: bool = bool(self.repo(key).parents) and (
            self.targets(key) is not None or self.open_train_pr(key) is not None
        )
        if waiting or own:
            return f"kickoff held ({', '.join(waiting) or 'own bump pending'})"
        if not self.check(self.repo(key)):
            return "kickoff: nothing releasable"
        self.dispatch(key)
        return "kickoff dispatched Release: Bump"

    # -- one run --

    def own_runs(self, query: str) -> list[Json]:
        path: str = f"/repos/{self.own_repo}/actions/workflows/{SELF_WORKFLOW}/runs?{query}"
        return list(self.api("GITHUB_TOKEN")("GET", path)["workflow_runs"])

    def run(self) -> int:
        """One pass down the chain."""
        runs: list[Json] = self.own_runs("per_page=100")
        own: list[Json] = [r for r in runs if int(r["id"]) == self.run_id]
        self.T = parse_time(own[0]["run_started_at"]) if own else self.now()
        self.E = epoch(runs, self.T, self.kickoff_now)
        self.say(f"Epoch {_iso(self.E)}{', dry run' if self.dry else ''}")
        for key in ORDER:
            self.act(key)
        return 0

    def act(self, key: str) -> None:
        steps: list[str] = (
            [self.edge(key), self.release_merged(key)] if self.repo(key).parents else []
        )
        steps.append(self.kickoff(key))
        self.say(f"{key}: {'; '.join(s for s in steps if s) or 'nothing to do'}")


def _train_ref(pr: Json) -> bool:
    return str(pr["head"]["ref"]).startswith(BRANCH_PREFIX)


def _merged_train(pr: Json) -> bool:
    return bool(pr.get("merged_at")) and _train_ref(pr)


# -- entry point ------------------------------------------------------------------------------------------------


def main(argv: list[str]) -> int:
    env: os._Environ[str] = os.environ

    def api(token_env: str) -> Api:
        if not (token := env.get(token_env, "").strip()):
            raise RuntimeError(f"the {token_env} secret is not set")
        return github(token)

    dry: bool = env.get("RT_DRY_RUN") == "true"
    train: Train = Train(config(env.get("RELEASE_TRAIN_CONFIG", "")), api, Registry(), dry)
    train.own_repo, train.run_id = env["GITHUB_REPOSITORY"], int(env["GITHUB_RUN_ID"])
    train.kickoff_now = env.get("RT_KICKOFF") == "true"
    try:
        return train.run()
    finally:
        if summary := env.get("GITHUB_STEP_SUMMARY", ""):
            with open(summary, "a", encoding="utf-8") as f:
                f.write("```\n" + "\n".join(train.log) + "\n```\n")


if __name__ == "__main__":
    sys.exit(main(sys.argv))
