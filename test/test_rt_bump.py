# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# Bump planning of the GitHub-first release train (rt_bump.py): which parent releases a repository's pins move to,
# when it waits instead, and whether an open bump PR already holds the plan (one bump branch per repository).

from __future__ import annotations

from typing import Any
from unittest import TestCase, main as unittest_main

import rt_helpers  # noqa: F401 - puts .github/scripts on sys.path

import rt_bump
from rt_bump import Parent

SUFFIX = "(release-train rehearsal, not an official release)"
SESSIONS_PYPROJECT = ('[project]\nname = "openjd-sessions"\ndependencies = [\n  "pywin32 >= 307",\n'
                      '  "openjd-model >= 0.18,< 0.19",\n]\n\n[tool.other]\ndependencies = ["openjd-model == 0.1"]\n')
CLI_PYPROJECT = ('[project]\nname = "openjd-cli"\ndependencies = [\n  "openjd-sessions >= 0.16,< 0.17",\n'
                 '  "openjd-model >= 0.17,< 0.18"\n]\n')
WA_PYPROJECT = ('[project]\nname = "deadline-cloud-worker-agent"\ndependencies = [\n'
                '    "openjd-sessions == 0.15.0",\n    "openjd-model >= 0.16, < 0.17",\n]\n')
CARGO_TOML = ('[package]\nname = "openjd-python"\n\n[dependencies]\nopenjd-expr = "0.17.0"\nopenjd-model = "0.16.0"\n'
              'openjd-sessions = "0.11.0"\n# openjd-model = "0.1.0"\npyo3 = { version = "0.29.3" }\n')


def wheel_asset(package: str, version: str) -> dict[str, Any]:
    name = package.replace("-", "_")
    return {"name": f"{name}-{version}-py3-none-any.whl", "browser_download_url": f"https://example.invalid/{name}.whl",
            "size": 10, "digest": "sha256:" + "0" * 64}


def release(version: str, assets: bool = True, prerelease: bool = True, package: str = "openjd-model",
            title: str = "") -> dict[str, Any]:
    files: list[dict[str, Any]] = []
    if assets:
        files = [wheel_asset(package, version),
                 {"name": f"{package.replace('-', '_')}-{version}.tar.gz", "browser_download_url": "https://x.invalid/s",
                  "size": 10, "digest": "sha256:" + "1" * 64}]
    return {"tag_name": version, "name": title or f"{version} {SUFFIX}", "prerelease": prerelease, "draft": False,
            "assets": files}


class Sources:
    """The published releases a bump reads: PyPI, crates.io and the forks' rehearsal GitHub Releases."""

    def __init__(self, pypi: dict[str, str] | None = None, crates: dict[str, str] | None = None,
                 releases: dict[str, list[dict[str, Any]]] | None = None,
                 requires: dict[tuple[str, str], list[str]] | None = None) -> None:
        self.pypi = pypi or {}
        self.crates = crates or {}
        self.fork_releases = releases or {}
        self.requires = requires or {}
        self.asked: list[str] = []

    def pypi_latest(self, package: str) -> str | None:
        self.asked.append(f"pypi:{package}")
        return self.pypi.get(package)

    def pypi_requires(self, package: str, version: str) -> list[str]:
        self.asked.append(f"pypi-requires:{package}=={version}")
        return self.requires.get((package, version), [])

    def crate_latest(self, name: str) -> str:
        self.asked.append(f"crate:{name}")
        return self.crates[name]

    def releases(self, repo: str) -> list[dict[str, Any]]:
        self.asked.append(f"releases:{repo}")
        return self.fork_releases.get(repo, [])

    def asset_requires(self, asset: dict[str, Any]) -> list[str]:
        self.asked.append(f"asset:{asset['name']}")
        for (package, version), lines in self.requires.items():
            if asset["name"].startswith(f"{package.replace('-', '_')}-{version}-"):
                return lines
        return []


MODEL = Parent("openjd-model", "seant-aws/openjd-model-for-python", rt_bump.PIN)
SESSIONS = Parent("openjd-sessions", "seant-aws/openjd-sessions-for-python", rt_bump.PIN)
CLI_ORDER = Parent("openjd-cli", "seant-aws/openjd-cli", rt_bump.ORDER)


class TestParents(TestCase):
    def test_the_parents_input_names_pinned_ordering_and_crate_parents(self) -> None:
        self.assertEqual(rt_bump.parse_parents(
            "openjd-model=seant-aws/openjd-model-for-python, openjd-cli=seant-aws/openjd-cli?order\ncrate:openjd-expr"),
            [MODEL, CLI_ORDER, Parent("openjd-expr", "", rt_bump.CRATE)])

    def test_a_malformed_parent_is_refused(self) -> None:
        for bad in ("openjd-model", "openjd-model=nope", "openjd-model=a/b?later", "crate:", "=a/b", "x=a/../b"):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "parent"):
                rt_bump.parse_parents(bad)


