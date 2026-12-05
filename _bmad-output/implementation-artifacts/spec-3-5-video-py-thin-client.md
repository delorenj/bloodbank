---
title: 'Story 3.5: video.py thin client'
type: 'feature'
created: '2026-12-05'
status: 'done'
baseline_revision: '2255ba5cbb4d236bf4986580f19e4916d49a73d0'
skillex_baseline_revision: '2151dcc031fe0d74dae1af892dbf6029a599550c'
review_loop_iteration: 0
followup_review_recommended: false
context:
  - '{project-root}/_bmad-output/implementation-artifacts/epic-3-context.md'
  - '{project-root}/_bmad-output/implementation-artifacts/spec-3-4-galleries.md'
warnings: ['oversized']
deferred:
  - summary: >-
      The thin client's --gallery path is not served by the live artifact-service yet, so no live gallery publish through video.py has run.
    evidence: |-
      2026-12-05 follow-up review: ARTIFACTS_VIA_SERVICE=1 video.py --gallery artifact-service-3-5-gallery-proof a.mp4::A::warm b.mp4::B
      passed the live service's contract validation but was answered rejected kind_not_served ("kind 'gallery' is not served yet").
      bloodbank-artifact-service.service runs from ~/code/33GOD/bloodbank at aefd5c6 (story 3-3); story 3-4 (galleries) is only in
      the loop clone until the epic lands. Settle by rerunning the same command after epic 3 lands and the unit redeploys, then
      fetching receipt.manifest_url (2 items) and entry_url.
    location: >-
      skillex all-skills/artifacts/scripts/video.py service_gallery; bloodbank-artifact-service.service deployment
    severity: medium
---

<intent-contract>

## Intent

**Problem:** `video.py` (and `publish.py <video>`, which hands off to it) still probes, encodes and writes R2 itself, so the artifact-service built in 3.2-3.4 is not the only R2 `video` writer, and a single video or a gallery from a producer never goes through the one command.

**Approach:** Behind `ARTIFACTS_VIA_SERVICE` (video.py keeps its default: unset = legacy, as `bus.via_service()` says today), make `video.py PATH` and `video.py --gallery NAME ...` thin clients. Each resolves the token read-only from R2 (stdlib SigV4 listing) or mints one, prints the deterministic URL at once, builds ONE `kind: video|gallery` command whose sources travel as staged refs, sends it with the existing `bus.submit_command` spool/stage/send path and waits up to 30 minutes for the terminal reply. Belsky level: the asker is "my `video.py clip.mp4` run"; the level above is every video or gallery producer that goes through `bus.py` (video.py, `publish.py <video>`, `--gallery`, anything that later calls `bus.build_video_command`). They all get one builder, one 30-minute wait, one receipt shape and `url_changed` handling.

## Boundaries & Constraints

**Always:**
- Clients stay stdlib-only and parse on macOS system Python 3.9 (no boto3, no f-string `=` tricks beyond 3.9, no `match`).
- CLI and flags of `video.py` are unchanged. The service path is selected by `bus.via_service()` (no `default=True` in video.py: `test_video_py_does_not_flip` stays green).
- **Token resolution (service path):** `--token T` → `T`, `token_source: explicit`; `--new` → mint `secrets.token_hex(8)`, `minted`; else the newest R2 page `<token>/<name>` via a read-only stdlib SigV4 `ListObjectsV2` on bucket `video` (credentials `R2_VIDEO_ACCESS_KEY_ID`/`R2_VIDEO_SECRET_ACCESS_KEY`/`R2_VIDEO_ENDPOINT`, else `op read` of the existing `OP_ITEM` fields) → `existing`; no page → mint, `minted`. If the lookup cannot run (no credentials, no `op`, network), mint, say so on stderr in one line, and let the service decide (it replies `url_changed` when the name already has a token). The lookup never writes.
- **Command:** built by a new `bus.build_video_command(...)` sharing the envelope code with `build_create_command`. It must pass bloodbank `validate.assert_contract` + `validate_envelope`:
  - no `url_date`, no `share_token`, no `artifact.title`, audience `internal`, every file a `ref` (staged via `bus.copy_blobs` → spool → `stage_entry`), no `options`.
  - `idempotency_key = uuid5(NS, "r2-video|<slug>||<name>|<manifest_sha256>|<options_sha256>")`, options digest = canonical JSON (`sort_keys`, `(",", ":")`, `ensure_ascii=False`) of `{"video": video minus token_source[, "items": items for gallery]}`.
  - video: source path = the source's basename (backslash/control characters replaced by `-`), poster `poster<suffix>` when `--poster`, captions `captions<suffix>` when `--captions`; `video = {title, description (when non-empty), poster {ref}|{at_seconds}, captions {ref}, indexable, burn_title, encode, token, token_source}`. With both `--poster` and `--poster-at`, the ref wins and stderr says `--poster-at` is ignored.
  - gallery: `files` are the item sources (basename; a repeated basename gets a `<letter>-` prefix), `items = [{path, label, notes?}]` in order, `entry = items[0].path`, `video = {title, description?, encode, token, token_source}`. Labels over 120 characters, notes over 1000, a description over 1000 or a title that the contract refuses → local `Fail` before anything is spooled.
  - `origin.tool = "video.py"`, project from `video_project(args.project)`.
