# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# Fork testing only: the Python build's rehearsal_parents input (reusable_python_build.yml), which installs the
# release train's rehearsal parents from their fork prerelease assets.

from __future__ import annotations

from unittest import TestCase, main as unittest_main

# The workflow reader of the gateway path's tests; imported first so both test modules share one release_train.
from test_release_train import Workflow, _expression, _scalar

from rt_helpers import WORKFLOWS


class TestRehearsalWheelSource(TestCase):
    """The Python build installs rehearsal parents from their release assets, only when asked."""

    BUILD = Workflow((WORKFLOWS / "reusable_python_build.yml").read_text())

    def test_the_rehearsal_steps_run_only_with_rehearsal_parents_and_before_the_build(self) -> None:
        names = [_scalar(s["name"]) if "name" in s else "" for s in self.BUILD.steps("Python")]
        start = names.index("Check the rehearsal wheel script's source")
        self.assertEqual(names[start:start + 3], ["Check the rehearsal wheel script's source",
                                                  "Check out the rehearsal wheel script",
                                                  "Use the rehearsal parents' release assets"])
        self.assertLess(start, names.index("Run Linting"))
        for step in self.BUILD.steps("Python")[start:start + 3]:
            self.assertEqual(_expression(_scalar(step["if"])), "inputs.rehearsal_parents != ''")
        run = _scalar(self.BUILD.steps("Python")[start + 2]["run"])
        self.assertIn("rm -rf rt-workflow-tooling", run)
        self.assertEqual(_scalar(self.BUILD.inputs()["rehearsal_parents"]["default"]), "")



if __name__ == "__main__":
    unittest_main()