class TestRehearsalTargets(TestCase):
    def test_the_newest_rehearsal_prerelease_with_assets_is_the_target(self) -> None:
        sources = Sources(pypi={"openjd-model": "0.14.0"}, releases={MODEL.repo: [
            release("0.20.0", assets=False), release("0.19.0"), release("0.18.0")]})
        targets, problems = rt_bump.resolve_targets([MODEL], "rehearsal", sources)
        self.assertEqual(problems, [])
        self.assertEqual((targets["openjd-model"].version, targets["openjd-model"].source), ("0.19.0", "rehearsal"))

    def test_a_release_that_is_not_a_titled_rehearsal_prerelease_is_ignored(self) -> None:
        sources = Sources(pypi={"openjd-model": "0.14.0"}, releases={MODEL.repo: [
            release("0.21.0", prerelease=False), release("0.20.0", title="0.20.0"), release("v0.19.0")]})
        targets, _ = rt_bump.resolve_targets([MODEL], "rehearsal", sources)
        self.assertEqual((targets["openjd-model"].version, targets["openjd-model"].source), ("0.14.0", "pypi"))

    def test_pypi_wins_when_it_is_newer_than_every_rehearsal(self) -> None:
        sources = Sources(pypi={"openjd-model": "0.30.0"}, releases={MODEL.repo: [release("0.19.0")]})
        targets, _ = rt_bump.resolve_targets([MODEL], "rehearsal", sources)
        self.assertEqual(targets["openjd-model"].version, "0.30.0")

    def test_live_mode_never_reads_the_fork_releases(self) -> None:
        sources = Sources(pypi={"openjd-model": "0.14.0"}, releases={MODEL.repo: [release("0.19.0")]})
        targets, _ = rt_bump.resolve_targets([MODEL], "live", sources)
        self.assertEqual(targets["openjd-model"].version, "0.14.0")
        self.assertNotIn(f"releases:{MODEL.repo}", sources.asked)

    def test_a_parent_with_no_release_anywhere_is_a_problem(self) -> None:
        _, problems = rt_bump.resolve_targets([MODEL], "rehearsal", Sources())
        self.assertEqual(problems, ["openjd-model has no published release"])


