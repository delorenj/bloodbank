---
title: 'Story 1.6: publish.py via artifact-service'
type: 'feature'
created: '2026-12-04'
baseline_revision: '763486c354013e2a130877c7ba4774d64cce04c9'
status: 'done'
review_loop_iteration: 0
followup_review_recommended: false
context:
  - '{project-root}/_bmad-output/implementation-artifacts/epic-1-context.md'
  - '{project-root}/_bmad-output/planning-artifacts/architecture-artifact-service/ARCHITECTURE-SPINE.md'
warnings: ['oversized']
deferred:
  - |
    skillex `mise run test` / pyproject testpaths do not collect `all-skills/artifacts/scripts`
    tests (pre-existing): the client suite only runs via the bloodbank `.bmad-loop/policy.toml`
    [verify] command. Wire it into skillex's own test task so a skillex-only change is gated too.
---

<intent-contract>

## Intent

**Problem:** The service (1.1-1.5) can store, police, index and announce an artifact, but no producer sends it a command: `publish.py` still uploads with `mc`, guards content itself and emits the fact itself, so the one door has no traffic.

**Approach:** Behind `ARTIFACTS_VIA_SERVICE=1`, `publish.py` builds an `artifact.create` command from what it already collects, spools it (0600) before any network call, SUBs to the reply subject, sends it with `bus.py` (HPUB, `Nats-Msg-Id = command_id`) and turns the terminal reply into today's receipt plus `state`/`command_id`. One level up (`belsky-doctrine`): the command client lives in `bus.py` as a generic stdlib `artifact.create` submitter with a durable command spool, backoff resend, `--pending`/`--replay` and `.rejected/` surfacing, so every later producer (video.py in epic 3, any script) reuses it and only learns the command.

## Boundaries & Constraints

**Always:**
- Flag unset (or `0/off/false/no`): `publish.py` runs exactly today's code path; its stdout/stderr/exit are byte-identical and it touches no command spool.
- Service path order (AD-13): local checks -> build command -> size check -> spool write (dir 0700, file 0600, atomic) -> connect -> SUB `bloodbank.rpy.project.artifact.create` -> HPUB `bloodbank.cmd.project.artifact.create` with `Nats-Msg-Id: <command_id>` and `Nats-Expected-Stream: BLOODBANK_COMMANDS`, PubAck awaited -> wait up to 20 s for a terminal reply whose `causationid` and `data.command_id` equal the command_id (`accepted` and foreign replies are ignored).
- The command passes bloodbank `core.validate.assert_contract` + `validate_envelope`: envelope as `ops/live/artifact-service-store-proof.py:build_command` (source `urn:33god:skill:artifacts`, producer `artifacts-skill`, service `artifacts`, `delivery: single_consumer`, `ordering_key project:<slug>`); `command_id` uuid4 = envelope `id`, minted once; `idempotency_key` = `bus.derive_ids("minio-projects", slug, day, name, manifest)[1]`; `correlationid` = `$BLOODBANK_CORRELATION_ID` (uuid) else command_id; `causationid` = `$BLOODBANK_CAUSATION_ID` (uuid) else null. `project.slug` is `bus.event_slug(project)` and the computed `entry_url` uses that slug and `ARTIFACTS_PUBLIC_BASE`.
- Files are sent verbatim (no BOM rewrite: the service sets `charset=utf-8`): `inline.encoding` `utf8` when the bytes decode as strict UTF-8, else `base64`; `media_type` from `content_type()` normalized by `bus.file_entry`. `kind` = page (entry is .html/.htm) | file (single-file source) | folder; `title` from `page_title` (dropped if it holds an absolute path, whitespace-collapsed, <= 300); `options.index` = not `--no-index`; `origin` = tool `publish.py`, `bus.machine_name()`, `bus.agent_identity()` when non-empty, `requested_at` UTC `Z`.
- Receipt states: `published`/`duplicate` -> stdout receipt `ok:true` with today's plan keys (`project`, `project_source`, `date`, `name`, `files`, `entry_url`), `verified` (file_count), `state`, `command_id`, `idempotency_key`, `event_ids`, `date_index_url`/`project_index_url` from reply `indexes` when present; last stdout line is the URL; spool entry removed; exit 0. `pending` (bus unreachable, PubAck refused, or no reply in time) -> same shape without `verified`/`event_ids`, `ok:true`, computed URL, entry kept, exit 0. `rejected`, or `failed` with `retryable:false` -> stderr `{"ok":false,"state","command_id","entry_url","error":"<code>: <message>","error_code","retryable"}`, entry moved to `.rejected/` as a slim record (ids, URL, error; no inline bytes, no share token), exit 1. Retryable `failed` -> same stderr shape, entry kept, exit 1. `superseded` -> `ok:true`, entry removed, exit 0.
- Command spool `${ARTIFACTS_COMMAND_SPOOL:-${XDG_STATE_HOME:-~/.local/state}/artifacts/command-spool}`: entry `{version, command, entry_url, spooled_at, sends, last_sent_at, last_state, last_error}`; `sends`/`last_sent_at` advance only on a PubAck. Due = never sent, or `now - last_sent_at >= min(600 * 2**sends, 86400)` s; `--replay` ignores the backoff. Every send that is not the building run's first attempt carries `Bb-Resend: <sends + 1>`.
- Each service-path run, after its own command, resends every other due entry on the same connection and resolves any of its replies that arrive within a short budget (published/duplicate/superseded drop it, rejected moves it to `.rejected/`, retryable failed keeps it). Replies for spooled commands that arrive while waiting for the main reply resolve them too. Then one stderr line per `.rejected/` entry other than this run's: `artifacts: command <id> (<url>) was rejected by artifact-service: <code>: <message> (remove <path> to dismiss)`.
- `bus.py --pending` lists pending entries (command_id, entry_url, sends, last_sent_at, due_in_seconds) and rejected records; `--status` adds command spool counts; `--replay` also resends every command entry and resolves replies within 20 s, keeping its existing event-spool keys.
- Client stays stdlib-only and Python 3.9 compatible (macOS system python): `from __future__ import annotations`, no `match`, no 3.10+ stdlib APIs at runtime.

