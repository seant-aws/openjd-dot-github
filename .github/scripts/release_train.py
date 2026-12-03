#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# The repo side of the release train (reusable_release_train.yml). The train itself runs in AWS and holds no
# GitHub credential; this script asks it what to do and does the GitHub writes with the job's GITHUB_TOKEN.
#
#   python3 release_train.py run               the train job: GITHUB_TOKEN and the OIDC role only
#   python3 release_train.py dispatch          the dispatch job: the caller's dispatch tokens only (see below)
#   python3 release_train.py report-dispatch   the dispatch-report job: the OIDC role only
#
# The GitHub-first train (reusable_release_train_gh.yml) runs the commands of the section of that name near the end
# of this file (route, plan, write, open-pr, release-bump, build, publish, dispatch-children, fix, fix-poll); only
# `plan` imports a module that needs a dependency (packaging).
#
# One run:
#   0. Refuse unless the mode (the caller's RELEASE_TRAIN_MODE variable) is one of MODES, before anything else.
#   1. On workflow_run, stop unless the Release: Publish run that triggered it concluded success: a failed or
#      cancelled Publish released nothing, so the gateway is not asked (it would record the release and name the
#      downstream repositories to start). The workflow's job guard already skips such a run (and one for another
#      repository's commit or another branch) with a notice; this is the second check. The run warns with the
#      run's URL and conclusion and exits 0. The gateway has no phase for this, so no Slack post is made; the
#      warning is in the run's log and summary.
#   2. Refuse unless the job runs on the repository's default branch (a workflow_run run does: GitHub runs it from
#      the default branch, whichever branch the workflow it follows ran on).
#   3. Mint a GitHub OIDC ID token for the gateway's audience and invoke the gateway (an AWS Lambda function,
#      reached with the credentials the workflow's OIDC role gave this job, named by its function name or by its
#      full ARN when it lives in another account; an ARN is invoked in its own region) with {"phase": "plan"}. The
#      gateway learns the repository, ref and event from the signed token, not from anything sent here. Every
#      plan and wait request also carries "schedule" (the cron string of a schedule run, else empty) and
#      "weekly_enabled" (the caller's RELEASE_TRAIN_WEEKLY variable, else empty) for the planned weekly
#      release check; the gateway does not act on them yet.
#   4. Validate every returned action and execute it:
#        push                       fetch the default branch, download the git bundle from its presigned URL,
#                                   check its size and sha256, fetch it, check the tip, that the base is on the
#                                   default branch and that the diff touches no guarded path, then push only
#                                   refs/heads/bot/<name>, with an exact lease on what that branch holds now
#                                   (an action's `lease`, a fix train's gated head: the branch must be there)
#        open_or_update_pr          open the PR from that bot branch into the default branch (or update the open
#                                   one), add the train's labels, wait until GitHub reports the pushed head
#        pr_status                  read a bot PR's state (merge detection)
#        create_tag_and_prerelease  an annotated X.Y.Z tag on a commit reachable from the default branch, and a
#                                   prerelease GitHub Release (rehearsal mode only, with the rehearsal title only; in
#                                   live mode the repository's own release workflow tags and releases)
#        comment                    a comment on a bot PR
#        dispatch_workflow          live mode only: the repository's own Release: Bump (release_bump.yml) on the
#                                   default branch, with GITHUB_TOKEN (a workflow_dispatch in the job's own repository)
#      Actions of one request run in order; after a failure the rest of that request is skipped.
#      The GitHub-first fix jobs (Context.fix) accept only FIX_KINDS, and only for bot/rt-bump (see _fix_phase).
#   5. Report the results with {"phase": "report"}.
#   6. Wait while the gateway says a train of this repository is busy (a step is running, or a gate this run just
#      answered has not re-run yet): ask again with {"phase": "wait"} every POLL_S seconds and do the actions it
#      hands out, up to the wait limit (wait_minutes). The next handoff of a train this run started or advanced
#      thus reaches this same run, so nothing has to dispatch the repository and no runner sits idle between
#      trains. A run that hits the limit stops; the next
#      event (a merge's push, a dispatch) or the daily schedule picks the train up. Before it ends, a run that
#      waited polls for releases once more (a train that finished may have deferred one).
#   7. Write the downstream repositories the gateway asked to dispatch (fan-out after a release) to the job's
#      outputs (GITHUB_OUTPUT) for the dispatch job: only the fields it reads (DISPATCH_TARGET_KEYS) of at most
#      MAX_DISPATCH_TARGETS targets, and the gateway's allowlist.
#
# The dispatch job (a job of its own, so only it receives the caller's dispatch tokens: steps of one job share
# its filesystem, so an earlier step of the train job could have replaced this script before a token-holding step
# of the same job ran it; the dispatch job has no permissions and runs nothing but a fresh checkout of this
# workflow's own commit and this script): it first parses the train job's output strictly (parse_dispatch_doc)
# and fails, dispatching nothing, if anything in it is off. Then for each target, check that the repository is in
# both the gateway's allowlist and the caller's own hard-coded list (dispatch_repos, from the caller's committed
# workflow, never from the train job), that the workflow is release_train.yml and the ref that repository's
# default branch, then POST /repos/<owner>/<repo>/actions/workflows/release_train.yml/dispatches and nothing else.
# There is one token per GitHub organization (DISPATCH_TOKEN_ENV), chosen by the target's owner: a target owned
# by any other account is refused, and a target whose organization has no token skips with a notice (the
# downstream repository's daily run picks the release up). A target never gets another organization's token.
# Its outcomes go to its job output; the dispatch-report job (the OIDC role, no dispatch token) parses them as
# strictly and reports them with {"phase": "dispatched"}.
#
# Nothing here checks out or executes repository code: the bundle is fetched into a bare repository and only
# inspected with git plumbing. The GITHUB_TOKEN reaches git only through the environment of the one fetch or
# push that needs it, and no token, ID token or presigned URL is ever printed.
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

KINDS = frozenset({"push", "open_or_update_pr", "pr_status", "create_tag_and_prerelease", "comment",
                   "dispatch_workflow"})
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
# The only labels the train asks for, with how they are created when missing.
LABELS = {"agent-modified": ("d93f0b", "Contains commits written by the release train's fix agent; needs human review"),
          "needs-human": ("b60205", "The release train's fix agent could not finish; a person must complete this PR")}
DISPATCHABLE = frozenset({"release_bump.yml"})
# What a GitHub-first fix job (Context.fix) may do: the fix train writes only its bump PR's branch.
FIX_KINDS = frozenset({"push", "open_or_update_pr", "pr_status", "comment"})
# Release: Bump's one input (the repositories' release_bump.yml).
BUMP_INPUTS: dict[str, frozenset[str]] = {"force_version_bump": frozenset({"", "patch", "minor", "major"})}
# The fan-out: the one workflow of a downstream repository the dispatch step may start.
FANOUT_WORKFLOW = "release_train.yml"
# The organizations a fan-out target may belong to (owner, lower case: GitHub owners are case-insensitive), each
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
# What the dispatch job accepts from the train job's output (parse_dispatch_doc) and the report job from the
# dispatch job's (parse_dispatch_results). Both are job outputs, so as untrusted as anything a step of the job that
# wrote them could change: each is checked field by field before it is used.
MAX_DISPATCH_TARGETS = 20
MAX_ALLOWED_REPOS = 100
DISPATCH_TARGET_KEYS: tuple[str, ...] = ("key", "repo", "workflow", "ref")
DISPATCH_RESULT_KEYS: tuple[str, ...] = ("key", "ok", "status", "outcome", "error")
DISPATCH_OUTCOMES = frozenset({"dispatched", "refused", "no-token", "failed"})
# A fan-out target's repository: one of the two organizations' (case-insensitive, as GitHub owners are).
# The name may not be only dots: GitHub has no such repository, and "." or ".." would change the API path.
DISPATCH_TARGET_REPO = re.compile(r"(?:OpenJobDescription|aws-deadline)/(?!\.+$)[A-Za-z0-9._-]{1,100}", re.IGNORECASE)
# A fan-out claim, DISPATCH#release#<owner>/<repo>#<package>#<version>[#<train>], split for the checks below.
CLAIM_PARTS = re.compile(r"DISPATCH#release#([^#]*)#([^#]*)#([^#]*)(?:#(.*))?", re.DOTALL)
PACKAGE_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,99}", re.ASCII)
STRICT_VERSION = re.compile(r"[0-9]{1,9}\.[0-9]{1,9}\.[0-9]{1,9}", re.ASCII)
TRAIN_SUFFIX = re.compile(r"[A-Za-z0-9-]{1,80}", re.ASCII)
BRANCH_NAME = re.compile(r"(?!-)(?!.*\.\.)[A-Za-z0-9._/-]{1,100}(?<![./])")
CLAIM_KEY = re.compile(r"DISPATCH#release#[A-Za-z0-9-]{1,39}/[A-Za-z0-9._-]{1,100}#[A-Za-z0-9._:-]{1,100}#"
                       r"[0-9A-Za-z.+-]{1,40}(#[A-Za-z0-9-]{1,80})?")
