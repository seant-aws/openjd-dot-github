# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# Fork testing only: the release train's job graph in rehearsal mode (ojd_release_train.yml), evaluated from the
# workflow's own `if:` expressions. check-release gates the rehearsal's own release PR, so a quiet week opens no PR
# and posts nothing, and release-bump stays live-only.

from __future__ import annotations

import re
from typing import Any
from unittest import TestCase, main as unittest_main

import io
import os
from unittest import mock

import rt_helpers
import rt_notify
from rt_helpers import WORKFLOWS, Workflow, _children, _expression, _scalar

GH = Workflow((WORKFLOWS / "ojd_release_train.yml").read_text())

TOKEN = re.compile(r"\s*('(?:[^']|'')*'|==|!=|&&|\|\||!|\(|\)|,|[A-Za-z_][A-Za-z0-9_.*-]*)")
STATUS_FUNCTIONS = ("always(", "cancelled(", "success(", "failure(")


def _lookup(ctx: dict[str, Any], name: str) -> Any:
    if name in ("true", "false"):
        return name == "true"
    value: Any = ctx
    for part in name.split("."):
        value = value.get(part, "") if isinstance(value, dict) else ""
    return value


def evaluate(expression: str, ctx: dict[str, Any]) -> Any:
    """A GitHub Actions expression, for the operators and functions this workflow's conditions use."""
    out: list[str] = []
    text: str = _expression(expression)
    pos: int = 0
    while pos < len(text):
        match = TOKEN.match(text, pos)
        assert match, text[pos:]
        token: str = match.group(1)
        pos = match.end()
        if token.startswith("'"):
            out.append(repr(token[1:-1].replace("''", "'")))
        elif token in ("&&", "||", "!"):
            out.append({"&&": " and ", "||": " or ", "!": " not "}[token])
        elif token in ("==", "!=", "(", ")", ","):
            out.append(token)
        elif text[pos:pos + 1] == "(":
            out.append(f"fn_{token}")
        else:
            out.append(f"look({token!r})")
    results: list[str] = [str(job.get("result", "")) for job in ctx["needs"].values()]
    functions: dict[str, Any] = {
        "look": lambda name: results if name == "needs.*.result" else _lookup(ctx, name), "fn_always": lambda: True, "fn_cancelled": lambda: False,
        "fn_success": lambda: all(r == "success" for r in results),
        "fn_failure": lambda: any(r == "failure" for r in results),
        "fn_contains": lambda haystack, needle: needle in haystack,
        "fn_endsWith": lambda value, suffix: str(value).endswith(suffix)}
    return eval("".join(out), {"__builtins__": {}}, functions)  # noqa: S307 - the workflow's own text, tokenized


def _needs(job: str) -> list[str]:
    raw: str = _scalar(GH.job(job)["needs"]) if "needs" in GH.job(job) else ""
    return [n.strip() for n in raw.strip("[]").split(",") if n.strip()]


def _ancestors(job: str) -> set[str]:
    found: set[str] = set()
    todo: list[str] = _needs(job)
    while todo:
        need: str = todo.pop()
        if need not in found:
            found.add(need)
            todo.extend(_needs(need))
    return found


def simulate(inputs: dict[str, str], outputs: dict[str, dict[str, str]]) -> tuple[dict[str, str], list[str]]:
    """(each job's result, the notify steps that post) when each job that runs gives `outputs[job]`."""
    jobs: dict[str, dict[str, Any]] = {}
    pending: list[str] = GH.jobs()
    while pending:
        # A job runs after everything it needs, wherever the file declares it.
        job: str = next(j for j in pending if all(n in jobs for n in _needs(j)))
        pending.remove(job)
        ctx: dict[str, Any] = {"inputs": inputs, "github": {"repository": "seant-aws/openjd-cli"},
                               "needs": {n: jobs[n] for n in _needs(job)}}
        condition: str = _scalar(GH.job(job)["if"]) if "if" in GH.job(job) else ""
        runs: bool = bool(evaluate(condition, ctx)) if condition else True
        # Without a status function a job has an implicit success(), which GitHub evaluates over every job it
        # depends on, directly or through its needs: one skipped ancestor skips it (observed on the fork, where
        # open-pr was skipped after a bump whose check-release was skipped).
        if not any(f in condition for f in STATUS_FUNCTIONS):
            runs = runs and all(jobs[a]["result"] == "success" for a in _ancestors(job))
        jobs[job] = {"result": "success" if runs else "skipped", "outputs": outputs.get(job, {}) if runs else {}}
    posts: list[str] = []
    if jobs["notify"]["result"] == "success":
        ctx = {"inputs": inputs, "github": {"repository": "seant-aws/openjd-cli"},
               "needs": {n: jobs[n] for n in _needs("notify")}}
        for step in GH.steps("notify"):
            if "run" in step and "rt_notify.py" in _scalar(step["run"]):
                if "if" not in step or evaluate(_scalar(step["if"]), ctx):
                    posts.append(_scalar(_children(step["env"])["RT_EVENT"]))
    return {job: str(state["result"]) for job, state in jobs.items()}, posts


