#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# The release train's script (ojd_release_train.yml). The train runs in GitHub Actions only. Each command is one job
# of that workflow (see the workflow for which job holds which credential):
#
#   route               what the event runs (rt_route.py), as job outputs
#   plan                a bump commit as a git bundle artifact (rt_plan.py; the only command that needs a
#                       dependency, packaging)
#   write               the bundle, checked, pushed to its bot branch with the lease the plan saw; the open PR
#                       retitled; a doc for open-pr
#   open-pr             the only code that sees the PR token: opens the PR, or closes and reopens it, so its CI runs
#                       on its own. Never for a PR a person (or an agent) has touched.
#   release-bump        the repository's own Release: Bump (GITHUB_TOKEN)
#   dispatch-children   the only code that sees the dispatch tokens: release_train.yml of each dispatch_repos
#                       repository after a release
# FORK-ONLY(rehearsal-mode): the rehearsal's own release, for fork testing (never upstream):
#   build, publish      the sdist and wheel(s) of the merged bot/release-X.Y.Z commit; its tag, prerelease and assets
#
# Nothing here checks out or executes repository code: a bundle is fetched into a bare repository and only
# inspected with git plumbing. A token reaches git only through the environment of the one fetch or push that
# needs it, and no token is ever printed.
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

# The actions the train validates before it performs them (validate()).
KINDS = frozenset({"comment", "dispatch_workflow",
                   # FORK-ONLY(rehearsal-mode): the rehearsal's own tag and prerelease (its publish job).
                   "create_tag_and_prerelease"})
# The modes a caller's RELEASE_TRAIN_MODE may name; any other value fails the run before anything is asked.
# FORK-ONLY(rehearsal-mode): rehearsal exists only on this fork-testing branch, never upstream.
MODES = frozenset({"live", "rehearsal"})
# A bot branch: path components of safe characters, none starting with "." or ending in ".lock".
BOT_BRANCH = re.compile(r"bot/(?!\.)[A-Za-z0-9._+-]+(?<!\.lock)(/(?!\.)[A-Za-z0-9._+-]+(?<!\.lock))*")
RELEASE_TAG = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+")
SHA = re.compile(r"[0-9a-f]{40}")
SHA256 = re.compile(r"[0-9a-f]{64}")
ACTION_ID = re.compile(r"[A-Za-z0-9|_-]{1,200}")
# FORK-ONLY(rehearsal-mode): the title of a rehearsal prerelease.
REHEARSAL_SUFFIX = "(release-train rehearsal, not an official release)"
DISPATCHABLE = frozenset({"release_bump.yml"})
# Release: Bump's one input (the repositories' release_bump.yml).
BUMP_INPUTS: dict[str, frozenset[str]] = {"force_version_bump": frozenset({"", "patch", "minor", "major"})}
# The one workflow of a downstream repository the dispatch job may start.
FANOUT_WORKFLOW = "release_train.yml"
# The organizations a dispatched repository may belong to (owner, lower case: GitHub owners are case-insensitive), each
# with the environment variable of its own dispatch token and its display name.
DISPATCH_TOKEN_ENV: dict[str, str] = {"openjobdescription": "RT_DISPATCH_TOKEN_OPENJOBDESCRIPTION",
                                      "aws-deadline": "RT_DISPATCH_TOKEN_AWS_DEADLINE"}
DISPATCH_ORG_NAMES: dict[str, str] = {"openjobdescription": "OpenJobDescription", "aws-deadline": "aws-deadline"}
# FORK-ONLY(fork-dispatch-orgs): fork testing only (this rehearsal branch, never upstream, and only in rehearsal mode):
# the seant-aws forks, each mapped to the organization whose token dispatches it, the same token its upstream
# repository gets. No other seant-aws repository is allowed.
FORK_DISPATCH_ORGS: dict[str, str] = {"seant-aws/openjd-model-for-python": "openjobdescription",
                                      "seant-aws/openjd-sessions-for-python": "openjobdescription",
                                      "seant-aws/openjd-cli": "openjobdescription",
                                      "seant-aws/deadline-cloud-worker-agent": "aws-deadline"}
REPO_NAME = re.compile(r"[A-Za-z0-9-]{1,39}/[A-Za-z0-9._-]{1,100}")
PACKAGE_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,99}", re.ASCII)
STRICT_VERSION = re.compile(r"[0-9]{1,9}\.[0-9]{1,9}\.[0-9]{1,9}", re.ASCII)
BRANCH_NAME = re.compile(r"(?!-)(?!.*\.\.)[A-Za-z0-9._/-]{1,100}(?<![./])")
DISPATCH_ATTEMPTS = 3
GUARDED_PREFIXES = (".github/",)
GUARDED_FILES = frozenset({".gitmodules"})
MAX_BUNDLE_BYTES = 200 * 1024 * 1024
MAX_TITLE = 256
MAX_BODY = 60000
HEAD_WAIT_S = 60.0


class Refused(Exception):
    """An action this script will not perform; it is reported as failed."""


class ApiError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(f"GitHub API {status}: {message}")
        self.status = status


@dataclass
class Context:
    repo: str  # owner/name
    default_branch: str
    token: str
    mode: str
    workdir: Path
    api: Callable[..., Any]
    remote_url: str = ""
    sleep: Callable[[float], None] = time.sleep
    pushed: dict[str, str] = field(default_factory=dict)
    # The PR the write job itself opened or updated (no PR token): {"number", "action"}, for the notify job.
    opened: dict[str, Any] = field(default_factory=dict)
    _cloned: bool = False

    def __post_init__(self) -> None:
        if not self.remote_url:
            self.remote_url = f"https://github.com/{self.repo}.git"

    @property
    def owner(self) -> str:
        return self.repo.split("/", 1)[0]

    @property
    def git_dir(self) -> Path:
        return self.workdir / "repo.git"


# -- validation -------------------------------------------------------------------


def _str(action: dict[str, Any], key: str, limit: int = 1000) -> str:
    value: Any = action.get(key)
    if not isinstance(value, str) or len(value) > limit:
        raise Refused(f"{action.get('kind')}: {key} must be a string of at most {limit} characters")
    return value


# FORK-ONLY(rehearsal-mode): the rehearsal's tag commit.
def _sha(action: dict[str, Any], key: str) -> str:
    value: str = _str(action, key, 40)
    if not SHA.fullmatch(value):
        raise Refused(f"{action.get('kind')}: {key} must be a 40-hex commit id")
    return value


def _number(action: dict[str, Any]) -> int:
    value: Any = action.get("number")
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise Refused(f"{action.get('kind')}: number must be a positive integer")
    return value


