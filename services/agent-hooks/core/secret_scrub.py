"""Take secrets out of a hook event's data before it is published (BB-130).

Agent CLI events carry prompts, replies and tool arguments as typed, the bus keeps them for days and Candystore
keeps them for good, so a secret in a command line has to be removed here. Only the secret goes: the words around
it stay, and a value that names a secret instead of holding one (`op://…`, `$VARIABLE`, `{placeholder}`) is left
alone. The event then says `secrets_redacted: [kinds]`, never the value.

This runs inside every hook, so each pattern is tried only on text that holds its marker, and every pattern is
linear in the length of the text.
"""
from __future__ import annotations

import re
from typing import Any

FIELD = "secrets_redacted"

# A value that only points at a secret, or was already replaced.
_NOT_A_REFERENCE = r"(?![$<{`]|op://|\[redacted)"

# (kind, lower-case markers of which one must be in the text, pattern). Group `keep` stays in front of the
# replacement; everything else the pattern matched is the secret.
_RULES: tuple[tuple[str, tuple[str, ...], re.Pattern[str]], ...] = (
    # Whole, or cut off before its end: then only the base64 lines after the header go, so that text which merely
    # mentions the header keeps what follows it.
    ("private_key", ("private key-----",), re.compile(
        r"-----BEGIN [A-Z ]{0,32}PRIVATE KEY-----(?:(?:[^-]|-(?!----))*-----END [A-Z ]{0,32}PRIVATE KEY-----"
        r"|(?:\\[nr]|\s)*(?:[A-Za-z0-9+/=]{16,}(?:(?:\\[nr]|\s)+|\Z|(?=[^A-Za-z0-9+/=])))+)")),
    # A kebab-case word can start with `sk-` too; a key has a digit in it.
    ("api_key", ("sk-",), re.compile(r"(?<![\w-])sk-(?=[A-Za-z_-]{0,200}\d)[\w-]{16,}")),
    ("github_token", ("ghp_", "gho_", "ghu_", "ghs_", "ghr_", "github_pat_"), re.compile(
        r"(?<!\w)(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_\w{20,})")),
    ("slack_token", ("xox",), re.compile(r"(?<![\w-])xox[a-z]-[\w-]{10,}")),
    ("aws_access_key_id", ("akia", "asia"), re.compile(r"(?<![A-Za-z0-9])(?:AKIA|ASIA)[A-Z0-9]{16}(?![A-Za-z0-9])")),
    ("jwt", ("eyj",), re.compile(r"(?<![\w-])eyJ[\w-]{10,}\.[\w-]{4,}\.[\w-]+")),
    ("bearer_token", ("bearer",), re.compile(
        r"(?P<keep>(?<!\w)bearer\s{1,4})(?=[A-Za-z_.+=/~-]{0,200}\d)[\w.+=/~-]{16,}", re.IGNORECASE)),
    ("api_key_header", ("x-api-key",), re.compile(
        r"(?P<keep>x-api-key[\\\"']{0,4}\s{0,4}[:=]\s{0,4}[\\\"']{0,4})" + _NOT_A_REFERENCE +
        r"(?=[^\s\d\"'\\,;)}]{0,200}\d)[^\s\"'\\,;)}]{8,}", re.IGNORECASE)),
    ("password", ("pgpassword",), re.compile(
        r"(?P<keep>\bPGPASSWORD[\\\"']{0,4}\s{0,4}[:=]\s{0,4}[\\\"']{0,4})" + _NOT_A_REFERENCE +
        r"(?:(?<=[\"'])[^\"'\\\n]+|[^\s\"'\\,;&|)}]+)")),
    ("url_password", ("://",), re.compile(
        r"(?P<keep>://[^\s/:@\"'<>\\]{0,256}:)" + _NOT_A_REFERENCE + r"[^\s/@\"'<>\\]{1,512}(?=@)")),
)
# A mapping can name the secret in its key: {"env": {"PGPASSWORD": "…"}}, {"headers": {"X-API-Key": "…"}}.
_KEYS = {"pgpassword": "password", "x-api-key": "api_key_header"}
_REFERENCE = re.compile(r"[$<{`]|op://|\[redacted")


def scrub_text(text: str, found: set[str]) -> str:
    """`text` without its secrets; the kinds that were in it are added to `found`."""
    if len(text) < 8:
        return text
    lowered = text.lower()
    for kind, markers, pattern in _RULES:
        if not any(marker in lowered for marker in markers):
            continue
        keeps = "keep" in pattern.groupindex
        text, count = pattern.subn(
            lambda match: f"{match['keep'] if keeps else ''}[redacted:{kind}]", text)  # noqa: B023
        if count:
            found.add(kind)
    return text


def _walk(value: Any, found: set[str]) -> Any:
    if isinstance(value, str):
        return scrub_text(value, found)
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            kind = _KEYS.get(key.lower()) if isinstance(key, str) else None
            if kind and isinstance(item, str) and item and not _REFERENCE.match(item):
                found.add(kind)
                out[key] = f"[redacted:{kind}]"
            else:
                out[key] = _walk(item, found)
        return out
    if isinstance(value, (list, tuple)):
        return [_walk(item, found) for item in value]
    return value


def scrub(data: Any) -> Any:
    """`data` with every secret replaced and the kinds named in one field; the same object when it held none."""
    found: set[str] = set()
    out = _walk(data, found)
    if not found:
        return data
    if isinstance(out, dict):
        out[FIELD] = sorted(found)
    return out