# The gateway: a function name (resolved in the AWS role's own account and region) or a full function ARN, which
# names its account and region (the gateway may live in another account than the role).
GATEWAY_NAME = re.compile(r"[A-Za-z0-9_-]{1,64}")
GATEWAY_ARN = re.compile(r"arn:aws[a-z-]*:lambda:([a-z]{2}(?:-[a-z]+)+-[0-9]):([0-9]{12}):function:[A-Za-z0-9_-]{1,64}"
                         r"(?::[A-Za-z0-9$_-]{1,128})?")
# An AWS account id as it appears in AWS CLI errors (ARNs, "account 123456789012"); redacted before printing.
ACCOUNT_ID = re.compile(r"(?<![0-9A-Za-z])[0-9]{12}(?![0-9A-Za-z])")
POLL_S = 20.0
MAX_WAIT_S = 65 * 60.0
MAX_GATEWAY_FAILURES = 3
ID_TOKEN_ATTEMPTS = 3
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
    download: Callable[[str, int], bytes]
    remote_url: str = ""
    # Sent with every planning request (plan, wait) for the train's planned weekly release check: the cron string
    # of a schedule run (empty for other events) and the caller's RELEASE_TRAIN_WEEKLY variable (empty if unset).
    # The gateway ignores both for now.
    schedule: str = ""
    weekly_enabled: str = ""
    sleep: Callable[[float], None] = time.sleep
    # A GitHub-first fix job: only FIX_KINDS on bot/rt-bump, an agent push only of Agent-Session commits on its lease,
    # and the PR labelled agent-modified before that push.
    fix: bool = False
    pushed: dict[str, str] = field(default_factory=dict)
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


def _sha(action: dict[str, Any], key: str) -> str:
    value: str = _str(action, key, 40)
    if not SHA.fullmatch(value):
        raise Refused(f"{action.get('kind')}: {key} must be a 40-hex commit id")
    return value


def _bot(action: dict[str, Any]) -> str:
    branch: str = _str(action, "branch", 200)
    if not BOT_BRANCH.fullmatch(branch) or ".." in branch or branch.endswith("."):
        raise Refused(f"{action.get('kind')}: refusing branch {branch!r}: only bot/* branches are written")
    return branch


def _number(action: dict[str, Any]) -> int:
    value: Any = action.get("number")
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise Refused(f"{action.get('kind')}: number must be a positive integer")
    return value


def _fix_phase(action: dict[str, Any]) -> None:
    """A fix job's narrower allowlist: FIX_KINDS only, and the branch actions only for bot/rt-bump (Refused otherwise).
    A fix job holds contents and pull-requests write, so the generic set (any bot/* branch, a rehearsal tag and
    prerelease) is not its to use."""
    kind: str = str(action.get("kind"))
    if kind not in FIX_KINDS:
        raise Refused(f"{kind}: a fix may do only {', '.join(sorted(FIX_KINDS))}")
    if kind in ("push", "open_or_update_pr", "pr_status") and action.get("branch") != BUMP_BRANCH:
        raise Refused(f"{kind}: a fix may write only {BUMP_BRANCH}, not {str(action.get('branch'))[:200]!r}")
    if kind == "push" and "lease" not in action:
        # The agent's commits sit on the bump the train gated; without that head there is nothing to check them on.
        raise Refused("push: a fix push needs the lease (the bump head its commits sit on)")


def validate(action: Any, ctx: Context) -> dict[str, Any]:
    """The action if this script may perform it in this repository; Refused otherwise."""
    if not isinstance(action, dict):
        raise Refused("an action must be an object")
    kind: Any = action.get("kind")
    if kind not in KINDS:
        raise Refused(f"unknown action kind {kind!r}")
    if not isinstance(action.get("id"), str) or not ACTION_ID.fullmatch(action["id"]):
        raise Refused(f"{kind}: bad action id")
    if ctx.fix:
        _fix_phase(action)
    if kind == "push":
        _bot(action)
        _sha(action, "tip")
        _sha(action, "base_sha")
        url: str = _str(action, "bundle_url", 4096)
        host: str = urllib.parse.urlsplit(url).hostname or ""
        if not url.startswith("https://") or not (host.endswith(".amazonaws.com") and ".s3" in f".{host}"):
            raise Refused("push: the bundle URL must be an https S3 URL")
        if not SHA256.fullmatch(_str(action, "bundle_sha256", 64)):
            raise Refused("push: bundle_sha256 must be 64 hex characters")
        if "lease" in action:
            _sha(action, "lease")
        size: Any = action.get("bundle_bytes")
        if not isinstance(size, int) or isinstance(size, bool) or not 0 < size <= MAX_BUNDLE_BYTES:
            raise Refused(f"push: bundle_bytes must be between 1 and {MAX_BUNDLE_BYTES}")
    elif kind == "open_or_update_pr":
        _bot(action)
        if _str(action, "base", 200) != ctx.default_branch:
            raise Refused(f"open_or_update_pr: base must be the default branch {ctx.default_branch}, "
                          f"not {action['base']!r}")
        title: str = _str(action, "title", MAX_TITLE)
        if not title.strip() or "\n" in title:
            raise Refused("open_or_update_pr: the title must be one non-empty line")
        _str(action, "body", MAX_BODY)
        labels: Any = action.get("labels", [])
        if not isinstance(labels, list) or any(label not in LABELS for label in labels):
            raise Refused(f"open_or_update_pr: labels must be among {sorted(LABELS)}")
    elif kind == "pr_status":
        _number(action)
        _bot(action)
        _sha(action, "tip")
    elif kind == "create_tag_and_prerelease":
        # FORK-ONLY(rehearsal-mode): the rehearsal's own tag and prerelease.
        if ctx.mode != "rehearsal":
            raise Refused("create_tag_and_prerelease: only in rehearsal mode (in live mode the repository's own "
                          "release workflow tags and releases)")
        tag: str = _str(action, "tag", 40)
        if not RELEASE_TAG.fullmatch(tag):
            raise Refused(f"create_tag_and_prerelease: refusing tag {tag!r}: only X.Y.Z")
        _sha(action, "sha")
        title = _str(action, "title", MAX_TITLE)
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
            raise Refused("dispatch_workflow: only in live mode (a rehearsal releases through the train's own PR)")
        if _str(action, "ref", 200) != ctx.default_branch:
            raise Refused(f"dispatch_workflow: only on the default branch {ctx.default_branch}, not {action['ref']!r}")
        inputs: Any = action.get("inputs", {})
        if not isinstance(inputs, dict) or any(k not in BUMP_INPUTS or v not in BUMP_INPUTS[k] for k, v in inputs.items()):
            raise Refused(f"dispatch_workflow: inputs may be only force_version_bump in "
                          f"{sorted(BUMP_INPUTS['force_version_bump'])}")
    return action


