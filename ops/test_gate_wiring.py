"""Gate wiring guard (DW-3, DW-8, DW-19, DW-39, DW-47): every test suite that protects the artifact path
must be reachable from a mise task, the bmad-loop [verify] list and (where the public runner can see it) CI.

These suites each existed and were green but ran only when someone remembered them; the DW items found a
suite wired into no gate at all. This test fails the day one is dropped or a new ops/live test appears that
no discover line would collect.

    python3 -m unittest discover -s ops -p 'test_gate_wiring.py'
"""
from __future__ import annotations

import re
import tomllib
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MISE = tomllib.loads((ROOT / "mise.toml").read_text())
POLICY = tomllib.loads((ROOT / ".bmad-loop" / "policy.toml").read_text())
VERIFY = POLICY["verify"]["commands"]
CI = (ROOT / ".github" / "workflows" / "ci.yml").read_text()


def task_run(name: str) -> str:
    task = MISE["tasks"].get(name)
    assert task is not None, f"mise task {name!r} is missing"
    return task["run"]


class MiseTasks(unittest.TestCase):
    def test_every_ops_live_test_is_collected_by_one_discover_task(self):
        # One discover over the whole tree: a new test_*.py is picked up with no edit (DW-19, DW-47).
        run = task_run("test:live-ops")
        self.assertIn("unittest discover -s ops/live", run)
        self.assertIn("-p 'test_*.py'", run)
        self.assertTrue(list((ROOT / "ops" / "live").glob("test_*.py")), "ops/live has no tests to collect")

    def test_sidecar_broker_suite_has_a_task_that_says_it_needs_docker(self):
        task = MISE["tasks"].get("test:sidecar-broker")
        self.assertIsNotNone(task, "mise task 'test:sidecar-broker' is missing (DW-39)")
        self.assertIn("test_broker.py", task["run"])
        self.assertIn("docker", task["description"].lower())

    def test_validate_agent_hooks_runs_the_sync_coexistence_suite(self):
        self.assertIn("test_sync_coexistence.py", task_run("validate:agent-hooks"))  # DW-3

    def test_the_sync_coexistence_suite_is_hermetic_under_unittest(self):
        # unittest loads no conftest, so the suite itself must isolate the machine's hook-ownership file.
        text = (ROOT / "services/agent-hooks/tests/test_sync_coexistence.py").read_text()
        self.assertIn("BB_HOOK_OWNERSHIP", text)


class LoopVerifyList(unittest.TestCase):
    def test_ops_live_is_one_discover_line_not_per_file_lines(self):
        discover = [c for c in VERIFY if "discover -s ops/live" in c]
        self.assertEqual(len(discover), 1, discover)
        self.assertIn("-p 'test_*.py'", discover[0])

    def test_no_verify_command_hardcodes_a_home_directory_interpreter(self):
        # `/home/<user>/.local/share/mise/installs/python/3.14.4/bin/python3.14` broke on every other
        # machine and on the next patch release (DW-39).
        for command in VERIFY:
            self.assertNotRegex(command, r"/home/\w+/\.local/share/mise/installs", command)

    def test_the_hermes_gateway_suite_runs_in_the_loop_and_has_a_task(self):
        # DW-57: the command staleness guards live in services/hermes-gateway; the gate said nothing about them.
        self.assertTrue(any("services/hermes-gateway" in c and "pytest tests" in c for c in VERIFY), VERIFY)
        self.assertIn("services/hermes-gateway", task_run("test:hermes-gateway"))
        self.assertIn("pytest tests", task_run("test:hermes-gateway"))

    def test_the_broker_suite_and_gate_wiring_guard_run_in_the_loop(self):
        joined = "\n".join(VERIFY)
        self.assertIn("test_broker.py", joined)
        self.assertIn("test_gate_wiring.py", joined)
        # test_sync_coexistence rides the whole-directory agent-hooks pytest (DW-3)
        self.assertTrue(any("services/agent-hooks && python3 -m pytest tests " in c for c in VERIFY))


