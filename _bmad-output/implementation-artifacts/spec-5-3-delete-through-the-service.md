---
title: 'Story 5.3: Delete through the service'
type: 'feature'
created: '2026-12-05'
baseline_revision: '36b9454e4a77338d16b4cb9940d314025098b104'
status: 'done'
review_loop_iteration: 0
followup_review_recommended: false
context:
  - '{project-root}/_bmad-output/implementation-artifacts/epic-5-context.md'
  - '{project-root}/docs/event-naming.md'
warnings: ['oversized']
deferred:
  - summary: >-
      An r2-video delete sent from a different project directory carries a deleted fact and reply whose artifact_id differs from the original published fact's.
    evidence: |-
      video.py takes the project slug from the current directory (video_project). The r2-video ledger location is name-only (`r2-video|<name>`), but artifact_id is uuid5 of the wire location, which includes the slug (contract.py:736-744). The delete still removes the right objects because the lock and head key on the name. Create from a second directory already has the same mismatch, so the root cause is the pre-existing r2-video identity model (story 3.x), not the delete path. Settle it by choosing one rule: make r2-video artifact_id name-only, or use the head's artifact_id in the deleted fact and reply.
    location: >-
      services/artifact-service/artifact_service/contract.py:736
    severity: low
  - summary: >-
      A minio-share delete sent under a different project than the share's create carries a deleted fact and reply whose artifact_id differs from the published fact's.
    evidence: |-
      The share ordering location is `minio-share|<token_sha>|<name>` (no slug), so the delete finds and removes the right share whatever project it names. But DeleteView.artifact_id is uuid5 of the wire location `minio-share|<slug>||<name>|<token_sha>`, which includes the slug. publish.py --delete takes the project from the current directory. This is the same pre-existing identity model as the r2-video item above (slug-free ordering location, slug-scoped artifact_id), on a second host. Settle it with the same one-rule choice for both hosts.
    location: >-
      services/artifact-service/artifact_service/contract.py:737
    severity: low
---

<intent-contract>

## Intent

**Problem:** Deleting an artifact still bypasses the door. `video.py --delete` lists R2 and deletes and purges with the shared R2 writer credential. No artifact on any MinIO host can be deleted except by a direct `mc rm`. Story 5.5 removes those write credentials from agent machines, which would leave every delete broken. Today the service also never learns about a delete, so the location head stays "live" and a republish of the same bytes is answered `duplicate` while the URL is a 404.

**Approach:** Add the AD-17 pair, the command `bloodbank.project.artifact.delete` (with its reply) and the fact `bloodbank.project.artifact.deleted`. The artifact-service handles it on the same durable, under the same location lock and watermark rule as create (AD-12). It removes the location's objects. For r2-video it also purges the Cloudflare edge, using a durable purge queue so a retry still purges. It then sets the tombstone, commits the fact through the outbox, and replies. `video.py --delete` becomes a thin client of the command.

Belsky level: the asker is `video.py --delete`. The level above is every artifact location on every host (`minio-projects`, `minio-share`, `minio-private`, `r2-video`). So the contract and the service serve all four hosts, and `publish.py --delete` is the thin client for the three MinIO hosts. Each client uses the generic delete helpers in `bus.py`.

## Boundaries & Constraints

**Always:**

*Command* (`kind command`, subject `bloodbank.cmd.project.artifact.delete`)
- The envelope rules are create's:
  - `id == command_id` (uuid4, stable across resends);
  - `delivery single_consumer`;
  - `ordering_key project:<slug>`;
  - `schemaref bloodbank.project.artifact.delete.v1`;
  - `dataschema apicurio://holyfields/bloodbank.project.artifact.delete/versions/1`;
  - `correlationid` is a uuid; `causationid` is null or a uuid.
- `data = {schema_version 1, project {slug, name≤120}, artifact {host, name, url_date?, share_token?}, origin {tool, machine, agent?, requested_at}}`. `additionalProperties` is false at every level.
  - `host` is one of `minio-projects | minio-share | minio-private | r2-video`.
  - `name` matches `[a-z0-9][a-z0-9._-]*` and is 1–200 characters.
  - `url_date` (`YYYY-MM-DD`) is required for `minio-projects` and refused on every other host.
  - `share_token` (`[0-9a-f]{16,64}`) is required for `minio-share` and refused on every other host.
  - `tool` is in `PROJECT_ARTIFACT_CREATE_TOOLS`.
- `idempotency_key = uuid5(PROJECT_ARTIFACT_PUBLISHED_NAMESPACE, f"{location}|delete|{origin.requested_at}")`, where `location = project_artifact_location(host, slug, url_date, name, sha256(share_token))`. The validator recomputes it, exactly as it does for create.
- The command is at most 512 KiB.

*Reply* (same type, `kind reply`, subject `bloodbank.rpy.project.artifact.delete`)
- `producer` and `service` are `artifact-service`, and `causationid == data.command_id`. The slug is the `ordering_key` bucket.
- `data = {schema_version, command_id, idempotency_key, state, artifact?, event_ids?, error?}`, with `state ∈ {deleted, absent, superseded, rejected, failed}`.
  - `artifact` is `{artifact_id, host, name, url_date?, share_token_sha256?, objects_deleted}`. It is required for `deleted`, `absent` and `superseded`.
  - `event_ids` is present exactly when the state is `deleted`.
  - `error` is present exactly when the state is `rejected` or `failed`; a `rejected` error has `retryable false`.

*Fact* (`kind event`, subject `bloodbank.evt.project.artifact.deleted`)
- `producer` and `service` are `artifact-service`, `actor` is the service actor, and `causationid` is the command_id.
- `id = uuid5(NS, f"{idempotency_key}|deleted")`.
- `data = {schema_version 1, project {slug, name}, artifact {artifact_id, name, host, url_date?, share_token_sha256?, objects_deleted}, origin {basis "artifact_service", tool, machine, agent?, deleted_at}}`.
- It carries no URL, no share token and no path.

