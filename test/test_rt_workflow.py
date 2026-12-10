# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# The release train's workflow (ojd_release_train.yml): one job per credential, least privilege, pinned actions,
# and no expression interpolated into a shell script.

from __future__ import annotations

import re
from unittest import TestCase, main as unittest_main

from rt_helpers import WORKFLOWS, Workflow, _body, _children, _expression, _scalar, simulate

GH = Workflow((WORKFLOWS / "ojd_release_train.yml").read_text())


def perms(job: str) -> dict[str, str] | str:
    value = GH.job(job)["permissions"]
    if len(value) == 1 and value[0].strip() == "{}":
        return "{}"
    return {k: _scalar(v) for k, v in _children(value).items()}


class TestWorkflow(TestCase):
    def test_each_job_has_its_own_least_permissions(self) -> None:
        self.assertEqual(_scalar(GH.top["permissions"]), "{}")
        rw: dict[str, str] = {"contents": "write", "pull-requests": "write"}
        expected: dict[str, dict[str, str] | str] = {
            "route": {"contents": "read", "pull-requests": "read", "actions": "read"},
            "plan": {"contents": "read", "pull-requests": "read"},
            "write": rw, "open-pr": "{}", "check-release": {"contents": "read"},
            "release-bump": {"actions": "write", "pull-requests": "read"},
            "build": {"contents": "read"}, "publish": {"contents": "write"}, "dispatch": "{}", "notify": "{}"}
        self.assertEqual(GH.jobs(), list(expected))
        for job, want in expected.items():
            with self.subTest(job=job):
                self.assertEqual(perms(job), want)

    def test_actions_are_sha_pinned_and_run_scripts_interpolate_nothing(self) -> None:
        for job in GH.jobs():
            for step in GH.steps(job):
                with self.subTest(job=job, step=_scalar(step["name"])):
                    if "uses" in step:
                        self.assertRegex(_scalar(step["uses"]), r"^[A-Za-z0-9-]+/[A-Za-z0-9._-]+@[0-9a-f]{40}$")
                    if "run" in step:
                        self.assertNotIn("${{", _scalar(step["run"]))

    def test_the_script_comes_from_this_workflows_own_commit(self) -> None:
        for job in GH.jobs():
            with self.subTest(job=job):
                with_ = _children(GH.steps(job)[1]["with"])
                self.assertEqual((_scalar(with_["repository"]), _scalar(with_["ref"])),
                                 ("${{ job.workflow_repository }}", "${{ job.workflow_sha }}"))

    def test_each_secret_reaches_only_its_job(self) -> None:
        # (secret, the job that holds its value, {job: the only mention allowed elsewhere: whether it is set})
        cases: list[tuple[str, set[str], dict[str, str]]] = [
            ("secrets.pr_token", {"open-pr"}, {"write": "secrets.pr_token != '' "}),
            ("secrets.dispatch_token_openjd", {"dispatch"}, {}),
            ("secrets.dispatch_token_aws_deadline", {"dispatch"}, {}),
            ("secrets.slack_webhook ", {"notify"}, {}),
            ("secrets.slack_webhook_action", {"notify"}, {})]
        for secret, holders, checks in cases:
            for job in GH.jobs():
                with self.subTest(secret=secret, job=job):
                    found = re.findall(re.escape(secret) + r"[^}]*", _body(GH.job(job)))
                    if job in holders:
                        self.assertTrue(found)
                    else:
                        self.assertEqual(found, [checks[job]] if job in checks else [])

    def test_the_token_jobs_hold_nothing_else(self) -> None:
        for job, command in (("open-pr", "open-pr"), ("dispatch", "dispatch-children")):
            with self.subTest(job=job):
                body = _body(GH.job(job))
                self.assertEqual(_scalar(GH.steps(job)[-1]["run"]),
                                 f"python3 workflow-tooling/.github/scripts/release_train.py {command}")
                for forbidden in ("github.token", "aws-actions/", "pip install", "vars.", "role_arn", "id-token"):
                    self.assertNotIn(forbidden, body)

    def test_no_agent_fix_path_and_no_aws(self) -> None:
        self.assertEqual([j for j in GH.jobs() if j.startswith("fix")], [])
        for forbidden in ("id-token", "aws-actions/", "role_arn", "gateway", "wait_minutes", "aws_region",
                          "RELEASE_TRAIN_WEEKLY"):
            with self.subTest(forbidden=forbidden):
                self.assertNotIn(forbidden, GH.text)

    def test_a_release_needs_the_release_check(self) -> None:
        job = GH.job("release-bump")
        self.assertIn("check-release", _scalar(job["needs"]))
        self.assertIn("needs.check-release.outputs.should_release == 'true'", _expression(_scalar(job["if"])))
        check = _expression(_scalar(GH.job("check-release")["if"]))
        # The bump PR's merge, a release dispatch, and a schedule or check dispatch whose bump had nothing to do.
        self.assertIn("needs.route.outputs.route == 'release'", check)
        # On this fork-testing branch the plan's own rehearsal release PR (kind release) is checked as well.
        self.assertIn("needs.route.outputs.check == 'true' && ((needs.plan.outputs.status == 'noop'", check)
        self.assertIn("RT_CHECK", _children(GH.step("route", "Route the event")["env"]))
        self.assertIn("check", GH.inputs())

    def test_a_waiting_bump_still_checks_the_repositorys_own_commits(self) -> None:
        # A parent's pending release (plan status waiting) must not hold back what this repository merged itself; a
        # plan problem fails the plan job, so notify posts workflow_error and check-release does not run.
        check = _expression(_scalar(GH.job("check-release")["if"]))
        self.assertIn("(needs.plan.outputs.status == 'noop' || needs.plan.outputs.status == 'waiting')", check)
        self.assertNotIn("'problem'", check)
        self.assertNotIn("'write'", check)

    def test_every_notification_is_best_effort_and_one_job_posts_them(self) -> None:
        job = GH.job("notify")
        self.assertIn("always()", _expression(_scalar(job["if"])))
        posts = [s for s in GH.steps("notify") if "run" in s and "rt_notify.py" in _scalar(s["run"])]
        events: set[str] = set()
        for step in posts:
            with self.subTest(step=_scalar(step["name"])):
                self.assertEqual(_scalar(step["continue-on-error"]), "true")
                self.assertIn("timeout-minutes", step)
                self.assertEqual(_scalar(step["run"]).strip(), "python3 workflow-tooling/.github/scripts/rt_notify.py")
                events.add(_scalar(_children(step["env"])["RT_EVENT"]))
        self.assertEqual(events, {"release_pr_opened", "bump_pr_opened", "released", "bump_ci_failed",
                                  "new_model_on_pypi", "workflow_error"})
        self.assertIn("failure", _expression(_scalar(GH.step("notify", "Notify: workflow error")["if"])))


