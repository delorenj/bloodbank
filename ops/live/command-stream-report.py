#!/usr/bin/env python3
"""Read-only report on BLOODBANK_COMMANDS: config, state, and per kind (cmd/rpy) and per
subject the message count, payload bytes and the oldest and newest message age.

Messages are read with ``$JS.API.STREAM.MSG.GET`` by sequence (``next_by_subj`` skips the
deleted gaps a workqueue leaves). The script never creates a consumer, never acks, never
publishes, and never prints a message body. Reusable by any BLOODBANK_COMMANDS owner.

The ``audit`` section (DW-7) covers what the AD-9 durable audit cannot see: messages no consumer
will ever read. An ``orphan`` is a cmd subject in the stream that no durable filters (exact or
wildcard); a ``stranded`` message matches a durable but sits at or below its ack floor, so it was
skipped (typically a filter added after it arrived: a durable gaining a filter does not rewind)
and will only age out. Replies (``bloodbank.rpy.>``) are unacked by design and never audited.
``ORPHAN_BY_DESIGN`` lists orphan subjects with a reviewed reason; they stay listed but quiet.
``--strict`` exits 1 when anything else is orphaned or stranded.

The ``staleness`` section (DW-57, AD-9) checks every live durable against the declarations in
``compose/nats/streams.json`` (``BLOODBANK_COMMANDS.retention_audit.staleness``, contract in
``docs/command-staleness.md``): a consumer that acts on a command must declare a ``bound_s`` or an
``exempt`` reason before it ships. ``undeclared`` (a live durable with no entry), ``malformed`` (an
entry with neither) and ``max_age_drift`` (streams.json and the live stream disagree) all make
``--strict`` exit 1; ``declared_absent`` (an entry whose durable does not exist) is informational.

Needs nats-py (the mise python has it).

  python3 ops/live/command-stream-report.py [--out report.json] [--nats nats://127.0.0.1:4222] [--strict]
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

STREAM = "BLOODBANK_COMMANDS"
CONFIG_KEYS = ("subjects", "retention", "max_age", "max_msgs", "max_bytes", "discard", "duplicate_window")

# Reviewed orphan subjects: published on purpose with no consumer. Add a row only with the producer
# and why nobody consumes it; anything not listed here is reported as unexplained.
ORPHAN_BY_DESIGN = {
    "bloodbank.cmd.audio.task.start": (
        "wax traceability mirror (HeyMa wax src/wax/events.py emit_ep_command): wax issues the command and "
        "immediately emits its evt twin bloodbank.evt.audio.task.requested, which Candystore ingests as the "
        "record; nothing was ever meant to consume the command (DW-7, 2026-12-06)"
    ),
}


def subject_matches(pattern: str, subject: str) -> bool:
    """NATS subject match: ``*`` is one token, a trailing ``>`` is one or more tokens."""
    pat, sub = pattern.split("."), subject.split(".")
    for i, tok in enumerate(pat):
        if tok == ">":
            return len(sub) > i
        if i >= len(sub) or (tok != "*" and tok != sub[i]):
            return False
    return len(pat) == len(sub)


def _filters(info: dict) -> list[str]:
    cfg = info.get("config") or {}
    many = cfg.get("filter_subjects") or []
    one = cfg.get("filter_subject")
    return list(many) + ([one] if one else [])


def audit(seqs: dict[str, list[int]], consumers: list[dict], allow: dict[str, str] = ORPHAN_BY_DESIGN) -> dict:
    """Orphan and stranded cmd messages. ``seqs`` maps subject -> stream sequences present; ``consumers``
    are ``$JS.API.CONSUMER.LIST`` entries. A consumer with no filter takes every subject."""
    orphans, stranded = [], []
    for subject in sorted(seqs):
        if not subject.startswith("bloodbank.cmd."):
            continue
        owners = [c for c in consumers if not _filters(c) or any(subject_matches(f, subject) for f in _filters(c))]
        if not owners:
            orphans.append({"subject": subject, "messages": len(seqs[subject]), "by_design": allow.get(subject)})
            continue
        for c in owners:
            floor = int(((c.get("ack_floor") or {}).get("stream_seq")) or 0)
            behind = sorted(q for q in seqs[subject] if q <= floor)
            if behind:
                stranded.append({"subject": subject, "consumer": c.get("name"), "messages": len(behind), "seqs": behind})
    unexplained = sum(1 for o in orphans if not o["by_design"]) + len(stranded)
    return {"orphans": orphans, "stranded": stranded, "unexplained": unexplained}


STREAMS_JSON = Path(__file__).resolve().parents[2] / "compose" / "nats" / "streams.json"
_DURATION = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 7 * 86400}


def duration_seconds(text: str) -> int:
    """``"7d"`` -> 604800. Only the units streams.json uses."""
    return int(text[:-1]) * _DURATION[text[-1]]


def load_declared(path: Path = STREAMS_JSON) -> tuple[dict, str | None]:
    """The staleness declarations and the file's BLOODBANK_COMMANDS max_age (as written)."""
    stream = next(s for s in json.loads(path.read_text(encoding="utf-8"))["streams"] if s["name"] == STREAM)
    return (stream.get("retention_audit") or {}).get("staleness") or {}, stream.get("max_age")


