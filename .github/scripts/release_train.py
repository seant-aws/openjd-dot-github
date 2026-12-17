# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# The OpenJD release train (.github/workflows/release_train.yml): one polling run moves a release through
# openjd-rs -> openjd-model -> openjd-sessions -> {openjd-cli, deadline-cloud-worker-agent}.
#
# Every run reads the whole state from GitHub, PyPI and crates.io, so every step is idempotent and nothing is
# stored between runs. A person merges every PR; Slack says what to merge or fix.
#   notify   posts what happened in this run's window W = (S, T]: T is this run's start, S the start of the newest
#            earlier successful run that was not a dry run. Each event has one fixed time, so it is posted once.
#   edge     opens one bump PR per child, on a fresh release-train/bump-<hash> branch, once no parent is settling.
#   merged   dispatches the child's own Release: Bump after its bump PR is merged.
#   kickoff  in the 24 hours after the weekly epoch, dispatches Release: Bump of each repository with something
#            releasable (semantic-release --print-tag), unless a parent or its own bump is still in flight.
# A per-repository error never stops the others: it becomes a run annotation, and a Slack post only when that
# repository was not already failing in the previous run.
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
WINDOW_CAP = timedelta(hours=24)
FIRST_WINDOW = timedelta(hours=1)
PYPI_LAG = timedelta(minutes=15)
WAIT_FOR_RUN_S = 60.0
WAIT_POLL_S = 5.0
CLOSED_PAGES = 5  # closed PRs are read newest update first, at most this many pages of 100

BRANCH_PREFIX = "release-train/bump-"
BUMP_WORKFLOW = "release_bump.yml"
PUBLISH_WORKFLOW = "release_publish.yml"
SELF_WORKFLOW = "release_train.yml"
DRY_SUFFIX = "(dry run)"
KICKOFF_TITLE = "Release train kickoff"
ERROR_TITLE = "release-train-error"
OWED = re.compile(r"events owed since (\S+Z); ")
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
CRATE_TAG = re.compile(r"(openjd-[a-z-]+)-v(\d+\.\d+\.\d+)")
PRINT_TAG = re.compile(r"v?\d{1,9}\.\d{1,9}\.\d{1,9}(?:-[0-9A-Za-z.-]{1,60})?")
# The Release: Bump step that runs `semantic-release --strict version` (in the shared reusable bump workflow), and
# what that command prints when it exits 2 because nothing is releasable.
VERSION_STEP = "NextSemver"
NO_RELEASE = re.compile(r"No release will be made, \S+ has already been released!")
ANSI = re.compile(r"\x1b\[[0-9;]*m")
# A Release: Bump or Release: Publish run that ended like this is posted (unless the Bump released nothing).
RUN_ENDS = {"failure": "failed", "cancelled": "was cancelled", "timed_out": "timed out"}
RUN_ENDS["startup_failure"] = "failed to start"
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
    ci: tuple[str, ...] = ()  # PR CI workflows whose failure on a bump PR is posted

    @property
    def full(self) -> str:
        return f"{self.owner}/{self.name}"


@dataclass(frozen=True)
class Config:
    repos: dict[str, Repo]
    prereleases: bool = False  # whether a GitHub prerelease counts as a release
    pypi: bool = True  # whether a Python parent must be on PyPI before a child bumps to it
    title_prefix: str = ""  # put before every Slack title


OJD, AWSD, ML = "OpenJobDescription", "aws-deadline", "mainline"
# key: upstream owner, name, branch, package, parents
UPSTREAM: dict[str, tuple[str, str, str, str, str]] = {
    "rs": (OJD, "openjd-rs", "main", "openjd-rs", ""),
    "model": (OJD, "openjd-model-for-python", ML, "openjd-model", "rs"),
    "sessions": (OJD, "openjd-sessions-for-python", ML, "openjd-sessions", "model"),
    "cli": (OJD, "openjd-cli", ML, "openjd-cli", "sessions,model"),
    "wa": (AWSD, "deadline-cloud-worker-agent", ML, "deadline-cloud-worker-agent", "sessions"),
}
# key: the PR CI workflows whose failure on a bump PR is posted
CQ = "Code Quality"
CI: dict[str, str] = {"model": f"{CQ},Rust Quality", "sessions": CQ, "cli": CQ, "wa": CQ}
CONFIG_KEYS = {"owners", "branches", "prereleases", "pypi", "title_prefix"}
OWNER_NAME = re.compile(r"[A-Za-z0-9._-]+")
BRANCH_NAME = re.compile(r"[A-Za-z0-9._/-]+")