*Service*
- One durable, `bloodbank-artifact-service`, now has `filter_subjects [create, delete]`. Plain `filter_subject` becomes drift and is updated at start. The overlap preflight checks both subjects. The runtime binds with `pull_subscribe_bind`. A delete goes to the fast lane.
- Delete path, under `_location(location)`:
  1. The final-row replay (byte-identical).
  2. An `r2-video` delete without a video sink is `rejected host_not_served`.
  3. `head = ledger.head(location)`. A late resend (`Bb-Resend` with `requested_at <` the watermark) or an out-of-order delivery (`seq < head_seq` and `requested_at <=` the watermark) is answered `superseded` and deletes nothing.
  4. Collect the keys.
     - MinIO hosts: `store.list_keys(host, prefix)`, keeping only keys under the prefix. The prefix is what `CommandView` uses: projects `<slug>/<date>/<name>/`, share `<token>/<name>/`, private `<slug>/<name>/`.
     - r2-video: the tokens are the name's ledger binding plus every token holding the page `<token>/<name>` (`VideoSink.find_tokens`). The keys are each whole `<token>/` prefix (the legacy semantics).
  5. r2-video only: insert every key's public URL into the ledger table `purge_queue(command_id, url)` before any delete.
  6. Delete the keys.
  7. r2-video only: purge the queued URLs of this command (pages first) with `ports.purger`. A purge failure is transient (nak), and the redelivery purges the still-queued URLs. Clear the queue only after a successful purge. Release the name's video-token binding.
  8. minio-projects with `objects_deleted > 0`: rewrite the hubs, best effort and serialized per project.
  9. Decide the state. It is `deleted` when `objects_deleted > 0` or a head with `deleted = 0` existed; otherwise it is `absent`.
  10. Write the location row.
      - Set `deleted = 1`.
      - `watermark = max(head watermark, requested_at)`.
      - `head_seq` is the maximum.
      - `artifact_id` is the head's artifact_id when a head exists, else `uuid5(NS, wire location)`.
      - `head_key` and `head_meta_sha256` are the head's, else the idempotency_key and `""`.
      - `head_fact_id` is NULL.
  11. ONE commit: the ledger row, plus the outbox fact (only for `deleted`), plus the location row. Then publish the reply, ack, and drain the outbox.
- The internal ordering location equals create's. Share is `minio-share|<token_sha>|<name>`, r2-video is `r2-video|<name>`, and every other host uses the wire location. So a delete and a create of one URL serialize on one lock and one watermark.
- Errors follow create's mapping:
  - A contract violation is `rejected contract_violation`.
  - A port failure naks with backoff.
  - Delivery 20 answers `failed retries_exhausted` and writes a dead-letter row.
  - Each of these is answered on the DELETE reply subject with the delete reply shape. `recover_ids` derives the delete key for a delete envelope.
- The `Bus` port takes an optional `subject`. Replies, replays and outbox facts are published on the envelope's own `subject`. A missing subject means the create defaults, so the existing fakes keep working.
- Metrics count `deleted` and `absent` (closed label set). `deleted` is a success state.

*Clients* (`~/code/skillex/all-skills/artifacts/scripts`, stdlib only)
- `bus.py` gains:
  - `build_delete_command(...)` plus `delete_self_check`;
  - the delete type, subject, reply subject and terminal states.
- The spool, send, resend and reply-wait paths use the subject of the command they carry. The reply subject comes from the command type. Every spool reader tolerates an entry without `artifact.files`.
- Spool entries are dropped on `deleted`, `absent` and `superseded`; `rejected` follows the existing `.rejected/` rule. The default reply timeout for a delete is 120 s; a timeout leaves the entry `pending` and spooled.
- `video.py --delete NAME_OR_TOKEN`, through the service (the default):
  - A token present in the read-only R2 listing resolves to its page's name. Anything else is `slug(target)`.
  - It sends host `r2-video` for the project video.py publishes under. It never touches R2 writes, deletes or purges.
  - The receipt is JSON: `{ok, state, command_id, name, objects_deleted}`.
    - `ok` is true for `deleted` and `pending`, and the exit code is 0.
    - `absent` exits 1 with `error "no published video matches <target>"`.
    - `rejected` and `failed` exit 1.
- `ARTIFACTS_VIA_SERVICE=0` keeps the legacy `cmd_delete` until story 5.5.
- `publish.py --delete NAME [--project P] [--date D] [--share-token T | --private]` derives the host: date-scoped `minio-projects` by default, `minio-share` with `--share-token`, `minio-private` with `--private`. It sends the command and prints the same receipt fields. It has no legacy path, and `--dry-run` prints the command summary without sending.

**Never:**
- The vault sink never deletes. A delete leaves the vault copy, the pointer note and the projection row (AD-16). The projector does not subscribe to `deleted`.
- Never delete a staged blob: ILM is the only reaper.
- Never emit `published` for a delete.
- Never put a token, URL or path in a delete fact. The reply carries `share_token_sha256` only.
- No change to the vault projector's code (tests only). No change to the sidecar. No change to the parity legs. No new durable on BLOODBANK_COMMANDS.
- Do not `git pull/rebase/reset/push` this repo (bmad-loop mode). Never write `sprint-status.yaml`. Commit and push skillex `all-skills` and the skillex pointer yourself, and never commit others' untracked files there.

## I/O & Edge-Case Matrix

