"""Tests for ops/live/command-stream-report.py's orphan audit (DW-7). Stdlib unittest, no broker.

Run: python3 -m unittest discover -s ops/live -p 'test_command_stream_report.py'
"""
from __future__ import annotations

import importlib.util
import unittest
from pathlib import Path

SPEC = importlib.util.spec_from_file_location("csr", Path(__file__).with_name("command-stream-report.py"))
csr = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(csr)


def consumer(name: str, filters: list[str] | str | None, ack_floor: int = 0) -> dict:
    config: dict = {"durable_name": name}
    if isinstance(filters, str):
        config["filter_subject"] = filters
    elif filters is not None:
        config["filter_subjects"] = filters
    return {"name": name, "config": config, "ack_floor": {"stream_seq": ack_floor}}


class SubjectMatch(unittest.TestCase):
    def test_exact_and_wildcards(self) -> None:
        m = csr.subject_matches
        self.assertTrue(m("bloodbank.cmd.a.b.c", "bloodbank.cmd.a.b.c"))
        self.assertFalse(m("bloodbank.cmd.a.b.c", "bloodbank.cmd.a.b.d"))
        self.assertTrue(m("bloodbank.cmd.*.b.c", "bloodbank.cmd.a.b.c"))
        self.assertFalse(m("bloodbank.cmd.*.c", "bloodbank.cmd.a.b.c"))
        self.assertTrue(m("bloodbank.cmd.>", "bloodbank.cmd.a.b.c"))
        self.assertFalse(m("bloodbank.cmd.a.b.c.>", "bloodbank.cmd.a.b.c"))  # > needs at least one token
        self.assertFalse(m("bloodbank.cmd.a", "bloodbank.cmd.a.b.c"))


class Audit(unittest.TestCase):
    CONSUMERS = [
        consumer("bloodbank-artifact-service",
                 ["bloodbank.cmd.project.artifact.create", "bloodbank.cmd.project.artifact.delete"], ack_floor=634729),
        consumer("candybar-executor-invoke", "bloodbank.cmd.cron.candybar.invoke", ack_floor=635587),
        consumer("pilot-harvest-worker", ["bloodbank.cmd.audio.harvest.*"], ack_floor=10),
    ]

    def test_live_shape_2026_12_06(self) -> None:
        """The reading DW-7 was closed on: a by-design orphan, two stranded deletes, a fresh in-flight invoke."""
        seqs = {
            "bloodbank.cmd.audio.task.start": [620000, 630000],
            "bloodbank.cmd.cron.candybar.invoke": [635648],  # above the ack floor: pending, not stranded
            "bloodbank.cmd.project.artifact.delete": [624521, 624549],
            "bloodbank.rpy.project.artifact.create": [634700],  # replies are unacked by design: never audited
        }
        got = csr.audit(seqs, self.CONSUMERS)
        self.assertEqual([o["subject"] for o in got["orphans"]], ["bloodbank.cmd.audio.task.start"])
        self.assertIn("wax", got["orphans"][0]["by_design"])
        self.assertEqual(got["stranded"], [{
            "subject": "bloodbank.cmd.project.artifact.delete",
            "consumer": "bloodbank-artifact-service",
            "messages": 2,
            "seqs": [624521, 624549],
        }])
        # the by-design orphan is quiet; the stranded deletes are not
        self.assertEqual(got["unexplained"], 1)

    def test_new_orphan_is_loud(self) -> None:
        got = csr.audit({"bloodbank.cmd.ghost.thing.start": [5, 6, 7]}, self.CONSUMERS)
        self.assertEqual(got["orphans"], [{"subject": "bloodbank.cmd.ghost.thing.start", "messages": 3, "by_design": None}])
        self.assertEqual(got["unexplained"], 1)

    def test_wildcard_and_unfiltered_consumers_claim_subjects(self) -> None:
        got = csr.audit({"bloodbank.cmd.audio.harvest.start": [11]}, self.CONSUMERS)
        self.assertEqual((got["orphans"], got["stranded"], got["unexplained"]), ([], [], 0))
        got = csr.audit({"bloodbank.cmd.ghost.thing.start": [5]}, [consumer("catch-all", None, ack_floor=1)])
        self.assertEqual((got["orphans"], got["stranded"], got["unexplained"]), ([], [], 0))

    def test_stranded_needs_seq_at_or_below_ack_floor(self) -> None:
        got = csr.audit({"bloodbank.cmd.audio.harvest.start": [9, 10, 11]}, self.CONSUMERS)
        self.assertEqual(got["stranded"][0]["seqs"], [9, 10])
        self.assertEqual(got["unexplained"], 1)

    def test_clean_stream(self) -> None:
        got = csr.audit({"bloodbank.rpy.project.artifact.delete": [1]}, self.CONSUMERS)
        self.assertEqual(got, {"orphans": [], "stranded": [], "unexplained": 0})


