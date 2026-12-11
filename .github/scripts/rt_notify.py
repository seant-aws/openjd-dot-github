# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# The release train's Slack notifier (ojd_release_train.yml's notify job). Stdlib only, so another workflow (the
# openjd-rs release) can run it from a checkout of this repository too.
#
# It posts neutral event data, plain string fields, to a Slack Workflow webhook:
#   {event, title, repo, version, status, reason, link, action}
# where event is one of EVENTS, the title starts with the event's EMOJI, and action is the short command a person
# runs for an ACTION_EVENTS event ("fix <repo> <pr>", "import openjd-model <version>"), empty for the others. What a person should do about an event lives in the Slack workflow's message
# template, not here. Every input comes from the environment and is validated before anything is sent:
#   RT_EVENT, RT_VERSION, RT_PR, RT_PR_ACTION, RT_PR_DEFAULT_TOKEN, RT_RUN_ID, RT_WORKFLOW, GITHUB_REPOSITORY,
#   GITHUB_REPOSITORY_OWNER, GITHUB_SERVER_URL
#   RT_SLACK_WEBHOOK          the webhook (the caller's SLACK_WEBHOOK_URL secret)
#   RT_SLACK_WEBHOOK_ACTION   optional webhook for ACTION_EVENTS (the caller's SLACK_WEBHOOK_URL_ACTION secret)
# A run outside the upstream organizations (a fork) prefixes the title with "[fork test]", before the emoji.
#
# A notification never fails the train: every outcome, a failed post or a malformed field included, exits 0 with a
# one-line note, with Slack's error code when it rejects a post. An ACTION_EVENTS post the action webhook rejects is
# sent to the default webhook instead. The webhook URL is never printed, and no exception text or Slack answer
# that could hold it is printed either.
from __future__ import annotations

import json
import os
import re
import socket
import sys
import time
import urllib.error
import urllib.request
from typing import Any, Callable

__all__ = ["EVENTS", "ACTION_EVENTS", "EMOJI", "NotifyInputError", "payload", "webhook_for", "send", "on_pypi", "main"]

EVENTS: frozenset[str] = frozenset({"release_pr_opened", "bump_pr_opened", "released", "bump_ci_failed",
                                    "new_model_on_pypi", "workflow_error"})
# Each event's title prefix, so a channel of them scans at a glance.
EMOJI: dict[str, str] = {"release_pr_opened": "\U0001F4E6", "bump_pr_opened": "\u2B06\uFE0F",
                         "released": "\U0001F680", "bump_ci_failed": "\U0001F6E0\uFE0F",
                         "new_model_on_pypi": "\U0001F4E5", "workflow_error": "\U0001F6A8"}
# The events someone has to act on; they go to RT_SLACK_WEBHOOK_ACTION when it is set.
ACTION_EVENTS: frozenset[str] = frozenset({"bump_ci_failed", "new_model_on_pypi"})
# GitHub owners are case-insensitive. A run of any other owner is a fork test.
UPSTREAM_OWNERS: frozenset[str] = frozenset({"openjobdescription", "aws-deadline"})
FORK_PREFIX: str = "[fork test] "
MODEL_PACKAGE: str = "openjd-model"
TIMEOUT_S: float = 10.0
PYPI_WAIT_S: float = 600.0
PYPI_POLL_S: float = 30.0
_USER_AGENT: str = "openjd-release-train (+https://github.com/OpenJobDescription)"

REPO_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9._-]{1,100}")
# Keep in sync with release_train.RELEASE_TAG, the release tags rt_route.py routes: a version that one accepts and
# this one refuses is a release posted without its version.
VERSION = re.compile(r"[0-9]{1,9}\.[0-9]{1,9}\.[0-9]{1,9}")
NUMBER = re.compile(r"[1-9][0-9]{0,11}")
SERVER = re.compile(r"https://[A-Za-z0-9.-]{1,253}(?::[0-9]{1,5})?")
# A workflow's display name, as the route job passes it on.
WORKFLOW = re.compile(r"[A-Za-z0-9][A-Za-z0-9 :._-]{0,99}")


class NotifyInputError(ValueError):
    """A field the notifier refuses to send."""


