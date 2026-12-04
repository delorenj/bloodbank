"""artifact-service: the single writer behind ``bloodbank.project.artifact.create`` (I-16).

Stdlib-only core (contract, ledger, pipeline). The pipeline runs over injected ports; the
real adapters (NATS, S3, https verify) arrive in stories 1.3 and 1.4 under ``adapters/``.
"""
from .contract import (
    CommandView,
    ContractViolation,
    EnvelopeInvalid,
    build_fact,
    build_reply,
    head_meta_sha256,
    validate_command,
)
from .ledger import Ledger, default_path
from .pipeline import (
    MAX_DELIVER,
    Outcome,
    Pipeline,
    Ports,
    Refusal,
    StagedBlobMissing,
    TransientError,
    nak_delay,
)

__version__ = "0.1.0"

__all__ = [
    "MAX_DELIVER",
    "CommandView",
    "ContractViolation",
    "EnvelopeInvalid",
    "Ledger",
    "Outcome",
    "Pipeline",
    "Ports",
    "Refusal",
    "StagedBlobMissing",
    "TransientError",
    "__version__",
    "build_fact",
    "build_reply",
    "default_path",
    "head_meta_sha256",
    "nak_delay",
    "validate_command",
]