class TestPlanBump(TestCase):
    def test_a_new_minor_moves_the_floor_and_the_cap_with_a_library_commit(self) -> None:
        sources = Sources(pypi={"openjd-model": "0.14.0"}, releases={MODEL.repo: [release("0.19.0")]})
        plan = rt_bump.plan_bump("openjd-sessions-for-python", {"pyproject.toml": SESSIONS_PYPROJECT}, [MODEL],
                                 "rehearsal", sources)
        self.assertEqual(plan.status, "edit")
        self.assertEqual(plan.subject, "feat!: Require openjd-model 0.19")
        self.assertEqual(plan.files["pyproject.toml"],
                         SESSIONS_PYPROJECT.replace('"openjd-model >= 0.18,< 0.19"', '"openjd-model >= 0.19,< 0.20"'))
        self.assertIn("openjd-model >= 0.18,< 0.19 -> >= 0.19,< 0.20 in pyproject.toml", plan.body)

    def test_a_version_the_pins_admit_is_nothing_to_do(self) -> None:
        sources = Sources(releases={MODEL.repo: [release("0.18.3")]})
        plan = rt_bump.plan_bump("openjd-sessions-for-python", {"pyproject.toml": SESSIONS_PYPROJECT}, [MODEL],
                                 "rehearsal", sources)
        self.assertEqual((plan.status, plan.files), ("noop", {}))

    def test_a_target_below_the_pinned_floor_is_nothing_to_do_not_a_problem(self) -> None:
        # The fork already pins a rehearsal model above PyPI, and that rehearsal has no assets.
        sources = Sources(pypi={"openjd-model": "0.14.0"}, releases={MODEL.repo: [release("0.18.0", assets=False)]})
        plan = rt_bump.plan_bump("openjd-sessions-for-python", {"pyproject.toml": SESSIONS_PYPROJECT}, [MODEL],
                                 "rehearsal", sources)
        self.assertEqual(plan.status, "noop")
        self.assertEqual(plan.reasons, ["openjd-model: the newest release 0.14.0 is below the pin >= 0.18,< 0.19"])

    def test_a_parent_missing_from_the_dependencies_is_a_problem(self) -> None:
        sources = Sources(releases={MODEL.repo: [release("0.19.0")]})
        plan = rt_bump.plan_bump("openjd-sessions-for-python", {"pyproject.toml": "[project]\ndependencies = []\n"},
                                 [MODEL], "rehearsal", sources)
        self.assertEqual(plan.status, "problem")
        self.assertEqual(plan.reasons, ["openjd-model is not a dependency in pyproject.toml"])

    def test_a_published_parent_that_caps_another_target_makes_the_child_wait(self) -> None:
        # cli: model 0.19 is out, but the newest sessions still requires model < 0.19.
        sources = Sources(releases={
            MODEL.repo: [release("0.19.0")],
            SESSIONS.repo: [release("0.17.0", package="openjd-sessions")]},
            requires={("openjd-sessions", "0.17.0"): ["openjd-model >= 0.18, < 0.19", "pywin32; sys_platform == 'win32'"]})
        plan = rt_bump.plan_bump("openjd-cli", {"pyproject.toml": CLI_PYPROJECT}, [SESSIONS, MODEL], "rehearsal",
                                 sources)
        self.assertEqual(plan.status, "waiting")
        self.assertEqual(plan.reasons, ["openjd-sessions 0.17.0 requires openjd-model<0.19,>=0.18, which excludes "
                                        "openjd-model 0.19.0"])
        self.assertEqual(plan.files, {})

    def test_once_every_parent_admits_the_others_both_pins_move_in_one_commit(self) -> None:
        sources = Sources(releases={
            MODEL.repo: [release("0.19.0")],
            SESSIONS.repo: [release("0.18.0", package="openjd-sessions")]},
            requires={("openjd-sessions", "0.18.0"): ["openjd-model >= 0.19, < 0.20"]})
        plan = rt_bump.plan_bump("openjd-cli", {"pyproject.toml": CLI_PYPROJECT}, [SESSIONS, MODEL], "rehearsal",
                                 sources)
        self.assertEqual(plan.status, "edit")
        self.assertEqual(plan.subject, "feat!: Require openjd-sessions 0.18 and openjd-model 0.19")
        self.assertIn('"openjd-sessions >= 0.18,< 0.19"', plan.files["pyproject.toml"])
        self.assertIn('"openjd-model >= 0.19,< 0.20"', plan.files["pyproject.toml"])

    def test_the_worker_agent_waits_for_cli_its_ordering_parent(self) -> None:
        # The worker agent pins model and sessions only; cli's newest release still caps model below the target.
        sources = Sources(releases={
            MODEL.repo: [release("0.19.0")],
            SESSIONS.repo: [release("0.18.0", package="openjd-sessions")],
            CLI_ORDER.repo: [release("0.10.0", package="openjd-cli")]},
            requires={("openjd-sessions", "0.18.0"): ["openjd-model >= 0.19, < 0.20"],
                      ("openjd-cli", "0.10.0"): ["openjd-model >= 0.18,< 0.19", "openjd-sessions >= 0.17,< 0.18"]})
        plan = rt_bump.plan_bump("deadline-cloud-worker-agent", {"pyproject.toml": WA_PYPROJECT},
                                 [MODEL, SESSIONS, CLI_ORDER], "rehearsal", sources)
        self.assertEqual(plan.status, "waiting")
        self.assertEqual(plan.reasons, [
            "openjd-cli 0.10.0 requires openjd-model<0.19,>=0.18, which excludes openjd-model 0.19.0",
            "openjd-cli 0.10.0 requires openjd-sessions<0.18,>=0.17, which excludes openjd-sessions 0.18.0"])

    def test_the_worker_agent_bumps_once_cli_admits_the_new_pins_and_never_pins_cli(self) -> None:
        sources = Sources(releases={
            MODEL.repo: [release("0.19.0")],
            SESSIONS.repo: [release("0.18.0", package="openjd-sessions")],
            CLI_ORDER.repo: [release("0.11.0", package="openjd-cli")]},
            requires={("openjd-sessions", "0.18.0"): ["openjd-model >= 0.19, < 0.20"],
                      ("openjd-cli", "0.11.0"): ["openjd-model >= 0.19,< 0.20", "openjd-sessions >= 0.18,< 0.19"]})
        plan = rt_bump.plan_bump("deadline-cloud-worker-agent", {"pyproject.toml": WA_PYPROJECT},
                                 [MODEL, SESSIONS, CLI_ORDER], "rehearsal", sources)
        self.assertEqual(plan.status, "edit")
        self.assertEqual(plan.subject, "chore(deps): bump openjd-model to 0.19 and openjd-sessions to 0.18.0")
        self.assertNotIn("openjd-cli", plan.files["pyproject.toml"])
        self.assertIn('"openjd-sessions == 0.18.0"', plan.files["pyproject.toml"])

    def test_the_model_bindings_move_to_the_newest_crates(self) -> None:
        crates = [Parent(c, "", rt_bump.CRATE) for c in ("openjd-expr", "openjd-model", "openjd-sessions")]
        sources = Sources(crates={"openjd-expr": "0.18.0", "openjd-model": "0.17.0", "openjd-sessions": "0.11.2"})
        plan = rt_bump.plan_bump("openjd-model-for-python", {"rust-bindings/Cargo.toml": CARGO_TOML}, crates,
                                 "rehearsal", sources)
        self.assertEqual(plan.status, "edit")
        self.assertEqual(plan.subject, "feat!: Bump openjd-* Rust crates to the openjd-model 0.17.0 release")
        text = plan.files["rust-bindings/Cargo.toml"]
        self.assertIn('openjd-expr = "0.18.0"\nopenjd-model = "0.17.0"\nopenjd-sessions = "0.11.0"\n', text)
        self.assertIn('# openjd-model = "0.1.0"', text)
        # openjd-sessions 0.11.2 is inside its caret pin: the manifest keeps it, the lock still moves it.
        self.assertEqual([(h.pin.package, h.version) for h in plan.held], [("openjd-sessions", "0.11.2")])


