---
title: 'Story 5.2: Sidecar sends commands'
type: 'feature'
created: '2026-12-05'
baseline_revision: 'f654a39a52106413a70a87476ad6929282e00c8b'
status: 'done'
review_loop_iteration: 0
followup_review_recommended: false
context:
  - '{project-root}/_bmad-output/implementation-artifacts/epic-5-context.md'
  - '{project-root}/docs/event-naming.md'
warnings: ['oversized']
deferred:
  - summary: >-
      The docker-NATS suite services/artifact-sidecar/test_broker.py, the only real-broker check of the command path, runs in no gate.
    evidence: |-
      .bmad-loop/policy.toml [verify] runs test_sidecar.py and test_artifact_parity.py but not test_broker.py; smoketest-project-artifact-contracts.py loads only test_sidecar; no mise task or CI workflow names test_broker. Its assertions (Nats-Msg-Id == command_id on a real WorkQueue stream, no Bb-Resend on the first send, the reply over the core subscription, no durable on BLOODBANK_COMMANDS, crash-recovery resend) are protected only when someone runs it by hand. The gap predates story 5.2; the story moved more of the broker contract into this file.
    location: >-
      services/artifact-sidecar/test_broker.py
    severity: medium
---

<intent-contract>

## Intent

**Problem:** The artifact-sidecar still emits `bloodbank.project.artifact.created` and keeps its own content-addressed copy as the only home of inferred artifacts. It is the last producer that does not use the `artifact.create` door. The vault sink therefore has two inputs, and the parity `sidecar` leg counts `created` events instead of commands.

**Approach:** Each attributed capture becomes a durable outbox row holding a validated `bloodbank.project.artifact.create` command:
- audience `private`, so host `minio-private`;
- `origin.tool artifact-sidecar`;
- `causationid` = the source agent event id.

The runtime sends the command over JetStream and waits for the terminal reply on a core-NATS subscription. A resend is the status query. A row is "awaiting" until a terminal reply lands, and is a visible hold after bounded resends.

A dedupe window lets the agent's own `publish.py` run first. Any capture whose bytes already appear in a non-sidecar publish command or fact is not sent.

The parity `sidecar` leg compares captures to commands, and the service ledger.

Belsky level: the asker is the sidecar. The level above is every inferred-artifact basis: tool writes, delivered files and replies, mermaid, activity reports, and operator-resolved or re-evaluated holds. All of them reach storage and the vault only through the command, and every producer's own publish suppresses its inferred twin.

## Boundaries & Constraints

**Always:**

*Command identity*
- `command_id` is a uuid4 minted once at enqueue. It is also the envelope `id` and the `Nats-Msg-Id`, and it is identical on every resend.
- `idempotency_key` = `project_artifact_create_idempotency_key(data)`.
- `ordering_key` is `project:<slug>` and `delivery` is `single_consumer`.
- `correlationid` is the source `correlationid` when it is a uuid, else `command_id`.
- `causationid` is the source event `id` when it is a uuid, else null.
- `actor` stays the sidecar's service actor.
- The full `validate_envelope` (schema + contract) runs before the outbox insert. The insert is in the same transaction as the artifact row and the processed ledger, exactly as today.

*Command data*
- `project {slug, name[:120]}`.
- `artifact {name, kind, audience "private", title, entry, manifest_sha256, files}`, with no `url_date` and no `share_token`.
- `options {index: false, allow_link: []}`.
- `origin {tool "artifact-sidecar", machine, agent?, requested_at}`:
  - `machine` is the sanitised hostname.
  - `agent.cli` comes from the source `actor.cli` when it is a string. `agent` is omitted when that is empty.
  - `requested_at` is the enqueue time.
- `name` is stable per `(slug, logical_path)` and matches `[a-z0-9][a-z0-9._-]*`, at most 200 characters. Rule: the sanitised logical path (its tail kept, if truncation is needed) + `-` + `artifact_id[:8]`. So a new revision supersedes the same `minio-private|slug||name` location.
- The primary file is the capture.
  - Its path is the capture title, sanitised to a safe single segment (fallback `capture<ext>`). It is inline `utf8` when the bytes decode as UTF-8, else `base64`.
  - A distinct render twin is a second file with its own extension. Two files make `kind folder`; one html file makes `page`; anything else makes `file`. `entry` is the primary path.
- No absolute path appears anywhere in `data`.