- **Wait and receipt (AD-13):** stderr gets the URL before the wait (`artifacts: publishing <url> through artifact-service (waits up to 30 min)`). `bus.submit_command(..., timeout=bus.VIDEO_REPLY_TIMEOUT)` with `VIDEO_REPLY_TIMEOUT = 1800.0`; an `accepted` reply never ends the wait but is recorded (`out["accepted"] = True`).
  - published/duplicate: receipt `{name, title, share_token, token_source, entry_url, ok: true, state, command_id, idempotency_key, event_ids, url_changed, staged, linkedin_preview_refresh}` (gallery: `gallery, title, share_token, token_source, entry_url, manifest_url, items [{letter, label}], ok, state, command_id, idempotency_key, event_ids, url_changed, staged`). `entry_url` and `share_token` are the reply's final ones. With `url_changed: true` the receipt also has `requested_url` (what was printed first) and stderr says the service kept the name's existing URL.
  - pending: `ok: true`, `state: pending`, `accepted`, the URL printed before (unchanged), exit 0, stderr `artifacts: pending: ...`.
  - superseded: `ok: true`, exit 0, the requested URL.
  - rejected/failed: one JSON line on stderr (`ok: false, state, command_id, entry_url, error, error_code, retryable`), no stdout, exit 1. That builder moves from `publish.service_failure` to `bus.service_failure` (publish keeps the name as an alias), so there is one copy.
  - Every exit 0 prints the receipt JSON and then the URL as the last stdout line; `bus.rejected_notices` lines follow on stderr as in publish.py.
- `--dry-run` on the service path: no ffprobe, no spool, no staging, no send; it resolves the token (skipped with `--offline`, then `share_token`/`entry_url` are null) and prints the plan JSON with `dry_run: true` and no URL line.
- `--list` and `--delete` stay on the legacy code path whatever the flag (read-only listing; delete until story 5.3). `publish.py <video>` and `publish.py --gallery` still call `video.main(argv)` unchanged.

**Never:**
- No service, schema, validator or fixture change in bloodbank. No R2 write, no Cloudflare purge, no ffmpeg/ffprobe call and no `bus.emit_published` on the service path.
- No change to the legacy path's behaviour or output (flag unset/0). No default flip for video.py.
- No plaintext credential in any file; R2 read credentials come from env or `op` at run time. No absolute path, share URL or secret in a command (the existing `command_self_check` hygiene scan applies).
- Never write `_bmad-output/implementation-artifacts/sprint-status.yaml` or edit `deferred-work.md`. Never `git pull/rebase/reset/push` bloodbank-loop (loop mode); skillex commits and pushes as usual.

## I/O & Edge-Case Matrix

| Scenario | Input / State | Expected Output / Behavior | Error Handling |
|----------|--------------|---------------------------|----------------|
| Publish, name new | flag 1, `clip.mp4`, R2 has no `<t>/clip` | `minted` token T; stderr shows `https://v.delo.sh/T/clip` before the wait; one `kind: video` command (1 ref file) passes the validator; reply `published` → receipt `state: published`, `url_changed: false`, last line the URL, exit 0 | none |
| Existing name | R2 lister finds `E/clip` | command token E, `token_source: existing`, URL `.../E/clip` | none |
| Accepted then published | service sends `accepted` then `published` | wait continues past `accepted`; receipt `published` | none |
| url_changed | client sent T, reply `published` with entry_url `.../E/clip`, `url_changed: true` | receipt `entry_url` and `share_token` = E, `requested_url` = T URL, last line `.../E/clip` | none |
| Timeout | only `accepted` (or nothing) within the wait | `state: pending`, `ok: true`, `accepted` true/false, URL unchanged, exit 0, entry stays spooled | none |
| Rejected | reply `rejected` `media_rejected` | stderr JSON with `error_code`, exit 1, entry moved to `.rejected/` | final |
| Lookup unavailable | no R2 credentials / `op` missing | minted token, one stderr note, command still sent | soft |
| Poster + captions | `--poster p.png --captions c.srt --poster-at 3` | 3 ref files (`clip.mp4`, `poster.png`, `captions.srt`), `video.poster = {ref}`, stderr notes `--poster-at` ignored | none |
| Gallery | `--gallery g a.mp4::A::warm b.mp4::B` | one `kind: gallery` command, items A/B with notes on A, receipt has `manifest_url` `.../T/gallery.json` and items | none |
| Dry run | `--dry-run` | plan JSON, no spool entry, no bus connection, no ffprobe | none |
| --list / --delete with flag 1 | | legacy listing / delete functions called, no command built | legacy errors |
| publish.py hand-off | flag 1, `publish.py clip.mp4 --project p` | the same video command (`origin.tool video.py`) | as video.py |
| Bad local input | missing file, non-media suffix, bad `--token`, label > 120 | `ok: false` JSON on stderr, exit 1, nothing spooled | final |

