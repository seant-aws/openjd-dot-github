# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# Fork testing only (this branch, never upstream): the rehearsal's planning. Its bump targets the parents' newest fork
# prereleases with assets (rt_bump.py), it plans its own release PR (rt_plan.py, rt_release.py), and its route
# publishes the merge of that PR (rt_route.py).

from __future__ import annotations

import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from unittest import TestCase, main as unittest_main

from rt_helpers import commit, init_repo, sh

import release_train as rt
import rt_bump
import rt_plan
import rt_release
import rt_route
from rt_bump import Parent
from test_rt_bump import CLI_PYPROJECT, SESSIONS_PYPROJECT, WA_PYPROJECT

CARGO_TOML = ('[package]\nname = "openjd-python"\n\n[dependencies]\nopenjd-expr = "0.17.0"\nopenjd-model = "0.16.0"\n'
              'openjd-sessions = "0.11.0"\n# openjd-model = "0.1.0"\npyo3 = { version = "0.29.3" }\n')

# FORK-ONLY(rehearsal-mode): the next-version fixture rt_release.py's own tests used upstream.
OPENJD_PSR = ('[project]\nname = "openjd-cli"\n\n[tool.semantic_release]\nmajor_on_zero = false\n\n'
              '[tool.semantic_release.commit_parser_options]\nallowed_tags = ["build", "chore", "ci", "docs", "feat", '
              '"fix", "perf", "style", "refactor", "test"]\nminor_tags = []\npatch_tags = ["chore", "feat", "fix", '
              '"perf", "refactor"]\n')


SUFFIX = "(release-train rehearsal, not an official release)"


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
    """The published releases a rehearsal bump reads: PyPI, crates.io and the forks' rehearsal releases."""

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


class TestRehearsalPlanBump(TestCase):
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


REPO = "seant-aws/openjd-sessions-for-python"
PSR = ('\n[tool.semantic_release]\nmajor_on_zero = false\n\n[tool.semantic_release.commit_parser_options]\n'
       'minor_tags = []\npatch_tags = ["chore", "feat", "fix", "perf", "refactor"]\n')
PARENTS = "openjd-model=seant-aws/openjd-model-for-python"
WEDNESDAY = datetime(2026, 12, 2, 6, 17, tzinfo=timezone.utc)


class PlanApi:
    def __init__(self, open_prs: list[dict[str, Any]] | None = None) -> None:
        self.open_prs = open_prs or []
        self.calls: list[str] = []

    def __call__(self, method: str, path: str, body: Any = None) -> Any:
        assert method == "GET", (method, path)
        self.calls.append(path)
        if path.startswith(f"/repos/{REPO}/pulls?"):
            return self.open_prs
        raise AssertionError(path)


class TestRehearsalReleasePlan(TestCase):
    """A rehearsal plans its own release PR, bot/release-X.Y.Z, with the rehearsal footer."""


    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.repo = init_repo(self.tmp / "repo", "rt-ci")
        commit(self.repo, {"pyproject.toml": SESSIONS_PYPROJECT + PSR, "CHANGELOG.md": "## 0.17.0 (2026-11-20)\n"},
               "init", date="2026-11-20T00:00:00+00:00")
        sh(self.repo, "tag", "0.17.0")
        self.out = self.tmp / "out"

    def run_plan(self, route: str = "bump", sources: Sources | None = None, api: PlanApi | None = None,
                 check: bool = False, mode: str = "rehearsal") -> rt_plan.PlanResult:
        return rt_plan.plan_job(
            route=route, mode=mode, repo=REPO, repo_dir=self.repo, parents_text=PARENTS, api=api or PlanApi(),
            sources=sources or Sources(releases={"seant-aws/openjd-model-for-python": [release("0.19.0")]}),
            out_dir=self.out, remote_head=lambda branch: "", fetch_branch=lambda branch: None, today="2026-12-02",
            check=check)

    def test_a_check_run_with_nothing_to_bump_plans_the_release(self) -> None:
        commit(self.repo, {"src.py": "x"}, "fix: a bug (#3)", date="2026-11-25T00:00:00+00:00")
        sources = Sources(releases={"seant-aws/openjd-model-for-python": [release("0.18.1")]})
        self.assertEqual(self.run_plan(sources=sources).status, "noop")
        got = self.run_plan(sources=sources, check=True)
        self.assertEqual((got.status, got.kind), ("write", "release"))
        plan = rt.parse_plan((self.out / "plan.json").read_text())
        self.assertEqual((plan["branch"], plan["title"]), ("bot/release-0.17.1", "chore(release): 0.17.1"))
        self.assertIn("release-train rehearsal, not an official release", plan["body"])

    def test_a_release_waits_for_an_open_release_pr(self) -> None:
        commit(self.repo, {"src.py": "x"}, "fix: a bug (#3)")
        api = PlanApi([{"number": 9, "head": {"ref": "bot/release-0.17.1"}}])
        got = self.run_plan(route="release", api=api)
        self.assertEqual(got.status, "noop")
        self.assertIn("bot/release-0.17.1 is open", got.message)

    def test_nothing_releasable_is_no_release(self) -> None:
        commit(self.repo, {"README.md": "x"}, "docs: words")
        self.assertEqual(self.run_plan(route="release").status, "noop")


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


