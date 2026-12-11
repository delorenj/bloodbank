# BB-85 partial: wire primitives only

This directory is an **incomplete, non-activatable** work-in-progress. It does
not implement an ingress service, consumer, ownership/fencing, or a journal.
Do not send secrets through it or deploy it. The proof functions only verify
bytes: callers still need strict registered schema and staleness checks, trusted
key-to-caller authorization, and all BB-84 requirements.

Run the checked-in fixture tests from the repository root:

```sh
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s services/ephemeral-ingress -p 'test_*.py' -v
```

The BB-84 fixture deliberately contains an unpublishable command. Passing these
tests is not evidence that a real command can execute. In particular, this is
not yet a test against the BB-86 producer.
