#!/usr/bin/env bash
#
# agent-hooks SSOT propagation verifier.
#
# Asserts that hooks.master.json (the single source of truth) is fully
# propagated and contract-clean:
#
#   1. `sync.py --check` is green — SSOT, lock, and every generated artifact
#      (per-agent hooks config + event_map.generated.json) are in sync, and
#      there are no unresolved ambiguities.
#   2. For EVERY agent binding, the resolved (ce_type, ordering_bucket) builds
#      a CloudEvents envelope that passes the v1 contract AND validates against
#      its bloodbank/schemas JSON Schema (data shaped from the schema's
#      required fields). Reuses each publisher's real actor/source identity.
#
# Stdlib + jsonschema (already a dev dep of validate.py). No NATS/Docker.
#
# Exit codes: 0 PASS · 1 a binding failed · 2 sync drift/ambiguity.
#
# Usage: bash ops/smoketest/smoketest-agent-hooks-ssot.sh

set -euo pipefail

BLOODBANK_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
SERVICE_DIR="${BLOODBANK_ROOT}/services/agent-hooks"

echo "agent-hooks-ssot: 1/2 sync --check"
if ! python3 "${SERVICE_DIR}/sync.py" --check; then
  echo "agent-hooks-ssot: FAIL — SSOT/artifacts out of sync or unresolved ambiguity (run 'mise run hooks:sync')" >&2
  exit 2
fi

echo "agent-hooks-ssot: 2/2 per-binding envelope contract + schema validation"
python3 - "$SERVICE_DIR" <<'PY'
import os
import sys
import uuid
from pathlib import Path

service_dir = Path(sys.argv[1]).resolve()
sys.path.insert(0, str(service_dir))

import sync  # SSOT loader + effective_type
from clients import get_adapter
from core.envelope import build_envelope
from core.event_map import resolve_map, resolve_alert_map
from core.publisher import (
    DECKARD_ATTENTION_SUBJECT,
    DECKARD_ATTENTION_TYPE,
    MAX_ATTENTION_ENVELOPE_BYTES,
    build_attention_envelope,
    serialize_attention_envelope,
)
from core.validate import load_schema_for

UUID = "00000000-0000-0000-0000-000000000001"


def _sample(spec):
    if not isinstance(spec, dict):
        return "x"
    if "enum" in spec and spec["enum"]:
        return spec["enum"][0]
    t = spec.get("type")
    if isinstance(t, list):
        non_null = [x for x in t if x != "null"]
        t = non_null[0] if non_null else t[0]
    return {"string": "x", "integer": 1, "number": 1, "boolean": True, "array": [], "object": {}}.get(t, "x")


def _data_for(ce_type):
    schema = load_schema_for(ce_type)
    data_schema = schema.get("properties", {}).get("data", {})
    props = data_schema.get("properties", {})
    out = {}
    for key in data_schema.get("required", []):
        out[key] = _sample(props.get(key, {}))
    return out


master = sync.load_master()
lock = sync.load_lock()
lifecycle = master["lifecycle"]

fails = 0
checked = 0
for agent_name, agent in master["agents"].items():
    if agent.get("dialect") in ("watcher", "runtime"):
        continue
    adapter = get_adapter(agent_name)
    ident = dict(source=adapter.source, producer=adapter.producer,
                 service=adapter.service, actor=adapter.actor_base)
    for b in agent.get("bindings", []):
        if b.get("publish", True) is False:
            if b.get("alert") == "attention":
                try:
                    os.environ["ZELLIJ_PANE_ID"] = "41"
                    os.environ["ZELLIJ_SESSION_NAME"] = "agent-hooks-smoketest"
                    envelope = build_attention_envelope(
                        get_adapter(agent_name),
                        b["arg"],
                        {"message": "waiting", "cwd": "/tmp/agent-hooks-smoketest"},
                    )
                    body = serialize_attention_envelope(envelope)
                    assert DECKARD_ATTENTION_SUBJECT == "deckard.evt.attention"
                    assert DECKARD_ATTENTION_TYPE == "deckard.v1.agent.attention"
                    assert envelope["subject"] == DECKARD_ATTENTION_SUBJECT
                    assert envelope["type"] == DECKARD_ATTENTION_TYPE
                    assert envelope["data"]["alert_kind"] == "attention"
                    assert envelope["data"]["source_event"] == b["arg"]
                    assert envelope["data"]["zellij_pane_id"] == 41
                    assert envelope["data"]["zellij_session_name"] == "agent-hooks-smoketest"
                    assert str(uuid.UUID(envelope["id"])) == envelope["id"]
                    assert 0 < len(body) < MAX_ATTENTION_ENVELOPE_BYTES
                    checked += 1
                    print(f"  PASS [{agent_name}] {b['native']:<20} -> normalized exact deckard attention")
                except Exception as exc:  # noqa: BLE001
                    fails += 1
                    print(f"  FAIL [{agent_name}] {b['native']:<20} -> deckard attention: {exc!r}")
            else:
                try:
                    assert b.get("role"), "local signal must declare its dispatch role"
                    assert not b.get("alert"), "unknown alert metadata"
                    events = resolve_map(adapter.agent_dir, adapter.default_map)
                    alerts = resolve_alert_map(adapter.agent_dir)
                    assert all(name not in events and name not in alerts for name in (b["arg"], b["native"])), "local signal leaked into a publisher map"
                    checked += 1
                    print(f"  PASS [{agent_name}] {b['native']:<20} -> local dispatch; observed through hook receipts")
                except Exception as exc:
                    fails += 1
                    print(f"  FAIL [{agent_name}] {b['native']:<20} -> local signal: {exc!r}")
            continue
        ce_type, bucket = sync.effective_type(b, lifecycle, lock)
        try:
            data = _data_for(ce_type)
            build_envelope(
                ce_type=ce_type,
                kind=lifecycle.get(b.get("lifecycle", ""), {}).get("kind", "event"),
                source=ident["source"],
                producer=ident["producer"],
                service=ident["service"],
                attribution=("agent-hooks-smoketest", "service"),
                actor=ident["actor"],
                data=data,
                correlation_id=UUID,
                causation_id=UUID,
                ordering_key=f"{bucket}:smoketest",
                validate=True,
            )
            checked += 1
            print(f"  PASS [{agent_name}] {b['native']:<20} -> {ce_type}")
        except Exception as exc:  # noqa: BLE001
            fails += 1
            print(f"  FAIL [{agent_name}] {b['native']:<20} -> {ce_type}: {exc!r}")

print(f"agent-hooks-ssot: {checked} binding(s) validated, {fails} failure(s)")
sys.exit(1 if fails else 0)
PY

echo "agent-hooks-ssot: PASS"
