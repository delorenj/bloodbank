# BB-64 — safe nested child evidence (source candidate)

## Delivery boundary

Bloodbank owns hook intake, receipts and the existing
`bloodbank.agent.hook.updated` observation. The neighboring abstraction is **all
startup-context native adapters** (`belsky-doctrine`): one child-boundary fix
serves Claude SessionStart, Hermes first model-bound turn and the other existing
startup adapters without a new event family or native configuration change.

This source does **not** establish installed behavior, broker delivery or a
complete-day observation verdict. No deployment, restart, credentials, native
clock, replay, production fixture, board update or CandyStore source edit is part
of this change. Independent final-candidate spec and quality reviews remain
required before landing.

## Safe fields and exit semantics

Each execution may additionally carry:

- `child_exit_code`: measured retrieval subprocess returncode (including zero),
  independently of the existing handler `exit_code`; null when unavailable.
- `child_state`: `exited`, `terminated` (negative POSIX returncode),
  `wrapper_deadline`, `spawn_failed`, `not_started` or `unknown`.
- `failure_category`: `connection`, `timeout`, `server`, `malformed_response`,
  `validation` or `unknown`; null for successful/expected-skip executions.

The native wrapper continues to return zero. A retrieval child exit of 2 is a
retrieval failure, **not** permission to block the native agent. The historical
single `exit_code` remains the handler wrapper/native-blocking verdict for
backward compatibility; it must not be reinterpreted as a nested child exit.
A wrapper deadline has no captured child returncode: null does not mean zero.
Missing binary and pre-retrieval skips explicitly have no child. An unexpected
wrapper exception records `unknown` state/category without exception text.

Values are allowlisted at hub decode, journal update and fact construction. The
schema adds only optional nullable fields. The SQLite v4 migration adds nullable
columns without assigning historical causes or rewriting stored outbox envelopes.
No raw stdout, stderr, exception, command, URL, prompt, context or environment
field is added to the receipt/observation contract. Only a validated successful
context outcome is injected; every failed retrieval discards all child stdout.

## Required CandyStore-owned producer seam (not implemented here)

Read-only inspection of CandyStore `candystore/cli.py` found:

- `fetch_context` wraps HTTP failures as `ClientError`, and combines connection
  and timeout exceptions into the same human-readable message.
- `main` writes errors to free-text stderr and returns 1, even with
  `--hook-outcome`. Structured JSON currently exists only for success/skips.

Consequently, **current real CLI retrieval errors remain failed/unknown**. A
matching stderr string (even JSON) is never trusted or classified. The Bloodbank
consumer is ready for this additive private stdout contract on a measured
positive nonzero CLI exit:

```json
{"status":"failed","failure_category":"connection"}
```

The object must contain **exactly** these two keys. The category must be one of
the six allowlisted tokens above. Any extra key, malformed object, legacy text,
signal termination or missing evidence yields `unknown`. A zero-exit failure
object is an invalid outcome, classified as directly observed
`malformed_response`, not trusted as a retrieval cause. Existing zero-exit
`skipped/no_project`, `skipped/no_history` and populated `succeeded/context`
objects remain unchanged.

Objects are decoded as **strict UTF-8**, with no replacement of malformed
bytes. Every object member name must be unique, and values must be strings;
nested containers are invalid because this protocol is flat. Parsing accepts at
most 1 MiB of stdout, including whitespace, and rejects nested containers before
recursive JSON parsing. Any remaining `RecursionError` is contained at this
boundary so it cannot erase the already measured returncode. Escaped lone
surrogates are rejected before native serialization; valid U+FFFD and valid
Unicode scalar values remain accepted. These checks apply to success, skip and
failure objects equally. Malformed zero-exit output is failed/
`malformed_response`; malformed nonzero output is failed/`unknown`, with the
measured child exit retained in either case and no injected context.

The parse limit is **not** a subprocess buffering limit: the inherited
`subprocess.run(capture_output=True)` still buffers child stdout/stderr before
this validation. That independently reported resource risk remains outside this
bounded decoder repair. No whole-process memory-bound claim is made.

