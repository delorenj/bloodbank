"""Tests for ops/bmad-loop-verify.sh: every [verify] command runs, on its own stdin, and the gate says so.

Epic 5 landing: ops/bmad-loop-epic.sh ran the commands in `while read c; do (eval "$c"); done < list`, so
each command inherited the list as its stdin. The sidecar suite (through mise) read it, the loop saw EOF
after 8 of 12 commands, and the landing printed verify_rc=0 for a partial gate.

    python3 -m unittest discover -s ops -p 'test_bmad_loop_verify.py'
"""
from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCRIPT = HERE / "bmad-loop-verify.sh"


def policy(commands: list, timeout_min: float | None = None) -> str:
    rows = "".join(f"  {json.dumps(c)},\n" for c in commands)  # a JSON string is a TOML basic string
    extra = f"command_timeout_min = {timeout_min}\n" if timeout_min is not None else ""
    return f"[gates]\nmode = \"per-epic\"\n\n[verify]\ncommands = [\n{rows}]\n{extra}"


class Verify(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        (self.dir / ".bmad-loop").mkdir()

    def run_gate(self, commands, timeout_min=None, stdin=None):
        (self.dir / ".bmad-loop" / "policy.toml").write_text(policy(commands, timeout_min))
        return subprocess.run(["bash", str(SCRIPT), str(self.dir)], capture_output=True, text=True,
                              input=stdin, timeout=60)

    def test_a_command_that_reads_stdin_cannot_swallow_the_rest_of_the_gate(self):
        # The second command drains stdin, as mise did in the epic 5 landing.
        out = self.run_gate(["touch ran-1", "cat > swallowed; touch ran-2", "touch ran-3", "touch ran-4"],
                            stdin="the caller's stdin must never reach a command\n" * 50)
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        for n in range(1, 5):
            self.assertTrue((self.dir / f"ran-{n}").exists(), f"command {n} never ran:\n{out.stdout}")
        self.assertEqual((self.dir / "swallowed").read_text(), "")  # its stdin is /dev/null
        self.assertIn("verify ran 4 of 4", out.stdout)

    def test_the_old_while_read_loop_ran_a_partial_gate(self):
        # The defect this script replaces, kept as a measurement: the same policy, the old loop.
        (self.dir / "cmds").write_text("touch ran-1\ncat > swallowed; touch ran-2\ntouch ran-3\ntouch ran-4\n")
        subprocess.run(["bash", "-c", 'while IFS= read -r c; do (eval "$c"); done < cmds'], cwd=self.dir,
                       check=True, timeout=30)
        self.assertFalse((self.dir / "ran-3").exists())
        self.assertIn("touch ran-4", (self.dir / "swallowed").read_text())

    def test_a_failing_command_fails_the_gate_and_the_rest_still_run(self):
        out = self.run_gate(["true", "exit 3", "touch after"])
        self.assertEqual(out.returncode, 1)
        self.assertTrue((self.dir / "after").exists())
        self.assertIn("verify rc=3 :: exit 3", out.stdout)
        self.assertIn("verify ran 3 of 3 commands, 1 failed", out.stdout)

    def test_each_command_runs_in_the_checkout_and_a_cd_does_not_leak(self):
        (self.dir / "sub").mkdir()
        out = self.run_gate(["cd sub && touch inside", "touch top"])
        self.assertEqual(out.returncode, 0, out.stdout)
        self.assertTrue((self.dir / "sub" / "inside").exists())
        self.assertTrue((self.dir / "top").exists())

    def test_a_command_past_the_policy_timeout_is_killed_and_fails(self):
        out = self.run_gate(["sleep 30", "touch after"], timeout_min=0.02)
        self.assertEqual(out.returncode, 1, out.stdout)
        self.assertIn("verify rc=124 :: sleep 30", out.stdout)
        self.assertTrue((self.dir / "after").exists())

    def test_a_missing_or_empty_policy_is_not_a_green_gate(self):
        out = subprocess.run(["bash", str(SCRIPT), str(self.dir)], capture_output=True, text=True, timeout=30)
        self.assertEqual(out.returncode, 3)
        out = self.run_gate([])
        self.assertEqual(out.returncode, 3)
        self.assertIn("no [verify] commands", out.stdout + out.stderr)

    def test_a_non_string_or_blank_entry_is_a_malformed_policy_not_a_smaller_gate(self):
        # Reviewer repro: ["true", "", "   ", 42, ["false"], "exit 5"] printed "ran 4 of 4, 1 failed": 42 and
        # ["false"] were dropped before M was counted and the blank commands passed as `bash -c ""`.
        for bad in ("", "   ", 42, ["false"]):
            (self.dir / "ran").unlink(missing_ok=True)
            out = self.run_gate(["touch ran", bad])
            self.assertEqual(out.returncode, 3, f"{bad!r}: {out.stdout}")
            self.assertIn("malformed", out.stdout, repr(bad))
            self.assertIn("command #2", out.stdout, repr(bad))
            self.assertFalse((self.dir / "ran").exists(), "a malformed policy must run nothing")

    def test_the_reviewer_repro_reports_every_bad_entry_and_never_a_green_count(self):
        out = self.run_gate(["true", "", "   ", 42, ["false"], "exit 5"])
        self.assertEqual(out.returncode, 3, out.stdout)
        for n in (2, 3, 4, 5):
            self.assertIn(f"command #{n}", out.stdout)
        self.assertNotIn("verify ran", out.stdout)

    def test_a_commands_value_that_is_not_a_list_is_malformed(self):
        (self.dir / ".bmad-loop" / "policy.toml").write_text('[verify]\ncommands = "true"\n')
        out = subprocess.run(["bash", str(SCRIPT), str(self.dir)], capture_output=True, text=True, timeout=30)
        self.assertEqual(out.returncode, 3, out.stdout)
        self.assertIn("malformed", out.stdout)

    def test_the_last_line_of_each_command_is_reported(self):
        out = self.run_gate(["echo first; echo LAST-LINE"])
        self.assertIn(":: LAST-LINE", out.stdout)


class EpicScript(unittest.TestCase):
    def test_the_epic_script_runs_the_gate_by_path_between_the_rebase_and_the_push(self):
        text = (HERE / "bmad-loop-epic.sh").read_text()
        call = '"$DST/ops/bmad-loop-verify.sh" "$DST"'
        self.assertEqual(text.count(call), 1)
        self.assertLess(text.index("git rebase origin/main"), text.index(call))
        self.assertLess(text.index(call), text.index("git push"))
        self.assertNotIn("while IFS= read", text)  # no command may inherit a list on stdin again
        subprocess.run(["bash", "-n", str(HERE / "bmad-loop-epic.sh")], check=True)
        subprocess.run(["bash", "-n", str(SCRIPT)], check=True)


if __name__ == "__main__":
    unittest.main()
