---
title: 'Story 1.2: artifact-service ledger, outbox and pure pipeline'
type: 'feature'
created: '2026-12-04'
status: 'done'
baseline_revision: 'ddd61e4f3be5770096c3122d55bc62037aa8665f'
review_loop_iteration: 0
followup_review_recommended: false
context:
  - '{project-root}/_bmad-output/planning-artifacts/architecture-artifact-service/ARCHITECTURE-SPINE.md'
  - '{project-root}/_bmad-output/implementation-artifacts/epic-1-context.md'
warnings: ['oversized']
deferred:
  - summary: >-
      The dead-letter error text scrubs only the exact raw share token, so an adapter exception that percent-encodes or truncates a share storage key could leave a token fragment in the dead_letter row.
    evidence: |-
      maybe-false: the fake ports raise plain messages, and no real store/verify adapter exists yet. Settle in story 1.4 by checking what text the boto3 and https-verify adapters put in their exceptions for a minio-share key (prefix "<token>/<name>/"); if it can carry an encoded token, store the exception type only.
    location: >-
      services/artifact-service/artifact_service/pipeline.py _exhausted (dead_letter["error"])
    severity: medium (unverified)
---

<intent-contract>

## Intent

**Problem:** I-16 has a validated `bloodbank.project.artifact.create` contract (story 1.1) but nothing that processes a command. Crash, replay, duplicate, supersede and dead-letter behavior must be proven against fake ports before any real bus (1.3) or storage (1.4) is wired.

**Approach:** Create `services/artifact-service` with a stdlib-only package: `contract.py` (validate commands via `core.validate`, build replies and the `artifact_service` fact), `ledger.py` (sqlite: `ledger`, `location`, `outbox`, `dead_letter`, one transaction per commit) and `pipeline.py` (AD-10 order over injected ports: delivery, store, verifier, bus, policy, optional hubs, optional staging, clock). Level above the asker: every producer's command gets the same pipeline, and every later adapter (NATS, S3, https verify, policy, hubs, staging) plugs into a port without touching the pipeline.

## Boundaries & Constraints

**Always:** AD-10 order (validate → ledger → location head → materialize + re-hash → policy → write → verify → prune → hubs (best effort, serial per project) → one sqlite transaction (ledger row + outbox row + location head) → reply → ack → outbox fact with `Nats-Msg-Id = event id`); every outgoing reply and fact passes `core.validate.validate_envelope`; only `published|duplicate|superseded|rejected` ledger rows are final (`failed` re-runs); sqlite at `~/.local/state/artifact-service/state.sqlite3` by default, file mode 0600, WAL; ledger, location, outbox and dead-letter rows never hold inline bytes or the share token (share locations use `share_token_sha256`); tests run with `python3 -m pytest tests -q -p no:cacheprovider` from `services/artifact-service` with no nats-py/boto3.

**Never:** import nats-py or boto3 anywhere (adapters arrive in 1.3/1.4); write real storage or touch the live bus; implement content-policy rules (1.5 moves them) or hub rendering (1.5); change `core/validate.py`, schemas or fixtures; write `sprint-status.yaml`; supersede a command that has no `Bb-Resend` header; log or store a command body.

## I/O & Edge-Case Matrix

| Scenario | Input / State | Expected Output / Behavior | Error Handling |
|----------|--------------|---------------------------|----------------|
| First publish | valid inline command, empty db | objects written + verified, reply `published` with `event_ids=[fact id]`, ack, one fact from outbox | none |
| Replay of final row | same `command_id` redelivered after `published` | stored reply resent byte-identical, ack, no new write/fact | none |
| Same content at head | new `command_id`, key == head_key, same meta digest, not deleted | `duplicate`, nothing written, no fact | none |
| Meta change | key == head_key, different title/media_type/entry/index | applied → `published` (same fact id) | none |
| A, B, A | third command repeats A's key after B is head | applied → `published`, never `duplicate` | none |
| After tombstone | key == head_key, location `deleted=1` | applied → `published`, tombstone cleared | none |
| Late resend | header `Bb-Resend: 1`, `requested_at` < watermark, no final row | `superseded`, nothing written, ledger final | none |
| Clock behind | no `Bb-Resend`, `requested_at` < watermark | applied → `published` | none |
| Contract-invalid | unparseable JSON, or `assert_contract` fails | `rejected` `contract_violation` (retryable false) ledgered when `command_id` parses; ack | no reply when command_id, slug or key cannot be recovered; ack only |
| Digest mismatch | inline bytes hash/length ≠ declared | `rejected` `digest_mismatch`, nothing written | ack |
| Policy refusal | policy port returns refusal | `rejected` with the port's code, nothing written | ack |
| Ref without staging | `ref` file, no staging port | `failed` `staging_unavailable` (retryable) | ack, not final |
| Transient error | any port raises, delivery < 20 | `nak(delay)` with exponential backoff, no reply | retried |
| Exhausted | transient error on delivery 20 | `failed` `retries_exhausted` reply + dead-letter row (ids, artifact_id, error only) | ack |
| Failed then resend | `failed` row, same `command_id` redelivered | pipeline re-runs to a new terminal reply | none |
| In-flight redelivery | same `command_id` delivered while running | acked at once, no second run | none |
| Two locations | concurrent commands, different locations | proceed in parallel; same location serial | none |