| Scenario | Input / State | Expected Output / Behavior | Error Handling |
|----------|--------------|---------------------------|----------------|
| Delete a live page | head live, objects stored (minio-projects) | objects gone, hubs rewritten, head `deleted=1`, `deleted` reply with event_ids, one `deleted` fact, URL 404 | — |
| Delete a video | name bound to token T, plus an older token T0 holding `<T0>/<name>` | both prefixes deleted, URLs purged, binding released, `deleted` | purge fails → nak; redelivery purges the queued URLs and answers `deleted` |
| Nothing there | no head, no objects | `absent`, no fact, tombstone row written (watermark = requested_at) | — |
| Already deleted | head `deleted=1`, no objects | `absent`, no fact | — |
| Head live, objects gone | head `deleted=0`, storage empty | `deleted` with `objects_deleted 0` and a fact | — |
| Republish after delete | same bytes as the old head | `published` (applied), never `duplicate` (AD-5) | — |
| Create sent before the delete, delivered after | create `seq <` delete `head_seq`, `requested_at <=` watermark | create `superseded`, nothing written | — |
| Late delete resend | `Bb-Resend`, `requested_at <` watermark | `superseded`, nothing deleted | — |
| Resend of an answered delete | final row exists | stored reply byte-identical, no new delete or fact | — |
| Invalid delete | `url_date` on a share, a missing token, a bad key | `rejected contract_violation` on the delete reply subject | — |
| r2-video, no sink wired | — | `rejected host_not_served` | — |
| Client, service down | `video.py --delete` | `pending`, spooled, exit 0, resent on a later run | — |

</intent-contract>

## Code Map

**Contract**
- `services/agent-hooks/core/validate.py`
  - Type constants at l.375-378: add `PROJECT_ARTIFACT_DELETE_TYPE` and `PROJECT_ARTIFACT_DELETED_TYPE`.
  - `EVENT_ACTIONS` l.147-177: add `deleted`. `COMMAND_ACTIONS` l.179-188: add `delete`. The reply tense mirrors `COMMAND_ACTIONS` (l.306-334).
  - The §11.4.1 constants block l.934-962 is the model for the delete states and hosts.
  - New `project_artifact_delete_idempotency_key(data)` next to `project_artifact_create_idempotency_key` (l.1009).
  - New `_assert_project_artifact_delete` (command + reply), modelled on l.1145-1700. Reuse `_create_keys`, `_published_str`, `_create_uuid`, `_create_member` and the error rules.
  - New `_assert_project_artifact_deleted` (fact), modelled on `_assert_project_artifact_published` l.642-920 (producer must be the service, origin keys, machine).
  - Dispatch in `assert_project_invariants` l.1770: delete before the generic path (its reply has no `data.project`), and `deleted` after the slug rule.
- `schemas/bloodbank/project/artifact.delete.json` (new). It mirrors `artifact.create.json`: an `allOf` of the base, `if kind command` and `if kind reply`, with `$defs.command_data` and `$defs.reply_data`.
- `schemas/bloodbank/project/artifact.deleted.json` (new). It mirrors `artifact.published.json`.
- `_schema_path_for` (validate.py l.2277) already maps these. `compose/nats/streams.json` already covers the subjects (no change).
- Fixtures go in `services/agent-hooks/tests/fixtures/`, following the `project.artifact.create.*` naming:
  - `project.artifact.delete.command.{projects,share,private,video}.json`
  - `project.artifact.delete.reply.{deleted,absent,superseded,rejected,failed}.json`
  - `project.artifact.deleted.{projects,video}.json`
- `services/agent-hooks/tests/test_project_artifact_delete.py` (new). Model it on `test_project_artifact_create.py`, including its `Allowlists` class at l.164.
- `ops/smoketest/smoketest-schema-contract-consistency.sh`: `minimal_envelope` has a create branch that loads fixtures. Add the same for delete (command and reply) and for `deleted`. A project type with no branch and no `ops/fixtures/project-contracts.v1.json` entry raises `KeyError`.
- `ops/smoketest/smoketest-project-artifact-contracts.py`: add the new test module to `HOOK_MODULES`.
- `bin/bb-emit`: the generic command path works (kind is inferred). Add nothing unless the test proves a gap.

**Service** (`services/artifact-service/artifact_service/`)
- `contract.py`
  - Add `DELETE_TYPE`, `DELETED_TYPE` and the subjects.
  - Add a `DeleteView` dataclass: command_id, correlation_id, slug, project_name, host, name, url_date, share token and sha, location, wire_location, artifact_id, idempotency_key, requested_at, origin, actor, prefix.
  - Add `validate_delete`, `build_delete_reply` (with the same generic-message fallback as `build_reply`, l.464-550) and `build_deleted_fact`.
  - `recover_ids` l.400: key fallback by type.
- `ledger.py`
  - `_SCHEMA` gets the `purge_queue` table. The table is additive: `CREATE TABLE IF NOT EXISTS` runs on the live file.
  - Add `queue_purge`, `queued_purges(command_id)`, `clear_purges(command_id)` and `release_video_name(name)`.
  - `tombstone` l.444 already exists. The delete writes the full location row through `commit`.
- `pipeline.py`
  - `handle` l.313 routes by `type`. A new `_process_delete` sits beside `_process` (l.511).
  - `_answer_error`/`_exhausted` (l.1110-1203) build the reply per type.
  - `_replay` and `_commit_and_answer` publish on the reply's subject. `drain_outbox` l.337 publishes on the fact's subject.
  - `Bus` protocol l.149 gets `subject=None`. `VideoSink` l.175 gets `find_tokens(name) -> list[str]`.
  - Reuse `_location`, `_is_late_resend`, `_is_out_of_order`, `_stream_seq` and `_project_lock`.
  - Hubs `rewrite(view)` (`hubs.py` l.155) reads only `view.slug/url_date/host`, so a `DeleteView` is accepted.