**Never:**
- On the service path: no `guard()`/`share_lint()`/`REFUSE_FILES`/`KEY_MATERIAL` call (AD-14), no `mc`, no upload, no `build_indexes`, no `announce`/`emit_published`, no https fetch.
- `--share`/`--share-token` (share arrives in 2.3), input over 512 KiB serialized or over 2000 files (staging is epic 2): no spool, no network; exit 1 with a message that names the limit and says to rerun with `ARTIFACTS_VIA_SERVICE` unset (the legacy path).
- `--dry-run` with the flag: prints today's plan JSON and builds, spools and sends nothing.
- No change to service code, schemas, `core/validate.py` or `video.py`. Never write `sprint-status.yaml`, call `/usr/bin/op`, or print a secret. Do not leave an artifact-service runtime running or install the unit.

## I/O & Edge-Case Matrix

| Scenario | Input / State | Expected Output / Behavior | Error Handling |
|----------|--------------|---------------------------|----------------|
| Published | flag on, page, fake service replies `published` with `indexes` | receipt as above, URL last line, spool empty, 1 HPUB to cmd subject, 0 to evt subject, no mc | none |
| Duplicate | reply `duplicate` | `ok:true`, `state: duplicate`, spool empty | none |
| Timeout | PubAck, no reply | `state: pending`, exit 0, entry kept with `sends: 1` | resent later |
| Bus down | no NATS | `state: pending`, exit 0, entry kept with `sends: 0` | next run sends it with `Bb-Resend: 1` |
| Rejected | reply `rejected` `credential_file` | stderr receipt, exit 1, entry in `.rejected/`; next run prints one stderr line for it | final |
| Retryable failed | reply `failed` retryable | exit 1, entry kept | resend after backoff |
| Foreign reply | a reply for another command_id arrives first | ignored; the matching one decides | none |
| Backoff | 50 pending, service down (PubAck, no replies) | first run sends each once; an immediate second run sends none; `--replay` sends all | none |
| Restart resend | entry spooled by an earlier run, service now up | next run resends with `Bb-Resend`, resolves it on `published`, removes it | none |
| Oversize / share | 600 KiB file, or `--share` | exit 1, message points at the legacy path, nothing spooled or sent | local error |
| Dry run | flag on, `--dry-run` | today's plan JSON, nothing spooled or sent | none |
| Flag unset | `ARTIFACTS_VIA_SERVICE` unset or `0` | legacy output byte-identical (golden test with legacy I/O faked), no command spool | unchanged |