def verify_bundle(data: bytes, size: int, sha256: str) -> None:
    if len(data) != size:
        raise Refused(f"push: the bundle has {len(data)} bytes, not the {size} the train wrote")
    actual: str = hashlib.sha256(data).hexdigest()
    if actual != sha256:
        raise Refused(f"push: bundle sha256 mismatch ({actual[:12]}, expected {sha256[:12]})")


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

    One job can wait an hour across several handoffs while people merge the train's PRs, so the branch is
    fetched again on every call (incrementally, into the same repository); only the init is done once."""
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


def do_push(action: dict[str, Any], ctx: Context) -> dict[str, Any]:
    branch: str = action["branch"]
    tip: str = action["tip"]
    base: str = action["base_sha"]
    default_tip: str = ensure_clone(ctx)
    data: bytes = ctx.download(action["bundle_url"], int(action["bundle_bytes"]))
    verify_bundle(data, int(action["bundle_bytes"]), action["bundle_sha256"])
    bundle: Path = ctx.workdir / f"{tip}.bundle"
    bundle.write_bytes(data)
    git(ctx.git_dir, "bundle", "verify", "--quiet", str(bundle))
    incoming: str = "refs/rt/incoming"
    git(ctx.git_dir, "fetch", "--quiet", "--no-tags", str(bundle), f"+refs/heads/{branch}:{incoming}")
    got: str = git(ctx.git_dir, "rev-parse", "--verify", f"{incoming}^{{commit}}").stdout.strip()
    if got != tip:
        raise Refused(f"push: the bundle's {branch} is {got[:12]}, not the train's tip {tip[:12]}")
    if not _ancestor(ctx, base, tip) or not _ancestor(ctx, base, default_tip):
        raise Refused(f"push: the base {base[:12]} is not below both the tip and {ctx.default_branch}")
    problems: list[str] = guarded_changes(ctx.git_dir, base, tip)
    if problems:
        raise Refused(f"push: refusing {branch}: {'; '.join(problems)}")
    lease: str = str(action.get("lease") or "")
    if ctx.fix:
        _agent_commits_only(ctx, lease, tip)
    ref: str = f"refs/heads/{branch}"
    remote: str = _remote_head(ctx, ref)
    pushed: bool = remote != tip
    if pushed and lease and remote != lease:
        # A fix train's commits sit on the bump it gated (the lease): a branch rebuilt since is not replaced.
        raise Refused(f"push: {branch} is at {remote[:12] or '(absent)'}, not the lease {lease[:12]}")
    if pushed and ctx.fix:
        # Labelled before the agent's commits land: the CI run they cause, and every route after it, see an
        # agent-modified PR (no PR token, no second fix). The push itself is this job's GITHUB_TOKEN's.
        _label_bump_pr_agent_modified(ctx)
    if pushed:
        # Exact lease on what the branch holds now (absent, or an earlier train's push): nothing else is replaced.
        git(ctx.git_dir, "push", "--porcelain", "--no-verify", "--no-follow-tags", f"--force-with-lease={ref}:{remote}",
            ctx.remote_url, f"{tip}:{ref}", token=ctx.token)
    ctx.pushed[branch] = tip
    return {"branch": branch, "sha": tip, "pushed": pushed}


def _agent_commits_only(ctx: Context, lease: str, tip: str) -> None:
    """A fix push adds only the agent's commits, each with an Agent-Session trailer, on top of the lease (the bump the
    train gated; base..lease is the train's own bump, which carries none)."""
    if not lease or lease == tip or not _ancestor(ctx, lease, tip):
        raise Refused(f"push: a fix push must add the agent's commits on top of the lease {lease[:12] or '(none)'}")
    log: str = git(ctx.git_dir, "log", "--format=%H%x1f%(trailers:key=Agent-Session,valueonly)%x1e",
                   f"{lease}..{tip}").stdout
    for record in filter(None, (r.strip("\n") for r in log.split("\x1e"))):
        sha, trailer = (record.split("\x1f", 1) + [""])[:2]
        if not trailer.strip():
            raise Refused(f"push: commit {sha[:12]} has no Agent-Session trailer "
                          "(a fix pushes only the agent's commits)")


def _label_bump_pr_agent_modified(ctx: Context) -> None:
    query: str = urllib.parse.urlencode({"head": f"{ctx.owner}:{BUMP_BRANCH}", "state": "open"})
    found: Any = ctx.api("GET", f"/repos/{ctx.repo}/pulls?{query}")
    own: list[dict[str, Any]] = [p for p in found if isinstance(p, dict)
                                 and (p.get("head") or {}).get("ref") == BUMP_BRANCH
                                 and ((p.get("head") or {}).get("repo") or {}).get("full_name") == ctx.repo] \
        if isinstance(found, list) else []
    if not own:
        raise Refused(f"push: no open {BUMP_BRANCH} PR of {ctx.repo} to label agent-modified; nothing is pushed")
    _ensure_label("agent-modified", ctx)
    ctx.api("POST", f"/repos/{ctx.repo}/issues/{own[0]['number']}/labels", {"labels": ["agent-modified"]})


def _pr_out(pr: dict[str, Any]) -> dict[str, Any]:
    merged: bool = bool(pr.get("merged") or pr.get("merged_at"))
    return {"number": int(pr["number"]), "url": str(pr["html_url"]),
            "state": "merged" if merged else str(pr.get("state", "")), "merged": merged,
            "merge_sha": str(pr.get("merge_commit_sha") or "") if merged else "",
            "head_sha": str(pr["head"]["sha"]), "base": str(pr["base"]["ref"]),
            "labels": [str(label["name"]) for label in pr.get("labels", [])]}


def _own_bot_pr(pr: dict[str, Any], ctx: Context) -> None:
    head: dict[str, Any] = pr.get("head") or {}
    if (head.get("repo") or {}).get("full_name") != ctx.repo or not BOT_BRANCH.fullmatch(str(head.get("ref", ""))):
        raise Refused(f"PR #{pr.get('number')} is not a bot/* PR of {ctx.repo}")


def _ensure_label(name: str, ctx: Context) -> None:
    try:
        ctx.api("GET", f"/repos/{ctx.repo}/labels/{urllib.parse.quote(name)}")
    except ApiError as e:
        if e.status != 404:
            raise
        color, description = LABELS[name]
        try:
            ctx.api("POST", f"/repos/{ctx.repo}/labels", {"name": name, "color": color, "description": description})
        except ApiError as again:
            if again.status != 422:  # created meanwhile
                raise


def do_open_or_update_pr(action: dict[str, Any], ctx: Context) -> dict[str, Any]:
    branch: str = action["branch"]
    query: str = urllib.parse.urlencode({"head": f"{ctx.owner}:{branch}", "state": "open"})
    found: list[dict[str, Any]] = ctx.api("GET", f"/repos/{ctx.repo}/pulls?{query}")
    fields: dict[str, Any] = {"title": action["title"], "body": action["body"]}
    if found:
        pr: dict[str, Any] = found[0]
        if pr["base"]["ref"] != action["base"]:
            raise Refused(f"open PR #{pr['number']} targets {pr['base']['ref']}, not {action['base']}")
        pr = ctx.api("PATCH", f"/repos/{ctx.repo}/pulls/{pr['number']}", fields)
    else:
        pr = ctx.api("POST", f"/repos/{ctx.repo}/pulls", {**fields, "head": branch, "base": action["base"]})
    _own_bot_pr(pr, ctx)
    labels: list[str] = list(action.get("labels", []))
    if labels:
        for label in labels:
            _ensure_label(label, ctx)
        ctx.api("POST", f"/repos/{ctx.repo}/issues/{pr['number']}/labels", {"labels": labels})
    # GitHub reports a pushed head with a delay; the train records the PR only at the head it pushed.
    want: str = ctx.pushed.get(branch, "")
    waited: float = 0.0
    while True:
        pr = ctx.api("GET", f"/repos/{ctx.repo}/pulls/{pr['number']}")
        if not want or pr["head"]["sha"] == want or waited >= HEAD_WAIT_S:
            return _pr_out(pr)
        ctx.sleep(5.0)
        waited += 5.0


def do_pr_status(action: dict[str, Any], ctx: Context) -> dict[str, Any]:
    pr: dict[str, Any] = ctx.api("GET", f"/repos/{ctx.repo}/pulls/{action['number']}")
    _own_bot_pr(pr, ctx)
    if pr["head"]["ref"] != action["branch"]:
        raise Refused(f"PR #{action['number']} is from {pr['head']['ref']}, not {action['branch']}")
    return _pr_out(pr)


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
    if ctx.fix and pr["head"]["ref"] != BUMP_BRANCH:
        raise Refused(f"comment: PR #{action['number']} is from {pr['head']['ref']}, not {BUMP_BRANCH}")
    made: dict[str, Any] = ctx.api("POST", f"/repos/{ctx.repo}/issues/{action['number']}/comments",
                                   {"body": action["body"]})
    return {"url": str(made.get("html_url", ""))}


def do_dispatch_workflow(action: dict[str, Any], ctx: Context) -> dict[str, Any]:
    # The repository's own Release: Bump, with this job's GITHUB_TOKEN: a workflow_dispatch in the job's own
    # repository is the one event that token may start. It opens the bump/X.Y.Z release PR.
    ctx.api("POST", f"/repos/{ctx.repo}/actions/workflows/{action['workflow']}/dispatches",
            {"ref": action["ref"], "inputs": dict(action.get("inputs", {}))})
    return {"workflow": action["workflow"], "ref": action["ref"], "dispatched": True}


HANDLERS: dict[str, Callable[[dict[str, Any], Context], dict[str, Any]]] = {
    "push": do_push, "open_or_update_pr": do_open_or_update_pr, "pr_status": do_pr_status,
    "create_tag_and_prerelease": do_create_tag_and_prerelease, "comment": do_comment,
    "dispatch_workflow": do_dispatch_workflow}