- `adapters/r2_store.py`: add `R2VideoSink.find_tokens`, modelled on `find_token` l.128 (one bucket-wide listing). `CloudflarePurge.purge` l.158 raises on failure.
- `video.py`: add `LocalVideoSink.find_tokens`, modelled on `find_token` l.1215.
- `adapters/nats_bus.py`
  - `JsBus._publish` l.104 publishes on `subject or default`.
  - `Runtime.run` l.207 changes `pull_subscribe(FILTER_SUBJECT, ...)` to `pull_subscribe_bind(durable=DURABLE, stream=STREAM)`. The pattern is `~/code/Milkshake/src/milkshake/consumer/nats_bus.py` l.117-119.
- `runtime.py`
  - l.52-53 and `consumer_config` l.143 move to `FILTER_SUBJECTS`.
  - `plan_consumer` l.228: overlap for each subject, and drift when the sorted `filter_subjects` differ or `filter_subject` is set.
  - `OverlapError` text. Remove the assert at l.64 or update it.
- `metrics.py` l.28-31: add the states.
- `tests/conftest.py`: `FakeBus` l.173 records the subject, `FakeVideoSink` l.285 gets `find_tokens`, `FakePurger` l.356 can fail.
- `tests/test_runtime.py` l.61-62 and l.145 assert the old single filter. Rewrite them.

**Vault projector (tests only)**: `services/artifact-vault-projector/main.py` l.183 subscribes to `published` only. Add a test proving that a `deleted` envelope fed through the projector's routing writes and deletes nothing, and that the earlier note and files stay.

**Clients** (`~/code/skillex/all-skills/artifacts/scripts/`)
- `bus.py`
  - The constants l.60-75 are create-only.
  - Generic already: `_send_entry` l.1775, `submit_command` l.1880, `resend_due` l.1831 and `_await_replies` l.1803. Today they hard-code `COMMAND_SUBJECT`/`REPLY_SUBJECT`; switch them to subjects taken from the command.
  - The `files` readers `ref_blobs` l.1351, `_reject_entry` l.1635 and `pending_commands` l.1754 would `KeyError` on a delete entry.
  - `_finish_command` l.1084 and `command_self_check` are create-shaped, so delete gets its own builder.
  - `resolve_reply` l.1673 holds the drop rules.
- `video.py`
  - `cmd_delete` l.903-922 is the legacy path.
  - `main()` l.1292 routes `--delete` before the service switch.
  - `r2_list` l.986 and `PAGE_KEY`/`TOKEN_RE` l.100-101 do the read-only token→name lookup.
  - Reuse the video project resolution from `_service_submit` l.1080.
- `publish.py`: the args are at l.529-545 (`--project`, `--date`, `--share-token`); the gate is `bus.via_service` l.573.
- Tests:
  - `test_video_service.py`: `VideoHarness` l.62, `forbid_video()`, and `test_list_and_delete_stay_legacy` l.499, which must change.
  - `test_publish_service.py`: `FakeService` l.61. Teach it the delete subjects. Its stream assertion already accepts BLOODBANK_COMMANDS.
  - `receipt_fixture.make_reply` is create-shaped: add a delete reply maker.
  - Run with `python3 -m pytest -q -p no:cacheprovider`.

**Docs**
- `docs/event-naming.md`: the §7 entity row l.434, §8.1 l.495, §8.2 l.511, and a new §11.4.2 after §11.4.1 (l.878-1068) covering subjects, data, states, fixtures and `bb emit --check`.
- `services/artifact-service/README.md`.
- Skillex: `all-skills/artifacts/SKILL.md` (the delete usage) and `all-skills/artifact-service/references/contract.md` l.14 (the delete pair is reserved there).

**Live**
- The service already runs the loop clone through `~/.config/systemd/user/bloodbank-artifact-service.service.d/loop-clone.conf`. Restart it once after the tests pass. The durable is updated to `filter_subjects` (live NATS 2.10.29; other durables already use `filter_subjects`).
- The proof models are `ops/live/artifact-service-private-proof.py` (structure, core reply/fact subscription, `check()`) and `artifact-service-r2-publish-proof.py` (`make_clip`, the R2 and purge clients, leftover cleanup).
- Vault projector db: `~/.local/state/artifact-vault-projector/state.sqlite3`.

## Tasks & Acceptance

**Execution:**
- `services/agent-hooks/core/validate.py`, the two schemas, the fixtures, `test_project_artifact_delete.py` and both smoketest files: the delete/deleted contract, allowlists and negative probes (each host-conditional field, the key recompute, reply state rules, a fact with a URL or token refused, bad causation). Covers AC1.
- `contract.py`, `ledger.py`, `pipeline.py`, `r2_store.py`, `video.py` (service), `nats_bus.py`, `runtime.py` and `metrics.py`: the delete path, purge queue, subject-aware bus, `filter_subjects` durable and metrics. Covers AC2 and AC3.
- `services/artifact-service/tests/test_delete.py` (new): one test per I/O matrix row, plus:
  - crash/replay (a crash after the delete before commit; the redelivery answers `deleted` with the same fact id);
  - the purge failure and requeue;
  - ordering against create both ways;
  - the reply and fact subjects.
  Also update `test_runtime.py`, `test_nats_adapter.py` and `conftest.py`.
- `services/artifact-vault-projector/test_*.py`: a deleted fact deletes nothing from the vault. Covers AC5.
- Skillex `bus.py`, `video.py`, `publish.py`, `receipt_fixture.py`, `test_video_service.py`, `test_publish_service.py` and `test_bus.py`:
  - the thin delete clients;
  - spool and resend of a delete entry;
  - each terminal state's exit code;
  - token→name resolution;
  - legacy kept under `ARTIFACTS_VIA_SERVICE=0`;
  - the service path performs no R2 or MinIO write, delete or purge.
  Covers AC4.