</intent-contract>

## Code Map

- `~/code/skillex/all-skills/artifacts/scripts/publish.py` -- `main` (359-440): parse, video dispatch (378-383, untouched), `collect` (106), `guard` (124, legacy only), `pick_entry` (146), `share` branch (399-409), `plan` (411-413), dry-run (414-416), legacy upload/verify/index/announce (418-437). `content_type` (89), `page_title` (330), `url_for` (209), `PUBLIC` (57), `slug` (82). Branch to the service path right after the dry-run/plan is known; the legacy block stays as is.
- `~/code/skillex/all-skills/artifacts/scripts/bus.py` -- reuse `derive_ids` (153), `manifest_sha256` (147), `event_slug` (131), `machine_name` (166), `agent_identity` (172), `file_entry` (213), `spool_put` pattern (344: tmp + fsync + rename + dir fsync), `_Conn` wire (400-524: `_op`, `_fill`, `publish` drops non-matching MSGs at 511 -> must buffer them), `connect` (527), `replay`/`status`/`main` (655-689). `NAMESPACE` (44).
- `~/code/skillex/all-skills/artifacts/scripts/test_bus.py` -- `FakeNats` (181) pattern for an in-process server, `VALIDATE` import from `$BLOODBANK_REPO` (default `~/code/33GOD/bloodbank`, which has `artifact.create.json`), `gate()`; `Wire` setUp env patching. Existing tests must stay green (`replay()` keys `sent`/`remaining`/`ok`).
- `schemas/bloodbank/project/artifact.create.json` and `services/agent-hooks/core/validate.py:913-1130` -- command shape and invariants: 512 KiB measured as `json.dumps(env, separators=(",",":"), ensure_ascii=False)` UTF-8 bytes; name `^[a-z0-9][a-z0-9._-]*$` <= 200; safe_path; title no abs path.
- `services/artifact-service/artifact_service/pipeline.py:414-440` -- the service decodes `utf8` as `data.encode("utf-8")` and `base64` strictly, then checks length + sha256 (digest_mismatch otherwise). `contract.py:143` entry_url quoting matches `publish.url_for`.
- `ops/live/artifact-service-store-proof.py` -- envelope template (`build_command`) and Candystore check (`candystore_row`) for the live proof.
- `ops/systemd/artifact-service/artifact-service.env.op`, `services/artifact-service/README.md` "Run" -- how to start the runtime for the live proof (`op run --no-masking --env-file ... -- python3 -m artifact_service run`, cwd `services/artifact-service`).
- `.bmad-loop/policy.toml` `[verify]` -- already runs `cd $HOME/code/skillex/all-skills/artifacts/scripts && python3 -m pytest -q -p no:cacheprovider .`; new client tests are picked up by it, no change needed.

## Tasks & Acceptance

**Execution:**
- `~/code/skillex/all-skills/artifacts/scripts/bus.py` -- add command constants (`COMMAND_TYPE`, `COMMAND_SUBJECT`, `REPLY_SUBJECT`, `COMMAND_STREAM`, `MAX_COMMAND_BYTES = 524288`, `MAX_COMMAND_FILES = 2000`, `REPLY_TIMEOUT = 20.0`, backoff constants), `via_service()` flag reader, `command_spool_dir()`, `build_create_command(...)`, `command_size()`, command spool put/update/list/resolve/reject helpers, `_Conn.subscribe`, a generic JetStream publish that buffers foreign MSGs (event `publish` keeps its signature), `next_reply(deadline)`, `submit_command(command, entry_url)` (send + wait + resolve, returns `{state, reply, detail}`), `resend_due(conn, ignore_backoff, exclude)`, `rejected_notices(exclude)`, `pending_commands()`; extend `status`, `replay`, `main` (`--pending`). Rationale: one stdlib command client for every producer.
- `~/code/skillex/all-skills/artifacts/scripts/publish.py` -- `via_service_publish(...)` path chosen in `main` when `bus.via_service()`; share/oversize refusals; receipt mapping; docstring paragraph for the flag. Legacy code unchanged.
- `~/code/skillex/all-skills/artifacts/scripts/test_publish_service.py` -- fake NATS that serves SUB/HPUB/PubAck and scripted replies; tests for every I/O row, the command passing `VALIDATE` when available, `Bb-Resend` header presence/absence, spool mode 0600, no `mc`/`guard`/`announce` call on the service path, a legacy golden test (flag unset and `0`), stdlib-only + Python 3.9 parse check (`ast.parse(..., feature_version=(3, 9))` and imports within `sys.stdlib_module_names` or local modules) for `publish.py`/`bus.py`.
- `~/code/skillex/all-skills/artifacts/SKILL.md` -- a short "Via artifact-service (opt-in)" section: flag, receipt `state`/`command_id`, pending meaning, `bus.py --pending/--replay`, `.rejected/`.
- `~/code/skillex/all-skills/artifact-service/SKILL.md` -- status row 1.6.
- `ops/live/evidence/artifact-service-1-6/` -- live transcript (runtime under `op run`, `ARTIFACTS_VIA_SERVICE=1 publish.py` of a real page -> `published`, anonymous GET sha256 equals the file, rerun -> `duplicate`, fact in Candystore, runtime stopped). Ids, states and digests only.
- Commit and push skillex (`all-skills` then the `skillex` gitlink), commit the bloodbank spec + evidence.