def staleness_audit(consumers: list[dict], declared: dict, file_max_age: str | None, live_max_age_s: float | None) -> dict:
    """Every live durable must declare a staleness bound or an exemption (AD-9, DW-57)."""
    live = sorted(c.get("name") for c in consumers if c.get("name"))
    undeclared = [n for n in live if n not in declared]
    malformed = sorted(
        n for n, d in declared.items()
        if not (isinstance(d, dict) and ((isinstance(d.get("bound_s"), (int, float)) and not isinstance(d.get("bound_s"), bool)
                                          and d["bound_s"] > 0) or (d.get("bound_s") is None and d.get("exempt"))))
    )
    drift = None
    # NATS reports an unbounded stream as max_age 0 (or omits it): that is a live value
    # of 0, never "unknown", so a stream recreated without a bound still drifts.
    live_s = int(live_max_age_s or 0)
    if file_max_age is not None and duration_seconds(file_max_age) != live_s:
        drift = {"streams_json": file_max_age, "live_s": live_s}
    return {
        "declared": len(declared),
        "undeclared": undeclared,
        "malformed": malformed,
        "declared_absent": sorted(n for n in declared if n not in live),
        "max_age_drift": drift,
        "unexplained": len(undeclared) + len(malformed) + (1 if drift else 0),
    }


def _parse(ts: str) -> datetime:
    head, _, tail = ts.partition(".")
    if tail:
        ts = f"{head}.{tail.rstrip('Z')[:6]}Z"
    return datetime.fromisoformat(ts.replace("Z", "+00:00"))


async def _api(nc, subject: str, payload: dict | None = None) -> dict:
    reply = await nc.request(subject, json.dumps(payload).encode() if payload is not None else b"", timeout=10)
    return json.loads(reply.data)


class Bucket:
    def __init__(self) -> None:
        self.messages = 0
        self.bytes = 0
        self.oldest: datetime | None = None
        self.newest: datetime | None = None

    def add(self, size: int, when: datetime) -> None:
        self.messages += 1
        self.bytes += size
        self.oldest = when if self.oldest is None else min(self.oldest, when)
        self.newest = when if self.newest is None else max(self.newest, when)

    def doc(self, now: datetime) -> dict:
        age = lambda t: None if t is None else round((now - t).total_seconds(), 1)  # noqa: E731
        return {
            "messages": self.messages,
            "payload_bytes": self.bytes,
            "oldest_age_s": age(self.oldest),
            "newest_age_s": age(self.newest),
        }


async def _consumers(nc) -> list[dict]:
    out: list[dict] = []
    while True:
        page = await _api(nc, f"$JS.API.CONSUMER.LIST.{STREAM}", {"offset": len(out)})
        if "error" in page:
            raise SystemExit(f"consumer list failed: {page['error'].get('description')}")
        batch = page.get("consumers") or []
        out.extend(batch)
        if not batch or len(out) >= int(page.get("total") or 0):
            return out


