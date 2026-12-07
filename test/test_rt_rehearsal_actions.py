# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# Fork testing only (this branch, never upstream): the rehearsal's own tag and prerelease (create_tag_and_prerelease,
# which only its publish job uses), and the forks' dispatch tokens.

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest import TestCase, main as unittest_main

# The upstream tests' fixtures; imported as a module so their TestCase classes do not run twice.
import test_release_train as base
from test_release_train import sh

rt = base.rt
REPO = base.REPO
BRANCH = base.BRANCH


class TagApi(base.FakeApi):
    """The upstream fake plus the tag and release endpoints the rehearsal's publish uses."""

    def __init__(self) -> None:
        super().__init__()
        self.refs: dict[str, dict[str, Any]] = {}
        self.releases: dict[str, dict[str, Any]] = {}

    def __call__(self, method: str, path: str, body: Any = None) -> Any:
        rest = path[len(f"/repos/{REPO}"):]
        if rest.startswith("/git/ref/tags/"):
            self.calls.append((method, path, body))
            if rest not in self.refs:
                raise rt.ApiError(404, "Not Found")
            return self.refs[rest]
        if rest == "/git/tags":
            self.calls.append((method, path, body))
            return {"sha": "e" * 40}
        if rest.startswith("/git/tags/"):
            self.calls.append((method, path, body))
            return {"object": {"sha": self.tag_target}}
        if rest == "/git/refs":
            self.calls.append((method, path, body))
            self.refs[f"/git/ref/tags/{body['ref'].removeprefix('refs/tags/')}"] = {
                "object": {"type": "tag", "sha": body["sha"]}}
            return {}
        if rest.startswith("/releases/tags/"):
            self.calls.append((method, path, body))
            tag = rest.split("/")[-1]
            if tag not in self.releases:
                raise rt.ApiError(404, "Not Found")
            return self.releases[tag]
        if rest == "/releases":
            self.calls.append((method, path, body))
            self.releases[body["tag_name"]] = {"html_url": f"https://github.com/{REPO}/releases/tag/{body['tag_name']}",
                                               "name": body["name"], "prerelease": body["prerelease"]}
            return self.releases[body["tag_name"]]
        return super().__call__(method, path, body)


class TestRehearsalTagValidation(TestCase):
    def setUp(self) -> None:
        self.ctx = rt.Context(repo=REPO, default_branch="trunk", token="", mode="rehearsal",
                              workdir=Path("/nonexistent"), api=base.FakeApi(), download=lambda url, limit: b"")

    def test_tags_are_x_y_z_and_rehearsal_releases_say_so(self) -> None:
        tag = {"kind": "create_tag_and_prerelease", "id": "a|b|publish|0123456789abcdef|0", "tag": "0.15.0",
               "sha": "a" * 40, "title": f"0.15.0 {rt.REHEARSAL_SUFFIX}", "notes": "n"}
        self.assertEqual(rt.validate(tag, self.ctx)["tag"], "0.15.0")
        for bad in ("v0.15.0", "0.15", "0.15.0rc1", "latest"):
            with self.subTest(tag=bad), self.assertRaisesRegex(rt.Refused, "only X.Y.Z"):
                rt.validate({**tag, "tag": bad}, self.ctx)
        with self.assertRaisesRegex(rt.Refused, "rehearsal release must be titled"):
            rt.validate({**tag, "title": "0.15.0"}, self.ctx)

    def test_live_mode_never_creates_a_tag_or_release(self) -> None:
        # In live mode the repository's own release workflow tags and releases; a rehearsal tag would collide.
        tag = {"kind": "create_tag_and_prerelease", "id": "a|b|publish|0123456789abcdef|0", "tag": "0.15.0",
               "sha": "a" * 40, "title": f"0.15.0 {rt.REHEARSAL_SUFFIX}", "notes": "n"}
        for mode in ("live", "", "Rehearsal"):
            self.ctx.mode = mode
            with self.subTest(mode=mode), self.assertRaisesRegex(rt.Refused, "only in rehearsal mode"):
                rt.validate(tag, self.ctx)