**Acceptance Criteria:**
- Given `cd ~/code/skillex/all-skills/artifacts/scripts && python3 -m pytest -q -p no:cacheprovider .`, then every test passes, including the existing `test_bus.py`.
- Given the runtime up against real MinIO/NATS, when `ARTIFACTS_VIA_SERVICE=1 python3 publish.py <page> --name story-1-6-proof --project bloodbank` runs, then it exits 0, the receipt has `state: published` and a `command_id`, the last stdout line is the URL, the anonymous GET of that URL returns bytes whose sha256 equals the local file's, the fact for `event_ids[0]` is in Candystore, and the command spool is empty.
- Given the same command rerun, then the receipt is `state: duplicate`, exit 0.
- Given the proof is finished, then no artifact-service runtime is running and the unit is not installed.
- Given `git unpushed`, then skillex shows nothing unpushed for this story's commits.

## Spec Change Log

## Review Triage Log

### 2026-12-04 — Review pass

Layers: blind (B1-B13), edge-case (E1-E13), verification-gap (VG1, VG2, VG-other 1-5), intent-alignment.
Verdicts: 10 patch, 1 defer, 25 reject. 0 high, 1 medium patched.

**Patched** (skillex all-skills `2aef2f6`, bloodbank evidence):
- `[medium]` E1+E3: `_Conn` HPUB/SUB/PONG `sendall` let a socket OSError escape as a traceback/exit 1; now `_Conn._send` maps it to `BusError`/`BusTimeout` -> `pending`. Test: peer reset before PubAck / after SUB -> exit 0, `pending`, entry kept.
- `[low]` E5: `_read_entry` quarantined a vanished/unreadable entry to `.bad`; now only corrupt content (ValueError/KeyError/TypeError) is quarantined.
- `[low]` B8+E8: `--dry-run` skipped the file-count/raw-size limits; they now run before the dry-run return.
- `[low]` VG2: no publish.py-level test for kind/media_type; added folder (page, html/json/png base64), lone png (file), txt-only folder (folder).
- `[low]` VG-other3: BACKOFF_CAP untested; added cap/boundary test.
- `[low]` VG-other4: replay with `ARTIFACTS_BUS=0` untested; added (command resend is not gated by the event kill switch).
- `[low]` B11/VG-other5: dead `if False` expression in a test removed.
- `[low]` B9 (revisions) + B10: transcript now names client/service revisions; leak-check.txt lists the exact grep commands.

**Deferred:** VG1 skillex test task does not collect the client suite (pre-existing; frontmatter `deferred`).

