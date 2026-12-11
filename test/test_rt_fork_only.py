# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# The fork-testing code of the release train (this branch only: the fork test is the upstream-ready train plus one
# commit), each piece marked with a `FORK-ONLY(<what>)` sentinel comment. This list is the inventory: a new
# fork-only piece adds its sentinel here, and stripping one removes it here.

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
    (".github/scripts/release_train.py", "rehearsal-mode"),  # the rehearsal's own release, for fork testing (never ...
    (".github/scripts/release_train.py", "rehearsal-mode"),  # the rehearsal's own tag and prerelease (its publish job).
    (".github/scripts/release_train.py", "rehearsal-mode"),  # rehearsal exists only on this fork-testing branch ...
    (".github/scripts/release_train.py", "rehearsal-mode"),  # the title of a rehearsal prerelease.
    (".github/scripts/release_train.py", "fork-dispatch-orgs"),  # fork testing only (this rehearsal branch, never ...
    (".github/scripts/release_train.py", "rehearsal-mode"),  # the rehearsal's own tag and prerelease.
    (".github/scripts/release_train.py", "rehearsal-mode"),  # the rehearsal's own tag and prerelease.
    (".github/scripts/release_train.py", "rehearsal-mode"),  # the rehearsal's own tag and prerelease.
    (".github/scripts/release_train.py", "fork-dispatch-orgs"),  # the forks get their upstream's token in rehearsal ...
    (".github/scripts/release_train.py", "rehearsal-mode"),  # the rehearsal's own release PR (live mode releases ...
    (".github/scripts/release_train.py", "rehearsal-mode"),  # the rehearsal's release PR.
    (".github/scripts/release_train.py", "rehearsal-mode"),  # the rehearsal's release PR too.
    (".github/scripts/release_train.py", "rehearsal-mode"),  # a release kind on its bot/release-X.Y.Z branch.
    (".github/scripts/release_train.py", "rehearsal-mode"),  # this section, for fork testing only (never upstream).
    (".github/scripts/release_train.py", "rehearsal-mode"),  # the rehearsal publish (live mode publishes through ...
    (".github/scripts/release_train.py", "fork-dispatch-orgs"),  # the forks in rehearsal mode.
    (".github/scripts/release_train.py", "rehearsal-mode"),  # the rehearsal's build and publish jobs.
    (".github/scripts/rt_bump.py", "rehearsal-mode"),  # in rehearsal mode the newer of PyPI and the parent fork's ...
    (".github/scripts/rt_bump.py", "rehearsal-mode"),  # the forks' rehearsal releases and a wheel asset's ...
    (".github/scripts/rt_bump.py", "rehearsal-mode"),  # a rehearsal target's wheel asset (and the rehearsal source ...
    (".github/scripts/rt_bump.py", "rehearsal-mode"),  # a rehearsal against PyPI.
    (".github/scripts/rt_bump.py", "rehearsal-mode"),  # a rehearsal parent's fork prerelease.
    (".github/scripts/rt_bump.py", "rehearsal-mode"),  # a rehearsal parent's Requires-Dist, from its wheel asset.
    (".github/scripts/rt_plan.py", "rehearsal-mode"),  # the rehearsal release PR's footer.
    (".github/scripts/rt_plan.py", "rehearsal-mode"),  # the rehearsal's own release PR; live mode hands the release ...
    (".github/scripts/rt_plan.py", "rehearsal-mode"),  # the forks' rehearsal releases and their wheels' Requires-Dist.
    (".github/scripts/rt_plan.py", "rehearsal-mode"),  # a rehearsal plans its own release PR on the release check.
    (".github/scripts/rt_plan.py", "rehearsal-mode"),  # the route's release check (the plan job's RT_CHECK).
    (".github/scripts/rt_release.py", "rehearsal-mode"),  # the rehearsal's own release PR (live mode releases ...
    (".github/scripts/rt_release.py", "rehearsal-mode"),  # the rehearsal's release PR.
    (".github/scripts/rt_release.py", "rehearsal-mode"),  # the rehearsal's release PR, from here to the end of the ...
    (".github/scripts/rt_release.py", "rehearsal-mode"),  # the rehearsal release title.
    (".github/scripts/rt_notify.py", "rehearsal-mode"),  # the rehearsal's release PR opened without a PR token.
    (".github/scripts/rt_route.py", "rehearsal-mode"),  # and a rehearsal's `chore(release): X.Y.Z (#N)` that is the ...
    (".github/scripts/rt_route.py", "rehearsal-mode"),  # the subject of the rehearsal's merged release PR.
    (".github/scripts/rt_route.py", "rehearsal-mode"),  # the rehearsal publishes itself. The subject alone is ...
    (".github/scripts/rt_route.py", "rehearsal-mode"),  # a rehearsal publishes itself.
    (".github/scripts/rt_wheels.py", "rehearsal-parents"),  # this whole module.
    (".github/workflows/reusable_python_build.yml", "rehearsal-parents"),  # this input.
    (".github/workflows/reusable_python_build.yml", "rehearsal-parents"),  # these three steps.
    (".github/workflows/ojd_release_train.yml", "rehearsal-mode"),  # this paragraph.
    (".github/workflows/ojd_release_train.yml", "rehearsal-mode"),  # rehearsal too, on this fork-testing branch.
    (".github/workflows/ojd_release_train.yml", "rehearsal-mode"),  # a rehearsal plans its own release PR ...
    (".github/workflows/ojd_release_train.yml", "rehearsal-mode"),  # write waits for check-release on a release PR.
    (".github/workflows/ojd_release_train.yml", "rehearsal-mode"),  # open-pr's status check (write needs check-release).
    (".github/workflows/ojd_release_train.yml", "rehearsal-mode"),  # check-release runs in rehearsal mode too.
    (".github/workflows/ojd_release_train.yml", "rehearsal-mode"),  # the rehearsal's build.
    (".github/workflows/ojd_release_train.yml", "rehearsal-mode"),  # the rehearsal's publish.
    (".github/workflows/ojd_release_train.yml", "rehearsal-mode"),  # after the rehearsal's publish; live mode ...
    (".github/workflows/ojd_release_train.yml", "rehearsal-mode"),  # the plan job's release check.
    (".github/workflows/ojd_release_train.yml", "rehearsal-mode"),  # notify also needs build and publish.
    (".github/workflows/ojd_release_train.yml", "rehearsal-mode"),  # the rehearsal's own release PR is posted.
    (".github/workflows/ojd_release_train.yml", "rehearsal-mode"),  # released once the rehearsal's publish succeeded.
    (".github/workflows/ojd_release_train.yml", "fork-dispatch-orgs"),  # the seant-aws forks are dispatched in ...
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
