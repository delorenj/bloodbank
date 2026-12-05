#!/usr/bin/env python3
"""Project artifact contract smoketest.

Proves, against the real schema tree, validator, discovery adapters,
sidecar pipeline and vault projector, that bloodbank.project.artifact.created
behaves as docs/event-naming.md (project) says: schema validation of a real
producer-shaped envelope, causation/content-ref/absolute-path invariants,
replay/revision idempotency, hold-not-guess attribution, vault mapping and
date-folder rules. It also proves the I-16 contract for
bloodbank.project.artifact.create (command, reply) and the artifact-service
flavour of bloodbank.project.artifact.published: the fixture-driven
positives and every negative probe in
services/agent-hooks/tests/test_project_artifact_create.py and
test_project_artifact_published.py, and the bb-emit --check derivation in
test_bb_emit_artifact_create.py. This is the same suite as
services/artifact-sidecar/test_sidecar.py plus those modules, exposed as a mise
task so smoketest:schemas can chain it.

Run: python3 ops/smoketest/smoketest-project-artifact-contracts.py
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
TEST = REPO / "services" / "artifact-sidecar" / "test_sidecar.py"
HOOK_TESTS = REPO / "services" / "agent-hooks" / "tests"
HOOK_MODULES = (
    "test_project_artifact_create",
    "test_project_artifact_published",
    "test_project_artifact_delete",
    "test_bb_emit_artifact_create",
)


def load_suite() -> unittest.TestSuite:
    loader = unittest.TestLoader()
    suite = unittest.TestSuite()
    sys.path.insert(0, str(TEST.parent))
    suite.addTests(loader.loadTestsFromName("test_sidecar"))
    # The agent-hooks modules put services/agent-hooks on sys.path themselves and
    # import it as `core`; the sidecar suite is loaded first so its imports win.
    sys.path.insert(0, str(HOOK_TESTS))
    for module in HOOK_MODULES:
        suite.addTests(loader.loadTestsFromName(module))
    return suite


def main() -> int:
    suite = load_suite()
    runner = unittest.TextTestRunner(verbosity=1)
    result = runner.run(suite)
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    raise SystemExit(main())
