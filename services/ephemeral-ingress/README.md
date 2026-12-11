# BB-85 — incomplete, non-activatable implementation

This directory includes wire primitives, a process-local store, SQLite journal,
a core consumer seam and a NATS callback. **It is not a deployable ingress.**
The local advisory lock and child-FD inheritance are primitives only, not a
supervisor or proof that a previous host/process tree is fenced. Old-instance
commands are intentionally left unacknowledged. The command callback uses an
injected reply publisher; no production schema mapping is registered. Memory
safeguards and a full subscription lifecycle remain absent. The operation
policy must provide closed-schema, staleness and caller authorization checks.
Do not deploy or send real secrets through this code. Passing tests does not
prove BB-85 acceptance or broker/deployment authorization.

Run the synthetic tests from the repository root:

```sh
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s services/ephemeral-ingress -p 'test_*.py' -v
```

The NATS test uses nats-py and `$TMPDIR/bb85-bin/nats-server`, otherwise it
skips. It starts a new isolated local server, tests core request/reply, and
then delivers the synthetic command through a JetStream pull consumer and
callback. It does not prove production subscription exclusivity or secure NATS.
The BB-84 fixture contains an unpublishable command; it is not the BB-86
producer cross-test.