def _field(env: dict[str, str], name: str, pattern: re.Pattern[str], required: bool) -> str:
    value: str = env.get(name, "").strip()
    if not value and not required:
        return ""
    if not pattern.fullmatch(value):
        raise NotifyInputError(f"{name} is not valid")
    return value


def payload(env: dict[str, str], found_on_pypi: bool | None = None) -> dict[str, str]:
    """The fields for the event `env` names (NotifyInputError for an unknown event or a malformed field)."""
    event: str = env.get("RT_EVENT", "")
    if event not in EVENTS:
        raise NotifyInputError("RT_EVENT is not a release-train event")
    repo: str = _field(env, "GITHUB_REPOSITORY", REPO_NAME, True)
    if ".." in repo:
        raise NotifyInputError("GITHUB_REPOSITORY is not valid")
    server: str = _field(env, "GITHUB_SERVER_URL", SERVER, False) or "https://github.com"
    package: str = repo.split("/", 1)[1]
    needs_pr: bool = event in ("release_pr_opened", "bump_pr_opened", "bump_ci_failed")
    needs_version: bool = event in ("released", "new_model_on_pypi")
    version: str = _field(env, "RT_VERSION", VERSION, needs_version)
    pr: str = _field(env, "RT_PR", NUMBER, needs_pr)
    run_id: str = _field(env, "RT_RUN_ID", NUMBER, event == "workflow_error")
    workflow: str = _field(env, "RT_WORKFLOW", WORKFLOW, False)
    pr_link: str = f"{server}/{repo}/pull/{pr}"
    title: str
    status: str
    reason: str
    link: str
    action: str = ""
    if event == "release_pr_opened":
        title, status, reason, link = (f"{repo} release PR ready to approve", "awaiting approval",
                                       f"Release: Bump opened release PR #{pr}", pr_link)
        # FORK-ONLY(rehearsal-mode): the rehearsal's own release PR, opened by the write job without a PR token.
        if env.get("RT_PR_DEFAULT_TOKEN", "") == "true":
            reason += " with the default token; CI needs Approve and run"
    elif event == "bump_pr_opened":
        verb: str = "updated" if env.get("RT_PR_ACTION", "") in ("reopen", "update") else "opened"
        reason = f"the release train {verb} bump PR #{pr}"
        # Without a PR token the write job opened the PR with GITHUB_TOKEN, whose events start no workflows.
        if env.get("RT_PR_DEFAULT_TOKEN", "") == "true":
            reason += " with the default token; CI needs Approve and run"
        title, status, link = f"{repo} bump PR ready to approve", "awaiting approval", pr_link
    elif event == "released":
        title, status, reason, link = (f"Released {package} {version}", "released", "Release: Publish succeeded",
                                       f"{server}/{repo}/releases/tag/{version}")
    elif event == "bump_ci_failed":
        title, status, reason, link = (f"{repo} bump PR broke CI", "CI failed",
                                       f"{workflow or 'CI'} failed on bump PR #{pr}", pr_link)
        action = f"fix {package} {pr}"
    elif event == "new_model_on_pypi":
        status = "on PyPI" if found_on_pypi else "not yet on PyPI"
        title, reason, link = (f"{MODEL_PACKAGE} {version} is {status}", f"{MODEL_PACKAGE} {version}",
                               f"https://pypi.org/project/{MODEL_PACKAGE}/{version}/")
        action = f"import {MODEL_PACKAGE} {version}"
    else:
        failed: str = workflow or "Release train"
        title, status, reason, link = (f"{repo}: {failed} failed", "failed", f"{failed} failed",
                                       f"{server}/{repo}/actions/runs/{run_id}")
    title = f"{EMOJI[event]} {title}"
    owner: str = env.get("GITHUB_REPOSITORY_OWNER", "") or repo.split("/", 1)[0]
    if owner.lower() not in UPSTREAM_OWNERS:
        title = FORK_PREFIX + title
    return {"event": event, "title": title, "repo": repo, "version": version, "status": status, "reason": reason,
            "link": link, "action": action}


def webhook_for(event: str, env: dict[str, str]) -> str:
    """The webhook for `event`: the action webhook for ACTION_EVENTS when it is set, else the default one."""
    action: str = env.get("RT_SLACK_WEBHOOK_ACTION", "").strip()
    if event in ACTION_EVENTS and action:
        return action
    return env.get("RT_SLACK_WEBHOOK", "").strip()


Opener = Callable[..., Any]


