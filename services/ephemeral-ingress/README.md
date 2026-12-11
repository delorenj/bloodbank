# BB-85 — incomplete, non-activatable implementation

This directory includes wire primitives, a process-local store, SQLite journal,
a core consumer seam and a NATS callback. **It is not a deployable ingress.**
Supervisor, runtime and Linux memory-protection modules remain experimental.
Runtime attempts process-local memory protection before subscribing, but action
process-tree containment is not enforced and the other activation gates remain
insufficient. Parent death does not stop grandchildren which close inherited
file descriptors. A trusted fencing callback is an assertion, not independent
proof. Ownership transitions and policy closure also remain unsafe. Never deploy
or send real secrets through this code until these gaps and the tests listed in
the BB-84 contract are closed and independently reviewed.
Do not deploy or send real secrets through this code. Passing tests does not
prove BB-85 acceptance or broker/deployment authorization.

Run the synthetic tests from the repository root:

```sh
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s services/ephemeral-ingress -p 'test_*.py' -v
```

The NATS test uses nats-py and `$TMPDIR/bb85-bin/nats-server`, otherwise it
skips. It starts a new isolated local server, tests core request/reply, and
then delivers the synthetic command through a JetStream push consumer and
callback. It does not prove production subscription exclusivity or secure NATS.
The BB-84 fixture contains an unpublishable command; it is not the BB-86
producer cross-test.