SHA = "a" * 40


class RouteApi:
    def __init__(self, responses: dict[str, Any]) -> None:
        self.responses = responses
        self.calls: list[str] = []

    def __call__(self, method: str, path: str, body: Any = None) -> Any:
        assert method == "GET", (method, path)
        self.calls.append(path)
        if path not in self.responses:
            raise rt.ApiError(404, f"GET {path}: Not Found")
        return self.responses[path]


def route(event_name: str, event: dict[str, Any], api: RouteApi | None = None, **kw: Any) -> rt_route.Route:
    args: dict[str, Any] = {"repo": REPO, "default_branch": "rt-ci", "ref": "refs/heads/rt-ci", "mode": "rehearsal",
                            "release_input": "false", "check_input": "false", "ci_workflow": "Code Quality"}
    args.update(kw)
    return rt_route.route(event_name, event, api=api or RouteApi({}), **args)


def release_pull(version: str = "0.19.0", **fields: Any) -> dict[str, Any]:
    pull: dict[str, Any] = {"number": 13, "merged_at": "2026-12-01T00:00:00Z",
                            "head": {"ref": f"bot/release-{version}", "repo": {"full_name": REPO}}}
    pull.update(fields)
    return pull


class TestRehearsalPublishRoute(TestCase):

    def test_the_merge_of_a_release_pr_publishes_a_rehearsal_once(self) -> None:
        event = {"after": SHA, "head_commit": {"message": "chore(release): 0.19.0 (#13)\n\nSigned-off-by: x"}}
        api = RouteApi({f"/repos/{REPO}/commits/{SHA}/pulls": [release_pull()]})
        got = route("push", event, api)
        self.assertEqual((got.kind, got.version, got.sha), ("publish", "0.19.0", SHA))
        tagged = RouteApi({f"/repos/{REPO}/commits/{SHA}/pulls": [release_pull()],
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
                api = RouteApi({f"/repos/{REPO}/commits/{SHA}/pulls": pulls})
                self.assertEqual(route("push", event, api).kind, "bump")
                self.assertNotIn(f"/repos/{REPO}/git/ref/tags/0.19.0", api.calls)

    def test_a_rehearsal_ignores_release_publish(self) -> None:
        # A rehearsal publishes itself; Release: Publish, should a fork run it, is not the train's.
        run = {"name": "Release: Publish", "conclusion": "success", "head_branch": "rt-ci", "event": "push",
               "path": ".github/workflows/release_publish.yml", "head_repository": {"full_name": REPO}, "head_sha": SHA}
        tags = RouteApi({f"/repos/{REPO}/tags?per_page=20": [{"name": "0.18.0", "commit": {"sha": SHA}}]})
        got = route("workflow_run", {"workflow_run": run}, tags)
        self.assertEqual(got.kind, "none")
        self.assertIn("a rehearsal publishes itself", got.notice)
        self.assertEqual(tags.calls, [])
        self.assertEqual(route("workflow_run", {"workflow_run": run}, tags, mode="live").kind, "publish")


if __name__ == "__main__":
    unittest_main()