def validate(action: Any, ctx: Context) -> dict[str, Any]:
    """The action if this script may perform it in this repository; Refused otherwise."""
    if not isinstance(action, dict):
        raise Refused("an action must be an object")
    kind: Any = action.get("kind")
    if kind not in KINDS:
        raise Refused(f"unknown action kind {kind!r}")
    if not isinstance(action.get("id"), str) or not ACTION_ID.fullmatch(action["id"]):
        raise Refused(f"{kind}: bad action id")
    if kind == "create_tag_and_prerelease":
        # FORK-ONLY(rehearsal-mode): the rehearsal's own tag and prerelease.
        if ctx.mode != "rehearsal":
            raise Refused("create_tag_and_prerelease: only in rehearsal mode (in live mode the repository's own "
                          "release workflow tags and releases)")
        tag: str = _str(action, "tag", 40)
        if not RELEASE_TAG.fullmatch(tag):
            raise Refused(f"create_tag_and_prerelease: refusing tag {tag!r}: only X.Y.Z")
        _sha(action, "sha")
        title: str = _str(action, "title", MAX_TITLE)
        if ctx.mode == "rehearsal" and not title.endswith(REHEARSAL_SUFFIX):
            raise Refused(f"create_tag_and_prerelease: a rehearsal release must be titled '... {REHEARSAL_SUFFIX}'")
        _str(action, "notes", 125000)
    elif kind == "comment":
        _number(action)
        _str(action, "body", MAX_BODY)
    elif kind == "dispatch_workflow":
        if _str(action, "workflow", 200) not in DISPATCHABLE:
            raise Refused(f"dispatch_workflow: only {sorted(DISPATCHABLE)} may be dispatched")
        if ctx.mode != "live":
            raise Refused("dispatch_workflow: only in live mode")
        if _str(action, "ref", 200) != ctx.default_branch:
            raise Refused(f"dispatch_workflow: only on the default branch {ctx.default_branch}, not {action['ref']!r}")
        inputs: Any = action.get("inputs", {})
        if not isinstance(inputs, dict) or any(k not in BUMP_INPUTS or v not in BUMP_INPUTS[k] for k, v in inputs.items()):
            raise Refused(f"dispatch_workflow: inputs may be only force_version_bump in "
                          f"{sorted(BUMP_INPUTS['force_version_bump'])}")
    return action


def verify_bundle(data: bytes, size: int, sha256: str) -> None:
    if len(data) != size:
        raise Refused(f"write: the bundle has {len(data)} bytes, not the {size} the train wrote")
    actual: str = hashlib.sha256(data).hexdigest()
    if actual != sha256:
        raise Refused(f"write: bundle sha256 mismatch ({actual[:12]}, expected {sha256[:12]})")


# -- git --------------------------------------------------------------------------


def _git_env(token: str = "") -> dict[str, str]:
    env: dict[str, str] = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0")
    if token:
        basic: str = base64.b64encode(f"x-access-token:{token}".encode()).decode()
        env.update(GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="http.https://github.com/.extraheader",
                   GIT_CONFIG_VALUE_0=f"AUTHORIZATION: basic {basic}")
    return env


def git(git_dir: Path, *args: str, token: str = "", check: bool = True) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(["git", f"--git-dir={git_dir}", *args], capture_output=True, text=True,
                          env=_git_env(token), check=False, timeout=600)
    if check and proc.returncode != 0:
        raise Refused(f"git {args[0]} failed: {proc.stderr.strip()[-400:]}")
    return proc


def guarded_changes(git_dir: Path, base: str, tip: str) -> list[str]:
    """What base..tip changes that a bot branch may not: guarded paths, symlinks and submodules."""
    found: list[str] = []
    fields: list[str] = git(git_dir, "diff", "--raw", "-z", "--no-renames", base, tip).stdout.split("\0")
    for meta, path in zip(fields[0::2], fields[1::2]):
        if not meta.startswith(":"):
            continue
        new_mode: str = meta[1:].split()[1]
        if path in GUARDED_FILES or path.startswith(GUARDED_PREFIXES):
            found.append(f"{path}: guarded path")
        elif new_mode == "120000":
            found.append(f"{path}: symlink")
        elif new_mode == "160000":
            found.append(f"{path}: submodule")
    return found


def ensure_clone(ctx: Context) -> str:
    """A bare repository holding the default branch's full history; returns its current tip on the remote.

    The branch is fetched again on every call (incrementally, into the same repository); only the init is done
    once."""
    tracking: str = f"refs/remotes/origin/{ctx.default_branch}"
    if not ctx._cloned:
        subprocess.run(["git", "init", "--bare", "--quiet", str(ctx.git_dir)], env=_git_env(), check=True,
                       capture_output=True, timeout=60)
        ctx._cloned = True
    git(ctx.git_dir, "fetch", "--quiet", "--no-tags", ctx.remote_url,
        f"+refs/heads/{ctx.default_branch}:{tracking}", token=ctx.token)
    return git(ctx.git_dir, "rev-parse", "--verify", f"{tracking}^{{commit}}").stdout.strip()


def _ancestor(ctx: Context, older: str, newer: str) -> bool:
    return git(ctx.git_dir, "merge-base", "--is-ancestor", older, newer, check=False).returncode == 0


def _remote_head(ctx: Context, ref: str) -> str:
    out: str = git(ctx.git_dir, "ls-remote", ctx.remote_url, ref, token=ctx.token).stdout.strip()
    return out.split("\t")[0] if out else ""


# -- actions ----------------------------------------------------------------------


def _own_bot_pr(pr: dict[str, Any], ctx: Context) -> None:
    head: dict[str, Any] = pr.get("head") or {}
    if (head.get("repo") or {}).get("full_name") != ctx.repo or not BOT_BRANCH.fullmatch(str(head.get("ref", ""))):
        raise Refused(f"PR #{pr.get('number')} is not a bot/* PR of {ctx.repo}")


# FORK-ONLY(rehearsal-mode): the rehearsal's own tag and prerelease.
def do_create_tag_and_prerelease(action: dict[str, Any], ctx: Context) -> dict[str, Any]:
    tag: str = action["tag"]
    sha: str = action["sha"]
    default_tip: str = ensure_clone(ctx)
    if not _ancestor(ctx, sha, default_tip):
        raise Refused(f"create_tag_and_prerelease: {sha[:12]} is not reachable from {ctx.default_branch}")
    try:
        ref: dict[str, Any] | None = ctx.api("GET", f"/repos/{ctx.repo}/git/ref/tags/{tag}")
    except ApiError as e:
        if e.status != 404:
            raise
        ref = None
    if ref is not None:
        target: dict[str, Any] = ref["object"]
        named: str = str(target["sha"])
        if target.get("type") == "tag":
            named = str(ctx.api("GET", f"/repos/{ctx.repo}/git/tags/{named}")["object"]["sha"])
        if named != sha:
            raise Refused(f"create_tag_and_prerelease: tag {tag} already names {named[:12]}, not {sha[:12]}")
    else:
        obj: dict[str, Any] = ctx.api("POST", f"/repos/{ctx.repo}/git/tags", {
            "tag": tag, "message": action["title"], "object": sha, "type": "commit"})
        ctx.api("POST", f"/repos/{ctx.repo}/git/refs", {"ref": f"refs/tags/{tag}", "sha": obj["sha"]})
    try:
        release: dict[str, Any] = ctx.api("GET", f"/repos/{ctx.repo}/releases/tags/{tag}")
        if not release.get("prerelease") or release.get("name") != action["title"]:
            raise Refused(f"create_tag_and_prerelease: release {tag} exists but is not this prerelease")
    except ApiError as e:
        if e.status != 404:
            raise
        release = ctx.api("POST", f"/repos/{ctx.repo}/releases", {
            "tag_name": tag, "name": action["title"], "body": action["notes"], "prerelease": True, "draft": False})
    return {"tag": tag, "sha": sha, "release_url": str(release["html_url"])}


