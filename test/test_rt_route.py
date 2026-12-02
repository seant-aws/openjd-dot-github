# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# The route table of the GitHub-first release train (rt_route.py): what one event runs. Every answer comes from the
# event payload and the GitHub API, never from a PR's content.

from __future__ import annotations

from typing import Any
from unittest import TestCase, main as unittest_main

import rt_helpers  # noqa: F401 - puts .github/scripts on sys.path

import release_train as rt
import rt_route

REPO = "seant-aws/openjd-sessions-for-python"
SHA = "a" * 40
HEAD = "b" * 40
BOT = {"login": "github-actions[bot]"}
BOT_EMAIL = "41898282+github-actions[bot]@users.noreply.github.com"


class Api:
    def __init__(self, responses: dict[str, Any]) -> None:
        self.responses = responses
        self.calls: list[str] = []

    def __call__(self, method: str, path: str, body: Any = None) -> Any:
        assert method == "GET", (method, path)
        self.calls.append(path)
        if path not in self.responses:
            raise rt.ApiError(404, f"GET {path}: Not Found")
        return self.responses[path]


def bump_pr(**fields: Any) -> dict[str, Any]:
    pr: dict[str, Any] = {"number": 12, "state": "open", "labels": [],
                          "head": {"ref": "bot/rt-bump", "sha": HEAD, "repo": {"full_name": REPO}},
                          "base": {"ref": "rt-ci"}}
    pr.update(fields)
    return pr


def bot_commits(*extra: dict[str, Any]) -> list[dict[str, Any]]:
    return [{"sha": HEAD, "author": BOT, "commit": {"message": "feat!: Require openjd-model 0.19\n\nSigned-off-by: x",
                                                    "author": {"email": BOT_EMAIL}}}, *extra]


def ci_run(**fields: Any) -> dict[str, Any]:
    run: dict[str, Any] = {"name": "Code Quality", "conclusion": "failure", "event": "pull_request", "id": 991,
                           "head_branch": "bot/rt-bump", "head_sha": HEAD, "head_repository": {"full_name": REPO},
                           "pull_requests": [{"number": 12}], "html_url": "https://github.com/x/actions/runs/991"}
    run.update(fields)
    return run


def route(event_name: str, event: dict[str, Any], api: Api | None = None, **kw: Any) -> rt_route.Route:
    args: dict[str, Any] = {"repo": REPO, "default_branch": "rt-ci", "ref": "refs/heads/rt-ci", "mode": "rehearsal",
                            "engine": "github", "schedule": "", "release_input": "false", "ci_workflow": "Code Quality",
                            "has_role": True}
    args.update(kw)
    return rt_route.route(event_name, event, api=api or Api({}), **args)


def release_pull(version: str = "0.19.0", **fields: Any) -> dict[str, Any]:
    pull: dict[str, Any] = {"number": 13, "merged_at": "2026-12-01T00:00:00Z",
                            "head": {"ref": f"bot/release-{version}", "repo": {"full_name": REPO}}}
    pull.update(fields)
    return pull


FIX_API = {f"/repos/{REPO}/pulls/12": bump_pr(), f"/repos/{REPO}/pulls/12/commits": bot_commits()}


class TestEngineAndBranch(TestCase):
    def test_nothing_runs_unless_the_engine_is_github(self) -> None:
        for engine in ("", "gateway", "GitHub ", "githubx"):
            with self.subTest(engine=engine):
                got = route("schedule", {}, engine=engine, schedule="17 6 * * *")
                self.assertEqual((got.kind, got.fix_poll), ("none", False))
                self.assertIn("RELEASE_TRAIN_ENGINE", got.notice)

    def test_nothing_runs_off_the_default_branch(self) -> None:
        got = route("workflow_dispatch", {}, ref="refs/heads/feature")
        self.assertEqual(got.kind, "none")
        self.assertIn("only on the default branch rt-ci", got.notice)

    def test_an_unknown_mode_runs_nothing(self) -> None:
        self.assertEqual(route("schedule", {}, mode="staging").kind, "none")


class TestScheduleAndDispatch(TestCase):
    def test_a_schedule_run_bumps_and_polls_fix_trains_when_the_role_is_set(self) -> None:
        got = route("schedule", {}, schedule="17 6 * * *")
        self.assertEqual((got.kind, got.fix_poll), ("bump", True))
        self.assertFalse(route("schedule", {}, schedule="17 6 * * *", has_role=False).fix_poll)

    def test_a_dispatch_bumps_unless_the_maintainer_asked_for_a_release(self) -> None:
        self.assertEqual(route("workflow_dispatch", {}).kind, "bump")
        self.assertEqual(route("workflow_dispatch", {}, release_input="true").kind, "release")
        self.assertFalse(route("workflow_dispatch", {}).fix_poll)


