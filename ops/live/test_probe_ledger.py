"""Tests for ops/live/probe_ledger.py (DW-38): every proof removes what it published, through the service.

Run: python3 -m unittest discover -s ops/live -p 'test_probe_ledger.py'
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import probe_ledger as pl  # noqa: E402


class FakeRun:
    """Stands in for subprocess.run: records argv, answers deletes with `deleted`, the projector like a real one."""

    def __init__(self, *, states=None, unknown_polls=0, projector_reply=None, delete_exc=None):
        self.calls: list[list[str]] = []
        self.states = states or {}
        self.unknown_polls = unknown_polls
        self.projector_reply = projector_reply
        self.delete_exc = delete_exc

    def __call__(self, argv, **kw):
        self.calls.append([str(a) for a in argv])
        script = Path(argv[1]).name
        if script in ("publish.py", "video.py"):
            if self.delete_exc:
                raise self.delete_exc
            name = argv[argv.index("--delete") + 1]
            state = self.states.get(name, "deleted")
            doc = {"ok": state != "rejected", "state": state, "command_id": "cid-" + name, "name": name,
                   "objects_deleted": 1 if state == "deleted" else 0}
            return subprocess.CompletedProcess(argv, 0 if state in ("deleted",) else 1, json.dumps(doc, indent=2) + "\n", "")
        if script == "main.py":
            ids = [a for a in argv[argv.index("--retire") + 1:] if not a.startswith("--")]
            applied = "--apply" in argv
            if self.projector_reply is not None:
                return self.projector_reply
            if not applied and self.unknown_polls > 0:
                self.unknown_polls -= 1
                arts = [{"artifact_id": i, "status": "unknown"} for i in ids]
            else:
                arts = [{"artifact_id": i, "status": "retired" if applied else "would-retire",
                         "files": {"removed": ["index.html"], "edited": [], "gone": []}, "note": "removed",
                         "folder_left": False} for i in ids]
            return subprocess.CompletedProcess(argv, 0, json.dumps({"applied": applied, "artifacts": arts}), "")
        raise AssertionError(argv)


def ledger(run, **kw):
    kw.setdefault("sleep", lambda _s: None)
    return pl.ProbeLedger(keep=False, run=run, env={"PATH": "/usr/bin"}, scripts=Path("/scripts"), **kw)


class SweepTests(unittest.TestCase):
    def test_each_kind_goes_through_its_own_delete_command(self):
        run = FakeRun()
        with ledger(run, vault=False) as led:
            led.page("a-page", project="bloodbank", date="2026-12-05")
            led.share("a-share", "0123456789abcdef01234567")
            led.private("a-private", project="bb")
            led.video("a-video")
        by_name = {c[c.index("--delete") + 1]: c for c in run.calls}
        self.assertEqual(by_name["a-page"][2:], ["--delete", "a-page", "--project", "bloodbank", "--date", "2026-12-05"])
        self.assertEqual(by_name["a-share"][2:], ["--delete", "a-share", "--project", "bloodbank",
                                                  "--share-token", "0123456789abcdef01234567"])
        self.assertEqual(by_name["a-private"][2:], ["--delete", "a-private", "--project", "bb", "--private"])
        self.assertEqual(by_name["a-video"][1:], ["/scripts/video.py", "--delete", "a-video"])
        self.assertEqual([r["state"] for r in led.receipts], ["deleted"] * 4)
        self.assertTrue(all(r["clean"] for r in led.receipts))
        self.assertEqual(led.receipts[0]["objects_deleted"], 1)

    def test_absent_is_clean_and_a_rejection_is_not(self):
        run = FakeRun(states={"gone": "absent", "bad": "rejected"})
        with ledger(run, vault=False) as led:
            led.page("gone", date="2026-12-05")
            led.page("bad", date="2026-12-05")
        self.assertEqual([r["clean"] for r in led.receipts], [True, False])

    def test_the_sweep_runs_when_the_proof_raised_and_never_raises_itself(self):
        run = FakeRun(delete_exc=TimeoutError("service down"))
        with self.assertRaises(RuntimeError):
            with ledger(run, vault=False) as led:
                led.page("p", date="2026-12-05")
                raise RuntimeError("the proof failed halfway")
        self.assertEqual(len(led.receipts), 1)
        self.assertFalse(led.receipts[0]["clean"])
        self.assertIn("TimeoutError", led.receipts[0]["error"])

    def test_a_probe_registered_twice_is_deleted_once_and_a_second_sweep_does_nothing(self):
        run = FakeRun()
        led = ledger(run, vault=False)
        led.page("p", date="2026-12-05")
        led.page("p", date="2026-12-05")
        led.sweep()
        led.sweep()
        self.assertEqual(len(run.calls), 1)

    def test_keep_probes_leaves_everything_in_place(self):
        run = FakeRun()
        led = pl.ProbeLedger(keep=True, run=run, env={})
        led.page("p", date="2026-12-05")
        led.sweep()
        self.assertEqual((run.calls, led.receipts), ([], []))

    def test_a_share_token_must_be_hex(self):
        with self.assertRaises(ValueError):
            ledger(FakeRun()).share("s", "not a token")


class VaultTests(unittest.TestCase):
    def test_vault_retire_follows_the_deletes_with_the_services_own_artifact_ids(self):
        run = FakeRun()
        with ledger(run) as led:
            led.page("default-on-20261204-211104", project="bloodbank", date="2026-12-04")
            led.video("proof-4-2-video", project="bb")
        main_calls = [c for c in run.calls if Path(c[1]).name == "main.py"]
        self.assertEqual(len(main_calls), 2)  # a dry-run poll, then the apply
        self.assertNotIn("--apply", main_calls[0])
        self.assertIn("--apply", main_calls[1])
        ids = [a for a in main_calls[1][main_calls[1].index("--retire") + 1:] if not a.startswith("--")]
        # ids the live vault state recorded for exactly these two artifacts (DW-38 live run)
        self.assertEqual(ids, ["822f6eea-c67b-53cb-96e8-d2750fef1c5b", "8121422b-9ceb-54c4-8f45-1d55594a15f3"])
        vault = led.receipts[-1]
        self.assertEqual((vault["kind"], vault["ok"]), ("vault", True))
        self.assertEqual(len(vault["retired"]), 2)
        self.assertEqual(vault["never_projected"], [])

    def test_the_sweep_waits_for_the_projector_then_gives_up_and_says_so(self):
        run = FakeRun(unknown_polls=99)
        waits: list[float] = []
        led = ledger(run, vault_wait=0.0, sleep=waits.append)
        led.page("p", project="bloodbank", date="2026-12-04")
        led.sweep()
        vault = led.receipts[-1]
        self.assertEqual(len(vault["never_projected"]), 1)
        self.assertEqual(vault["retired"], [])
        self.assertFalse([c for c in run.calls if "--apply" in c])
        # DW-38 review: a deleted probe the vault has not caught up with is not clean (a later projection would leave it there)
        self.assertEqual(vault["unretired"], vault["never_projected"])
        self.assertFalse(vault["clean"])
        self.assertFalse(led.all_clean())

    def test_a_never_published_probe_the_projector_never_saw_is_still_clean(self):
        run = FakeRun(states={"p": "absent"}, unknown_polls=99)
        led = ledger(run, vault_wait=0.0)
        led.page("p", project="bloodbank", date="2026-12-04")
        led.sweep()
        vault = led.receipts[-1]
        self.assertEqual((len(vault["never_projected"]), vault["unretired"]), (1, []))
        self.assertTrue(led.all_clean())

    def test_a_fully_retired_sweep_is_clean(self):
        led = ledger(FakeRun())
        led.page("p", project="bloodbank", date="2026-12-04")
        led.sweep()
        self.assertEqual(led.receipts[-1]["unretired"], [])
        self.assertTrue(led.all_clean())

    def test_the_sweep_polls_until_the_projector_has_the_artifact(self):
        run = FakeRun(unknown_polls=2)
        waits: list[float] = []
        led = ledger(run, vault_wait=60.0, sleep=waits.append)
        led.page("p", project="bloodbank", date="2026-12-04")
        led.sweep()
        self.assertEqual(len(waits), 2)
        self.assertEqual(led.receipts[-1]["never_projected"], [])

    def test_a_projector_that_cannot_answer_is_a_receipt_not_a_crash(self):
        run = FakeRun(projector_reply=subprocess.CompletedProcess([], 2, "", "retire refused"))
        led = ledger(run)
        led.page("p", project="bloodbank", date="2026-12-04")
        led.sweep()
        self.assertFalse(led.receipts[-1]["ok"])
        self.assertIn("retire refused", led.receipts[-1]["detail"])


class EveryProofCleansUpTests(unittest.TestCase):
    """The guard: a new ops/live script that publishes must clean up too, whatever it is called (DW-38 review: the old guard
    globbed `*proof*.py` and missed artifact-service-command-probe.py)."""

    PUBLISHES = re.compile(r"publish\.py|video\.py|project\.artifact\.create|artifact\.create\b|r2-video|gallery")

    # name: (why it needs no ledger, the marker the file must contain to prove it)
    PUBLISHES_NOTHING = {
        "artifact-service-video-encode-proof.py": ("encodes in-process into a LocalVideoSink; no command reaches the bus", "LocalVideoSink"),
        "artifact-service-gallery-proof.py": ("drives the Pipeline in-process over a RecordingBus; its R2 objects are removed by its own "
                                              "remove_token cleanup (finally block); no fact reaches the vault", "RecordingBus"),
        "artifact-service-r2-publish-proof.py": ("same as the gallery proof: in-process Pipeline, RecordingBus, own R2 cleanup", "RecordingBus"),
        "artifact-parity.py": ("the reconciler: read-only against every source (`mc ls`, `video.py --list`, sqlite)", "READ-ONLY"),
        "artifact-live-probe.py": ("retired by story 5.2; main() raises SystemExit before anything is sent", "is retired by story 5.2"),
        "artifact-caller-compat.py": ("runs the real callers against a scratch HOME; its --live mode publishes the real atlas hubs, a "
                                      "showcase and a waybill, which are real content, not probes", "scratch HOME"),
        "artifact-rollback-rehearsal.sh": ("rehearses ROLLBACK.md against a throwaway MinIO container; the live MinIO and R2 are never touched",
                                           "throwaway"),
        "mac-artifact-client-setup.sh": ("installs the client's mc alias on the Mac; it only mentions publish.py in a comment", "mc"),
    }

    @staticmethod
    def _scripts():
        return sorted(p for p in HERE.glob("*") if p.suffix in (".py", ".sh") and not p.name.startswith("test_") and p.name != "probe_ledger.py")

    def test_every_publishing_script_opens_a_probe_ledger_or_is_listed_as_publishing_nothing(self):
        missing = []
        for path in self._scripts():
            text = path.read_text()
            if not (self.PUBLISHES.search(text) or "proof" in path.name):
                continue
            if "ProbeLedger" in text and "probe_ledger" in text and re.search(r"LEDGER\.sweep\b", text):
                continue
            if path.name in self.PUBLISHES_NOTHING:
                continue
            missing.append(path.name)
        self.assertEqual(missing, [], "these scripts publish without a ProbeLedger sweep; wire one in (see probe_ledger.py)")

    def test_the_command_probe_is_covered_by_name(self):
        text = (HERE / "artifact-service-command-probe.py").read_text()
        self.assertIn("LEDGER.page(", text)
        self.assertRegex(text, r"LEDGER\.sweep\b")

    def test_the_exemptions_really_publish_through_nothing_live(self):
        for name, (_why, marker) in self.PUBLISHES_NOTHING.items():
            text = (HERE / name).read_text()
            self.assertIn(marker, text, name)
            self.assertNotIn("js.publish(", text, name)  # no command to the real stream

    def test_the_ledger_is_not_itself_a_proof_script_the_glob_would_pick_up(self):
        self.assertNotIn("proof", pl.__file__.rsplit("/", 1)[-1])


if __name__ == "__main__":
    unittest.main()