- `docs/event-naming.md`, `services/artifact-service/README.md`, the skillex `SKILL.md` and `contract.md`: document the pair and the clients.
- `ops/live/artifact-service-delete-proof.py` (new), with evidence under `ops/live/evidence/artifact-service-5-3/` (ids, states and HTTP codes only). The steps:
  1. A unique page via `publish.py` returns 200. `publish.py --delete` answers `deleted`, the fact is on BLOODBANK_EVENTS with `causationid` = command_id, and the URL returns 404.
  2. The same bytes republished answer `published` (not `duplicate`), followed by a cleanup delete.
  3. A 1 s clip via `video.py` returns 200. `video.py --delete NAME` answers `deleted`, and the page and media URLs return 404.
  4. The vault note and files of step 1 are still on disk.
- Live deploy (agent): restart `bloodbank-artifact-service` once, confirm the durable now has `filter_subjects`, then run the proof.

**Acceptance Criteria:**
- Given `bloodbank.project.artifact.delete` and `bloodbank.project.artifact.deleted`, when `bb contract` lists the allowlists and `mise run smoketest:schemas` runs, then both validate per AD-17 under both gates (stdlib and JSON Schema), and `bb emit --check --type bloodbank.project.artifact.delete` resolves `kind command`.
- Given a live artifact on any host, when a delete command arrives, then the service removes its objects (and purges the Cloudflare edge for r2-video), sets the tombstone, commits one `deleted` fact through the outbox and replies on `bloodbank.rpy.project.artifact.delete`.
- Given content deleted through the command, when the same content is republished, then it is applied and answered `published`, not `duplicate`.
- Given `video.py --delete NAME` (service path), when it runs, then it sends the delete command and reports the reply. It performs no R2 delete or purge itself, and it spools for a later resend when the service is unreachable.
- Given the vault sink, when a `deleted` fact is on the bus, then nothing in the vault is removed.
- Given the live system, when the proof runs, then a test page and a test video are created and then deleted by command, their URLs return 404, and the republish answers `published`.

## Design Notes

- **Why `host` is sent on delete.** AD-4's "derived, never sent" stops a create from choosing a bucket. A delete names an existing location, and the location string starts with its host (AD-5). Deriving it from audience and kind would force `video.py` to claim a kind it cannot know (video or gallery). The schema enum bounds the value.
- **Why a purge queue.** The delete runs before the purge, so the edge cannot re-cache a half-deleted name. But a failed purge followed by a nak would leave a redelivery with nothing to list and nothing to purge. The queued URLs survive the nak, and the next delivery purges them.
- **Why one durable with `filter_subjects`.** Deletes and creates share one stream order, one fetch loop and one lane pool. AD-12's `head_seq` comparison holds because both use the same stream's sequences. A second durable would need a second fetch loop to buy nothing.
- **`absent` vs `deleted`.** A fact announces a state change. Deleting nothing at a location that is already deleted or unknown changes nothing, so it gets no fact. It still moves the watermark, so an older create resend cannot resurrect the location.

## Verification

**Commands:**
- `cd services/artifact-service && python3 -m pytest tests -q -p no:cacheprovider` -- expected: all pass
- `cd services/agent-hooks && python3 -m pytest tests -q -p no:cacheprovider` -- expected: all pass except the known pre-existing `test_hub_migration` copilot-path failure
- `cd services/artifact-vault-projector && python3 -m pytest -q -p no:cacheprovider` -- expected: all pass
- `cd ~/code/skillex/all-skills/artifacts/scripts && python3 -m pytest -q -p no:cacheprovider` -- expected: all pass
- `mise run smoketest:schemas` -- expected: exit 0
- `python3 services/artifact-sidecar/test_sidecar.py` -- expected: OK (unchanged)
- `~/.local/share/mise/installs/python/3.14.4/bin/python3.14 ops/live/artifact-service-delete-proof.py` -- expected: exit 0, every check PASS

## Review Triage Log