</intent-contract>

## Code Map

Skillex paths are under `~/code/skillex/all-skills/artifacts/` (git submodule `all-skills` of `~/code/skillex`; commit in the submodule, then bump it in `~/code/skillex`, push both).

- `scripts/video.py`:
  - `main` L910-953: add the service branch after `--list`/`--delete`: `if bus.via_service(): gallery → service_gallery(args); one path → service_publish(args)`.
  - Reuse: `slug` L93, `MEDIA_EXT` L72, `TOKEN_RE` L85, `PAGE_KEY` L86, `op_read` L359 (fields `access_key_id`, `secret_access_key`, `endpoint`), `find_token(objs, name)` L399 (works on `{"Key","LastModified"}` rows with ISO strings), `public_url` L419, `video_project` L610, `default_title` L649, `parse_items` L786 (2..26, letters, labels), `Fail` L89, `BUCKET`/`PUBLIC`/`OP_ITEM` L62-64.
  - New: `r2_list(prefix="")` stdlib SigV4 (`service s3`, region `auto`, payload hash = sha256 of the empty body, path-style `<endpoint>/<bucket>?list-type=2[&continuation-token=…]`, `xml.etree` parse, 30 s timeout), `resolve_token(name, args)`, `command_path(name)`, `SOURCE_TYPES` media-type table, `service_publish`, `service_gallery`, a shared `_service_submit(...)` that does spool-room check → `bus.copy_blobs` → build → `bus.submit_command` → receipt.
  - Docstring L1-38: add a "Via artifact-service" paragraph.
- `scripts/bus.py`:
  - `via_service` L776 docstring: video.py now has a service path but keeps default False.
  - `build_create_command` L920-1002: factor the envelope block (L966-996) into a helper shared with the new `build_video_command`; keep `build_create_command` refusing video kinds (`test_local_checks_refuse_what_the_contract_refuses` "video kind").
  - `command_self_check` L854-904: branch for kinds video/gallery (no url_date/share_token, refs only, token/token_source, items rules) — local mirror of `validate._create_video_shape` L1380-1492.
  - New constants `VIDEO_KINDS`, `VIDEO_HOST = "r2-video"`, `VIDEO_REPLY_TIMEOUT = 1800.0`; `video_options_sha256`, video idempotency key (mirror `validate.project_artifact_video_options_sha256` L972 and `project_artifact_create_idempotency_key` L988), `video_url_for(token, name, base)`.
  - `_await_replies` L1595 / `submit_command` L1667: record an `accepted` reply for the wanted command (`out["accepted"]`), still not terminal.
  - New `service_failure(result, entry_url, token=None)` moved from `publish.py` L384-395.
  - Reuse unchanged: `copy_blobs` L1073, `check_spool_room` L1054, `discard_blobs`, `stage_entry`, `rejected_notices` L1534, `event_slug`, `file_entry`, `manifest_sha256`, `derive_ids`.