# A schedule (or check dispatch) whose bump had nothing to do, so the rehearsal's plan planned its own release PR.
SCHEDULED: dict[str, dict[str, str]] = {
    "route": {"route": "bump", "check": "true"},
    "plan": {"status": "write", "kind": "release"},
    "write": {"open_pr": "{}", "open_pr_flag": "true"},
    "open-pr": {"pr_number": "41", "pr_action": "create"},
}


class TestRehearsalJobGraph(TestCase):
    def run_week(self, should_release: str, mode: str = "rehearsal") -> tuple[dict[str, str], list[str]]:
        outputs = dict(SCHEDULED, **{"check-release": {"should_release": should_release, "next_tag": "0.19.1"}})
        return simulate({"mode": mode}, outputs)

    def test_a_quiet_week_opens_no_release_pr_and_posts_nothing(self) -> None:
        results, posts = self.run_week("false")
        self.assertEqual(results["check-release"], "success")
        self.assertEqual((results["write"], results["open-pr"], results["release-bump"]),
                         ("skipped", "skipped", "skipped"))
        self.assertEqual(posts, [])

    def test_a_releasable_week_opens_the_rehearsal_release_pr_and_never_release_bump(self) -> None:
        results, posts = self.run_week("true")
        self.assertEqual((results["check-release"], results["write"], results["open-pr"]),
                         ("success", "success", "success"))
        self.assertEqual(results["release-bump"], "skipped")
        self.assertEqual(posts, ["release_pr_opened"])

    def test_a_bump_pr_does_not_wait_on_check_release(self) -> None:
        outputs = dict(SCHEDULED, plan={"status": "write", "kind": "bump"})
        results, posts = simulate({"mode": "rehearsal"}, outputs)
        self.assertEqual((results["check-release"], results["write"], results["open-pr"]),
                         ("skipped", "success", "success"))
        self.assertEqual(posts, ["bump_pr_opened"])

    def test_live_mode_releases_through_release_bump(self) -> None:
        outputs = dict(SCHEDULED, plan={"status": "noop", "kind": "bump"},
                       **{"check-release": {"should_release": "true", "next_tag": "0.19.1"}})
        results, posts = simulate({"mode": "live"}, outputs)
        self.assertEqual((results["check-release"], results["write"], results["release-bump"]),
                         ("success", "skipped", "success"))
        self.assertEqual(posts, [])


class TestRehearsalReleasePrWithoutAPrToken(TestCase):
    """The rehearsal's own release PR opened by the write job with GITHUB_TOKEN (no PR token) is posted once."""

    def test_a_release_pr_is_posted_once_on_either_path(self) -> None:
        check = {"check-release": {"should_release": "true", "next_tag": "0.19.1"}}
        token = dict(SCHEDULED, **check)
        no_token = dict(SCHEDULED, write={"open_pr": "", "open_pr_flag": "false", "pr_number": "42",
                                          "pr_action": "create"}, **check)
        for name, outputs, open_pr, pr, default in (("PR token", token, "success", "41", "false"),
                                                    ("no PR token", no_token, "skipped", "42", "true")):
            with self.subTest(name):
                results, posts = rt_helpers.simulate(GH, {"mode": "rehearsal"}, outputs, "seant-aws/openjd-cli")
                self.assertEqual(results["open-pr"], open_pr)
                self.assertEqual([(p["RT_EVENT"], p["RT_PR"], p["RT_PR_DEFAULT_TOKEN"]) for p in posts],
                                 [("release_pr_opened", pr, default)])

    def test_its_reason_says_ci_waits_for_a_maintainer(self) -> None:
        sent: list[dict[str, str]] = []

        def opener(req: object, timeout: float) -> object:
            import json
            sent.append(json.loads(req.data))  # type: ignore[attr-defined]
            answer = mock.MagicMock()
            answer.__enter__.return_value.status = 200
            return answer

        values = {"RT_EVENT": "release_pr_opened", "RT_PR": "42", "RT_PR_DEFAULT_TOKEN": "true",
                  "GITHUB_REPOSITORY": "seant-aws/openjd-cli", "GITHUB_REPOSITORY_OWNER": "seant-aws",
                  "RT_SLACK_WEBHOOK": "https://hooks.slack.example/x"}
        with mock.patch.dict(os.environ, values, clear=True), mock.patch("sys.stdout", io.StringIO()):
            rt_notify.main(opener=opener, sleep=lambda s: None)
        self.assertEqual((sent[0]["title"], sent[0]["reason"]),
                         ("[fork test] 📦 seant-aws/openjd-cli release PR ready to approve",
                          "Release: Bump opened release PR #42 with the default token; CI needs Approve and run"))


if __name__ == "__main__":
    unittest_main()