</intent-contract>

## Code Map

- `services/agent-hooks/core/validate.py` -- READ-ONLY reuse. `validate_envelope` (~2026, assert_contract + JSON Schema), `ContractViolation`/`EnvelopeInvalid`, `PROJECT_ARTIFACT_CREATE_AUDIENCE_HOSTS` (~918, host derived from audience), `project_artifact_create_idempotency_key` (~941), `project_artifact_location` (~521), `project_artifact_published_ids` (~550), `project_artifact_manifest_sha256` (~574), `PROJECT_ARTIFACT_PUBLISHED_NAMESPACE`, `PROJECT_ARTIFACT_PUBLISHED_MAX_FILES = 255`. Reply rules ~1341 (actor free, `causationid == data.command_id`, artifact required for accepted/published/duplicate/superseded, event_ids only published/duplicate, error only rejected/failed, share host: no `entry_url`, needs `share_token_sha256`). Fact rules ~636-905 (basis `artifact_service` ⇔ producer `artifact-service`, causationid uuid, files ≤255, id = event id).
- `services/artifact-sidecar/sidecar.py:54-58` -- precedent: insert `<services>/agent-hooks` on `sys.path`, then `from core.validate import ...`.
- `services/agent-hooks/tests/fixtures/project.artifact.create.command.{inline,share,ref}.json` -- valid commands to drive tests (copy/load from that path; do not edit).
- `services/agent-hooks/tests/fixtures/project.artifact.create.reply.*.json`, `project.artifact.published.service.json` -- golden shapes for reply/fact (fact `source` `urn:33god:service:artifact-service`, actor `{type: service, agent_id: bloodbank.service.artifact-service, cli/provider/model null}`).
- `~/code/skillex/all-skills/artifacts/scripts/publish.py:207-208` -- `url_for`: `{PUBLIC}/{bucket}/` + `/`-joined `urllib.parse.quote(part)`; PUBLIC default `https://s3.delo.sh`. `bus.py:202-210` `cap_files` -- fact manifest cap: entry file first, then path order, to 255, re-sorted by path.
- `.bmad-loop/policy.toml` `[verify]` -- already runs `services/artifact-service/tests` once the directory exists.
- `~/code/skillex/all-skills/artifact-service/SKILL.md` "Story status" table -- add the 1.2 row (skillex repo, commit + push there).

## Tasks & Acceptance

**Execution:**
- `services/artifact-service/pyproject.toml` -- package `artifact-service`, python ≥3.12, runtime deps jsonschema 4.26.0, nats-py 2.17.0, boto3 1.44.18 (runtime only; not needed by tests).
- `services/artifact-service/README.md` -- one screen: purpose, layout, ports, how to run tests, pointer to spine/skill.
- `services/artifact-service/artifact_service/__init__.py` -- version + public names.
- `services/artifact-service/artifact_service/contract.py` -- `sys.path` bootstrap to `services/agent-hooks`; `validate_command(envelope)`; `CommandView` (command_id, slug, host, location, artifact_id, idempotency_key, url_date, share_token_sha256, requested_at, files, entry, meta digest, storage key prefix); `head_meta_sha256(data)`; `entry_url(...)`; `build_reply(...)`; `build_fact(...)` (cap to 255 like `cap_files`); every builder validates its output with `validate_envelope`, and a rejected reply whose detailed message fails validation falls back to a generic message.
- `services/artifact-service/artifact_service/ledger.py` -- `Ledger(path=None)`: default path, parent 0700, db/-wal/-shm 0600, `journal_mode=WAL`; tables `ledger(command_id PK, idempotency_key, artifact_id, state, final, reply_json, updated_at)`, `location(location PK, artifact_id, head_key, head_meta_sha256, watermark, deleted, share_token_sha256)`, `outbox(event_id PK, command_id, envelope_json, created_at, published_at)`, `dead_letter(id PK, command_id, idempotency_key, artifact_id, error_code, error, deliveries, created_at)`; `final_reply`, `head`, `commit(...)` (one `BEGIN IMMEDIATE` transaction: ledger upsert + optional outbox insert-or-ignore + optional location upsert + optional dead-letter insert), `pending_outbox`, `mark_published`, `tombstone(location)`; thread-safe.
- `services/artifact-service/artifact_service/pipeline.py` -- port protocols (`Delivery`, `Store`, `Verifier`, `Bus`, `Policy`, `Hubs`, `Staging`), `Refusal`, `TransientError`, `Ports`, `MAX_DELIVER = 20`, `nak_delay(n)`, `Pipeline(ledger, ports, public_base="https://s3.delo.sh")` with `handle(delivery) -> Outcome` and `drain_outbox() -> int`; in-flight registry by `command_id`, refcounted per-location locks, per-project hub lock; `delivery.progress()` at each step and per object.
- `services/artifact-service/tests/conftest.py` -- path setup + fakes: `FakeDelivery`, `FakeStore` (dict, put counts), `FakeVerifier` (reads FakeStore, can corrupt), `FakeBus` (replies list; facts deduped by msg id like JetStream), `FakePolicy`, `FakeHubs`, `FakeStaging`, fixed clock, `Crash(BaseException)` injection, command builders that re-derive manifest/key from the 1.1 fixtures.
- `services/artifact-service/tests/test_ledger.py` -- AC8 (path default, 0600, WAL, tables/columns), commit atomicity (exception inside the transaction leaves no partial rows), no token/inline bytes in any row.
- `services/artifact-service/tests/test_pipeline.py` -- every I/O matrix row; AD-10 step order via a recording port log; replies and facts validate.
- `services/artifact-service/tests/test_crash_replay.py` -- crash before commit, after commit before reply, after reply before ack, after outbox write before fact, after fact publish before mark; restart = new `Pipeline` on the same db + redelivery + `drain_outbox`; assert object set == manifest, one distinct fact, terminal reply, no pending outbox.
- `services/artifact-service/tests/test_concurrency.py` -- in-flight drop; same-location serial; different locations parallel (threads + events, bounded timeouts).
- `~/code/skillex/all-skills/artifact-service/SKILL.md` -- Story status row for 1.2 (skillex repo).