- `scripts/publish.py`: `service_failure` becomes `service_failure = bus.service_failure`; video hand-off L557-564 unchanged.
- `scripts/receipt_fixture.py` `make_reply` L39: add the `r2-video` branch (artifact_id `derive_ids("r2-video", slug, None, name, …)[0]`, `entry_url` `https://v.delo.sh/<token>/<name>` with an overridable token) so video replies pass the reply validator.
- `scripts/test_publish_service.py`: `Harness`, `FakeService`, `FakeMc` L61-354 are the fake bus and staging to reuse; `VALIDATE` from `test_bus.py` (bloodbank at `$BLOODBANK_REPO`, default `~/code/33GOD/bloodbank`, which already has the 3.1 video contract).
- `SKILL.md` L68-141 (Video, `--gallery`) and L190-200 ("Via artifact-service"): document the flag for video.py, the 30-minute wait, `url_changed`, pending.
- Service reference (read-only, bloodbank-loop): `services/artifact-service/artifact_service/pipeline.py` `_process_video` L590 (resolve → accepted → bind → url_changed), `_resolve_token` L661 (ledger binding, else R2 page, else sent token: `--new`/`--token` lose to an existing binding), `contract.build_reply` L456 (`url_changed`); reply fixtures `services/agent-hooks/tests/fixtures/project.artifact.create.reply.video.published.json`, `.reply.accepted.json`; command fixtures `.command.video.json`, `.command.gallery.json`.
- Live proof template: `ops/live/artifact-service-r2-publish-proof.py` (`make_clip` L127, `fetch` L164 with a User-Agent).

## Tasks & Acceptance

**Execution:**
- [x] `scripts/bus.py` -- constants, envelope helper, `build_video_command`, video branch of `command_self_check`, options digest + key, `video_url_for`, accepted capture, `service_failure` -- one builder and one wait for every video producer.
- [x] `scripts/publish.py` -- `service_failure` alias -- one copy of the failure record.
- [x] `scripts/receipt_fixture.py` -- `make_reply` r2-video branch -- valid video replies for tests and callers.
- [x] `scripts/video.py` -- `r2_list`, `resolve_token`, `service_publish`, `service_gallery`, `main` branch, docstring -- the thin client.
- [x] `scripts/test_video_service.py` (new) -- one test per I/O-matrix row (fake bus + FakeMc + mocked `r2_list`), plus: every built command passes `VALIDATE`; the idempotency key equals `VALIDATE.project_artifact_create_idempotency_key`; a SigV4 test against a local stdlib HTTP server that checks the Authorization header shape and parses a 2-page ListObjectsV2 response; `forbid` R2/ffmpeg/emit calls on the service path; Python 3.9 parse (`ast.parse(..., feature_version=(3, 9))`).
- [x] `SKILL.md` -- video via the service.
- [x] `ops/live/artifact-service-video-client-proof.py` (new, bloodbank-loop) + `ops/live/evidence/artifact-service-3-5/video-client-proof.json` -- make a 2 s lavfi clip, run `ARTIFACTS_VIA_SERVICE=1 python3 <skill>/scripts/video.py clip.mp4 --name artifact-service-3-5-proof --project bloodbank` against the live service, assert `state: published` (or `duplicate`), URL last line == receipt `entry_url`, fetch the page (`text/html`, has `<video` and an mp4 `<source>`), fetch the mp4 and decode it end to end with `ffmpeg -f null`, optionally play it in headless Chromium (`video.play()` resolves, `currentTime > 0`; skipped with a note when Playwright is missing), write evidence without secrets, print `PASS all checks`.
- [x] `services/artifact-service/README.md` -- one line under the video section pointing at the thin client and the proof.

**Acceptance Criteria:**
- Given `ARTIFACTS_VIA_SERVICE=1`, when `video.py clip.mp4` runs, then no R2 write, purge, ffmpeg or `emit_published` happens in the client, exactly one `bloodbank.project.artifact.create` command of kind video is sent, and the receipt's last line is the URL the service published.
- Given the flag unset or 0, when `video.py` runs, then the legacy code path runs exactly as before (existing tests unchanged).
- Given the live service on big-chungus, when the live proof runs, then it exits 0 having published a clip through the service and decoded/played the mp4 the player page serves.
- Given the whole skillex scripts suite, when it runs, then every existing test still passes.

## Spec Change Log

## Review Triage Log

