"""Keep secrets out of the service's logs (AD-19). Stdlib only.

``RedactingFilter`` rewrites every record that reaches a handler it is attached to: the S3 secret
key, the hub token, the R2 key pair and the Cloudflare purge token (story 3.3), any share token
value present in the environment, and presigned query
parameters (``X-Amz-Signature``, ``X-Amz-Credential``, ``X-Amz-Security-Token``) become
``<redacted>``. The message, its args, the traceback text and the stack text are all covered.
``install(env)`` attaches the filter to the root handlers (a filter on a logger does not see
records propagated from child loggers; one on a handler sees all of them) and clamps the chatty
third-party loggers to WARNING, because botocore at DEBUG prints request bodies.
"""
from __future__ import annotations

import logging
import re
import urllib.parse
from typing import Iterable, Mapping

__all__ = ["CLAMPED_LOGGERS", "REDACTED", "RedactingFilter", "install", "secrets_from_env"]

REDACTED = "<redacted>"
CLAMPED_LOGGERS = ("botocore", "boto3", "urllib3", "s3transfer", "nats")
MIN_SECRET_LENGTH = 4  # shorter values would mangle ordinary log text

# Every credential the unit's `op run` resolves into the environment. The S3 access key is left out on
# purpose (it is the service's readable name, `artifact-service`); the R2 access key id is not a name,
# so it is redacted with its secret. The R2 endpoint and the Cloudflare zone id are not secrets.
_SECRET_ENV = (
    "ARTIFACT_SERVICE_S3_SECRET_KEY",
    "ARTIFACT_SERVICE_HUB_TOKEN",
    "ARTIFACT_SERVICE_R2_ACCESS_KEY",
    "ARTIFACT_SERVICE_R2_SECRET_KEY",
    "ARTIFACT_SERVICE_CF_PURGE_TOKEN",
)
_PRESIGNED = re.compile(r"(X-Amz-(?:Signature|Credential|Security-Token))=[^&\s\"'<>]+", re.IGNORECASE)


def secrets_from_env(env: Mapping[str, str]) -> list[str]:
    """The secret values the service holds: every name in ``_SECRET_ENV`` and every env var whose
    name mentions a share token."""
    names = [n for n in env if n in _SECRET_ENV or "SHARE_TOKEN" in n.upper()]
    return [v.strip() for n in names if len(v := (env.get(n) or "").strip()) >= MIN_SECRET_LENGTH]


def _variants(secret: str) -> set[str]:
    """The secret as it can appear in a log line: raw, and percent-encoded in a URL."""
    return {secret, urllib.parse.quote(secret, safe=""), urllib.parse.quote_plus(secret)}


class RedactingFilter(logging.Filter):
    def __init__(self, secrets: Iterable[str] = ()) -> None:
        super().__init__()
        found: set[str] = set()
        for secret in secrets:
            if secret and len(secret) >= MIN_SECRET_LENGTH:
                found |= _variants(secret)
        self._secrets = sorted(found, key=len, reverse=True)  # longest first: no partial leftovers

    def redact(self, text: str) -> str:
        for secret in self._secrets:
            text = text.replace(secret, REDACTED)
        return _PRESIGNED.sub(lambda m: f"{m.group(1)}={REDACTED}", text)

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:  # a bad format string must not lose the line
            message = str(record.msg)
        record.msg = self.redact(message)
        record.args = ()
        if record.exc_info and not record.exc_text:
            record.exc_text = logging.Formatter().formatException(record.exc_info)
        if record.exc_text:
            record.exc_text = self.redact(record.exc_text)
        if record.stack_info:
            record.stack_info = self.redact(record.stack_info)
        return True


def install(env: Mapping[str, str], root: logging.Logger | None = None) -> RedactingFilter:
    """Attach a ``RedactingFilter`` to every handler on the root logger and clamp the third-party
    loggers to WARNING. Call it after ``logging.basicConfig``. Idempotent per handler."""
    root = root or logging.getLogger()
    redactor = RedactingFilter(secrets_from_env(env))
    for handler in root.handlers:
        for old in [f for f in handler.filters if isinstance(f, RedactingFilter)]:
            handler.removeFilter(old)
        handler.addFilter(redactor)
    for name in CLAMPED_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)
    return redactor