**Rejected:**
- B1 pending is ok:true (spec-mandated, AD-13). B2 no client-side https check (AD-10: the service verifies anonymously). B4 resend vs 120 s dedupe window: the first backoff is 600 s, so a resend reaches the ledger, which dedupes by idempotency_key. B5/E6 spool unbounded (AD-9 by design). B6 inline bytes in spool (AD-14; files are 0600). B12 backoff formula matches the doc. B13 kind rule matches legacy `announce`. E7 off-values mirror `ARTIFACTS_BUS`. E10 causationid null allowed (AD-6). E11 PubAck counts as a send. E12 schema forces `retryable:false` on rejected. E13 no consumer reads receipt `event`/`entry_content_type` (`accept-g2.sh` reads a nats-outbox response). B11 "fake replies hand-built": `test_the_fake_replies_are_contract_valid` validates them.
- Low, not worth the change now: B3 two spool entries for one artifact resolve as `duplicate`; B7/E4 `_update_entry` read-then-write race (needs locking, single-user CLI); B5 `.bad` files not surfaced; E2 poison entry; E9 non-UTF-8 filenames (legacy identical); VG-other1 VALIDATE gate skip (existing convention); VG-other2 RESEND_SEND_BUDGET value; B9 live pending/replay proof (story 1.7 owns the resend proof); transcript-only live evidence (same as 1.4/1.5).
- Intent alignment: no human-only actions (status `done`, not `awaiting-operator`); runtime stopped and unit not installed (verified); skillex nothing unpushed (verified).

## Design Notes

- **Wire buffering.** One connection carries the PubAck inbox and the shared reply subject. A reply can arrive before the PubAck, so every MSG that is not the awaited PubAck goes into a mailbox that `next_reply` reads first; `_fill` raises a `BusError` subclass on timeout so a wait can tell "no reply yet" from a dead socket.
- **Why `utf8` when possible.** A text page stays readable in the spool and is ~25% smaller than base64; strict decode guarantees `data.encode("utf-8")` reproduces the exact bytes the sha256 covers (a BOM decodes to U+FEFF and re-encodes identically).
- **Error string compat.** Legacy failure receipts carry `error` as a string; callers print it. The service path keeps that (`"<code>: <message>"`) and adds `error_code`/`retryable`.

## Verification

**Commands:**
- `cd ~/code/skillex/all-skills/artifacts/scripts && python3 -m pytest -q -p no:cacheprovider .` -- expected: all pass.
- `mise run smoketest:schemas` -- expected: exit 0 (no contract change; sanity).
- `cd services/artifact-service && python3 -m pytest tests -q -p no:cacheprovider` -- expected: all pass (unchanged).
- Live: runtime under `op run` + `ARTIFACTS_VIA_SERVICE=1 python3 publish.py ...` -- expected: `published`, then `duplicate`.

## Auto Run Result

**Status:** done

**Summary:** Behind `ARTIFACTS_VIA_SERVICE=1`, `publish.py` sends one `bloodbank.project.artifact.create` command to artifact-service through a stdlib command client in `bus.py`. The client spools before the network (0600), SUBs the reply subject, HPUBs with `Nats-Msg-Id = command_id`, waits 20 s and maps the terminal reply onto today's receipt plus `state`/`command_id`. It has a durable command spool with backoff resend, `Bb-Resend`, `--pending`/`--replay` and `.rejected/` notices. Flag unset is byte-identical legacy (golden test). Belsky level: video.py (epic 3) and any producer reuse the `bus.py` client and only learn the command.

**Files:** skillex all-skills `artifacts/scripts/{bus.py, publish.py, test_publish_service.py}`, `artifacts/SKILL.md`, `artifact-service/SKILL.md` (commits `de62541`, `2aef2f6`; skillex gitlink `13f9524`, pushed). Bloodbank: this spec, `ops/live/evidence/artifact-service-1-6/{proof-transcript.txt, leak-check.txt}`.

**Findings:** 36 triaged: 10 patched (1 medium: socket errors -> pending), 1 deferred (skillex test task coverage), 25 rejected.

**Follow-up review recommended:** false (no high, one medium patched).

**Verification:**
- client suite: 70 passed, 36 subtests passed
- `mise run smoketest:schemas`: rc 0
- artifact-service tests: 311 passed
- live proof: `published` (key `67323f20-dbbb-5286-8baf-0de10566eeda`), anonymous GET sha256 equal, Candystore fact (producer artifact-service, causationid = command_id), spool empty, rerun `duplicate`, `.env` folder `rejected` `credential_file`
- no runtime running; `artifact-service` unit not found; skillex `main...origin/main` clean

**Residual risks:** the live proof ran on `de62541`; the review fixes (`2aef2f6`) only touch error wrapping and dry-run order, covered by unit tests. The pending/replay path against the live service is proven in story 1.7. `_update_entry` has an unlocked read-then-write race if two publish runs resolve the same entry at once.