def config(text: str = "") -> Config:
    """The train's repositories with upstream defaults, changed by the JSON object `text` (the RELEASE_TRAIN_CONFIG
    variable): {"owners": {upstream owner: owner}, "branches": {repository name: branch}, "prereleases": bool,
    "pypi": bool, "title_prefix": str}. Every key is optional. Anything else is a ValueError: an unknown key, an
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
        ci: tuple[str, ...] = tuple(filter(None, CI.get(key, "").split(",")))
        branch = branches.get(name, branch)
        repos[key] = Repo(key, owners.get(owner, owner), name, branch, package, up, token, ci)
    flags: tuple[bool, bool] = (_flag(doc, "prereleases", False), _flag(doc, "pypi", True))
    if not isinstance(prefix := doc.get("title_prefix", ""), str):
        raise ValueError("RELEASE_TRAIN_CONFIG title_prefix must be a string")
    return Config(repos, *flags, prefix)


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


def crash_config(text: str) -> Config:
    """The config for reporting a failed run: a malformed RELEASE_TRAIN_CONFIG (itself a likely cause of the failure)
    falls back to the defaults, so the failure is still posted."""
    try:
        return config(text)
    except ValueError:
        return config()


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


# -- notify: neutral Slack posts --------------------------------------------------------------------------------

EMOJI = {
    "bump_pr_opened": "\u2b06\ufe0f",
    "bump_ci_failed": "\U0001f6e0\ufe0f",
    "release_pr_opened": "\U0001f4e6",
    "released": "\U0001f680",
    "new_model_on_pypi": "\U0001f4e5",
    "workflow_error": "\U0001f6a8",
    "kickoff_idle": "\U0001f4a4",
}
ACTION_EVENTS = frozenset({"bump_ci_failed", "new_model_on_pypi"})
PAYLOAD = ("event", "title", "repo", "version", "status", "reason", "link", "action")
PR_TITLES = {
    "bump_pr_opened": "bump PR #{} ready to review",
    "bump_ci_failed": "bump PR #{} needs a fix",
}
RS_REMINDER = "release-plz PR; close and reopen it to run CI"


@dataclass(frozen=True)
class Webhooks:
    """Slack Workflow webhooks. Action events go to the action webhook; one it rejects with a 4xx goes to the
    default webhook (a timeout or 5xx may follow a delivered post, so it is not repeated). Never raises, and never
    prints a webhook URL."""

    default: str
    action: str
    opener: Callable[..., Any] = urllib.request.urlopen

    def _send(self, url: str, body: dict[str, str]) -> tuple[int, str]:
        if not url.strip().startswith("https://"):
            return 0, "not sent: no https webhook is configured"
        req = urllib.request.Request(
            url.strip(), json.dumps(body).encode(), {"Content-Type": "application/json"}
        )
        try:
            with self.opener(req, timeout=10) as resp:
                status: int = int(getattr(resp, "status", 0) or 0)
        except urllib.error.HTTPError as e:
            return e.code, f"not sent: HTTP {e.code}"
        except Exception as e:  # noqa: BLE001 - a post never fails the run
            return 0, f"not sent: {type(e).__name__}"
        return status, (
            f"sent (HTTP {status})" if 200 <= status < 300 else f"not sent: HTTP {status}"
        )

    def deliver(self, body: dict[str, str]) -> str:
        action: bool = body["event"] in ACTION_EVENTS and bool(self.action.strip())
        status, outcome = self._send(self.action if action else self.default, body)
        if action and 400 <= status < 500 and self.default.strip():
            outcome += f"; default webhook: {self._send(self.default, body)[1]}"
        return outcome


# -- poll helpers -----------------------------------------------------------------------------------------------


def _dry(run: Json) -> bool:
    return str(run.get("display_title", "")).endswith(DRY_SUFFIX)


def window(runs: list[Json], current_id: int, now: datetime) -> tuple[datetime, int | None]:
    """S of W = (S, T]: the start of the newest earlier successful run that was not a dry run (capped at T-24h;
    T-1h when there is none), and that run's id."""
    done: list[Json] = [
        r
        for r in runs
        if int(r["id"]) != current_id
        and r.get("conclusion") == "success"
        and not _dry(r)
        and parse_time(r["run_started_at"]) < now
    ]
    if not done:
        return now - FIRST_WINDOW, None
    last: Json = max(done, key=lambda r: parse_time(r["run_started_at"]))
    return max(parse_time(last["run_started_at"]), now - WINDOW_CAP), int(last["id"])