def do_comment(action: dict[str, Any], ctx: Context) -> dict[str, Any]:
    pr: dict[str, Any] = ctx.api("GET", f"/repos/{ctx.repo}/pulls/{action['number']}")
    _own_bot_pr(pr, ctx)
    made: dict[str, Any] = ctx.api("POST", f"/repos/{ctx.repo}/issues/{action['number']}/comments",
                                   {"body": action["body"]})
    return {"url": str(made.get("html_url", ""))}


def do_dispatch_workflow(action: dict[str, Any], ctx: Context) -> dict[str, Any]:
    # The repository's own Release: Bump, with this job's GITHUB_TOKEN: a workflow_dispatch in the job's own
    # repository is the one event that token may start. It opens the bump/X.Y.Z release PR.
    ctx.api("POST", f"/repos/{ctx.repo}/actions/workflows/{action['workflow']}/dispatches",
            {"ref": action["ref"], "inputs": dict(action.get("inputs", {}))})
    return {"workflow": action["workflow"], "ref": action["ref"], "dispatched": True}


# -- GitHub -----------------------------------------------------------------------


def github_api(token: str, base: str = "https://api.github.com") -> Callable[..., Any]:
    def call(method: str, path: str, body: dict[str, Any] | None = None) -> Any:
        req = urllib.request.Request(f"{base}{path}", method=method,
                                     data=json.dumps(body).encode() if body is not None else None,
                                     headers={"Authorization": f"Bearer {token}",
                                              "Accept": "application/vnd.github+json",
                                              "X-GitHub-Api-Version": "2022-11-28",
                                              "User-Agent": "release-train-workflow"})
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:  # noqa: S310 - the GitHub API
                text: str = resp.read().decode()
        except urllib.error.HTTPError as e:
            detail: str = e.read().decode(errors="replace")[:300]
            raise ApiError(e.code, f"{method} {path.split('?')[0]}: {detail}") from None
        return json.loads(text) if text else None

    return call


def write_output(name: str, value: str) -> None:
    """Set a step output (GITHUB_OUTPUT), which the job maps to a job output. One line only: a newline in the value
    could start another output."""
    if "\n" in value or "\r" in value:
        raise ValueError(f"the {name} output must be one line")
    path: str = os.environ.get("GITHUB_OUTPUT", "")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write(f"{name}={value}\n")


def _compact(value: Any) -> str:
    # ensure_ascii: one line of plain ASCII whatever the strings hold.
    return json.dumps(value, separators=(",", ":"), ensure_ascii=True)


# -- the dispatch job ------------------------------------------------------------


# -- the dispatch step ------------------------------------------------------------


def dispatch_org(repo: str, mode: str = "") -> str:
    """The organization (lower case) whose token dispatches `repo`: its owner, or in rehearsal mode for a seant-aws
    fork its upstream's organization (FORK_DISPATCH_ORGS). Not a key of DISPATCH_TOKEN_ENV when the repo is refused."""
    owner: str = repo.split("/", 1)[0].lower()
    # FORK-ONLY(fork-dispatch-orgs): the forks get their upstream's token in rehearsal mode only.
    return FORK_DISPATCH_ORGS.get(repo.lower(), owner) if mode == "rehearsal" else owner


def parse_repos(text: str) -> frozenset[str]:
    """The caller's hard-coded dispatch_repos: owner/repo names separated by commas, spaces or lines."""
    return frozenset(r for r in re.split(r"[\s,]+", text or "") if r)


def _dispatch_one(repo: str, tokens: dict[str, str], api_for: Callable[[str], Callable[..., Any]],
                  sleep: Callable[[float], None], mode: str = "") -> dict[str, Any]:
    """release_train.yml of `repo` on its default branch, with its organization's token only."""
    out: dict[str, Any] = {"repo": repo, "ok": False, "status": 0, "outcome": "refused", "error": ""}
    if not REPO_NAME.fullmatch(repo) or ".." in repo:
        out["error"] = f"a dispatch may start only {FANOUT_WORKFLOW} of an owner/repo"
        return out
    org: str = dispatch_org(repo, mode)
    if org not in DISPATCH_TOKEN_ENV:
        out["error"] = f"{repo} is owned by neither OpenJobDescription nor aws-deadline"
        return out
    # Only this organization's token: a missing one skips the target, never falling back to the other's.
    token: str = tokens.get(org, "")
    if not token:
        out.update(outcome="no-token", error=f"no dispatch token is configured for {DISPATCH_ORG_NAMES[org]}")
        return out
    api: Callable[..., Any] = api_for(token)
    try:
        ref: str = str(api("GET", f"/repos/{repo}")["default_branch"])
    except (ApiError, KeyError, TypeError, OSError, ValueError) as e:
        out.update(outcome="failed", status=getattr(e, "status", 0), error=f"reading {repo}: {type(e).__name__}")
        return out
    if not BRANCH_NAME.fullmatch(ref):
        out["error"] = f"{repo}'s default branch {ref[:100]!r} is not a branch name"
        return out
    for attempt in range(1, DISPATCH_ATTEMPTS + 1):
        try:
            api("POST", f"/repos/{repo}/actions/workflows/{FANOUT_WORKFLOW}/dispatches", {"ref": ref})
            out.update(ok=True, status=204, outcome="dispatched")
            return out
        except ApiError as e:
            out.update(outcome="failed", status=e.status, error=f"HTTP {e.status}")
            if e.status < 500 and e.status != 429:
                return out  # a rejected token (401/403) or a 404/422 answers the same every time
        except (OSError, ValueError) as e:
            out.update(outcome="failed", status=0, error=type(e).__name__)
        if attempt < DISPATCH_ATTEMPTS:
            sleep(2.0 * attempt)
    return out


class DispatchInputError(ValueError):
    """A release the dispatch job will not dispatch for: it fails that job before anything is sent."""


# -- the train's jobs -------------------------------------------------------------

BUMP_BRANCH = "bot/rt-bump"
# FORK-ONLY(rehearsal-mode): the rehearsal's own release PR (live mode releases through Release: Bump).
RELEASE_BRANCH = re.compile(r"bot/release-([0-9]{1,9}\.[0-9]{1,9}\.[0-9]{1,9})")
BOT_LOGIN = "github-actions[bot]"
BOT_EMAIL = "41898282+github-actions[bot]@users.noreply.github.com"
AGENT_TRAILER = re.compile(r"^Agent-Session:", re.MULTILINE)
# What a bot branch of each kind may change (on top of guarded_changes' refusals).
WRITE_PATHS: dict[str, frozenset[str]] = {
    "bump": frozenset({"pyproject.toml", "rust-bindings/Cargo.toml", "Cargo.lock"}),
    # FORK-ONLY(rehearsal-mode): the rehearsal's release PR.
    "release": frozenset({"CHANGELOG.md"})}
OPEN_PR_KEYS: tuple[str, ...] = ("action", "repo", "head", "head_sha", "base", "number", "title", "body")
PLAN_KEYS: tuple[str, ...] = ("kind", "action", "branch", "base_sha", "tip", "lease", "number", "title", "body",
                              "comment", "bundle_sha256", "bundle_bytes")
COMMENT_MARKER = re.compile(r"<!-- release-train: [^\n]{1,300}? -->")


class OpenPrInputError(ValueError):
    """The write job's open_pr output, refused before the PR token is used."""


def _int(value: Any) -> bool:
    return type(value) is int