def execute(actions: list[Any], ctx: Context) -> list[dict[str, Any]]:
    """Run the actions in order; after a failure, the rest of that action's request is skipped."""
    results: list[dict[str, Any]] = []
    failed: set[str] = set()
    for raw in actions:
        group: str = str(raw.get("id", "")).rsplit("|", 1)[0] if isinstance(raw, dict) else ""
        if group in failed:
            continue
        try:
            action: dict[str, Any] = validate(raw, ctx)
            results.append({"id": action["id"], "ok": True, "outputs": HANDLERS[action["kind"]](action, ctx)})
        except (Refused, ApiError, OSError, subprocess.SubprocessError, KeyError, ValueError) as e:
            failed.add(group)
            results.append({"id": str(raw.get("id", "")) if isinstance(raw, dict) else "", "ok": False,
                            "error": f"{type(e).__name__}: {e}"[:1000]})
    return results


# -- GitHub and AWS ---------------------------------------------------------------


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


def download(url: str, limit: int) -> bytes:
    with urllib.request.urlopen(url, timeout=60) as resp:  # noqa: S310 - an https S3 URL (validate())
        data: bytes = resp.read(limit + 1)
    return data


class GatewayError(Exception):
    pass


def id_token(audience: str, sleep: Callable[[float], None] = time.sleep) -> str:
    """A fresh OIDC ID token for the gateway. The runner's token service sometimes answers 5xx or drops the
    connection: that is retried, and a token that still does not arrive is a GatewayError, which the wait loop
    retries like a failed gateway call (and which ends the run with an error, not a traceback)."""
    url: str = os.environ["ACTIONS_ID_TOKEN_REQUEST_URL"]
    sep: str = "&" if "?" in url else "?"
    req = urllib.request.Request(f"{url}{sep}audience={urllib.parse.quote(audience)}", headers={
        "Authorization": f"bearer {os.environ['ACTIONS_ID_TOKEN_REQUEST_TOKEN']}"})
    reason: str = ""
    for attempt in range(1, ID_TOKEN_ATTEMPTS + 1):
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:  # noqa: S310 - the runner's token service
                value: str = json.loads(resp.read())["value"]
        except urllib.error.HTTPError as e:
            if e.code < 500:
                raise GatewayError(f"no OIDC ID token: HTTP {e.code}") from None
            reason = f"HTTP {e.code}"
        except (urllib.error.URLError, TimeoutError) as e:
            reason = type(e).__name__
        else:
            print(f"::add-mask::{value}")
            return value
        if attempt < ID_TOKEN_ATTEMPTS:
            sleep(2.0 * attempt)
    raise GatewayError(f"no OIDC ID token after {ID_TOKEN_ATTEMPTS} attempts: {reason}")


def redact_account_ids(text: str) -> str:
    """Text from AWS for the public log, with every account id replaced. ::add-mask:: hides only the accounts
    this job registered (the role's, via configure-aws-credentials, and the gateway's, via mask_gateway), not
    any other account an AWS error may name."""
    return ACCOUNT_ID.sub("***", text)


def mask_gateway(function: str) -> None:
    """Mask a gateway ARN and its account id for the rest of the job (including the dispatch step's env). The
    run step's own env is masked by configure-aws-credentials when the gateway is in the role's account."""
    arn = GATEWAY_ARN.fullmatch(function)
    if arn:
        print(f"::add-mask::{function}")
        print(f"::add-mask::{arn.group(2)}")


def gateway_target(function: str) -> list[str]:
    """The AWS CLI arguments that name the gateway: an ARN is invoked in the region it names, a bare name in the
    region the job's AWS credentials were configured for."""
    arn = GATEWAY_ARN.fullmatch(function)
    if arn:
        return ["--function-name", function, "--region", arn.group(1)]
    if GATEWAY_NAME.fullmatch(function):
        return ["--function-name", function]
    raise GatewayError(f"the gateway must be a Lambda function name or ARN, not {function[:200]!r}")


