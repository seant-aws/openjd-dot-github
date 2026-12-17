# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# Tests of release_train.py against an in-memory GitHub, PyPI, crates.io and Slack.
# Run from .github/scripts with: python -m pytest
from __future__ import annotations

import base64
import io
import re
import shutil
import subprocess
import sys
import urllib.error
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).parent))
import release_train as rt  # noqa: E402

T: datetime = datetime(2026, 12, 16, 3, 7, tzinfo=UTC)  # a Wednesday
OWN: str = "OpenJobDescription/.github"
MODEL: str = "OpenJobDescription/openjd-model-for-python"
SESSIONS: str = "OpenJobDescription/openjd-sessions-for-python"
CLI: str = "OpenJobDescription/openjd-cli"
WA: str = "aws-deadline/deadline-cloud-worker-agent"
RS: str = "OpenJobDescription/openjd-rs"
BOT: str = "train-bot"

CARGO: str = """[package]
name = "openjd-python"

[dependencies]
openjd-expr = "0.18.1"
openjd-model = "0.18.0"
openjd-sessions = "0.12.1"
pyo3 = "0.25"
"""
SESSIONS_PY: str = """[project]
name = "openjd-sessions"
dependencies = [
  "pywin32 >= 307; platform_system == 'Windows'",
  # 0.15 is the floor
  "openjd-model >= 0.15,< 0.16",
]
"""
CLI_PY: str = """[project]
dependencies = [
  "openjd-sessions >= 0.13,< 0.16",
  "openjd-model >= 0.13,< 0.16"
]
"""
WA_PY: str = """[project]
dependencies = [
    # 0.15.0 requires openjd-model 0.15.
    "openjd-sessions == 0.15.0",
    "openjd-model >= 0.15, < 0.16",
]
"""


def iso(t: datetime) -> str:
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def release(
    tag: str, published: datetime, prerelease: bool = False, assets: list[datetime] | None = None
) -> dict[str, Any]:
    return {
        "tag_name": tag,
        "published_at": iso(published),
        "draft": False,
        "prerelease": prerelease,
        "html_url": f"https://github.com/x/releases/tag/{tag}",
        "assets": [{"created_at": iso(a)} for a in assets or []],
    }


def pr(
    number: int,
    ref: str,
    full: str,
    created: datetime,
    title: str = "t",
    sha: str = "head1",
    merged: datetime | None = None,
    state: str = "open",
) -> dict[str, Any]:
    return {
        "number": number,
        "title": title,
        "state": state,
        "created_at": iso(created),
        "merged_at": iso(merged) if merged else None,
        "merge_commit_sha": f"m{number}",
        "head": {"ref": ref, "sha": sha, "repo": {"full_name": full}},
    }


def run(
    rid: int,
    created: datetime,
    status: str = "completed",
    conclusion: str = "success",
    name: str = "Release: Bump",
    attempt: int = 1,
    head_sha: str = "",
) -> dict[str, Any]:
    return {
        "id": rid,
        "created_at": iso(created),
        "updated_at": iso(created + timedelta(minutes=2)),
        "run_started_at": iso(created),
        "status": status,
        "conclusion": conclusion,
        "name": name,
        "run_attempt": attempt,
        "head_sha": head_sha,
        "display_title": name,
    }