def agent_refusal(pr: dict[str, Any], commits: list[dict[str, Any]]) -> str:
    """Why a bot PR is no longer the train's own (it must not get the PR token), or ""."""
    labels: set[str] = {str(label.get("name", "")) for label in pr.get("labels") or [] if isinstance(label, dict)}
    for label in ("agent-modified", "needs-human"):
        if label in labels:
            return f"it is labelled {label}"
    if not commits:
        return "it has no commits"
    for c in commits:
        sha: str = str(c.get("sha", ""))[:12]
        message: str = str((c.get("commit") or {}).get("message", ""))
        if AGENT_TRAILER.search(message):
            return f"commit {sha} carries an Agent-Session trailer (an agent wrote it)"
        login: str = str((c.get("author") or {}).get("login", ""))
        if login != BOT_LOGIN:
            return f"commit {sha} is not the train's (author {login or 'unknown'})"
    return ""


def _head_ok(head: str) -> bool:
    # FORK-ONLY(rehearsal-mode): the rehearsal's release PR too.
    return head == BUMP_BRANCH or RELEASE_BRANCH.fullmatch(head) is not None


def parse_open_pr_doc(text: str) -> dict[str, Any]:
    """The write job's open_pr output, checked field by field (OpenPrInputError otherwise)."""
    try:
        doc: Any = json.loads(text)
    except ValueError:
        raise OpenPrInputError("the open_pr output is not JSON") from None
    if not isinstance(doc, dict) or set(doc) != set(OPEN_PR_KEYS):
        raise OpenPrInputError(f"the open_pr output must be an object with exactly {', '.join(OPEN_PR_KEYS)}")
    if doc["action"] not in ("create", "reopen"):
        raise OpenPrInputError("action must be create or reopen")
    if not isinstance(doc["repo"], str) or not REPO_NAME.fullmatch(doc["repo"]) or ".." in doc["repo"]:
        raise OpenPrInputError("repo must be owner/name")
    if not isinstance(doc["head"], str) or not _head_ok(doc["head"]):
        raise OpenPrInputError(f"head must be {BUMP_BRANCH} or bot/release-X.Y.Z")
    if not isinstance(doc["head_sha"], str) or not SHA.fullmatch(doc["head_sha"]):
        raise OpenPrInputError("head_sha must be a 40-hex commit id")
    if not isinstance(doc["base"], str) or not BRANCH_NAME.fullmatch(doc["base"]):
        raise OpenPrInputError("base must be a branch name")
    number: Any = doc["number"]
    if not _int(number) or number < 0:
        raise OpenPrInputError("number must be a non-negative integer")
    if not isinstance(doc["title"], str) or not isinstance(doc["body"], str) or len(doc["body"]) > MAX_BODY:
        raise OpenPrInputError(f"title and body must be strings (a body of at most {MAX_BODY} characters)")
    if doc["action"] == "reopen":
        if number == 0 or doc["title"] or doc["body"]:
            raise OpenPrInputError("reopen names a PR number and no title or body")
    else:
        title: str = doc["title"]
        if number != 0 or not title.strip() or "\n" in title or "\r" in title or len(title) > MAX_TITLE:
            raise OpenPrInputError("create names no PR number and a one-line title")
    return doc


def open_pr(doc: dict[str, Any], api: Callable[..., Any], repo: str,
            sleep: Callable[[float], None] = time.sleep) -> dict[str, Any]:
    """Open the bot PR, or close and reopen it, with the PR token `api` holds, so its pull_request CI runs on its
    own. Refused for another repository, branch or base, a head that moved on, and a PR the train no longer owns."""
    if doc["repo"].lower() != repo.lower():
        raise Refused(f"open-pr: the doc names {doc['repo']}, not this repository {repo}")
    default: str = str(api("GET", f"/repos/{repo}")["default_branch"])
    if doc["base"] != default:
        raise Refused(f"open-pr: {doc['base']} is not the default branch {default}")
    head: str = doc["head"]
    if doc["action"] == "reopen":
        number: int = doc["number"]
        pr: dict[str, Any] = api("GET", f"/repos/{repo}/pulls/{number}")
        # GitHub reports a pushed head with a delay: give the write job's push up to HEAD_WAIT_S to show.
        waited: float = 0.0
        while str((pr.get("head") or {}).get("sha", "")) != doc["head_sha"] and waited < HEAD_WAIT_S:
            sleep(5.0)
            waited += 5.0
            pr = api("GET", f"/repos/{repo}/pulls/{number}")
        pr_head: dict[str, Any] = pr.get("head") or {}
        if pr.get("state") != "open":
            raise Refused(f"open-pr: PR #{number} is closed")
        if pr_head.get("ref") != head or str((pr_head.get("repo") or {}).get("full_name", "")).lower() != repo.lower() \
                or (pr.get("base") or {}).get("ref") != default:
            raise Refused(f"open-pr: PR #{number} is not this repository's {head} PR into {default}")
        if pr_head.get("sha") != doc["head_sha"]:
            raise Refused(f"open-pr: PR #{number}'s head moved to {str(pr_head.get('sha'))[:12]}")
        refusal: str = agent_refusal(pr, api("GET", f"/repos/{repo}/pulls/{number}/commits"))
        if refusal:
            raise Refused(f"open-pr: PR #{number}: {refusal}; its CI is a maintainer's to start")
        api("PATCH", f"/repos/{repo}/pulls/{number}", {"state": "closed"})
        api("PATCH", f"/repos/{repo}/pulls/{number}", {"state": "open"})
        return {"action": "reopen", "number": number, "url": str(pr.get("html_url", ""))}
    owner: str = repo.split("/", 1)[0]
    query: str = urllib.parse.urlencode({"head": f"{owner}:{head}", "state": "open"})
    if api("GET", f"/repos/{repo}/pulls?{query}"):
        raise Refused(f"open-pr: a PR from {head} is already open")
    compare: dict[str, Any] = api("GET", f"/repos/{repo}/compare/{urllib.parse.quote(default, safe='')}..."
                                         f"{urllib.parse.quote(head, safe='')}")
    commits: list[dict[str, Any]] = list(compare.get("commits") or [])
    if not commits or commits[-1].get("sha") != doc["head_sha"]:
        raise Refused(f"open-pr: {head} is not at {doc['head_sha'][:12]}")
    refusal = agent_refusal({}, commits)
    if refusal:
        raise Refused(f"open-pr: {head}: {refusal}")
    made: dict[str, Any] = api("POST", f"/repos/{repo}/pulls", {"title": doc["title"], "body": doc["body"],
                                                                "head": head, "base": default})
    return {"action": "create", "number": int(made["number"]), "url": str(made.get("html_url", ""))}


def _summary_line(text: str) -> None:
    print(text)
    path: str = os.environ.get("GITHUB_STEP_SUMMARY", "")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write(text + "\n")