def ci_job(name: str) -> str:
    """Text of one top-level ci.yml job: from its key to the next 2-space key (or the end of the file)."""
    m = re.search(rf"^  {re.escape(name)}:\n(.*?)(?=^  [\w-]+:\n|\Z)", CI, re.S | re.M)
    assert m is not None, f"ci.yml has no {name} job"
    return m.group(1)


class Ci(unittest.TestCase):
    def test_native_connection_suite_is_in_loop_and_ci(self):
        command = "unittest discover -s ops/diagnostics -p 'test_native_connection.py'"
        self.assertEqual(sum(command in item for item in VERIFY), 1)
        self.assertIn(command, ci_job("ops-gate-tests"))
        self.assertTrue((ROOT / "ops/diagnostics/test_native_connection.py").is_file())

    def test_ci_runs_the_service_suites_on_python_312_or_newer(self):
        # services/artifact-service/pyproject.toml requires >=3.12; the static-checks job pins 3.11 (DW-8).
        self.assertIn("services/artifact-service", CI)
        body = ci_job("artifact-service-tests")
        match = re.search(r'python-version:\s*"?([0-9.]+)"?', body)
        self.assertIsNotNone(match)
        self.assertGreaterEqual(tuple(int(p) for p in match.group(1).split(".")), (3, 12))
        self.assertIn("timeout-minutes: 15", body)
        self.assertIn("pytest tests", body)

    def test_ci_runs_the_hermes_gateway_suite_on_python_312(self):
        body = ci_job("hermes-gateway-tests")
        self.assertIn("services/hermes-gateway", body)
        self.assertIn("pytest tests", body)
        self.assertIn("ubuntu-latest", body)  # public repo: hosted runners are free
        match = re.search(r'python-version:\s*"?([0-9.]+)"?', body)
        self.assertIsNotNone(match)
        # pyproject requires >=3.11,<3.14
        self.assertTrue((3, 11) <= tuple(int(p) for p in match.group(1).split(".")) < (3, 14))

    def test_ci_runs_both_hook_suites_whole_and_on_the_python_the_hub_runs(self):
        # BB-127: the storage-evidence matrix is part of these two; a list of files would miss the next one.
        body = ci_job("hook-tests")
        for service in ("agent-hooks", "hook-hub"):
            self.assertRegex(body, rf"working-directory: services/{service}\n(?: +env:\n +TMPDIR: .*\n)? +run: python -m pytest tests -q")
        # The whole suite, minus one file by name: it needs the private skills repository.
        self.assertEqual(re.findall(r"--ignore=(\S+)|--deselect|(?<=pytest) -k", body), ["tests/test_sync_coexistence.py"])
        for suite in ("agent-hooks/tests/test_puback_bb39.py", "hook-hub/tests/test_bb39_matrix.py",
                      "hook-hub/tests/test_bb39_puback.py"):
            self.assertTrue((ROOT / "services" / suite).is_file(), suite)
        match = re.search(r'python-version:\s*"?([0-9.]+)"?', body)
        self.assertIsNotNone(match)
        self.assertGreaterEqual(tuple(int(p) for p in match.group(1).split(".")), (3, 13))

    def test_ci_runs_the_ops_gate_suites_on_push(self):
        # DW-19 / DW-47: a suite that runs only in a bmad-loop [verify] or by hand guards nothing on a push.
        body = ci_job("ops-gate-tests")
        for needle in ("discover -s ops/live -p 'test_*.py'", "discover -s ops/systemd -p 'test_*.py'",
                       "test_gate_wiring.py"):
            self.assertIn(needle, body)
        self.assertIn("ubuntu-latest", body)  # bloodbank is public: hosted runners are free

    def test_the_ops_gates_task_chains_the_same_suites_into_smoketest_ops(self):
        run = task_run("test:ops-gates")
        for needle in ("test:live-ops", "discover -s ops/systemd", "test:gate-wiring"):
            self.assertIn(needle, run)
        self.assertIn("mise run test:ops-gates", task_run("smoketest:ops"))


if __name__ == "__main__":
    unittest.main()
