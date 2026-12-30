# BB-117 — paired agent event attribution

The shared CloudEvents base applies the optional paired `project` and `project_kind` contract to every `bloodbank.agent.*` event. Legacy omission of both remains valid; a present field requires its non-null mate. The five kinds distinguish canonical lowercase IDs from absolute directory paths. Schema validation checks representation, not registry membership or path existence. Commands and other domains are unchanged. Resolution, producer migration and strict presence enforcement are deferred to BB-118/BB-119 and later legacy handling.

The real validator tests cover session and tool envelopes, all five kinds, POSIX and Windows paths, malformed pairs, existing validation safeguards, and shared-base inheritance by every current agent event schema. This is offline validation, not proof of deployed consumer or dead-letter behavior.

## Verification

- Strict-clean preflight passed on `feat-bb117-project-contract` at `f17a035` before edits.
- `mise run smoketest:agent-project-envelope`: passed, five tests.
- `mise run validate:schemas`: passed, 260 schemas and eight guard tests.
- `mise run smoketest:schemas`: failed at the pre-existing artifact-sidecar environment test `test_interpreter_without_nats_fails_loudly`; `/usr/bin/python3` imports `nats` on this host when the test expects it not to. Focused rerun confirmed 475/476 artifact tests passed. Later tasks in the chained suite did not run in this invocation.
- Independent review identified NUL-containing directory paths being accepted. Fixed by rejecting NUL in attribution values; POSIX and Windows regression cases pass through the real validator. Non-agent event and command isolation now also uses complete real-validator envelopes instead of testing only the conditional.
- After review fixes: focused five-test smoke, validation of 260 schemas/eight command guard tests, and `git diff --check` passed.
- No live production tests were run.
