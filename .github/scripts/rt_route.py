# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# The route job of the release train (ojd_release_train.yml): what one event runs. Stdlib only.
#
#   schedule                        bump, then the release check (check): the weekly run releases what is merged
#                                   when check-release finds it releasable
#   workflow_dispatch               bump (with check=true: also the release check; with release=true: release)
#   push to the default branch      the merge of this repository's bot/rt-bump PR: release; any other push: bump
#                                   (replan against the new default branch)
# FORK-ONLY(rehearsal-mode): and a rehearsal's `chore(release): X.Y.Z (#N)` that is the merge of this repository's own
#                                   bot/release-X.Y.Z PR and whose tag X.Y.Z does not exist yet: publish
#   workflow_run "Release: Publish" live mode, a success of this repository's own release_publish.yml (on push or
#                                   workflow_dispatch) of its release branch: publish (the children's dispatch; the
#                                   repository's own workflow published); its failure: error
#   workflow_run "Release: Bump"    a success of this repository's own release_bump.yml with its bump/X.Y.Z PR open:
#                                   release-pr-opened; its failure: error
#   workflow_run <ci_workflow>      the first attempt of a failed pull_request run of this repository's own open
#                                   bot/rt-bump PR at the PR's current head: ci-failed (a person fixes the PR),
#                                   unless only the runners failed (no job failed in its own steps): none
#   anything else                   none, with a notice saying why
#
# Nothing here is read from a PR's content: a workflow_run's fields are compared, never executed or checked out, and a
# fork's run (another head repository) is answered without one API call. Nothing runs off the repository's default
# branch.
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Callable

import release_train as rt

__all__ = ["Route", "route", "outputs", "summary", "PUBLISH_WORKFLOW", "PUBLISH_WORKFLOW_PATH", "BUMP_WORKFLOW",
           "BUMP_WORKFLOW_PATH"]

PUBLISH_WORKFLOW: str = "Release: Publish"
# The repositories' own Release: Publish (release_publish.yml), which runs on a push to the release branch or a
# maintainer's dispatch. A workflow's name is free text any workflow file can claim; its path and event are not.
PUBLISH_WORKFLOW_PATH: str = ".github/workflows/release_publish.yml"
PUBLISH_EVENTS = frozenset({"push", "workflow_dispatch"})
# The repositories' own Release: Bump (release_bump.yml), which opens the bump/X.Y.Z release PR.
BUMP_WORKFLOW: str = "Release: Bump"
BUMP_WORKFLOW_PATH: str = ".github/workflows/release_bump.yml"
RELEASE_PR_BRANCH = re.compile(r"bump/([0-9]{1,9}\.[0-9]{1,9}\.[0-9]{1,9})")
KINDS = frozenset({"bump", "release", "publish", "release-pr-opened", "ci-failed", "error", "none"})
# FORK-ONLY(rehearsal-mode): the subject of the rehearsal's merged release PR.
RELEASE_SUBJECT = re.compile(r"chore\(release\): ([0-9]{1,9}\.[0-9]{1,9}\.[0-9]{1,9}) \(#[0-9]+\)")
# The caller's node input (model, sessions, cli, worker-agent), shown in the summary only when it is this plain.
NODE = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")
# The caller's ci_workflow name, carried to the notify job only when it is this plain.
WORKFLOW_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9 :._-]{0,99}")


# A CI job's conclusion: failed in its steps (when it ran any), the runner's doing (no step decided it), or not a
# failure at all.
FAILED_CONCLUSIONS = frozenset({"failure", "timed_out"})
RUNNER_CONCLUSIONS = frozenset({"cancelled", "startup_failure"})
PASSED_CONCLUSIONS = frozenset({"success", "skipped", "neutral"})


@dataclass(frozen=True)
class Route:
    kind: str
    check: bool = False
    version: str = ""
    sha: str = ""
    pr: int = 0
    head_sha: str = ""
    run_id: int = 0
    workflow: str = ""
    notice: str = ""


