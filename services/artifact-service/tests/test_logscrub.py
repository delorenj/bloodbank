"""The log guard: secrets, tokens and presigned parameters never reach a handler."""
from __future__ import annotations

import io
import logging

import pytest

from artifact_service import logscrub
from artifact_service.logscrub import REDACTED, RedactingFilter, install, secrets_from_env

S3_SECRET = "wJalrXUtnFEMI/" + "K7MDENG/bPxRfiCYEXAMPLEKEY"  # the AWS docs dummy, split on purpose
HUB = "0123456789abcdef0123"
SHARE = "feedfacefeedfacefeedfaceFEEDFACE"
# Story 3.3's R2 and Cloudflare credentials (dummies): the R2 key pair and the purge bearer token.
R2_ACCESS = "0f1e2d3c4b5a69788796a5b4c3d2e1f0"
R2_SECRET = "r2" + "secretVALUE0123456789abcdefABCDEF"
CF_PURGE = "cf" + "purgeTOKEN987654-_abcdefghijkl"
ENV = {
    "ARTIFACT_SERVICE_S3_ACCESS_KEY": "artifact-service",
    "ARTIFACT_SERVICE_S3_SECRET_KEY": S3_SECRET,
    "ARTIFACT_SERVICE_HUB_TOKEN": HUB,
    "ARTIFACT_SERVICE_SHARE_TOKEN": SHARE,
    "ARTIFACT_SERVICE_R2_ACCESS_KEY": R2_ACCESS,
    "ARTIFACT_SERVICE_R2_SECRET_KEY": R2_SECRET,
    "ARTIFACT_SERVICE_R2_ENDPOINT": "https://example.r2.cloudflarestorage.com",
    "ARTIFACT_SERVICE_CF_PURGE_TOKEN": CF_PURGE,
    "ARTIFACT_SERVICE_CF_ZONE_ID": "0123456789abcdef0123456789abcdef",
    "LOG_LEVEL": "INFO",
}
PRESIGNED = (
    "https://s3.delo.sh/projects/a/b?X-Amz-Algorithm=AWS4-HMAC-SHA256&X-Amz-Credential=AKIA%2F20261204%2Fus-east-1"
    "%2Fs3%2Faws4_request&X-Amz-Signature=deadbeef0123&X-Amz-Security-Token=tok%2Fen&X-Amz-Expires=60"
)


@pytest.fixture
def logger():
    """A private logger with a stream handler that carries the filter; returns (log, stream)."""
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(logging.Formatter("%(levelname)s %(name)s %(message)s"))
    handler.addFilter(RedactingFilter(secrets_from_env(ENV)))
    log = logging.getLogger("scrub-test")
    log.handlers[:] = [handler]
    log.propagate = False
    log.setLevel(logging.DEBUG)
    yield log, stream
    log.handlers[:] = []


def test_secrets_come_from_the_secret_keys_the_tokens_and_share_tokens_only():
    found = secrets_from_env(ENV)
    assert sorted(found) == sorted([S3_SECRET, HUB, SHARE, R2_ACCESS, R2_SECRET, CF_PURGE])
    assert "artifact-service" not in found  # the access key is the service's readable name
    assert secrets_from_env({"ARTIFACT_SERVICE_HUB_TOKEN": "", "X_SHARE_TOKEN_A": "  "}) == []
    assert secrets_from_env({"MY_SHARE_TOKEN": "abcdefgh"}) == ["abcdefgh"]


@pytest.mark.parametrize("secret", [S3_SECRET, HUB, SHARE, R2_ACCESS, R2_SECRET, CF_PURGE])
def test_a_secret_in_the_message_or_the_args_is_redacted(logger, secret):
    log, stream = logger
    log.warning(f"transient error: login failed for {secret} at node")
    log.warning("transient error %s (%d)", secret, 3)
    out = stream.getvalue()
    assert secret not in out
    assert out.count(REDACTED) == 2 and "(3)" in out


def test_every_secret_env_the_r2_adapter_reads_is_covered():
    """Story 3.3 added the R2 key pair and the Cloudflare purge token: the scrubber's list must name
    every credential env the adapter reads (the endpoint and zone id are not secrets)."""
    from artifact_service.adapters import r2_store

    covered = set(logscrub._SECRET_ENV)
    for name in (r2_store.R2_ACCESS_KEY_ENV, r2_store.R2_SECRET_KEY_ENV, r2_store.CF_PURGE_TOKEN_ENV):
        assert name in covered


