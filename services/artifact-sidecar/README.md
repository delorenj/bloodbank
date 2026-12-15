# Project Artifact Sidecar + Vault Projector

Two independent bus participants that turn qualifying agent-produced content
into durable, project-attributed artifacts in the operator's vault:

```
agent CLI hooks --> bloodbank.evt.agent.tool.completed      --> artifact-sidecar --> bloodbank.cmd.project.artifact.create --> artifact-service
                    bloodbank.evt.conversation.turn.completed         |   ^                (JetStream, BLOODBANK_COMMANDS)          |
                                                                      |   +--------- bloodbank.rpy.project.artifact.create (core) --+
                                                  content-addressed store (sha256 blobs, fsync, no-clobber)
                                                  sqlite state (revisions, processed ledger, holds, command outbox, publish_shas)

artifact-service --> bloodbank.evt.project.artifact.published --> artifact-vault-projector --> vault (Projects/<dir>/...)
```

Since story 5.2 the sidecar SENDS COMMANDS: it no longer emits
`bloodbank.project.artifact.created`. Each attributed capture is a durable outbox
row holding a validated `bloodbank.project.artifact.create` command (audience
`private`, `origin.tool artifact-sidecar`, `causationid` = the source agent event
id, files inline, never a staged object: a capture too large for one command is a
hold, not a staging upload). The artifact-service (not the sidecar) owns storage,
the fact and the vault copy. See "Commands and replies" below.

No direct calls between the services — the bus is the only channel, per
repo law. The sidecar never reads the vault; the projector never scrapes
repos; neither executes content.

## What an "artifact" is (and is not)

Durable user-facing deliverables: diagrams, charts, documents, notes, idea
files, BMAD artifacts. NOT artifacts (deliberately): source code, tool
stdout, edit diffs, subagent reports, ambient repo docs, config files.
Qualification is a positive structural match on a real producer event —
never content guessing, never inference from ambient files. When bytes
qualify but attribution is ambiguous, the sidecar HOLDS them and reports; it
never guesses a project.

## Discovery adapters (and their honest limits)

| basis | real producer shape | status |
|---|---|---|
| `agent_tool_write` | Claude Code `Write` publishes `arguments.file_path` + full `arguments.content` (verified live in Candystore, 2026-10-16); Hermes `write_file` publishes `arguments.{path,content}` or, in older events, only `payload.tool_input.{path,content}` (read as a fallback) | works; text media only — binary extensions (png/pdf/…) NEVER qualify from inline strings (no fabricated binaries); denied locations (.env/config/secrets/scratch) refused before persistence |
| `conversation_reply_mermaid` | fenced mermaid blocks in `conversation.turn.completed` `data.reply_text` | implemented + tested; identity is thread-scoped and digest-named (no project-wide merge); **live producers currently publish reply_text empty** — inert until a producer populates it |
| `conversation_reply_delivered` | reply TEXT only with an explicit native `data.delivered`/`user_facing` marker; delivered FILES from `data.deliverables` (Hermes `MEDIA:<path>` attachments) read from disk under the capture roots | live. Hermes no longer marks every reply delivered (2026-12-04); old reply-text holds close with `--hold-dismiss-replies --apply` |
| `project_activity_report` | `bloodbank.project.activity.recorded` (activity-report skill): `data.project.slug` + `data.report.{markdown,html}`; own durable `bloodbank-artifact-sidecar-activity` | works (live on the real james-brennan reports); markdown canonical + html render twin; identity project+audience+window.start; slug must be enrolled in the pjangler registry |
| `operator_resolution` | operator maps a held capture to a project via `--hold-resolve` | works |

Unsupported, reported not widened (live observations, 1000-event sample):
- opencode `write`/`edit` — no inline content in arguments (path only).
- Edit-family tools anywhere (old/new string pairs, no full content).
- Bash/terminal outputs, Monitor, read results — process, not deliverables.
- Binary artifacts: no blob-reference producer adapter exists; inline
  strings can never honestly carry PNG/PDF bytes. **Gap, not claimed done.**
- Rendered mermaid: no hook exposes a rendered twin yet; the schema carries
  `artifact.render` and the projector writes the pair (render extension from
  its own media type), but the sidecar will not invent renders.

## Attribution

Project comes only from the canonical pjangler registry
(`http://127.0.0.1:8764/v1/registry`, read-only, refreshed on a bounded
period with last-good kept on failure): the source event's
`working_directory` is resolved against registry `repo_path`s, deepest match
wins, `__registry_status[project].status != ok` entries are skipped.
All registered projects are eligible subject to index health. **Git-identity disambiguation** then
runs: a linked worktree (e.g. `…/33GOD/bloodbank-artifact-sidecar`)
attributes to the repo its git common-dir belongs to (bloodbank), never the
33god umbrella it sits inside; a foreign nested repo is held. Ambiguous or
missing attribution ⇒ durable hold keyed by
`hold_id = sha256(source_event_id, logical_path, sha256)` (provenance kept);
`--hold-show` / `--hold-resolve <hold_id> <slug>` / `--hold-publish
<hold_id>` close the loop with basis `operator_resolution`.