def invoke(function: str, payload: dict[str, Any], workdir: Path) -> dict[str, Any]:
    """Invoke the gateway with the AWS CLI; the payload (it holds an ID token) stays in a private file."""
    target: list[str] = gateway_target(function)
    src: Path = workdir / "gateway-in.json"
    out: Path = workdir / "gateway-out.json"
    fd: int = os.open(src, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(payload, f)
    try:
        proc = subprocess.run(["aws", "lambda", "invoke", *target, "--cli-binary-format",
                               "raw-in-base64-out", "--payload", f"fileb://{src}", str(out)],
                              capture_output=True, text=True, check=False, timeout=120)
    finally:
        src.unlink(missing_ok=True)
    if proc.returncode != 0:
        raise GatewayError(f"aws lambda invoke failed: {redact_account_ids(proc.stderr.strip())[-500:]}")
    meta: dict[str, Any] = json.loads(proc.stdout or "{}")
    reply: dict[str, Any] = json.loads(out.read_text() or "{}")
    out.unlink(missing_ok=True)
    if meta.get("FunctionError"):
        refusal: str = redact_account_ids(str(reply.get("errorMessage", "error")))
        raise GatewayError(f"the gateway refused: {refusal[:500]}")
    return reply


def _summary(plan: dict[str, Any], results: list[dict[str, Any]]) -> str:
    lines: list[str] = ["## Release train", "", f"Mode: `{plan.get('mode', '')}`; node: `{plan.get('node', '')}`", ""]
    if plan.get("started"):
        lines += [f"Started: {', '.join(f'`{s}`' for s in plan['started'])}", ""]
    if plan.get("deferred"):
        lines += [f"Deferred (a train is open): {', '.join(f'`{s}`' for s in plan['deferred'].values())}", ""]
    for note in plan.get("notes", []):
        lines.append(f"- {note}")
    if results:
        lines += ["", "| action | result |", "| --- | --- |"]
        kinds: dict[str, str] = {str(a.get("id")): str(a.get("kind")) for a in plan.get("actions", [])}
        for r in results:
            what: str = "ok" if r["ok"] else f"failed: {r.get('error', '')}"
            lines.append(f"| {kinds.get(r['id'], '?')} `{r['id']}` | {what.replace('|', '/')} |")
    else:
        lines += ["", "Nothing to do."]
    return "\n".join(lines) + "\n"


@dataclass
class Conversation:
    """What one run did: its first plan, every action result, the fan-out it collected and why it stopped."""

    plan: dict[str, Any]
    results: list[dict[str, Any]] = field(default_factory=list)
    replies: list[dict[str, Any]] = field(default_factory=list)
    allowed: list[str] = field(default_factory=list)
    targets: list[dict[str, Any]] = field(default_factory=list)
    waits: int = 0
    ended: str = ""
    failed: bool = False


def _mask_urls(plan: dict[str, Any]) -> None:
    for action in plan.get("actions", []):
        if isinstance(action, dict) and isinstance(action.get("bundle_url"), str):
            print(f"::add-mask::{action['bundle_url']}")


def converse(ctx: Context, call: Callable[[dict[str, Any]], dict[str, Any]], *, wait_s: float, poll_s: float = POLL_S,
             now: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep,
             first: dict[str, Any] | None = None, repoll: bool = True) -> Conversation:
    """Plan, act, report, then wait for the next handoff while the gateway says a train here is busy.

    `call` sends one payload to the gateway (the ID token is added by the caller). GatewayError from the first
    plan or a report propagates; during the wait, MAX_GATEWAY_FAILURES failures in a row end it.

    `first` replaces the opening {"phase": "plan"} request (the GitHub-first train opens with {"phase": "fix"} or
    {"phase": "wait"}, and its gateway refuses plan); `repoll=False` drops the closing plan request too."""
    deadline: float = now() + max(0.0, min(wait_s, MAX_WAIT_S))
    weekly: dict[str, str] = {"schedule": ctx.schedule, "weekly_enabled": ctx.weekly_enabled}
    plan: dict[str, Any] = call(first if first is not None else {"phase": "plan", "mode": ctx.mode, **weekly})
    conv: Conversation = Conversation(plan=plan)
    after: str = ""
    # A fix reply names the train it started (or found): until that train has a ledger, the gateway counts it busy
    # only while the run names it in `advanced`, so the first wait already carries it.
    advanced: list[str] = [str(plan["train_id"])] if isinstance(plan.get("train_id"), str) and plan["train_id"] else []
    repolled: bool = False
    failures: int = 0
    while True:
        _mask_urls(plan)
        actions: list[Any] = list(plan.get("actions", []))
        results: list[dict[str, Any]] = execute(actions, ctx)
        conv.results += results
        moved: bool = False
        if results:
            reply: dict[str, Any] = call({"phase": "report", "results": results})
            conv.replies.append(reply)
            moved = bool(reply.get("advanced"))
            if moved:
                # Only a report that moved a train dates the gates it answered; a pr_status read moves nothing.
                after = str(reply.get("at") or after)
            advanced = list(dict.fromkeys([*advanced, *[str(t) for t in reply.get("advanced", [])]]))
        advanced = list(dict.fromkeys([*advanced, *[str(t) for t in plan.get("started", [])]]))
        dispatch: dict[str, Any] = dict(plan.get("dispatch") or {})
        conv.allowed = sorted(set(conv.allowed) | {str(r) for r in dispatch.get("allowed", [])})
        known: set[str] = {str(t.get("key")) for t in conv.targets}
        conv.targets += [t for t in dispatch.get("targets", []) if isinstance(t, dict) and str(t.get("key")) not in known]
        # The plan's busy predates this report: a train it just advanced is asked about again before the run ends.
        busy: bool = bool((plan.get("wait") or {}).get("busy")) or moved
        if not busy:
            if conv.waits and not repolled and repoll:
                # A train that finished while this run waited may have deferred a release: poll once more.
                repolled = True
                plan = call({"phase": "plan", "mode": ctx.mode, "after": after, "advanced": advanced[-50:], **weekly})
                continue
            conv.ended = "nothing to wait for"
            break
        if now() + poll_s > deadline:
            conv.ended = f"the wait limit was reached ({(plan.get('wait') or {}).get('reason') or 'busy'}); " \
                         "the next event or the daily run picks it up"
            break
        sleep(poll_s)
        conv.waits += 1
        try:
            plan = call({"phase": "wait", "mode": ctx.mode, "after": after, "advanced": advanced[-50:], **weekly})
            failures = 0
        except GatewayError as e:
            failures += 1
            if failures >= MAX_GATEWAY_FAILURES:
                conv.ended, conv.failed = f"the gateway failed {failures} times while waiting: {e}", True
                break
            plan = {"actions": [], "wait": {"busy": True}, "dispatch": {}}
    return conv


def dispatch_output(conv: Conversation) -> dict[str, Any]:
    """The train job's output for the dispatch job: the gateway's allowlist and, of the first MAX_DISPATCH_TARGETS
    targets (the dispatch step always took only those), only the fields the dispatch job reads."""
    return {"allowed": list(conv.allowed),
            "targets": [{k: t.get(k) for k in DISPATCH_TARGET_KEYS} for t in conv.targets[:MAX_DISPATCH_TARGETS]]}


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
    # ensure_ascii: one line of plain ASCII whatever the gateway's strings hold.
    return json.dumps(value, separators=(",", ":"), ensure_ascii=True)


# FORK-ONLY(rehearsal-dispatch-targets): the caller's RELEASE_TRAIN_REHEARSAL_DISPATCH_TARGETS.
def rehearsal_dispatch_targets(mode: str, text: str) -> list[dict[str, Any]]:
    """Fork testing only: the extra fan-out targets of a rehearsal run (the objects of a JSON list); none otherwise."""
    if mode != "rehearsal" or not text.strip():
        return []
    try:
        extra: Any = json.loads(text)
    except ValueError:
        print("::warning::RELEASE_TRAIN_REHEARSAL_DISPATCH_TARGETS is not JSON; no extra targets")
        return []
    targets: list[dict[str, Any]] = [t for t in extra if isinstance(t, dict)] if isinstance(extra, list) else []
    if targets:
        print(f"::notice::rehearsal: {len(targets)} extra fan-out target(s) from RELEASE_TRAIN_REHEARSAL_DISPATCH_TARGETS")
    return targets


def skipped_trigger() -> str:
    """Why this run must not ask the gateway: the workflow_run it follows (Release: Publish) did not succeed. Empty
    for any other event, and for a successful Publish. The workflow passes only the run's conclusion and URL."""
    if os.environ.get("GITHUB_EVENT_NAME") != "workflow_run":
        return ""
    conclusion: str = os.environ.get("RT_TRIGGER_CONCLUSION", "")
    if conclusion == "success":
        return ""
    url: str = os.environ.get("RT_TRIGGER_RUN_URL", "") or "(unknown run)"
    return (f"Release: Publish run {url} concluded {conclusion or 'without a conclusion'}; the release train records "
            "no release and dispatches no downstream repositories.")


def run() -> int:
    mask_gateway(os.environ.get("RT_GATEWAY_FUNCTION", ""))
    mode: str = os.environ.get("RT_MODE", "")
    if mode not in MODES:
        print(f"::error::unknown release train mode {mode!r}: only {', '.join(repr(m) for m in sorted(MODES))} runs")
        return 1
    skipped: str = skipped_trigger()
    if skipped:
        print(f"::warning::{skipped}")
        summary_file: str = os.environ.get("GITHUB_STEP_SUMMARY", "")
        if summary_file:
            with open(summary_file, "a", encoding="utf-8") as f:
                f.write(f"{skipped}\n")
        return 0
    repo: str = os.environ["GITHUB_REPOSITORY"]
    token: str = os.environ["GITHUB_TOKEN"]
    function: str = os.environ["RT_GATEWAY_FUNCTION"]
    audience: str = os.environ["RT_GATEWAY_AUDIENCE"]
    api: Callable[..., Any] = github_api(token, os.environ.get("GITHUB_API_URL", "https://api.github.com"))
    default_branch: str = str(api("GET", f"/repos/{repo}")["default_branch"])
    if os.environ.get("GITHUB_REF") != f"refs/heads/{default_branch}":
        print(f"::error::the release train runs only on the default branch {default_branch}")
        return 1
    try:
        wait_s: float = float(os.environ.get("RT_WAIT_MINUTES") or "60") * 60.0
    except ValueError:
        wait_s = 3600.0
    with tempfile.TemporaryDirectory(prefix="release-train-", dir=os.environ.get("RUNNER_TEMP")) as tmp:
        workdir: Path = Path(tmp)

        def call(payload: dict[str, Any]) -> dict[str, Any]:
            return invoke(function, {**payload, "id_token": id_token(audience)}, workdir)

        ctx: Context = Context(repo=repo, default_branch=default_branch, token=token, mode=mode, workdir=workdir,
                               api=api, download=download, schedule=os.environ.get("RT_SCHEDULE", ""),
                               weekly_enabled=os.environ.get("RT_WEEKLY_ENABLED", ""))
        try:
            conv: Conversation = converse(ctx, call, wait_s=wait_s)
        except GatewayError as e:
            print(f"::error::{e}")
            return 1
    # FORK-ONLY(rehearsal-dispatch-targets): the extra targets below.
    # Fork testing only: a rehearsal may add fan-out targets (the caller's RELEASE_TRAIN_REHEARSAL_DISPATCH_TARGETS
    # variable, a JSON list) so the dispatch job can be exercised without a fresh rehearsal publish. They are not
    # checked here on purpose: the dispatch job's own checks are what such a run tests.
    conv.targets += rehearsal_dispatch_targets(mode, os.environ.get("RT_REHEARSAL_DISPATCH_TARGETS", ""))
    # The fan-out for the dispatch job, which alone has the dispatch tokens (this job never sees them).
    write_output("dispatch", "true" if conv.targets else "false")
    write_output("dispatch_doc", _compact(dispatch_output(conv)))
    text: str = _summary(conv.plan, conv.results)
    text += f"\nWaited {conv.waits} time(s); {conv.ended}. Downstream dispatches: {len(conv.targets)}.\n"
    print(text)
    for reply in conv.replies:
        print(json.dumps({k: reply.get(k) for k in ("approved", "failed", "ignored")}))
    summary_path: str = os.environ.get("GITHUB_STEP_SUMMARY", "")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as f:
            f.write(text)
    for r in conv.results:
        if not r["ok"]:
            print(f"::warning::{r['id']}: {r.get('error', '')}")
    if conv.failed:
        print(f"::warning::{conv.ended}")
    return 0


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


def _dispatch_one(target: dict[str, Any], tokens: dict[str, str], allowed: set[str], caller_repos: frozenset[str],
                  api_for: Callable[[str], Callable[..., Any]], sleep: Callable[[float], None],
                  mode: str = "") -> dict[str, Any]:
    key: str = str(target.get("key", ""))
    repo: str = str(target.get("repo", ""))
    out: dict[str, Any] = {"key": key, "repo": repo, "ok": False, "status": 0, "outcome": "refused", "error": ""}
    ref: str = str(target.get("ref", ""))
    if not CLAIM_KEY.fullmatch(key) or not REPO_NAME.fullmatch(repo) or ".." in repo \
            or target.get("workflow") != FANOUT_WORKFLOW or not BRANCH_NAME.fullmatch(ref):
        out["error"] = f"a dispatch may start only {FANOUT_WORKFLOW} of an owner/repo on a branch"
        return out
    org: str = dispatch_org(repo, mode)
    if org not in DISPATCH_TOKEN_ENV:
        out["error"] = f"{repo} is owned by neither OpenJobDescription nor aws-deadline"
        return out
    if repo not in allowed or repo not in caller_repos:
        out["error"] = f"{repo} is not in both the gateway's allowlist and this repository's dispatch_repos"
        return out
    # Only this organization's token: a missing one skips the target, never falling back to the other's.
    token: str = tokens.get(org, "")
    if not token:
        out.update(outcome="no-token", error=f"no dispatch token is configured for {DISPATCH_ORG_NAMES[org]}")
        return out
    api: Callable[..., Any] = api_for(token)
    try:
        default: str = str(api("GET", f"/repos/{repo}")["default_branch"])
    except (ApiError, KeyError, TypeError) as e:
        out.update(outcome="failed", status=getattr(e, "status", 0), error=f"reading {repo}: {type(e).__name__}")
        return out
    if default != ref:
        out["error"] = f"{ref} is not {repo}'s default branch {default}"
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


def dispatch(doc: dict[str, Any], tokens: dict[str, str], caller_repos: frozenset[str],
             api_for: Callable[[str], Callable[..., Any]], sleep: Callable[[float], None] = time.sleep,
             mode: str = "") -> list[dict[str, Any]]:
    """Dispatch each fan-out target the run collected with its organization's token (`tokens`, keyed by the
    lower-case owner); one result per target, never naming a token."""
    allowed: set[str] = {str(r) for r in doc.get("allowed", [])}
    targets: list[Any] = [t for t in doc.get("targets", []) if isinstance(t, dict)][:MAX_DISPATCH_TARGETS]
    return [_dispatch_one(t, tokens, allowed, caller_repos, api_for, sleep, mode) for t in targets]


class DispatchInputError(ValueError):
    """A job output the dispatch or report job will not use: it fails that job before anything is sent."""


def _claim_problem(key: str, repo: str) -> str:
    """Why `key` is not a fan-out claim for `repo` (DISPATCH#release#<repo>#<package>#<version>[#<train>]), or ""."""
    parts: re.Match[str] | None = CLAIM_PARTS.fullmatch(key)
    if parts is None:
        return "is not a fan-out claim key"
    named, package, version, train = parts.groups()
    if named != repo:
        return "does not name its repository"
    if not PACKAGE_NAME.fullmatch(package):
        return f"has a bad package name (want {PACKAGE_NAME.pattern})"
    if not STRICT_VERSION.fullmatch(version):
        return "has a version that is not X.Y.Z"
    if train is not None and not TRAIN_SUFFIX.fullmatch(train):
        return f"has a bad claim train suffix (want {TRAIN_SUFFIX.pattern})"
    # The parts above are each narrower than this; it stays as the same check _dispatch_one makes.
    if not CLAIM_KEY.fullmatch(key):
        return "is not a fan-out claim key"
    return ""


def parse_dispatch_doc(text: str, mode: str = "") -> dict[str, Any]:
    """The train job's dispatch_doc output, checked field by field: an object with exactly "allowed" (at most
    MAX_ALLOWED_REPOS owner/repo names) and "targets" (at most MAX_DISPATCH_TARGETS objects with exactly the string
    keys DISPATCH_TARGET_KEYS: a claim key naming its repository with a package name and an X.Y.Z version, a
    repository of OpenJobDescription or aws-deadline, release_train.yml, a branch name). Raises DispatchInputError
    for anything else; the caller's own dispatch_repos and the targets' default branches are checked per target
    after this, as before."""
    try:
        doc: Any = json.loads(text)
    except ValueError:
        raise DispatchInputError("the train job's dispatch output is not JSON") from None
    if not isinstance(doc, dict) or set(doc) != {"allowed", "targets"} or not isinstance(doc["allowed"], list) \
            or not isinstance(doc["targets"], list):
        raise DispatchInputError('the dispatch output must be an object with exactly the lists "allowed" and "targets"')
    allowed: list[Any] = doc["allowed"]
    if len(allowed) > MAX_ALLOWED_REPOS or not all(isinstance(r, str) and REPO_NAME.fullmatch(r) for r in allowed):
        raise DispatchInputError(f'"allowed" must be at most {MAX_ALLOWED_REPOS} owner/repo names')
    targets: list[Any] = doc["targets"]
    if len(targets) > MAX_DISPATCH_TARGETS:
        raise DispatchInputError(f"the dispatch output may name at most {MAX_DISPATCH_TARGETS} targets, "
                                 f"not {len(targets)}")
    seen: set[str] = set()
    for i, target in enumerate(targets):
        if not isinstance(target, dict) or set(target) != set(DISPATCH_TARGET_KEYS) \
                or not all(isinstance(target[k], str) for k in DISPATCH_TARGET_KEYS):
            raise DispatchInputError(f"target {i} must be an object with exactly the string keys "
                                     f"{', '.join(DISPATCH_TARGET_KEYS)}")
        repo: str = target["repo"]
        # FORK-ONLY(fork-dispatch-orgs): in rehearsal mode the seant-aws forks of FORK_DISPATCH_ORGS too, and no
        # other seant-aws repository.
        fork: bool = mode == "rehearsal" and repo.lower() in FORK_DISPATCH_ORGS
        if not (DISPATCH_TARGET_REPO.fullmatch(repo) or fork) or ".." in repo:
            raise DispatchInputError(f"target {i}: the repository must be OpenJobDescription/<name> or "
                                     "aws-deadline/<name> with a name of letters, digits, '.', '_' and '-'")
        problem: str = _claim_problem(target["key"], repo)
        if problem:
            raise DispatchInputError(f"target {i}: its claim {problem}")
        if target["workflow"] != FANOUT_WORKFLOW:
            raise DispatchInputError(f"target {i}: the workflow must be {FANOUT_WORKFLOW}")
        if not BRANCH_NAME.fullmatch(target["ref"]):
            raise DispatchInputError(f"target {i}: the ref must be a branch name")
        if target["key"] in seen:
            raise DispatchInputError(f"target {i}: its claim is named twice")
        seen.add(target["key"])
    return {"allowed": allowed, "targets": targets}


def run_dispatch() -> int:
    """The dispatch job: the only code that sees the dispatch tokens. It reads the train job's output and the
    caller's dispatch_repos from env (never interpolated into a script) and talks to GitHub only."""
    # The train job writes no fan-out after a failed Publish; this guards against an output from anything else.
    if skipped_trigger():
        print("No downstream dispatches: the Release: Publish run this follows did not succeed.")
        return 0
    text: str = os.environ.get("RT_DISPATCH_DOC", "")
    mode: str = os.environ.get("RT_MODE", "")
    if not text.strip():
        # The runner silently drops a job output that holds a masked value, so a fan-out the train job reported
        # can arrive here empty. That is a failure, not "nothing to dispatch".
        if os.environ.get("RT_DISPATCH_FLAG", "") == "true":
            print("::error::The train job reported downstream dispatches but its dispatch_doc output is empty, most "
                  "likely because the runner dropped it for holding a masked value; nothing was dispatched.")
            return 1
        print("No downstream dispatches.")
        return 0
    try:
        doc: dict[str, Any] = parse_dispatch_doc(text, mode)
    except DispatchInputError as e:
        print(f"::error::{e}; nothing was dispatched.")
        return 1
    if not doc["targets"]:
        print("No downstream dispatches.")
        return 0
    tokens: dict[str, str] = {org: os.environ.get(env, "").strip() for org, env in DISPATCH_TOKEN_ENV.items()}
    base: str = os.environ.get("GITHUB_API_URL", "https://api.github.com")
    results: list[dict[str, Any]] = dispatch(doc, tokens, parse_repos(os.environ.get("RT_DISPATCH_REPOS", "")),
                                             lambda t: github_api(t, base), mode=mode)
    for org in sorted({dispatch_org(r["repo"], mode) for r in results if r["outcome"] == "no-token"}):
        print(f"::notice::No dispatch token is configured for {DISPATCH_ORG_NAMES[org]}: its downstream "
              "repositories are not dispatched; their daily release-train run picks the release up.")
    lines: list[str] = ["## Downstream dispatches", "", "| repository | result |", "| --- | --- |"]
    for r in results:
        lines.append(f"| {r['repo']} | {r['outcome']}{': ' + r['error'] if r['error'] else ''} |")
        if not r["ok"] and r["outcome"] != "no-token":
            print(f"::warning::dispatch of {r['repo']}: {r['outcome']}: {r['error']}")
    text = "\n".join(lines) + "\n"
    print(text)
    summary_path: str = os.environ.get("GITHUB_STEP_SUMMARY", "")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as f:
            f.write(text)
    # The report job records these with the gateway; this job has no OIDC token or AWS credential to do it.
    write_output("results", _compact([{k: r[k] for k in DISPATCH_RESULT_KEYS} for r in results]))
    return 0


def parse_dispatch_results(text: str) -> list[dict[str, Any]]:
    """The dispatch job's results output, checked field by field: a list of at most MAX_DISPATCH_TARGETS objects
    with exactly DISPATCH_RESULT_KEYS. Raises DispatchInputError for anything else."""
    try:
        results: Any = json.loads(text)
    except ValueError:
        raise DispatchInputError("the dispatch job's results output is not JSON") from None
    if not isinstance(results, list):
        raise DispatchInputError("the dispatch results must be a list")
    if len(results) > MAX_DISPATCH_TARGETS:
        raise DispatchInputError(f"the dispatch results may hold at most {MAX_DISPATCH_TARGETS} entries")
    for i, r in enumerate(results):
        if not isinstance(r, dict) or set(r) != set(DISPATCH_RESULT_KEYS):
            raise DispatchInputError(f"result {i} must be an object with exactly the keys {', '.join(DISPATCH_RESULT_KEYS)}")
        if not isinstance(r["key"], str) or not CLAIM_KEY.fullmatch(r["key"]):
            raise DispatchInputError(f"result {i}: the key is not a fan-out claim key")
        if not isinstance(r["ok"], bool):
            raise DispatchInputError(f"result {i}: ok must be true or false")
        if type(r["status"]) is not int or not 0 <= r["status"] <= 599:
            raise DispatchInputError(f"result {i}: status must be an HTTP status or 0")
        if r["outcome"] not in DISPATCH_OUTCOMES:
            raise DispatchInputError(f"result {i}: outcome must be one of {', '.join(sorted(DISPATCH_OUTCOMES))}")
        if not isinstance(r["error"], str) or len(r["error"]) > 1000:
            raise DispatchInputError(f"result {i}: error must be a string of at most 1000 characters")
    return results


def run_dispatch_report() -> int:
    """The dispatch-report job: the dispatch job's results to the gateway, with this job's OIDC role."""
    mask_gateway(os.environ.get("RT_GATEWAY_FUNCTION", ""))
    text: str = os.environ.get("RT_DISPATCH_RESULTS", "")
    if not text.strip():
        print("No downstream dispatches to record.")
        return 0
    try:
        results: list[dict[str, Any]] = parse_dispatch_results(text)
    except DispatchInputError as e:
        print(f"::error::{e}; nothing was recorded.")
        return 1
    with tempfile.TemporaryDirectory(prefix="release-train-", dir=os.environ.get("RUNNER_TEMP")) as tmp:
        try:
            invoke(os.environ["RT_GATEWAY_FUNCTION"], {
                "phase": "dispatched", "id_token": id_token(os.environ["RT_GATEWAY_AUDIENCE"]),
                "results": results}, Path(tmp))
        except GatewayError as e:
            print(f"::warning::the dispatch results were not recorded: {e}")
    return 0


# -- the GitHub-first release train (reusable_release_train_gh.yml) -----------------
#
# Normal releases run in GitHub Actions only: these commands are its jobs (see that workflow for which job holds what).
# AWS is asked only when a bump PR's CI fails, and then only to run the fix agent (the gateway's fix phase).
#   route               the route job: what the event runs (rt_route.py), as job outputs
#   plan                the plan job (rt_plan.py; needs packaging): a bump or release commit as a git bundle artifact
#   write               the write job: the bundle, checked, pushed to bot/rt-bump or bot/release-X.Y.Z with the
#                       lease the plan saw; the open PR retitled; a doc for open-pr
#   open-pr             the open-pr job: the only code that sees the PR token; opens the PR, or closes and reopens
#                       it, so its CI runs on its own. Never for a PR the fix agent or a person has touched.
#   release-bump        live mode: the repository's own Release: Bump (GITHUB_TOKEN)
#   build               the build job: sdist and wheel(s) of the merged release commit, with a manifest
#   publish             the publish job (rehearsal): tag, prerelease and the dists as its assets
#   dispatch-children   the dispatch job: release_train.yml of each dispatch_repos repository (dispatch tokens)
#   fix, fix-poll       the fix jobs: the gateway's fix phase for a failed bump-PR CI run, then the existing wait /
#                       report handoff loop; fix-poll only waits, for fix trains that outlived their run
# Shared with the gateway path: validate, verify_bundle, git, guarded_changes, ensure_clone, do_comment,
# do_create_tag_and_prerelease, do_dispatch_workflow, execute, converse, invoke, id_token, _dispatch_one.

BUMP_BRANCH = "bot/rt-bump"
RELEASE_BRANCH = re.compile(r"bot/release-([0-9]{1,9}\.[0-9]{1,9}\.[0-9]{1,9})")
BOT_LOGIN = "github-actions[bot]"
BOT_EMAIL = "41898282+github-actions[bot]@users.noreply.github.com"
AGENT_TRAILER = re.compile(r"^Agent-Session:", re.MULTILINE)
# What a bot branch of each kind may change (on top of guarded_changes' refusals).
WRITE_PATHS: dict[str, frozenset[str]] = {"bump": frozenset({"pyproject.toml", "rust-bindings/Cargo.toml", "Cargo.lock"}),
                                          "release": frozenset({"CHANGELOG.md"})}
OPEN_PR_KEYS: tuple[str, ...] = ("action", "repo", "head", "head_sha", "base", "number", "title", "body")
PLAN_KEYS: tuple[str, ...] = ("kind", "action", "branch", "base_sha", "tip", "lease", "number", "title", "body",
                              "comment", "bundle_sha256", "bundle_bytes")
MANIFEST_KEYS: tuple[str, ...] = ("package", "version", "sha", "notes", "files")
DIST_NAME = re.compile(r"(?!\.)[A-Za-z0-9._+-]{1,200}")
MAX_DIST_BYTES = 500 * 1024 * 1024
MAX_DISTS = 10
COMMENT_MARKER = re.compile(r"<!-- release-train: [^\n]{1,300}? -->")
POSITIVE_INT = re.compile(r"[1-9][0-9]{0,11}")


class OpenPrInputError(ValueError):
    """The write job's open_pr output, refused before the PR token is used."""


def _int(value: Any) -> bool:
    return type(value) is int


def agent_refusal(pr: dict[str, Any], commits: list[dict[str, Any]]) -> str:
    """Why a bot PR is no longer the train's own (it must not get the PR token, nor the fix agent), or ""."""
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
            return f"commit {sha} carries an Agent-Session trailer (the fix agent wrote it)"
        login: str = str((c.get("author") or {}).get("login", ""))
        if login != BOT_LOGIN:
            return f"commit {sha} is not the train's (author {login or 'unknown'})"
    return ""


def _head_ok(head: str) -> bool:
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
        print(f"::notice::PR #{number} was updated; no PR token is configured, so a maintainer starts its CI.")
        return None
    if has_pr_token:
        return doc
    made: dict[str, Any] = ctx.api("POST", f"/repos/{ctx.repo}/pulls", {
        "title": plan["title"], "body": plan["body"], "head": branch, "base": ctx.default_branch})
    _own_bot_pr(made, ctx)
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
                               workdir=Path(tmp), api=api, download=download)
        try:
            doc: dict[str, Any] | None = write(plan, data, ctx, os.environ.get("RT_HAS_PR_TOKEN", "") == "true")
        except (Refused, ApiError, OSError, subprocess.SubprocessError, KeyError, ValueError) as e:
            print(f"::error::{type(e).__name__}: {e}"[:1000])
            return 1
    write_output("open_pr_flag", "true" if doc else "false")
    write_output("open_pr", _compact(doc) if doc else "")
    if plan["action"] != "comment":
        _summary_line(f"Pushed {plan['branch']} at {plan['tip'][:12]} ({plan['title']}).")
    return 0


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
                                   workdir=Path(tmp), api=api, download=download)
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


