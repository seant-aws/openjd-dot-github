# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# The release train's script (release_train.py): what an action may do, the paths a bot branch may not change, and
# the children's dispatch after a release.

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import tempfile
from pathlib import Path
from typing import Any
from unittest import TestCase, main as unittest_main, mock

# Re-exported for the modules that import the workflow reader from here.
from rt_helpers import GIT_ENV as ENV, Workflow, _body, _children, _expression, _scalar, sh  # noqa: F401

import release_train as rt

REPO = "example-owner/example-repo"
BRANCH = "bot/sessions-openjd-model-0.15.0"


class FakeApi:
    """The GitHub REST calls the script makes, against an in-memory repository."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, Any]] = []
        self.prs: dict[int, dict[str, Any]] = {}
        self.labels: set[str] = set()

    def pr(self, number: int, branch: str = BRANCH, head: str = "a" * 40, **fields: Any) -> dict[str, Any]:
        self.prs[number] = {"number": number, "html_url": f"https://github.com/{REPO}/pull/{number}", "state": "open",
                            "merged": False, "merge_commit_sha": None, "labels": [],
                            "head": {"ref": branch, "sha": head, "repo": {"full_name": REPO}},
                            "base": {"ref": "trunk"}, **fields}
        return self.prs[number]

    def __call__(self, method: str, path: str, body: Any = None) -> Any:
        self.calls.append((method, path, body))
        rest = path[len(f"/repos/{REPO}"):]
        assert path.startswith(f"/repos/{REPO}"), path
        if method == "GET" and rest.startswith("/pulls?"):
            return [p for p in self.prs.values() if p["state"] == "open" and p["head"]["ref"] == BRANCH]
        if method == "POST" and rest == "/pulls":
            return self.pr(len(self.prs) + 20, body["head"])
        if rest.startswith("/pulls/"):
            if method == "PATCH":
                self.prs[int(rest.split("/")[2])].update(body)
            return self.prs[int(rest.split("/")[2])]
        if rest.startswith("/labels"):
            if method == "GET" and rest.split("/")[-1] not in self.labels:
                raise rt.ApiError(404, "Not Found")
            if method == "POST":
                self.labels.add(body["name"])
            return {}
        if method == "POST" and rest.startswith("/issues/") and rest.endswith("/comments"):
            return {"html_url": f"https://github.com/{REPO}/pull/{rest.split('/')[2]}#comment"}
        if method == "POST" and rest.startswith("/actions/workflows/") and rest.endswith("/dispatches"):
            return None
        if rest.startswith("/issues/") and rest.endswith("/labels"):
            self.prs[int(rest.split("/")[2])]["labels"] += [{"name": n} for n in body["labels"]]
            return []
        raise AssertionError(f"unexpected {method} {path}")


class Repos(TestCase):
    """A local stand-in for the GitHub repository (trunk with history) and a train clone with a bot branch."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.remote = self.tmp / "remote.git"
        subprocess.run(["git", "init", "--bare", "-q", "-b", "trunk", str(self.remote)], check=True, env=ENV)
        self.work = self.tmp / "work"
        subprocess.run(["git", "init", "-q", "-b", "trunk", str(self.work)], check=True, env=ENV)
        (self.work / "pyproject.toml").write_text('dependencies = ["openjd-model >= 0.14,< 0.15"]\n')
        (self.work / ".github").mkdir()
        (self.work / ".github" / "ci.yml").write_text("on: push\n")
        sh(self.work, "add", ".")
        sh(self.work, "commit", "-qm", "base")
        self.base = sh(self.work, "rev-parse", "HEAD")
        sh(self.work, "push", "-q", str(self.remote), "trunk")
        sh(self.work, "switch", "-qc", BRANCH)
        (self.work / "pyproject.toml").write_text('dependencies = ["openjd-model >= 0.15,< 0.16"]\n')
        sh(self.work, "commit", "-qam", "feat!: Require openjd-model 0.15")
        self.api = FakeApi()
        self.ctx = rt.Context(repo=REPO, default_branch="trunk", token="", mode="live", workdir=self.tmp / "job",
                              api=self.api, remote_url=str(self.remote), sleep=lambda s: None)
        self.ctx.workdir.mkdir()