**Path-first.** A file write with an ABSOLUTE logical path is attributed by the
file's own directory (registry containment + the same git-identity check, using
the nearest existing ancestor when the directory was deleted), before the cwd:
BMAD docs for 33god written from a sibling repo's cwd belong to 33god. A file
inside a foreign nested repo is held even from an enrolled cwd; no registered
repo containing the file falls back to the cwd, whose containment check still
holds an escaping path.

**Holds are not write-once.** `main.py --hold-reevaluate [--dry-run|--apply]
[--limit N] [--basis agent_tool_write[,...]]` replays unresolved holds (oldest
first) through the CURRENT rules; `--apply` enqueues the ones that now
attribute (same artifact_id a live write gets), closes them with resolution
`via: hold-reevaluate`, and the running sidecar publishes the outbox. Default
is a dry-run report that also breaks `conversation_reply_delivered` holds down
by cwd bucket and producer (those are not widened: hermes marks every reply
delivered). New hold records persist basis, producer, agent_name, correlation,
cli, thread and invocation; `--hold-publish` converts an absolute logical path
to the project-relative one and applies the denylist.

## Commands and replies (story 5.2)

- **Send.** The command is hand-built (the `bin/bb-emit` pattern), validated with
  `core.validate.validate_envelope` before it can reach the outbox, and sent with an
  awaited JetStream publish. `command_id` (uuid4) is the envelope `id`, the
  `Nats-Msg-Id` and identical on every resend; `idempotency_key` is the validator's
  `project_artifact_create_idempotency_key`. Resends carry `Bb-Resend: <n>`.