class TestPush(TestCase):
    def test_the_merge_of_the_bump_pr_starts_the_release(self) -> None:
        api = Api({f"/repos/{REPO}/commits/{SHA}/pulls": [
            {"number": 12, "merged_at": "2026-12-01T00:00:00Z", "head": {"ref": "bot/rt-bump", "repo": {"full_name": REPO}}}]})
        got = route("push", {"after": SHA, "head_commit": {"message": "feat!: Require openjd-model 0.19 (#12)"}}, api)
        self.assertEqual(got.kind, "release")

    def test_a_bump_branch_of_another_repository_is_not_this_repositorys_bump(self) -> None:
        api = Api({f"/repos/{REPO}/commits/{SHA}/pulls": [
            {"number": 12, "merged_at": "x", "head": {"ref": "bot/rt-bump", "repo": {"full_name": "other/fork"}}}]})
        self.assertEqual(route("push", {"after": SHA, "head_commit": {"message": "x"}}, api).kind, "bump")

    def test_the_merge_of_a_release_pr_publishes_a_rehearsal_once(self) -> None:
        event = {"after": SHA, "head_commit": {"message": "chore(release): 0.19.0 (#13)\n\nSigned-off-by: x"}}
        api = Api({f"/repos/{REPO}/commits/{SHA}/pulls": [release_pull()]})
        got = route("push", event, api)
        self.assertEqual((got.kind, got.version, got.sha), ("publish", "0.19.0", SHA))
        tagged = Api({f"/repos/{REPO}/commits/{SHA}/pulls": [release_pull()],
                      f"/repos/{REPO}/git/ref/tags/0.19.0": {"object": {}}})
        self.assertEqual(route("push", event, tagged).kind, "bump")
        # Live: the repository's own Release: Publish publishes; its completion dispatches the children.
        self.assertEqual(route("push", event, api, mode="live").kind, "bump")

    def test_a_release_subject_without_the_trains_merged_release_pr_does_not_publish(self) -> None:
        # Anyone who can push to the default branch can write the subject; only the train's merged release PR of
        # this repository for that version publishes.
        event = {"after": SHA, "head_commit": {"message": "chore(release): 0.19.0 (#13)"}}
        cases: dict[str, list[dict[str, Any]]] = {
            "no PR": [],
            "an unmerged PR": [release_pull(merged_at=None)],
            "another version's release branch": [release_pull("0.18.0")],
            "a fork's release branch": [release_pull(head={"ref": "bot/release-0.19.0",
                                                           "repo": {"full_name": "someone/fork"}})],
            "a person's branch": [release_pull(head={"ref": "release-0.19.0", "repo": {"full_name": REPO}})],
        }
        for name, pulls in cases.items():
            with self.subTest(name):
                api = Api({f"/repos/{REPO}/commits/{SHA}/pulls": pulls})
                self.assertEqual(route("push", event, api).kind, "bump")
                self.assertNotIn(f"/repos/{REPO}/git/ref/tags/0.19.0", api.calls)

    def test_any_other_push_replans_the_bump(self) -> None:
        api = Api({f"/repos/{REPO}/commits/{SHA}/pulls": [{"number": 3, "merged_at": "x",
                                                           "head": {"ref": "fix-x", "repo": {"full_name": REPO}}}]})
        self.assertEqual(route("push", {"after": SHA, "head_commit": {"message": "fix: x (#3)"}}, api).kind, "bump")


class TestReleasePublishRun(TestCase):
    def test_a_successful_live_publish_of_the_default_branch_dispatches_the_children(self) -> None:
        run = {"name": "Release: Publish", "conclusion": "success", "head_branch": "rt-ci",
               "head_repository": {"full_name": REPO}, "head_sha": SHA, "event": "push",
               "path": ".github/workflows/release_publish.yml"}
        tags = Api({f"/repos/{REPO}/tags?per_page=20": [{"name": "0.17.0", "commit": {"sha": "c" * 40}},
                                                         {"name": "0.18.0", "commit": {"sha": SHA}}]})
        got = route("workflow_run", {"workflow_run": run}, tags, mode="live")
        self.assertEqual((got.kind, got.version, got.sha), ("publish", "0.18.0", SHA))
        untagged = Api({f"/repos/{REPO}/tags?per_page=20": [{"name": "0.17.0", "commit": {"sha": "c" * 40}}]})
        self.assertEqual(route("workflow_run", {"workflow_run": run}, untagged, mode="live").kind, "none")
        self.assertEqual(route("workflow_run", {"workflow_run": {**run, "conclusion": "failure"}}, mode="live").kind,
                         "none")
        self.assertEqual(route("workflow_run", {"workflow_run": run}).kind, "none")  # rehearsal publishes itself

    def test_only_the_repositorys_own_release_publish_workflow_on_push_or_dispatch_counts(self) -> None:
        run = {"name": "Release: Publish", "conclusion": "success", "head_branch": "rt-ci", "event": "push",
               "path": ".github/workflows/release_publish.yml", "head_repository": {"full_name": REPO}, "head_sha": SHA}
        tags = {f"/repos/{REPO}/tags?per_page=20": [{"name": "0.18.0", "commit": {"sha": SHA}}]}
        self.assertEqual(route("workflow_run", {"workflow_run": {**run, "event": "workflow_dispatch"}}, Api(tags),
                               mode="live").kind, "publish")
        for name, bad in {"another file named Release: Publish": {"path": ".github/workflows/evil.yml"},
                          "no path": {"path": None},
                          "a path with a ref": {"path": ".github/workflows/release_publish.yml@refs/heads/x"},
                          "a pull_request run": {"event": "pull_request"},
                          "a workflow_run run": {"event": "workflow_run"},
                          "no event": {"event": None}}.items():
            with self.subTest(name):
                api = Api(tags)
                got = route("workflow_run", {"workflow_run": {**run, **bad}}, api, mode="live")
                self.assertEqual(got.kind, "none")
                self.assertTrue(got.notice)
                self.assertEqual(api.calls, [])