### 2026-12-05 — Review pass
- verdicts: 32 findings — high 0, medium 6, low 14, false 12, maybe-false 0
- findings:
  - `[medium]` `[patch]` (blind) A crash redelivery skips the minio-projects hub rewrite, because it was gated on `objects_deleted > 0` — fixed: `state` is computed first and hubs are rewritten whenever `state == "deleted"` (f52b782).
  - `[low]` `[reject]` (blind) On MinIO hosts, `objects_deleted` counts only what is left on the final delivery after a partial failure — the README documents that only the r2-video count survives a redelivery. The count is cosmetic, and fixing it needs a new persisted progress table.
  - `[false]` `[reject]` (blind) With no purger wired, the delete skips the edge purge and still answers `deleted` — `__main__.py:107-113` wires video only when both R2 and the purger are configured, and otherwise video is None and the delete answers `host_not_served`.
  - `[false]` `[reject]` (blind) `purge_queue` rows leak on delivery 20, so the edge is never purged — the `failed` reply is not final, the client keeps the entry spooled and resends with the same command_id, and that redelivery finds the queued URLs and purges them.
  - `[false]` `[reject]` (blind) The client treats `superseded` as ok with exit 0 — `superseded` means a newer publish owns the location, which is the same rule create follows. The receipt carries `state`, and `pending` exit 0 is the matrix's "client, service down" row.
  - `[medium]` `[patch]` (blind) `video.py --delete --dry-run` really deletes — fixed: it prints the plan and nothing is sent or spooled, with a test (skillex 8cc02b6).
  - `[low]` `[defer]` (blind) A video delete from another directory carries a cwd-slug artifact_id — the root cause is the pre-existing r2-video identity model (the location is name-only, the artifact_id is slug-scoped). Recorded in `deferred`.
  - `[low]` `[reject]` (blind) The `video.py --delete` receipt shape and token semantics changed without a compatibility note — a grep of skillex and `~/.agents` finds no caller that parses `tokens` or `edge_cache`. The name is the r2-video location, and the legacy name delete also took every token.
  - `[low]` `[reject]` (blind) Non-video deletes have no page-first order and no bound on the number of keys — a partial failure naks and the redelivery finishes the delete, and each key heartbeats. Fixing it needs entry-key detection per host.
  - `[low]` `[reject]` (blind) Deleting the last artifact of a day leaves an orphan, empty day index — it sits at an unguessable token URL and drops out of the project index. Fixing it adds a hub-delete branch.
  - `[false]` `[reject]` (blind) An `absent` delete writes a tombstone for a location that never existed — this is the matrix's "Nothing there" row (tombstone, watermark = requested_at). Changing it means editing the spec.
  - `[false]` `[reject]` (blind) Downstream consumers are not told and the vault keeps its copy — AC5 and AD-16 require the vault sink to keep the copy.
  - `[false]` `[reject]` (blind) Weak or missing tests — the no-assert test relies on the `forbid_video` harness, which turns any legacy R2 call into an AssertionError. The `filter_subject` to `filter_subjects` drift is covered at `test_runtime.py:162`. None of the other cited gaps is tied to a demonstrated defect.
  - `[low]` `[reject]` (blind) `publish.py --delete` flag handling is loose (`--date` is ignored with share/private, and the token is passed in argv) — the share token is the same bearer value that the share URL already carries, and an ignored `--date` does no harm.
  - `[low]` `[patch]` (blind) Contract constants are duplicated, and there were three blank lines in `validate.py` — fixed the blank lines (f52b782). The duplication is the pre-existing stdlib-only pattern (the service and skillex cannot import `validate.py`), and the BLOODBANK_REPO fixture tests pin it.
  - `[false]` `[reject]` (edge) The purge queue is stranded after exhaustion — refuted as above: the same-command_id resend purges the queue.
  - `[false]` `[reject]` (edge) With purger None, the queue is cleared without a purge — refuted as above: production never wires video without a purger.
  - `[medium]` `[patch]` (edge) The hub rewrite gate misses redelivery and the "head live, objects gone" case — same root cause as the first row, fixed in f52b782.
  - `[low]` `[reject]` (edge) A delete in a project published with index=false creates index pages — it needs an opted-out project to delete something, and fixing it needs a hub-existence check.
  - `[low]` `[patch]` (edge) The non-video `list_keys` call runs outside a heartbeat — fixed: it is now wrapped in `_heartbeat` (f52b782).
  - `[low]` `[reject]` (edge) A token with media but no page row is sent as a name and answers absent — only a broken partial upload lacks a page row, and fixing it adds a client branch.
  - `[false]` `[reject]` (edge) A token delete removes every token's copy of the name — the name is the r2-video location, the legacy name delete did the same, and the spec defines it.
  - `[low]` `[reject]` (edge) With several tokens, the purge order is page A, assets A, page B, which is not all pages first — this is cosmetic. It matters only if the purge fails partway, and then the queue survives and is retried.
  - `[medium]` `[patch]` (verification-gap) No test runs the hub rewrite on delete against the real StoreHubs — added three `test_delete.py` tests with the real StoreHubs: the index drops the deleted name, the crash redelivery rewrites the hubs, and `absent` writes nothing (f52b782).
  - `[medium]` `[patch]` (verification-gap) `find_tokens` on R2VideoSink and LocalVideoSink has no test — added adapter tests: two tokens returned oldest first, a sibling name, a non-token prefix, and nested keys (f52b782).
  - `[medium]` `[patch]` (verification-gap, other) A crash redelivery skips the hub rewrite and under-reports the count — same root cause as the first row, fixed in f52b782. The count part is rejected as above.
  - `[false]` `[reject]` (verification-gap, other) The purge queue is stranded after retries run out — refuted as above: the same-command_id resend purges it.
  - `[low]` `[reject]` (verification-gap, other) `video.py --delete <token>` is narrower than the legacy delete when the token has no page row — same as the edge row above.
  - `[low]` `[reject]` (intent) The live AC5 step checks that the vault files are present, but takes no before/after snapshot — `test_a_deleted_fact_writes_and_deletes_nothing_in_the_vault` asserts that the files, counts and holds are unchanged, and the projector has no `deleted` handler.
  - `[false]` `[reject]` (intent) The live proof runs the installed client, not the edited checkout — `~/.agents/skills/artifacts` resolves to `~/code/skillex/all-skills/artifacts`, the same checkout.
  - `[false]` `[reject]` (intent) The scope goes beyond the ACs (`publish.py --delete`, share/private hosts, `filter_subjects`) — the spec deliberately covers every host one level up, and `filter_subjects` is required to receive the delete at all.