def run_open_pr() -> int:
    """The open-pr job. It has no permissions of its own; the PR token (the caller's pr_token secret) is the only
    credential, and it is never printed."""
    text: str = os.environ.get("RT_OPEN_PR_DOC", "")
    if not text.strip():
        if os.environ.get("RT_OPEN_PR_FLAG", "") == "true":
            print("::error::The write job reported a PR to open but its open_pr output is empty (the runner drops an "
                  "output holding a masked value); nothing was opened.")
            return 1
        print("No PR to open.")
        return 0
    try:
        doc: dict[str, Any] = parse_open_pr_doc(text)
    except OpenPrInputError as e:
        print(f"::error::{e}; nothing was opened.")
        return 1
    token: str = os.environ.get("RT_PR_TOKEN", "").strip()
    if not token:
        print(f"::warning::No PR token (pr_token) is configured: {doc['head']}'s PR is left for a maintainer to open "
              "or to start its CI.")
        return 0
    api: Callable[..., Any] = github_api(token, os.environ.get("GITHUB_API_URL", "https://api.github.com"))
    try:
        out: dict[str, Any] = open_pr(doc, api, os.environ["GITHUB_REPOSITORY"])
    except (Refused, ApiError, KeyError, TypeError, ValueError, OSError) as e:
        print(f"::error::{type(e).__name__}: {e}"[:1000])
        return 1
    # The notify job's bump_pr_opened post: which PR, and whether it is new or updated.
    write_output("pr_number", str(out["number"]))
    write_output("pr_action", str(out["action"]))
    verb: str = "Opened" if out["action"] == "create" else "Closed and reopened"
    _summary_line(f"{verb} PR #{out['number']} ({doc['head']}) so its CI runs: {out['url']}")
    return 0


def parse_plan(text: str) -> dict[str, Any]:
    """The plan job's plan.json, checked field by field (Refused otherwise)."""
    try:
        plan: Any = json.loads(text)
    except ValueError:
        raise Refused("write: the plan is not JSON") from None
    if not isinstance(plan, dict) or set(plan) != set(PLAN_KEYS):
        raise Refused(f"write: the plan must have exactly {', '.join(PLAN_KEYS)}")
    kind: Any = plan["kind"]
    action: Any = plan["action"]
    if kind not in WRITE_PATHS or action not in ("create", "update", "comment"):
        raise Refused("write: kind must be bump or release, action create, update or comment")
    branch: Any = plan["branch"]
    # FORK-ONLY(rehearsal-mode): a release kind on its bot/release-X.Y.Z branch.
    if (kind == "bump" and branch != BUMP_BRANCH) or \
            (kind == "release" and not (isinstance(branch, str) and RELEASE_BRANCH.fullmatch(branch))):
        raise Refused(f"write: a {kind} is written only to {BUMP_BRANCH if kind == 'bump' else 'bot/release-X.Y.Z'}")
    for key in ("base_sha", "tip"):
        if not isinstance(plan[key], str) or not SHA.fullmatch(plan[key]):
            raise Refused(f"write: {key} must be a 40-hex commit id")
    if not isinstance(plan["lease"], str) or (plan["lease"] and not SHA.fullmatch(plan["lease"])):
        raise Refused("write: lease must be empty or a 40-hex commit id")
    number: Any = plan["number"]
    if not _int(number) or number < 0 or (action == "create") != (number == 0):
        raise Refused("write: create names no PR number, update and comment name one")
    for key, limit in (("title", MAX_TITLE), ("body", MAX_BODY), ("comment", MAX_BODY)):
        if not isinstance(plan[key], str) or len(plan[key]) > limit:
            raise Refused(f"write: {key} must be a string of at most {limit} characters")
    if action == "comment":
        if not COMMENT_MARKER.search(plan["comment"]) or plan["bundle_sha256"] or plan["bundle_bytes"] != 0:
            raise Refused("write: a comment carries its marker and no bundle")
        return plan
    if not plan["title"].strip() or "\n" in plan["title"] or "\r" in plan["title"]:
        raise Refused("write: the title must be one non-empty line")
    if not isinstance(plan["bundle_sha256"], str) or not SHA256.fullmatch(plan["bundle_sha256"]):
        raise Refused("write: bundle_sha256 must be 64 hex characters")
    size: Any = plan["bundle_bytes"]
    if not _int(size) or not 0 < size <= MAX_BUNDLE_BYTES:
        raise Refused(f"write: bundle_bytes must be between 1 and {MAX_BUNDLE_BYTES}")
    return plan


def _changed_paths(git_dir: Path, base: str, tip: str) -> list[str]:
    return [p for p in git(git_dir, "diff", "--name-only", "-z", "--no-renames", base, tip).stdout.split("\0") if p]


def push_bundle(ctx: Context, plan: dict[str, Any], data: bytes) -> str:
    """Push the plan's bundle to its bot branch: the bundle's size and sha256, its tip, a base on the default branch,
    only the kind's paths, only the Actions bot's commits without an agent trailer, and an exact lease on what the
    branch held when the plan read it. Returns the tip."""
    kind: str = plan["kind"]
    branch: str = plan["branch"]
    tip: str = plan["tip"]
    base: str = plan["base_sha"]
    verify_bundle(data, plan["bundle_bytes"], plan["bundle_sha256"])
    default_tip: str = ensure_clone(ctx)
    bundle: Path = ctx.workdir / f"{tip}.bundle"
    bundle.write_bytes(data)
    git(ctx.git_dir, "bundle", "verify", "--quiet", str(bundle))
    incoming: str = "refs/rt/incoming"
    git(ctx.git_dir, "fetch", "--quiet", "--no-tags", str(bundle), f"+refs/heads/{branch}:{incoming}")
    got: str = git(ctx.git_dir, "rev-parse", "--verify", f"{incoming}^{{commit}}").stdout.strip()
    if got != tip:
        raise Refused(f"write: the bundle's {branch} is {got[:12]}, not the plan's tip {tip[:12]}")
    if not _ancestor(ctx, base, tip) or not _ancestor(ctx, base, default_tip):
        raise Refused(f"write: the base {base[:12]} is not below both the tip and {ctx.default_branch}")
    problems: list[str] = guarded_changes(ctx.git_dir, base, tip)
    if problems:
        raise Refused(f"write: a {kind} may not change: {'; '.join(problems)}")
    allowed: frozenset[str] = WRITE_PATHS[kind]
    for path in _changed_paths(ctx.git_dir, base, tip):
        if path not in allowed:
            raise Refused(f"write: a {kind} may not change {path} (only {', '.join(sorted(allowed))})")
    log: str = git(ctx.git_dir, "log", "--format=%H%x1f%ae%x1f%B%x1e", f"{base}..{tip}").stdout
    for record in filter(None, (r.strip("\n") for r in log.split("\x1e"))):
        sha, email, message = (record.split("\x1f", 2) + ["", ""])[:3]
        if email != BOT_EMAIL or AGENT_TRAILER.search(message):
            raise Refused(f"write: commit {sha[:12]} is not the train's own")
    ref: str = f"refs/heads/{branch}"
    remote: str = _remote_head(ctx, ref)
    if remote != plan["lease"]:
        raise Refused(f"write: {branch} changed since the plan read it ({plan['lease'][:12] or 'absent'} -> "
                      f"{remote[:12] or 'absent'}); the next run replans")
    if remote != tip:
        git(ctx.git_dir, "push", "--porcelain", "--no-verify", "--no-follow-tags", f"--force-with-lease={ref}:{remote}",
            ctx.remote_url, f"{tip}:{ref}", token=ctx.token)
    ctx.pushed[branch] = tip
    return tip


def comment_once(ctx: Context, number: int, body: str) -> bool:
    """Post `body` on the bot PR unless a comment already carries its marker. Returns whether it posted."""
    marker = COMMENT_MARKER.search(body)
    if marker is None:
        raise Refused("write: a comment needs its marker")
    comments: Any = ctx.api("GET", f"/repos/{ctx.repo}/issues/{number}/comments?per_page=100")
    if any(marker.group(0) in str(c.get("body", "")) for c in comments if isinstance(c, dict)):
        return False
    do_comment({"kind": "comment", "number": number, "body": body}, ctx)
    return True


