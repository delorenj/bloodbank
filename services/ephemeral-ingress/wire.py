"""Strict bb-ephemeral-1 wire primitives; not an ingress implementation.

Nothing in this module activates a consumer or accepts a secret over a network.
Authentication, authorization, lifecycle, and durable execution remain separate.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import re
import uuid
from typing import Any

VERSION = "bb-ephemeral-1"
MAX_WIRE_BYTES = 16384
MAX_INTEGER = 9007199254740991
COMMAND_DOMAIN = b"BB-EPHEMERAL-COMMAND-1\x00"
JOURNAL_DOMAIN = b"BB-EPHEMERAL-JOURNAL-1\x00"
_TOKEN = re.compile(r"[A-Za-z0-9_-]{1,64}\Z", re.ASCII)
_B64 = re.compile(r"[A-Za-z0-9_-]*\Z", re.ASCII)


class WireError(ValueError):
    """A deliberately non-reflective protocol validation failure."""

    def __init__(self) -> None:
        super().__init__("invalid wire value")


def _reject(*_args: object) -> Any:
    raise WireError()


def _integer(value: str) -> int:
    if value == "-0":
        raise WireError()
    number = int(value)
    if not -MAX_INTEGER <= number <= MAX_INTEGER:
        raise WireError()
    return number


def _object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise WireError()
        result[key] = value
    return result


def _validate(value: Any) -> None:
    if value is None or type(value) is bool:
        return
    if type(value) is int:
        if not -MAX_INTEGER <= value <= MAX_INTEGER:
            raise WireError()
        return
    if type(value) is str:
        if not value.isascii():
            raise WireError()
        return
    if type(value) is list:
        for item in value:
            _validate(item)
        return
    if type(value) is dict:
        for key, item in value.items():
            if type(key) is not str:
                raise WireError()
            _validate(key)
            _validate(item)
        return
    raise WireError()


def parse_wire(payload: bytes | bytearray) -> dict[str, Any]:
    """Parse one closed-profile JSON object; caller validates its own schema."""
    try:
        if not isinstance(payload, (bytes, bytearray)) or len(payload) > MAX_WIRE_BYTES:
            raise WireError()
        text = payload.decode("utf-8")
        if text.startswith("\ufeff"):
            raise WireError()
        obj = json.loads(text, object_pairs_hook=_object, parse_int=_integer,
                         parse_float=_reject, parse_constant=_reject)
        if type(obj) is not dict:
            raise WireError()
        _validate(obj)
        return obj
    except (ValueError, UnicodeError, RecursionError, OverflowError):
        raise WireError() from None


def canonical(value: Any) -> bytes:
    try:
        _validate(value)
        return json.dumps(value, sort_keys=True, ensure_ascii=True,
                          separators=(",", ":"), allow_nan=False).encode("ascii")
    except (ValueError, UnicodeError, RecursionError, TypeError):
        raise WireError() from None


def token(value: Any) -> bool:
    return type(value) is str and _TOKEN.fullmatch(value) is not None


def uuid_ok(value: Any) -> bool:
    try:
        return type(value) is str and str(uuid.UUID(value)) == value
    except (ValueError, AttributeError):
        return False


def scope_bytes(scope: Any) -> bytes:
    if type(scope) is not dict or set(scope) != {"operation", "resource", "parameters"}:
        raise WireError()
    resource = scope["resource"]
    if not token(scope["operation"]) or type(resource) is not dict or set(resource) != {"kind", "id"} or not token(resource["kind"]):
        raise WireError()
    identity = resource["id"]
    if type(identity) is not str or not 1 <= len(identity) <= 128 or not all(33 <= ord(c) <= 126 for c in identity) or type(scope["parameters"]) is not dict:
        raise WireError()
    data = canonical(scope)
    if len(data) > 4096:
        raise WireError()
    return data


def b64encode(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def b64decode(value: Any, *, length: int | None = None) -> bytes:
    if type(value) is not str or not _B64.fullmatch(value):
        raise WireError()
    try:
        decoded = base64.b64decode(value + "=" * (-len(value) % 4),
                                   altchars=b"-_", validate=True)
    except (binascii.Error, ValueError):
        raise WireError() from None
    if b64encode(decoded) != value or (length is not None and len(decoded) != length):
        raise WireError()
    return decoded


def unsigned_envelope(envelope: dict[str, Any]) -> dict[str, Any]:
    """Copy the envelope, removing only the proof MAC, without mutating input."""
    if type(envelope) is not dict:
        raise WireError()
    proof = envelope.get("ephemeralproof")
    if (type(proof) is not dict or set(proof) != {"version", "key_id", "mac"}
            or proof["version"] != VERSION or not token(proof["key_id"])):
        raise WireError()
    b64decode(proof["mac"], length=32)
    unsigned = dict(envelope)
    unsigned["ephemeralproof"] = {"version": proof["version"], "key_id": proof["key_id"]}
    return unsigned


def _digest(key: bytes, domain: bytes, envelope: dict[str, Any]) -> bytes:
    if type(key) is not bytes or len(key) != 32:
        raise WireError()
    return hmac.digest(key, domain + canonical(envelope), hashlib.sha256)


def sign_command(envelope: dict[str, Any], key_id: str, key: bytes) -> dict[str, Any]:
    """Copy the envelope with the caller's proof over everything in it."""
    unsigned = {**envelope, "ephemeralproof": {"version": VERSION, "key_id": key_id}}
    mac = b64encode(_digest(key, COMMAND_DOMAIN, unsigned))
    return {**unsigned, "ephemeralproof": {**unsigned["ephemeralproof"], "mac": mac}}


def verify_command(envelope: dict[str, Any], key: bytes) -> bool:
    """Verify cryptographic integrity only; never substitutes for schema/policy."""
    unsigned = unsigned_envelope(envelope)
    supplied = b64decode(envelope["ephemeralproof"]["mac"], length=32)
    expected = _digest(key, COMMAND_DOMAIN, unsigned)
    return hmac.compare_digest(supplied, expected)


def journal_fingerprint(envelope: dict[str, Any], journal_key: bytes) -> bytes:
    """Fingerprint only; a transactional journal and key separation are required."""
    return _digest(journal_key, JOURNAL_DOMAIN, unsigned_envelope(envelope))