def pr(labels: tuple[str, ...] = (), number: int = 7, head_sha: str = "c" * 40) -> dict[str, Any]:
    return {"number": number, "state": "open", "labels": [{"name": n} for n in labels],
            "head": {"ref": "bot/rt-bump", "sha": head_sha, "repo": {"full_name": "seant-aws/openjd-cli"}},
            "base": {"ref": "rt-ci"}}


BOT_COMMIT = {"sha": "c" * 40, "author": {"login": "github-actions[bot]"},
              "commit": {"message": "feat!: Require openjd-model 0.19\n\nSigned-off-by: github-actions[bot]",
                         "author": {"email": "41898282+github-actions[bot]@users.noreply.github.com"}}}
AGENT_COMMIT = {"sha": "d" * 40, "author": {"login": "github-actions[bot]"},
                "commit": {"message": "fix: rename\n\nAgent-Session: abc\n",
                           "author": {"email": "41898282+github-actions[bot]@users.noreply.github.com"}}}
PERSON_COMMIT = {"sha": "e" * 40, "author": {"login": "someone"},
                 "commit": {"message": "fix: by hand", "author": {"email": "someone@example.com"}}}


class TestDedupe(TestCase):
    """One bump branch per repository: the open PR is the state."""

    def plan(self, version: str = "0.19.0") -> rt_bump.BumpPlan:
        sources = Sources(releases={MODEL.repo: [release(version)]})
        return rt_bump.plan_bump("openjd-sessions-for-python", {"pyproject.toml": SESSIONS_PYPROJECT}, [MODEL],
                                 "rehearsal", sources)

    def test_no_open_pr_creates_one(self) -> None:
        self.assertEqual(rt_bump.dedupe(self.plan(), None, {}, []).action, "create")

    def test_an_open_pr_that_already_holds_the_planned_pins_is_nothing_to_do(self) -> None:
        plan = self.plan()
        decision = rt_bump.dedupe(plan, pr(), dict(plan.files), [BOT_COMMIT])
        self.assertEqual((decision.action, decision.number), ("noop", 7))

    def test_a_newer_release_rebuilds_the_bot_pr_on_its_current_head(self) -> None:
        older = self.plan("0.19.0")
        decision = rt_bump.dedupe(self.plan("0.20.0"), pr(), dict(older.files), [BOT_COMMIT])
        self.assertEqual((decision.action, decision.number, decision.lease), ("update", 7, "c" * 40))

    def test_an_agent_modified_or_needs_human_pr_is_left_with_one_comment(self) -> None:
        older = self.plan("0.19.0")
        cases = {"label agent-modified": (pr(("agent-modified",)), [BOT_COMMIT]),
                 "label needs-human": (pr(("needs-human",)), [BOT_COMMIT]),
                 "Agent-Session trailer": (pr(), [BOT_COMMIT, AGENT_COMMIT]),
                 "a person's commit": (pr(), [BOT_COMMIT, PERSON_COMMIT])}
        for name, (open_pr, commits) in cases.items():
            with self.subTest(name):
                decision = rt_bump.dedupe(self.plan("0.20.0"), open_pr, dict(older.files), commits)
                self.assertEqual(decision.action, "comment")
                self.assertIn("feat!: Require openjd-model 0.20", decision.comment)
                self.assertIn("close this PR to restart", decision.comment)
                self.assertIn(rt_bump.comment_marker("feat!: Require openjd-model 0.20"), decision.comment)

    def test_an_agent_modified_pr_that_holds_the_plan_gets_no_comment(self) -> None:
        plan = self.plan()
        decision = rt_bump.dedupe(plan, pr(("agent-modified",)), dict(plan.files), [BOT_COMMIT, AGENT_COMMIT])
        self.assertEqual(decision.action, "noop")


if __name__ == "__main__":
    unittest_main()