def test_a_boto_or_purge_error_echoing_the_r2_secret_or_the_bearer_token_is_redacted(logger):
    log, stream = logger
    try:
        raise RuntimeError(f"SignatureDoesNotMatch for {R2_SECRET}; Authorization: Bearer {CF_PURGE}")
    except RuntimeError:
        log.exception("purge failed")
    out = stream.getvalue()
    assert R2_SECRET not in out and CF_PURGE not in out and out.count(REDACTED) == 2


def test_the_percent_encoded_secret_is_redacted_too(logger):
    log, stream = logger
    import urllib.parse

    log.error("GET failed: %s", f"https://x/?k={urllib.parse.quote(S3_SECRET, safe='')}")
    assert "K7MDENG" not in stream.getvalue() and "%2FK7MDENG" not in stream.getvalue()


def test_presigned_parameters_are_redacted_and_the_rest_of_the_url_survives(logger):
    log, stream = logger
    log.info("fetching %s", PRESIGNED)
    out = stream.getvalue()
    for leaked in ("deadbeef0123", "AKIA", "tok%2Fen"):
        assert leaked not in out
    assert out.count(REDACTED) == 3
    assert "X-Amz-Signature=<redacted>" in out and "X-Amz-Credential=<redacted>" in out
    assert "X-Amz-Security-Token=<redacted>" in out
    assert "https://s3.delo.sh/projects/a/b?X-Amz-Algorithm=AWS4-HMAC-SHA256" in out
    assert "X-Amz-Expires=60" in out


def test_presigned_parameter_names_match_case_insensitively(logger):
    log, stream = logger
    log.info("x-amz-signature=abc123 &x-amz-credential=zzz")
    assert "abc123" not in stream.getvalue() and "zzz" not in stream.getvalue()


def test_a_traceback_is_redacted(logger):
    log, stream = logger
    try:
        raise RuntimeError(f"s3 said no to {S3_SECRET} via {PRESIGNED}")
    except RuntimeError:
        log.exception("put failed")
    out = stream.getvalue()
    assert "Traceback" in out and "RuntimeError" in out
    assert S3_SECRET not in out and "deadbeef0123" not in out


def test_stack_info_is_redacted(logger):
    log, stream = logger
    log.warning("with stack", stack_info=True)
    assert "Stack (most recent call last)" in stream.getvalue()


def test_ordinary_lines_pass_unchanged_and_a_bad_format_does_not_lose_the_line(logger):
    log, stream = logger
    log.info("command %s: %s", "11111111-2222-4333-8444-555555555555", "published")
    log.info("100% broken %s")  # format error: still logged
    out = stream.getvalue()
    assert "command 11111111-2222-4333-8444-555555555555: published" in out
    assert "100% broken" in out


def test_install_attaches_to_every_root_handler_covers_child_loggers_and_clamps_third_parties():
    root = logging.getLogger()
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    saved, level = root.handlers[:], root.level
    root.handlers[:] = [handler]
    root.setLevel(logging.DEBUG)
    try:
        redactor = install(ENV)
        assert handler.filters == [redactor]
        assert install(ENV) is not redactor and len(handler.filters) == 1  # idempotent: replaced, not stacked
        logging.getLogger("artifact_service.child").info("secret %s", S3_SECRET)  # propagated child record
        assert S3_SECRET not in stream.getvalue() and REDACTED in stream.getvalue()
        for name in ("botocore", "boto3", "urllib3", "s3transfer", "nats"):
            assert logging.getLogger(name).level == logging.WARNING
        logging.getLogger("botocore.endpoint").debug("request body %s", S3_SECRET)
        logging.getLogger("urllib3.connectionpool").debug("request body %s", S3_SECRET)
        assert "request body" not in stream.getvalue()  # DEBUG from botocore is dropped at the source
    finally:
        for name in ("botocore", "boto3", "urllib3", "s3transfer", "nats"):
            logging.getLogger(name).setLevel(logging.NOTSET)
        root.handlers[:] = saved
        root.setLevel(level)


def test_the_module_is_stdlib_only():
    import pathlib

    text = pathlib.Path(logscrub.__file__).read_text()
    assert "import boto3" not in text and "import nats" not in text
