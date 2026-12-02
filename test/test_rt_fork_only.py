# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# The fork-testing code of the release train, each piece marked with a `FORK-ONLY(<what>)` sentinel comment so the
# upstream go-live can strip it by searching for the marker. This list is the inventory: a new fork-only piece adds
# its sentinel here, and stripping one removes it here.

from __future__ import annotations

import re
from collections import Counter
from pathlib import Path
from unittest import TestCase, main as unittest_main

import rt_helpers  # noqa: F401 - puts .github/scripts on sys.path

import release_train as rt

ROOT: Path = Path(__file__).parents[1]
SENTINEL = re.compile(r"#\s*FORK-ONLY\(([a-z-]+)\):")

# (file, what) for every sentinel, as many times as the file carries it.
EXPECTED: list[tuple[str, str]] = [
    (".github/scripts/release_train.py", "rehearsal-mode"),  # MODES
    (".github/scripts/release_train.py", "rehearsal-mode"),  # REHEARSAL_SUFFIX
    (".github/scripts/release_train.py", "rehearsal-mode"),  # validate: create_tag_and_prerelease
    (".github/scripts/release_train.py", "rehearsal-mode"),  # run_publish
    (".github/scripts/release_train.py", "fork-dispatch-orgs"),  # FORK_DISPATCH_ORGS
    (".github/scripts/release_train.py", "fork-dispatch-orgs"),  # dispatch_org
    (".github/scripts/release_train.py", "fork-dispatch-orgs"),  # parse_dispatch_doc
    (".github/scripts/release_train.py", "rehearsal-dispatch-targets"),  # rehearsal_dispatch_targets
    (".github/scripts/release_train.py", "rehearsal-dispatch-targets"),  # run: its call
    (".github/scripts/rt_route.py", "rehearsal-mode"),  # the rehearsal publish route
    (".github/scripts/rt_bump.py", "rehearsal-mode"),  # the rehearsal parent source
    (".github/scripts/rt_plan.py", "rehearsal-mode"),  # the rehearsal release PR footer
    (".github/scripts/rt_release.py", "rehearsal-mode"),  # the rehearsal release title
    (".github/scripts/rt_wheels.py", "rehearsal-parents"),  # the whole module
    (".github/workflows/reusable_python_build.yml", "rehearsal-parents"),  # the rehearsal_parents input
    (".github/workflows/reusable_python_build.yml", "rehearsal-parents"),  # its steps
    (".github/workflows/reusable_release_train_gh.yml", "rehearsal-mode"),  # the header's fork-testing note
    (".github/workflows/reusable_release_train_gh.yml", "rehearsal-mode"),  # plan: the rehearsal release route
    (".github/workflows/reusable_release_train_gh.yml", "rehearsal-mode"),  # the build job
    (".github/workflows/reusable_release_train_gh.yml", "rehearsal-mode"),  # the publish job
    (".github/workflows/reusable_release_train_gh.yml", "pr-token-dispatch-pat"),  # pr_token: the fork's dispatch PAT
    (".github/workflows/reusable_release_train_gh.yml", "fork-dispatch-orgs"),  # dispatch: RT_MODE
    (".github/workflows/reusable_release_train.yml", "rehearsal-dispatch-targets"),  # RT_REHEARSAL_DISPATCH_TARGETS
    (".github/workflows/reusable_release_train.yml", "fork-dispatch-orgs"),  # dispatch: RT_MODE
]


def found() -> Counter[tuple[str, str]]:
    got: Counter[tuple[str, str]] = Counter()
    for path in sorted((ROOT / ".github").rglob("*")):
        if path.suffix not in (".py", ".yml", ".yaml") or "__pycache__" in path.parts:
            continue
        for line in path.read_text(encoding="utf-8").splitlines():
            if "FORK-ONLY" in line:
                match = SENTINEL.search(line)
                got[(path.relative_to(ROOT).as_posix(), match.group(1) if match else f"malformed: {line.strip()}")] += 1
    return got


class TestForkOnlySentinels(TestCase):
    def test_every_fork_only_piece_carries_its_sentinel_and_no_other_does(self) -> None:
        self.assertEqual(found(), Counter(EXPECTED))

    def test_the_fork_dispatch_targets_are_rehearsal_only(self) -> None:
        for repo, org in rt.FORK_DISPATCH_ORGS.items():
            with self.subTest(repo=repo):
                self.assertEqual(rt.dispatch_org(repo, "rehearsal"), org)
                self.assertEqual(rt.dispatch_org(repo, "live"), repo.split("/", 1)[0])
                self.assertNotIn(rt.dispatch_org(repo, "live"), rt.DISPATCH_TOKEN_ENV)


if __name__ == "__main__":
    unittest_main()