class TestValidate(TestCase):
    def setUp(self) -> None:
        self.ctx = rt.Context(repo=REPO, default_branch="trunk", token="", mode="live", workdir=Path("/nonexistent"),
                              api=FakeApi())

    def test_the_train_never_tags_or_releases(self) -> None:
        # The repository's own Release: Publish tags and releases; on this fork-testing branch only a rehearsal tags.
        tag = {"kind": "create_tag_and_prerelease", "id": "a|b|publish|0123456789abcdef|0", "tag": "0.15.0",
               "sha": "a" * 40, "title": "0.15.0", "notes": "n"}
        with self.assertRaisesRegex(rt.Refused, "create_tag_and_prerelease: only in rehearsal mode"):
            rt.validate(tag, self.ctx)

    def test_only_release_bump_is_dispatched_on_the_default_branch_in_live_mode(self) -> None:
        bump = {"kind": "dispatch_workflow", "id": "a|b|release_pr|0123456789abcdef|0", "workflow": "release_bump.yml",
                "ref": "trunk", "inputs": {}}
        self.assertEqual(rt.validate(bump, self.ctx)["workflow"], "release_bump.yml")
        for name, bad, error in (("another workflow", {"workflow": "release_publish.yml"}, "may be dispatched"),
                                 ("another ref", {"ref": "release"}, "only on the default branch trunk"),
                                 ("other inputs", {"inputs": {"other": "x"}}, "inputs")):
            with self.subTest(name), self.assertRaisesRegex(rt.Refused, error):
                rt.validate({**bump, **bad}, self.ctx)
        self.ctx.mode = "staging"
        with self.assertRaisesRegex(rt.Refused, "only in live mode"):
            rt.validate(bump, self.ctx)


class TestGuardedChanges(Repos):
    def test_guarded_paths_symlinks_and_submodules_are_found(self) -> None:
        for path in (".github/workflows/release.yml", ".gitmodules"):
            (self.work / path).parent.mkdir(parents=True, exist_ok=True)
            (self.work / path).write_text("x\n")
        os.symlink("pyproject.toml", self.work / "link")
        sh(self.work, "add", "-A")
        sh(self.work, "update-index", "--add", "--cacheinfo", f"160000,{self.base},vendored")
        sh(self.work, "commit", "-qm", "change")
        self.assertEqual(sorted(rt.guarded_changes(self.work / ".git", self.base, sh(self.work, "rev-parse", "HEAD"))),
                         [".github/workflows/release.yml: guarded path", ".gitmodules: guarded path", "link: symlink",
                          "vendored: submodule"])


class DispatchApi:
    """GitHub as the dispatch step sees it, with the dispatch token."""

    def __init__(self, default_branch: str = "trunk", status: int = 204) -> None:
        self.calls: list[tuple[str, str, Any]] = []
        self.default_branch = default_branch
        self.statuses = [status]

    def __call__(self, method: str, path: str, body: Any = None) -> Any:
        self.calls.append((method, path, body))
        if method == "GET":
            return {"default_branch": self.default_branch}
        status = self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]
        if status != 204:
            raise rt.ApiError(status, "nope")
        return None


CLI = "OpenJobDescription/openjd-cli"
WA = "aws-deadline/deadline-cloud-worker-agent"
OPENJD_TOKEN = "openjd-t0ken-value"
AWS_DEADLINE_TOKEN = "aws-deadline-t0ken-value"
BOTH_TOKENS = {"openjobdescription": OPENJD_TOKEN, "aws-deadline": AWS_DEADLINE_TOKEN}