class TestFixTrigger(TestCase):
    """The fix agent is asked only for a failed CI run of this repository's own open, untouched bump PR."""

    def test_a_failed_ci_run_of_the_bump_pr_asks_for_a_fix(self) -> None:
        got = route("workflow_run", {"workflow_run": ci_run()}, Api(FIX_API))
        self.assertEqual((got.kind, got.pr, got.head_sha, got.run_id), ("fix", 12, HEAD, 991))

    def test_every_other_ci_run_asks_for_nothing(self) -> None:
        cases: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {
            "succeeded": (ci_run(conclusion="success"), FIX_API),
            "cancelled": (ci_run(conclusion="cancelled"), FIX_API),
            "another branch": (ci_run(head_branch="bot/release-0.19.0"), FIX_API),
            "a fork's PR": (ci_run(head_repository={"full_name": "someone/fork"}), FIX_API),
            "not a PR run": (ci_run(event="push"), FIX_API),
            "another workflow": (ci_run(name="CodeQL"), FIX_API),
            "no PR": (ci_run(pull_requests=[]), FIX_API),
            "PR closed": (ci_run(), {**FIX_API, f"/repos/{REPO}/pulls/12": bump_pr(state="closed")}),
            "PR labelled agent-modified": (ci_run(), {**FIX_API, f"/repos/{REPO}/pulls/12": bump_pr(
                labels=[{"name": "agent-modified"}])}),
            "PR labelled needs-human": (ci_run(), {**FIX_API, f"/repos/{REPO}/pulls/12": bump_pr(
                labels=[{"name": "needs-human"}])}),
            "head moved on": (ci_run(), {**FIX_API, f"/repos/{REPO}/pulls/12": bump_pr(
                head={"ref": "bot/rt-bump", "sha": "f" * 40, "repo": {"full_name": REPO}})}),
            "agent commit": (ci_run(), {**FIX_API, f"/repos/{REPO}/pulls/12/commits": bot_commits(
                {"sha": "d" * 40, "author": BOT, "commit": {"message": "fix: y\n\nAgent-Session: s1",
                                                            "author": {"email": BOT_EMAIL}}})}),
            "a person's commit": (ci_run(), {**FIX_API, f"/repos/{REPO}/pulls/12/commits": bot_commits(
                {"sha": "e" * 40, "author": {"login": "someone"}, "commit": {"message": "fix: z",
                                                                             "author": {"email": "s@example.com"}}})}),
            "bad run id": (ci_run(id="991"), FIX_API),
        }
        for name, (run, responses) in cases.items():
            with self.subTest(name):
                got = route("workflow_run", {"workflow_run": run}, Api(responses))
                self.assertEqual(got.kind, "none")
                self.assertTrue(got.notice)

    def test_a_ci_run_from_a_fork_reads_nothing_from_the_api(self) -> None:
        api = Api(FIX_API)
        route("workflow_run", {"workflow_run": ci_run(head_repository={"full_name": "someone/fork"})}, api)
        self.assertEqual(api.calls, [])


class TestOutputs(TestCase):
    def test_the_route_outputs_are_one_line_each_and_only_the_known_keys(self) -> None:
        got = route("workflow_run", {"workflow_run": ci_run()}, Api(FIX_API))
        self.assertEqual(rt_route.outputs(got), {"route": "fix", "fix_poll": "false", "version": "", "sha": "",
                                                 "pr": "12", "head_sha": HEAD, "run_id": "991"})


if __name__ == "__main__":
    unittest_main()
