# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# Fork testing only (this branch, never upstream): the rehearsal's jobs. The release PR it writes (bot/release-X.Y.Z),
# its publish (tag, prerelease and assets), the forks' dispatch, and the rehearsal wheel source (rt_wheels.py) the
# downstream fork CI installs from.

from __future__ import annotations

import hashlib
import io
import json
import os
import tempfile
import zipfile
from pathlib import Path
from typing import Any
from unittest import TestCase, main as unittest_main, mock

from rt_helpers import commit, init_repo, sh

import release_train as rt
import rt_wheels


REPO = "seant-aws/openjd-cli"
HEAD = "b" * 40


def doc(**fields: Any) -> dict[str, Any]:
    d: dict[str, Any] = {"action": "reopen", "repo": REPO, "head": "bot/rt-bump", "head_sha": HEAD, "base": "rt-ci",
                         "number": 12, "title": "", "body": ""}
    d.update(fields)
    return d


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
            return _pr_state(number=int(path.rsplit("/", 1)[1]))
        if method == "PATCH" and "/pulls/" in path:
            return _pr_state()
        if method == "POST" and path.endswith("/pulls"):
            return {"number": 41, "html_url": "u", "head": {"ref": body["head"], "repo": {"full_name": REPO}}}
        raise AssertionError((method, path))


def _pr_state(**fields: Any) -> dict[str, Any]:
    pr: dict[str, Any] = {"number": 12, "state": "open", "labels": [], "html_url": "https://github.com/x/pull/12",
                          "head": {"ref": "bot/rt-bump", "sha": HEAD, "repo": {"full_name": REPO}},
                          "base": {"ref": "rt-ci"}}
    pr.update(fields)
    return pr


class TestReleaseWrite(TestCase):
    """The write job, for the rehearsal's release PR: only CHANGELOG.md, only on bot/release-X.Y.Z."""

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

    def test_a_release_may_change_only_the_changelog(self) -> None:
        tip, data = self.make("bot/release-0.19.0", {"CHANGELOG.md": "new\nold\n"}, "chore(release): 0.19.0")
        p = self.plan(tip, data, kind="release", branch="bot/release-0.19.0", title="chore(release): 0.19.0")
        self.assertEqual(rt.write(p, data, self.ctx(WriteApi()), True)["head"], "bot/release-0.19.0")
        tip, data = self.make("bot/release-0.19.1", {"pyproject.toml": "q\n"}, "chore(release): 0.19.1")
        with self.assertRaisesRegex(rt.Refused, "may not change"):
            rt.write(self.plan(tip, data, kind="release", branch="bot/release-0.19.1", title="chore(release): 0.19.1"),
                     data, self.ctx(WriteApi()), True)


class TestReleaseOpenPrDoc(TestCase):
    def test_a_release_pr_doc_parses(self) -> None:
        create = doc(action="create", number=0, title="chore(release): 0.19.0", body="notes",
                     head="bot/release-0.19.0")
        self.assertEqual(rt.parse_open_pr_doc(json.dumps(create)), create)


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


class DispatchApi:
    def __init__(self, token: str, calls: list[tuple[str, str, str]]) -> None:
        self.token = token
        self.calls = calls

    def __call__(self, method: str, path: str, body: Any = None) -> Any:
        self.calls.append((self.token, method, path))
        if method == "GET":
            return {"default_branch": "rt-ci"}
        return None


class TestForkDispatch(TestCase):
    """In rehearsal mode only, the seant-aws forks are dispatched, each with its upstream organization's token."""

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

    def test_the_dispatch_job_passes_its_mode_to_the_fork_check(self) -> None:
        # The job's RT_MODE (the workflow's inputs.mode) is what lets a rehearsal dispatch the forks.
        for mode, posted in (("rehearsal", 1), ("live", 0)):
            calls: list[tuple[str, str, str]] = []
            env = {"RT_MODE": mode, "RT_RELEASE_VERSION": "0.18.0", "GITHUB_REPOSITORY": "seant-aws/openjd-sessions",
                   "RT_DISPATCH_REPOS": "seant-aws/openjd-cli", "RT_DISPATCH_TOKEN_OPENJOBDESCRIPTION": "T1",
                   "GITHUB_STEP_SUMMARY": ""}
            with self.subTest(mode=mode), mock.patch.dict(os.environ, env), mock.patch("builtins.print"), \
                    mock.patch.object(rt, "github_api", lambda token, base="": DispatchApi(token, calls)):
                self.assertEqual(rt.run_dispatch_children(), 0)
                self.assertEqual(len([c for c in calls if c[1] == "POST"]), posted)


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


if __name__ == "__main__":
    unittest_main()