def crash_should_post(runs: list[Json], run_id: int) -> bool:
    """A crash is posted once: when the newest earlier run that ran (not a dry run, not skipped while the train was
    disabled) succeeded, or there is none. `runs` is newest first."""
    ran: list[Json] = [
        r
        for r in runs
        if int(r["id"]) != run_id and r.get("conclusion") != "skipped" and not _dry(r)
    ]
    return not ran or ran[0].get("conclusion") == "success"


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


def runner_only(jobs: list[Json]) -> bool:
    """Whether a failed CI run failed only on the runner side: every job that did not pass was cancelled, did not
    start, or failed before running any step (a job never acquired by a runner has no steps)."""
    seen: bool = False
    for job in jobs:
        conclusion: Any = job.get("conclusion")
        if conclusion in ("success", "skipped", "neutral"):
            continue
        if conclusion in ("failure", "timed_out") and job.get("steps"):
            return False
        if conclusion not in ("failure", "timed_out", "cancelled", "startup_failure"):
            return False
        seen = True
    return seen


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
    hooks: Webhooks = Webhooks("", "")
    kickoff_now: bool = False
    now: Callable[[], datetime] = _now
    sleep: Callable[[float], None] = time.sleep
    check: Callable[[Repo], bool] = check_release
    bump_rust: Callable[[Repo, dict[str, str]], dict[str, str]] = rust_bump
    T: datetime = field(default_factory=_now)
    S: datetime = field(default_factory=_now)
    E: datetime = field(default_factory=_now)
    log: list[str] = field(default_factory=list)
    sent: list[dict[str, str]] = field(default_factory=list)
    held: set[str] = field(default_factory=set)
    _st: dict[str, State] = field(default_factory=dict)
    _targets: dict[str, dict[str, str] | None] = field(default_factory=dict)
    _user: dict[str, Json] = field(default_factory=dict)
    _noop: dict[tuple[str, int], bool] = field(default_factory=dict)

    # -- reads --

    def repo(self, key: str) -> Repo:
        return self.cfg.repos[key]

    def get(self, key: str, path: str) -> Any:
        return self.api(self.repo(key).token_env)("GET", f"/repos/{self.repo(key).full}{path}")

    def in_w(self, t: datetime) -> bool:
        return self.S < t <= self.T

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
        """Closed PRs, newest update first, until the page is older than both the window and the newest merged
        train PR seen (a train PR merged later was updated later, so it cannot be further down)."""
        out: list[Json] = []
        query: str = "state=closed&sort=updated&direction=desc&per_page=100"
        for page in range(1, CLOSED_PAGES + 1):
            prs: list[Json] = self.get(key, f"/pulls?{query}&page={page}")
            out += prs
            merged: list[datetime] = [parse_time(p["merged_at"]) for p in out if _merged_train(p)]
            if len(prs) < 100:
                break
            last: datetime = parse_time(prs[-1].get("updated_at") or prs[-1]["created_at"])
            if last < self.S and merged and last < max(merged):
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
        latest: list[datetime] = [n[1] for p in self.repo(key).parents if (n := self.newest(p))]
        if latest and self.in_w(max(latest)):
            why: str = f"newer parent releases are out and a person changed bump PR #{pr['number']}"
            self.post_pr("bump_ci_failed", key, pr, "stale", why)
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
            pr: Json | None = next((p for p in st.open_prs if self.is_release_pr("rs", p)), None)
            if self.in_w(self.E) and pr is not None:
                self.post_pr("release_pr_opened", "rs", pr, "", RS_REMINDER)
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
            self.held.add(key)
            return f"kickoff held ({', '.join(waiting) or 'own bump pending'})"
        if not self.check(self.repo(key)):
            return "kickoff: nothing releasable"
        self.dispatch(key)
        return "kickoff dispatched Release: Bump"

    # -- notify --

    def post(
        self, event: str, repo: str, title: str, version: str = "", status: str = "", *more: str
    ) -> None:
        """Post {event,title,repo,version,status,reason,link,action}; `more` is reason, link, action."""
        title = f"{self.cfg.title_prefix}{EMOJI[event]} {title}"
        values: tuple[str, ...] = (event, title, repo, version, status, *more, "", "", "")
        body: dict[str, str] = dict(zip(PAYLOAD, values[: len(PAYLOAD)], strict=True))
        self.sent.append(body)
        dry: str = f"dry run, not sent: {json.dumps(body, ensure_ascii=False)}"
        print(f"Slack {event} ({repo}): {dry if self.dry else self.hooks.deliver(body)}")

    def post_pr(self, event: str, key: str, pr: Json, status: str, reason: str) -> None:
        r, n = self.repo(key), pr["number"]
        what: str = PR_TITLES.get(event, "release PR #{} ready to merge").format(n)
        version: str = m.group(1) if (m := RELEASE_PR.fullmatch(str(pr.get("title", "")))) else ""
        link: str = str(pr.get("html_url", f"https://github.com/{r.full}/pull/{n}"))
        action: str = f"fix {r.name} {n}" if event == "bump_ci_failed" else ""
        self.post(event, r.full, f"{r.full} {what}", version, status, reason, link, action)

    def notify_observed(self, key: str) -> None:
        r, st = self.repo(key), self.st(key)
        for rel in st.releases:
            published, tag = parse_time(rel["published_at"]), str(rel["tag_name"])
            crate: re.Match[str] | None = CRATE_TAG.fullmatch(tag)
            name, version = (crate.group(1), crate.group(2)) if crate else (r.package, tag)
            if self.in_w(published):
                link: str = str(rel.get("html_url", ""))
                self.post(
                    "released", r.full, f"Released {name} {version}", version, "released", "", link
                )
            if (
                key == "model"
                and VERSION_TAG.fullmatch(tag)
                and self.T - published < timedelta(days=3)
            ):
                self._new_model(rel, published)
        train: list[Json] = self.train_prs(key, "open") + self.train_prs(key, "closed")
        for pr in st.open_prs + st.closed_prs:
            if not self.in_w(parse_time(pr["created_at"])):
                continue
            if self.is_release_pr(key, pr):
                why: str = RS_REMINDER if key == "rs" else "Release: Bump opened the release PR"
                self.post_pr("release_pr_opened", key, pr, "awaiting merge", why)
            elif pr in train:
                why = "the release train opened a bump PR"
                self.post_pr("bump_pr_opened", key, pr, "awaiting review", why)
        if key != "rs" and (pr0 := self.open_train_pr(key)) is not None:
            self._ci_failed(key, pr0)
        for run in st.bump_runs + st.publish_runs:
            ended: str = RUN_ENDS.get(str(run.get("conclusion")), "")
            if not ended or not self.in_w(parse_time(run["updated_at"])):
                continue
            if run in st.bump_runs and self.noop_bump(key, run):
                self.say(f"{key}: {run['name']} released nothing; not posted")
                continue
            what: str = f"{run['name']} {ended}"
            link = str(run.get("html_url", ""))
            self.post("workflow_error", r.full, f"{r.full}: {what}", "", "failed", what, link)

    def _new_model(self, rel: Json, published: datetime) -> None:
        version: str = str(rel["tag_name"])
        assets: list[datetime] = [parse_time(a["created_at"]) for a in rel.get("assets") or []]
        if self.cfg.pypi:
            uploaded: datetime | None = self.registry.pypi_upload("openjd-model", version)
        else:
            uploaded = min(assets, default=None)  # a prerelease's first asset stands in for PyPI
        # Not on PyPI yet: the event time is the upload time, in a later window.
        if uploaded is not None and self.in_w(max(published + PYPI_LAG, uploaded)):
            fields: list[str] = [
                version,
                "on PyPI" if self.cfg.pypi else "prerelease",
                f"openjd-model {version}",
            ]
            fields += [
                f"https://pypi.org/project/openjd-model/{version}/",
                f"import openjd-model {version}",
            ]
            self.post(
                "new_model_on_pypi",
                self.repo("model").full,
                f"openjd-model {version} is on PyPI",
                *fields,
            )

    def _ci_failed(self, key: str, pr: Json) -> None:
        path: str = f"/actions/runs?head_sha={pr['head']['sha']}&event=pull_request&per_page=50"
        for run in self.get(key, path)["workflow_runs"]:
            if (
                run.get("name") not in self.repo(key).ci
                or int(run.get("run_attempt", 1)) != 1
                or run.get("conclusion") != "failure"
                or not self.in_w(parse_time(run["updated_at"]))
            ):
                continue
            name, n = run["name"], pr["number"]
            if runner_only(
                self.get(key, f"/actions/runs/{run['id']}/jobs?filter=latest&per_page=100")["jobs"]
            ):
                self.say(f"{key}: {name} on #{n} failed on the runners only; not posted")
                continue
            self.post_pr("bump_ci_failed", key, pr, "ci_failed", f"{name} failed on bump PR #{n}")

    def acted(self) -> bool:
        """Whether any repository released, opened a release PR or was held since the epoch (💤 is then moot)."""
        if any(s.busy for s in self._st.values()) or self.held:
            return True
        sts: list[State] = [self.st(k) for k in ORDER[1:]]
        return any(parse_time(x["published_at"]) >= self.E for s in sts for x in s.releases) or any(
            self.is_release_pr(k, p) and parse_time(p["created_at"]) >= self.E
            for k, s in zip(ORDER[1:], sts, strict=True)
            for p in s.open_prs + s.closed_prs
        )

    # -- errors --

    def prev_errors(self, s_run: int | None) -> dict[str, datetime | None]:
        """The repositories the S run annotated as failing, each with the start of the window whose events it
        still owes (None when only its actions failed, so its events were posted)."""
        if s_run is None:
            return {}
        own, base = self.api("GITHUB_TOKEN"), f"/repos/{self.own_repo}"
        out: dict[str, datetime | None] = {}
        for job in own("GET", f"{base}/actions/runs/{s_run}/jobs?per_page=100")["jobs"]:
            for note in own("GET", f"{base}/check-runs/{job['id']}/annotations?per_page=100"):
                if note.get("title") == ERROR_TITLE:
                    key, _, rest = str(note.get("message", "")).partition(": ")
                    owed: re.Match[str] | None = OWED.match(rest)
                    out[key] = parse_time(owed.group(1)) if owed else None
        return out

    def error(
        self, errors: dict[str, str], key: str, e: Exception, owed: datetime | None = None
    ) -> None:
        """Annotate the run with `key`'s error; the annotation is how the next run knows it was failing and, when
        its events could not be read, from when the next run must post them."""
        errors[key] = f"{type(e).__name__}: {e}".replace("\n", " ")[:500]
        since: str = "" if owed is None else f"events owed since {_iso(owed)}; "
        print(f"::warning title={ERROR_TITLE}::{key}: {since}{errors[key]}")
        self.log.append(f"{key}: ERROR {since}{errors[key]}")

    def keepalive(self) -> None:
        """Re-enable this workflow (a no-op while it is enabled): GitHub disables a scheduled workflow after 60 days
        without repository activity. A token that may not do it gets a warning, never a Slack post.
        """
        if self.dry:
            return self.say(f"dry run, would re-enable {SELF_WORKFLOW}")
        try:
            self.api(TOKEN)(
                "PUT", f"/repos/{self.own_repo}/actions/workflows/{SELF_WORKFLOW}/enable"
            )
            self.say(f"re-enabled {SELF_WORKFLOW} (keepalive)")
        except (ApiError, RuntimeError) as e:
            print(f"::warning title=release-train-keepalive::cannot re-enable {SELF_WORKFLOW}: {e}")
            self.log.append(f"keepalive: {e}")

    # -- one run --

    def own_runs(self, query: str) -> list[Json]:
        path: str = f"/repos/{self.own_repo}/actions/workflows/{SELF_WORKFLOW}/runs?{query}"
        return list(self.api("GITHUB_TOKEN")("GET", path)["workflow_runs"])

    def run(self) -> int:
        """One poll. Only a failure to read this workflow's own runs fails the run (the window then stays put)."""
        runs: list[Json] = self.own_runs("per_page=100")
        own: list[Json] = [r for r in runs if int(r["id"]) == self.run_id]
        self.T = parse_time(own[0]["run_started_at"]) if own else self.now()
        self.S, s_run = window(runs, self.run_id, self.T)
        self.E = epoch(runs, self.T, self.kickoff_now)
        self.say(
            f"Window ({_iso(self.S)}, {_iso(self.T)}], epoch {_iso(self.E)}{', dry run' if self.dry else ''}"
        )
        prev: dict[str, datetime | None] = self.prev_errors(s_run)
        self.say(f"Previously failing: {', '.join(sorted(prev)) or 'none'}")
        errors: dict[str, str] = {}
        S: datetime = self.S
        for key in ORDER:
            # A repository whose events could not be read in earlier runs posts them now (within a day).
            owed: datetime | None = prev.get(key)
            self.S = max(min(owed, S), self.T - WINDOW_CAP) if owed else S
            try:
                self.notify_observed(key)
            except Exception as e:  # noqa: BLE001 - one repository's error never stops the others
                self.error(errors, key, e, owed=self.S)
        self.S = S
        for key in ORDER:
            if key in errors:
                continue  # its state could not be read
            try:
                self.act(key)
            except Exception as e:  # noqa: BLE001 - one repository's error never stops the others
                self.error(errors, key, e)
        link: str = f"https://github.com/{self.own_repo}/actions/runs/{self.run_id}"
        for key in sorted(errors.keys() - prev):
            full, why = self.repo(key).full, errors[key][:300]
            title: str = f"{full}: the release train failed"
            self.post("workflow_error", full, title, "", "failed", why, link)
        if self.in_w(self.E) and self.T <= self.E + KICKOFF_TTL and not errors and not self.acted():
            self.post("kickoff_idle", self.own_repo, "kickoff ran: nothing releasable", "", "idle")
        if self.in_w(self.E):
            self.keepalive()
        return 0

    def act(self, key: str) -> None:
        steps: list[str] = (
            [self.edge(key), self.release_merged(key)] if self.repo(key).parents else []
        )
        steps.append(self.kickoff(key))
        self.say(f"{key}: {'; '.join(s for s in steps if s) or 'nothing to do'}")

    def crash(self) -> int:
        """The script failed before or while posting: post once, when the previous run that ran succeeded."""
        if crash_should_post(self.own_runs("status=completed&per_page=20"), self.run_id):
            link: str = f"https://github.com/{self.own_repo}/actions/runs/{self.run_id}"
            title, why = f"{self.own_repo}: Release train failed", "the release train run failed"
            self.post("workflow_error", self.own_repo, title, "", "failed", why, link)
        return 0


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
    crash: bool = argv[1:] == ["crash"]
    cfg: Config = (crash_config if crash else config)(env.get("RELEASE_TRAIN_CONFIG", ""))
    train: Train = Train(cfg, api, Registry(), dry)
    train.own_repo, train.run_id = env["GITHUB_REPOSITORY"], int(env["GITHUB_RUN_ID"])
    train.kickoff_now = env.get("RT_KICKOFF") == "true"
    hook, action_hook = env.get("SLACK_WEBHOOK_URL", ""), env.get("SLACK_WEBHOOK_URL_ACTION", "")
    train.hooks = Webhooks(hook, action_hook)
    try:
        return train.crash() if crash else train.run()
    finally:
        if summary := env.get("GITHUB_STEP_SUMMARY", ""):
            lines: list[str] = train.log + [f"Slack: {b['title']}" for b in train.sent]
            with open(summary, "a", encoding="utf-8") as f:
                f.write("```\n" + "\n".join(lines) + "\n```\n")


if __name__ == "__main__":
    sys.exit(main(sys.argv))
