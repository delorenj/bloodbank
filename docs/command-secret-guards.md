# BB-87: offline command and stream guards (candidate)

`mise run validate:schemas` and `mise run smoketest:schemas` run
`scripts/secret_topology_guard.py` and `scripts/test_secret_topology_guard.py`.
The latter requires Python `jsonschema` and `referencing`; the gate fails if
unavailable. JSON Schema enforcement by applications requires actual schema
validation: Bloodbank's hook-time validation is optional. A stdlib-only contract
check or a producer bypassing schema validation does not enforce these rules.

The shared CloudEvent schema applies a recursive prohibited-property guard to
commands (including arrays and open objects), but not replies or events. It
rejects the names in `command-secret-guard.v1.json`, including handles, at any
depth. The static inventory checks explicit properties of 28 command schema
families, including their referenced definitions. This is a named-field guard,
not proof that arbitrary text, an unnamed credential or any payload contains no
secret; producer and consumer input discipline and redaction remain necessary.
It may reject an otherwise safe field if it matches a prohibited name.

`ephemeral-command.v1.json` and `ephemeral-profile-guard.v1.json` provide
future building blocks, not a registered command. The profile guard checks the
closed reference/proof shape and data placement with non-production BB-84
vectors. A registered operation must additionally close its parameters and full
envelope, enforce canonical bytes and scope limits, and authenticate the proof.
**Current blocker:** the shared CloudEvent baseline forbids handles outright;
the profile component cannot yet be composed with that baseline to validate a
future handle command. Its presence is not proof of end-to-end command schema
acceptance. Do not broaden authorized-only `project.device.enroll`.

Topology checks compare NATS wildcard subject languages for every filter in
`compose/nats/streams.json` against the entire submit namespace and `_INBOX.>`;
future private inbox prefixes must be added to its top-level
`private_inbox_prefixes` list as literal prefixes, before activation. The gate
also requires the existing command and reply filters. This is checked-in source
only: deployed accounts, streams, imports, mirrors, sources, effective ACLs,
private reply ownership, routing and diagnostic capture require separate
verification before activation. No live broker was inspected by these checks.