### 2026-12-05 — Review pass
- verdicts: 32 findings — high 0, medium 5, low 20, false 7, maybe-false 0
- findings:
  - `[low]` `[reject]` (blind) 30-min wait outlasts an agent's 10-min foreground tool timeout — AD-13 mandates the 30-min wait; the URL is printed first and the command is already sent and spooled, so a killed client loses only the receipt; a no-wait flag is new surface.
  - `[false]` `[reject]` (blind) idempotency key includes the token so a failed lookup defeats dedup — the key is the contract's (`validate.project_artifact_create_idempotency_key` strips only token_source and `assert_contract` checks it); the client cannot deviate.
  - `[false]` `[reject]` (blind) `url_changed` fires falsely on a different public base; token_stem can disagree — when `final != url` the printed URL really differs from the published one, so flagging it is accurate; token_stem only falls back on a contract-violating URL with no hex token.
  - `[low]` `[patch]` (blind) `superseded` prints the requested URL, not the reply's — the service builds the superseded reply from the bound token (`pipeline.py` _process_video); fixed: superseded takes the reply `entry_url`/token, new test `test_superseded_shows_the_url_the_reply_names`.
  - `[low]` `[patch]` (blind) proof checks pass without proving their claim (stderr OR, "exactly one command" label, unused REPO; `mc` claim false — bus stages via `mc`) — fixed: stderr check matches `requested_url or url`, label is "the command carried one staged source", REPO removed.
  - `[medium]` `[patch]` (blind) live evidence is a 0.7 s `duplicate`, never a fresh encode — fixed: the clip gets a per-run `comment` tag so every run is new bytes and must be `published`; reran live: `published`, 2.1 s, decoded and played in Chromium.
  - `[low]` `[patch]` (blind) vacuous/brittle tests (clash test, 1800>120 assertion, `default=True` grep, 3.9 stdlib skip, f-string regex) — clash test rewritten (source `poster.mp4` + `--poster other.mp4` → clash Fail, nothing spooled), the vacuous assertion removed; the rest are rejected as low heuristics whose fix adds machinery.
  - `[false]` `[reject]` (blind) no PING/PONG keepalive during the 30-min wait — `bus._Conn._op` answers server `PING` with `PONG` (bus.py:562) inside `next_reply`.
  - `[low]` `[reject]` (blind) the local shape/key mirror is unchecked without a bloodbank checkout — the verification runs both suites against a checkout (default and the loop clone); a golden-key fixture adds a second source to keep in sync.
  - `[low]` `[patch]` (blind) SKILL.md says receipt fields are unchanged and points "below" to a section above; pending/poster-at/superseded undocumented — fixed wording, added the receipt additions, pending `accepted`, superseded and `--poster-at` notes, "above".
  - `[false]` `[reject]` (blind) gallery silently drops --poster/--captions/--burn-title/--indexable — legacy `cmd_gallery` ignores them too; the CLI is unchanged by contract.
  - `[low]` `[reject]` (blind) whole-bucket listing per publish, three `op read` calls, `urllib.request.quote` — same shape as legacy `find_token` and the service's `R2VideoSink.find_token` (keys are token-first, no prefix exists); cosmetic.
  - `[low]` `[reject]` (edge) a NATS drop mid-wait ends as pending with a "no reply within 1800s" detail — pending + spool + resend is the documented outcome; reconnect logic is new behaviour for a rare event.
  - `[medium]` `[patch]` (edge) proof records a page that will not play as "skipped" and still passes — fixed: only a missing Playwright or a Chromium launch failure skips; load/play errors return `{"error"}` and fail the check.
  - `[low]` `[reject]` (edge) proof tracebacks on URLError/TimeoutExpired leave the old evidence file — the run still exits non-zero with a traceback; wrapping every step adds machinery to an operator script.
  - `[low]` `[patch]` (edge) stderr check OR-ed with `requested_url` — same fix as the blind proof-checks row.
  - `[low]` `[patch]` (edge) "exactly one command was staged and sent" tests only `staged == 1` — relabelled (same group).
  - `[medium]` `[patch]` (edge) committed evidence is `duplicate` — same group as the blind evidence row; fresh `published` evidence committed in 7ef446b.
  - `[low]` `[reject]` (edge) hygiene refusals happen after the blob copy — title/description length and labels are checked before; the remaining refusals are rare and `discard_blobs` cleans up in `finally`.
  - `[false]` `[reject]` (edge) spurious url_changed from a differing base — as the blind row: a differing URL is a real change from what was printed.
  - `[low]` `[patch]` (edge) receipt keeps the requested `token_source` for a replaced share_token — fixed: on url_changed the receipt says `token_source: existing` (test updated).
  - `[low]` `[reject]` (edge) `IsTruncated` without a continuation token returns a partial listing — S3/R2 always send `NextContinuationToken` with a truncated V2 page; the service's lister has the same stop rule.
  - `[false]` `[reject]` (edge) SigV4 signs `host` with an explicit `:443` that http.client drops — urllib sends `request.host` (the netloc verbatim) as Host, so signed and sent values match.
  - `[low]` `[patch]` (edge) SKILL.md "below" should be "above" — fixed (SKILL.md group).
  - `[low]` `[patch]` (edge) the clash test does not test a clash — rewritten (test group).
  - `[low]` `[patch]` (edge) misleading test name for the no-flag/same-URL case — renamed `test_a_reply_with_the_sent_url_and_no_flag_is_not_a_change`.
  - `[medium]` `[patch]` (verification-gap) the 30-min wait handed to `submit_command` is not pinned — new `test_the_client_hands_the_video_wait_to_the_bus` spies on `bus.submit_command` and asserts it gets `bus.VIDEO_REPLY_TIMEOUT`.
  - `[low]` `[patch]` (verification-gap other) the clash branch has no real test — rewritten (test group).
  - `[low]` `[patch]` (verification-gap other) stderr check passes on any URL change — fixed (proof-checks group).
  - `[low]` `[patch]` (verification-gap other) `VIDEO_REPLY_TIMEOUT > 120` adds nothing — removed.
  - `[medium]` `[patch]` (intent) the live proof only reached the duplicate/replay path — fixed with the per-run clip (evidence group); url_changed, pending, rejected and gallery stay fake-bus-only by the spec's proof scope.
  - `[false]` `[reject]` (intent) the skillex commit only bumps a pointer — the code is in the all-skills submodule commits 7a2e645 and 1625a0c; bafea09/8df7df1 are the parent bumps.