### 2026-12-05 — Review pass (follow-up)
- verdicts: 42 findings — high 0, medium 3, low 23, false 15, maybe-false 1
- findings:
  - `[low]` `[reject]` (blind) A process death after a legacy (no-head) MinIO page's objects are deleted and before the commit redelivers as `absent` with no fact. This is real: `existed` is false and nothing is left to list. Only a crash in that window reaches it, and the fix needs a new persisted progress table for the MinIO hosts.
  - `[false]` `[reject]` (blind) `purge_queue` rows leak when a delete ends `failed`. Carried: the `failed` reply is not final, and the client resends with the same command_id, whose redelivery purges the queue.
  - `[false]` `[reject]` (blind) A missing purger is treated as success. Carried: `__main__.py` wires video only when R2 and the purger are both configured.
  - `[false]` `[reject]` (blind) No metric for purge-queue depth, so a stuck purge is invisible. Not so: a stuck purge naks, retries and ends `failed`, which the closed `state` label counts.
  - `[low]` `[reject]` (blind) Delete metrics share the `rejected`, `failed` and `superseded` labels with create (a delete records kind `unknown`). By design, only `deleted` and `absent` are delete-specific (a closed label set). Separating them needs a new label value in the pipeline and the dashboards.
  - `[low]` `[reject]` (blind) `getattr` duck-typing means a delete rewrites hubs for an `index=false` project. Carried from the earlier "delete in an index=false project creates index pages" row.
  - `[low]` `[defer]` (blind) An r2-video delete's project and artifact_id come from the caller's directory. Carried: it is already in `deferred` and is not deferred again.
  - `[low]` `[patch]` (blind) The `publish.py --delete` absent message omits the project and date it searched, so a wrong default date reads as "already gone". Fixed: it now reads `no published artifact matches NAME on HOST (project P, date D)`, and `test_absent_exits_1_and_drops_the_entry` pins it (skillex da854c0).
  - `[maybe-false]` `[reject]` (blind) The 4.3 backfill and the parity vault leg do not know about `deleted` facts. The intent itself excludes the fix ("No change to the vault projector's code", "No change to the parity legs"). To settle the claim, check whether the backfill skips an artifact_id that is already projected.
  - `[low]` `[reject]` (blind) The live proof is thin, and its step-4 vault check is confounded because steps 1 and 2 share a page name. The no-snapshot part is carried. `test_a_deleted_fact_writes_and_deletes_nothing_in_the_vault` asserts the files, counts and holds are unchanged. Restructuring the proof is more than a direct correction.
  - `[low]` `[patch]` (blind) Nothing warns that a rollback to a pre-5.3 build rewrites the durable to the create-only `filter_subject`. Fixed: the README now says deletes stay unconsumed until this build runs again.
  - `[low]` `[patch]` (blind) `REPLY_SUBJECT` is defined in both `runtime.py` and `contract.py`. Fixed: `runtime.py` imports it from `contract`. The `validate.py` and `contract.py` actor duplication is carried, as the stdlib-only pattern.
  - `[low]` `[reject]` (blind) Tombstones pile up, and a fast-lane delete can wait on a location lock held by an encoding video create. The tombstone part is carried (it is the matrix's "Nothing there" row). The intent puts deletes on the fast lane, and deleting a name while it encodes is rare.
  - `[medium]` `[patch]` (edge) A redelivery after a partial r2-video delete of an unbound (legacy) token cannot find the token once its page is gone, so the media stays served while the reply says `deleted`. Fixed: r2-video keys are deleted in reverse queue order, so each token's page goes last. The purge order stays pages first. `test_a_crash_mid_delete_of_an_unbound_token_finishes_on_the_redelivery` was added and fails on the old order.
  - `[low]` `[reject]` (edge) A token prefix that holds a second video name is deleted whole. The intent fixes whole-`<token>/`-prefix legacy semantics, and only a token reused across names reaches the case.
  - `[false]` `[reject]` (edge) The purge queue leaks after retries run out. Carried, refuted as above.
  - `[false]` `[reject]` (edge) A missing purger clears the queue without purging. Carried, refuted as above.
  - `[low]` `[reject]` (edge) On MinIO hosts, `objects_deleted` undercounts after a partial-failure redelivery. Carried.
  - `[low]` `[patch]` (edge) A crash after `clear_purges` and before the commit redelivers r2-video with an empty queue: count 0, or `absent` with no fact for a headless video. Fixed: the queue is cleared only after `_commit_and_answer`. `test_a_crash_between_the_purge_and_the_commit_keeps_the_count_and_the_fact` was added and fails when the clear moves back before the commit.
  - `[false]` `[reject]` (edge) A delete-subject message that carries the create type is processed as a create. Both subjects feed one durable and one stream order. The lane and the reply subject follow the content type, which is what that content needs, so nothing is misordered.
  - `[low]` `[reject]` (edge) `find_tokens` lists the whole bucket on the fast lane. The intent puts a delete on the fast lane, and it is one listing per video delete.
  - `[false]` `[reject]` (edge) A `ValueError` from `parse_time` escapes `validate_delete` and naks 20 times. Not so: `parse_time` catches `ValueError` and raises `ContractViolation` (contract.py:147-155), which `_dispatch_delete` answers `rejected`.
  - `[low]` `[reject]` (edge) `publish.py` silently ignores `--date` with `--share-token` or `--private`. Carried.
  - `[false]` `[reject]` (edge) The README's "true object count" claim after a failed purge. The sentence is about a failed purge, which happens only on r2-video after every object is deleted, so the queue length there is the true count.
  - `[low]` `[patch]` (edge) The README said the final-row replay and `host_not_served` run under the location lock, but the code checks them before taking it. Fixed the README order text.
  - `[medium]` `[patch]` (verification-gap) `test_the_service_path_performs_no_r2_write_delete_or_purge` asserted nothing, and `main()` swallows `forbid_video`'s AssertionError. Fixed: the test records any call to `cmd_delete`, `client`, `all_objects`, `delete_keys`, `purge` or `put`. It pins the exit code and `state` for deleted, absent, superseded and failed, and asserts no legacy call (skillex da854c0).
  - `[low]` `[patch]` (verification-gap) No test covers an r2-video crash between the purge and the commit. Same root cause as the edge `clear_purges` row, fixed there with the new test.
  - `[low]` `[defer]` (verification-gap, other) r2-video artifact_id mismatch across projects. Carried.
  - `[false]` `[reject]` (verification-gap, other) Purge-queue rows are not cleaned after retries run out. Carried, refuted as above.
  - `[low]` `[reject]` (intent) The live proof exercises only `minio-projects` and `r2-video`. `minio-share` and `minio-private` run the same list and delete code with only the prefix changed, and `test_delete_a_share_and_a_private_artifact` covers them. Adding live legs is more than a direct correction.
  - `[false]` `[reject]` (intent) The hub rewrite is never checked live (the risk named by the first pass). Checked live in this pass: after the proof, the bloodbank day hub and project hub (rewritten 13:09:08/09 UTC) answer 200 and do not link `delete-proof-20261205080902-page`.
  - `[low]` `[reject]` (intent) Purge failure, durable drift, the ordering rules, spool and resend, and token resolution are proven only with fakes. The live proof's deletes were consumed, which shows the durable takes the delete subject. The rest needs fault injection against production infrastructure.
  - `[false]` `[reject]` (intent) `superseded` gives exit 0. Carried.
  - `[medium]` `[patch]` (intent) The hub rewrite is broader than step 8 (whenever `deleted`). Carried: fixed on purpose in f52b782, so it is not patched again.
  - `[low]` `[reject]` (intent) Pages are purged first within each token, not across all tokens. Carried.
  - `[false]` `[reject]` (intent) The clients subscribe to both reply subjects. Replies are matched by command_id, and only the timeout follows the type, so no wrong reply is ever accepted.
  - `[low]` `[defer]` (intent) A minio-share delete under a different project announces a slug-scoped artifact_id that differs from the share's published one. This is the same pre-existing identity model as the deferred r2-video item, on a second host. It is recorded as a new `deferred` item.
  - `[false]` `[reject]` (intent) For r2-video, `objects_deleted` is a URL count. Each deleted key queues exactly one URL, so it equals the object count.
  - `[low]` `[patch]` (intent) The `video.py` absent error quoted the target (`'ghost'`) where the intent says `no published video matches <target>`. Fixed: it now uses `{target}`, and the test is updated (skillex da854c0).
  - `[low]` `[reject]` (intent) The video republish-after-delete path has no delete-specific test. The create path's `head["deleted"]` check does not depend on the host and is tested for `minio-projects`. A video encode test is more than a direct correction.
  - `[false]` `[reject]` (intent) `video.py --delete --dry-run` goes beyond the intent. It was added as a review patch so that a dry run never deletes, which narrows behaviour.

## Auto Run Result

- **Status:** done (follow-up review pass). No step needs a human: the agent restarted the live service and reran the live proof itself.
- **Summary:**
  - Deletion is a command and a fact (AD-17). `bloodbank.project.artifact.delete` gets a reply on `bloodbank.rpy.project.artifact.delete` in one of five states: deleted, absent, superseded, rejected or failed. A real delete emits `bloodbank.project.artifact.deleted`, which carries no URL or token.
  - The artifact-service takes create and delete on one `filter_subjects` durable, under one location lock and the AD-12 rules.
  - For r2-video it queues and purges the Cloudflare edge. For minio-projects it rewrites the hubs.
  - `video.py --delete` and `publish.py --delete` are thin clients. The vault never deletes.
  - This pass made one hardening change to r2-video. A redelivery after a partial delete now finishes the job: each token's page is deleted last, and the purge queue survives until the commit. Before, a crash could leave media served, or answer `absent`, after objects were removed.
- **Files changed in this pass:**
  - `services/artifact-service/artifact_service/pipeline.py`: r2-video keys are deleted page-last per token, and `clear_purges` moves to after the commit.
  - `services/artifact-service/artifact_service/runtime.py`: `REPLY_SUBJECT` is imported from `contract`, not redefined.
  - `services/artifact-service/README.md`: the delete order text is corrected (replay and host check run before the lock, the queue is cleared after the commit), and a rollback note is added.
  - `services/artifact-service/tests/conftest.py`: `FakeVideoSink.delete` gets the `vdelete` chaos point.
  - `services/artifact-service/tests/test_delete.py`: two crash and redelivery tests for r2-video.
  - `ops/live/evidence/artifact-service-5-3/delete-proof.json`: evidence refreshed from the rerun.
  - skillex `all-skills` da854c0 (pushed; pointer 516db1b pushed):
    - `artifacts/scripts/publish.py` and `video.py`: the absent messages are fixed.
    - `test_publish_service.py` and `test_video_service.py`: the tests pin the absent messages, and the no-legacy delete test is strengthened.
- **Review findings:** 42 findings from four layers.
  - **Patched: medium 2 and low 6.** The medium patches are the unbound-token page-last delete and the no-legacy test. The low patches are:
    - the queue cleared after the commit;
    - the publish.py absent message;
    - the video.py quotes;
    - the duplicate `REPLY_SUBJECT`;
    - the README lock order;
    - the README rollback note.
  - **Deferred: 1 new**, the minio-share slug-scoped artifact_id. The r2-video item stays as it was.
  - **Carried:** 15 rows from the earlier triage keep their verdict and route.
  - **Rejected:** every other finding, with its reason in the triage log above.
- **Follow-up review recommendation:** `false`. This is a follow-up pass and no `high` was patched. Patched counts by verdict: high 0, medium 2, low 6. The first pass's named risk was the live hub rewrite. It is now verified live: the hubs were rewritten during the proof and no longer link the deleted page.
- **Verification (after the patches):**
  - artifact-service: 688 passed. Both new tests were mutation-checked and fail on the old code.
  - agent-hooks: 568 passed and 1 failed. The failure is the known pre-existing `test_hub_migration` copilot path.
  - vault projector: 189 passed.
  - skillex artifacts scripts, with `BLOODBANK_REPO=~/code/bloodbank-loop`: 250 passed.
  - `mise run smoketest:schemas`: exit 0.
  - artifact-sidecar: 226 OK.
  - The live service: the loop-clone `bloodbank-artifact-service` was restarted onto the patched code, and `ops/live/artifact-service-delete-proof.py` passed 35/35 (tag `delete-proof-20261205080902`).
  - The live hubs: the bloodbank day and project hubs answer 200 and do not link the deleted page.
- **Residual risks:**
  - The two artifact_id identity items are deferred (r2-video and minio-share deletes sent under another project).
  - `minio-share` and `minio-private` deletes, and purge-failure recovery, are proven by unit tests, not live.
  - A crash after a legacy (no-head) MinIO page is deleted and before the commit still answers `absent` on the redelivery.
  - The live service runs from the loop clone through a drop-in until the epic lands in the 33GOD checkout.