async def report(url: str) -> dict:
    import nats

    nc = await nats.connect(url, name="command-stream-report", connect_timeout=5, max_reconnect_attempts=1)
    try:
        info = await _api(nc, f"$JS.API.STREAM.INFO.{STREAM}")
        if "error" in info:
            raise SystemExit(f"stream info failed: {info['error'].get('description')}")
        now = datetime.now(timezone.utc)
        by_subject: dict[str, Bucket] = {}
        seqs: dict[str, list[int]] = {}
        cursor = info["state"]["first_seq"]
        last = info["state"]["last_seq"]
        while cursor <= last:
            got = await _api(nc, f"$JS.API.STREAM.MSG.GET.{STREAM}", {"seq": cursor, "next_by_subj": ">"})
            if "error" in got:
                if got["error"].get("code") == 404:
                    break  # nothing at or after the cursor: end of stream
                raise SystemExit(f"message get failed at seq {cursor}: {got['error'].get('description')}")
            msg = got["message"]
            if msg["seq"] > last:
                break  # published after the snapshot: keep the counts consistent with state
            size = len(base64.b64decode(msg.get("data") or "")) + len(base64.b64decode(msg.get("hdrs") or ""))
            by_subject.setdefault(msg["subject"], Bucket()).add(size, _parse(msg["time"]))
            seqs.setdefault(msg["subject"], []).append(msg["seq"])
            cursor = msg["seq"] + 1
        kinds: dict[str, Bucket] = {}
        for subject, bucket in by_subject.items():
            kind = subject.split(".")[1] if subject.count(".") >= 1 else "?"
            agg = kinds.setdefault(kind, Bucket())
            agg.messages += bucket.messages
            agg.bytes += bucket.bytes
            for attr, pick in (("oldest", min), ("newest", max)):
                values = [v for v in (getattr(agg, attr), getattr(bucket, attr)) if v is not None]
                setattr(agg, attr, pick(values) if values else None)
        total_messages = sum(b.messages for b in by_subject.values())
        total_bytes = sum(b.bytes for b in by_subject.values())
        rpy = kinds.get("rpy")
        state = info["state"]
        consumers = await _consumers(nc)
        found = audit(seqs, consumers)
        declared, file_max_age = load_declared()
        live_age_ns = info["config"].get("max_age")
        stale = staleness_audit(consumers, declared, file_max_age, (live_age_ns or 0) / 1e9)
        for row in found["orphans"] + found["stranded"]:
            row["oldest_age_s"] = by_subject[row["subject"]].doc(now)["oldest_age_s"]
        return {
            "captured_at": now.isoformat().replace("+00:00", "Z"),
            "stream": STREAM,
            "config": {k: info["config"].get(k) for k in CONFIG_KEYS},
            "state": {
                k: state.get(k)
                for k in ("messages", "bytes", "first_seq", "last_seq", "num_deleted", "num_subjects", "consumer_count")
            },
            "total": {"messages": total_messages, "payload_bytes": total_bytes},
            "rpy_share": {
                "messages": round(rpy.messages / total_messages, 4) if rpy and total_messages else 0,
                "payload_bytes": round(rpy.bytes / total_bytes, 4) if rpy and total_bytes else 0,
            },
            "kinds": {k: b.doc(now) for k, b in sorted(kinds.items())},
            "subjects": {s: b.doc(now) for s, b in sorted(by_subject.items())},
            "audit": found,
            "staleness": stale,
        }
    finally:
        await nc.close()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--nats", default="nats://127.0.0.1:4222")
    ap.add_argument("--out", help="also write the JSON here")
    ap.add_argument("--strict", action="store_true", help="exit 1 when a cmd message is orphaned (not by design) or stranded")
    args = ap.parse_args()
    doc = asyncio.run(report(args.nats))
    text = json.dumps(doc, indent=2) + "\n"
    if args.out:
        with open(args.out, "w", encoding="utf-8") as handle:
            handle.write(text)
    sys.stdout.write(text)
    bad = doc["audit"]["unexplained"] + doc["staleness"]["unexplained"]
    if args.strict and bad:
        print(f"command-stream-report: {doc['audit']['unexplained']} unexplained orphan/stranded subject(s), "
              f"{doc['staleness']['unexplained']} staleness finding(s) "
              f"(undeclared {doc['staleness']['undeclared']}, malformed {doc['staleness']['malformed']}, "
              f"max_age drift {doc['staleness']['max_age_drift']})", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