class Staleness(unittest.TestCase):
    """DW-57 / AD-9: every live durable declares a staleness bound or an exemption."""

    DECLARED = {
        "a": {"bound_s": 86400, "on_expiry": "x"},
        "b": {"bound_s": None, "exempt": "idempotent"},
    }

    def test_clean(self) -> None:
        got = csr.staleness_audit([consumer("a", None), consumer("b", None)], self.DECLARED, "7d", 7 * 86400.0)
        self.assertEqual((got["undeclared"], got["malformed"], got["max_age_drift"], got["unexplained"]), ([], [], None, 0))

    def test_a_new_durable_is_undeclared_and_loud(self) -> None:
        got = csr.staleness_audit([consumer("a", None), consumer("new-worker", None)], self.DECLARED, "7d", 7 * 86400.0)
        self.assertEqual(got["undeclared"], ["new-worker"])
        self.assertEqual(got["declared_absent"], ["b"])  # informational only
        self.assertEqual(got["unexplained"], 1)

    def test_an_entry_with_neither_a_bound_nor_a_reason_is_malformed(self) -> None:
        declared = {**self.DECLARED, "c": {"bound_s": None}, "d": {"bound_s": 0}, "e": {"bound_s": True}, "f": "nope"}
        got = csr.staleness_audit([], declared, None, None)
        self.assertEqual(got["malformed"], ["c", "d", "e", "f"])
        self.assertEqual(got["unexplained"], 4)

    def test_max_age_drift_between_file_and_live_is_loud(self) -> None:
        got = csr.staleness_audit([consumer("a", None)], self.DECLARED, "7d", 86400.0)
        self.assertEqual(got["max_age_drift"], {"streams_json": "7d", "live_s": 86400})
        self.assertEqual(got["unexplained"], 1)

    def test_an_unbounded_live_stream_is_drift_not_silence(self) -> None:
        # NATS reports max_age 0 (or nothing) for an unlimited stream.
        for live in (0, 0.0, None):
            got = csr.staleness_audit([consumer("a", None)], self.DECLARED, "7d", live)
            self.assertEqual(got["max_age_drift"], {"streams_json": "7d", "live_s": 0}, live)
            self.assertEqual(got["unexplained"], 1)

    def test_duration_units(self) -> None:
        self.assertEqual([csr.duration_seconds(x) for x in ("90s", "5m", "2h", "1d", "7d")], [90, 300, 7200, 86400, 604800])

    def test_the_committed_streams_json_declares_a_bound_for_every_known_durable(self) -> None:
        declared, max_age = csr.load_declared()
        self.assertEqual(max_age, "7d")
        known = {
            "bloodbank-hermes-gateway", "bloodbank-hermes-gateway-cancel", "bloodbank-hermes-gateway-feedback",
            "bloodbank-hermes-gateway-interactive", "candybar-executor-invoke", "candybar-steward",
            "milkshake-farm-invoice", "milkshake-mercury-hook", "pilot-harvest-worker", "zellij-sentinel",
            "bloodbank-artifact-service", "mobile-deploy-hub-enroll", "mobile-deploy-hub-pair",
        }
        got = csr.staleness_audit([consumer(n, None) for n in sorted(known)], declared, max_age, 7 * 86400.0)
        self.assertEqual((got["undeclared"], got["malformed"], got["declared_absent"]), ([], [], []))


if __name__ == "__main__":
    unittest.main()
