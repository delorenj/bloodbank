"""Read-only inventory of the five BB-33 historical ghost scopes.

This is deliberately not a deletion tool: revalidation and an independently
reviewed atomic cleanup procedure are required before any live mutation.
"""
from __future__ import annotations

import argparse
import json

from core.resp import Connection

SCOPES = tuple(f"{cli}:x:22822.11015" for cli in ("claude", "copilot", "gemini", "hermes", "opencode"))


def inventory(conn: Connection, *, prefix: str = "") -> dict:
    """SCAN for exact names only; report exact values and shared memberships."""
    wanted = {f"{prefix}asm:{kind}:{scope}" for scope in SCOPES for kind in ("a", "t", "lane")}
    found: set[str] = set()
    cursor = "0"
    while True:
        cursor, keys = conn.command("SCAN", cursor, "COUNT", "500")
        found.update(key for key in keys if key in wanted)
        if cursor == "0":
            break
    rows = []
    for scope in SCOPES:
        base = {kind: f"{prefix}asm:{kind}:{scope}" for kind in ("a", "t", "lane")}
        raw = conn.command("HGETALL", base["a"]) if base["a"] in found else []
        metadata = dict(zip(raw[::2], raw[1::2]))
        pane = ""
        if metadata.get("zellij_session") and metadata.get("zellij_pane"):
            pane = f"{prefix}asm:idx:pane:{metadata['zellij_session']}:{metadata['zellij_pane']}"
        rows.append({"scope": scope, "hash": metadata,
                     "stream": conn.command("XRANGE", base["t"], "-", "+") if base["t"] in found else [],
                     "lanes": conn.command("ZRANGE", base["lane"], "0", "-1", "WITHSCORES") if base["lane"] in found else [],
                     "present_keys": [v for v in base.values() if v in found],
                     "live_score": conn.command("ZSCORE", f"{prefix}asm:live", scope),
                     "pane_key": pane or None, "pane_value": conn.command("GET", pane) if pane else None})
    return {"mode": "dry-run-only", "rows": rows}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--redis-url", required=True, help="Explicit Redis URL; never defaults to production")
    args = parser.parse_args()
    with Connection(args.redis_url) as conn:
        print(json.dumps(inventory(conn), indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