def write(plan: dict[str, Any], data: bytes, ctx: Context, has_pr_token: bool) -> dict[str, Any] | None:
    """The write job's work for one plan; the open-pr doc when the PR token should open or reopen the PR."""
    if plan["action"] == "comment":
        posted: bool = comment_once(ctx, plan["number"], plan["comment"])
        print(f"PR #{plan['number']}: {'commented' if posted else 'already commented'} on the newer release.")
        return None
    tip: str = push_bundle(ctx, plan, data)
    branch: str = plan["branch"]
    doc: dict[str, Any] = {"action": "create", "repo": ctx.repo, "head": branch, "head_sha": tip,
                           "base": ctx.default_branch, "number": 0, "title": plan["title"], "body": plan["body"]}
    if plan["action"] == "update":
        number: int = plan["number"]
        pr: dict[str, Any] = ctx.api("GET", f"/repos/{ctx.repo}/pulls/{number}")
        _own_bot_pr(pr, ctx)
        if (pr.get("head") or {}).get("ref") != branch or pr.get("state") != "open":
            raise Refused(f"write: PR #{number} is not the open {branch} PR")
        ctx.api("PATCH", f"/repos/{ctx.repo}/pulls/{number}", {"title": plan["title"], "body": plan["body"]})
        doc.update(action="reopen", number=number, title="", body="")
        if has_pr_token:
            return doc
        ctx.opened = {"number": number, "action": "update"}
        print(f"::notice::PR #{number} was updated; no PR token is configured, so a maintainer starts its CI.")
        return None
    if has_pr_token:
        return doc
    made: dict[str, Any] = ctx.api("POST", f"/repos/{ctx.repo}/pulls", {
        "title": plan["title"], "body": plan["body"], "head": branch, "base": ctx.default_branch})
    _own_bot_pr(made, ctx)
    ctx.opened = {"number": int(made["number"]), "action": "create"}
    print(f"::notice::Opened PR #{made['number']} with GITHUB_TOKEN (no PR token is configured): a maintainer "
          "starts its CI.")
    return None


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def run_write() -> int:
    plan_dir: Path = Path(os.environ["RT_PLAN_DIR"])
    plan_path: Path = plan_dir / "plan.json"
    want: str = os.environ.get("RT_PLAN_SHA256", "")
    if not SHA256.fullmatch(want) or not plan_path.is_file() or _sha256_file(plan_path) != want:
        print("::error::The plan artifact is missing or is not the plan job's (sha256); nothing was written.")
        return 1
    try:
        plan: dict[str, Any] = parse_plan(plan_path.read_text(encoding="utf-8"))
    except Refused as e:
        print(f"::error::{e}; nothing was written.")
        return 1
    bundle_path: Path = plan_dir / "branch.bundle"
    data: bytes = b""
    if plan["action"] != "comment":
        if not bundle_path.is_file() or bundle_path.stat().st_size > MAX_BUNDLE_BYTES:
            print("::error::The plan's bundle is missing; nothing was written.")
            return 1
        data = bundle_path.read_bytes()
    repo: str = os.environ["GITHUB_REPOSITORY"]
    token: str = os.environ["GITHUB_TOKEN"]
    api: Callable[..., Any] = github_api(token, os.environ.get("GITHUB_API_URL", "https://api.github.com"))
    default_branch: str = str(api("GET", f"/repos/{repo}")["default_branch"])
    with tempfile.TemporaryDirectory(prefix="release-train-", dir=os.environ.get("RUNNER_TEMP")) as tmp:
        ctx: Context = Context(repo=repo, default_branch=default_branch, token=token, mode=os.environ.get("RT_MODE", ""),
                               workdir=Path(tmp), api=api)
        try:
            doc: dict[str, Any] | None = write(plan, data, ctx, os.environ.get("RT_HAS_PR_TOKEN", "") == "true")
        except (Refused, ApiError, OSError, subprocess.SubprocessError, KeyError, ValueError) as e:
            print(f"::error::{type(e).__name__}: {e}"[:1000])
            return 1
    write_output("open_pr_flag", "true" if doc else "false")
    write_output("open_pr", _compact(doc) if doc else "")
    # The notify job's bump_pr_opened post for a PR this job opened or updated itself (open-pr then does not run).
    if ctx.opened:
        write_output("pr_number", str(ctx.opened["number"]))
        write_output("pr_action", str(ctx.opened["action"]))
    if plan["action"] != "comment":
        _summary_line(f"Pushed {plan['branch']} at {plan['tip'][:12]} ({plan['title']}).")
    return 0


# -- the rehearsal's build and publish jobs ---------------------------------------
# FORK-ONLY(rehearsal-mode): this section, for fork testing only (never upstream).


MANIFEST_KEYS: tuple[str, ...] = ("package", "version", "sha", "notes", "files")
DIST_NAME = re.compile(r"(?!\.)[A-Za-z0-9._+-]{1,200}")
MAX_DIST_BYTES = 500 * 1024 * 1024
MAX_DISTS = 10


def parse_manifest(text: str) -> dict[str, Any]:
    """The build job's manifest.json, checked field by field (Refused otherwise)."""
    try:
        doc: Any = json.loads(text)
    except ValueError:
        raise Refused("publish: the manifest is not JSON") from None
    if not isinstance(doc, dict) or set(doc) != set(MANIFEST_KEYS):
        raise Refused(f"publish: the manifest must have exactly {', '.join(MANIFEST_KEYS)}")
    if not isinstance(doc["package"], str) or not PACKAGE_NAME.fullmatch(doc["package"]):
        raise Refused("publish: package must be a package name")
    if not isinstance(doc["version"], str) or not STRICT_VERSION.fullmatch(doc["version"]):
        raise Refused("publish: version must be X.Y.Z")
    if not isinstance(doc["sha"], str) or not SHA.fullmatch(doc["sha"]):
        raise Refused("publish: sha must be a 40-hex commit id")
    if not isinstance(doc["notes"], str) or len(doc["notes"]) > 125000:
        raise Refused("publish: notes must be a string of at most 125000 characters")
    files: Any = doc["files"]
    if not isinstance(files, list) or not 0 < len(files) <= MAX_DISTS:
        raise Refused(f"publish: files must list 1 to {MAX_DISTS} dists")
    for f in files:
        if not isinstance(f, dict) or set(f) != {"name", "sha256", "size"} or not isinstance(f["name"], str) \
                or not DIST_NAME.fullmatch(f["name"]) or not isinstance(f["sha256"], str) \
                or not SHA256.fullmatch(f["sha256"]) or not _int(f["size"]) or not 0 < f["size"] <= MAX_DIST_BYTES:
            raise Refused("publish: each file is {name, sha256, size} with a plain file name")
    return doc


def _dist_prefix(package: str, version: str) -> str:
    return f"{re.sub(r'[-_.]+', '_', package).lower()}-{version}"