def fix_request(mode: str, pr: str, head_sha: str, run_id: str) -> dict[str, Any]:
    """The gateway's fix request: identifiers only (the gateway re-reads and re-checks everything itself)."""
    if mode not in MODES:
        raise Refused(f"fix: unknown mode {mode!r}")
    if not POSITIVE_INT.fullmatch(pr) or not POSITIVE_INT.fullmatch(run_id) or not SHA.fullmatch(head_sha):
        raise Refused("fix: the route names no PR number, head commit and CI run id")
    return {"phase": "fix", "mode": mode, "pr": int(pr), "head_sha": head_sha, "ci_run_id": int(run_id)}


def fix_notice(conv: Conversation) -> str:
    """The job annotation for a fix the gateway refused (its PR or CI run did not check out): a notice, since the
    job did what it should; a malformed request or a refused token raises GatewayError instead and fails the job."""
    if str(conv.plan.get("status", "")) != "refused":
        return ""
    return f"::notice::fix refused: {str(conv.plan.get('reason') or 'no reason given')[:500]}"


def _run_fix(first_of: Callable[[str], dict[str, Any]]) -> int:
    mask_gateway(os.environ.get("RT_GATEWAY_FUNCTION", ""))
    mode: str = os.environ.get("RT_MODE", "")
    try:
        first: dict[str, Any] = first_of(mode)
    except Refused as e:
        print(f"::error::{e}")
        return 1
    repo: str = os.environ["GITHUB_REPOSITORY"]
    token: str = os.environ["GITHUB_TOKEN"]
    function: str = os.environ["RT_GATEWAY_FUNCTION"]
    audience: str = os.environ["RT_GATEWAY_AUDIENCE"]
    api: Callable[..., Any] = github_api(token, os.environ.get("GITHUB_API_URL", "https://api.github.com"))
    default_branch: str = str(api("GET", f"/repos/{repo}")["default_branch"])
    if os.environ.get("GITHUB_REF") != f"refs/heads/{default_branch}":
        print(f"::error::the release train runs only on the default branch {default_branch}")
        return 1
    try:
        wait_s: float = float(os.environ.get("RT_WAIT_MINUTES") or "60") * 60.0
    except ValueError:
        wait_s = 3600.0
    with tempfile.TemporaryDirectory(prefix="release-train-", dir=os.environ.get("RUNNER_TEMP")) as tmp:
        workdir: Path = Path(tmp)

        def call(payload: dict[str, Any]) -> dict[str, Any]:
            return invoke(function, {**payload, "id_token": id_token(audience)}, workdir)

        # fix=True: only the fix allowlist (FIX_KINDS on bot/rt-bump), pushed with this job's GITHUB_TOKEN.
        ctx: Context = Context(repo=repo, default_branch=default_branch, token=token, mode=mode, workdir=workdir,
                               api=api, download=download, fix=True)
        try:
            conv: Conversation = converse(ctx, call, wait_s=wait_s, first=first, repoll=False)
        except GatewayError as e:
            print(f"::error::{e}")
            return 1
    status: str = str(conv.plan.get("status", ""))
    reason: str = str(conv.plan.get("reason", ""))
    text: str = _summary(conv.plan, conv.results)
    text += f"\nFix train: {status or 'polled'}{': ' + reason if reason else ''}. Waited {conv.waits} time(s); {conv.ended}.\n"
    print(text)
    summary_path: str = os.environ.get("GITHUB_STEP_SUMMARY", "")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as f:
            f.write(text)
    notice: str = fix_notice(conv)
    if notice:
        print(notice)
    for r in conv.results:
        if not r["ok"]:
            print(f"::warning::{r['id']}: {r.get('error', '')}")
    if conv.failed:
        print(f"::warning::{conv.ended}")
    return 0


