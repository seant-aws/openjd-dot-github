# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# The GitHub-first release train's write-side jobs (release_train.py): open-pr (the only PR-token code), write (the
# bundle push and PR update), publish (tag, prerelease and assets), fix (the gateway's fix phase), the children's
# dispatch, and the rehearsal wheel source (rt_wheels.py) the downstream CI installs from.

from __future__ import annotations

import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path
from typing import Any
from unittest import TestCase, main as unittest_main, mock

from rt_helpers import SCRIPTS, commit, init_repo, sh

import release_train as rt
import rt_wheels

REPO = "seant-aws/openjd-cli"
HEAD = "b" * 40
BOT = {"login": "github-actions[bot]"}
BOT_EMAIL = "41898282+github-actions[bot]@users.noreply.github.com"


def bot_commit(sha: str = HEAD, message: str = "feat!: Require openjd-model 0.19\n\nSigned-off-by: x") -> dict[str, Any]:
    return {"sha": sha, "author": BOT, "commit": {"message": message, "author": {"email": BOT_EMAIL}}}


class PrApi:
    """The GitHub REST calls open-pr makes, recorded; `prs` holds the repository's pull requests."""

    def __init__(self, prs: dict[int, dict[str, Any]] | None = None,
                 commits: dict[int, list[dict[str, Any]]] | None = None,
                 compare: list[dict[str, Any]] | None = None) -> None:
        self.prs = prs or {}
        self.commits = commits or {}
        self.compare = compare if compare is not None else [bot_commit()]
        self.calls: list[tuple[str, str, Any]] = []

    def __call__(self, method: str, path: str, body: Any = None) -> Any:
        self.calls.append((method, path, body))
        base = f"/repos/{REPO}"
        if (method, path) == ("GET", base):
            return {"default_branch": "rt-ci"}
        if method == "GET" and path.startswith(f"{base}/pulls?"):
            return [p for p in self.prs.values() if p["state"] == "open"]
        if method == "GET" and path.startswith(f"{base}/compare/"):
            return {"commits": self.compare}
        for number, pr in self.prs.items():
            if path == f"{base}/pulls/{number}" and method == "GET":
                return pr
            if path == f"{base}/pulls/{number}/commits":
                return self.commits.get(number, [bot_commit()])
            if path == f"{base}/pulls/{number}" and method == "PATCH":
                pr.update(body)
                return pr
        if (method, path) == ("POST", f"{base}/pulls"):
            return {"number": 40, "html_url": f"https://github.com/{REPO}/pull/40"}
        raise AssertionError((method, path))


def open_pr_state(**fields: Any) -> dict[str, Any]:
    pr: dict[str, Any] = {"number": 12, "state": "open", "labels": [], "html_url": "https://github.com/x/pull/12",
                          "head": {"ref": "bot/rt-bump", "sha": HEAD, "repo": {"full_name": REPO}},
                          "base": {"ref": "rt-ci"}}
    pr.update(fields)
    return pr


def doc(**fields: Any) -> dict[str, Any]:
    d: dict[str, Any] = {"action": "reopen", "repo": REPO, "head": "bot/rt-bump", "head_sha": HEAD, "base": "rt-ci",
                         "number": 12, "title": "", "body": ""}
    d.update(fields)
    return d


class TestOpenPrDoc(TestCase):
    def test_a_well_formed_doc_parses(self) -> None:
        self.assertEqual(rt.parse_open_pr_doc(json.dumps(doc())), doc())
        create = doc(action="create", number=0, title="chore(release): 0.19.0", body="notes",
                     head="bot/release-0.19.0")
        self.assertEqual(rt.parse_open_pr_doc(json.dumps(create)), create)

    def test_every_malformed_field_is_refused(self) -> None:
        cases: dict[str, Any] = {
            "not JSON": "{",
            "a list": [],
            "an extra key": {**doc(), "labels": []},
            "a missing key": {k: v for k, v in doc().items() if k != "base"},
            "an unknown action": doc(action="merge"),
            "a foreign-looking repo": doc(repo="a/b/c"),
            "a non-bot head": doc(head="main"),
            "another bot branch": doc(head="bot/other"),
            "a short sha": doc(head_sha="abc"),
            "a boolean number": doc(number=True),
            "reopen without a number": doc(number=0),
            "create with a number": doc(action="create", number=3, title="t"),
            "create without a title": doc(action="create", number=0, title=""),
            "a two-line title": doc(action="create", number=0, title="a\nb"),
            "a huge body": doc(action="create", number=0, title="t", body="x" * (rt.MAX_BODY + 1)),
        }
        for name, value in cases.items():
            with self.subTest(name), self.assertRaises(rt.OpenPrInputError):
                rt.parse_open_pr_doc(value if isinstance(value, str) else json.dumps(value))