def _none(why: str) -> Route:
    return Route("none", notice=why)


def _truthy(value: str) -> bool:
    return value.strip().lower() == "true"


def _merged_heads(pulls: Any, repo: str) -> list[str]:
    """The head branches of the merged PRs of this repository (not a fork's) that `/commits/{sha}/pulls` names."""
    heads: list[str] = []
    for pull in pulls if isinstance(pulls, list) else []:
        if not isinstance(pull, dict):
            continue
        head: dict[str, Any] = pull.get("head") or {}
        if pull.get("merged_at") and str((head.get("repo") or {}).get("full_name", "")).lower() == repo.lower():
            heads.append(str(head.get("ref", "")))
    return heads


def _push(event: dict[str, Any], repo: str, mode: str, api: Callable[..., Any]) -> Route:
    sha: str = str(event.get("after", ""))
    if not rt.SHA.fullmatch(sha):
        return _none("the push names no commit")
    pulls: Any = api("GET", f"/repos/{repo}/commits/{sha}/pulls")
    merged: list[str] = _merged_heads(pulls, repo)
    if rt.BUMP_BRANCH in merged:
        return Route("release", sha=sha)
    subject: str = str((event.get("head_commit") or {}).get("message", "")).split("\n", 1)[0].strip()
    match = RELEASE_SUBJECT.fullmatch(subject)
    # FORK-ONLY(rehearsal-mode): the rehearsal publishes itself. The subject alone is anyone's to write: only the
    # merge of this repository's own bot/release-X.Y.Z PR for that version publishes.
    if match is not None and mode == "rehearsal" and f"bot/release-{match.group(1)}" in merged:
        version: str = match.group(1)
        try:
            api("GET", f"/repos/{repo}/git/ref/tags/{version}")
        except rt.ApiError as e:
            if e.status != 404:
                raise
            return Route("publish", version=version, sha=sha)
    return Route("bump")


def _run_id(run: dict[str, Any]) -> int:
    run_id: Any = run.get("id")
    return run_id if type(run_id) is int and run_id > 0 else 0


def _own_run(run: dict[str, Any], repo: str, branch: str, path: str, events: frozenset[str]) -> str:
    """Why a release workflow's run is not this repository's own `path` run on `branch`, or ""."""
    if str((run.get("head_repository") or {}).get("full_name", "")).lower() != repo.lower() \
            or run.get("head_branch") != branch:
        return f"the {run.get('name')} run is not for this repository's {branch}"
    if run.get("path") != path or run.get("event") not in events:
        return f"the {run.get('name')} run is not {path} on {' or '.join(sorted(events))}"
    return ""


def _failed(run: dict[str, Any], workflow: str) -> Route:
    """A failed release workflow: error (the notify job posts it), or none for any other unfinished conclusion."""
    if run.get("conclusion") == "failure":
        return Route("error", run_id=_run_id(run), workflow=workflow)
    return _none(f"the {workflow} run concluded {run.get('conclusion') or 'without a conclusion'}")


def _live_publish(run: dict[str, Any], repo: str, release_branch: str, api: Callable[..., Any]) -> Route:
    why: str = _own_run(run, repo, release_branch, PUBLISH_WORKFLOW_PATH, PUBLISH_EVENTS)
    if why:
        return _none(why)
    if run.get("conclusion") != "success":
        return _failed(run, PUBLISH_WORKFLOW)
    head: str = str(run.get("head_sha", ""))
    tags: Any = api("GET", f"/repos/{repo}/tags?per_page=20")
    for tag in tags if isinstance(tags, list) else []:
        name: str = str(tag.get("name", ""))
        if rt.RELEASE_TAG.fullmatch(name) and (tag.get("commit") or {}).get("sha") == head:
            return Route("publish", version=name, sha=head)
    return _none(f"no X.Y.Z tag names the published commit {head[:12]}")