def run_fix() -> int:
    """The fix job: a failed CI run of the bump PR, to the gateway's fix phase, then the handoff loop."""
    return _run_fix(lambda mode: fix_request(mode, os.environ.get("RT_FIX_PR", ""),
                                             os.environ.get("RT_FIX_HEAD_SHA", ""), os.environ.get("RT_FIX_RUN_ID", "")))


def run_fix_poll() -> int:
    """The fix-poll job (daily): the handoffs of fix trains that outlived the run that started them."""
    def first(mode: str) -> dict[str, Any]:
        if mode not in MODES:
            raise Refused(f"fix-poll: unknown mode {mode!r}")
        return {"phase": "wait", "mode": mode, "after": "", "advanced": [], "schedule": "", "weekly_enabled": ""}

    return _run_fix(first)


def dispatch_children(repos: frozenset[str], package: str, version: str, tokens: dict[str, str],
                      api_for: Callable[[str], Callable[..., Any]], sleep: Callable[[float], None] = time.sleep,
                      mode: str = "") -> list[dict[str, Any]]:
    """After a release: release_train.yml of each of the caller's dispatch_repos on its default branch, each with its
    organization's token (the same checks as the gateway path's dispatch, with the caller's list as the allowlist)."""
    if not STRICT_VERSION.fullmatch(version) or not PACKAGE_NAME.fullmatch(package):
        raise DispatchInputError("the release names no package and X.Y.Z version")
    results: list[dict[str, Any]] = []
    for repo in sorted(repos):
        org: str = dispatch_org(repo, mode)
        token: str = tokens.get(org, "")
        ref: str = "mainline"  # replaced by the repository's default branch below; _dispatch_one checks it again
        if org in DISPATCH_TOKEN_ENV and token and REPO_NAME.fullmatch(repo) and ".." not in repo:
            try:
                ref = str(api_for(token)("GET", f"/repos/{repo}")["default_branch"])
            except (ApiError, KeyError, TypeError, OSError, ValueError):
                pass  # _dispatch_one reads it again and reports the failure
        target: dict[str, Any] = {"key": f"DISPATCH#release#{repo}#{package}#{version}", "repo": repo,
                                  "workflow": FANOUT_WORKFLOW, "ref": ref}
        results.append(_dispatch_one(target, tokens, {repo}, repos, api_for, sleep, mode))
    return results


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
        results: list[dict[str, Any]] = dispatch_children(repos, package, version, tokens, lambda t: github_api(t, base),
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
    """Live mode: the repository's own Release: Bump on the default branch (GITHUB_TOKEN), unless its PR is open."""
    repo: str = os.environ["GITHUB_REPOSITORY"]
    api: Callable[..., Any] = github_api(os.environ["GITHUB_TOKEN"],
                                         os.environ.get("GITHUB_API_URL", "https://api.github.com"))
    try:
        # An unreadable repository or PR list fails the job with the API's answer, and dispatches nothing.
        default_branch: str = str(api("GET", f"/repos/{repo}")["default_branch"])
        ctx: Context = Context(repo=repo, default_branch=default_branch, token="", mode=os.environ.get("RT_MODE", ""),
                               workdir=Path("."), api=api, download=download)
        open_prs: Any = api("GET", f"/repos/{repo}/pulls?state=open&per_page=100")
        # Only this repository's own bump/* branch: a fork's PR from a branch of that name holds nothing.
        pending: list[str] = [str(p["head"]["ref"]) for p in open_prs if str(p["head"]["ref"]).startswith("bump/")
                              and ((p["head"].get("repo") or {}).get("full_name")) == repo]
        if pending:
            _summary_line(f"Release: Bump's PR {pending[0]} is open; no second release.")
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
            mode=os.environ.get("RT_MODE", ""), engine=os.environ.get("RT_ENGINE", ""),
            schedule=os.environ.get("RT_SCHEDULE", ""), release_input=os.environ.get("RT_RELEASE", ""),
            ci_workflow=os.environ.get("RT_CI_WORKFLOW", ""), has_role=os.environ.get("RT_HAS_ROLE", "") == "true",
            api=api, release_branch=os.environ.get("RT_RELEASE_BRANCH", ""))
    except (ApiError, OSError, KeyError, TypeError, ValueError) as e:
        print(f"::error::route: {type(e).__name__}: {e}"[:1000])
        return 1
    for name, value in rt_route.outputs(found).items():
        write_output(name, value)
    if found.notice:
        _notice(f"Release train: {found.notice}")
    _summary_line(f"Release train route: {found.kind}{' (and the fix-train poll)' if found.fix_poll else ''}"
                  f"{'. ' + found.notice.replace('`', chr(39)) if found.notice else ''}")
    return 0