### 2026-12-05 — Review pass
- verdicts: 41 findings — high 0, medium 2, low 25, false 14, maybe-false 0
- findings:
  - `[low]` `[reject]` (blind) re-running after `pending` mints a second token and a second command — the service binds the name on the first command and answers the second with `url_changed` to that token (proven live this pass); an extra encode on a user-chosen rerun is rare, and remembering pending tokens adds state.
  - `[low]` `[reject]` (blind) the 30-min wait is silent and SIGINT/SIGTERM during it gives no receipt — carried: the 30-min wait vs tool timeouts row; the signal half is new: the URL is printed and the command spooled before the wait, so an interrupt loses only the receipt; a handler adds a branch for a rare event.
  - `[false]` `[reject]` (blind) no NATS keepalive across the 30-min wait — carried: `bus._Conn._op` answers server PING with PONG inside `next_reply`.
  - `[low]` `[reject]` (blind) the live proof could pass on a stale cached page — needs a service-side purge failure (story 3-3's proof scope); the per-run clip gives a new digest-named mp4 each run; binding the served bytes to the run adds machinery.
  - `[low]` `[reject]` (blind) proof tracebacks on URLError/TimeoutExpired leave the old evidence — carried.
  - `[false]` `[reject]` (blind) the proof requires `mc` but never uses it — carried: `bus` stages via `mc` (bus.py:1365).
  - `[low]` `[reject]` (blind) the proof leaves R2 objects and rewrites the evidence every run — the evidence file is the proof's intended, committed output; the objects stay under one name (residual risk already recorded).
  - `[low]` `[reject]` (blind) poster/captions types are not checked before staging — an unsupported file is rejected by the service with a clear error; unlikely input, and the check adds a guard.
  - `[low]` `[reject]` (blind) whole-bucket listing per publish; truncated page without continuation token — carried.
  - `[low]` `[patch]` (blind) superseded and pending receipts are inconsistent with the documented fields — superseded now goes through the published branch (url_changed, requested_url, token_source, event_ids); SKILL.md now says pending has no event_ids/url_changed.
  - `[low]` `[reject]` (blind) `--token` with `--new` silently prefers `--token`; `--dry-run` skips the spool-size refusal — same precedence as the legacy path (CLI unchanged by contract); a dry run is a plan and the real run refuses.
  - `[false]` `[reject]` (blind) one env var with two defaults is undocumented at the publish.py hand-off — SKILL.md L145 ("Unset or `0` keeps everything above") and L234-236 document it.
  - `[low]` `[reject]` (blind) `urllib.request.quote` instead of `urllib.parse.quote` — carried (cosmetic).
  - `[low]` `[patch]` (blind) opaque dry-run assertion in `test_dry_run_builds_nothing` — removed; `json.loads(out)` already fails on any line after the JSON.
  - `[low]` `[reject]` (blind) no test for a gallery with the same bytes under two names — `copy_blobs` returns one result per source even for equal digests; a test adds nothing a user meets.
  - `[false]` `[reject]` (blind) `copy_blobs`/digests zip can misalign on dedup — `copy_blobs` appends one `(sha, size)` per source (bus.py:1286-1287); no dedup.
  - `[low]` `[patch]` (edge) superseded with a different token keeps a stale token_source and no url_changed — same group as the blind superseded row; test `test_superseded_shows_the_url_the_reply_names` now asserts url_changed, token_source existing, requested_url and the stderr note.
  - `[false]` `[reject]` (edge) false url_changed on a differing public base — carried.
  - `[low]` `[reject]` (edge) the URL is printed only after the spool copy — the Always clause requires it before the wait, which holds; a local copy delays it seconds at most, and printing earlier would show URLs for runs that then fail locally.
  - `[low]` `[reject]` (edge) hygiene refusals after the blob copy — carried.
  - `[low]` `[reject]` (edge) unsupported poster/captions type staged then rejected late — same as the blind row.
  - `[false]` `[reject]` (edge) gallery silently drops poster/captions/burn-title/indexable — carried.
  - `[low]` `[reject]` (edge) `IsTruncated` without a continuation token — carried.
  - `[low]` `[reject]` (edge) bad `--token` passes `--dry-run --offline`; `--token` with `--new` — a dry offline plan resolves nothing by design; the real run validates; precedence matches legacy.
  - `[low]` `[reject]` (edge) KeyboardInterrupt during the wait gives a traceback — same as the blind wait row.
  - `[low]` `[reject]` (edge) proof exceptions skip the evidence write — carried.
  - `[low]` `[reject]` (edge) proof early returns (no video.py, no ffmpeg/mc) leave old evidence — same claim as the carried traceback row; operator script, the run still exits 1.
  - `[false]` `[reject]` (edge) the proof accepts only `published` though the spec allows `duplicate` — each run encodes new bytes (per-run tag), so a duplicate would mean the proof is broken; failing it is correct.
  - `[low]` `[reject]` (edge) claim "prints the URL at once" vs print after copy — same as the edge print-order row.
  - `[low]` `[patch]` (edge) SKILL.md says every receipt adds event_ids/url_changed — same group as the blind superseded row; wording fixed.
  - `[medium]` `[defer]` (verification-gap) the client gallery path has no live proof — ran it live this pass: the command passed the live validator but the running unit (canonical checkout aefd5c6, pre-3-4) answers `kind_not_served`; deployment sequencing, not this diff; deferred with the command that settles it.
  - `[low]` `[reject]` (verification-gap) the playback check can skip and the proof still reports ok — the spec allows a skip when Playwright is missing and the evidence records `playback.skipped`; a flag adds surface.
  - `[low]` `[reject]` (intent) the receipt and url_changed handling live in video.py, not bus.py, so a future direct caller of `build_video_command` would not inherit them — no such caller exists today; moving the receipt into bus.py is a refactor, not a direct correction.
  - `[false]` `[reject]` (intent) superseded shows the reply's URL, not the requested one — the requested URL is not published when the tokens differ; in the normal case they are equal; the reply URL is the live one.
  - `[false]` `[reject]` (intent) url_changed without the flag and the token_source rewrite go beyond the intent — carried (false url_changed row and the token_source patch row).
  - `[low]` `[reject]` (intent) some refusals happen after the copy, not before — carried (hygiene after copy).
  - `[false]` `[reject]` (intent) gallery basename prefix reading — the diff matches a defensible reading and a test pins it; no bad outcome.
  - `[false]` `[reject]` (intent) Python 3.9 compatibility is only parse-checked — ran it: `uv run --python 3.9 --with jsonschema python -m unittest test_video_service` on CPython 3.9.25: 60 tests OK (1 skip), and bus/video/publish import.
  - `[false]` `[reject]` (intent) legacy output is not exercised by the new tests — the unchanged legacy tests run in the full suite: 207 passed.
  - `[medium]` `[defer]` (intent) galleries, url_changed, pending and rejected are proven only on the fake bus — ran live this pass: url_changed (`--new` on the proof name → kept `0a0024fe9ba720b2`, `requested_url` set, stderr note) and rejected (stderr JSON, exit 1, `.rejected/` entry, notice on the next run) behave as specified; the gallery part shares the verification-gap deferral.
  - `[false]` `[reject]` (intent) uncommitted sprint-status.yaml edit — the orchestrator owns that file; not this story's change.

## Design Notes

- The service has the final say on tokens (3.3): `--new` and `--token` are honoured only when the name has no binding yet; otherwise the reply says `url_changed` and the receipt shows the kept URL. That is AD-13's rule, so the client does not try to second-guess it.
- Read-only lookup failure mints instead of failing: a Mac without R2 credentials still publishes, and the service corrects the URL. The cost is one `url_changed` receipt instead of the immediate URL being right.
- Example url_changed receipt tail: `"requested_url": "https://v.delo.sh/a3f0…/demo", "entry_url": "https://v.delo.sh/7e2c…/demo", "url_changed": true` then `https://v.delo.sh/7e2c…/demo` as the last line.
- Large sources: the spool keeps a copy until the reply (AD-13), so a source over `ARTIFACTS_COMMAND_SPOOL_MAX_MB` (default 2048) is refused locally with the existing `SpoolFull` message; that is the documented cap, not a new limit.

## Verification

**Commands:**
- `cd ~/code/skillex/all-skills/artifacts/scripts && python3 -m pytest -q -p no:cacheprovider .` -- expected: all pass.
- `cd ~/code/skillex/all-skills/artifacts/scripts && BLOODBANK_REPO=/home/delorenj/code/bloodbank-loop python3 -m pytest -q -p no:cacheprovider test_video_service.py` -- expected: all pass against the loop clone's validator too.
- `python3 ops/live/artifact-service-video-client-proof.py` (bloodbank-loop) -- expected: exit 0, `PASS all checks`.

## Auto Run Result

**Status: done** (follow-up review pass, 2026-12-05)

**Summary.** With `ARTIFACTS_VIA_SERVICE=1`, skillex `video.py PATH` and `video.py --gallery` (and `publish.py <video>` / `--gallery`, which hand over to it) are thin clients of artifact-service: read-only token lookup, URL first, one `kind: video|gallery` command with staged refs, a 30-minute wait, AD-13 receipts. The default stays legacy. This follow-up pass reviewed the whole story diff (both repos) with four layers, patched the superseded receipt and two small doc/test items, and ran the url_changed, rejected and gallery paths live.

**Files changed (this pass, skillex all-skills 495dbe7, parent bump 5e17de7, both pushed).**
- `artifacts/scripts/video.py`: `superseded` goes through the published/duplicate branch, so it gets `event_ids`, `url_changed`, `requested_url` and `token_source: existing` when the reply names another token.
- `artifacts/scripts/test_video_service.py`: the superseded tests assert those fields and the stderr note; the redundant dry-run assertion is removed.
- `artifacts/SKILL.md`: receipt fields per state (pending has no `event_ids`/`url_changed`); superseded shares the url_changed handling.
- bloodbank-loop `ops/live/evidence/artifact-service-3-5/video-client-proof.json`: refreshed by the live proof rerun.

**Review findings.** 41 findings: 0 high, 2 medium, 25 low, 14 false.
- Patched: 2 low entries (superseded/pending receipt consistency with SKILL wording; the opaque dry-run assertion).
- Deferred: 1 medium entry (live gallery through the client is not served until story 3-4 is deployed; see `deferred`).
- Rejected lows, each with its reason in the triage log: rerun after pending, signal during the wait, stale-page proof, proof evidence on crashes/early returns, R2 objects left by the proof, poster/captions type check, listing cost and truncation, `--token`+`--new` and dry-run size, `urllib.request.quote`, same-bytes gallery test, URL printed after the copy, refusals after the copy, playback skip, receipt logic living in video.py rather than bus.py.
- False: NATS keepalive, `mc` use, the env-default docs, copy_blobs alignment, url_changed on a differing base, gallery flags, the proof's published-only check, superseded URL choice, url_changed beyond intent, basename prefix, 3.9 parse-only, legacy tests, sprint-status.

**Follow-up review: not recommended (false).** Follow-up pass with no high patched (patched: 2 low, 0 medium, 0 high).

**Verification.**
- `python3 -m pytest -q -p no:cacheprovider .` in skillex `artifacts/scripts`: 207 passed, 155 subtests.
- `BLOODBANK_REPO=/home/delorenj/code/bloodbank-loop python3 -m pytest -q -p no:cacheprovider test_video_service.py`: 60 passed, 60 subtests.
- CPython 3.9.25 (`uv run --python 3.9 --with jsonschema python -m unittest test_video_service`): 60 tests OK, 1 skipped; bus/video/publish import.
- `python3 ops/live/artifact-service-video-client-proof.py`: PASS all checks (fresh `published`, mp4 decoded, Chromium playback).
- Live, extra: `video.py clip.mp4 --name artifact-service-3-5-proof --new` → `url_changed: true`, kept token `0a0024fe9ba720b2`, `requested_url` the minted one, stderr note, last line the kept URL. `video.py --gallery artifact-service-3-5-gallery-proof ...` → `rejected kind_not_served` handled per spec (stderr JSON, exit 1, `.rejected/` entry; I removed that entry afterwards).

**Residual risks.**
- The live unit `bloodbank-artifact-service.service` runs from `~/code/33GOD/bloodbank` at aefd5c6 (pre-3-4), so `--gallery` through the service is rejected `kind_not_served` until epic 3 lands and the unit redeploys (deferred item).
- R2 objects for `artifact-service-3-5-proof` keep accumulating one encode per proof run; the live gallery attempt wrote nothing (rejected before any write).
- `BLOODBANK_COMMANDS.max_age` is still 1 day (epic note).
- `sprint-status.yaml` carries the orchestrator's uncommitted edit; this run did not touch or commit it.