class TestOpenPr(TestCase):
    def test_an_updated_bot_pr_is_closed_and_reopened_with_the_pr_token_so_ci_runs(self) -> None:
        api = PrApi({12: open_pr_state()})
        out = rt.open_pr(doc(), api, REPO)
        self.assertEqual(out, {"action": "reopen", "number": 12, "url": "https://github.com/x/pull/12"})
        patches = [(p, b) for m, p, b in api.calls if m == "PATCH"]
        self.assertEqual(patches, [(f"/repos/{REPO}/pulls/12", {"state": "closed"}),
                                   (f"/repos/{REPO}/pulls/12", {"state": "open"})])

    def test_a_head_github_reports_late_is_waited_for(self) -> None:
        state = open_pr_state(head={"ref": "bot/rt-bump", "sha": "f" * 40, "repo": {"full_name": REPO}})
        api = PrApi({12: state})
        slept: list[float] = []

        def sleep(seconds: float) -> None:
            slept.append(seconds)
            state["head"]["sha"] = HEAD  # the push shows up

        self.assertEqual(rt.open_pr(doc(), api, REPO, sleep=sleep)["action"], "reopen")
        self.assertEqual(slept, [5.0])

    def test_a_new_pr_is_created_with_the_pr_token(self) -> None:
        api = PrApi()
        create = doc(action="create", number=0, title="feat!: Require openjd-model 0.19", body="b")
        self.assertEqual(rt.open_pr(create, api, REPO)["number"], 40)
        posts = [b for m, p, b in api.calls if m == "POST"]
        self.assertEqual(posts, [{"title": "feat!: Require openjd-model 0.19", "body": "b", "head": "bot/rt-bump",
                                  "base": "rt-ci"}])

    def test_agent_modified_prs_never_get_the_pr_token(self) -> None:
        agent = bot_commit("d" * 40, "fix: rename\n\nAgent-Session: s-1\nAgent-Model: m")
        person = {"sha": "e" * 40, "author": {"login": "someone"},
                  "commit": {"message": "fix: x", "author": {"email": "s@example.com"}}}
        cases: dict[str, PrApi] = {
            "agent-modified": PrApi({12: open_pr_state(labels=[{"name": "agent-modified"}])}),
            "needs-human": PrApi({12: open_pr_state(labels=[{"name": "needs-human"}])}),
            "Agent-Session": PrApi({12: open_pr_state()}, {12: [bot_commit("c" * 40), {**agent, "sha": HEAD}]}),
            "not the train's": PrApi({12: open_pr_state()}, {12: [{**person, "sha": HEAD}]}),
        }
        for name, api in cases.items():
            with self.subTest(name), self.assertRaisesRegex(rt.Refused, name):
                rt.open_pr(doc(), api, REPO)
            self.assertEqual([c for c in api.calls if c[0] != "GET"], [])
        with self.subTest("create"), self.assertRaisesRegex(rt.Refused, "Agent-Session"):
            rt.open_pr(doc(action="create", number=0, title="t"), PrApi(compare=[{**agent, "sha": HEAD}]), REPO)

    def test_it_refuses_another_repo_branch_base_or_head(self) -> None:
        cases: dict[str, tuple[dict[str, Any], PrApi]] = {
            "another repository": (doc(repo="seant-aws/openjd-model-for-python"), PrApi({12: open_pr_state()})),
            "not the default branch": (doc(base="mainline"), PrApi({12: open_pr_state()})),
            "head moved": (doc(), PrApi({12: open_pr_state(head={"ref": "bot/rt-bump", "sha": "f" * 40,
                                                                 "repo": {"full_name": REPO}})})),
            "a fork's PR": (doc(), PrApi({12: open_pr_state(head={"ref": "bot/rt-bump", "sha": HEAD,
                                                                  "repo": {"full_name": "x/y"}})})),
            "closed": (doc(), PrApi({12: open_pr_state(state="closed")})),
            "already open": (doc(action="create", number=0, title="t"), PrApi({12: open_pr_state()})),
        }
        for name, (d, api) in cases.items():
            with self.subTest(name), self.assertRaises(rt.Refused):
                rt.open_pr(d, api, REPO, sleep=lambda s: None)
            self.assertEqual([c for c in api.calls if c[0] != "GET"], [])

    def test_the_job_without_a_token_or_a_doc_does_nothing_and_never_prints_the_token(self) -> None:
        env = {"GITHUB_REPOSITORY": REPO, "RT_OPEN_PR_DOC": "", "RT_PR_TOKEN": "tok-123"}
        out = io.StringIO()
        with mock.patch.dict(os.environ, env), mock.patch("sys.stdout", out):
            self.assertEqual(rt.run_open_pr(), 0)
        with mock.patch.dict(os.environ, {**env, "RT_OPEN_PR_DOC": json.dumps(doc()), "RT_PR_TOKEN": ""}), \
                mock.patch("sys.stdout", out):
            self.assertEqual(rt.run_open_pr(), 0)
        with mock.patch.dict(os.environ, {**env, "RT_OPEN_PR_DOC": "{bad"}), mock.patch("sys.stdout", out):
            self.assertEqual(rt.run_open_pr(), 1)
        self.assertNotIn("tok-123", out.getvalue())


class WriteApi:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, Any]] = []
        self.comments: list[dict[str, Any]] = []
        self.prs: list[dict[str, Any]] = []

    def __call__(self, method: str, path: str, body: Any = None) -> Any:
        self.calls.append((method, path, body))
        if method == "GET" and "/issues/" in path and path.endswith("/comments?per_page=100"):
            return self.comments
        if method == "POST" and path.endswith("/comments"):
            self.comments.append({"body": body["body"]})
            return {"html_url": "c"}
        if method == "GET" and "/pulls/" in path:
            return open_pr_state(number=int(path.rsplit("/", 1)[1]))
        if method == "PATCH" and "/pulls/" in path:
            return open_pr_state()
        if method == "POST" and path.endswith("/pulls"):
            return {"number": 41, "html_url": "u", "head": {"ref": body["head"], "repo": {"full_name": REPO}}}
        raise AssertionError((method, path))


