"""Adapters as programs: what they are given, what counts as an answer, and what never comes back."""
import json
import os
from pathlib import Path
import resource
import subprocess
import sys
import tempfile
import time
import unittest

import ownership
import program
import testkit

# Notes what it was given, then does what its settings say.
ADAPTER = """
import json, os, sys, time
line, secret = sys.stdin.buffer.readline(), sys.stdin.buffer.read()
call = json.loads(line)
with open(call["settings"]["seen"], "a") as out:
    out.write(json.dumps({"argv": sys.argv[1:], "call": call, "secret": secret.decode()}) + "\\n")
print("quotes", secret)
print("quotes", secret, file=sys.stderr)
if call["settings"].get("child"):
    os.fork()
if call["settings"].get("hang"):
    open(call["settings"]["seen"] + ".pid", "a").write(f"{os.getpid()}\\n")
    time.sleep(60)
os._exit(call["settings"]["code"])
"""


class Program(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir = Path(temp.name)
        self.owner = ownership.OwnerLock(self.dir, "consumer")
        self.addCleanup(self.owner.release)
        (self.dir / "adapter.py").write_text(ADAPTER)

    def operation(self, code=0, seconds=20, argv=None, **settings):
        self.settings = {"seen": str(self.dir / "seen"), "code": code, **settings}
        found, = program.operations(argv or [sys.executable, str(self.dir / "adapter.py"), "first"], self.owner.spawn, self.settings, {"wireless_pair": "schema"}, seconds)
        self.assertEqual((found.name, found.schema_id), ("wireless_pair", "schema"))
        return found

    def seen(self):
        return [json.loads(line) for line in (self.dir / "seen").read_text().splitlines()]

    def test_it_gets_the_question_and_only_perform_gets_the_secret(self):
        operation = self.operation()
        self.assertIs(operation.authorize("caller", testkit.SCOPE), True)
        self.assertIsNone(operation.perform(testkit.SCOPE, bytearray(testkit.SECRET)))
        call = {"operation": "wireless_pair", "scope": testkit.SCOPE, "settings": self.settings}
        self.assertEqual([(each["argv"], each["call"], each["secret"]) for each in self.seen()], [
            (["first", "authorize"], {**call, "caller": "caller"}, ""),
            (["first", "perform"], call, testkit.SECRET.decode())])

    def test_a_secret_may_be_any_bytes(self):
        secret = bytearray(b"\n\r\n{}\n")
        self.operation().perform(testkit.SCOPE, secret)
        self.assertEqual(self.seen()[0]["secret"].encode(), secret)

    def test_only_the_exit_code_counts(self):
        self.assertIs(self.operation(1).authorize("caller", testkit.SCOPE), False)
        for step, codes in {"authorize": (2, 127), "perform": (1, 2)}.items():
            for code in codes:
                operation = self.operation(code)
                with self.subTest(step=step, code=code), self.assertLogs("bloodbank.ephemeral") as logs, self.assertRaises(program.ProgramError) as caught:
                    operation.authorize("caller", testkit.SCOPE) if step == "authorize" else operation.perform(testkit.SCOPE, bytearray(testkit.SECRET))
                self.assertNotIn(testkit.SECRET.decode(), str(caught.exception) + "".join(logs.output))

    def test_a_program_that_reads_nothing_still_answers(self):
        self.assertIs(self.operation(argv=["/bin/sh", "-c", "exit 1"]).authorize("caller", testkit.SCOPE), False)
        with self.assertRaises(program.ProgramError):
            self.operation(padding="x" * program.INPUT_BYTES).authorize("caller", testkit.SCOPE)

    def test_a_timeout_ends_the_program_and_its_children(self):
        operation = self.operation(seconds=2, hang=True, child=True)
        with self.assertRaises(program.ProgramError):
            operation.perform(testkit.SCOPE, bytearray(testkit.SECRET))
        pids = (self.dir / "seen.pid").read_text().split()
        self.assertEqual(len(pids), 2)
        for pid in pids:
            for _ in range(200):
                state = subprocess.run(["ps", "-o", "stat=", "-p", pid], capture_output=True, text=True).stdout.strip()
                if state[:1] in ("", "Z"):
                    break
                time.sleep(0.01)
            self.assertIn(state[:1], ("", "Z"))

    def test_nothing_starts_without_the_lock(self):
        operation = self.operation()
        self.owner.revoke()
        with self.assertRaises(ownership.OwnershipLost):
            operation.perform(testkit.SCOPE, bytearray(testkit.SECRET))
        self.assertFalse((self.dir / "seen").exists())

    def test_behind_the_real_ingress(self):
        plan = {"scope": {"operation": "wireless_pair", "resource": {"kind": "android_adb_pairing_service", "id": "adb-FIXTURE0001-AbCdEf"},
                          "parameters": {"address": "phone.fixture.invalid", "port": 37123}},
                "settings": {"seen": str(self.dir / "seen"), "code": 0}, "steps": [{"secret": "493817"}, {"secret": "602948", "parameters": {"port": 37124}}]}
        done = subprocess.run([sys.executable, str(Path(program.__file__).with_name("try_program.py")), sys.executable, str(self.dir / "adapter.py")],
                              input=json.dumps(plan), capture_output=True, text=True, timeout=120)
        if done.returncode == 77:
            self.skipTest(done.stderr)
        self.assertEqual(done.returncode, 0, done.stderr)
        found = json.loads(done.stdout)
        self.assertEqual((found["exits"], [each["outcome"] for each in found["answers"]], found["leaked"]), ([0, 0], ["success", "success"], []))
        self.assertEqual([(each["secret"], each["call"]["scope"]["parameters"]["port"]) for each in self.seen() if each["argv"] == ["perform"]], [("493817", 37123), ("602948", 37124)])

    @unittest.skipIf(resource.getrlimit(resource.RLIMIT_CORE)[1] == 0, "core dumps are already off for good here")
    def test_a_child_of_a_protected_process_cannot_leave_a_core_dump(self):
        script = "import memory, resource, subprocess, sys; memory.refuse_dumps(); " \
                 "subprocess.run([sys.executable, '-c', 'import resource; print(resource.getrlimit(resource.RLIMIT_CORE))'])"
        done = subprocess.run([sys.executable, "-c", script], cwd=os.path.dirname(program.__file__), capture_output=True, text=True, timeout=30)
        self.assertEqual(done.stdout, "(1, 1)\n", done.stderr)


if __name__ == "__main__":
    unittest.main()