- **Reply.** Replies are NOT consumed from a durable. The sidecar holds a core NATS
  subscription to `bloodbank.rpy.project.artifact.create` and applies a reply only when
  `kind == reply`, the type matches and `causationid == data.command_id` of an awaiting
  row. Terminal states: `published`, `duplicate`, `superseded`, `rejected` (plus the
  sidecar's own `deduped` and `legacy`). `accepted` is ignored; `failed` keeps the row
  awaiting. The sidecar declares no durable on BLOODBANK_COMMANDS.
- **A resend is the status query.** After a PubAck the next resend is due in
  `max(ARTIFACT_SIDECAR_REPLY_WAIT_S, backoff)` (default 150 s); after a transport error on the
  existing backoff. Bounded at 20 attempts: exhausted rows keep `--status` nonzero until
  `--retry-outbox`. A `rejected` reply also exits `--status` nonzero (the operator must look).
- **Dedupe against the agent's own publish.** A file the agent publishes on purpose with
  `publish.py` must not be sent twice. The first send of every row is held for
  `ARTIFACT_SIDECAR_PUBLISH_DEDUPE_S` (300 s). Two feeds fill the `publish_shas` table:
  a core subscription to `bloodbank.cmd.project.artifact.create` (other clients' commands,
  ignoring `origin.tool artifact-sidecar`) and a third durable `<durable>-published` on
  `bloodbank.evt.project.artifact.published` (DeliverPolicy.NEW). If the capture's primary file
  sha is known when the row comes due, the row becomes `deduped` and nothing is sent. A row
  already sent once is never deduped (a resend is the status query).
- **Name.** The sanitised project-relative logical path (tail kept) plus `-<artifact_id[:8]>`,
  so a revision supersedes the same location. Kind: two files = folder, one html = page, else file.

## Durability & idempotency

Ordering inside the sidecar: **bytes -> atomic (state+ledger+outbox) ->
send -> reply**.

1. Blob written to the content-addressed store first (fsync + no-clobber
   link; corrupt preexisting blobs refused, never trusted).
2. Artifact row + processed-source ledger + outbox row committed in ONE
   transaction (a crash can never strand an artifact whose command was never
   enqueued, and never enqueues a command with no artifact row).
3. Outbox row carries the fully validated command (schema + invariants
   BEFORE the bus can ever see it).
4. Awaited JetStream publish with `Nats-Msg-Id` = `command_id` (server-side dedupe
   collapses replays). A PubAck is "sent", not "done": only the service's terminal reply
   closes the row.
5. Sends retry on the IDLE TIMER (not only incoming events), exponential backoff,
   bounded 20 attempts; exhausted rows keep `--status` exit nonzero until
   `--retry-outbox` re-arms them.
6. Stale replay of an OLD source event after a newer revision is a no-op
   (processed ledger) — never a reverted revision.
7. An outbox from before the migration is marked `legacy` once, on first open: its rows
   are never published (the old `created` events are history).

Delivery policy: NEW durables get `DeliverPolicy.NEW` (no seven-day dump);
backfill is the explicit `ARTIFACT_SIDECAR_BACKFILL=1` /
`ARTIFACT_VAULT_BACKFILL=1` opt-in. Enable the projector durable BEFORE
artifact events flow (see docs).

`artifact_id = uuid5(project slug, project-relative logical path)`: same
logical file + same bytes = duplicate (no command); same path + new bytes =
revision+1; different path = independent artifact.

## Security posture

- **No execution of incoming content.** Nothing is evaled, rendered, or run;
  mermaid sources are stored and copied as text. The only subprocess is
  `git rev-parse` (fixed argv, timeout) for attribution identity.
- **Read allowlist.** The sidecar's only local reads are its own store and
  state. It never reads the vault, never scans config/cache/secret dirs; a
  defensive denylist (.ssh/.config/.cache/.env/config//secrets//scratch/
  .git/…) applies to every capture — inline included — on the
  project-relative path, before persistence.
- **Path traversal/symlink refusal.** Containment via resolved-path
  commonpath + per-component symlink checks on the ORIGINAL components (a
  within-root symlink cannot hide). Store refs are strict lowercase-hex
  sha256 (traversal/uppercase refused pre-open); fd-based O_NOFOLLOW walks;
  bounded reads; blobs 0600, fan-out dirs 0700, state dbs 0600.
- **Size bounds.** 64 MiB capture cap (schema-enforced), 200k reply scan cap.
- **No network fetches of content.** Only NATS (bus) and the loopback
  registry endpoint. Content refs are sha256 strings, never URLs.
- **No secrets in events.** Path hygiene is schema + invariant enforced.

## Vault projector rules

- Mapping is **explicit config** (`vault-mapping.json`): slug → directory
  relative to the vault root. `bb` → `Projects/Bloodbank` (canonical per
  DeLoDocs/AGENTS.md; the historical `Projects/33GOD/BloodBank` is never
  touched or merged). Unmapped slug ⇒ durable hold (`--holds`,
  `--hold-resolve-map`), never a guessed directory, never lost.
- Full canonical schema + invariants validated BEFORE any store read or
  write; malformed envelopes dead-letter (durable hold).
- Date folder = the artifact's creation time (`data.origin.created_at` — the
  SOURCE event's time), converted to **America/New_York**; fallback
  envelope time.
- Never overwrites at any race: dirfd+O_NOFOLLOW traversal (planted
  symlinks refused), O_EXCL tmp + fsync + no-clobber hard link, dir fsync.
  Conflicting bytes get a DETERMINISTIC `-<sha8>` suffix; the ACTUAL path is
  recorded; crash-after-file-before-DB replays to the identical path (no
  duplicate).
- Source AND render digests + declared lengths verified pre-write; missing
  render = retryable error (never half-projected); render extension from its
  own media type.
- Cannot loop: it publishes nothing.

## Operating

```bash
# local tests (98 checks: schema, invariants, discovery, path safety, store
# hardening, pipeline idempotency, outbox retry/exhaustion, holds, worktree
# attribution, projector adversarial cases, fake-transport runtime contract)
python3 services/artifact-sidecar/test_sidecar.py

# isolated-broker runtime tests (docker nats:2.11-alpine, random port,
# never the sandbox bus)
python3 services/artifact-sidecar/test_broker.py

mise run smoketest:project-artifact-contracts   # offline suite, chained in smoketest:schemas

# sidecar
python3 services/artifact-sidecar/main.py --status            # exit 1 on exhausted/rejected/unresolved holds
python3 services/artifact-sidecar/main.py --hold-show
python3 services/artifact-sidecar/main.py --hold-resolve <hold_id> bb
python3 services/artifact-sidecar/main.py --hold-publish <hold_id>
python3 services/artifact-sidecar/main.py --retry-outbox

# projector
python3 services/artifact-vault-projector/main.py --plan --mapping ops/systemd/artifact-vault-projector/vault-mapping.json --vault-root /tmp/vault
python3 services/artifact-vault-projector/main.py --once ...   # drain backlog, exit
python3 services/artifact-vault-projector/main.py --holds      # unmapped/malformed holds

# ops/live/artifact-live-probe.py is RETIRED by story 5.2: it waits for a
# project.artifact.created event the sidecar no longer emits. Use the proof below.

# LIVE proof of story 5.2 (real bus, the running artifact-service): a probe file becomes an
# artifact.create command, the service replies, the row turns terminal; --dedupe-probe shows
# the agent-publish dedupe path
python3 ops/live/artifact-sidecar-command-proof.py --probe <path> [--dedupe-probe <path>]
```

Install/disable templates: `ops/systemd/artifact-sidecar/` and
`ops/systemd/artifact-vault-projector/` (NOT installed by the repo; parent
operator copies, reviews, enables). Templates install under
`%h/.config/systemd/user/` with explicit paths; the interpreter needs
python3.11+ and `nats-py` (`python3 -m pip install --user nats-py`) — verify
with `python3 -c "import nats"` in the unit's environment before enabling.
Both services are off unless explicitly started — nothing here hooks into
agent CLIs or auto-activates.

Design context: `docs/project-artifact-sidecar.md` (in this worktree).