class TestWrite(TestCase):
    """The write job: the plan job's bundle, checked, pushed to the one bot branch with the lease the plan saw."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.origin = self.tmp / "origin.git"
        sh(self.tmp, "init", "--quiet", "--bare", "-b", "rt-ci", str(self.origin))
        work = init_repo(self.tmp / "work", "rt-ci")
        self.base = commit(work, {"pyproject.toml": "x\n", "CHANGELOG.md": "old\n"}, "init")
        sh(work, "push", "--quiet", str(self.origin), "rt-ci")
        self.work = work

    def make(self, branch: str, files: dict[str, str], message: str = "feat!: Require openjd-model 0.19") -> tuple[str, bytes]:
        sh(self.work, "switch", "--quiet", "-C", branch, self.base)
        tip = commit(self.work, files, message, bot=True)
        bundle = self.tmp / "b.bundle"
        sh(self.work, "bundle", "create", "--quiet", str(bundle), f"refs/heads/{branch}", f"^{self.base}")
        return tip, bundle.read_bytes()

    def ctx(self, api: Any) -> rt.Context:
        workdir = self.tmp / "wd"
        workdir.mkdir(exist_ok=True)
        return rt.Context(repo=REPO, default_branch="rt-ci", token="", mode="rehearsal", workdir=workdir, api=api,
                          download=lambda u, n: b"", remote_url=str(self.origin))

    def plan(self, tip: str, data: bytes, **fields: Any) -> dict[str, Any]:
        p: dict[str, Any] = {"kind": "bump", "action": "create", "branch": "bot/rt-bump", "base_sha": self.base,
                             "tip": tip, "lease": "", "number": 0, "title": "feat!: Require openjd-model 0.19",
                             "body": "body", "comment": "", "bundle_sha256": hashlib.sha256(data).hexdigest(),
                             "bundle_bytes": len(data)}
        p.update(fields)
        return rt.parse_plan(json.dumps(p))

    def test_a_bump_is_pushed_and_its_pr_is_left_to_the_pr_token(self) -> None:
        tip, data = self.make("bot/rt-bump", {"pyproject.toml": "y\n"})
        api = WriteApi()
        out = rt.write(self.plan(tip, data), data, self.ctx(api), has_pr_token=True)
        self.assertEqual(sh(self.tmp, f"--git-dir={self.origin}", "rev-parse", "refs/heads/bot/rt-bump"), tip)
        self.assertEqual(out, {"action": "create", "repo": REPO, "head": "bot/rt-bump", "head_sha": tip,
                               "base": "rt-ci", "number": 0, "title": "feat!: Require openjd-model 0.19",
                               "body": "body"})
        self.assertEqual([c for c in api.calls if c[0] != "GET"], [])

    def test_without_a_pr_token_the_pr_is_opened_with_github_token(self) -> None:
        tip, data = self.make("bot/rt-bump", {"pyproject.toml": "y\n"})
        api = WriteApi()
        self.assertIsNone(rt.write(self.plan(tip, data), data, self.ctx(api), has_pr_token=False))
        self.assertEqual([(m, p) for m, p, _ in api.calls if m == "POST"], [("POST", f"/repos/{REPO}/pulls")])

    def test_an_update_needs_the_exact_lease_and_retitles_the_pr(self) -> None:
        old_tip, old = self.make("bot/rt-bump", {"pyproject.toml": "y\n"})
        sh(self.work, "push", "--quiet", str(self.origin), "bot/rt-bump")
        tip, data = self.make("bot/rt-bump", {"pyproject.toml": "z\n"}, "feat!: Require openjd-model 0.20")
        api = WriteApi()
        with self.assertRaisesRegex(rt.Refused, "changed since the plan"):
            rt.write(self.plan(tip, data, action="update", number=12, lease=self.base), data, self.ctx(api), True)
        out = rt.write(self.plan(tip, data, action="update", number=12, lease=old_tip,
                                 title="feat!: Require openjd-model 0.20"), data, self.ctx(api), True)
        self.assertEqual(out["action"], "reopen")
        self.assertEqual(sh(self.tmp, f"--git-dir={self.origin}", "rev-parse", "refs/heads/bot/rt-bump"), tip)
        self.assertIn(("PATCH", f"/repos/{REPO}/pulls/12", {"title": "feat!: Require openjd-model 0.20",
                                                            "body": "body"}), api.calls)

    def test_a_bump_may_change_only_the_pin_files(self) -> None:
        for path in ("CHANGELOG.md", "src/x.py", ".github/workflows/x.yml"):
            with self.subTest(path=path):
                tip, data = self.make("bot/rt-bump", {path: "evil\n"})
                with self.assertRaisesRegex(rt.Refused, "may not change"):
                    rt.write(self.plan(tip, data), data, self.ctx(WriteApi()), True)
        self.assertEqual(sh(self.tmp, f"--git-dir={self.origin}", "branch", "--list", "bot/*"), "")

    def test_a_release_may_change_only_the_changelog(self) -> None:
        tip, data = self.make("bot/release-0.19.0", {"CHANGELOG.md": "new\nold\n"}, "chore(release): 0.19.0")
        p = self.plan(tip, data, kind="release", branch="bot/release-0.19.0", title="chore(release): 0.19.0")
        self.assertEqual(rt.write(p, data, self.ctx(WriteApi()), True)["head"], "bot/release-0.19.0")
        tip, data = self.make("bot/release-0.19.1", {"pyproject.toml": "q\n"}, "chore(release): 0.19.1")
        with self.assertRaisesRegex(rt.Refused, "may not change"):
            rt.write(self.plan(tip, data, kind="release", branch="bot/release-0.19.1", title="chore(release): 0.19.1"),
                     data, self.ctx(WriteApi()), True)

    def test_a_tampered_bundle_is_refused(self) -> None:
        tip, data = self.make("bot/rt-bump", {"pyproject.toml": "y\n"})
        with self.assertRaisesRegex(rt.Refused, "sha256"):
            rt.write(self.plan(tip, data), data[:-1] + b"x", self.ctx(WriteApi()), True)

    def test_a_newer_release_on_an_agent_pr_is_one_comment(self) -> None:
        api = WriteApi()
        marker = "<!-- release-train: newer feat!: Require openjd-model 0.20 -->"
        p = rt.parse_plan(json.dumps({"kind": "bump", "action": "comment", "branch": "bot/rt-bump", "base_sha": self.base,
                                      "tip": self.base, "lease": "", "number": 12, "title": "", "body": "",
                                      "comment": f"newer\n{marker}", "bundle_sha256": "", "bundle_bytes": 0}))
        self.assertIsNone(rt.write(p, b"", self.ctx(api), True))
        self.assertIsNone(rt.write(p, b"", self.ctx(api), True))
        self.assertEqual(len(api.comments), 1)

    def test_the_plan_doc_is_parsed_strictly(self) -> None:
        tip, data = self.make("bot/rt-bump", {"pyproject.toml": "y\n"})
        good = {"kind": "bump", "action": "create", "branch": "bot/rt-bump", "base_sha": self.base, "tip": tip,
                "lease": "", "number": 0, "title": "t", "body": "", "comment": "",
                "bundle_sha256": hashlib.sha256(data).hexdigest(), "bundle_bytes": len(data)}
        for name, bad in {"bump on a release branch": {**good, "branch": "bot/release-1.2.3"},
                          "release on the bump branch": {**good, "kind": "release"},
                          "a release branch that is not X.Y.Z": {**good, "kind": "release", "branch": "bot/release-x"},
                          "an extra key": {**good, "labels": ["agent-modified"]},
                          "a bad lease": {**good, "lease": "main"}}.items():
            with self.subTest(name), self.assertRaises(rt.Refused):
                rt.parse_plan(json.dumps(bad))


class ReleaseApi:
    def __init__(self, assets: list[dict[str, Any]] | None = None) -> None:
        self.calls: list[tuple[str, str, Any]] = []
        self.assets = assets or []
        self.tagged = False

    def __call__(self, method: str, path: str, body: Any = None) -> Any:
        self.calls.append((method, path, body))
        if path.endswith("/git/ref/tags/0.19.0"):
            if not self.tagged:
                raise rt.ApiError(404, "nf")
            return {"object": {"type": "commit", "sha": body}}
        if path.endswith("/git/tags"):
            return {"sha": "t" * 40}
        if path.endswith("/git/refs"):
            self.tagged = True
            return {}
        if method == "GET" and path.endswith("/releases/tags/0.19.0"):
            if not any(m == "POST" and p.endswith("/releases") for m, p, _ in self.calls):
                raise rt.ApiError(404, "nf")
            return {"id": 5, "prerelease": True, "name": f"0.19.0 {rt.REHEARSAL_SUFFIX}", "html_url": "r",
                    "assets": self.assets}
        if method == "POST" and path.endswith("/releases"):
            return {"id": 5, "html_url": "r"}
        raise AssertionError((method, path))


class TestPublish(TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.origin = self.tmp / "origin.git"
        sh(self.tmp, "init", "--quiet", "--bare", "-b", "rt-ci", str(self.origin))
        work = init_repo(self.tmp / "work", "rt-ci")
        self.sha = commit(work, {"CHANGELOG.md": "## 0.19.0\n"}, "chore(release): 0.19.0 (#13)")
        sh(work, "push", "--quiet", str(self.origin), "rt-ci")
        self.dist = self.tmp / "dist"
        self.dist.mkdir()
        files = []
        for name in ("openjd_cli-0.19.0-py3-none-any.whl", "openjd_cli-0.19.0.tar.gz"):
            (self.dist / name).write_bytes(name.encode())
            files.append({"name": name, "sha256": hashlib.sha256(name.encode()).hexdigest(), "size": len(name)})
        self.manifest = {"package": "openjd-cli", "version": "0.19.0", "sha": self.sha, "notes": "## 0.19.0\n",
                         "files": files}

    def ctx(self, api: Any) -> rt.Context:
        wd = self.tmp / "wd"
        wd.mkdir(exist_ok=True)
        return rt.Context(repo=REPO, default_branch="rt-ci", token="", mode="rehearsal", workdir=wd, api=api,
                          download=lambda u, n: b"", remote_url=str(self.origin))

    def test_it_tags_creates_the_rehearsal_prerelease_and_uploads_the_dists(self) -> None:
        api = ReleaseApi()
        uploaded: list[tuple[int, str, bytes]] = []
        out = rt.publish(rt.parse_manifest(json.dumps(self.manifest)), self.dist, self.ctx(api),
                         lambda rid, name, data: uploaded.append((rid, name, data)))
        self.assertEqual(out["tag"], "0.19.0")
        self.assertEqual(sorted(n for _, n, _ in uploaded), ["openjd_cli-0.19.0-py3-none-any.whl",
                                                             "openjd_cli-0.19.0.tar.gz"])
        release_post = [b for m, p, b in api.calls if m == "POST" and p.endswith("/releases")][0]
        self.assertEqual((release_post["name"], release_post["prerelease"]),
                         (f"0.19.0 {rt.REHEARSAL_SUFFIX}", True))

    def test_an_asset_already_there_with_the_same_digest_is_kept(self) -> None:
        name = "openjd_cli-0.19.0.tar.gz"
        api = ReleaseApi([{"name": name, "digest": "sha256:" + hashlib.sha256(name.encode()).hexdigest()}])
        uploaded: list[str] = []
        rt.publish(rt.parse_manifest(json.dumps(self.manifest)), self.dist, self.ctx(api),
                   lambda rid, n, data: uploaded.append(n))
        self.assertEqual(uploaded, ["openjd_cli-0.19.0-py3-none-any.whl"])
        api = ReleaseApi([{"name": name, "digest": "sha256:" + "0" * 64}])
        with self.assertRaisesRegex(rt.Refused, "differs"):
            rt.publish(rt.parse_manifest(json.dumps(self.manifest)), self.dist, self.ctx(api), lambda *a: None)

    def test_it_refuses_dists_of_another_package_or_version_or_a_changed_file(self) -> None:
        for name, change in {"another version": ("openjd_cli-0.19.1.tar.gz", None),
                             "another package": ("openjd_model-0.19.0.tar.gz", None),
                             "a path": ("../x-0.19.0.tar.gz", None),
                             "a changed file": ("openjd_cli-0.19.0.tar.gz", b"other")}.items():
            manifest = json.loads(json.dumps(self.manifest))
            fname, data = change
            if data is None:
                manifest["files"][1]["name"] = fname
            else:
                (self.dist / fname).write_bytes(data)
            uploaded: list[str] = []
            with self.subTest(name), self.assertRaises(rt.Refused):
                rt.publish(rt.parse_manifest(json.dumps(manifest)), self.dist, self.ctx(ReleaseApi()),
                           lambda rid, n, d: uploaded.append(n))
            self.assertEqual(uploaded, [])
            (self.dist / "openjd_cli-0.19.0.tar.gz").write_bytes(b"openjd_cli-0.19.0.tar.gz")


class FakeGateway:
    def __init__(self, replies: list[dict[str, Any]]) -> None:
        self.replies = replies
        self.payloads: list[dict[str, Any]] = []

    def __call__(self, payload: dict[str, Any]) -> dict[str, Any]:
        self.payloads.append(payload)
        return self.replies.pop(0) if self.replies else {"actions": [], "wait": {"busy": False}}


class TestFix(TestCase):
    def test_the_fix_request_names_only_identifiers(self) -> None:
        self.assertEqual(rt.fix_request("rehearsal", "12", HEAD, "991"),
                         {"phase": "fix", "mode": "rehearsal", "pr": 12, "head_sha": HEAD, "ci_run_id": 991})
        for bad in (("rehearsal", "0", HEAD, "1"), ("rehearsal", "1", "x", "1"), ("rehearsal", "1", HEAD, "-1"),
                    ("staging", "1", HEAD, "1"), ("rehearsal", "1e3", HEAD, "1")):
            with self.subTest(bad=bad), self.assertRaises(rt.Refused):
                rt.fix_request(*bad)

    def test_a_fix_run_starts_with_phase_fix_then_waits_and_never_plans(self) -> None:
        gw = FakeGateway([{"status": "started", "actions": [], "wait": {"busy": True}},
                          {"actions": [{"kind": "comment", "id": "t|fix|0", "number": 12, "body": "hi"}],
                           "wait": {"busy": False}},
                          {"advanced": []}])
        api = WriteApi()
        ctx = rt.Context(repo=REPO, default_branch="rt-ci", token="", mode="rehearsal", workdir=Path("."), api=api,
                         download=lambda u, n: b"")
        conv = rt.converse(ctx, gw, wait_s=600, poll_s=1, now=lambda: 0.0, sleep=lambda s: None,
                           first=rt.fix_request("rehearsal", "12", HEAD, "991"), repoll=False)
        self.assertEqual([p["phase"] for p in gw.payloads], ["fix", "wait", "report"])
        self.assertTrue(conv.results[0]["ok"])
        self.assertEqual(api.comments, [{"body": "hi"}])


    def test_the_first_wait_carries_the_fix_train_id(self) -> None:
        # A train that has no ledger yet is busy only while the run names it in `advanced` (gateway busy()).
        gw = FakeGateway([{"status": "started", "train_id": "rt-fix-cli-bbbbbbbbbbbb", "actions": [],
                           "wait": {"busy": True, "trains": ["rt-fix-cli-bbbbbbbbbbbb"], "reason": "started"}}])
        ctx = rt.Context(repo=REPO, default_branch="rt-ci", token="", mode="rehearsal", workdir=Path("."),
                         api=WriteApi(), download=lambda u, n: b"")
        rt.converse(ctx, gw, wait_s=600, poll_s=1, now=lambda: 0.0, sleep=lambda s: None,
                    first=rt.fix_request("rehearsal", "12", HEAD, "991"), repoll=False)
        self.assertEqual(gw.payloads[1]["phase"], "wait")
        self.assertEqual(gw.payloads[1]["advanced"], ["rt-fix-cli-bbbbbbbbbbbb"])

    def test_a_refused_fix_is_a_notice_and_a_started_one_says_nothing(self) -> None:
        refused = rt.Conversation(plan={"status": "refused", "reason": "the CI run did not fail", "train_id": ""})
        self.assertEqual(rt.fix_notice(refused), "::notice::fix refused: the CI run did not fail")
        for status in ("started", "exists", ""):
            with self.subTest(status=status):
                self.assertEqual(rt.fix_notice(rt.Conversation(plan={"status": status, "reason": "r"})), "")

    def _run_fix_env(self, tmp: str) -> dict[str, str]:
        return {"RT_MODE": "rehearsal", "RT_FIX_PR": "12", "RT_FIX_HEAD_SHA": HEAD, "RT_FIX_RUN_ID": "991",
                "GITHUB_REPOSITORY": REPO, "GITHUB_TOKEN": "t", "RT_GATEWAY_FUNCTION": "rt-train-gateway",
                "RT_GATEWAY_AUDIENCE": "rt-train-gateway", "GITHUB_REF": "refs/heads/rt-ci", "RUNNER_TEMP": tmp,
                "GITHUB_STEP_SUMMARY": ""}

    def test_a_refused_fix_does_not_fail_the_job(self) -> None:
        reply = {"status": "refused", "reason": "the PR is not open", "train_id": "", "actions": [],
                 "wait": {"busy": False, "trains": [], "reason": ""}}
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, self._run_fix_env(tmp)), \
                mock.patch.object(rt, "github_api", lambda token, base="": PrApi()), \
                mock.patch.object(rt, "id_token", lambda audience: "a.b.c"), \
                mock.patch.object(rt, "invoke", lambda f, payload, w: reply), \
                mock.patch("builtins.print") as printed:
            self.assertEqual(rt.run_fix(), 0)
        self.assertIn(mock.call("::notice::fix refused: the PR is not open"), printed.call_args_list)

    def test_a_gateway_error_fails_the_job(self) -> None:
        def refuse(function: str, payload: dict[str, Any], workdir: Path) -> dict[str, Any]:
            raise rt.GatewayError("the gateway refused: refusing: phase fix needs a workflow_run event, not push")

        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, self._run_fix_env(tmp)), \
                mock.patch.object(rt, "github_api", lambda token, base="": PrApi()), \
                mock.patch.object(rt, "id_token", lambda audience: "a.b.c"), \
                mock.patch.object(rt, "invoke", refuse), mock.patch("builtins.print") as printed:
            self.assertEqual(rt.run_fix(), 1)
        self.assertTrue(any("::error::the gateway refused" in str(c) for c in printed.call_args_list))


class DispatchApi:
    def __init__(self, token: str, calls: list[tuple[str, str, str]]) -> None:
        self.token = token
        self.calls = calls

    def __call__(self, method: str, path: str, body: Any = None) -> Any:
        self.calls.append((self.token, method, path))
        if method == "GET":
            return {"default_branch": "rt-ci"}
        return None


class TestDispatchChildren(TestCase):
    def test_each_child_gets_its_organizations_token_on_its_default_branch(self) -> None:
        calls: list[tuple[str, str, str]] = []
        repos = frozenset({"seant-aws/openjd-cli", "seant-aws/deadline-cloud-worker-agent", "someone/else"})
        results = rt.dispatch_children(repos, "openjd-sessions", "0.18.0",
                                       {"openjobdescription": "T1", "aws-deadline": "T2"},
                                       lambda t: DispatchApi(t, calls), sleep=lambda s: None, mode="rehearsal")
        outcome = {r["repo"]: r["outcome"] for r in results}
        self.assertEqual(outcome, {"seant-aws/deadline-cloud-worker-agent": "dispatched",
                                   "seant-aws/openjd-cli": "dispatched", "someone/else": "refused"})
        posts = sorted((t, p) for t, m, p in calls if m == "POST")
        self.assertEqual(posts, [("T1", "/repos/seant-aws/openjd-cli/actions/workflows/release_train.yml/dispatches"),
                                 ("T2", "/repos/seant-aws/deadline-cloud-worker-agent/actions/workflows/"
                                        "release_train.yml/dispatches")])

    def test_a_live_train_dispatches_no_fork(self) -> None:
        calls: list[tuple[str, str, str]] = []
        results = rt.dispatch_children(frozenset({"seant-aws/openjd-cli"}), "openjd-sessions", "0.18.0",
                                       {"openjobdescription": "T1", "aws-deadline": "T2"},
                                       lambda t: DispatchApi(t, calls), sleep=lambda s: None, mode="live")
        self.assertEqual([r["outcome"] for r in results], ["refused"])
        self.assertEqual(calls, [])

    def test_a_bad_version_dispatches_nothing(self) -> None:
        with self.assertRaises(rt.DispatchInputError):
            rt.dispatch_children(frozenset({"seant-aws/openjd-cli"}), "openjd-sessions", "1.0", {}, lambda t: None)


def wheel_bytes(requires: list[str]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("openjd_model-0.19.0.dist-info/METADATA",
                   "Metadata-Version: 2.1\nName: openjd-model\n" + "".join(f"Requires-Dist: {r}\n" for r in requires)
                   + "\nlong description\nRequires-Dist: not-this\n")
    return buf.getvalue()


def asset(name: str, data: bytes, digest: bool = True) -> dict[str, Any]:
    a: dict[str, Any] = {"name": name, "size": len(data), "browser_download_url": f"https://github.com/dl/{name}"}
    if digest:
        a["digest"] = "sha256:" + hashlib.sha256(data).hexdigest()
    return a


class TestRehearsalWheels(TestCase):
    """The rehearsal parents' sdist and wheel, from their fork prereleases, for a downstream CI's find-links."""

    def setUp(self) -> None:
        self.whl = wheel_bytes(["pyyaml == 6.0.*", "openjd-other >= 1; extra == 'x'"])
        self.sdist = b"sdist"
        self.data = {"https://github.com/dl/openjd_model-0.19.0-cp310-abi3-manylinux_2_39_x86_64.whl": self.whl,
                     "https://github.com/dl/openjd_model-0.19.0.tar.gz": self.sdist}
        self.good = {"tag_name": "0.19.0", "name": f"0.19.0 {rt.REHEARSAL_SUFFIX}", "prerelease": True, "draft": False,
                     "assets": [asset("openjd_model-0.19.0-cp310-abi3-manylinux_2_39_x86_64.whl", self.whl),
                                asset("openjd_model-0.19.0.tar.gz", self.sdist)]}

    def test_the_newest_rehearsal_prerelease_with_a_wheel_and_an_sdist_is_chosen(self) -> None:
        no_assets = {**self.good, "tag_name": "0.20.0", "name": f"0.20.0 {rt.REHEARSAL_SUFFIX}", "assets": []}
        official = {**self.good, "tag_name": "0.21.0", "name": "0.21.0", "prerelease": False}
        draft = {**self.good, "tag_name": "0.22.0", "name": f"0.22.0 {rt.REHEARSAL_SUFFIX}", "draft": True}
        older = {**self.good, "tag_name": "0.9.0", "name": f"0.9.0 {rt.REHEARSAL_SUFFIX}"}
        self.assertEqual(rt_wheels.newest_rehearsal([older, no_assets, official, draft, self.good])["tag_name"], "0.19.0")
        self.assertIsNone(rt_wheels.newest_rehearsal([no_assets, official]))

    def test_assets_are_downloaded_into_the_find_links_dir_with_their_digests_checked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            got = rt_wheels.fetch_assets(self.good, Path(tmp), lambda url, limit: self.data[url])
            self.assertEqual(sorted(p.name for p in got), ["openjd_model-0.19.0-cp310-abi3-manylinux_2_39_x86_64.whl",
                                                           "openjd_model-0.19.0.tar.gz"])
            self.assertEqual((Path(tmp) / "openjd_model-0.19.0.tar.gz").read_bytes(), self.sdist)
        bad: dict[str, Any] = json.loads(json.dumps(self.good))
        bad["assets"][1]["digest"] = "sha256:" + "0" * 64
        with tempfile.TemporaryDirectory() as tmp, self.assertRaisesRegex(rt_wheels.WheelError, "digest"):
            rt_wheels.fetch_assets(bad, Path(tmp), lambda url, limit: self.data[url])
        evil: dict[str, Any] = json.loads(json.dumps(self.good))
        evil["assets"][1]["name"] = "../openjd_model-0.19.0.tar.gz"
        with tempfile.TemporaryDirectory() as tmp, self.assertRaisesRegex(rt_wheels.WheelError, "name"):
            rt_wheels.fetch_assets(evil, Path(tmp), lambda url, limit: self.data[url])
        foreign: dict[str, Any] = json.loads(json.dumps(self.good))
        foreign["assets"][1]["browser_download_url"] = "https://evil.example/x.tar.gz"
        with tempfile.TemporaryDirectory() as tmp, self.assertRaisesRegex(rt_wheels.WheelError, "github.com"):
            rt_wheels.fetch_assets(foreign, Path(tmp), lambda url, limit: self.data[url])

    def test_the_job_sets_the_find_links_for_pip_and_uv(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env_file = Path(tmp) / "env"
            dest = Path(tmp) / "wheels"
            code = rt_wheels.run(["seant-aws/openjd-model-for-python"], dest, env_file,
                                 lambda repo: [self.good], lambda url, limit: self.data[url])
            self.assertEqual(code, 0)
            self.assertEqual(env_file.read_text(), f"PIP_FIND_LINKS={dest}\nUV_FIND_LINKS={dest}\n")
            self.assertEqual(len(list(dest.iterdir())), 2)

    def test_a_parent_without_a_complete_rehearsal_fails_the_job(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(rt_wheels.run(["seant-aws/openjd-model-for-python"], Path(tmp) / "w", Path(tmp) / "e",
                                           lambda repo: [], lambda u, n: b""), 1)
            self.assertEqual(rt_wheels.run(["not a repo"], Path(tmp) / "w", Path(tmp) / "e",
                                           lambda repo: [self.good], lambda u, n: b""), 1)

    def test_a_wheels_requires_dist_is_read_from_its_metadata_headers(self) -> None:
        self.assertEqual(rt_wheels.wheel_requires(self.whl), ["pyyaml == 6.0.*", "openjd-other >= 1; extra == 'x'"])

    def test_an_asset_without_a_sha256_digest_is_refused_before_it_is_downloaded(self) -> None:
        downloaded: list[str] = []

        def download(url: str, limit: int) -> bytes:
            downloaded.append(url)
            return self.data[url]

        no_digest: dict[str, Any] = json.loads(json.dumps(self.good))
        del no_digest["assets"][1]["digest"]
        with tempfile.TemporaryDirectory() as tmp, self.assertRaisesRegex(rt_wheels.WheelError,
                                                                          "openjd_model-0.19.0.tar.gz: no sha256 digest"):
            rt_wheels.fetch_assets(no_digest, Path(tmp), download)
        self.assertNotIn("https://github.com/dl/openjd_model-0.19.0.tar.gz", downloaded)
        for empty in ("", None):
            with self.subTest(digest=empty), tempfile.TemporaryDirectory() as tmp, \
                    self.assertRaisesRegex(rt_wheels.WheelError, "no sha256 digest"):
                blank: dict[str, Any] = json.loads(json.dumps(self.good))
                blank["assets"][1]["digest"] = empty
                rt_wheels.fetch_assets(blank, Path(tmp), download)


FIX_URL = "https://example-bucket.s3.us-west-2.amazonaws.com/trains/t/handoff/cli/pr/x.bundle?X-Amz-Signature=s"


def fix_ctx(api: Any = None, **fields: Any) -> rt.Context:
    args: dict[str, Any] = {"repo": REPO, "default_branch": "rt-ci", "token": "", "mode": "rehearsal",
                            "workdir": Path("/nonexistent"), "api": api if api is not None else WriteApi(),
                            "download": lambda u, n: b"", "fix": True}
    args.update(fields)
    return rt.Context(**args)


def fix_push(**fields: Any) -> dict[str, Any]:
    a: dict[str, Any] = {"kind": "push", "id": "t|fix|0", "branch": "bot/rt-bump", "tip": "a" * 40,
                         "base_sha": "b" * 40, "lease": "c" * 40, "bundle_url": FIX_URL, "bundle_sha256": "d" * 64,
                         "bundle_bytes": 10}
    a.update(fields)
    return a


class TestFixPhaseAllowlist(TestCase):
    """A fix job may write only the bump branch: push and open_or_update_pr of bot/rt-bump, pr_status, comment."""

    def test_the_fix_actions_on_the_bump_branch_are_allowed(self) -> None:
        ctx = fix_ctx()
        allowed: list[dict[str, Any]] = [
            fix_push(),
            {"kind": "open_or_update_pr", "id": "t|fix|1", "branch": "bot/rt-bump", "base": "rt-ci", "title": "t",
             "body": "b", "labels": ["agent-modified"]},
            {"kind": "pr_status", "id": "t|fix|2", "number": 12, "branch": "bot/rt-bump", "tip": "a" * 40},
            {"kind": "comment", "id": "t|fix|3", "number": 12, "body": "hi"}]
        for action in allowed:
            with self.subTest(kind=action["kind"]):
                self.assertEqual(rt.validate(action, ctx)["kind"], action["kind"])

    def test_every_other_kind_is_refused(self) -> None:
        ctx = fix_ctx()
        refused: list[dict[str, Any]] = [
            {"kind": "create_tag_and_prerelease", "id": "t|fix|0", "tag": "1.2.3", "sha": "a" * 40,
             "title": f"1.2.3 {rt.REHEARSAL_SUFFIX}", "notes": "n"},
            {"kind": "dispatch_workflow", "id": "t|fix|0", "workflow": "release_bump.yml", "ref": "rt-ci", "inputs": {}}]
        for action in refused:
            with self.subTest(kind=action["kind"]), \
                    self.assertRaisesRegex(rt.Refused, f"{action['kind']}: a fix may do only "):
                rt.validate(action, ctx)

    def test_any_branch_but_the_bump_branch_is_refused(self) -> None:
        ctx = fix_ctx()
        for branch in ("bot/release-1.2.3", "bot/rt-bump-2", "bot/other"):
            for action in (fix_push(branch=branch),
                           {"kind": "open_or_update_pr", "id": "t|fix|1", "branch": branch, "base": "rt-ci",
                            "title": "t", "body": "b"},
                           {"kind": "pr_status", "id": "t|fix|2", "number": 12, "branch": branch, "tip": "a" * 40}):
                with self.subTest(kind=action["kind"], branch=branch), \
                        self.assertRaisesRegex(rt.Refused, f"a fix may write only bot/rt-bump, not '{branch}'"):
                    rt.validate(action, ctx)

    def test_a_fix_push_needs_its_lease(self) -> None:
        action = fix_push()
        del action["lease"]
        with self.assertRaisesRegex(rt.Refused, "push: a fix push needs the lease"):
            rt.validate(action, fix_ctx())

    def test_the_gateway_path_keeps_its_wider_set(self) -> None:
        # Not a fix job: another bot branch and a rehearsal tag are still validated as before.
        ctx = fix_ctx(fix=False)
        self.assertEqual(rt.validate(fix_push(branch="bot/other"), ctx)["branch"], "bot/other")
        self.assertEqual(rt.validate({"kind": "create_tag_and_prerelease", "id": "t|0", "tag": "1.2.3", "sha": "a" * 40,
                                      "title": f"1.2.3 {rt.REHEARSAL_SUFFIX}", "notes": "n"}, ctx)["tag"], "1.2.3")

    def test_a_fix_comment_must_be_on_the_bump_pr(self) -> None:
        class ReleasePrApi(WriteApi):
            def __call__(self, method: str, path: str, body: Any = None) -> Any:
                if method == "GET" and path.endswith("/pulls/13"):
                    return open_pr_state(number=13, head={"ref": "bot/release-1.2.3", "sha": HEAD,
                                                          "repo": {"full_name": REPO}})
                return super().__call__(method, path, body)

        api = ReleasePrApi()
        (result,) = rt.execute([{"kind": "comment", "id": "t|fix|3", "number": 13, "body": "hi"}], fix_ctx(api))
        self.assertFalse(result["ok"])
        self.assertIn("PR #13 is from bot/release-1.2.3, not bot/rt-bump", result["error"])
        self.assertEqual(api.comments, [])

    def test_the_fix_jobs_run_their_handoffs_in_fix_mode(self) -> None:
        for command, env in (("fix", {"RT_FIX_PR": "12", "RT_FIX_HEAD_SHA": HEAD, "RT_FIX_RUN_ID": "991"}),
                             ("fix-poll", {})):
            seen: list[rt.Context] = []

            def converse(ctx: rt.Context, call: Any, **kw: Any) -> rt.Conversation:
                seen.append(ctx)
                return rt.Conversation(plan={})

            with self.subTest(command=command), tempfile.TemporaryDirectory() as tmp, \
                    mock.patch.dict(os.environ, {"RT_MODE": "rehearsal", "GITHUB_REPOSITORY": REPO, "GITHUB_TOKEN": "gh",
                                                 "RT_GATEWAY_FUNCTION": "rt-train-gateway",
                                                 "RT_GATEWAY_AUDIENCE": "rt-train-gateway",
                                                 "GITHUB_REF": "refs/heads/rt-ci", "RUNNER_TEMP": tmp,
                                                 "GITHUB_STEP_SUMMARY": "", **env}), \
                    mock.patch.object(rt, "github_api", lambda token, base="": PrApi()), \
                    mock.patch.object(rt, "converse", converse), mock.patch("builtins.print"):
                self.assertEqual(rt.GH_COMMANDS[command](), 0)
                self.assertEqual([(c.fix, c.token) for c in seen], [(True, "gh")])


class FixPushApi:
    """GitHub for a fix push: the open bump PR, its labels, and where the bump branch was when it was labelled."""

    def __init__(self, origin: Path, head_repo: str = REPO) -> None:
        self.origin = origin
        self.head_repo = head_repo
        self.calls: list[tuple[str, str, Any]] = []
        self.labelled_at: list[str] = []

    def __call__(self, method: str, path: str, body: Any = None) -> Any:
        self.calls.append((method, path, body))
        base = f"/repos/{REPO}"
        if method == "GET" and path.startswith(f"{base}/pulls?"):
            return [open_pr_state(head={"ref": "bot/rt-bump", "sha": HEAD, "repo": {"full_name": self.head_repo}})]
        if method == "GET" and path == f"{base}/labels/agent-modified":
            raise rt.ApiError(404, "Not Found")
        if method == "POST" and path == f"{base}/labels":
            return {}
        if method == "POST" and path == f"{base}/issues/12/labels":
            self.labelled_at.append(sh(self.origin, "rev-parse", "refs/heads/bot/rt-bump"))
            return []
        raise AssertionError((method, path))


class TestFixPush(TestCase):
    """A fix train's push: only the agent's commits on the gated bump, after the PR is labelled agent-modified."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.origin = self.tmp / "origin.git"
        sh(self.tmp, "init", "--quiet", "--bare", "-b", "rt-ci", str(self.origin))
        self.work = init_repo(self.tmp / "work", "rt-ci")
        self.base = commit(self.work, {"pyproject.toml": "x\n", "src.py": "a\n"}, "init")
        sh(self.work, "push", "--quiet", str(self.origin), "rt-ci")
        sh(self.work, "switch", "--quiet", "-c", "bot/rt-bump")
        self.bump = commit(self.work, {"pyproject.toml": "y\n"}, "feat!: Require openjd-model 0.19", bot=True)
        sh(self.work, "push", "--quiet", str(self.origin), "bot/rt-bump")

    def agent(self, message: str = "fix: adapt to openjd-model 0.19\n\nAgent-Session: s1") -> str:
        return commit(self.work, {"src.py": f"{message[:20]}\n"}, message, bot=True)

    def action(self) -> tuple[dict[str, Any], bytes]:
        tip = sh(self.work, "rev-parse", "HEAD")
        out = self.tmp / f"{tip}.bundle"
        sh(self.work, "bundle", "create", "--quiet", str(out), "refs/heads/bot/rt-bump", f"^{self.base}")
        data = out.read_bytes()
        return fix_push(tip=tip, base_sha=self.base, lease=self.bump, bundle_sha256=hashlib.sha256(data).hexdigest(),
                        bundle_bytes=len(data)), data

    def run_push(self, api: FixPushApi) -> dict[str, Any]:
        action, data = self.action()
        workdir = self.tmp / "wd"
        workdir.mkdir(exist_ok=True)
        ctx = fix_ctx(api, workdir=workdir, download=lambda u, n: data, remote_url=str(self.origin))
        (result,) = rt.execute([action], ctx)
        return result

    def remote(self) -> str:
        return sh(self.origin, "rev-parse", "refs/heads/bot/rt-bump")

    def test_the_agents_commits_are_pushed_after_the_pr_is_labelled_agent_modified(self) -> None:
        self.agent()
        tip = self.agent("test: cover it\n\nSigned-off-by: a\nAgent-Session: s1")
        api = FixPushApi(self.origin)
        result = self.run_push(api)
        self.assertTrue(result["ok"], result)
        self.assertEqual(self.remote(), tip)
        # Labelled once, while the branch still held the gated bump: CI's next run sees an agent-modified PR.
        self.assertEqual(api.labelled_at, [self.bump])
        self.assertIn(("POST", f"/repos/{REPO}/issues/12/labels", {"labels": ["agent-modified"]}), api.calls)

    def test_a_commit_without_an_agent_session_trailer_is_refused_unpushed_and_unlabelled(self) -> None:
        self.agent()
        self.agent("fix: a commit the agent did not sign\n\nSigned-off-by: a")
        api = FixPushApi(self.origin)
        result = self.run_push(api)
        self.assertFalse(result["ok"])
        self.assertRegex(result["error"], r"push: commit [0-9a-f]{12} has no Agent-Session trailer")
        self.assertEqual(self.remote(), self.bump)
        self.assertEqual(api.labelled_at, [])

    def test_a_trailer_only_in_the_body_text_does_not_count(self) -> None:
        self.agent("fix: x\n\nThe message mentions Agent-Session: s1 inline.")
        result = self.run_push(FixPushApi(self.origin))
        self.assertFalse(result["ok"])
        self.assertIn("has no Agent-Session trailer", result["error"])
        self.assertEqual(self.remote(), self.bump)

    def test_a_push_with_no_agent_commit_is_refused(self) -> None:
        result = self.run_push(FixPushApi(self.origin))
        self.assertFalse(result["ok"])
        self.assertIn("push: a fix push must add the agent's commits on top of the lease", result["error"])

    def test_without_this_repositorys_open_bump_pr_nothing_is_pushed(self) -> None:
        self.agent()
        api = FixPushApi(self.origin, head_repo="someone/fork")
        result = self.run_push(api)
        self.assertFalse(result["ok"])
        self.assertIn(f"push: no open bot/rt-bump PR of {REPO} to label agent-modified", result["error"])
        self.assertEqual(self.remote(), self.bump)
        self.assertEqual(api.labelled_at, [])