def publish(manifest: dict[str, Any], dist_dir: Path, ctx: Context,
            upload: Callable[[int, str, bytes], None]) -> dict[str, Any]:
    """Rehearsal: tag the merged release commit, create its prerelease and attach the dists (sdist and wheels) as
    assets, which downstream CI and bumps install from. Every dist is checked before anything is written."""
    version: str = manifest["version"]
    prefix: str = _dist_prefix(manifest["package"], version)
    blobs: dict[str, bytes] = {}
    for f in manifest["files"]:
        name: str = f["name"]
        if not (name.startswith(f"{prefix}-") and name.endswith(".whl")) and name != f"{prefix}.tar.gz":
            raise Refused(f"publish: {name} is not a dist of {manifest['package']} {version}")
    for f in manifest["files"]:
        data: bytes = (dist_dir / f["name"]).read_bytes()
        if len(data) != f["size"] or hashlib.sha256(data).hexdigest() != f["sha256"]:
            raise Refused(f"publish: {f['name']} changed since the build")
        blobs[f["name"]] = data
    if not any(n.endswith(".whl") for n in blobs) or not any(n.endswith(".tar.gz") for n in blobs):
        raise Refused("publish: a release needs an sdist and a wheel")
    action: dict[str, Any] = validate({"kind": "create_tag_and_prerelease", "id": "publish", "tag": version,
                                       "sha": manifest["sha"], "title": f"{version} {REHEARSAL_SUFFIX}",
                                       "notes": manifest["notes"]}, ctx)
    made: dict[str, Any] = do_create_tag_and_prerelease(action, ctx)
    release: dict[str, Any] = ctx.api("GET", f"/repos/{ctx.repo}/releases/tags/{version}")
    existing: dict[str, dict[str, Any]] = {str(a.get("name")): a for a in release.get("assets") or []}
    uploaded: list[str] = []
    for name, data in sorted(blobs.items()):
        there: dict[str, Any] | None = existing.get(name)
        if there is not None:
            digest: str = str(there.get("digest") or "")
            if digest != f"sha256:{hashlib.sha256(data).hexdigest()}":
                raise Refused(f"publish: the release already has an asset {name} that differs from this build")
            continue
        upload(int(release["id"]), name, data)
        uploaded.append(name)
    return {**made, "uploaded": uploaded}