def send(url: str, body: dict[str, str], opener: Opener = urllib.request.urlopen) -> str:
    """POST `body` as JSON to `url`; the outcome as one line that never holds the URL. Never raises."""
    if not url.startswith("https://"):
        return "not sent: the Slack webhook is not an https URL"
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json", "User-Agent": _USER_AGENT})
    try:
        with opener(req, timeout=TIMEOUT_S) as resp:
            status: int = int(getattr(resp, "status", 0) or 0)
    except urllib.error.HTTPError as e:
        return f"not sent: HTTP {e.code}{_slack_error(e)}"
    except (socket.timeout, TimeoutError):
        return "not sent: timeout"
    except Exception as e:  # noqa: BLE001 - a notification must never fail the train
        return f"not sent: {type(e).__name__}"
    return f"sent (HTTP {status})" if 200 <= status < 300 else f"not sent: HTTP {status}"


# send()'s outcome for a post Slack definitely refused (HTTP 4xx), raised or answered.
_REJECTED = re.compile(r"not sent: HTTP 4[0-9][0-9]\b")
_SLACK_ERROR = re.compile(r'(?:"error"\s*:\s*")?([a-z][a-z0-9_]{1,60})"?')


def _slack_error(e: urllib.error.HTTPError) -> str:
    """Slack's error code from a rejected post, as " (code)", or "" when the answer is not one (it is never echoed)."""
    try:
        text: str = (e.read(512) or b"").decode("utf-8", "replace").strip()
    except Exception:  # noqa: BLE001 - the code is a diagnostic only
        return ""
    if text.startswith("{"):
        try:
            text = str(json.loads(text).get("error", ""))
        except (ValueError, AttributeError):
            return ""
    match: re.Match[str] | None = _SLACK_ERROR.fullmatch(text)
    return f" ({match.group(1)})" if match else ""


def _pypi_has(url: str) -> bool:
    req = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT, "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_S) as resp:  # noqa: S310 - a fixed https URL
            return int(getattr(resp, "status", 0) or 0) == 200
    except Exception:  # noqa: BLE001 - not yet there, or PyPI unreachable: poll again
        return False


def on_pypi(package: str, version: str, fetch: Callable[[str], bool] = _pypi_has,
            sleep: Callable[[float], None] = time.sleep, now: Callable[[], float] = time.monotonic) -> bool:
    """Whether PyPI serves `package` `version`, polling every PYPI_POLL_S for up to PYPI_WAIT_S."""
    url: str = f"https://pypi.org/pypi/{package}/{version}/json"
    start: float = now()
    while True:
        if fetch(url):
            return True
        if now() - start >= PYPI_WAIT_S:
            return False
        sleep(PYPI_POLL_S)


def main(opener: Opener = urllib.request.urlopen, sleep: Callable[[float], None] = time.sleep) -> int:
    env: dict[str, str] = dict(os.environ)
    event: str = env.get("RT_EVENT", "")
    shown: str = event if event in EVENTS else "an unknown event"
    try:
        payload(env, False)  # every field checked before any wait
        found: bool | None = None
        if event == "new_model_on_pypi":
            found = on_pypi(MODEL_PACKAGE, env.get("RT_VERSION", "").strip(), sleep=sleep)
        body: dict[str, str] = payload(env, found)
        url: str = webhook_for(event, env)
        outcome: str = send(url, body, opener) if url else "not sent: no Slack webhook is configured"
        default: str = env.get("RT_SLACK_WEBHOOK", "").strip()
        if _REJECTED.match(outcome) and url and default and url != default:
            # A rejected action post (its Slack workflow unpublished, or its variables not matching these fields)
            # still reaches a person through the default webhook rather than being lost. Only a 4xx answer is a
            # definite rejection: a timeout, a 5xx or a dropped connection may follow a delivered post, so a second
            # post could duplicate it.
            outcome = (f"{outcome.replace('not sent', 'not sent to the action webhook', 1)}; "
                       f"{send(default, body, opener).replace('sent', 'sent to the default webhook', 1)}")
    except NotifyInputError as e:
        outcome = f"not sent: {e}"
    except Exception as e:  # noqa: BLE001 - a notification must never fail the train
        outcome = f"not sent: {type(e).__name__}"
    print(f"Slack notification {shown}: {outcome}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