class ReleaseBumpApi:
    def __init__(self, open_prs: list[dict[str, Any]]) -> None:
        self.open_prs = open_prs
        self.calls: list[tuple[str, str]] = []

    def __call__(self, method: str, path: str, body: Any = None) -> Any:
        self.calls.append((method, path))
        if (method, path) == ("GET", f"/repos/{REPO}"):
            return {"default_branch": "rt-ci"}
        if method == "GET" and path.startswith(f"/repos/{REPO}/pulls?"):
            return self.open_prs
        if method == "POST" and path.endswith("/dispatches"):
            return None
        raise AssertionError((method, path))


class TestReleaseBump(TestCase):
    def run_it(self, open_prs: list[dict[str, Any]]) -> ReleaseBumpApi:
        api = ReleaseBumpApi(open_prs)
        with mock.patch.dict(os.environ, {"GITHUB_REPOSITORY": REPO, "GITHUB_TOKEN": "t", "RT_MODE": "live",
                                          "GITHUB_STEP_SUMMARY": ""}), \
                mock.patch.object(rt, "github_api", lambda token, base="": api), mock.patch("builtins.print"):
            self.assertEqual(rt.run_release_bump(), 0)
        return api

    def test_an_open_bump_pr_of_this_repository_holds_the_release(self) -> None:
        api = self.run_it([{"head": {"ref": "bump/0.19.0", "repo": {"full_name": REPO}}}])
        self.assertFalse(any(m == "POST" for m, _ in api.calls))

    def test_a_forks_bump_branch_pr_does_not_hold_the_release(self) -> None:
        for head_repo in ({"full_name": "someone/fork"}, None):
            with self.subTest(head_repo=head_repo):
                api = self.run_it([{"head": {"ref": "bump/0.19.0", "repo": head_repo}}])
                self.assertIn(("POST", f"/repos/{REPO}/actions/workflows/release_bump.yml/dispatches"), api.calls)


class TestScriptEntryPoint(TestCase):
    """The jobs run `python release_train.py <command>`, so the script is __main__ while the rt_* modules import
    release_train: both must be one module, or `except rt.ApiError` in an rt_* module misses the script's errors."""

    def test_rt_modules_see_the_running_script_when_run_as_main(self) -> None:
        driver: str = (
            "import runpy, sys\n"
            f"sys.path.insert(0, {str(SCRIPTS)!r})\n"
            "sys.argv = ['release_train.py']\n"
            "try:\n"
            f"    runpy.run_path({str(SCRIPTS / 'release_train.py')!r}, run_name='__main__')\n"
            "except SystemExit:\n"
            "    pass\n"
            "import rt_route\n"
            "print(rt_route.rt.__name__, rt_route.rt.ApiError.__module__)\n"
        )
        out = subprocess.run([sys.executable, "-c", driver], check=True, capture_output=True, text=True)
        self.assertEqual(out.stdout.strip(), "__main__ __main__")


if __name__ == "__main__":
    unittest_main()