class Hub:
    """An in-memory GitHub REST API: the reads the train makes and the writes it records."""

    def __init__(self) -> None:
        old: datetime = T - timedelta(days=10)
        self.data: dict[str, dict[str, Any]] = {}
        for full, files, tags in (
            (MODEL, {rt.CARGO_TOML: CARGO}, ["0.15.0"]),
            (SESSIONS, {"pyproject.toml": SESSIONS_PY}, ["0.15.0"]),
            (CLI, {"pyproject.toml": CLI_PY}, ["0.14.0"]),
            (WA, {"pyproject.toml": WA_PY}, ["0.33.0"]),
            (RS, {}, []),
        ):
            self.data[full] = {
                "releases": [release(t, old) for t in tags],
                "pulls": [],
                "runs": {},
                "files": {
                    (b, p): t for p, t in files.items() for b in ("mainline", "main", "head1")
                },
                "refs": {"mainline": "base1", "main": "base1"},
                "commits": {},
                "ci": [],
                "jobs": {},
                "compare": {},
                "logs": {},
            }
        self.data[SESSIONS]["files"][("0.15.0", "pyproject.toml")] = SESSIONS_PY
        self.own_runs: list[dict[str, Any]] = [
            {
                **run(100, T, status="in_progress", conclusion="", name="x"),
                "display_title": "Release train poll",
            },
            {**run(99, T - timedelta(minutes=10)), "display_title": "Release train poll"},
        ]
        self.annotations: dict[int, list[dict[str, Any]]] = {}
        self.writes: list[tuple[str, str, Any]] = []
        self.run_appears_after: int | None = (
            0  # polls after a dispatch until its run shows up; None: never
        )
        self._polls: int = 0
        self.fail: dict[str, int] = {}  # path regex -> HTTP status raised for a GET
        self.fail_writes: dict[str, int] = {}  # path regex -> HTTP status raised for a write
        self.user_reads: int = 0
        self.enabled: list[str] = []  # the tokens that re-enabled the train's own workflow

    def repo(self, full: str) -> dict[str, Any]:
        return self.data[full]

    def api(self, token: str) -> rt.Api:
        return lambda method, path, body=None: self.request(method, path, body, token)

    def request(self, method: str, path: str, body: Any = None, token: str = rt.TOKEN) -> Any:
        for pattern, status in (self.fail if method == "GET" else self.fail_writes).items():
            if re.search(pattern, path):
                raise rt.ApiError(status, f"{method} {path}: HTTP {status}")
        if path == f"/repos/{OWN}/actions/workflows/{rt.SELF_WORKFLOW}/enable" and method == "PUT":
            self.enabled.append(token)
            return None
        if method != "GET":
            self.writes.append((method, path, body))
        if path == "/user":
            self.user_reads += 1
            return {"login": BOT, "id": 7}
        m = re.fullmatch(r"/repos/([^/]+/[^/]+)(/.*)", path)
        assert m, path
        full, rest = m.group(1), m.group(2)
        if full == OWN and rest.startswith(f"/actions/workflows/{rt.SELF_WORKFLOW}/runs"):
            return {"workflow_runs": self.own_runs}
        if (
            full == OWN
            and (j := re.fullmatch(r"/actions/runs/(\d+)/jobs.*", rest))
            and int(j.group(1)) < 1000
        ):
            return {"jobs": [{"id": int(j.group(1)) * 10}]}
        if full == OWN and (a := re.fullmatch(r"/check-runs/(\d+)/annotations.*", rest)):
            return self.annotations.get(int(a.group(1)) // 10, [])
        d: dict[str, Any] = self.data[full]
        if rest.startswith("/releases"):
            return d["releases"]
        if rest.startswith("/pulls?state="):
            query: dict[str, str] = dict(q.split("=", 1) for q in rest.split("?", 1)[1].split("&"))
            found: list[dict[str, Any]] = [
                p
                for p in d["pulls"]
                if p["state"] == query["state"]
                and (
                    "head" not in query
                    or query["head"] == f"{full.split('/')[0]}:{p['head']['ref']}"
                )
            ]
            # Newest update first, a page at a time, as GitHub answers `sort=updated&direction=desc`.
            found.sort(key=lambda p: str(p.get("updated_at") or p["created_at"]), reverse=True)
            size, page = int(query.get("per_page", "30")), int(query.get("page", "1"))
            return found[(page - 1) * size : page * size]
        if c := re.fullmatch(r"/actions/jobs/(\d+)/logs", rest):
            if int(c.group(1)) not in d["logs"]:
                raise rt.ApiError(404, "no log")
            return d["logs"][int(c.group(1))]
        if (w := re.fullmatch(r"/actions/workflows/([^/]+)/runs.*", rest)) and method == "GET":
            if w.group(1) == rt.BUMP_WORKFLOW and "per_page=10" in rest:
                self._polls += 1
                if self.run_appears_after is not None and self._polls > self.run_appears_after:
                    return {"workflow_runs": d["runs"].get(w.group(1), []) + [run(5000, T)]}
            return {"workflow_runs": d["runs"].get(w.group(1), [])}
        if c := re.fullmatch(r"/contents/(.+)\?ref=(.+)", rest):
            key = (c.group(2), c.group(1))
            if key not in d["files"]:
                raise rt.ApiError(404, "no such file")
            return {"content": base64.b64encode(d["files"][key].encode()).decode()}
        if c := re.fullmatch(r"/compare/(.+)\.\.\.(.+)", rest):
            return {"status": d["compare"].get((c.group(1), c.group(2)), "behind")}
        if c := re.fullmatch(r"/pulls/(\d+)/commits.*", rest):
            return d["commits"].get(int(c.group(1)), [{"author": {"login": BOT}}])
        if c := re.fullmatch(r"/git/ref/heads/(.+)", rest):
            if c.group(1) not in d["refs"]:
                raise rt.ApiError(404, "no ref")
            return {"object": {"sha": d["refs"][c.group(1)]}}
        if re.fullmatch(r"/git/commits/\w+", rest) and method == "GET":
            return {"tree": {"sha": "tree1"}}
        if c := re.fullmatch(r"/actions/runs\?head_sha=(\w+).*", rest):
            return {"workflow_runs": [r for r in d["ci"] if r["head_sha"] == c.group(1)]}
        if c := re.fullmatch(r"/actions/runs/(\d+)/jobs.*", rest):
            return {"jobs": d["jobs"].get(int(c.group(1)), [])}
        if rest == "/git/trees":
            return {"sha": "tree2"}
        if rest == "/git/commits":
            return {"sha": "commit2"}
        if rest == "/git/refs":
            d["refs"][body["ref"].removeprefix("refs/heads/")] = body["sha"]
            return {}
        if rest == "/pulls" and method == "POST":
            number: int = 200 + len([w for w in self.writes if w[1].endswith("/pulls")])
            return pr(number, body["head"], full, T, title=body["title"], sha="commit2")
        if c := re.fullmatch(r"/git/refs/heads/(.+)", rest):
            d["refs"].pop(c.group(1), None)
            return None
        return None

    def wrote(self, method: str, suffix: str) -> list[Any]:
        return [b for m, p, b in self.writes if m == method and p.endswith(suffix)]


class Reg(rt.Registry):
    def __init__(self) -> None:
        self.crates: dict[str, str] = {
            "openjd-expr": "0.18.1",
            "openjd-model": "0.18.0",
            "openjd-sessions": "0.12.1",
        }
        self.crate_time: datetime = T - timedelta(days=10)
        self.pypi: dict[tuple[str, str], datetime] = {}

    def newest_crate(self, crate: str) -> tuple[str, datetime]:
        return self.crates[crate], self.crate_time

    def pypi_upload(self, package: str, version: str) -> datetime | None:
        return self.pypi.get((package, version), T - timedelta(days=9))


class Resp:
    def __init__(self, status: int) -> None:
        self.status = status

    def __enter__(self) -> Resp:
        return self

    def __exit__(self, *a: object) -> None:
        return None


class SlackServer:
    """Webhooks by URL: each answers a status, records the URLs it was posted to."""

    def __init__(self, answers: dict[str, int] | None = None) -> None:
        self.answers: dict[str, int] = answers or {}
        self.urls: list[str] = []

    def __call__(self, req: Any, timeout: float) -> Resp:
        url: str = req.full_url
        self.urls.append(url)
        status: int = self.answers.get(url, 200)
        if status >= 400:
            raise urllib.error.HTTPError(url, status, "no", {}, io.BytesIO(b"invalid_token"))  # type: ignore[arg-type]
        return Resp(status)


DEFAULT_HOOK: str = "https://hooks.example/default-secret"
ACTION_HOOK: str = "https://hooks.example/action-secret"


def make(
    hub: Hub,
    reg: Reg | None = None,
    *,
    dry: bool = False,
    kickoff: bool = False,
    check: Callable[[rt.Repo], bool] = lambda r: False,
    cfg: rt.Config | None = None,
    sleeps: list[float] | None = None,
    server: SlackServer | None = None,
) -> rt.Train:
    def rust(r: rt.Repo, c: dict[str, str]) -> dict[str, str]:
        return {f: f"{f} {c}" for f in rt.RUST_FILES}

    return rt.Train(
        cfg or rt.config(),
        hub.api,
        reg or Reg(),
        dry=dry,
        own_repo=OWN,
        run_id=100,
        kickoff_now=kickoff,
        now=lambda: T,
        sleep=(sleeps if sleeps is not None else []).append,
        check=check,
        bump_rust=rust,
        hooks=rt.Webhooks(DEFAULT_HOOK, ACTION_HOOK, opener=server or SlackServer()),
    )


def recorder(seen: list[str], answer: bool) -> Callable[[rt.Repo], bool]:
    def check(r: rt.Repo) -> bool:
        seen.append(r.key)
        return answer

    return check


def events(train: rt.Train) -> list[tuple[str, str]]:
    return [(b["event"], b["repo"]) for b in train.sent]


# -- pins -------------------------------------------------------------------------------------------------------


def test_model_moves_every_crate_to_its_newest_release_including_a_patch() -> None:
    current = {"openjd-expr": "0.18.1", "openjd-model": "0.18.0", "openjd-sessions": "0.12.1"}
    newest = {"openjd-expr": "0.18.2", "openjd-model": "0.18.0", "openjd-sessions": "0.13.0"}
    assert rt.model_pins(current, newest) == {
        "openjd-expr": "0.18.2",
        "openjd-model": "0.18.0",
        "openjd-sessions": "0.13.0",
    }


def test_model_never_moves_a_crate_down() -> None:
    assert rt.model_pins({"openjd-model": "0.19.0"}, {"openjd-model": "0.18.0"}) == {
        "openjd-model": "0.19.0"
    }


def test_sessions_moves_both_bounds_on_a_new_model_minor() -> None:
    assert rt.sessions_pin(">= 0.15,< 0.16", "0.16.2") == ">= 0.16,< 0.17"


def test_sessions_keeps_its_range_for_a_patch_it_admits() -> None:
    assert rt.sessions_pin(">= 0.15,< 0.16", "0.15.3") == ">= 0.15,< 0.16"


def test_cli_raises_only_the_upper_bound() -> None:
    assert rt.cli_pin(">= 0.13,< 0.15", "0.15.2") == ">= 0.13,< 0.16"


def test_cli_keeps_a_range_that_admits_the_newest() -> None:
    assert rt.cli_pin(">= 0.13,< 0.15", "0.14.9") == ">= 0.13,< 0.15"


def test_wa_pins_sessions_exactly_and_copies_the_model_range_from_the_sessions_tag() -> None:
    assert rt.wa_pins("== 0.15.0", ">= 0.15, < 0.16", "0.16.1", ">= 0.16,< 0.17") == (
        "== 0.16.1",
        ">= 0.16,< 0.17",
    )


def test_wa_keeps_its_model_text_when_the_ranges_are_equal() -> None:
    assert rt.wa_pins("== 0.15.0", ">= 0.15, < 0.16", "0.15.1", ">=0.15,<0.16") == (
        "== 0.15.1",
        ">= 0.15, < 0.16",
    )


def test_find_python_by_name_skips_comments_and_markers_and_set_python_changes_only_the_spec() -> (
    None
):
    assert rt.find_python(SESSIONS_PY, "openjd_model") == (
        "openjd-model >= 0.15,< 0.16",
        ">= 0.15,< 0.16",
    )
    out: str = rt.set_python(SESSIONS_PY, "openjd-model", ">= 0.16,< 0.17")
    assert out == SESSIONS_PY.replace(
        '"openjd-model >= 0.15,< 0.16"', '"openjd-model >= 0.16,< 0.17"'
    )
    assert rt.find_python(SESSIONS_PY, "openjd-cli") is None


def test_find_cargo_reads_the_dependencies_table() -> None:
    assert rt.find_cargo(CARGO, "openjd-sessions") == "0.12.1"
    out: str = rt.set_cargo(CARGO, "openjd-sessions", "0.13.0")
    assert out == CARGO.replace('openjd-sessions = "0.12.1"', 'openjd-sessions = "0.13.0"')


def test_rust_bump_installs_the_cargo_about_cli_and_regenerates_the_licenses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ran: list[list[str]] = []

    def clone(repo: rt.Repo, into: Path, full_history: bool) -> Path:
        (into / "rust-bindings").mkdir(parents=True)
        (into / rt.CARGO_TOML).write_text(CARGO, encoding="utf-8")
        (into / "Cargo.lock").write_text("lock", encoding="utf-8")
        (into / "THIRD-PARTY-LICENSES.txt").write_text("licenses", encoding="utf-8")
        return into

    def run(args: list[str], cwd: Path | None = None, check: bool = True) -> Any:
        ran.append(list(args))
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(rt, "_clone", clone)
    monkeypatch.setattr(rt, "_run", run)
    monkeypatch.setattr(shutil, "which", lambda name: None)
    out: dict[str, str] = rt.rust_bump(rt.config().repos["model"], {"openjd-sessions": "0.12.2"})
    assert ran == [
        ["cargo", "update", "--quiet", "-p", "openjd-sessions"],
        [
            "cargo",
            "install",
            "--quiet",
            "cargo-about",
            "--version",
            "0.9.3",
            "--locked",
            "--features",
            "cli",
        ],
        ["bash", "scripts/check_third_party_licenses.sh", "--update"],
    ]
    assert 'openjd-sessions = "0.12.2"' in out[rt.CARGO_TOML]


def test_branch_name_is_a_hash_of_the_sorted_targets() -> None:
    a = rt.branch_name({"openjd-sessions": "== 0.16.1", "openjd-model": ">= 0.16,< 0.17"})
    b = rt.branch_name({"openjd-model": ">= 0.16,< 0.17", "openjd-sessions": "== 0.16.1"})
    assert a == b and re.fullmatch(r"release-train/bump-[0-9a-f]{8}", a)
    assert rt.branch_name({"openjd-model": ">= 0.17,< 0.18"}) != rt.branch_name(
        {"openjd-model": ">= 0.16,< 0.17"}
    )


# -- window, epoch, filters -------------------------------------------------------------------------------------


def _own(
    rid: int, start: datetime, conclusion: str = "success", title: str = "Release train poll"
) -> dict[str, Any]:
    return {
        "id": rid,
        "run_started_at": iso(start),
        "conclusion": conclusion,
        "display_title": title,
    }


def test_window_starts_at_the_newest_earlier_success_that_is_not_a_dry_run() -> None:
    runs = [
        _own(1, T - timedelta(minutes=30)),
        _own(2, T - timedelta(minutes=20), "failure"),
        _own(3, T - timedelta(minutes=10), title="Release train poll (dry run)"),
        _own(4, T),
    ]
    assert rt.window(runs, 4, T) == (T - timedelta(minutes=30), 1)


def test_window_is_capped_at_a_day_and_is_an_hour_on_the_first_run() -> None:
    assert rt.window([_own(1, T - timedelta(days=3))], 9, T) == (T - timedelta(hours=24), 1)
    assert rt.window([], 9, T) == (T - timedelta(hours=1), None)


def test_epoch_is_monday_1500_or_a_later_kickoff_run_but_not_a_dry_one() -> None:
    monday = datetime(2026, 12, 14, 15, 0, tzinfo=UTC)
    assert rt.epoch([], T, False) == monday
    kick = T - timedelta(hours=2)
    assert rt.epoch([_own(1, kick, title="Release train kickoff")], T, False) == kick
    assert rt.epoch([_own(1, kick, title="Release train kickoff (dry run)")], T, False) == monday
    assert rt.epoch([], T, True) == T
    assert rt.epoch([], monday - timedelta(minutes=1), False) == monday - timedelta(days=7)


def test_runner_only_counts_only_failures_without_steps() -> None:
    no_steps = {"conclusion": "failure", "steps": []}
    assert (
        rt.runner_only([no_steps, {"conclusion": "cancelled"}, {"conclusion": "success"}]) is True
    )
    assert rt.runner_only([no_steps, {"conclusion": "failure", "steps": [{"name": "x"}]}]) is False
    assert rt.runner_only([{"conclusion": "success"}]) is False


def test_releasable_by_print_tag() -> None:
    assert rt.releasable(0, "0.16.0\n", "", lambda t: False, lambda t: True) is True
    assert rt.releasable(0, "0.15.0\n", "", lambda t: True, lambda t: True) is False
    with pytest.raises(RuntimeError, match="not on the release branch"):
        rt.releasable(0, "0.15.0\n", "", lambda t: True, lambda t: False)
    with pytest.raises(RuntimeError, match="exited 2"):
        rt.releasable(2, "", "boom", lambda t: True, lambda t: True)


# -- notify -----------------------------------------------------------------------------------------------------


def test_a_quiet_run_posts_and_writes_nothing() -> None:
    hub = Hub()
    train = make(hub)
    assert train.run() == 0
    assert events(train) == [] and hub.writes == []


def test_released_is_posted_only_in_the_window_holding_published_at() -> None:
    hub = Hub()
    hub.repo(CLI)["releases"].append(release("0.14.1", T - timedelta(minutes=5)))
    hub.repo(WA)["releases"].append(
        release("0.33.1", T - timedelta(minutes=15))
    )  # in the previous window
    train = make(hub)
    train.run()
    assert events(train) == [("released", CLI)]
    assert train.sent[0]["title"] == "\U0001f680 Released openjd-cli 0.14.1"


def test_new_model_event_time_is_published_plus_15m_when_pypi_is_ready() -> None:
    hub, reg = Hub(), Reg()
    hub.repo(MODEL)["releases"].append(release("0.15.1", T - timedelta(minutes=20)))
    reg.pypi[("openjd-model", "0.15.1")] = T - timedelta(minutes=19)
    train = make(hub, reg)
    train.run()
    assert events(train) == [("new_model_on_pypi", MODEL)]
    assert train.sent[0]["action"] == "import openjd-model 0.15.1"


def test_new_model_event_moves_to_a_late_pypi_upload_time() -> None:
    hub, reg = Hub(), Reg()
    hub.repo(MODEL)["releases"].append(release("0.15.1", T - timedelta(minutes=40)))
    reg.pypi[("openjd-model", "0.15.1")] = T - timedelta(
        minutes=2
    )  # published+15m is in an older window
    train = make(hub, reg)
    train.run()
    assert events(train) == [("new_model_on_pypi", MODEL)]


def test_new_model_is_not_posted_while_pypi_lacks_it() -> None:
    hub = Hub()
    hub.repo(MODEL)["releases"].append(release("0.15.1", T - timedelta(minutes=20)))

    class NoPypi(Reg):
        def pypi_upload(self, package: str, version: str) -> datetime | None:
            return None if version == "0.15.1" else T - timedelta(days=9)

    train = make(hub, NoPypi())
    train.run()
    assert ("new_model_on_pypi", MODEL) not in events(train)


def test_release_pr_and_rs_release_plz_pr_are_posted_when_created_in_the_window() -> None:
    hub = Hub()
    hub.repo(SESSIONS)["pulls"].append(
        pr(5, "bump/0.16.0", SESSIONS, T - timedelta(minutes=3), "chore(release): 0.16.0")
    )
    hub.repo(RS)["pulls"].append(
        pr(6, "release-plz-2026", RS, T - timedelta(minutes=3), "chore: release")
    )
    train = make(hub)
    train.run()
    assert sorted(events(train)) == [("release_pr_opened", RS), ("release_pr_opened", SESSIONS)]
    rs_post = next(b for b in train.sent if b["repo"] == RS)
    assert "close and reopen" in rs_post["reason"]
    sessions_post = next(b for b in train.sent if b["repo"] == SESSIONS)
    assert sessions_post["version"] == "0.16.0"


def _open_train_pr(
    hub: Hub,
    full: str,
    number: int = 7,
    sha: str = "head1",
    created: datetime = T - timedelta(days=1),
) -> dict[str, Any]:
    p = pr(
        number,
        "release-train/bump-0000aaaa",
        full,
        created,
        "feat!: Require openjd-model 0.16",
        sha,
    )
    hub.repo(full)["pulls"].append(p)
    return p


def test_bump_ci_failed_is_posted_for_a_first_attempt_failure_only() -> None:
    hub = Hub()
    _open_train_pr(hub, SESSIONS)
    hub.repo(SESSIONS)["ci"] = [
        run(
            31,
            T - timedelta(minutes=6),
            name="Code Quality",
            conclusion="failure",
            head_sha="head1",
        )
    ]
    hub.repo(SESSIONS)["jobs"][31] = [{"conclusion": "failure", "steps": [{"name": "Run Linting"}]}]
    train = make(hub)
    train.run()
    assert events(train) == [("bump_ci_failed", SESSIONS)]
    assert train.sent[0]["action"] == "fix openjd-sessions-for-python 7"


def test_bump_ci_failed_is_not_reposted_for_a_rerun_or_a_runner_only_failure() -> None:
    hub = Hub()
    _open_train_pr(hub, SESSIONS)
    hub.repo(SESSIONS)["ci"] = [
        run(
            31,
            T - timedelta(minutes=6),
            name="Code Quality",
            conclusion="failure",
            head_sha="head1",
            attempt=2,
        ),
        run(
            32,
            T - timedelta(minutes=6),
            name="Code Quality",
            conclusion="failure",
            head_sha="head1",
        ),
    ]
    hub.repo(SESSIONS)["jobs"][32] = [
        {"conclusion": "failure", "steps": []},
        {"conclusion": "cancelled"},
    ]
    train = make(hub)
    train.run()
    assert events(train) == []


def test_a_failed_release_workflow_posts_workflow_error() -> None:
    hub = Hub()
    hub.repo(CLI)["runs"][rt.PUBLISH_WORKFLOW] = [
        run(41, T - timedelta(minutes=8), conclusion="failure", name="Release: Publish")
    ]
    train = make(hub)
    train.run()
    assert events(train) == [("workflow_error", CLI)]


# -- edge -------------------------------------------------------------------------------------------------------


def _model_0_16(hub: Hub, published: datetime = T - timedelta(days=2)) -> None:
    hub.repo(MODEL)["releases"].append(release("0.16.0", published))


def test_edge_opens_a_fresh_branch_from_the_base_head_with_only_the_pin_file() -> None:
    hub = Hub()
    _model_0_16(hub)
    tgt = {"openjd-model": ">= 0.16,< 0.17"}
    hub.repo(SESSIONS)["refs"][rt.branch_name(tgt)] = "leftover"  # a partial step of an earlier run
    train = make(hub)
    train.run()
    ref_deletes = [p for m, p, _ in hub.writes if m == "DELETE" and SESSIONS in p]
    assert ref_deletes == [f"/repos/{SESSIONS}/git/refs/heads/{rt.branch_name(tgt)}"]
    trees = [b for m, p, b in hub.writes if p == f"/repos/{SESSIONS}/git/trees"]
    assert [e["path"] for e in trees[0]["tree"]] == ["pyproject.toml"]
    assert '"openjd-model >= 0.16,< 0.17"' in trees[0]["tree"][0]["content"]
    commit = [b for m, p, b in hub.writes if p == f"/repos/{SESSIONS}/git/commits"][0]
    assert commit["parents"] == ["base1"]
    assert commit["message"].endswith(f"Signed-off-by: {BOT} <7+{BOT}@users.noreply.github.com>")
    pulls = [b for m, p, b in hub.writes if p == f"/repos/{SESSIONS}/pulls"]
    assert pulls == [
        {
            "title": "feat!: Require openjd-model 0.16",
            "head": rt.branch_name(tgt),
            "base": "mainline",
            "body": pulls[0]["body"],
        }
    ]


def test_edge_waits_for_the_parent_on_pypi_upstream() -> None:
    hub = Hub()
    _model_0_16(hub)

    class Late(Reg):
        def pypi_upload(self, package: str, version: str) -> datetime | None:
            return None if version == "0.16.0" else T - timedelta(days=9)

    train = make(hub, Late())
    train.run()
    assert hub.wrote("POST", "/pulls") == []
    assert any("sessions: waiting for model on PyPI" in line for line in train.log)


def test_edge_does_not_reopen_a_pr_a_human_closed() -> None:
    hub = Hub()
    _model_0_16(hub)
    branch = rt.branch_name({"openjd-model": ">= 0.16,< 0.17"})
    hub.repo(SESSIONS)["pulls"].append(
        pr(8, branch, SESSIONS, T - timedelta(days=1), state="closed")
    )
    train = make(hub)
    train.run()
    assert hub.wrote("POST", f"{SESSIONS}/pulls") == []


def test_edge_closes_an_untouched_pr_once_the_pins_are_current() -> None:
    hub = Hub()
    _open_train_pr(hub, SESSIONS)
    train = make(hub)
    train.run()
    assert hub.wrote("PATCH", f"{SESSIONS}/pulls/7") == [{"state": "closed"}]
    assert any(
        p.endswith("/git/refs/heads/release-train/bump-0000aaaa")
        for m, p, _ in hub.writes
        if m == "DELETE"
    )


def test_edge_leaves_a_human_touched_pr_open() -> None:
    hub = Hub()
    _open_train_pr(hub, SESSIONS)
    hub.repo(SESSIONS)["commits"][7] = [
        {"author": {"login": BOT}},
        {"author": {"login": "a-person"}},
    ]
    train = make(hub)
    train.run()
    assert hub.writes == []


def test_edge_supersedes_an_untouched_pr_with_older_pins() -> None:
    hub = Hub()
    hub.repo(MODEL)["releases"].append(release("0.17.0", T - timedelta(days=2)))
    _open_train_pr(hub, SESSIONS, sha="old")
    hub.repo(SESSIONS)["files"][("old", "pyproject.toml")] = SESSIONS_PY.replace(
        "0.15,< 0.16", "0.16,< 0.17"
    )
    train = make(hub)
    train.run()
    new = hub.wrote("POST", f"{SESSIONS}/pulls")
    assert len(new) == 1 and new[0]["title"] == "feat!: Require openjd-model 0.17"
    assert hub.wrote("PATCH", f"{SESSIONS}/pulls/7") == [{"state": "closed"}]
    assert "superseded by #" in hub.wrote("POST", f"{SESSIONS}/issues/7/comments")[0]["body"]


def test_edge_supersedes_every_untouched_open_train_pr_and_keeps_a_touched_one() -> None:
    hub = Hub()
    hub.repo(MODEL)["releases"].append(release("0.17.0", T - timedelta(days=2)))
    for number in (5, 6, 7):
        p = _open_train_pr(hub, SESSIONS, number=number, sha="old")
        p["head"]["ref"] = f"release-train/bump-0000000{number}"
    hub.repo(SESSIONS)["files"][("old", "pyproject.toml")] = SESSIONS_PY
    hub.repo(SESSIONS)["commits"][6] = [{"author": {"login": "a-person"}}]
    train = make(hub)
    train.run()
    assert len(hub.wrote("POST", f"{SESSIONS}/pulls")) == 1
    closed = [p for m, p, b in hub.writes if m == "PATCH" and b == {"state": "closed"}]
    assert sorted(closed) == [f"/repos/{SESSIONS}/pulls/5", f"/repos/{SESSIONS}/pulls/7"]


def test_edge_posts_stale_once_for_a_human_touched_pr_when_a_parent_releases() -> None:
    hub = Hub()
    hub.repo(MODEL)["releases"].append(release("0.17.0", T - timedelta(minutes=4)))
    _open_train_pr(hub, SESSIONS, sha="old")
    hub.repo(SESSIONS)["files"][("old", "pyproject.toml")] = SESSIONS_PY.replace(
        "0.15,< 0.16", "0.16,< 0.17"
    )
    hub.repo(SESSIONS)["commits"][7] = [{"author": {"login": "a-person"}}]
    train = make(hub)
    train.run()
    stale = [b for b in train.sent if b["event"] == "bump_ci_failed"]
    assert [(b["status"], b["action"]) for b in stale] == [
        ("stale", "fix openjd-sessions-for-python 7")
    ]
    assert hub.wrote("POST", f"{SESSIONS}/pulls") == []


def test_wa_targets_copy_the_model_range_from_the_sessions_tag() -> None:
    hub = Hub()
    hub.repo(SESSIONS)["releases"].append(release("0.16.1", T - timedelta(days=2)))
    hub.repo(SESSIONS)["files"][("0.16.1", "pyproject.toml")] = SESSIONS_PY.replace(
        "0.15,< 0.16", "0.16,< 0.17"
    )
    train = make(hub)
    train.run()
    pulls = hub.wrote("POST", f"{WA}/pulls")
    assert [p["title"] for p in pulls] == [
        "chore(deps): bump openjd-sessions to 0.16.1 and openjd-model to 0.16"
    ]
    assert "comment above the openjd-sessions pin is not updated" in pulls[0]["body"]
    tree = hub.wrote("POST", f"{WA}/git/trees")[0]["tree"][0]["content"]
    assert '"openjd-sessions == 0.16.1"' in tree and '"openjd-model >= 0.16,< 0.17"' in tree
    assert "# 0.15.0 requires openjd-model 0.15." in tree


def test_cli_waits_until_both_parents_settle_then_gets_one_pr() -> None:
    hub = Hub()
    hub.repo(SESSIONS)["releases"].append(release("0.15.4", T - timedelta(days=2)))
    _model_0_16(hub)  # sessions now has a pending edge of its own: settling
    train = make(hub)
    train.run()
    assert hub.wrote("POST", f"{CLI}/pulls") == []
    assert any(line.startswith("cli: waiting for sessions") for line in train.log)


def test_model_edge_bumps_the_crates_with_the_lock_and_license_files() -> None:
    hub, reg = Hub(), Reg()
    reg.crates["openjd-expr"] = "0.18.2"
    train = make(hub, reg)
    train.run()
    pulls = hub.wrote("POST", f"{MODEL}/pulls")
    assert [p["title"] for p in pulls] == [
        "chore(deps): bump openjd-rs crates (openjd-expr 0.18.2)"
    ]
    paths = [e["path"] for e in hub.wrote("POST", f"{MODEL}/git/trees")[0]["tree"]]
    assert paths == sorted(rt.RUST_FILES)


# -- settling, merged bump PRs, kickoff --------------------------------------------------------------------------------------


def _merged_model_pr(hub: Hub, merged: datetime = T - timedelta(hours=2)) -> None:
    hub.repo(MODEL)["pulls"].append(
        pr(
            9,
            "release-train/bump-1111bbbb",
            MODEL,
            merged - timedelta(hours=1),
            merged=merged,
            state="closed",
        )
    )


def test_a_merged_bump_pr_dispatches_release_bump_once_and_children_wait() -> None:
    hub = Hub()
    _merged_model_pr(hub)
    _model_0_16(hub, T - timedelta(days=3))  # older than the merge: not its release
    sleeps: list[float] = []
    train = make(hub, sleeps=sleeps)
    train.run()
    assert hub.wrote("POST", f"{MODEL}/actions/workflows/release_bump.yml/dispatches") == [
        {"ref": "mainline"}
    ]
    assert hub.wrote("POST", f"{SESSIONS}/pulls") == []


def test_a_merged_bump_pr_behind_many_newer_closed_prs_is_still_found() -> None:
    hub = Hub()
    _merged_model_pr(hub)
    for n in range(300, 460):  # dependabot churn updated after the merge
        p = pr(n, f"dependabot/{n}", MODEL, T - timedelta(hours=1), state="closed")
        p["updated_at"] = iso(T - timedelta(minutes=30))
        hub.repo(MODEL)["pulls"].append(p)
    train = make(hub)
    train.run()
    assert hub.wrote("POST", f"{MODEL}/actions/workflows/release_bump.yml/dispatches") == [
        {"ref": "mainline"}
    ]


def test_a_merged_unreleased_bump_pr_behind_many_closed_prs_holds_the_children() -> None:
    hub = Hub()
    _merged_model_pr(hub)
    _model_0_16(hub, T - timedelta(days=3))  # older than the merge: not its release
    for n in range(300, 460):  # dependabot churn updated after the merge
        p = pr(n, f"dependabot/{n}", MODEL, T - timedelta(hours=1), state="closed")
        p["updated_at"] = iso(T - timedelta(minutes=30))
        hub.repo(MODEL)["pulls"].append(p)
    train = make(hub)
    train.run()
    assert hub.wrote("POST", f"{SESSIONS}/pulls") == []
    assert any(line.startswith("sessions: waiting for model") for line in train.log)


def test_opening_a_bump_pr_reads_the_user_once() -> None:
    hub = Hub()
    _model_0_16(hub)
    make(hub).run()
    assert len(hub.wrote("POST", f"{SESSIONS}/pulls")) == 1 and hub.user_reads == 1


def test_http_follows_a_redirect_without_the_token_on_another_host() -> None:
    seen: list[tuple[str, str | None]] = []

    class Body(io.BytesIO):
        def __enter__(self) -> Body:
            return self

        def __exit__(self, *a: object) -> None:
            return None

    def opener(req: Any, timeout: float) -> Any:
        seen.append((req.full_url, req.get_header("Authorization")))
        if "api.github.com" in req.full_url:
            raise urllib.error.HTTPError(
                req.full_url, 302, "Found", {"Location": "https://blob.example/log?sig=x"}, None  # type: ignore[arg-type]
            )
        return Body(b"the log")

    gh = rt.github("secret", opener=opener)
    assert gh("GET", "/repos/o/r/actions/jobs/1/logs") == "the log"
    assert seen == [
        ("https://api.github.com/repos/o/r/actions/jobs/1/logs", "Bearer secret"),
        ("https://blob.example/log?sig=x", None),
    ]


def test_no_second_dispatch_when_a_bump_ran_after_the_merge() -> None:
    hub = Hub()
    _merged_model_pr(hub)
    hub.repo(MODEL)["runs"][rt.BUMP_WORKFLOW] = [
        run(51, T - timedelta(hours=1), status="in_progress")
    ]
    train = make(hub)
    train.run()
    assert hub.wrote("POST", "/dispatches") == []


NO_RELEASE_LOG: str = (
    "2026-12-16T01:21:33.1397638Z            INFO     No release will be made     algorithm.py:392\n"
    "2026-12-16T01:21:33.1418214Z No release will be made, 0.15.0 has already been released!\n"
    "2026-12-16T01:21:33.2056740Z ##[error]Process completed with exit code 2.\n"
)


def _failed_bump(
    hub: Hub,
    conclusion: str = "failure",
    step: str = "NextSemver",
    log: str | None = NO_RELEASE_LOG,
) -> None:
    """model's Release: Bump after the merged bump PR, finished in this run's window (run ids from 1000 are
    the repository's own, not the train's)."""
    hub.repo(MODEL)["runs"][rt.BUMP_WORKFLOW] = [
        run(5100, T - timedelta(minutes=6), conclusion=conclusion)
    ]
    steps: list[dict[str, Any]] = [
        {"name": "Set up job", "conclusion": "success"},
        {"name": step, "conclusion": "failure"},
    ]
    hub.repo(MODEL)["jobs"][5100] = [{"id": 510, "conclusion": "failure", "steps": steps}]
    if log is not None:
        hub.repo(MODEL)["logs"][510] = log


@pytest.mark.parametrize("step", ["NextSemver"])
def test_a_bump_that_released_nothing_settles_the_parent_and_is_not_an_error(step: str) -> None:
    hub = Hub()
    _merged_model_pr(hub)
    _failed_bump(hub, step=step)
    _model_0_16(hub)
    train = make(hub)
    train.run()
    assert [p["title"] for p in hub.wrote("POST", f"{SESSIONS}/pulls")] == [
        "feat!: Require openjd-model 0.16"
    ]
    assert ("workflow_error", MODEL) not in events(train)


@pytest.mark.parametrize(
    "conclusion, step, log",
    [
        pytest.param("failure", "NextSemver", "error: push rejected\n", id="other-error"),
        pytest.param("failure", "PushPR", NO_RELEASE_LOG, id="other-step"),
        pytest.param("failure", "NextSemver", None, id="log-unreadable"),
        pytest.param("cancelled", "NextSemver", NO_RELEASE_LOG, id="cancelled"),
    ],
)
def test_a_bump_that_failed_otherwise_holds_the_children_and_posts_once(
    conclusion: str, step: str, log: str | None
) -> None:
    hub = Hub()
    _merged_model_pr(hub)
    _failed_bump(hub, conclusion, step, log)
    _model_0_16(hub)
    train = make(hub)
    train.run()
    assert hub.wrote("POST", f"{SESSIONS}/pulls") == []
    assert any("sessions: waiting for model" in line for line in train.log)
    assert events(train).count(("workflow_error", MODEL)) == 1


def test_a_release_after_the_merge_settles_the_parent() -> None:
    hub = Hub()
    _merged_model_pr(hub)
    hub.repo(MODEL)["releases"].append(release("0.16.0", T - timedelta(hours=1)))
    hub.repo(MODEL)["compare"][("m9", "0.16.0")] = "ahead"
    train = make(hub)
    train.run()
    assert hub.wrote("POST", "/dispatches") == []
    assert len(hub.wrote("POST", f"{SESSIONS}/pulls")) == 1


def test_kickoff_dispatches_a_releasable_repo_and_waits_for_its_run() -> None:
    hub = Hub()
    hub.run_appears_after = 2
    sleeps: list[float] = []
    train = make(hub, kickoff=True, check=lambda r: r.key == "sessions", sleeps=sleeps)
    train.run()
    assert [p for m, p, _ in hub.writes] == [
        f"/repos/{SESSIONS}/actions/workflows/release_bump.yml/dispatches"
    ]
    assert sleeps == [5.0, 5.0]
    assert any(
        line.startswith("cli:") and line.endswith("kickoff held (sessions)") for line in train.log
    )


def test_wait_for_run_gives_up_after_60_seconds() -> None:
    hub = Hub()
    hub.run_appears_after = None
    sleeps: list[float] = []
    train = make(hub, kickoff=True, check=lambda r: r.key == "wa", sleeps=sleeps)
    train.run()
    assert sum(sleeps) == 60.0 and len(hub.wrote("POST", "/dispatches")) == 1


def test_kickoff_is_held_while_the_repos_own_bump_pr_is_open() -> None:
    hub = Hub()
    _open_train_pr(hub, MODEL)
    hub.repo(MODEL)["commits"][7] = [{"author": {"login": "a-person"}}]  # kept open
    checked: list[str] = []
    train = make(hub, kickoff=True, check=recorder(checked, True))
    train.run()
    assert hub.wrote("POST", "/dispatches") == []
    assert any(
        line.startswith("model:") and line.endswith("kickoff held (own bump pending)")
        for line in train.log
    )
    assert checked == []  # sessions, cli and WA are held by model


def test_kickoff_is_held_while_the_repos_own_targets_are_pending() -> None:
    hub, reg = Hub(), Reg()
    reg.crates["openjd-model"] = "0.18.1"

    train = make(hub, reg, kickoff=True, check=lambda r: True, dry=True)
    train.run()
    assert any(
        line.startswith("model:") and "kickoff held (own bump pending)" in line
        for line in train.log
    )
    assert not any("would dispatch" in line for line in train.log)


def test_kickoff_is_discharged_by_a_bump_run_since_the_epoch() -> None:
    hub = Hub()
    hub.repo(WA)["runs"][rt.BUMP_WORKFLOW] = [run(61, T)]  # created at the epoch (this kickoff run)
    checked: list[str] = []
    train = make(hub, kickoff=True, check=recorder(checked, False))
    train.run()
    assert "wa" not in checked and {"model", "sessions", "cli"} <= set(checked)


def test_kickoff_expires_a_day_after_the_epoch() -> None:
    hub = Hub()
    checked: list[str] = []
    train = make(hub, check=recorder(checked, True))
    train.run()
    assert checked == [] and hub.writes == []


def test_kickoff_idle_is_posted_once_when_nothing_is_releasable() -> None:
    hub = Hub()
    train = make(hub, kickoff=True, check=lambda r: False)
    train.run()
    assert events(train) == [("kickoff_idle", OWN)]


def test_rs_release_plz_pr_is_reminded_at_the_epoch() -> None:
    hub = Hub()
    hub.repo(RS)["pulls"].append(
        pr(6, "release-plz-2026", RS, T - timedelta(days=3), "chore: release")
    )
    train = make(hub, kickoff=True)
    train.run()
    assert ("release_pr_opened", RS) in events(train)


# -- errors, dry run, Slack ---------------------------------------------------------------------------------------


def test_a_repo_error_is_annotated_other_repos_progress_and_slack_hears_once(
    capsys: pytest.CaptureFixture[str],
) -> None:
    hub, reg = Hub(), Reg()
    reg.crates["openjd-expr"] = "0.18.2"
    hub.fail[rf"{WA}/contents"] = 401
    train = make(hub, reg)
    assert train.run() == 0
    assert (
        f"::warning title=release-train-error::wa: ApiError: GET /repos/{WA}"
        in capsys.readouterr().out
    )
    assert len(hub.wrote("POST", f"{MODEL}/pulls")) == 1
    assert events(train) == [("workflow_error", WA)]


def test_a_repo_already_failing_in_the_previous_run_is_not_reposted() -> None:
    hub = Hub()
    hub.fail[rf"{WA}/contents"] = 401
    hub.annotations[99] = [{"title": "release-train-error", "message": "wa: ApiError: old"}]
    train = make(hub)
    assert train.run() == 0
    assert events(train) == []


def test_a_repo_whose_every_read_fails_is_annotated_and_the_others_progress(
    capsys: pytest.CaptureFixture[str],
) -> None:
    hub, reg = Hub(), Reg()
    reg.crates["openjd-expr"] = "0.18.2"
    hub.repo(SESSIONS)["releases"].append(release("0.15.1", T - timedelta(minutes=5)))
    hub.repo(SESSIONS)["files"][("0.15.1", "pyproject.toml")] = SESSIONS_PY
    hub.fail[rf"^/repos/{CLI}/"] = 401  # an expired token for one repository
    train = make(hub, reg)
    assert train.run() == 0
    assert (
        "::warning title=release-train-error::cli: events owed since 2026-12-16T02:57:00Z; ApiError: GET /repos/"
        in capsys.readouterr().out
    )
    assert len(hub.wrote("POST", f"{MODEL}/pulls")) == 1
    assert events(train) == [("released", SESSIONS), ("workflow_error", CLI)]
    hub.annotations[99] = [{"title": "release-train-error", "message": "cli: ApiError: old"}]
    hub.writes.clear()
    again = make(hub, reg)
    assert again.run() == 0
    assert ("workflow_error", CLI) not in events(again)


def test_a_repo_whose_reads_fail_owes_its_events_from_the_window_start(
    capsys: pytest.CaptureFixture[str],
) -> None:
    hub = Hub()
    hub.fail[rf"^/repos/{WA}/"] = 401
    assert make(hub).run() == 0
    out: str = capsys.readouterr().out
    assert (
        f"::warning title=release-train-error::wa: events owed since {iso(T - timedelta(minutes=10))}; "
        f"ApiError: GET /repos/{WA}" in out
    )


def test_a_repo_still_failing_keeps_the_oldest_owed_start(
    capsys: pytest.CaptureFixture[str],
) -> None:
    hub = Hub()
    hub.fail[rf"^/repos/{WA}/"] = 401
    owed: str = iso(T - timedelta(hours=2))
    hub.annotations[99] = [
        {"title": "release-train-error", "message": f"wa: events owed since {owed}; ApiError: old"}
    ]
    train = make(hub)
    assert train.run() == 0
    assert f"::warning title=release-train-error::wa: events owed since {owed}; " in (
        capsys.readouterr().out
    )
    assert events(train) == []


def test_a_recovered_repo_posts_what_it_missed_while_failing_and_only_that() -> None:
    hub = Hub()
    hub.repo(WA)["releases"].append(release("0.15.1", T - timedelta(minutes=30)))
    hub.repo(CLI)["releases"].append(release("0.14.1", T - timedelta(minutes=30)))
    owed: str = iso(T - timedelta(minutes=40))
    hub.annotations[99] = [
        {"title": "release-train-error", "message": f"wa: events owed since {owed}; ApiError: old"}
    ]
    train = make(hub)
    assert train.run() == 0
    assert events(train) == [("released", WA)]


def test_a_recovered_repo_owes_at_most_one_day() -> None:
    hub = Hub()
    hub.repo(WA)["releases"].append(release("0.15.1", T - timedelta(hours=25)))
    owed: str = iso(T - timedelta(hours=30))
    hub.annotations[99] = [
        {"title": "release-train-error", "message": f"wa: events owed since {owed}; ApiError: old"}
    ]
    train = make(hub)
    assert train.run() == 0
    assert events(train) == []


def test_an_action_error_owes_no_events(capsys: pytest.CaptureFixture[str]) -> None:
    hub, reg = Hub(), Reg()
    reg.crates["openjd-expr"] = "0.18.2"
    hub.fail_writes[rf"{MODEL}/git/refs"] = 403
    assert make(hub, reg).run() == 0
    out: str = capsys.readouterr().out
    assert "::warning title=release-train-error::model: ApiError" in out
    assert "owed" not in out


def test_an_error_reading_the_trains_own_runs_fails_the_run() -> None:
    hub = Hub()
    hub.fail[rf"^/repos/{OWN}/actions/workflows/{rt.SELF_WORKFLOW}/runs"] = 502
    with pytest.raises(rt.ApiError):
        make(hub).run()


def test_a_dry_run_writes_nothing_and_sends_nothing() -> None:
    hub = Hub()
    _model_0_16(hub)
    hub.repo(CLI)["releases"].append(release("0.14.1", T - timedelta(minutes=5)))
    server = SlackServer()
    train = make(hub, dry=True, server=server)
    train.run()
    assert hub.writes == [] and server.urls == []
    assert ("released", CLI) in events(train)
    assert any("dry run, would open release-train/bump-" in line for line in train.log)


STAGING_CONFIG: str = """{
  "owners": {"OpenJobDescription": "someone", "aws-deadline": "someone"},
  "branches": {"openjd-rs": "staging", "openjd-model-for-python": "staging",
               "openjd-sessions-for-python": "staging", "openjd-cli": "staging",
               "deadline-cloud-worker-agent": "staging"},
  "prereleases": true, "pypi": false, "title_prefix": "[staging] "
}"""


def test_a_config_variable_moves_every_repository_and_admits_prereleases() -> None:
    cfg = rt.config(STAGING_CONFIG)
    assert {r.owner for r in cfg.repos.values()} == {"someone"} and {
        r.branch for r in cfg.repos.values()
    } == {"staging"}
    assert cfg.prereleases and not cfg.pypi and cfg.title_prefix == "[staging] "
    up = rt.config("")
    assert up.repos["rs"].branch == "main" and up.repos["wa"].owner == "aws-deadline"
    assert {r.full for r in up.repos.values()} == {MODEL, SESSIONS, CLI, WA, RS}
    assert not up.prereleases and up.pypi and up.title_prefix == ""


def test_slack_sends_action_events_to_the_action_webhook_and_retries_a_4xx_on_the_default(
    capsys: pytest.CaptureFixture[str],
) -> None:
    server = SlackServer({ACTION_HOOK: 400})
    train = make(Hub(), server=server)
    train.post("bump_ci_failed", SESSIONS, "x", "", "", "", "", "fix openjd-sessions-for-python 7")
    train.post("released", SESSIONS, "y")
    assert server.urls == [ACTION_HOOK, DEFAULT_HOOK, DEFAULT_HOOK]
    out: str = capsys.readouterr().out
    assert "secret" not in out and "HTTP 400" in out


def test_slack_does_not_repeat_an_action_post_after_a_5xx() -> None:
    server = SlackServer({ACTION_HOOK: 503})
    train = make(Hub(), server=server, cfg=rt.config(STAGING_CONFIG))
    train.post("new_model_on_pypi", MODEL, "z")
    assert server.urls == [ACTION_HOOK]
    assert train.sent[0]["title"].startswith("[staging] \U0001f4e5 ")
    assert set(train.sent[0]) == {
        "event",
        "title",
        "repo",
        "version",
        "status",
        "reason",
        "link",
        "action",
    }


def test_a_disabled_run_skips_the_job_so_it_never_starts_the_next_window() -> None:
    # A disabled run that concluded success would become S, and events seen while the train was disabled would never
    # be posted. With the job gated, the run concludes skipped, which window() does not count.
    workflow: str = (Path(__file__).parents[1] / "workflows" / "release_train.yml").read_text()
    job: str = workflow.split("\n  train:\n", 1)[1].split("\n    steps:", 1)[0]
    assert "    if: vars.RELEASE_TRAIN_ENABLED == 'true' || inputs.dry_run\n" in job + "\n"
    runs = [_own(1, T - timedelta(minutes=30)), _own(2, T - timedelta(minutes=10), "skipped")]
    assert rt.window(runs, 9, T) == (T - timedelta(minutes=30), 1)


def test_a_crash_is_posted_when_the_previous_run_that_ran_succeeded() -> None:
    ok, skipped, failed = (
        _own(3, T - timedelta(minutes=10)),
        _own(4, T - timedelta(minutes=5), "skipped"),
        _own(2, T - timedelta(minutes=20), "failure"),
    )
    dry = _own(5, T - timedelta(minutes=2), "failure", "Release train poll (dry run)")
    assert rt.crash_should_post([dry, skipped, ok, failed], 9) is True
    assert rt.crash_should_post([skipped, failed, ok], 9) is False
    assert rt.crash_should_post([skipped], 9) is True


def test_the_branch_of_a_merged_bump_pr_is_deleted_unless_an_open_pr_uses_it() -> None:
    hub = Hub()
    _merged_model_pr(hub)
    hub.repo(MODEL)["refs"]["release-train/bump-1111bbbb"] = "merged1"
    make(hub).run()
    deletes = [p for m, p, _ in hub.writes if m == "DELETE" and MODEL in p]
    assert deletes == [f"/repos/{MODEL}/git/refs/heads/release-train/bump-1111bbbb"]
    hub = Hub()
    _merged_model_pr(hub)
    hub.repo(MODEL)["refs"]["release-train/bump-1111bbbb"] = "open1"
    hub.repo(MODEL)["pulls"].append(pr(10, "release-train/bump-1111bbbb", MODEL, T))
    hub.repo(MODEL)["commits"][10] = [{"author": {"login": "a-person"}}]  # so edge() keeps #10 open
    make(hub).run()
    assert [p for m, p, _ in hub.writes if m == "DELETE" and MODEL in p] == []


def test_a_new_bump_pr_on_the_branch_name_of_an_earlier_merged_pr_keeps_its_branch() -> None:
    # Pins moved back and forth: the new targets are those of an earlier merged PR, so the new PR reuses its branch
    # name. Deleting the merged PR's branch would close the new PR.
    reg = Reg()
    reg.crates["openjd-expr"] = "0.18.2"
    probe = Hub()
    make(probe, reg).run()
    branch: str = probe.wrote("POST", f"{MODEL}/git/refs")[0]["ref"].removeprefix("refs/heads/")
    hub = Hub()
    merged: datetime = T - timedelta(days=2)
    hub.repo(MODEL)["pulls"].append(
        pr(9, branch, MODEL, merged - timedelta(hours=1), merged=merged, state="closed")
    )
    _model_0_16(hub, T - timedelta(days=1))  # the merged PR's release
    train = make(hub, reg)
    assert train.run() == 0
    assert not [line for line in train.log if "ERROR" in line]
    assert len(hub.wrote("POST", f"{MODEL}/pulls")) == 1
    assert [p for m, p, _ in hub.writes if m == "DELETE" and MODEL in p] == []
    assert branch in hub.repo(MODEL)["refs"]


# -- config, tokens, keepalive ----------------------------------------------------------------------------------


def test_an_unknown_config_key_is_refused() -> None:
    with pytest.raises(ValueError, match="RELEASE_TRAIN_CONFIG takes an object with keys"):
        rt.config('{"owner": "someone"}')


@pytest.mark.parametrize(
    ("text", "message"),
    [
        pytest.param("[]", "must be a JSON object", id="not-an-object"),
        pytest.param('{"owners": ["someone"]}', "owners must be an object", id="owners-list"),
        pytest.param('{"branches": "rt-ci"}', "branches must be an object", id="branches-string"),
        pytest.param(
            '{"owners": {"someone": "x"}}', "owners has unknown key 'someone'", id="owner-key"
        ),
        pytest.param(
            '{"branches": {"openjd": "x"}}', "branches has unknown key 'openjd'", id="branch-key"
        ),
        pytest.param(
            '{"owners": {"aws-deadline": "a/b"}}', "owners.aws-deadline", id="owner-slash"
        ),
        pytest.param('{"owners": {"aws-deadline": ""}}', "owners.aws-deadline", id="owner-empty"),
        pytest.param('{"owners": {"aws-deadline": 7}}', "owners.aws-deadline", id="owner-number"),
        pytest.param(
            '{"branches": {"openjd-cli": "a..b"}}', "branches.openjd-cli", id="branch-dots"
        ),
        pytest.param(
            '{"branches": {"openjd-cli": "a b"}}', "branches.openjd-cli", id="branch-space"
        ),
        pytest.param(
            '{"prereleases": "true"}', "prereleases must be true or false", id="flag-string"
        ),
        pytest.param('{"pypi": 0}', "pypi must be true or false", id="flag-number"),
        pytest.param('{"pypi": null}', "pypi must be true or false", id="flag-null"),
    ],
)
def test_a_malformed_config_is_refused(text: str, message: str) -> None:
    with pytest.raises(ValueError, match=re.escape(message)):
        rt.config(text)


def test_a_config_branch_may_hold_a_slash() -> None:
    cfg = rt.config('{"branches": {"openjd-cli": "release/rt-ci"}}')
    assert cfg.repos["cli"].branch == "release/rt-ci" and cfg.repos["wa"].branch == "mainline"


def test_a_config_title_prefix_must_be_a_string() -> None:
    with pytest.raises(ValueError, match="title_prefix must be a string"):
        rt.config('{"title_prefix": 1}')


def test_a_crash_report_falls_back_to_the_default_config_when_the_variable_is_malformed() -> None:
    assert rt.crash_config('{"owners": {"someone": "x"}}') == rt.config()
    assert rt.crash_config(STAGING_CONFIG) == rt.config(STAGING_CONFIG)


def test_set_python_refuses_a_requirement_it_cannot_place_on_one_line() -> None:
    twice: str = (
        SESSIONS_PY + '\n[project.optional-dependencies]\ntest = ["openjd-model >= 0.15,< 0.16"]\n'
    )
    with pytest.raises(RuntimeError, match="cannot find the one line"):
        rt.set_python(twice, "openjd-model", ">= 0.16,< 0.17")


def test_the_workflow_passes_ci_token_for_both_organizations() -> None:
    workflow: str = (Path(__file__).parents[1] / "workflows" / "release_train.yml").read_text()
    assert "          CI_TOKEN: ${{ secrets.CI_TOKEN }}\n" in workflow
    assert (
        "          CI_TOKEN_AWS_DEADLINE: ${{ secrets.CI_TOKEN_AWS_DEADLINE || secrets.CI_TOKEN }}\n"
        in workflow
    )
    assert "RELEASE_TRAIN_TOKEN" not in workflow
    tokens = {k: r.token_env for k, r in rt.config().repos.items()}
    assert tokens == {
        "rs": "CI_TOKEN",
        "model": "CI_TOKEN",
        "sessions": "CI_TOKEN",
        "cli": "CI_TOKEN",
        "wa": "CI_TOKEN_AWS_DEADLINE",
    }


def _epoch_poll(hub: Hub) -> None:
    """The scheduled poll whose window holds Monday 15:00 UTC (the weekly kickoff)."""
    monday = datetime(2026, 12, 14, 15, 0, tzinfo=UTC)
    hub.own_runs[0]["run_started_at"] = iso(monday + timedelta(minutes=7))
    hub.own_runs[1]["run_started_at"] = iso(monday - timedelta(minutes=3))


def test_the_weekly_kickoff_run_reenables_its_own_workflow_with_ci_token() -> None:
    hub = Hub()
    _epoch_poll(hub)
    make(hub).run()
    assert hub.enabled == [rt.TOKEN]


def test_a_dispatched_kickoff_run_reenables_its_own_workflow_too() -> None:
    hub = Hub()
    make(hub, kickoff=True).run()
    assert hub.enabled == [rt.TOKEN]


def test_an_ordinary_poll_does_not_reenable_the_workflow() -> None:
    hub = Hub()
    make(hub).run()
    assert hub.enabled == []


def test_a_token_that_cannot_reenable_the_workflow_warns_and_posts_nothing(
    capsys: pytest.CaptureFixture[str],
) -> None:
    hub = Hub()
    hub.fail_writes[r"/enable$"] = 403
    train = make(hub, kickoff=True)
    assert train.run() == 0
    assert "::warning title=release-train-keepalive::cannot re-enable" in capsys.readouterr().out
    assert events(train) == [("kickoff_idle", OWN)]
