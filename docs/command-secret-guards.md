# Command secret and stream guards

`mise run validate:schemas` and `mise run smoketest:schemas` run
`scripts/secret_topology_guard.py` and its regression tests. The workflow needs
Python `jsonschema` and `referencing`; missing dependencies fail closed. Schema
validation is optional at hook time: applications that skip it do not gain this
protection. The guard detects specified property names, not arbitrary secrets
in allowed strings or unknown disguises. Producer/consumer input discipline,
authorization and redaction remain essential.

Existing schemas reference `cloudevent_base.v1.json`, which retains the raw
CloudEvents properties and required list for generators and adds a recursive
ordinary-command field guard. Its envelope fields are mirrored in
`cloudevent_envelope.v1.json`; the regression gate checks they stay equal.
Adding a proof
field to a payload cannot opt out. A future registered handle command instead
unconditionally references `ephemeral-profile-guard.v1.json`, which composes the
same envelope and closed reference/proof/data shapes. It must explicitly declare
closed operation parameters at `properties.data.properties.scope.properties.parameters`;
the inventory permits only a conservative subset of nested schema forms there.
Broader parameter schemas require review and guard extension. The profile closes
top-level and actor names but application validation must enforce ASCII/canonical
JSON, scope byte limits, matching identities, HMAC verification and authorization.
The fixture under `scripts/fixtures/` is synthetic and is not a registered or
publishable type; BB-84 vectors are adapted to validate its complete schema.
`project.device.enroll` remains authorized-only and rejects handles.

The inventory conservatively classifies composed/ref-inherited kinds, checks
unconditional guard inclusion and follows references; unsupported reference
scopes/anchors fail closed. Diagnostics use schema/stream indices rather than
input content. The field guard rejects known pairing-code, pairing-handle and secret-handle
snake_case and camelCase names without banning generic handles, and preserves
ordinary token accounting. The same schema pattern drives static inventory. It
can reject safe fields whose names match its prohibited vocabulary. No scanner proves all
secrets absent, and schema validation libraries can produce their own error
messages: callers must redact validation errors before logging them.

Topology checks compare the wildcard languages of every filter in checked-in
`compose/nats/streams.json` with the complete submit namespace and `_INBOX.>`.
Before activating a different private reply prefix, include it in the manifest's
`private_inbox_prefixes` list. The checks also require durable command and reply
filters. Checked-in source is not proof of deployed accounts, streams, imports,
mirrors, sources, effective ACLs, reply ownership, routing or diagnostic capture;
verify all of those independently before activation. No live broker is tested.