def upload_asset(token: str, repo: str, base: str = "https://uploads.github.com") -> Callable[[int, str, bytes], None]:
    def call(release_id: int, name: str, data: bytes) -> None:
        url: str = f"{base}/repos/{repo}/releases/{release_id}/assets?{urllib.parse.urlencode({'name': name})}"
        req = urllib.request.Request(url, method="POST", data=data, headers={
            "Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
            "Content-Type": "application/octet-stream", "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "release-train-workflow"})
        try:
            with urllib.request.urlopen(req, timeout=300) as resp:  # noqa: S310 - the GitHub uploads API
                resp.read()
        except urllib.error.HTTPError as e:
            raise ApiError(e.code, f"POST release asset {name}: {e.read().decode(errors='replace')[:300]}") from None

    return call


def run_publish() -> int:
    dist_dir: Path = Path(os.environ["RT_DIST_DIR"])
    manifest_path: Path = dist_dir / "manifest.json"
    want: str = os.environ.get("RT_MANIFEST_SHA256", "")
    # FORK-ONLY(rehearsal-mode): the rehearsal publish (live mode publishes through the repository's own workflow).
    if os.environ.get("RT_MODE") != "rehearsal":
        print("::error::publish runs only in rehearsal mode (the repository's own Release: Publish publishes live)")
        return 1
    if not SHA256.fullmatch(want) or not manifest_path.is_file() or _sha256_file(manifest_path) != want:
        print("::error::The build manifest is missing or is not the build job's (sha256); nothing was published.")
        return 1
    repo: str = os.environ["GITHUB_REPOSITORY"]
    token: str = os.environ["GITHUB_TOKEN"]
    api: Callable[..., Any] = github_api(token, os.environ.get("GITHUB_API_URL", "https://api.github.com"))
    try:
        manifest: dict[str, Any] = parse_manifest(manifest_path.read_text(encoding="utf-8"))
        if manifest["version"] != os.environ.get("RT_VERSION") or manifest["sha"] != os.environ.get("RT_SHA"):
            raise Refused("publish: the manifest is not for the routed release")
        default_branch: str = str(api("GET", f"/repos/{repo}")["default_branch"])
        with tempfile.TemporaryDirectory(prefix="release-train-", dir=os.environ.get("RUNNER_TEMP")) as tmp:
            ctx: Context = Context(repo=repo, default_branch=default_branch, token=token, mode="rehearsal",
                                   workdir=Path(tmp), api=api)
            out: dict[str, Any] = publish(manifest, dist_dir, ctx, upload_asset(token, repo))
    except (Refused, ApiError, OSError, subprocess.SubprocessError, KeyError, ValueError) as e:
        print(f"::error::{type(e).__name__}: {e}"[:1000])
        return 1
    _summary_line(f"Published {manifest['package']} {manifest['version']}: {out['release_url']} "
                  f"(uploaded: {', '.join(out['uploaded']) or 'none, all present'}).")
    return 0


def _pyproject_name(repo_dir: Path) -> str:
    try:
        import tomllib
    except ImportError:  # Python 3.10 (local runs)
        import tomli as tomllib  # type: ignore[no-redef, unused-ignore]
    doc: dict[str, Any] = tomllib.loads((repo_dir / "pyproject.toml").read_text(encoding="utf-8"))
    return str(doc["project"]["name"])


def _latest_section(text: str) -> str:
    """get_latest_changelog.py: the text before the second `## ` header, less one character."""
    starts: list[int] = [m.start() for m in re.finditer(r"^##\s.*$", text, re.MULTILINE)]
    return text[: starts[1] - 1] if len(starts) > 1 else text


def run_build() -> int:
    """The build job: `uv build` of the merged release commit at the routed version. It holds no write permission; the
    publish job checks the manifest's sha256 (this job's output) and every dist again."""
    version: str = os.environ.get("RT_VERSION", "")
    sha: str = os.environ.get("RT_SHA", "")
    repo_dir: Path = Path(os.environ["RT_REPO_DIR"])
    out_dir: Path = Path(os.environ["RT_DIST_DIR"])
    if not STRICT_VERSION.fullmatch(version) or not SHA.fullmatch(sha):
        print("::error::build: the route names no X.Y.Z version and commit")
        return 1
    head: str = git(repo_dir / ".git", "rev-parse", "HEAD").stdout.strip()
    if head != sha:
        print(f"::error::build: the checkout is {head[:12]}, not the release commit {sha[:12]}")
        return 1
    package: str = _pyproject_name(repo_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    env: dict[str, str] = {**os.environ, "SETUPTOOLS_SCM_PRETEND_VERSION": version}
    proc = subprocess.run(["uv", "build", "--sdist", "--wheel", "--out-dir", str(out_dir)], cwd=repo_dir, env=env,
                          check=False, timeout=3600)
    if proc.returncode != 0:
        print(f"::error::build: uv build failed ({proc.returncode})")
        return 1
    prefix: str = _dist_prefix(package, version)
    files: list[dict[str, Any]] = [{"name": p.name, "sha256": _sha256_file(p), "size": p.stat().st_size}
                                   for p in sorted(out_dir.iterdir())
                                   if (p.name.startswith(f"{prefix}-") and p.suffix == ".whl")
                                   or p.name == f"{prefix}.tar.gz"]
    try:
        changelog: str = (repo_dir / "CHANGELOG.md").read_text(encoding="utf-8")
    except OSError:
        changelog = ""
    manifest: dict[str, Any] = {"package": package.lower(), "version": version, "sha": sha, "notes": _latest_section(changelog)[:125000],
                                  "files": files}
    try:
        parse_manifest(json.dumps(manifest))
    except Refused as e:
        print(f"::error::{e}")
        return 1
    path: Path = out_dir / "manifest.json"
    path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    write_output("manifest_sha256", _sha256_file(path))
    _summary_line(f"Built {', '.join(f['name'] for f in files)} for {package} {version}.")
    return 0


def dispatch_children(repos: frozenset[str], package: str, version: str, tokens: dict[str, str],
                      api_for: Callable[[str], Callable[..., Any]],
                      sleep: Callable[[float], None] = time.sleep,
                      mode: str = "") -> list[dict[str, Any]]:
    """After a release: release_train.yml of each of the caller's dispatch_repos on its default branch, each with its
    organization's token. The targets are the caller's committed input only, never another job's output."""
    if not STRICT_VERSION.fullmatch(version) or not PACKAGE_NAME.fullmatch(package):
        raise DispatchInputError("the release names no package and X.Y.Z version")
    return [_dispatch_one(repo, tokens, api_for, sleep, mode) for repo in sorted(repos)]


def run_dispatch_children() -> int:
    version: str = os.environ.get("RT_RELEASE_VERSION", "")
    package: str = os.environ.get("GITHUB_REPOSITORY", "").split("/", 1)[-1].lower()
    repos: frozenset[str] = parse_repos(os.environ.get("RT_DISPATCH_REPOS", ""))
    if not repos:
        print("No downstream dispatches (dispatch_repos is empty).")
        return 0
    tokens: dict[str, str] = {org: os.environ.get(env, "").strip() for org, env in DISPATCH_TOKEN_ENV.items()}
    base: str = os.environ.get("GITHUB_API_URL", "https://api.github.com")
    try:
        results: list[dict[str, Any]] = dispatch_children(repos, package, version, tokens,
                                                          lambda t: github_api(t, base),
                                                          # FORK-ONLY(fork-dispatch-orgs): the forks in rehearsal mode.
                                                          mode=os.environ.get("RT_MODE", ""))
    except DispatchInputError as e:
        print(f"::error::{e}; nothing was dispatched.")
        return 1
    lines: list[str] = ["## Downstream dispatches", "", "| repository | result |", "| --- | --- |"]
    for r in results:
        lines.append(f"| {r['repo']} | {r['outcome']}{': ' + r['error'] if r['error'] else ''} |")
        if not r["ok"]:
            print(f"::warning::dispatch of {r['repo']}: {r['outcome']}: {r['error']}")
    _summary_line("\n".join(lines))
    return 0


def run_release_bump() -> int:
    """Live mode: the repository's own Release: Bump on the default branch (GITHUB_TOKEN), unless its PR is open or
    a run of it is queued or in progress."""
    repo: str = os.environ["GITHUB_REPOSITORY"]
    api: Callable[..., Any] = github_api(os.environ["GITHUB_TOKEN"],
                                         os.environ.get("GITHUB_API_URL", "https://api.github.com"))
    try:
        # An unreadable repository or PR list fails the job with the API's answer, and dispatches nothing.
        default_branch: str = str(api("GET", f"/repos/{repo}")["default_branch"])
        ctx: Context = Context(repo=repo, default_branch=default_branch, token="", mode=os.environ.get("RT_MODE", ""),
                               workdir=Path("."), api=api)
        open_prs: Any = api("GET", f"/repos/{repo}/pulls?state=open&per_page=100")
        # Only this repository's own bump/* branch: a fork's PR from a branch of that name holds nothing.
        pending: list[str] = [str(p["head"]["ref"]) for p in open_prs if str(p["head"]["ref"]).startswith("bump/")
                              and ((p["head"].get("repo") or {}).get("full_name")) == repo]
        if pending:
            _summary_line(f"Release: Bump's PR {pending[0]} is open; no second release.")
            return 0
        # A Release: Bump run still queued or running has not opened its PR yet; a second dispatch would race it.
        for status in ("queued", "in_progress"):
            runs: Any = api("GET", f"/repos/{repo}/actions/workflows/release_bump.yml/runs?status={status}&per_page=1")
            if int(runs.get("total_count", 0)):
                _summary_line(f"A Release: Bump run is {status.replace('_', ' ')}; no second release.")
                return 0
        action: dict[str, Any] = validate({"kind": "dispatch_workflow", "id": "release-bump",
                                           "workflow": "release_bump.yml", "ref": default_branch, "inputs": {}}, ctx)
        do_dispatch_workflow(action, ctx)
    except (Refused, ApiError) as e:
        print(f"::error::{e}")
        return 1
    _summary_line(f"Dispatched Release: Bump on {default_branch}.")
    return 0


def _notice(text: str) -> None:
    escaped: str = text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    print(f"::notice::{escaped}")


def run_route() -> int:
    import rt_route

    repo: str = os.environ["GITHUB_REPOSITORY"]
    api: Callable[..., Any] = github_api(os.environ["GITHUB_TOKEN"],
                                         os.environ.get("GITHUB_API_URL", "https://api.github.com"))
    default_branch: str = str(api("GET", f"/repos/{repo}")["default_branch"])
    try:
        found = rt_route.route(
            os.environ.get("GITHUB_EVENT_NAME", ""), rt_route.event_payload(os.environ.get("GITHUB_EVENT_PATH", "")),
            repo=repo, default_branch=default_branch, ref=os.environ.get("GITHUB_REF", ""),
            mode=os.environ.get("RT_MODE", ""), release_input=os.environ.get("RT_RELEASE", ""),
            check_input=os.environ.get("RT_CHECK", ""), ci_workflow=os.environ.get("RT_CI_WORKFLOW", ""),
            api=api, release_branch=os.environ.get("RT_RELEASE_BRANCH", ""))
    except (ApiError, OSError, KeyError, TypeError, ValueError) as e:
        print(f"::error::route: {type(e).__name__}: {e}"[:1000])
        return 1
    for name, value in rt_route.outputs(found).items():
        write_output(name, value)
    if found.notice:
        _notice(f"Release train: {found.notice}")
    _summary_line(rt_route.summary(found, os.environ.get("RT_NODE", "")))
    return 0


GH_COMMANDS: dict[str, Callable[[], int]] = {
    "route": run_route, "write": run_write, "open-pr": run_open_pr,
    "dispatch-children": run_dispatch_children, "release-bump": run_release_bump,
    # FORK-ONLY(rehearsal-mode): the rehearsal's build and publish jobs.
    "build": run_build, "publish": run_publish}


def main(argv: list[str]) -> int:
    if len(argv) == 2 and argv[1] in GH_COMMANDS:
        return GH_COMMANDS[argv[1]]()
    if argv[1:] == ["plan"]:
        import rt_plan  # needs packaging: only the plan job installs it

        return rt_plan.run()
    print(f"usage: release_train.py plan | {' | '.join(GH_COMMANDS)}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    # The jobs run this file as a script, and the rt_* modules `import release_train`: without the alias that import
    # loads a second copy whose ApiError is another class, so their `except rt.ApiError` misses this script's errors
    # (a route's 404 for a not-yet-created tag failed the job instead of routing to publish).
    sys.modules.setdefault("release_train", sys.modules[__name__])
    sys.exit(main(sys.argv))
