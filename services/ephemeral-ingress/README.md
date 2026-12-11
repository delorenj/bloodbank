# BB-85 — incomplete, non-activatable implementation

This directory includes wire primitives, a process-local store, SQLite journal,
a core consumer seam and a NATS callback. **It is not a deployable ingress.**
The ownership/supervisor and fencing machinery, safe activation and subscription
lifecycle, command delivery and reply integration, memory safeguards, and
full security/expiry/restart tests are not implemented. The injected operation
policy must provide closed-schema, staleness and caller authorization checks.
Do not deploy or send real secrets through this code. Passing tests does not
prove BB-85 acceptance or broker/deployment authorization.

Run the synthetic tests from the repository root:

```sh
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s services/ephemeral-ingress -p 'test_*.py' -v
```

The NATS test uses nats-py and `$TMPDIR/bb85-bin/nats-server`, otherwise it
skips. It starts a new isolated local server, tests core request/reply, and calls
the synthetic consumer seam in-process; it is not a durable broker consumer.
The BB-84 fixture contains an unpublishable command; it is not the BB-86
producer cross-test.