**Acceptance Criteria:**
- Given `cd services/artifact-service && python3 -m pytest tests -q -p no:cacheprovider` with nats-py and boto3 absent, when it runs, then every test passes and `grep -rE "import (nats|boto3)|from (nats|boto3)" services/artifact-service` finds nothing.
- Given a valid command and fake ports, when the pipeline runs, then the recorded port order is validate, ledger lookup, head lookup, materialize, policy, write, verify, prune, hubs, commit, reply, ack, fact.
- Given each injected crash point, when the service restarts and the message is redelivered, then storage holds exactly the manifest's objects, exactly one distinct fact id reaches the bus, and the outbox has no pending row.
- Given the existing verify gates, when `mise run smoketest:schemas` and the agent-hooks suite run, then they stay green (no contract change).
- Given the story file, then it holds the crash-point audit table.

## Spec Change Log

## Review Triage Log

### 2026-12-04 — Review pass
- verdicts: 51 findings — high 0, medium 4, low 32, false 14, maybe-false 1
- findings:
  - `[low]` `[reject]` blind: a bad copy sharing a `command_id` permanently rejects the genuine command — `command_id` is a uuid4 minted once per spool entry and resent byte-identical; two different payloads under one id need a hostile or broken client, and the fix is a new same-message guard.
  - `[low]` `[reject]` blind: a future-dated `requested_at` raises the watermark and later `Bb-Resend` sends are superseded — clients are NTP-synced and a first attempt is never superseded; clamping changes the AD-12/Design Notes watermark rule (max applied `requested_at`), more than a direct correction.
  - `[low]` `[reject]` blind: the location head is not protected across two processes on one sqlite file — one systemd unit stops before it restarts; a cross-process lock is a new guard for a state not shown reachable.
  - `[false]` `[reject]` blind: the meta digest omits kind, project name, allow_link, origin; empty vs absent title — AD-5 defines the digest set as entry, title, media types and index exactly; the schema requires title length ≥ 1, so an empty title cannot arrive.
  - `[low]` `[reject]` blind: a dead-letter commit failure at delivery 20 naks into max_deliver and drops the message; `MAX_DELIVER` can drift from the consumer config — needs a sqlite failure at that exact delivery and the client spool still resends; 1.3 builds the consumer config and can import `MAX_DELIVER`.
  - `[low]` `[reject]` blind: one fact the bus permanently refuses blocks the outbox — facts are validated before the outbox insert and are far below `max_payload` (≤255 files); quarantine adds new machinery.
  - `[low]` `[reject]` blind: nothing drains the outbox on a schedule — there is no runtime yet; `drain_outbox()` is the port the 1.3 runtime must call at start and periodically (recorded under residual risks).
  - `[maybe-false]` `[defer]` blind: the share token can leak through percent-encoded exception text into the dead-letter row — deferred (medium unverified); settle with the 1.4 adapters' exception text.
  - `[low]` `[reject]` blind: `_project_locks` grows one lock per slug — tens of projects, a few bytes each; refcounting is new structure for no reachable harm.
  - `[false]` `[reject]` blind: dead branch publishes an unrecorded reply when `commit` returns False and `final_reply` is None — `commit` returns False only when a final row exists and rows are never deleted, so `final_reply` cannot be None there.
  - `[false]` `[reject]` blind: reply and fact manifests disagree for folders over 255 files — spine Deferred "Folders over 255 files" accepts exactly this.
  - `[false]` `[reject]` blind: replies carry the client's actor — AD-6 says the reply carries the command's actor.
  - `[low]` `[reject]` blind: all file bytes are held in memory, no size cap — epic 1 is inline-only (≤512 KiB per command); staged sizes arrive with epic 2.
  - `[low]` `[reject]` blind: the package is not installable standalone (repo-relative `core` import) — same precedent as `artifact-sidecar`; the service runs from the checkout (1.3 unit template).
  - `[low]` `[reject]` blind: `pyproject.toml` lists nats-py/boto3 that nothing imports yet, no dev deps — the spec task names those runtime pins; a dev group is cosmetic.
  - `[low]` `[reject]` blind: crash tests raise in-process exceptions, not a real kill; row 10 is an atomicity test — sqlite's transaction/WAL durability is sqlite's guarantee; a subprocess-kill harness is out of proportion.
  - `[low]` `[reject]` blind: crash matrix covers only the publish path — the duplicate/superseded/rejected paths commit with no outbox and replay the same way; the epic's four named crash points are covered.
  - `[low]` `[reject]` blind: no ledger retention, `tombstone()` has no caller — retention is not required; the tombstone caller is the delete command (epic 5).
  - `[false]` `[reject]` blind: no observability — metrics are story 1.5 (AD-20).
  - `[low]` `[patch]` blind: state dir created without `exist_ok`, pre-existing dir keeps lax mode — patched: `mkdir(parents=True, exist_ok=True)` then `chmod 0700` always (`test_existing_lax_state_dir_is_tightened_to_0700`).
  - `[low]` `[reject]` blind: spec hygiene (grep variants, empty logs, SKILL.md outside the diff) — the fix is an edit to this build's spec; the SKILL.md row is pushed in skillex all-skills af375cd.
  - `[false]` `[reject]` edge: outbox INSERT OR IGNORE drops the A,B,A and meta-change fact — AD-5 and spine Deferred "Revert fidelity" accept that the fact id is unchanged and consumers dedupe it.
  - `[low]` `[reject]` edge: a policy code that breaks `^[a-z][a-z0-9_]*$` makes build_reply fail and the command retry 20 times — a programming error in our own port that fails loudly; the fix is a new guard.
  - `[medium]` `[patch]` edge: jsonschema's message can echo the instance (inline bytes) into the reply and `ledger.reply_json` — patched: an `EnvelopeInvalid` message is cut before jsonschema's instance text (`test_schema_failure_never_echoes_inline_bytes`).
  - `[low]` `[patch]` edge: `parse_time` lets `OverflowError` escape for `0001-01-01T00:00:00+05:00` (validator accepts it, probed) — patched: caught as ContractViolation, command `rejected` (`test_overflowing_timestamp_is_rejected_not_retried`).
  - `[low]` `[patch]` edge: deeply nested JSON raises `RecursionError` out of `handle()` — patched: caught with ValueError/TypeError, acked (`test_deeply_nested_json_is_acked_without_reply`).
  - `[false]` `[reject]` edge: `recover_ids` can raise outside any try — every lookup is type-guarded and the key derivation catches KeyError/TypeError/AttributeError; no input was shown to raise.
  - `[low]` `[reject]` edge: `delivery.nak` raising escapes `handle()` — a lost connection redelivers on ack_wait anyway; the fix is a new guard.
  - `[low]` `[reject]` edge: delivery 20, dead letter committed, reply publish fails — the row is `failed` (not final) and the client spool resends, which re-runs.
  - `[low]` `[reject]` edge: delivery 20 on a final row, stored-reply resend fails, bare ack — the client spool resends and the ledger answers.
  - `[low]` `[reject]` edge: a policy port returning a non-Refusal raises TypeError and retries — a programming error that fails loudly; the fix is a new guard.
  - `[low]` `[reject]` edge: drain only after an acked handle — same as the blind drain finding (1.3 runtime).
  - `[false]` `[reject]` edge: a late resend against a tombstoned location is superseded — AD-17 orders a delete against creates by the same watermark rule.
  - `[low]` `[reject]` edge: a duplicate does not advance the watermark — Design Notes define the watermark as the max APPLIED `requested_at`; the scenario needs a duplicate then a late resend with an in-between timestamp, and changing it changes that rule.
  - `[low]` `[patch]` edge: state dir mkdir race / lax mode — same group as the blind state-dir finding; patched there.
  - `[low]` `[reject]` edge: `PRAGMA journal_mode=WAL` result unchecked — WAL is always available on the local ext4 state dir; `test_files_are_0600_and_wal` asserts it; a startup check is a new guard.
  - `[low]` `[reject]` edge: `_project_locks` unbounded — same as the blind finding.
  - `[false]` `[reject]` edge claim: changed-meta fact never queued — same refutation as the INSERT OR IGNORE finding (AD-5).
  - `[medium]` `[patch]` edge claim: a rejection row can hold inline bytes — same group as the jsonschema echo finding; patched there.
  - `[low]` `[reject]` edge claim: exhausted reply-publish failure leaves neither reply nor ack — same as the delivery-20 reply finding.
  - `[low]` `[patch]` edge claim: RecursionError escapes — same group as the nested-JSON finding; patched there.
  - `[medium]` `[patch]` verification-gap: per-object `progress()` pinned only by a loose lower bound — patched: the test compares a 2-file and a 6-file command and requires ≥ 3 more calls per extra object.
  - `[medium]` `[patch]` verification-gap: share-token scrub in rejected replies never exercised — patched: `test_share_token_is_scrubbed_from_a_rejected_reply` (token absent from the wire reply and every sqlite row, `<share-token>` present).
  - `[low]` `[patch]` verification-gap other: `ValidationUnavailable` nak untested — patched: `test_validator_unavailable_naks_instead_of_rejecting` (nak, no reply, no ledger row).
  - `[low]` `[reject]` verification-gap other: `test_stdlib_only_sources` is a text scan that also scans tests — it passes and guards the rule; it is not claimed as behavioral coverage.
  - `[false]` `[reject]` intent: the skillex SKILL.md row is not visible — pushed in all-skills af375cd (`main...origin/main`), parent pointer ff1f992 pushed.
  - `[false]` `[reject]` intent: verify-gate ACs not evidenced — run after the patch: `smoketest:schemas` exit 0, agent-hooks 469 passed (see Auto Run Result).
  - `[false]` `[reject]` intent: spec frontmatter not finalized — finalization is this step's own bookkeeping, done below.
  - `[false]` `[reject]` intent: additions beyond the matrix (StagedBlobMissing, `Bb-Resend: 0`, drain after ack, last-resort nak) — each follows AD-7/AD-10/AD-12 and none conflicts with the matrix.
  - `[low]` `[reject]` intent: audit row 10 covered by the ledger atomicity test, not the crash parametrization — stated openly in the audit table; sqlite owns that guarantee.
  - `[false]` `[reject]` intent: `awaiting-operator` reading not implemented — no acceptance criterion needs a human, so `done` is the correct status.

