# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# The release PR of the GitHub-first release train (rt_release.py): the next version from the repository's own
# semantic-release rules and the CHANGELOG section of the release commit.

from __future__ import annotations

import tempfile
from pathlib import Path
from unittest import TestCase, main as unittest_main

from rt_helpers import commit, init_repo, sh

import rt_release
from rt_release import Commit, PsrConfig

OPENJD_PSR = ('[project]\nname = "openjd-cli"\n\n[tool.semantic_release]\nmajor_on_zero = false\n\n'
              '[tool.semantic_release.commit_parser_options]\nallowed_tags = ["build", "chore", "ci", "docs", "feat", '
              '"fix", "perf", "style", "refactor", "test"]\nminor_tags = []\npatch_tags = ["chore", "feat", "fix", '
              '"perf", "refactor"]\n')


class TestVersion(TestCase):
    config = PsrConfig.from_pyproject(OPENJD_PSR)

    def test_the_repositorys_rules_decide_the_next_version(self) -> None:
        cases = [(["feat!: Require openjd-model 0.19 (#12)"], "0.11.0"),  # breaking on 0.x is a minor
                 (["feat: add a flag"], "0.10.1"),  # minor_tags = [] makes feat a patch here
                 (["docs: words", "fix: a bug"], "0.10.1"),
                 (["docs: words", "ci: x"], None),
                 (["chore(release): 0.10.0"], "0.10.1")]
        for messages, expected in cases:
            with self.subTest(messages=messages):
                commits = [Commit(str(i) * 40, m) for i, m in enumerate(messages)]
                self.assertEqual(rt_release.next_version("0.10.0", commits, self.config), expected)

    def test_a_squash_commit_is_read_commit_by_commit(self) -> None:
        squash = Commit("a" * 40, "docs: retitled squash (#5)\n\n* fix!: break the api surface\n\n* docs: more words")
        self.assertEqual(rt_release.next_version("0.10.0", [squash], self.config), "0.11.0")

    def test_merge_commits_are_ignored(self) -> None:
        self.assertIsNone(rt_release.next_version("0.10.0", [Commit("a" * 40, "fix: x", parents=2)], self.config))


class TestPlanRelease(TestCase):
    def setUp(self) -> None:
        self.repo = init_repo(Path(tempfile.mkdtemp()) / "repo", "rt-ci")
        commit(self.repo, {"pyproject.toml": OPENJD_PSR, "CHANGELOG.md": "## 0.10.0 (2026-11-01)\n\nold\n"}, "init")
        sh(self.repo, "tag", "0.10.0")

    def test_the_release_commit_prepends_the_new_section(self) -> None:
        sha = commit(self.repo, {"pyproject.toml": OPENJD_PSR + "\n"}, "feat!: Require openjd-model 0.19 (#12)")
        plan = rt_release.plan_release(self.repo, "HEAD", "https://github.com/seant-aws/openjd-cli",
                                       "openjd-cli", "2026-12-01")
        assert plan is not None
        self.assertEqual((plan.version, plan.previous_tag, plan.title), ("0.11.0", "0.10.0", "chore(release): 0.11.0"))
        self.assertTrue(plan.changelog.startswith("## 0.11.0 (2026-12-01)\n"))
        self.assertTrue(plan.changelog.endswith("## 0.10.0 (2026-11-01)\n\nold\n"))
        self.assertIn(f"https://github.com/seant-aws/openjd-cli/commit/{sha}", plan.notes)
        self.assertNotIn("0.10.0 (2026-11-01)", plan.notes)

    def test_nothing_releasable_is_no_release(self) -> None:
        commit(self.repo, {"README.md": "x"}, "docs: words")
        self.assertIsNone(rt_release.plan_release(self.repo, "HEAD", "u", "openjd-cli", "2026-12-01"))

    def test_the_highest_reachable_release_tag_is_the_previous_release(self) -> None:
        commit(self.repo, {"a": "1"}, "fix: one")
        sh(self.repo, "tag", "0.10.1")
        sh(self.repo, "tag", "not-a-version")
        commit(self.repo, {"a": "2"}, "fix: two")
        plan = rt_release.plan_release(self.repo, "HEAD", "u", "openjd-cli", "2026-12-01")
        assert plan is not None
        self.assertEqual((plan.previous_tag, plan.version), ("0.10.1", "0.10.2"))

    def test_the_worker_agent_gets_its_own_notes_style_with_a_dependencies_section(self) -> None:
        commit(self.repo, {"a": "1"}, "chore(deps): bump openjd-model to 0.19 (#4)")
        plan = rt_release.plan_release(self.repo, "HEAD", "u", "deadline-cloud-worker-agent", "2026-12-01")
        assert plan is not None
        self.assertIn("### Dependencies\n* bump openjd-model to 0.19 (#4)", plan.notes)


if __name__ == "__main__":
    unittest_main()