GH_COMMANDS: dict[str, Callable[[], int]] = {
    "route": run_route, "write": run_write, "open-pr": run_open_pr, "publish": run_publish, "build": run_build,
    "fix": run_fix, "fix-poll": run_fix_poll, "dispatch-children": run_dispatch_children,
    "release-bump": run_release_bump}


def main(argv: list[str]) -> int:
    if argv[1:] == ["run"]:
        return run()
    if argv[1:] == ["dispatch"]:
        return run_dispatch()
    if argv[1:] == ["report-dispatch"]:
        return run_dispatch_report()
    if len(argv) == 2 and argv[1] in GH_COMMANDS:
        return GH_COMMANDS[argv[1]]()
    if argv[1:] == ["plan"]:
        import rt_plan  # needs packaging: only the plan job installs it

        return rt_plan.run()
    print(f"usage: release_train.py run | dispatch | report-dispatch | plan | {' | '.join(GH_COMMANDS)}",
          file=sys.stderr)
    return 2


if __name__ == "__main__":
    # The jobs run this file as a script, and the rt_* modules `import release_train`: without the alias that import
    # loads a second copy whose ApiError is another class, so their `except rt.ApiError` misses this script's errors
    # (a route's 404 for a not-yet-created tag failed the job instead of routing to publish).
    sys.modules.setdefault("release_train", sys.modules[__name__])
    sys.exit(main(sys.argv))