CandyStore's owner must preserve typed information at the exception/validation
site, not classify its rendered stderr: e.g. connection errors vs client HTTP
read/deadline timeouts, HTTP server rejection vs request validation, JSON/size
malformation vs unsupported response validation. Unknown remains mandatory for
ambiguous evidence. Hook mode must never serialize exception messages, server
bodies or partial context in this failure object. Manual CLI behavior can remain
unchanged. Until that producer change is independently exercised, typed-category
fixtures prove **consumer compatibility only**, not genuine producer
classification coverage or full BB-64 acceptance.

## Private regression proof and unchanged gates

`services/hook-hub/tests/test_child_evidence.py` uses disposable private homes,
executables and SQLite journals. It exercises both requested adapters, genuine
subprocess deadline/spawn/signal boundaries, skips, populated context, typed
consumer outcomes, legacy unknown, wrapper-zero/child-nonzero (including child
2), malformed/invalid-byte output, arbitrary diagnostic/exception/URL/command/
environment/credential canaries and schema rejection. It joins exact invocation
and handler executions across receipt reopen and immutable-envelope readback,
validates the existing event schema, and checks that retry/reopen and legacy
migration preserve committed envelope bytes.

Set `CANDYSTORE_CLI_SOURCE` explicitly to an approved read-only CandyStore source
root to exercise the real CLI against owned ephemeral HTTP endpoints. Those
cases include actual connection refusal, HTTP timeout, 503, 400, malformed JSON,
no-project, empty history and populated history. The current CLI's genuine
errors must remain **unknown**; these tests do not claim typed classification.
The fixture subprocess environment excludes application credentials and disables
bytecode writes into the external source tree.

Run the unmodified gates with a disposable Python 3.13 environment containing
pytest, jsonschema 4.25.1 and PyYAML:

```sh
python -m pytest services/hook-hub/tests/test_child_evidence.py -q
python -m pytest services/hook-hub/tests -q
python services/agent-hooks/sync.py --check
bash scripts/validate_schemas.sh
bash ops/smoketest/smoketest-schema-contract-consistency.sh
bash ops/smoketest/smoketest-bloodbank-naming.sh
```

Use a **short** private `--basetemp` under the active profile scratch: pytest's
default long path exceeds Linux AF_UNIX's 108-byte socket limit in existing
harnesses. Unset inherited `PYTHONPATH` and set `PYTHONNOUSERSITE=1` so a Python
3.13 probe cannot import the agent runtime's incompatible Python 3.14 extension
packages. These are environment isolation, not changed assertions. Keep full
stdout/stderr, argv/cwd and actual numeric exits privately; do not publish raw
fixture records. The existing full hook-hub gate has a reproduced baseline
failure in `CrankKeysGuard.test_alias_unwrapping` (the `33god hermes cron create`
case); do not weaken it or call the full gate green.

## Review repair and source results

Independent specification and quality reviews of the **prior** candidate
`91401f9dc130340d5b1f3b8d683152c7c4c19fb4` both returned
**REQUEST_CHANGES**. Those historical verdicts and complete private reproducer
logs remain unchanged. They identified embedded invalid UTF-8 accepted as
context, duplicate JSON categories accepted as precise causes, and deep parsing
that erased measured child exits. The quality review also reproduced inherited
lone-surrogate serialization and unbounded subprocess buffering risks.

This revision repairs the narrow decoder issues, including lone-surrogate
rejection. It adds 46 regressions: both actual native adapter processes and the
real hub runner/journal path retain measured 23 **and** zero, suppress malformed
context, and read back exact invocation/handler evidence through the existing
schema. Committed outbox bytes are compared using SQLite `CAST(envelope AS BLOB)`
after retry/reopen. Controls accept valid UTF-8 U+FFFD, astral scalar escapes and
quoted brackets. No old receipt or historical finding is reclassified.

The revised candidate's disposable runs returned:

| Gate | Actual exit | Result |
| --- | ---: | --- |
| Child-evidence regressions, explicit read-only real CLI source | 0 | 124 passed (78 prior + 46 added) |
| Affected context/concerns/receipt/observation/child suites | 0 | 187 passed, 23 subtests passed |
| Full unchanged hook-hub suite, final isolated run | 1 | 477 passed, 1 known baseline failure, 7 skipped, 212 subtests passed |
| Specification review's acceptance-control reproducer, separate scratch copy | 0 | Both adapters reject embedded malformed bytes and duplicate categories |
| Quality review's deep/surrogate reproducer, separate scratch copy | 0 | Measured child 23/0 retained; wrappers exit zero; no context |
| Exact prior-candidate negative controls | 0 | Ten adapter/case pairs reproduce old defects and assert repaired behavior |
| Schema tree / schema-contract consistency / naming / hook drift check | 0 each | Passed |
| Final source diff whitespace check | 0 | Passed |

The full suite is **not green**: the unchanged
`CrankKeysGuard.test_alias_unwrapping` failure was previously reproduced on the
unchanged baseline. That baseline was not rerun for this decoder-only revision.
The seven unchanged Orca tests skip because their operator adapters are absent
from the intentionally private test HOME. The existing notifier fixture can
fetch a public npm package; this full suite is not represented as fully offline.
No live application credentials were supplied.

All earlier runs are retained, not overwritten: the initial full run also hit
an AF_UNIX path-length error; shortening only pytest basetemp does not shorten
fixtures allocated directly from TMPDIR. A subsequent run had contention between
an enabled observation worker and an existing single-connection broker fixture.
With short basetemp **and** TMPDIR and explicit disposable observation-publishing
disablement, the unchanged full suite returned the single baseline failure above.
No assertion or production setting was weakened to obtain that result.

These are implementation-side source/disposable results, **not independent
review approval**, installed behavior or production acceptance. Both reviewers
must recheck the exact new commit/manifest; the old FAIL verdicts are not
superseded by these gates. The CandyStore typed-producer dependency above still
blocks genuine typed-classification coverage. Complete gate stdout/stderr,
actual numeric exits, argv/cwd, historical reviews and candidate hashes remain
in restricted active-profile scratch for the owning PM; raw diagnostic/private
fixture records are not published here.

## Supported owner activation procedure (not executed)

1. Land only the independently reviewed exact Bloodbank source candidate.
   Coordinate the CandyStore typed-producer change above through its owner.
   Keep all historical receipts/observations and their original classification.
2. Before runtime adoption, verify installed handler and daemon resolved paths
   and hashes against the reviewed source manifest, including
   `child_evidence.py`, `concerns.py`, `hub.py`, `receipts.py`, `facts.py` and the
   shared observation schema. Do not assume symlinked source means the resident
   daemon has reloaded. Verify the installed CandyStore CLI's source/version
   separately; Bloodbank does not install it.
3. Follow `services/hook-hub/README.md` installation/cutover documentation only
   if wiring is absent. Existing wiring needs no new hook mapping. For this
   daemon-code update, the authorized runtime owner performs a bounded
   `systemctl --user restart hook-hub.service` with the existing socket active;
   do **not** restart Hermes gateway or schedule a new job. The hub's supported
   drain keeps ingress on the socket. First open adds SQLite columns; it does
   not backfill child evidence. Check runtime health and that the resolved
   handler remains the reviewed source.
4. Under a separate bounded live-verification authorization, the owner verifies
   native Claude/Hermes behavior and exact settled receipt-to-latest-immutable
   observation joins, category and separate exits. Source fixtures/local outbox
   readback are not production transport or downstream persistence proof.
5. CandyStore PM owns the later complete bounded post-activation day: reconcile
   settled receipts against latest immutable observations with exact invocation,
   handler, source-event and native-session joins; retain genuine failures,
   account for actual expected skips, classify every relevant failure or retain
   HOLD. Register no private clock: any genuinely needed future scheduling is
   Candybar-owned.

## Historical limitation

The original read-only BB-64 diagnostic audit found five unresolved failures
with neither original child diagnostics nor actual child exits in the inspected
retained evidence. That bounded finding remains **unavailable, not inferred**.
Elapsed time, nearby preliminary lookup errors, later success or replay cannot
recover those causes. Exact private joins and original retention remain in the
separately owned recovery bundle; this source change does not rewrite them or
claim that another wait on diagnostic-blind installed source satisfies AC6.
