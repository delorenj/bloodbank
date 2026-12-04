#!/usr/bin/env python3
"""Read-only report on BLOODBANK_COMMANDS: config, state, and per kind (cmd/rpy) and per
subject the message count, payload bytes and the oldest and newest message age.

Messages are read with ``$JS.API.STREAM.MSG.GET`` by sequence (``next_by_subj`` skips the
deleted gaps a workqueue leaves). The script never creates a consumer, never acks, never
publishes, and never prints a message body. Reusable by any BLOODBANK_COMMANDS owner.

Needs nats-py (the mise python has it).

  python3 ops/live/command-stream-report.py [--out report.json] [--nats nats://127.0.0.1:4222]
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import json
import sys
from datetime import datetime, timezone

import nats

STREAM = "BLOODBANK_COMMANDS"
CONFIG_KEYS = ("subjects", "retention", "max_age", "max_msgs", "max_bytes", "discard", "duplicate_window")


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


async def report(url: str) -> dict:
    nc = await nats.connect(url, name="command-stream-report", connect_timeout=5, max_reconnect_attempts=1)
    try:
        info = await _api(nc, f"$JS.API.STREAM.INFO.{STREAM}")
        if "error" in info:
            raise SystemExit(f"stream info failed: {info['error'].get('description')}")
        now = datetime.now(timezone.utc)
        by_subject: dict[str, Bucket] = {}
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
        }
    finally:
        await nc.close()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--nats", default="nats://127.0.0.1:4222")
    ap.add_argument("--out", help="also write the JSON here")
    args = ap.parse_args()
    doc = asyncio.run(report(args.nats))
    text = json.dumps(doc, indent=2) + "\n"
    if args.out:
        with open(args.out, "w", encoding="utf-8") as handle:
            handle.write(text)
    sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
