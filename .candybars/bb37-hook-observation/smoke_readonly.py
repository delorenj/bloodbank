#!/usr/bin/env python3
"""Read-only live smoke: exercise indexed sampler once; no acceptance init or board writes."""
from datetime import timedelta
import importlib.util
import json
import os
from pathlib import Path
import tempfile

spec = importlib.util.spec_from_file_location("desk", Path(__file__).with_name("check.py"))
assert spec is not None and spec.loader is not None
D = importlib.util.module_from_spec(spec)
spec.loader.exec_module(D)


def main():
    os.umask(0o077)
    journal = Path.home() / ".local/state/33god/hook-hub/receipts.sqlite3"
    at = D.now()
    start = at - timedelta(minutes=7)
    end = start + timedelta(hours=24)
    with D.source_db(journal) as db:
        source = D.pin(db, journal)
        # This deliberately ephemeral historical anchor is for exercising the
        # range reader ONLY, never initialization or acceptance certification.
        anchor = db.execute("SELECT rowid,invocation_id FROM invocations INDEXED BY invocation_recent "
                            "WHERE received_at < ? ORDER BY received_at DESC LIMIT 1", (D.iso(start),)).fetchone()
        D.require(anchor is not None, "smoke_anchor_absent")
        read_only_enforced = db.execute("PRAGMA query_only").fetchone()[0] == 1
        D.require(read_only_enforced, "smoke_not_readonly")
    with tempfile.TemporaryDirectory(prefix="bb37-live-readonly-smoke-", dir=os.environ["TMPDIR"]) as folder:
        runtime = Path(folder) / "runtime"
        config = {"version": 1, "start": D.iso(start), "end": D.iso(end), "source": source,
                  "journal_path": str(journal), "hold_actor": "12345678-1234-4234-8234-123456789abc",
                  "anchor": anchor[0], "anchor_id": D.identity(anchor[1]), "desk_code": D.code_hash(),
                  "settle_s": D.SETTLE_S, "provenance_policy": "smoke_not_acceptance"}
        D.immutable(runtime / "config.json", config)
        sample = D.sample_once(runtime, config, at=at)
        result = D.report(runtime, config, at=at)
        D.require(not result["ac6_ready"], "smoke_must_not_certify")
        D.require(all(p.stat().st_mode & 0o077 == 0 for p in runtime.rglob("*")), "smoke_permissions")
        try:
            D.capture_candidate(runtime, config)
            capture_gate = "unexpected_capture"
        except D.Refusal as error:
            capture_gate = str(error)
        D.require(capture_gate == "operator_evidence_needed_no_attested_native_candidate", "smoke_provenance_gate")
        print(json.dumps({"scope": "ephemeral_readonly_smoke_not_acceptance", "mode_ro_enforced": read_only_enforced,
                          "waybill_live_candidate_gate": capture_gate,
                          "indexed_range": sample["range_index"], "target_rows": len(sample["rows"]),
                          "invalid": sample["invalid"], "gates": result["gates"],
                          "ac6_ready": result["ac6_ready"], "private_permissions": True,
                          "persistent_window_created": False, "board_mutations": 0}, sort_keys=True))


if __name__ == "__main__":
    main()