def _release_pr_opened(run: dict[str, Any], repo: str, default_branch: str, api: Callable[..., Any]) -> Route:
    """Release: Bump's run on the default branch: the release PR it opened, its failure, or none."""
    why: str = _own_run(run, repo, default_branch, BUMP_WORKFLOW_PATH, frozenset({"workflow_dispatch"}))
    if why:
        return _none(why)
    if run.get("conclusion") != "success":
        return _failed(run, BUMP_WORKFLOW)
    pulls: Any = api("GET", f"/repos/{repo}/pulls?state=open&per_page=100")
    for pull in pulls if isinstance(pulls, list) else []:
        head: dict[str, Any] = (pull.get("head") or {}) if isinstance(pull, dict) else {}
        match = RELEASE_PR_BRANCH.fullmatch(str(head.get("ref", "")))
        number: Any = pull.get("number") if isinstance(pull, dict) else None
        if match and str((head.get("repo") or {}).get("full_name", "")).lower() == repo.lower() \
                and type(number) is int and number > 0:
            return Route("release-pr-opened", version=match.group(1), pr=number, run_id=_run_id(run),
                         workflow=BUMP_WORKFLOW)
    return _none(f"{BUMP_WORKFLOW} succeeded but no bump/X.Y.Z PR of this repository is open")


def _runner_only(api: Callable[..., Any], repo: str, run_id: int) -> bool:
    """Whether the CI run failed only on the runner side: every job that did not pass was cancelled, failed to
    start, or failed (or timed out) before running a step. A job "not acquired by Runner" fails with no steps. A job
    with any other conclusion, or that failed after its steps started, is a real failure. When the jobs cannot be
    read, or do not fit one page, the failure is posted: a missed post costs more than a spurious one."""
    try:
        answer: Any = api("GET", f"/repos/{repo}/actions/runs/{run_id}/jobs?filter=latest&per_page=100")
    except rt.ApiError:
        return False
    found: Any = answer.get("jobs") if isinstance(answer, dict) else None
    if not isinstance(found, list) or answer.get("total_count") != len(found):
        return False
    runner_failed: bool = False
    for job in found:
        if not isinstance(job, dict):
            return False
        conclusion: Any = job.get("conclusion")
        if conclusion in PASSED_CONCLUSIONS:
            continue
        if conclusion in FAILED_CONCLUSIONS and job.get("steps"):
            return False
        if conclusion not in FAILED_CONCLUSIONS | RUNNER_CONCLUSIONS:
            return False
        runner_failed = True
    # A failed run without one failed job (a workflow file problem, say) is posted.
    return runner_failed


def _ci_failed(run: dict[str, Any], repo: str, ci_workflow: str, api: Callable[..., Any]) -> Route:
    """A ci-failed route for the first failed CI run of the bump PR at its head, or none with the reason."""
    if run.get("conclusion") != "failure":
        return _none(f"the CI run concluded {run.get('conclusion') or 'without a conclusion'}")
    if str((run.get("head_repository") or {}).get("full_name", "")).lower() != repo.lower():
        return _none("the CI run is for another repository's commit")
    if run.get("head_branch") != rt.BUMP_BRANCH or run.get("event") != "pull_request":
        return _none(f"the CI run is not a pull_request run of {rt.BUMP_BRANCH}")
    # A re-run of the same commit was posted on its first attempt.
    if run.get("run_attempt", 1) != 1:
        return _none("the CI run is a re-run; its first attempt was reported")
    run_id: int = _run_id(run)
    head: str = str(run.get("head_sha", ""))
    pulls: Any = run.get("pull_requests") or []
    if not run_id or not rt.SHA.fullmatch(head) or not isinstance(pulls, list) or not pulls:
        return _none("the CI run names no pull request, run id and head commit")
    number: Any = (pulls[0] or {}).get("number")
    if type(number) is not int or number <= 0:
        return _none("the CI run names no pull request")
    pr: dict[str, Any] = api("GET", f"/repos/{repo}/pulls/{number}")
    pr_head: dict[str, Any] = pr.get("head") or {}
    if pr.get("state") != "open" or pr_head.get("ref") != rt.BUMP_BRANCH \
            or str((pr_head.get("repo") or {}).get("full_name", "")).lower() != repo.lower():
        return _none(f"PR #{number} is not this repository's open {rt.BUMP_BRANCH} PR")
    if pr_head.get("sha") != head:
        return _none(f"PR #{number} moved on since the CI run; its next run decides")
    if _runner_only(api, repo, run_id):
        return _none(f"every failed job of CI run {run_id} on PR #{number} failed before running a step (cancelled, "
                     "a startup failure, or no runner picked it up); a runner problem, not the bump: re-run it")
    return Route("ci-failed", pr=number, head_sha=head, run_id=run_id, workflow=ci_workflow)