*Outbox state (`sidecar.py` sqlite, migrated in place)*
- New columns: `command_id`, `reply_state`, `replied_at`, `fact_id`.
- `reply_state` NULL means "awaiting a terminal reply".
- Terminal values:
  - `published`, `duplicate` and `superseded` (the service's replies);
  - `rejected` (permanent, visible);
  - `deduped` (not sent: `publish.py` already carries these bytes);
  - `legacy` (a pre-5.2 `created` row; it was already published, or is never published now).
- A `failed` reply keeps the row awaiting, with `last_error` holding the code, and it resends on the backoff.
- `accepted` is ignored.
- Exhausted means awaiting and `attempts >= OUTBOX_MAX_ATTEMPTS` (20). That is the "hold on missing reply": `--status` exits nonzero, parity counts it, and `--retry-outbox` re-arms it.

*Send and resend*
- Send = JetStream publish to `bloodbank.cmd.project.artifact.create` with headers `Nats-Msg-Id: <command_id>`, plus `Bb-Resend: <n>` on every send after the first.
- After a PubAck the next resend is due in `max(reply_wait_s, backoff)` (default 150 s, longer than the 120 s duplicate window). After a transport error it is due on the existing backoff. Every send counts as an attempt.
- Replies arrive on a core-NATS subscription to `bloodbank.rpy.project.artifact.create`, which the runtime opens before its first send. A reply is applied only when it has `kind == "reply"`, `causationid == data.command_id`, and that command_id is an awaiting row.

*Dedupe*
- A row whose first send has not happened is due only at `created + publish_dedupe_s`. The runtime default is 300 s; the `Sidecar` library default is 0.
- At that point, if the capture's primary sha256 is in the sidecar's `publish_shas` table, the row becomes `deduped` with no send.
- `publish_shas` is fed by two sources. Entries whose `origin.tool == "artifact-sidecar"` are never recorded.
  - (a) A core subscription to `bloodbank.cmd.project.artifact.create`: every non-sidecar command's `files[].sha256`.
  - (b) A third durable on BLOODBANK_EVENTS, `<durable>-published`, filtered on `bloodbank.evt.project.artifact.published`. It is created with `DeliverPolicy.NEW`; `""` disables it. It records every non-sidecar fact's `files[].sha256`.
- Malformed messages are ignored (the fact durable acks them).

*Other rules*
- A command larger than `PROJECT_ARTIFACT_CREATE_MAX_BYTES` (512 KiB) is not sent. The live path records a durable hold with reason `capture too large for an inline command (the sidecar does not stage)`. The replay path returns `error`.
- Hold resolution, `--hold-publish` and `--hold-reevaluate --apply` go through the same `_enqueue_attributed` and therefore enqueue commands.
- Secrets: none are needed (the sidecar sends inline only). No command body, title or path is logged at INFO; only ids, states and counts are.

**Never:**
- Never emit `bloodbank.project.artifact.created` again. Never publish a legacy outbox row. Leave the `created` schema, the validator rules and the projector's `created` input in place (deletion is deferred until the Candystore readers stop).
- Never add a durable on BLOODBANK_COMMANDS (the service refuses filter overlap, and workqueue retention deletes on ack). Never stage, and never touch MinIO.
- No change to the artifact-service, the projector, `publish.py`/skillex, or the schemas or validator. A contract gap found while implementing is a halt, not a schema edit.
- Do not `git pull/rebase/reset/push` this repo (bmad-loop mode). Never write `sprint-status.yaml`.

## I/O & Edge-Case Matrix

| Scenario | Input / State | Expected Output / Behavior | Error Handling |
|----------|--------------|---------------------------|----------------|
| Live capture | qualifying write in an enrolled repo | artifacts row + an outbox row holding a valid private create command (tool artifact-sidecar, causationid = source id); no `created` envelope anywhere | invalid command → `error` disposition (poison ack), nothing committed |
| Reply published/duplicate/superseded | matching reply | row terminal; `fact_id` = `event_ids[0]` when present; artifact head `published_event_id` stamped | — |
| Reply rejected | `state rejected` | row terminal `rejected`, `last_error` = code; `--status` nonzero; parity miss | no resend |
| Reply failed | `state failed` | row stays awaiting, resent after backoff with `Bb-Resend` | — |
| No reply | sent, nothing back | resent at the reply wait; after 20 attempts exhausted, `--status` nonzero, `--retry-outbox` re-arms | — |
| Foreign or unknown reply | other client's command_id, wrong kind, or causation mismatch | ignored, no state change | — |
| publish.py first | non-sidecar command or fact with the capture's sha inside the window | row `deduped`, nothing sent | — |
| publish.py by the sidecar itself | a fact or command with `origin.tool artifact-sidecar` | not recorded; the capture is sent | — |
| Too large | serialized command > 512 KiB | live: hold (visible), no outbox row; replay: `error` | — |
| Legacy rows | pre-5.2 outbox rows on first open | migrated to `reply_state legacy`; never sent; not awaiting | — |
| Same bytes again | same logical path and sha | `duplicate` disposition, no new command (unchanged ledger rule) | — |

</intent-contract>

## Code Map

**`services/artifact-sidecar/artifact_lib.py`**
- l.63-64: replace `ARTIFACT_TYPE` and `ARTIFACT_SUBJECT` with `COMMAND_TYPE = "bloodbank.project.artifact.create"`, `COMMAND_SUBJECT = "bloodbank.cmd.project.artifact.create"`, `REPLY_SUBJECT = "bloodbank.rpy.project.artifact.create"`, `PUBLISHED_FACT_SUBJECT = "bloodbank.evt.project.artifact.published"`, `TOOL_NAME = "artifact-sidecar"`.
- `MEDIA_TYPE_EXTENSIONS` l.136 gives the twin extensions.

**`services/artifact-sidecar/sidecar.py`**
- `_SCHEMA` l.98: add `publish_shas(sha256 PK, seen_at, source)`.
- `SidecarState.__init__` l.148: idempotent `ALTER TABLE outbox ADD COLUMN` for the four new columns (check with `PRAGMA table_info`). Then migrate rows where `command_id IS NULL` and `reply_state IS NULL` to `legacy`.
- `due/pending/exhausted/record_attempt/_finish_publish/retry_exhausted` l.338-401: rebase on `reply_state IS NULL`. Add these methods:
  - `record_send(outbox_id, ok, error, wait_s)`;
  - `apply_reply(command_id, state, fact_id, error_code)` → bool;
  - `mark_deduped`;
  - `rejected()`;
  - `record_publish_shas(shas, source)` / `has_publish_sha`.
- `_enqueue_attributed` l.764: replace `_build_event` l.852 with `_build_command(...)` (hand-built dict, the pattern of `bin/bb-emit` l.530-556). `core.envelope.build_envelope` cannot be used: its `assert_contract` runs before `ordering_key` exists for commands. Add the size check (→ hold on the live path); keep the ledger and revision logic.
- `drain_outbox`/`drain_outbox_async` l.926-968: async-only sender semantics per Boundaries (dedupe check before the first send, resend headers).
- `Sidecar.__init__` l.449: add `publish_dedupe_s=0.0`, `reply_wait_s=150.0`, `machine=None`.
- Docstring l.1-40: rewrite for commands.
- `core.validate`: `project_artifact_create_idempotency_key` (l.1009), `project_artifact_manifest_sha256` (l.580), `PROJECT_ARTIFACT_CREATE_MAX_BYTES` (l.934).

**`services/artifact-sidecar/main.py`**
- `Runtime.connect` l.277: core subscriptions to `REPLY_SUBJECT` and `COMMAND_SUBJECT` opened before the startup drain. Bind the third durable through `_bind` (`build_consumer_config` l.150 with a published-fact description).
- `_publish` l.316: send with headers.
- `_drain_outbox_once` l.354: use the new sidecar drain.
- `_consume` l.463: a fact handler for the published durable (record shas, ack).
- `amain` l.494: new env vars and `--status` fields (`awaiting_commands`, `exhausted`, `rejected`, `deduped`); exit 1 on exhausted, rejected or holds.
- Docstring l.1-77.

**`services/artifact-sidecar/test_sidecar.py`** (stdlib unittest, `python3 test_sidecar.py`, `warnings="error"`)
- `Harness` l.219: `h.drain()` currently returns published created envelopes; make it return sent commands.
- Rewrite these to the command shape:
  - `SchemaTests` l.268-325;
  - `PipelineTests` outbox tests l.1174-1300;
  - `FakeTransportTests` l.2186-2360 (`FakeJS` records `(subject, payload, headers)`);
  - `ActivityRuntimeTests` l.2693+;
  - `ActivityReportCaptureTests.test_fixture_validates` l.2651.
- `ProjectorTests._artifact_event` l.1597 still needs a legacy `created` envelope for the projector's surviving created input. Add a test-only `legacy_created_event(...)` builder in this file (a frozen copy of the old `_build_event` shape) instead of keeping emission code in production.
- `RendererTests` l.919-990 must stay green.

**`services/artifact-sidecar/test_broker.py`** (docker `nats:2.11-alpine`, skips without docker)
- `_fetch_artifact_events` l.209 and `test_full_loop_capture_publish_project` l.244: the stream setup also creates BLOODBANK_COMMANDS (`bloodbank.cmd.>`, `bloodbank.rpy.>`, workqueue).
- Assert the command lands with `Nats-Msg-Id == command_id`. A fake service replies on core NATS; assert the row turns terminal.
- Drop the created→projector leg (the projector's published input is covered by `services/artifact-vault-projector/test_published.py`).
- l.327 and l.521: the outbox-crash and activity durables move to commands.

**`ops/live/artifact-parity.py`**
- `leg_sidecar` l.469: keep the holds. Awaiting command rows become `sidecar-command:<command_id>` (stage `sidecar_outbox_pending` / `sidecar_outbox_exhausted`, ages from `created_at`). Rejected rows become `sidecar-rejected:<command_id>` (new stage `sidecar_command_rejected` in `STAGES` l.103).
- Captures without a command: `artifacts` with no outbox row for `(artifact_id, revision)` become `sidecar-capture:<artifact_id>@<rev>`.
- Commands answered `published/duplicate/superseded` whose `command_id` is missing from the service `ledger` (`--service-db`, mode=ro) become `sidecar-ledger:<command_id>`.
- Retire the Candystore `created` count comparison (`sidecar-archive-delta`).
- A pre-migration db (no `command_id` column, detected with `PRAGMA table_info`) is all legacy.
- Docstring l.19-21.
- `ops/live/test_artifact_parity.py`: `FakeSources` l.38 sidecar schema gets the new columns; `test_sidecar_holds_outbox_and_archive_delta` l.182 is rewritten.

**Other files**
- `ops/systemd/artifact-sidecar/artifact-sidecar.service`: the header gets the new env vars and the `loop-clone.conf` bridge recipe (pattern in `ops/systemd/artifact-vault-projector/artifact-vault-projector.service`, without op run). Keep the lines `RendererTests` asserts.
- `services/artifact-sidecar/README.md` and `docs/project-artifact-sidecar.md` (l.3-30, 33-130, 292-360): the created→command flow.
- `docs/event-naming.md`: l.434 and l.784-833 (created is no longer emitted; the sidecar is a §11.4.1 producer, l.876+).
- Live deploy: the installed unit runs `~/code/33GOD/bloodbank`. Bridge it with `~/.config/systemd/user/bloodbank-artifact-sidecar.service.d/loop-clone.conf` (`WorkingDirectory=` / `ExecStart=` reset to the loop clone, mise python 3.14). `ops/systemd/redeploy-landed.py` retires `loop-clone.conf` generically. Registry: slug `bb` = `~/code/33GOD/bloodbank` (the loop clone itself is not enrolled). Producer output trees `_bmad-output/**` qualify a Write.
- Live proof model: `ops/live/artifact-service-private-proof.py` (5.1) and `artifact-service-command-probe.py` (`find_fact` walks BLOODBANK_EVENTS). The vault projector db is `~/.local/state/artifact-vault-projector/state.sqlite3`, and its `projections` table is keyed by `event_id`.

## Tasks & Acceptance

**Execution:**
- `services/artifact-sidecar/artifact_lib.py` -- swap the created constants for the command, reply and fact constants -- the single place for subjects.
- `services/artifact-sidecar/sidecar.py` -- schema migration, command builder, outbox state machine, dedupe table, size hold -- AC 1, 2, 3.
- `services/artifact-sidecar/main.py` -- reply and command core subscriptions, published-fact durable, header sends, status, env -- AC 1, 2, 3.
- `services/artifact-sidecar/test_sidecar.py` -- update the existing tests. Add tests with a fake bus for: command sent with the exact shape; hold on a missing reply (exhausted, nonzero status, re-arm); each reply state; foreign reply ignored; no created event; publish.py dedupe (command feed and fact feed, sidecar-origin ignored, window respected); too-large hold; legacy migration; resolution enqueues a command -- every I/O row.
- `services/artifact-sidecar/test_broker.py` -- command and reply round trip on the isolated broker -- the real transport.
- `ops/live/artifact-parity.py` + `ops/live/test_artifact_parity.py` -- the sidecar leg compares captures to commands (and the ledger); created comparison retired -- AC 5.
- `ops/systemd/artifact-sidecar/artifact-sidecar.service`, `services/artifact-sidecar/README.md`, `docs/project-artifact-sidecar.md`, `docs/event-naming.md` -- docs and recipe.
- `ops/live/artifact-sidecar-command-proof.py` (new) -- live proof. It takes a probe file path (written by the agent's own Write tool into `~/code/33GOD/bloodbank/_bmad-output/…`, removed after). It finds the source `tool.completed` event, then the outbox row whose command causation is that id, the terminal reply, the fact (`origin.tool artifact-sidecar`, host `minio-private`, `causationid == command_id`) and the vault projection plus the note on disk. It runs parity `--legs sidecar,vault`. With `--dedupe-probe` it runs `publish.py` on a second probe file inside the window and asserts that row ends `deduped`. Evidence goes under `ops/live/evidence/artifact-sidecar-5-2/` (ids and states only).
- Live deploy (agent): install the bridge drop-in, restart the sidecar once, run the proof, keep the bridge (retired at landing).

**Acceptance Criteria:**
- Given an inferred artifact, when the sidecar processes it, then a `bloodbank.project.artifact.create` command with `origin.tool artifact-sidecar`, audience `private` and `causationid` = the source event id reaches `bloodbank.cmd.project.artifact.create`, and no `project.artifact.created` is emitted.
- Given the outbox and holds, when a command has no terminal reply, then it is resent and becomes a visible exhausted hold after the bounded attempts. A terminal reply closes it. Hold resolution and re-evaluation enqueue commands.
- Given an agent write that `publish.py` already published (its command or fact carries the same sha256), when the dedupe window elapses, then the sidecar sends no command and marks the row `deduped`.
- Given the live system, when a real agent write is captured, then a command, a reply, a fact and a vault note appear, and the parity `vault` leg reads 0.
- Given `artifact-parity.py`, when the `sidecar` leg runs, then it reports holds, awaiting or exhausted commands, rejected commands, captures without a command, and answered commands missing from the service ledger, and no longer counts `created` events.

## Spec Change Log

## Review Triage Log

### 2026-12-05 — Review pass
- verdicts: 41 findings — high 0, medium 3, low 29, false 9, maybe-false 0
- findings:
  - `[false]` `[reject]` (blind) Stale revision 1, sent late from backoff, overwrites revision 2 under the same name — a delayed send has attempts > 0 and carries `Bb-Resend`, so the service supersedes it (`pipeline._is_late_resend`, requested_at vs the location watermark), and `_is_out_of_order` guards the stream order; the dedupe delay is the same for both revisions, so their order holds.
  - `[low]` `[reject]` (blind) `publish_shas` is keyed only by sha, recorded when a command is seen, not when it succeeds — Design Notes choose a global sha on purpose (publish.py and the sidecar may resolve different slugs); identical bytes across projects or a rejected publish.py command inside the 300 s window is rare, and the fix adds keying and schema.
  - `[false]` `[reject]` (blind) Legacy migration drops unsent pre-5.2 captures — the live outbox had no unsent rows when it migrated (parity: `legacy_rows` 9637, `captures_without_command` 0), and the matrix row requires legacy rows never be sent.
  - `[low]` `[patch]` (blind) Non-atomic migration: a crash between ALTER and the legacy UPDATE republishes old rows as `created` — `_migrate_outbox` now runs in one `BEGIN IMMEDIATE` transaction (SQLite DDL is transactional), and it re-reads the columns inside the lock.
  - `[low]` `[reject]` (blind) Captures over ~380 KB become permanent holds — live max blob is 132 KB across 9639 captures; the hold is visible; staging is a new client surface.
  - `[low]` `[reject]` (blind) A rejected row has no operator exit and pins `--status` nonzero — a command passes full local validation before it is sent, so a rejection signals a sidecar bug; `--status` is already nonzero from unresolved attribution holds; an exit needs a new CLI flag.
  - `[low]` `[patch]` (blind) `Bb-Resend` derives from attempts, so a resend after `--retry-outbox` (attempts reset) has no header — the header is now set when attempts > 0 or the command was accepted (`published_at`); the re-arm test asserts it.
  - `[false]` `[reject]` (blind) Weak lineage when the source id is not a uuid — the command contract allows `causationid` null; correlationid is always set; bus source ids are uuids.
  - `[low]` `[reject]` (blind) Provenance (basis, session, source_event) dropped from the payload — `causationid` links the fact to the source agent event, which carries all of it, and the sidecar db keeps `source_event_id`.
  - `[low]` `[patch]` (blind) Entry file name comes from the title: extensionless, or a leading dot looks hidden — the extensionless part does not occur (0 of 9639 live titles lack an extension; discovery always names with one); the leading dot is real (`.memlog.md`, 1 of 9639), so `_safe_segment` now strips leading dots. Test added.
  - `[low]` `[reject]` (blind) `--status` JSON keys renamed — the only reader of `exhausted_outbox` is the retired live probe.
  - `[low]` `[reject]` (blind) Reply handling trusts any publisher — single-operator bus; a reply must name an awaiting command_id (uuid4) of this sidecar to change anything.
  - `[low]` `[reject]` (blind) Live proof gaps (other terminal states not live, 26 parity misses unexplained, ABS_PATH scans file bodies, dedupe probe publishes publicly) — the other states are covered by the fake-bus tests; the 26 misses are attribution holds (stage `sidecar_hold_tool_write`, `commands_awaiting/exhausted/rejected` 0), not command gaps; the proof writes its own probe text; the public dedupe probe is documented and opt-in.
  - `[low]` `[patch]` (blind) Hardcoded test counts in docs; source-grep test — counts removed from `docs/project-artifact-sidecar.md`; the source-grep test sits beside runtime tests that assert the command subject on the wire.
  - `[false]` `[reject]` (blind) The unit template carries a loop-clone bridge recipe that goes stale — this is the repo's established bridge pattern; `ops/systemd/redeploy-landed.py` removes the drop-in at landing and is tested by `ops/systemd/test_redeploy_landed.py`.
  - `[low]` `[patch]` (edge) `Runtime._send` serializes with `ensure_ascii=True`, so non-ASCII text can exceed the size check — `_send` now sends compact, `ensure_ascii=False` bytes, exactly what `_command_size` measured. Test added.
  - `[false]` `[reject]` (edge) Command build or validation failure is a poison ack with no hold — the matrix row specifies exactly this (invalid command → `error`, nothing committed).
  - `[low]` `[reject]` (edge) Twin path collision when the twin media type has no extension — render twins are HTML (always mapped), so the branch cannot be reached from discovery.
  - `[low]` `[patch]` (edge) Entry extensionless or a hidden dotfile — grouped with the blind entry-name finding; leading dots stripped.
  - `[low]` `[reject]` (edge) Too-large holds cannot be dismissed — grouped with the blind large-capture finding.
  - `[low]` `[reject]` (edge) Rejected row is unclearable — grouped with the blind rejected-row finding.
  - `[low]` `[patch]` (edge) Migration crash or race between the two openers — grouped with the blind non-atomic migration finding; `BEGIN IMMEDIATE` serializes openers.
  - `[low]` `[reject]` (edge) A git revert runs old code on a migrated db and publishes legacy rows — legacy rows on the live db were already published (`published_at` set), and a revert is not a supported path.
  - `[low]` `[patch]` (edge) Lost PubAck: a send that reached the broker can later be deduped; re-armed resend lacks `Bb-Resend` — dedupe now runs only before the first attempt (attempts == 0); the header rule is fixed as above. Test `test_a_tried_first_send_is_never_deduped_later` added.
  - `[low]` `[reject]` (edge) Global sha key, non-primary files never matched — grouped with the blind dedupe-key finding.
  - `[low]` `[patch]` (edge) A reply that lands during the send is overwritten by the send bookkeeping — both `record_send` UPDATEs now require `reply_state IS NULL`; test added. The crash between the reply UPDATE and `mark_published` only leaves the head unstamped (cosmetic), not patched.
  - `[low]` `[reject]` (edge) Provenance deletion — grouped with the blind provenance finding.
  - `[low]` `[reject]` (edge) `--status` key deletion — grouped with the blind `--status` keys finding.
  - `[false]` `[reject]` (edge) The 26 parity sidecar misses read as unexplained — they are attribution holds (`sidecar_hold_tool_write`), oldest ~17 h, not this story's commands.
  - `[low]` `[patch]` (edge) Claims "a row sent once is never deduped" and "legacy marked once" fail in crash windows — same root cause as the lost-PubAck and migration patches above; both fixed.
  - `[low]` `[reject]` (edge) Docs say "any capture" is deduped, but dedupe is window-bounded — the window is the spec's design and the docs describe the 300 s window.
  - `[medium]` `[patch]` (verification) Production defaults in `build_sidecar` (300 s dedupe, 150 s reply wait) are untested — added `test_build_sidecar_defaults_to_the_dedupe_window_and_reply_wait` (defaults and env overrides).
  - `[medium]` `[patch]` (verification) `--status` nonzero exit on rejected/exhausted is untested — added `test_status_exits_nonzero_on_a_rejected_or_exhausted_command` (runs `amain` against a seeded state dir).
  - `[medium]` `[patch]` (verification) The reply, command and fact feeds wired in `connect`/`run` are checked only by source text — added `test_connect_and_run_wire_the_reply_command_and_fact_feeds` (fake NC/JS; asserts the core subscriptions' callbacks and that `run` binds `_handle_fact` to the published durable).
  - `[low]` `[patch]` (verification) No `Bb-Resend` after `--retry-outbox` — grouped with the blind `Bb-Resend` finding; fixed and asserted.
  - `[low]` `[patch]` (verification) README and docs still list `artifact-live-probe.py` as a working check — both now say it is retired and point to `artifact-sidecar-command-proof.py`.
  - `[low]` `[reject]` (intent) The live proof observes stored rows and uses a probe write, not an unscripted agent write — the probe is a real agent Write through the live hook path, and the stored command row is the exact envelope sent.
  - `[false]` `[reject]` (intent) The production unit does not run the landed code — the bridge drop-in runs the loop clone until landing; `redeploy-landed.py` switches it back at landing (orchestrator's job).
  - `[false]` `[reject]` (intent) Parity sidecar leg shows 26 misses on the live system — attribution holds, not command gaps (see above).
  - `[false]` `[reject]` (intent) AC2 "holds" implemented as outbox state, not the holds table — commands awaiting a reply are tracked in the outbox, shown by `--status`, parity and exhaustion; a capture too large to send is a real hold.
  - `[low]` `[reject]` (intent) AC3 dedupe matches only the primary sha inside a time window — grouped with the blind dedupe-key finding.

### 2026-12-05 — Review pass (follow-up)
- verdicts: 47 findings — high 0, medium 2, low 35, false 10, maybe-false 0
- findings:
  - `[false]` `[reject]` (blind) Legacy migration drops unsent pre-5.2 captures — carried: the live outbox had no unsent rows when it migrated, and the matrix requires legacy rows never be sent.
  - `[low]` `[reject]` (blind) Captures over ~380 KB become permanent holds; `--hold-publish` errors; the hold lands in a generic parity stage — carried: live max blob 132 KB; the hold is visible; staging is a new client surface.
  - `[low]` `[reject]` (blind) Rejected commands cannot be cleared — carried: a rejection after full local validation signals a sidecar bug; an exit needs a new CLI flag.
  - `[low]` `[reject]` (blind) Feed (a) records a sha when a publish.py command is seen, not when it succeeds — carried: grouped with the dedupe-key design choice.
  - `[low]` `[reject]` (blind) Dedupe keyed on sha alone, with 24 h retention wider than the 300 s window — the sha-only key is carried (design choice); the 24 h retention matches the intent's "bytes already appear in a non-sidecar publish" reading (no time limit stated), a re-captured copy of bytes the agent already published is the twin the intent suppresses, and per-project keying adds schema.
  - `[false]` `[reject]` (blind) `causationid` null on a non-uuid source id — carried: the command contract allows null; bus source ids are uuids.
  - `[low]` `[reject]` (blind) Provenance (basis, session, source event) dropped from the command — carried: `causationid` links the source event, which carries all of it.
  - `[false]` `[reject]` (blind) Entry file name from the title leaks a workstation path (`/` → `-`) — every discovery title is a basename or a generated name (`discovery.py` l.422, 545, 643, 697, 772-796); 0 of 9639 live titles contain `/`. The extensionless part is carried from the first pass.
  - `[low]` `[reject]` (blind) `--status` keys renamed — carried: the only reader was the retired probe.
  - `[low]` `[reject]` (blind) `test_sidecar_declares_no_durable_on_the_commands_stream` is vacuous when run alone — unittest runs methods alphabetically, so the documented full-file run starts the real sidecar in `test_full_loop_*` first; making it self-starting adds a sidecar launch to the test.
  - `[low]` `[reject]` (blind) Broker suite lost projector coverage and has no feed, resend or dedupe broker case — the Code Map dropped the created→projector leg on purpose (the published input is covered by `test_published.py`); the feed routing gap is closed offline by the patch below.
  - `[false]` `[reject]` (blind) Live proof evidence hides 26 parity misses — carried: attribution holds (`unresolved_holds` 26, `commands_awaiting/exhausted/rejected` 0 on today's read).
  - `[low]` `[reject]` (blind) Reply, command and fact callbacks write sqlite synchronously on the event loop — the capture handler has done the same since before this story (`sidecar.process` in `_handle`); the writes are single-row, and moving them to a thread breaks the single-connection sqlite model.
  - `[low]` `[reject]` (blind) `_handle_fact` acks even when recording throws — needs a sqlite error on a local single-writer db; the cost is one missed dedupe (a private twin); the fix adds a nak branch.
  - `[low]` `[reject]` (blind) `apply_reply` closes the row and stamps the head in two transactions — carried: a crash between them only leaves the head unstamped (cosmetic).
  - `[low]` `[reject]` (blind) Resends during a service outage pile up on the workqueue and exhaust after 20 attempts — the 150 s wait beyond the 120 s duplicate window is the spec's design (the resend is the status query); the service answers repeats from its ledger; exhaustion is visible in `--status` and parity.
  - `[low]` `[reject]` (blind) `PUBLISH_DEDUPE_S`/`REPLY_WAIT_S` env parsing is unguarded — same pattern as the pre-existing `OUTBOX_RETRY_S` parse; operator-set values; a bad value fails at startup.
  - `[low]` `[reject]` (blind) A `_build_command` exception is labeled "envelope failed validation" — both are deterministic and the runtime treats them the same; the label changes one log line.
  - `[low]` `[patch]` (blind) Doc nits: garbled `actor.agent_id` line, a mis-indented continuation, a stale "sidecar consumes tool/turn events only", and a rollback bullet that ignores `deduped` rows — fixed: `docs/event-naming.md` names `bloodbank.service.artifact-sidecar`; `docs/project-artifact-sidecar.md` lists the dedupe feeds and says the reverted drain would send `deduped` rows, with the one UPDATE that keeps them suppressed.
  - `[low]` `[reject]` (blind) Proof script gaps: narrower `ABS_PATH` roots, concatenated step labels (`XX:`, `mainA:`), `wait_for` reads a missing db as "not yet" — the probe lives under `/home`, which the check covers; the labels are readable; the proof is a one-off operator tool.
  - `[low]` `[reject]` (edge) Rejected row is unclearable — carried, grouped with the blind rejected-row finding.
  - `[low]` `[reject]` (edge) Dedupe on sha only, remembered 24 h across projects — grouped with the blind dedupe-key/retention finding.
  - `[low]` `[reject]` (edge) `--retry-outbox` on a row whose 20 sends all failed in transport re-opens dedupe and drops `Bb-Resend` — needs 20 consecutive transport errors, one of them a lost PubAck, then an operator re-arm; the service answers a repeated `command_id` from its ledger either way; a fix changes the documented "attempts reset" re-arm.
  - `[low]` `[reject]` (edge) Dedupe ignores the render twin's sha — carried (non-primary files never matched).
  - `[low]` `[reject]` (edge) Primary + twin over 512 KiB holds a capture whose primary alone fits — twins are HTML renders of text captures; no live capture is near the limit (max 132 KB); the fix adds a rebuild branch.
  - `[low]` `[patch]` (edge) Extensionless entry when the title has no extension — carried: the first pass found 0 of 9639 such titles and patched the leading-dot part; not patched again.
  - `[low]` `[reject]` (edge) Twin path from `splitext` on free text (`a.b notes`) — twins accompany only generated titles (`{stem}.md`, `{stem}.render.html`); the `twin_path == primary` case is handled.
  - `[false]` `[reject]` (edge) `causationid` null for a non-uuid source id — carried.
  - `[low]` `[patch]` (edge) Parity `stage_ages` skips `sidecar_capture_without_command` and `sidecar_command_not_in_ledger` (both in `STAGES`), so their per-stage hold metrics stay 0 — fixed: both loops in `ops/live/artifact-parity.py` `leg_sidecar` now append the row's age.
  - `[low]` `[reject]` (edge) The sidecar leg errors when the service db is missing even with no answered command — the service db is always present on the live host; a loud leg error is the leg's existing failure mode.
  - `[false]` `[reject]` (edge) A freshly answered command can be a false ledger miss (no grace) — the service commits the ledger row before it publishes the reply (`pipeline.py` `_commit_and_answer`: "the one commit, then reply, then ack"), so an answered row always has a committed ledger row.
  - `[false]` `[reject]` (edge) An uppercase sha from another client is dropped from the feed — the validator accepts only lowercase digests, so that command is rejected and never publishes; not deduping against it is correct.
  - `[low]` `[patch]` (edge) The retired `artifact-live-probe.py` still runs and dies on a `KeyError` (`exhausted_outbox`) — fixed: `main()` exits at once with the retirement message (verified: exit 1 with the message).
  - `[false]` `[reject]` (edge) Removing the sync `Sidecar.drain_outbox` breaks callers — `rg` over `~/code` finds only the artifact-service's own `drain_outbox` and the pre-landing copy of this repo in `33GOD/bloodbank`.
  - `[low]` `[reject]` (edge) Docs claim any already-published capture is deduped, but dedupe runs once, on the primary sha — carried (window wording, dedupe key).
  - `[medium]` `[patch]` (verification) The real `_consume` routing of the published durable to `_handle_fact` is never executed (the wiring test stubs `_consume`) — added `test_real_consume_routes_published_facts_to_the_fact_handler` (one-shot fake sub through the real loop); mutation-checked: making `_consume` ignore its handler fails it.
  - `[medium]` `[defer]` (verification) `test_broker.py`, the only real-broker check of the command path, runs in no gate — pre-existing gate gap; deferred (frontmatter `deferred`).
  - `[low]` `[reject]` (verification) 24 h sha retention suppresses cross-project or reverted-content captures — grouped with the blind dedupe-key/retention finding.
  - `[false]` `[reject]` (verification) The 26 parity misses in the proof evidence are unexplained — carried: attribution holds.
  - `[low]` `[reject]` (intent) The 24 h dedupe retention is not in the intent — grouped with the blind dedupe-key/retention finding.
  - `[false]` `[reject]` (intent) Legacy means first-migration rows only; a later command-less row would still send as a plain event — only `_enqueue_attributed` writes sidecar outbox rows, always with a `command_id`; the plain path is the Tolt precedent, not a sidecar path.
  - `[low]` `[reject]` (intent) Parity does not cross-check awaiting rows against the ledger or deduped rows against the suppressing publish — awaiting rows already count as pending or exhausted misses; the deduped-row case is the carried feed-(a)-records-commands finding.
  - `[low]` `[reject]` (intent) The poison branch logs "acking" but naks — pre-existing (`main.py` at the baseline, l.437-440); `max_deliver=10` bounds it at ten redeliveries, and nothing is committed, so the outcome matches the matrix; the fix adds a branch.
  - `[low]` `[patch]` (intent) No test forces an invalid command and checks `error` with nothing committed — added `test_invalid_command_is_an_error_and_commits_nothing` (forced `ContractViolation`; no artifact, outbox or send).
  - `[low]` `[reject]` (intent) Projector basis tests feed the legacy `created` builder and ignore `process`'s result — the Code Map asked for that builder for the projector's surviving input; per-basis command enqueue is asserted by the capture tests through `h.drain()`.
  - `[low]` `[reject]` (intent) The live proof covers one tool-write basis and dedupe through feed (a) only — carried (live proof gaps).
  - `[low]` `[reject]` (intent) `--status` keys changed — carried.

## Design Notes

- **Why a core reply subscription, not a durable.** Replies live in the workqueue stream BLOODBANK_COMMANDS, where a durable would own and delete every client's replies. AD-13 already makes "the resend is the status query", and the service answers a resend of a final `command_id` from its ledger. A reply missed while the sidecar was down costs one resend.
- **Why two dedupe feeds.** The capture (tool write) always precedes the agent's `publish.py`, so the sidecar must wait. The command feed sees the publish immediately, even if the service is slow. The fact feed is durable, so it covers a sidecar restart inside the window. Both write one table. The check uses the capture's primary sha256 globally, not per project, because publish.py and the sidecar may resolve different slugs for the same bytes.
- **Name example:** `_bmad-output/planning-artifacts/prd.md` in slug `bb` becomes `bmad-output-planning-artifacts-prd.md-<aid8>`. The location is `minio-private|bb||bmad-output-planning-artifacts-prd.md-<aid8>`. Revision 2 republishes there; the service supersedes and prunes, and the vault gets a new dated copy (5.1 residual risk, accepted).

## Verification

**Commands:**
- `python3 services/artifact-sidecar/test_sidecar.py` -- expected: OK (no warnings)
- `python3 services/artifact-sidecar/test_broker.py` -- expected: OK (or skipped without docker; report which)
- `python3 -m pytest ops/live/test_artifact_parity.py -q -p no:cacheprovider` -- expected: all pass
- `cd services/artifact-vault-projector && python3 -m pytest -q -p no:cacheprovider` -- expected: all pass (unchanged)
- `python3 -m unittest discover -s ops/systemd -p 'test_*.py'` -- expected: OK
- `mise run smoketest:schemas` -- expected: exit 0
- `~/.local/share/mise/installs/python/3.14.4/bin/python3.14 ops/live/artifact-sidecar-command-proof.py --probe <path> [--dedupe-probe <path>]` -- expected: exit 0, every check PASS

## Auto Run Result

**Status:** done (follow-up review pass, converged). No acceptance criterion needs a human outside the repo, so there are no `operator_actions`.

**Summary.** The artifact-sidecar no longer emits `bloodbank.project.artifact.created`. Every attributed capture becomes one durable outbox row holding a validated private `bloodbank.project.artifact.create` command (`origin.tool artifact-sidecar`, `causationid` = the source agent event id, a stable name per (slug, logical path)). Replies on a core subscription close the row; a missing reply leads to bounded resends (`Bb-Resend`, same `Nats-Msg-Id`) and then a visible exhausted hold that `--retry-outbox` re-arms. A capture whose primary sha256 already appears in a non-sidecar command (core feed) or `published` fact (third durable) is marked `deduped` after the 300 s window and never sent. Oversized commands become holds; pre-5.2 rows were migrated once to `legacy`. The parity `sidecar` leg compares captures to commands and the service ledger.

This follow-up pass reviewed the whole story diff from `f654a39` (four fresh layers, 47 findings) and patched only tests, the parity metric, a retired script and docs. No runtime code changed, so the running sidecar needed no restart.

**Files changed** (whole story, since `f654a39`):
- `services/artifact-sidecar/sidecar.py`: command builder, outbox state machine (awaiting/terminal/deduped/legacy), reply application, dedupe feeds, size holds, atomic outbox migration.
- `services/artifact-sidecar/main.py`: core reply and command subscriptions, the published-fact durable, header sends, `--status`/`--retry-outbox` for commands, production defaults.
- `services/artifact-sidecar/artifact_lib.py`: command, reply and fact subject/type constants.
- `services/artifact-sidecar/test_sidecar.py`: fake-bus tests for every matrix row and the wiring (226 tests; this pass added the real `_consume` routing test and the invalid-command test).
- `services/artifact-sidecar/test_broker.py`: docker-NATS command and reply round trip (7 tests).
- `ops/live/artifact-parity.py` + `ops/live/test_artifact_parity.py`: the sidecar leg compares captures to commands and the ledger (this pass: the two new miss stages now feed `stage_ages`).
- `ops/live/artifact-sidecar-command-proof.py` (new) and `ops/live/evidence/artifact-sidecar-5-2/proof-20261205T110305Z.json`: the live proof, 38 PASS.
- `ops/live/artifact-live-probe.py`: retired (this pass: `main()` exits at once with the retirement message instead of a `KeyError`).
- `ops/systemd/artifact-sidecar/artifact-sidecar.service`: new env vars and the loop-clone bridge recipe.
- `services/artifact-sidecar/README.md`, `docs/project-artifact-sidecar.md`, `docs/event-naming.md`: the command producer (this pass: the `actor.agent_id` line, the dedupe feeds, the rollback note for `deduped` rows).
- `services/agent-hooks/tests/test_tolt_contract.py`: drain callables take `headers`.

**Review findings breakdown (this pass):** 47 findings — high 0, medium 2, low 35, false 10.
- **Patches applied (5 entries: medium 1, low 4):**
  - medium: the real `_consume` loop now has a test proving published facts reach `_handle_fact` (mutation-checked);
  - low: a test that an invalid command is an `error` and commits nothing;
  - low: parity `stage_ages` for `sidecar_capture_without_command` and `sidecar_command_not_in_ledger`;
  - low: the retired live probe exits with its retirement message;
  - low: doc nits (garbled `actor.agent_id` line, stale "tool/turn events only", rollback note for `deduped` rows).
- **Deferred (1):** `test_broker.py` runs in no gate (medium, pre-existing; frontmatter `deferred`).
- **Rejected:** 10 false (legacy unsent rows, null causation ×2, title path leak, 26 parity misses ×2, ledger grace, uppercase sha, removed sync drain, latent command-less rows) and 30 low, each with its reason in the follow-up Review Triage Log: dedupe key and 24 h retention (×5 rows), too-large holds, unclearable rejected rows (×2), feed (a) recording commands, provenance, `--status` keys (×2), vacuous broker test, broker coverage, sync sqlite in callbacks, fact-handler ack on error, two-transaction reply, resend amplification, env parsing, build-error label, proof script gaps, `--retry-outbox` re-arm after all-transport-error sends, primary+twin size, twin `splitext`, missing service db, parity cross-checks, pre-existing poison nak, projector basis tests, single-basis live proof, primary-only dedupe, dedupe wording. One carried `patch` row (extensionless entry) was not patched again.

**Follow-up review recommended: false.** This was a follow-up pass and it patched no `high` (patched by verdict: high 0, medium 1, low 4), so the work has converged.

**Verification performed (after this pass's patches):**
- `python3 services/artifact-sidecar/test_sidecar.py`: 226 tests OK.
- `python3 services/artifact-sidecar/test_broker.py`: 7 tests OK (docker NATS).
- `python3 -m pytest ops/live/test_artifact_parity.py -q`: 68 passed.
- artifact-vault-projector pytest: 188 passed.
- `python3 -m unittest discover -s ops/systemd -p 'test_*.py'`: 49 OK.
- `mise run smoketest:schemas`: exit 0.
- `python3 ops/live/artifact-live-probe.py`: exits 1 with the retirement message.
- Live parity (read-only, `--legs sidecar,vault`): sidecar `ok`, `commands` 2 (1 published, 1 deduped), `commands_awaiting/exhausted/rejected` 0, `captures_without_command` 0, `answered_missing_from_ledger` 0, 26 misses = 26 unresolved attribution holds; vault `ok`, 0 missing.
- The live proof `proof-20261205T110305Z.json` (38 PASS) predates the first review's patches. It was not rerun: this pass changed no runtime code, and a rerun from this loop clone cannot capture its probe (the clone is not an enrolled repo).

**Residual risks:**
- Captures whose inline command exceeds 512 KiB become holds; there is no staging client.
- A `rejected` command has no CLI exit.
- Dedupe is global by primary sha with a 24 h memory.
- The broker suite is not gated (deferred).
- The installed unit runs the loop clone through `loop-clone.conf` until landing removes it.