class TestDispatchChildren(TestCase):
    """After a release: release_train.yml of each of the caller's dispatch_repos, each with its own organization's
    token, on its default branch, and nothing else."""

    def dispatch(self, repos: frozenset[str], tokens: dict[str, str] = BOTH_TOKENS, version: str = "0.15.2",
                 package: str = "openjd-sessions") -> list[dict[str, Any]]:
        self.api = DispatchApi()
        self.tokens_used: list[str] = []

        def api_for(token: str) -> DispatchApi:
            self.tokens_used.append(token)
            return self.api

        return rt.dispatch_children(repos, package, version, tokens, api_for, sleep=lambda s: None)

    def test_each_listed_repository_is_dispatched_with_its_own_orgs_token(self) -> None:
        results = self.dispatch(frozenset({CLI, "AWS-Deadline/deadline-cloud-worker-agent"}))
        self.assertEqual([(r["repo"], r["outcome"]) for r in results],
                         [("AWS-Deadline/deadline-cloud-worker-agent", "dispatched"), (CLI, "dispatched")])
        self.assertEqual(self.tokens_used, [AWS_DEADLINE_TOKEN, OPENJD_TOKEN])
        self.assertIn(("POST", f"/repos/{CLI}/actions/workflows/release_train.yml/dispatches", {"ref": "trunk"}),
                      self.api.calls)
        (result,) = self.dispatch(frozenset({CLI}), tokens={"aws-deadline": AWS_DEADLINE_TOKEN})
        self.assertEqual((result["outcome"], self.tokens_used), ("no-token", []))

    def test_a_foreign_owner_or_a_malformed_name_is_refused_without_calling_github(self) -> None:
        for repo, error in (("example-owner/openjd-cli", "neither OpenJobDescription nor aws-deadline"),
                            ("OpenJobDescription-x/openjd-cli", "neither OpenJobDescription nor aws-deadline"),
                            ("OpenJobDescription/cli/../../x", "only release_train.yml of an owner/repo"),
                            ("OpenJobDescription/..", "only release_train.yml of an owner/repo"),
                            ("OpenJobDescription", "only release_train.yml of an owner/repo")):
            with self.subTest(repo=repo):
                (result,) = self.dispatch(frozenset({repo}))
                self.assertEqual((result["ok"], result["outcome"]), (False, "refused"))
                self.assertIn(error, result["error"])
                self.assertEqual((self.api.calls, self.tokens_used), ([], []))

    def test_a_release_without_a_package_and_x_y_z_version_dispatches_nothing(self) -> None:
        for package, version in (("openjd-sessions", "v0.15.2"), ("openjd sessions", "0.15.2")):
            with self.subTest(package=package, version=version):
                with self.assertRaisesRegex(rt.DispatchInputError, "names no package and X.Y.Z version"):
                    self.dispatch(frozenset({CLI}), version=version, package=package)
                self.assertEqual((self.api.calls, self.tokens_used), ([], []))

    def test_the_job_dispatches_only_the_callers_list_and_never_prints_a_token(self) -> None:
        api = DispatchApi(status=403)
        env = {"RT_RELEASE_VERSION": "0.15.2", "GITHUB_REPOSITORY": "OpenJobDescription/openjd-sessions",
               "RT_DISPATCH_REPOS": f"{CLI}, example-owner/x", "RT_DISPATCH_TOKEN_OPENJOBDESCRIPTION": OPENJD_TOKEN,
               "RT_DISPATCH_TOKEN_AWS_DEADLINE": AWS_DEADLINE_TOKEN, "GITHUB_STEP_SUMMARY": ""}
        out = io.StringIO()
        with mock.patch.dict(os.environ, env), mock.patch.object(rt, "github_api", lambda t, base="": api), \
                contextlib.redirect_stdout(out):
            self.assertEqual(rt.run_dispatch_children(), 0)
        self.assertEqual([p for m, p, _ in api.calls], [f"/repos/{CLI}",
                                                        f"/repos/{CLI}/actions/workflows/release_train.yml/dispatches"])
        self.assertIn("example-owner/x: refused", out.getvalue())
        for token in (OPENJD_TOKEN, AWS_DEADLINE_TOKEN):
            self.assertNotIn(token, out.getvalue())
            self.assertNotIn(token, json.dumps(rt.dispatch_children(frozenset({CLI, WA}), "p", "1.0.0", BOTH_TOKENS,
                                                                    lambda t: api, sleep=lambda s: None)))


if __name__ == "__main__":
    unittest_main()