def route(event_name: str, event: dict[str, Any], *, repo: str, default_branch: str, ref: str, mode: str,
          release_input: str, check_input: str, ci_workflow: str, api: Callable[..., Any],
          release_branch: str = "") -> Route:
    if mode not in rt.MODES:
        return _none(f"unknown release train mode {mode!r}")
    if ref != f"refs/heads/{default_branch}":
        return _none(f"the release train runs only on the default branch {default_branch}")
    if event_name == "schedule":
        return Route("bump", check=True)
    if event_name == "workflow_dispatch":
        if _truthy(release_input):
            return Route("release")
        return Route("bump", check=_truthy(check_input))
    if event_name == "push":
        return _push(event, repo, mode, api)
    if event_name == "workflow_run":
        run: dict[str, Any] = event.get("workflow_run") or {}
        name: str = str(run.get("name", ""))
        if name == PUBLISH_WORKFLOW:
            # FORK-ONLY(rehearsal-mode): a rehearsal publishes itself.
            if mode != "live":
                return _none(f"a rehearsal publishes itself; the {PUBLISH_WORKFLOW} run is not the train's")
            return _live_publish(run, repo, release_branch or default_branch, api)
        if name == BUMP_WORKFLOW:
            return _release_pr_opened(run, repo, default_branch, api)
        if ci_workflow and name == ci_workflow:
            return _ci_failed(run, repo, ci_workflow, api)
        return _none("the workflow run is neither Release: Publish, Release: Bump nor the CI workflow")
    return _none(f"the release train does not run on {event_name or 'this'} events")


def outputs(found: Route) -> dict[str, str]:
    """The route job's outputs: one line each, nothing from the event but validated ids."""
    if found.kind not in KINDS:
        raise ValueError(f"unknown route {found.kind!r}")
    workflow: str = found.workflow if found.workflow in (PUBLISH_WORKFLOW, BUMP_WORKFLOW) \
        or WORKFLOW_NAME.fullmatch(found.workflow) else ""
    return {"route": found.kind, "check": "true" if found.check else "false", "version": found.version,
            "sha": found.sha, "pr": str(found.pr) if found.pr else "", "head_sha": found.head_sha,
            "run_id": str(found.run_id) if found.run_id else "", "workflow": workflow}


def summary(found: Route, node: str) -> str:
    """The route job's step summary line, naming the caller's node when it is a plain name."""
    where: str = f" ({node})" if NODE.fullmatch(node) else ""
    check: str = " (and the release check)" if found.check else ""
    notice: str = ". " + found.notice.replace("`", "'") if found.notice else ""
    return f"Release train route{where}: {found.kind}{check}{notice}"


def event_payload(path: str) -> dict[str, Any]:
    if not path:
        return {}
    with open(path, encoding="utf-8") as f:
        doc: Any = json.load(f)
    return doc if isinstance(doc, dict) else {}