class TestTags(base.Repos):
    def setUp(self) -> None:
        super().setUp()
        self.api = TagApi()
        self.ctx.api = self.api
        self.ctx.mode = "rehearsal"

    def action(self, sha: str) -> dict[str, Any]:
        return {"kind": "create_tag_and_prerelease", "id": "t|s|publish|0123456789abcdef|0", "tag": "0.15.0",
                "sha": sha, "title": f"0.15.0 {rt.REHEARSAL_SUFFIX}", "notes": "notes"}

    def test_a_tag_and_prerelease_on_the_default_branch(self) -> None:
        out = rt.do_create_tag_and_prerelease(self.action(self.base), self.ctx)
        self.assertEqual(out, {"tag": "0.15.0", "sha": self.base,
                               "release_url": f"https://github.com/{REPO}/releases/tag/0.15.0"})
        tag_call = next(c for c in self.api.calls if c[1] == f"/repos/{REPO}/git/tags")
        self.assertEqual(tag_call[2]["object"], self.base)
        self.assertTrue(self.api.releases["0.15.0"]["prerelease"])
        # Again: the tag (annotated, at this commit) and the release are already there.
        self.api.tag_target = self.base
        self.assertEqual(rt.do_create_tag_and_prerelease(self.action(self.base), self.ctx)["sha"], self.base)
        self.assertEqual(len([c for c in self.api.calls if c[1] == f"/repos/{REPO}/releases"]), 1)

    def test_a_commit_off_the_default_branch_is_not_tagged(self) -> None:
        tip = sh(self.work, "rev-parse", BRANCH)
        self.bundle()
        rt.do_push(self.bundle(), self.ctx)  # the commit exists on GitHub, but only on the bot branch
        with self.assertRaisesRegex(rt.Refused, "not reachable from trunk"):
            rt.do_create_tag_and_prerelease(self.action(tip), self.ctx)
        self.assertNotIn("0.15.0", self.api.releases)

    def advance_trunk(self) -> str:
        """Another merge lands on the remote's trunk after this job cloned it; returns the new tip."""
        sh(self.work, "switch", "-q", "trunk")
        (self.work / "CHANGELOG.md").write_text("## 0.15.0\n")
        sh(self.work, "add", "CHANGELOG.md")
        sh(self.work, "commit", "-qm", "chore(release): 0.15.0")
        sh(self.work, "push", "-q", str(self.remote), "trunk")
        return sh(self.work, "rev-parse", "HEAD")

    def test_a_commit_merged_after_the_job_cloned_is_tagged(self) -> None:
        # The job's first action clones trunk; the release PR is merged while the job waits for the next handoff.
        self.assertEqual(rt.ensure_clone(self.ctx), self.base)
        merged = self.advance_trunk()
        out = rt.do_create_tag_and_prerelease(self.action(merged), self.ctx)
        self.assertEqual(out["sha"], merged)
        tag_call = next(c for c in self.api.calls if c[1] == f"/repos/{REPO}/git/tags")
        self.assertEqual(tag_call[2]["object"], merged)
        self.assertTrue(self.api.releases["0.15.0"]["prerelease"])

    def test_ensure_clone_returns_the_current_tip_every_time(self) -> None:
        self.assertEqual(rt.ensure_clone(self.ctx), self.base)
        merged = self.advance_trunk()
        self.assertEqual(rt.ensure_clone(self.ctx), merged)
        self.assertEqual(rt.ensure_clone(self.ctx), merged)

    def test_a_tag_at_another_commit_is_refused(self) -> None:
        self.api.refs["/git/ref/tags/0.15.0"] = {"object": {"type": "commit", "sha": "f" * 40}}
        with self.assertRaisesRegex(rt.Refused, "already names ffffffffffff"):
            rt.do_create_tag_and_prerelease(self.action(self.base), self.ctx)


class TestForkDispatchTokens(TestCase):
    """A fork gets its upstream organization's token, in rehearsal mode only, and never the other organization's."""

    def dispatch(self, repo: str, mode: str, tokens: dict[str, str]) -> tuple[dict[str, Any], list[str]]:
        used: list[str] = []

        def api_for(token: str) -> base.DispatchApi:
            used.append(token)
            return base.DispatchApi()

        (result,) = rt.dispatch_children(frozenset({repo}), "openjd-sessions", "0.15.2", tokens, api_for,
                                         sleep=lambda s: None, mode=mode)
        return result, used

    def test_each_fork_gets_its_upstream_orgs_token(self) -> None:
        for repo, token in (("seant-aws/openjd-model-for-python", base.OPENJD_TOKEN),
                            ("seant-aws/openjd-sessions-for-python", base.OPENJD_TOKEN),
                            ("seant-aws/openjd-cli", base.OPENJD_TOKEN),
                            ("Seant-AWS/deadline-cloud-worker-agent", base.AWS_DEADLINE_TOKEN)):
            with self.subTest(repo=repo):
                result, used = self.dispatch(repo, "rehearsal", base.BOTH_TOKENS)
                self.assertEqual((result["ok"], result["outcome"], used), (True, "dispatched", [token]))

    def test_outside_rehearsal_mode_a_fork_is_refused_without_a_token(self) -> None:
        for mode in ("live", "", "staging"):
            with self.subTest(mode=mode):
                result, used = self.dispatch("seant-aws/openjd-cli", mode, base.BOTH_TOKENS)
                self.assertEqual((result["ok"], result["outcome"], used), (False, "refused", []))
                self.assertEqual(rt.dispatch_org("seant-aws/openjd-cli", mode), "seant-aws")

    def test_another_seant_aws_repository_is_refused(self) -> None:
        result, used = self.dispatch("seant-aws/openjd-rs", "rehearsal", base.BOTH_TOKENS)
        self.assertEqual((result["outcome"], used), ("refused", []))

    def test_a_fork_without_its_orgs_token_skips_without_the_other_token(self) -> None:
        result, used = self.dispatch("seant-aws/deadline-cloud-worker-agent", "rehearsal",
                                     {"openjobdescription": base.OPENJD_TOKEN})
        self.assertEqual((result["ok"], result["outcome"], used), (False, "no-token", []))
        self.assertIn("aws-deadline", result["error"])


if __name__ == "__main__":
    unittest_main()