# A bump the plan wrote: the token path (open-pr opens the PR) and the no-token path (write opens it with
# GITHUB_TOKEN and open-pr is skipped).
BUMP: dict[str, dict[str, str]] = {"route": {"route": "bump", "check": "false"},
                                   "plan": {"status": "write", "kind": "bump"}}


class TestJobGraph(TestCase):
    def test_a_bump_pr_opened_with_the_pr_token_is_posted_once(self) -> None:
        results, posts = simulate(GH, {"mode": "live"}, {
            **BUMP, "write": {"open_pr": "{}", "open_pr_flag": "true"},
            "open-pr": {"pr_number": "41", "pr_action": "create"}})
        self.assertEqual((results["write"], results["open-pr"]), ("success", "success"))
        self.assertEqual([(p["RT_EVENT"], p["RT_PR"], p["RT_PR_ACTION"], p["RT_PR_DEFAULT_TOKEN"]) for p in posts],
                         [("bump_pr_opened", "41", "create", "false")])

    def test_a_bump_pr_opened_without_a_pr_token_is_posted_once(self) -> None:
        for action in ("create", "update"):
            with self.subTest(action):
                results, posts = simulate(GH, {"mode": "live"}, {
                    **BUMP, "write": {"open_pr": "", "open_pr_flag": "false", "pr_number": "40",
                                      "pr_action": action}})
                self.assertEqual((results["write"], results["open-pr"]), ("success", "skipped"))
                self.assertEqual(
                    [(p["RT_EVENT"], p["RT_PR"], p["RT_PR_ACTION"], p["RT_PR_DEFAULT_TOKEN"]) for p in posts],
                    [("bump_pr_opened", "40", action, "true")])

    def test_a_bump_that_opened_no_pr_posts_nothing(self) -> None:
        _, posts = simulate(GH, {"mode": "live"}, {**BUMP, "write": {"open_pr": "", "open_pr_flag": "false"}})
        self.assertEqual(posts, [])


if __name__ == "__main__":
    unittest_main()