### 2026-12-04 — Review pass
- verdicts: 50 findings — high 0, medium 1, low 39, false 10, maybe-false 0
- findings:
  - `[low]` `[reject]` blind: a failed rewrite leaves storage holding new bytes while the head still names the old key, so a resend of the old content answers `duplicate` — failures after write are only transient (verify mismatch and post-write build errors nak), so the newer command keeps retrying through JetStream and the client spool and the location converges on it; the bad window needs an interleaved resend of the prior content, and closing it needs a new dirty-head state plus a commit before write.
  - `[low]` `[reject]` blind: acking an in-flight redelivery can lose the retry if the running copy then naks — the intent matrix row "In-flight redelivery: acked at once, no second run" mandates this; the client spool (AD-9) is the delivery guarantee (Design Notes).
  - `[low]` `[reject]` blind: replay is keyed by `command_id` alone — carried: bad copy sharing a `command_id` needs a hostile or broken client; the fix is a new same-message guard.
  - `[low]` `[reject]` blind: a future-dated or naive `requested_at` poisons the watermark — carried: clients are NTP-synced and a first attempt is never superseded; clamping changes the watermark rule.
  - `[low]` `[reject]` blind: the package cannot run outside the repo, pins nats-py/boto3 it does not import, has no pytest extra — carried: same precedent as `artifact-sidecar`; the spec task names those runtime pins.
  - `[low]` `[reject]` blind: pending facts drain only after another acked command — carried: `drain_outbox()` is the port the 1.3 runtime calls at start and periodically.
  - `[low]` `[reject]` blind: no retention, no `published_at` index, no `user_version` — retention carried (not required); at tens of commands a day the outbox scan is trivial, and a schema version arrives with the first migration.
  - `[low]` `[reject]` blind: `Ledger.__init__` chmods the parent of any path it is given (`/tmp`, cwd) — the service uses the default state dir and tests use private tmp dirs; scoping the chmod adds a branch that undoes the earlier "always tighten the state dir" patch.
  - `[false]` `[reject]` blind: poison commands, drops and exhaustion leave no log or metric — carried: metrics are story 1.5 (AD-20); `_transient` already logs every transient failure.
  - `[low]` `[patch]` blind: `_exhausted` re-implements `contract._scrub` inline, so a later scrub fix (DW encoded-token item) could miss one copy — patched: `_exhausted` calls `contract._scrub`; the encoded-token/`str(exc)` part is the carried deferred item, not re-deferred.
  - `[low]` `[reject]` blind: `_materialize` holds every file in memory with no total cap — carried: epic 1 is inline-only (≤512 KiB per command); staged sizes arrive with epic 2.
  - `[low]` `[reject]` blind: a bus outage at delivery 20 leaves no reply; each re-run adds another dead-letter row — first part carried (the row is `failed`, not final, and the client spool resends); one dead-letter row per exhaustion is the intended record of each exhaustion.
  - `[low]` `[reject]` blind: `_project_locks` grows one lock per slug — carried: tens of projects, a few bytes each.
  - `[low]` `[patch]` blind: untested edge paths and weak checks (last-resort path, n=19/20, garbage `Bb-Resend`, tombstone resend, malformed hubs, non-Refusal policy, sleep-based serial test, loose `>= 12`, skipped -wal/-shm, test name) — the last-resort path shares the root cause of the verification-gap entry and is patched there; the rest pin no defect in shipped behavior and are rejected.
  - `[low]` `[reject]` blind: tests not wired into any gate; `tombstone` has no caller; `int(num_delivered)` outside the try — `.bmad-loop/policy.toml` `[verify]` runs the suite on every story and the CI subset is pre-existing (DW-3); tombstone carried (epic 5 delete command); `Delivery.num_delivered` is an int by protocol and JetStream metadata.
  - `[low]` `[patch]` edge: a lone-surrogate share token with no `idempotency_key` raises `UnicodeEncodeError` out of `handle()` (probed: escapes with no ack/nak) — patched: `recover_ids` also catches `ValueError` (UnicodeEncodeError's base), the command is acked as unrecoverable (`test_a_lone_surrogate_share_token_never_escapes_handle`, fails without the fix).
  - `[low]` `[reject]` edge: in-flight redelivery acked, then the running copy naks — same as the blind in-flight finding (intent-mandated).
  - `[false]` `[reject]` edge: INSERT OR IGNORE drops the meta-change / A,B,A fact — carried: AD-5 and spine Deferred "Revert fidelity" accept the unchanged fact id.
  - `[low]` `[reject]` edge: `os.chmod(parent)` tightens an unrelated existing directory — same as the blind chmod finding.
  - `[low]` `[reject]` edge: one permanently refused fact blocks the outbox — carried: facts are validated before insert and far below `max_payload`.
  - `[low]` `[reject]` edge: drain runs only after an acked handle — carried (1.3 runtime).
  - `[low]` `[reject]` edge: a hubs port returning strings that fail reply validation makes a stored, verified command retry to dead-letter — the hubs adapter is ours (1.5) and does not exist yet; a malformed result is a programming error that fails loudly, same class as the carried policy-code finding; the fix is a new guard.
  - `[low]` `[reject]` edge: a policy code outside `^[a-z][a-z0-9_]*$` retries 20 times — carried: a programming error in our own port.
  - `[low]` `[reject]` edge: delivery 20 commit-then-reply failure drops the message — carried: the row is `failed` and the client spool resends.
  - `[low]` `[reject]` edge: no `progress()` while waiting on a location lock — same-location concurrency is rare and inline writes are fast; a timed acquire loop is new structure, and a redelivery during the wait is acked by the in-flight rule.
  - `[low]` `[reject]` edge: memory unbounded by ref count and size — carried (epic 2).
  - `[false]` `[reject]` edge: `num_delivered` None raises outside the handler — the `Delivery` protocol types it `int`; no input reaches it as None.
  - `[false]` `[reject]` edge: `allow_link` missing from the meta digest — carried: AD-5 defines the digest set exactly.
  - `[false]` `[reject]` edge claim: meta-change publish gets no fresh fact — carried (AD-5).
  - `[low]` `[reject]` verification-gap: artifact-service tests are not wired into mise or CI — the filed evidence missed `.bmad-loop/policy.toml` `[verify]`, which runs the suite on every story (same as `artifact-sidecar`); CI running only a subset is pre-existing (DW-3).
  - `[low]` `[patch]` verification-gap: `options.index=false` skipping hubs is not asserted — patched: `test_index_false_skips_the_hub_rewrite` (`hubs.calls == 0`, no `indexes`).
  - `[low]` `[patch]` verification-gap: stored Content-Type asserted only for html/css — patched: parametrized `test_content_type_for` (text, json, +json, +xml, svg, octet-stream, png) and `test_binary_object_is_stored_without_a_charset`.
  - `[medium]` `[patch]` verification-gap: `recover_ids` fallbacks never exercised positively — patched: `test_an_invalid_command_is_answered_through_each_id_fallback` (`id`, `ordering_key`, derived key) asserts a ledgered `rejected` reply with the recovered ids.
  - `[low]` `[patch]` verification-gap: the prune prefix guard is invisible to the fake store — patched: `test_prune_ignores_keys_an_over_listing_store_returns` (fails when the guard is removed).
  - `[low]` `[patch]` verification-gap: last-resort path when dead-lettering fails is untested — patched: `test_exhausted_with_the_bus_down_naks_and_keeps_the_dead_letter` (nak, `retries_exhausted`, dead-letter row, non-final row).
  - `[low]` `[reject]` verification-gap other: CI pins Python 3.11 / jsonschema 4.25.1 against `pyproject.toml` — CI does not run this suite; the CI subset is pre-existing (DW-3).
  - `[low]` `[reject]` verification-gap other: `test_stdlib_only_sources` is a source-text scan — carried: it guards the import rule and is not claimed as behavioral coverage.
  - `[low]` `[reject]` intent: packaging metadata pulls nats-py/boto3 — carried (spec task names those runtime pins; no import exists).
  - `[false]` `[reject]` intent: a missing schema file permanently rejects the command — probed: the reply is validated against the same schema, `build_reply` raises, and the delivery naks as transient; no final row is written.
  - `[low]` `[reject]` intent: in-flight ack then nak — same as the blind in-flight finding (intent-mandated).
  - `[low]` `[reject]` intent: under concurrency one command's drain can publish another's fact before that command's reply — facts and replies go to different consumers and neither depends on the other's order; serializing them adds a cross-command lock.
  - `[low]` `[reject]` intent: `FakeBus` dedupes forever while JetStream dedupe is windowed — a fact republished after the window keeps its event id and consumers dedupe by id (AD-5).
  - `[false]` `[reject]` intent: the inline-echo test is synthetic (last pass's named risk) — `core/validate.py:2062-2065` formats every schema failure as `…against <file> at <path>: <message>`, the path is built from schema-fixed keys and indices, so the first-`": "` cut always drops the jsonschema message.
  - `[low]` `[reject]` intent: crashes are exception unwinding, not process kill — carried: sqlite owns transaction durability.
  - `[low]` `[reject]` intent: the tombstone row is reached through `Ledger.tombstone()` directly — carried: the caller is the epic 5 delete command.
  - `[low]` `[reject]` intent: rejected replies can carry short field values (a path, a timestamp) from `ContractViolation` text — those are the client's own field values echoed to it, not a command body or inline bytes.
  - `[false]` `[reject]` intent: an uncommitted `sprint-status.yaml` change — orchestrator-owned bookkeeping, outside the reviewed diff.
  - `[false]` `[reject]` intent: A,B,A / meta change / tombstone republish emits no new fact — carried (AD-5).
  - `[false]` `[reject]` intent: `Bb-Resend: 0` counts as a first attempt — carried: follows AD-12 and does not conflict with the matrix.
  - `[low]` `[reject]` intent: no ledger row when `command_id` parses but slug or key does not — such a row has no reply to replay and no reader; the matrix row ties "no reply" to the ack-only path.

## Design Notes

- **Meta digest** (`head_meta_sha256`, defined here per 1.1's deferral): sha256 of compact sorted-key JSON `{"entry": entry, "title": title or null, "media_types": [[path, media_type], ...sorted by path], "index": options.index (default true)}`.
- **Location key** = `project_artifact_location(host, slug, url_date, name, share_token_sha256)`; `artifact_id` = uuid5 of it. Storage prefix: `minio-projects` → `<slug>/<url_date>/<name>/`, `minio-share` → `<token>/<name>/` (token passed to ports, never stored or logged). Prune lists only that prefix (trailing `/`).
- **Supersede "not in the ledger"** means no final row (final rows return earlier). A `failed` row does not shield an old resend from supersede, so an old failed command cannot overwrite newer bytes. Duplicate is checked before supersede. Watermark = max applied `requested_at` (UTC); equal is not older.
- **In-flight redelivery is acked** (spine AD-12). If the original then fails transiently, the stream copy is gone; the client spool (AD-9) is the delivery guarantee.
- **Errors:** port exceptions other than `Refusal` are transient. Reply/dead-letter text never carries free-form exception text with the token: the failed reply message names the exception type; the dead-letter `error` is `type: message` truncated to 500 chars with the share token value replaced by `<share-token>`.
- **Fact:** files capped to 255 like `bus.py cap_files`; `event_ids` in published/duplicate replies is that fact id (== key unless capped). `published_at` and reply `time` come from the clock port.
- `nak_delay(n) = min(2 ** (n - 1), 300)` seconds.

## Crash-Point Audit

Each row is a process death at that point, then a restart (new `Pipeline` + `Ledger` on the same sqlite file, storage and bus) and a redelivery of the same `command_id`, then `drain_outbox`. Proven by `tests/test_crash_replay.py` (parametrized on the point shown). Every row ends in the same state: storage holds exactly the manifest's objects, exactly one distinct fact id reached the bus, a terminal `published` reply was sent, the outbox has no pending row.

| # | Dies at (AD-10 step) | Durable state at death | Redelivery does | Why it is safe | Test point |
|---|----------------------|------------------------|-----------------|----------------|------------|
| 1 | materialize (staging fetch) | nothing | full run | no side effect before write | `stage` |
| 2 | policy | nothing | full run | no side effect before write | `policy` |
| 3 | write, before first object | nothing | full run | same keys rewritten | `put+0` |
| 4 | write, mid-manifest | some objects stored, no ledger row | full run, rewrites all | writes are idempotent per key (AD-11); verify follows write | `put+1` |
| 5 | verify, before / mid | all objects stored, no ledger row | full run | verify is read-only | `verify+0`, `verify+1` |
| 6 | prune, before listing | verified objects + stale object | full run, prunes | prune runs only after verify, only under the location prefix | `list` |
| 7 | prune, between list and delete | stale object still present | full run, deletes it | delete is idempotent | `delete` |
| 8 | hubs | pruned, hubs half rewritten | full run, hubs rewritten | hubs are best effort and idempotent | `hubs` |
| 9 | before the sqlite transaction | objects final, no ledger row | full run, then commits | nothing durable until the transaction | `commit.before` |
| 10 | inside the sqlite transaction | none (rolls back; WAL, synchronous FULL) | full run | one `BEGIN IMMEDIATE`: ledger + outbox + location land together or not at all (`test_ledger.py::test_commit_is_atomic`) | n/a |
| 11 | after commit, before reply | final ledger row + pending outbox row + location head | stored reply resent, no rewrite | `published` means verified and the fact is durable (AD-11) | `reply.before` |
| 12 | after reply, before ack | same, reply sent | stored reply resent byte-identical, acked | the client keeps only the reply whose `causationid` matches; a second copy is harmless | `ack` |
| 13 | after ack, before the fact is published | pending outbox row | `drain_outbox` publishes it | facts only ever leave from the outbox | `fact.before` |
| 14 | fact published, before `mark_published` | pending outbox row (bus already has it) | `drain_outbox` publishes again | same `Nats-Msg-Id` = event id; JetStream dedupes | `fact.after` |

Also covered: a crash does not leave the command in the in-flight registry or hold a location lock (`test_a_crash_leaves_no_command_stuck_in_flight`); a bus outage leaves the fact in the outbox and it goes out later (`test_an_unpublished_fact_survives_a_bus_outage_and_goes_out_later`).

## Verification

**Commands:**
- `cd services/artifact-service && python3 -m pytest tests -q -p no:cacheprovider` -- expected: all pass.
- `grep -rnE "^\s*(import|from) (nats|boto3)" services/artifact-service` -- expected: no output.
- `mise run smoketest:schemas` -- expected: exit 0.
- `cd services/agent-hooks && python3 -m pytest tests -q -p no:cacheprovider --deselect tests/test_hub_migration.py::test_cli_discovery_works_with_user_service_path` -- expected: all pass.

## Auto Run Result

**Status: done.** Follow-up review pass on a `done` spec. No acceptance criterion needs a human, so there are no operator_actions.

**Summary.** `services/artifact-service` is a stdlib-only package that runs the AD-10 pipeline for `bloodbank.project.artifact.create` over injected ports: delivery, store, verifier, bus, policy, optional hubs, optional staging, and a clock. It has a sqlite ledger, location heads, a transactional outbox and a dead-letter table. This pass fixed one escape path in `handle()` and removed a duplicated scrub. It also closed five verification gaps. Level above the asker: every producer's command goes through this one pipeline, and each later adapter plugs into a port without touching it. The adapters are NATS (1.3), S3 + https verify (1.4), policy + hubs (1.5) and staging (2.1).

**Files changed (this pass):**
- `services/artifact-service/artifact_service/contract.py`: `recover_ids` also catches `ValueError`. A lone-surrogate share token that the key derivation cannot encode is now acked as unrecoverable instead of escaping `handle()`.
- `services/artifact-service/artifact_service/pipeline.py`: `_exhausted` calls `contract._scrub` instead of an inline copy.
- `services/artifact-service/tests/test_pipeline.py`: 16 new tests: `index=false` skips hubs, `content_type_for` (parametrized) plus the binary object Content-Type, each `recover_ids` fallback, prune under an over-listing store, exhausted delivery with the bus down, and the lone-surrogate token.
- `_bmad-output/implementation-artifacts/spec-1-2-ledger-outbox-pipeline.md`: this pass's triage log and result.

**Files of the story (unchanged list):** `pyproject.toml`, `README.md`, `artifact_service/{__init__,contract,ledger,pipeline}.py` and `tests/{conftest,test_ledger,test_pipeline,test_crash_replay,test_concurrency}.py` under `services/artifact-service`. Also the skillex `all-skills/artifact-service/SKILL.md` 1.2 row, pushed in an earlier pass.

**Review findings.** 50 findings: 0 high, 1 medium, 39 low, 10 false, 0 maybe-false.
- **Patched (8 entries):**
  - Medium (1): `recover_ids` fallbacks tested.
  - Low (7):
    - lone surrogate escaping `handle()`
    - duplicated scrub
    - `index=false` hub skip asserted
    - Content-Type coverage
    - prune guard under an over-listing store
    - last-resort exhausted path, 2 members: the blind and verification-gap findings
- **Deferred:** none new. The encoded-token dead-letter item was carried and not re-deferred.
- **Rejected:** 10 false findings and 31 low findings. Every reason is in the Review Triage Log. In summary:
  - Many are carried rows from the first pass.
  - Some are intent-mandated behavior: the in-flight ack.
  - Some are programming errors in our own future ports that fail loudly: hubs, policy code.
  - Some point at gates that already exist: `.bmad-loop/policy.toml` `[verify]` runs this suite, and the CI subset is DW-3.
  - The last pass's named risk (the synthetic inline-echo test) is settled as false. `core/validate.py:2062-2065` always formats a schema failure as `…at <path>: <message>`, so the cut drops the jsonschema text.
  - The "missing schema file permanently rejects" claim was probed as false: the reply fails the same schema and the delivery naks.

**Follow-up review recommended: false.** This was a follow-up pass and it patched no high entry: 1 medium and 7 low were patched. The work has converged.

**Verification (after the patches):**
- `cd services/artifact-service && python3 -m pytest tests -q -p no:cacheprovider`: 105 passed.
- `grep -rnE "^\s*(import|from) (nats|boto3)" services/artifact-service`: no output.
- `mise run smoketest:schemas`: exit 0 (agent-hooks-ssot PASS, 76 bindings).
- agent-hooks suite (with the one deselect): 469 passed, 460 subtests passed.
- Mutation check: with the `ValueError` catch removed, the surrogate test fails. With the prune prefix guard removed, the over-listing prune test fails. Sources were restored and re-run green.

**Residual risks:**
- The 1.3 runtime must call `drain_outbox()` at start and on a timer, or an idle service keeps a crash-orphaned fact pending until the next command.
- An in-flight redelivery is acked (AD-12). If the running copy then fails transiently, the client spool carries the retry.
- A failed rewrite can briefly leave storage ahead of the head. A resend of the prior content in that window answers `duplicate` until the newer command's retry lands.
- Crash tests simulate death with an in-process `BaseException`. sqlite's own atomicity covers a real kill inside the transaction.

## Epic 1 gate amendments (after the epic review)

- AD-10: `contract.validate_command` refuses an entry URL over 2048 characters once percent-encoded, and the pipeline builds the fact and the reply before any write (`_prebuild`), so a command that cannot be answered is `rejected` `contract_violation` with nothing stored, never a 20-delivery retry after its bytes are public.
- AD-12: the location row gains `head_seq` (additive migration of the live file). Under the location lock a delivery whose stream sequence is below the applied one is `superseded`. Tests `tests/test_epic1_gate.py`. Residual: DW-15.
- AD-5: `duplicate` is answered only when the stored objects still verify anonymously; a duplicate advances the watermark and `head_seq`.
- AD-12 `+WPI`: lock waits poll every `LOCK_POLL_S` (10 s) and the prune loop sends progress per delete. Residual: DW-16.
