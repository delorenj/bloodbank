"""The closed command and operation boundary, built from registered schemas.

A consumer handles only the operations it registers here. Each names one command
schema in the repository's schema tree, which must pass the BB-87 guard and sit
on the ephemeral profile. The same schema closes the scope a caller submits and
the command that later refers to it, so the two cannot disagree.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re
import sys
from typing import Any, Callable

import jsonschema
from referencing import Registry, Resource
from referencing.jsonschema import DRAFT202012

import wire

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import secret_topology_guard as guard  # noqa: E402

PROFILE = guard.COMMON + "ephemeral-profile-guard.v1.json"


class ContractError(ValueError):
    pass


@dataclass(frozen=True)
class Operation:
    """One registered effect. ``authorize`` must consult trusted local state."""
    name: str
    schema_id: str
    authorize: Callable[[str, dict[str, Any]], bool]
    perform: Callable[[dict[str, Any], bytearray], None]


def _pattern(_validator, pattern, instance, _schema):
    # Schema patterns are ECMA: "$" is the very end, not "before a final newline".
    if pattern.endswith("$") and not pattern.endswith("\\$"):
        pattern = pattern[:-1] + r"\Z"
    if type(instance) is str and re.search(pattern, instance) is None:
        yield jsonschema.ValidationError("invalid value")


_Validator = jsonschema.validators.extend(jsonschema.Draft202012Validator, {"pattern": _pattern})


def _without_dialect(document: Any) -> Any:
    # A nested "$schema" would switch back to the stock validator above.
    if type(document) is dict:
        return {key: _without_dialect(value) for key, value in document.items() if key != "$schema"}
    if type(document) is list:
        return [_without_dialect(value) for value in document]
    return document


class Contract:
    def __init__(self, operations: list[Operation], *, schemas: Path = ROOT / "schemas"):
        if not operations:
            raise ContractError("no operations registered")
        try:
            tree = guard.Schemas(Path(schemas))
            tree.check()
        except (guard.GuardError, KeyError, OSError):
            raise ContractError("schema tree rejected") from None
        registered = {document["$id"] for _, document in tree.entries}
        registry = Registry().with_resources(
            (ident, Resource(contents=_without_dialect(document), specification=DRAFT202012))
            for ident, document in tree.by_id.items())
        self._operations: dict[str, tuple[Operation, Any]] = {}
        self._commands: dict[str, Any] = {}
        for operation in operations:
            ident = operation.schema_id
            if not wire.token(operation.name) or operation.name in self._operations or ident not in registered:
                raise ContractError("operation is not registered")
            document = tree.by_id[ident]
            try:
                if not tree.required_ref(document, ident, PROFILE):
                    raise ContractError("command is not on the ephemeral profile")
                properties = document["properties"]
                kind, subject = properties["type"]["const"], properties["subject"]["const"]
                scope = properties["data"]["properties"]["scope"]["properties"]
                if scope["operation"]["const"] != operation.name:
                    raise ContractError("operation and command disagree")
            except (guard.GuardError, KeyError, TypeError):
                raise ContractError("command schema is not closed") from None
            parts = kind.split(".") if type(kind) is str else []
            if len(parts) != 4 or parts[0] != "bloodbank" or subject != ".".join(["bloodbank", "cmd", *parts[1:]]) or subject in self._commands:
                raise ContractError("command address is invalid")
            where = "#/properties/data/properties/scope"
            self._operations[operation.name] = (operation, _Validator(
                {"allOf": [{"$ref": PROFILE + where}, {"$ref": ident + where}]}, registry=registry))
            self._commands[subject] = _Validator({"$ref": ident}, registry=registry)

    def valid_scope(self, scope: Any) -> bool:
        name = scope.get("operation") if type(scope) is dict else None
        found = self._operations.get(name) if type(name) is str else None
        return found is not None and found[1].is_valid(scope)

    def valid_command(self, envelope: Any, subject: str) -> bool:
        validator = self._commands.get(subject)
        return validator is not None and type(envelope) is dict and envelope.get("subject") == subject and validator.is_valid(envelope)

    def authorize(self, caller: str, scope: dict[str, Any]) -> bool:
        return self._operations[scope["operation"]][0].authorize(caller, scope) is True

    def perform(self, scope: dict[str, Any], secret: bytearray) -> None:
        self._operations[scope["operation"]][0].perform(scope, secret)
