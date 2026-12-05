---
title: 'Story 3.2: Service video encode'
type: 'feature'
created: '2026-12-04'
status: 'done'
baseline_revision: 'cf37f8849b75ced4923ad3d58df5ec7d323b741c'
review_loop_iteration: 0
followup_review_recommended: false
context:
  - '{project-root}/_bmad-output/implementation-artifacts/epic-3-context.md'
  - '{project-root}/_bmad-output/implementation-artifacts/spec-3-1-video-contract.md'
warnings: ['oversized']
deferred:
  - |
    ledger fact_by_key joins outbox and ledger on idempotency_key without an index; add one if
    the ledger grows (review 3-2 #8).
  - |
    The duplicate check and sink verify re-hash every output via sink.sha256; the R2 sink in 3.3
    should answer from stored metadata (x-amz-meta sha256) instead of reading video bytes back (#9).
  - |
    Prune deletes the previous version's media while its page may still be cached for 60 s at
    the edge; 3.3's Cloudflare purge should purge the page before or with the prune (#10).
  - |
    Captions are tagged srclang=en/label=English unconditionally; add a language option when the
    contract grows one (#12).
  - |
    Pin the heartbeat during sink put/verify/duplicate with slow sink fakes when the R2 sink lands
    in 3.3 (#19).
  - |
    has_space assumes output <= source size; a low-bitrate source transcoded at maxrate 8M can
    exceed it. ENOSPC now answers insufficient_disk, but a duration*8Mbit/s estimate would
    refuse up front (#22).
  - |
    Remaining test gaps: probe/needs_encode edge cases, a real HDR tonemap encode, build_fact
    failing after an encode, and concurrent same-key deliveries if the heavy lane ever grows past 1
    (#11, #18).
  - summary: >-
      Two locations (different project slugs) that send the same token and name write to one sink
      prefix, so the second overwrites and prunes the first's media without a token_conflict.
    evidence: |-
      _check_token only refuses a page under the prefix for another NAME; the same name from
      another location passes, and the location lock is per location, not per token. Token
      ownership is token resolution, which the intent assigns to 3.3 (it also carries 3.1's
      slug-scoped r2-video ordering-location deferral). Unreachable in 3.2: the live unit is unwired.
    location: >-
      services/artifact-service/artifact_service/pipeline.py:_check_token
    severity: medium
---

<intent-contract>

## Intent

**Problem:** artifact-service answers every valid `kind: video` command `rejected`/`kind_not_served`: probe, encode, poster, captions and the player page live only in skillex `video.py`, so every video producer still encodes on the agent's own CPU and outside the one door.

**Approach:** Move the probe/encode/audiogram/poster/captions/page logic into `artifact_service/video.py` behind an injectable command runner, and add a video path to the pipeline on the heavy lane: `accepted` reply first, free-disk check, materialize staged refs to a per-key work dir, encode under `heavy` with `+WPI` progress, write the outputs to a `VideoSink` port, verify, prune, then the one commit with a fact over the OUTPUT manifest. 3.2 ships a local-directory sink only (no R2 write, story 3.3). Belsky level: the asker is "my clip gets encoded by the service"; the level above is every video producer (video.py 3.5, bb-emit, future sidecars) getting one encoder with one crash/disk/rejection discipline, and 3.3/3.4 plugging R2 and galleries into the same path.

## Boundaries & Constraints

**Always:**
- Service code stays stdlib-only; tests use fakes (no ffmpeg needed except one `skipif`-guarded real-encode test). ffmpeg/ffprobe/heavy are subprocesses behind a `Runner` port.
- Kind `video` is served only when `Ports.video` (sink) AND `Ports.encoder` are set; otherwise, and for kind `gallery` always (story 3.4), the reply stays `rejected`/`kind_not_served`. The live runtime (`__main__`, `adapters/nats_bus.py`) wires neither in 3.2, so the live service keeps answering `kind_not_served` until 3.3 wires R2 — a fact must never name a `v.delo.sh` URL whose bytes were not written there.
- Every non-replayed served video command gets one `accepted` reply (built with `build_reply(state="accepted")`, not ledgered, best effort: a publish failure is logged, not fatal) before the location lock, then exactly one terminal reply. Contract refusals and `kind_not_served` get no `accepted`.
- Order: final-row replay -> accepted -> location lock -> head (duplicate / superseded, same rules as page/file) -> resume-or-(disk check -> materialize + re-hash -> policy -> encode) -> build fact -> sink put (media, then page last) -> sink verify -> prune -> one commit -> reply -> ack -> outbox. Nothing reaches the sink before the encode finished and the fact built.
- Work dir: `<work_root>/<idempotency_key>/` with `src/` and `out/`; `out/done.json` is written last (tmp+rename) and lists every output with sha256/bytes/media_type. A dir with a valid `done.json` is a finished encode and is reused (resume) instead of re-encoding.
- Cleanup: removed after every terminal answer (published, duplicate, superseded, rejected, failed incl. retries exhausted); on a transient nak everything but a finished encode is removed; `VideoEncoder.recover()` (run once in `Pipeline.__init__` when an encoder is set) removes dirs without `done.json` and finished dirs older than 24 h.
- Disk: before materializing, `free(work_root) >= 2 * view.bytes_total + reserve` (reserve default 1 GiB, injectable); else answer `failed`, code `insufficient_disk`, retryable true, non-final, nothing fetched. A resume skips both the check and materialization.
- Materialize streams each ref to a file (`Staging.fetch_to(sha256, dest)`, fallback to `fetch` when a staging port lacks it) and re-hashes the file (sha256 + length) -> `rejected`/`digest_mismatch` on mismatch; missing blob -> `failed`/`staged_blob_missing` as today.
- Policy: `ports.policy.check(view, items)` runs on the input files; a file of `KEY_SCAN_LIMIT` bytes or more is passed with empty data (the key scan never applied to it anyway), smaller ones with their bytes.
- Deterministic media failures -> `rejected`, retryable false, final, never naked: ffprobe/ffmpeg exit code > 0, no video/audio stream (`media_rejected`), a runner timeout (`media_timeout`, default 7200 s per call). Transient -> nak with backoff: exit by signal (returncode < 0), tool not found, sink/verify errors. Rejection messages never carry absolute paths (work dir replaced by `<work>`, ≤ 300 chars).
- Transcode and audiogram run as `[heavy, ffmpeg, ...]` when a heavy binary is configured (default `shutil.which("heavy")`, else `~/.local/bin/heavy` if it exists, else none); probes, remux, poster and captions do not. The runner calls `delivery.progress()` at least every 10 s while a subprocess runs.
- Outputs under the token (paths relative to `<token>/`): `<name>-<sha10>.mp4` (video/mp4), `<name>-<sha10>.jpg` (image/jpeg), optional `<name>-<sha10>.vtt` (text/vtt), and the page `<name>` (text/html). Media cache `public, max-age=31536000, immutable, no-transform`; page `public, max-age=60, no-transform`.
- Page: video.py's player page (og:/twitter: tags absolute under the video base, default `https://v.delo.sh`, canonical = entry URL, robots noindex unless `indexable`), except the `<video>` `src`/`poster`/`<track>` are bare relative filenames so the page plays from any static host. Entry URL = `<video_base>/<token>/<name>` in accepted, published, duplicate replies and the fact.
- Fact: `files` = the output manifest (cap rule unchanged), id via `project_artifact_published_ids` (covers outputs, != idempotency_key). Duplicate = head key + meta match, not deleted, the head fact found via `Ledger.fact_by_key(key)` and every output's sink sha256 matching; reply `event_ids` = that fact's id; no encode.
- A token whose sink prefix already holds a page for another name -> `rejected`/`token_conflict` before any put (prune would otherwise delete that video).

**Never:**
- No R2 adapter, Cloudflare purge, token resolution or `url_changed` (3.3); no gallery build (3.4); no skillex edits (3.5).
- No contract/schema/validator change; no new error-code registry; no change to page/file/folder behavior or their tests' expectations.
- No video bytes in memory beyond small files; never log or put paths/bytes in envelopes.
- Never write `_bmad-output/implementation-artifacts/sprint-status.yaml`.

## I/O & Edge-Case Matrix

| Scenario | Input / State | Expected Output / Behavior | Error Handling |
|----------|--------------|---------------------------|----------------|
| Happy path | staged h264-needing source + poster ref + srt captions | replies `accepted` then `published`; sink holds mp4/jpg/vtt/page under `<token>/`; fact files = outputs; transcode argv starts with `heavy`; progress > 0; work dir gone | No error expected |
| Replay | same command_id after published | byte-identical reply, no `accepted`, no encode, no put | n/a |
| Duplicate | new command_id, same key | `accepted` then `duplicate`, event_ids = first fact id, no encode | n/a |
| Crash mid-encode | process dies while ffmpeg runs (partial out, no done.json) | restart: recover() removes the dir; redelivery re-encodes, `published` once, sink holds exactly the outputs | n/a |
| Failure after encode | sink put raises transient | nak; finished encode kept; redelivery resumes (no second ffmpeg encode) and publishes | nak backoff |
| Bad media | ffprobe exit 1 / no streams; or ffmpeg encode exit 1 | `rejected` `media_rejected`, retryable false, final, nothing in sink, work dir gone | no nak |
| Killed encode | ffmpeg returncode -9 | nak (transient) | backoff; at delivery 20 `failed` + dead-letter, work dir gone |
| Low disk | free < 2×bytes+reserve | `failed` `insufficient_disk`, retryable, non-final, no staging fetch; resend after space frees -> `published` | n/a |
| Digest mismatch | staged blob bytes ≠ declared sha | `rejected` `digest_mismatch` | n/a |
| Audio-only source | probe finds audio only | audiogram encode (argv has `showwaves`, under heavy), poster at 0.4×duration | n/a |
| Token conflict | sink has `<token>/<other-name>` | `rejected` `token_conflict`, no put/delete | n/a |
| Not served | gallery command; or video with no video ports | `rejected` `kind_not_served`, no `accepted` | n/a |

</intent-contract>

## Code Map

- `services/artifact-service/artifact_service/pipeline.py` -- `_run` L300-337 (gate at L306 becomes the served/not-served rule; route served video to a new `_process_video`); `_process` L355-431 is the page/file template to mirror (head/duplicate/superseded L368-404, `_location_row` L445, `_is_late_resend`/`_is_out_of_order` reuse as-is); `_prebuild` L339 must build only the reply for video (fact needs outputs); `_materialize` L509 (bytes, inline) stays for page/file; `_answer_error` L637, `_transient` L666 and `_exhausted` L691 reuse. Add `VideoSink` protocol, `Ports.video`/`Ports.encoder`, optional `Staging.fetch_to`, `Pipeline(..., video_base=DEFAULT_VIDEO_BASE)`, `recover()` call in `__init__`.
- `services/artifact-service/artifact_service/contract.py` -- add `DEFAULT_VIDEO_BASE = "https://v.delo.sh"`; `entry_url` L147 returns `<video_base>/<token>/<name>` for r2-video (add `video_base` kwarg, keep length check in `validate_command` L330); `_reply_artifact` L392 r2-video branch -> `entry_url`, no `share_token_sha256`; `_fact_data` L495 / `build_fact` L542 / `fact_event_id` L537 accept `outputs` (list of `{path, sha256, bytes, media_type}`) used as `files` for r2-video and an entry URL branch. CommandView: expose `video` options (deep copy of `artifact.video`) — `title` already prefers `video.title` (L284), prefix is `<token>/` (L258).
- `services/artifact-service/artifact_service/ledger.py` -- add `fact_by_key(idempotency_key) -> str | None`: envelope_json of the newest outbox row joined to a ledger row with that key and state `published`. No schema change.
- `services/artifact-service/artifact_service/video.py` (new) -- from `~/code/skillex/all-skills/artifacts/scripts/video.py`: `probe` L128, `needs_encode` L161, `has_filter` L184, `encode` L190, `audiogram` L226, `make_poster` L264, `image_size` L274, `make_captions` L281, `PAGE`/`render_page` L290-354, constants L67-84, `page_meta` not needed. Adapt to a `Runner`, raise `MediaRejected(code, message)` / `MediaTransient`, never print. Add `SubprocessRunner` (Popen + `communicate(timeout=tick)` loop), `VideoEncoder` (work root, heavy, disk check, `workspace(key)`, `build(view, ws, tick)`, `recover()`), `Workspace` (`finished()`, `discard_partial()`, `remove()`), `Output`/`Encoded` dataclasses, and `LocalVideoSink(root)` (put_file/list_keys/delete/sha256 over a directory).
- `services/artifact-service/artifact_service/adapters/s3_store.py` -- `S3Staging.fetch_to(sha256, dest)` streaming `Body.read(1 MiB)` to `dest`, same missing-code handling as `fetch` L128.
- `services/artifact-service/artifact_service/runtime.py` -- read-only: `HEAVY_KINDS` L57, `LANE_SIZES` heavy=1 L56, `lane_for` L244 already route video to the heavy lane.
- `services/artifact-service/tests/conftest.py` -- fakes to extend: `FakeStaging` (add `fetch_to`), `Rig` (add `video=True`: `FakeVideoSink`, `VideoEncoder` over `FakeRunner`, fake disk usage); add `make_video_command(...)` re-deriving manifest/key from `project.artifact.create.command.video.json` with `project_artifact_create_idempotency_key`.
- `services/artifact-service/tests/test_pipeline.py:785-805` -- the kind_not_served test: keep for gallery and for video without video ports.
- `ops/live/artifact-service-staging-proof.py` -- header style for the new live proof script; evidence goes under `ops/live/evidence/artifact-service-3-2/`.

## Tasks & Acceptance

**Execution:**
- [ ] `services/artifact-service/artifact_service/video.py` -- new module per Code Map (encoder, runner, workspace, page, local sink) -- the one encoder every producer reaches.
- [ ] `services/artifact-service/artifact_service/contract.py` -- video entry URL, reply r2-video branch, fact over outputs -- replies/facts for video validate.
- [ ] `services/artifact-service/artifact_service/ledger.py` -- `fact_by_key` -- duplicate needs the head's output manifest.
- [ ] `services/artifact-service/artifact_service/pipeline.py` -- served gate, `_process_video`, cleanup rules, ports, recover -- AC1-4.
- [ ] `services/artifact-service/artifact_service/adapters/s3_store.py` -- `S3Staging.fetch_to` -- multi-GB refs never sit in memory.
- [ ] `services/artifact-service/tests/conftest.py` + `tests/test_video.py` (new) -- fakes and one test per I/O-matrix row, plus `recover()` sweep rules, `SubprocessRunner` (real `sys.executable` child: tick calls, timeout -> `media_timeout`, missing binary -> transient), `LocalVideoSink`, `S3Staging.fetch_to`, page rendering (relative player src, absolute og, robots), and one real-ffmpeg encode of a 1 s lavfi clip (`skipif` no ffmpeg).
- [ ] `services/artifact-service/tests/test_pipeline.py` -- narrow the kind_not_served test to gallery + unserved video.
- [ ] `ops/live/artifact-service-video-encode-proof.py` (new) -- live proof: generate (or take) a short clip, drive `Pipeline` with real `VideoEncoder`/`SubprocessRunner`, file staging, `LocalVideoSink(<out>)`, recording bus and a temp ledger; assert `accepted` then `published` and a valid fact; serve `<out>` over `http.server` (extensionless -> text/html), fetch the page, resolve its `<video src>` and fully decode it with `ffmpeg -f null`; write evidence JSON.
- [ ] `services/artifact-service/README.md` -- document the video lane, error codes (`media_rejected`, `media_timeout`, `token_conflict`, `insufficient_disk`) and that the live unit answers `kind_not_served` until 3.3.

**Acceptance Criteria:**
- Given a served video command, when the pipeline handles it, then the bus sees `accepted` before the terminal reply, the transcode argv is prefixed with the heavy binary, and `delivery.progress()` is called while the encoder runs.
- Given a source of N bytes, when free space under the work root is below 2N + reserve, then nothing is fetched and the reply is `failed`/`insufficient_disk`; and after any terminal answer no `<work_root>/<key>` dir remains.
- Given ffprobe or ffmpeg refusing the source, when handled, then exactly one `rejected` reply is sent and the delivery is acked, never naked.
- Given a failure mid-encode or after the encode, when the command is redelivered (new Pipeline on the same ledger), then it ends `published` once with exactly the output objects in the sink, and a finished encode is not run twice.
- Given the live proof script and a short real clip, when it runs, then the out dir holds `<token>/<name>` plus media and the served page's video decodes end to end (no R2 write).

## Spec Change Log

## Review Triage Log

### 2026-12-04 — Review pass

33 findings from 4 layers: blind-hunter 16, verification-gap 4, intent-alignment 0 (descriptive only), edge-case-hunter 13. By primary route, 17 are patch, 6 defer and 10 reject, for 33 in total. Rows 11 and 18 have a deferred remainder as well. There were no intent_gap or bad_spec findings. The patches were grouped into 12 fix items and sent to the implementer in one message.

| # | Layer | Finding | Verdict | Route |
|---|-------|---------|---------|-------|
| 1 | blind | Machine failures (ENOSPC, missing filter or encoder, heavy refusing to start) exit 1 and become media_rejected | high | patch (with E1) |
| 2 | blind | burn_title silently dropped when no font exists | false: ported skillex degrade, title is cosmetic | reject |
| 3 | blind | An unresolvable poster/captions ref is silently ignored | false: validate.py binds every poster/captions ref to files[] | reject |
| 4 | blind | An out-of-range at_seconds gives a confusing rejection | medium | patch (with E7) |
| 5 | blind | Fact and entry-URL errors only surface after the encode | maybe-false: the URL length is checked in validate_command and outputs are at most 4 | reject |
| 6 | blind | finished() checks size only, so a corrupt resume loops; a changed video_base reuses the old page | medium (sha part); the video_base part is false (process constant, 24 h TTL) | patch (with E10) |
| 7 | blind | A replay's remove() can delete the dir of another same-key encode | false: the heavy lane is size 1, so same-key deliveries never overlap in a process | reject (with E9) |
| 8 | blind | fact_by_key has no index | low | defer |
| 9 | blind | The duplicate check reads whole videos back | low (local sink); R2 metadata sha lands in 3.3 | defer |
| 10 | blind | Prune deletes old media while the old page may be cached for 60 s | medium, CDN-only | defer (3.3 purge) |
| 11 | blind | Missing tests: probe/needs_encode edges, HDR, ENOSPC, build_fact after encode, concurrent same key | medium | patch (ENOSPC, rc>=128, N/A probe, poster clamp); rest defer |
| 12 | blind | Captions are hardcoded en/English and unbounded | low; total bytes are contract-bounded | defer |
| 13 | blind | Code smells: duplicate hash helper, video_base branch, type-ignores, rglob, stray blank line | low | patch (all but type-ignores) |
| 14 | blind | Weak live-proof checks | false: not specific; the proof decodes the served video end to end | reject |
| 15 | blind | A timeout kill may not reach ffmpeg behind heavy's systemd scope | false: `systemd-run --scope` execs in place, so killpg reaches it | reject |
| 16 | blind | ffmpeg has no -protocol_whitelist | low: the producers are the operator's own agents (homelab) | reject |
| 17 | verification-gap | Out-of-order delivery without the resend header is untested for video | medium | patch |
| 18 | verification-gap | No real-ffmpeg test for audiogram/remux/HDR/given-poster | medium | patch (audiogram, remux); HDR defer |
| 19 | verification-gap | Heartbeat during sink put/verify/duplicate is unpinned | low with the local sink | defer (3.3, slow R2 sink) |
| 20 | verification-gap | PAGE_NAME is narrower than the contract name, so the token_conflict check misses a page named `my_clip` or `intro.v2` and the prune deletes it | high | patch (with E3) |
| 21 | edge | ffmpeg exit >0 on ENOSPC, or 128+n / 255 from heavy, becomes a final media_rejected | high | patch: rc>=128 → transient; ENOSPC → insufficient_disk |
| 22 | edge | has_space underestimates the output for a low-bitrate source | medium | defer (ENOSPC now answers insufficient_disk; the estimate stays) |
| 23 | edge | PAGE_NAME misses '.' or '_' names | high | patch (with V4) |
| 24 | edge | A video named `done.json` collides with the done marker | medium | patch: the marker moves to the workspace root |
| 25 | edge | An audio-only source with duration 0 becomes a 0.1 s audiogram | medium | patch: reject |
| 26 | edge | ffprobe 'N/A' duration/bit_rate rejects a playable file | medium | patch |
| 27 | edge | A poster at_seconds past the duration yields no frame | medium | patch: clamp |
| 28 | edge | A raise from tick → delivery.progress kills a multi-hour encode | high | patch: the tick swallows |
| 29 | edge | Same-key cleanup races another delivery's encode | false while the heavy lane is 1 | reject (with B7) |
| 30 | edge | A same-size corrupt finished encode fails verify forever | medium | patch (with B6) |
| 31 | edge | Prune runs before the ledger commit | false: spec order (mirrors page/file); a nak redelivers and heals | reject |
| 32 | edge | recover() in a second Pipeline sweeps an in-flight dir | false: one Pipeline per process | reject |
| 33 | edge | scrub misses a relative work_root and spaced paths | low | patch (abspath/resolve variants) |

### 2026-12-04 — Review pass (follow-up)
- verdicts: 30 findings — high 4, medium 4, low 15, false 6, maybe-false 1
- findings:
  - `[high]` `[patch]` blind: exit codes >= 128 are treated as a signal kill, but ffmpeg uses them for bad media — confirmed locally on ffmpeg 7.1.1: garbage input exits 183, a missing input 254, and a bad .srt to webvtt 183, so a refused source naked 20 times and ended `failed`, not `rejected`. A regression from the #21 patch. Fixed: only a negative code or a shell-style signal exit in `SIGNAL_EXITS` (129/130/131/134/137/139/143) is transient; `heavy` execs ffmpeg, so a real kill arrives negative. New test `test_an_ffmpeg_error_code_exit_is_a_final_rejection_not_a_nak` covers 183/234/254.
  - `[false]` `[reject]` blind: cleanup after the lock is released races a same-key command — carried (#7): the heavy lane is size 1.
  - `[low]` `[reject]` blind: ffmpeg runs with no -protocol_whitelist — carried (#16): the producers are the operator's own agents.
  - `[false]` `[reject]` blind: burn_title is silently dropped with no font — carried (#2): ported skillex degrade, and the title is cosmetic.
  - `[low]` `[reject]` blind: a poster `at_seconds` past the end of a source with unknown duration writes nothing and is rejected — needs a video with no known duration plus a client asking for a frame past its end; the fix adds a fallback branch for a client error.
  - `[maybe-false]` `[reject]` blind: fact errors only surface after the encode — carried (#5): the entry URL is checked in validate_command and there are at most 4 outputs.
  - `[low]` `[reject]` blind: `finished()` re-hashes outputs, including in `recover()` at startup — only nak-kept dirs reach it (a few GB at most, seconds); storing mtimes adds state for no demonstrated harm.
  - `[low]` `[reject]` blind: the 24 h TTL is enforced only at startup — a kept dir is consumed by its redelivery or removed on exhaustion, so a leftover needs a lost message.
  - `[low]` `[defer]` blind: captions hardcoded to English, .vtt copied unvalidated — carried (#12) for the language part, already deferred; the .vtt half is low and rejected: a browser ignores a malformed track and the page still plays.
  - `[low]` `[reject]` blind: weak live-proof assertions (`check("replies validate", True)`, heavy skipped when absent) — a validation failure raises and the proof exits non-zero, so it never passes falsely; on this host heavy is present and checked.
  - `[low]` `[reject]` blind: operator configuration (work root, reserve, timeout) undocumented — wiring is story 3.3; the README states the live unit is unwired.
  - `[high]` `[patch]` edge: exit 183/234/254 nak and dead-letter instead of rejecting — same root and fix as the first row.
  - `[high]` `[patch]` edge: the AC "ffmpeg refusing the source → one rejected, acked" fails for real ffmpeg 7 exits — same root and fix as the first row.
  - `[medium]` `[patch]` edge: heavy's systemd-run failing to start its scope (exit 1) becomes a final `media_rejected` — the #1 row claimed this case but `MACHINE_FAULTS` never covered it. Fixed: "failed to start transient scope" added to `MACHINE_FAULTS`, test parametrized.
  - `[medium]` `[defer]` edge: prune deletes media an edge-cached page still references — carried (#10), already deferred to 3.3's purge.
  - `[false]` `[reject]` edge: workspace cleanup after lock release — carried (#7/#29).
  - `[low]` `[reject]` edge: a work root containing ':' or ',' breaks the drawtext `textfile=` path — the work root is operator-configured and the key dir is hex; escaping adds code for a path nobody uses.
  - `[low]` `[reject]` edge: `_announce` re-sends `accepted` on every redelivery after a nak — the interim reply is idempotent for the client and only naked deliveries repeat it; a guard adds a branch for no user-visible harm.
  - `[low]` `[reject]` edge: Python-side ENOSPC in fetch/copy naks instead of `insufficient_disk`, and long hashes run without a tick — the redelivery's disk check answers `insufficient_disk`; a finished output hash takes seconds.
  - `[low]` `[reject]` edge: the proof dies with KeyError on a non-published reply — it still exits non-zero, so it never passes falsely.
  - `[medium]` `[defer]` verification-gap: `needs_encode` reasons and the HDR/clamp/hvc1 argv are never asserted — carried (#11/#18 remainder), already deferred.
  - `[medium]` `[patch]` verification-gap: real-ffmpeg audiogram with a poster background and a burned title is never run — added `test_a_real_audiogram_with_a_poster_background_and_a_burned_title_publishes` (punctuated title, real cover JPEG); it publishes and the mp4 decodes.
  - `[low]` `[patch]` verification-gap (other): the `.vtt` copy branch is untested — added `captions_name` to `make_video_command` and `test_vtt_captions_are_copied_byte_for_byte_without_ffmpeg`.
  - `[false]` `[reject]` intent: validation runs at the Pipeline level, not the live unit — the intent requires the live unit to stay unwired until 3.3.
  - `[low]` `[reject]` intent: page/file `validate_command` now checks the URL length under the configured `public_base` — the check now matches the URL actually built, and the configured base is about as long as the default.
  - `[low]` `[patch]` intent: the README says `out/done.json` while the code writes `<key>/done.json` — README corrected, and the transient/reject classification table now names the signal exits and host faults.
  - `[high]` `[patch]` intent: exit-code classification widened past the intent's sign rule — the >= 128 part is the first row's root (fixed); the ENOSPC and stderr-fault parts are carried (#21) and match the intent's machine/media principle.
  - `[false]` `[reject]` intent: cleanup after exhaustion with a kept finished encode is untested — exhaustion is a non-nak disposition and `_run` removes the workspace; heavy-off probes and the same-name prune are coverage notes with no bad outcome.
  - `[low]` `[reject]` intent: `superseded` video replies carry `entry_url` — it is the URL of the location the command addressed, and it is harmless and schema-valid.
  - `[false]` `[reject]` intent: a duplicate whose output is gone re-encodes and publishes a second fact — the intent defines duplicate as "every output's sink sha256 matching"; rebuilding is the only answer that leaves the URL serving.

### 2026-12-04 — Review pass (follow-up 2)
- verdicts: 35 findings — high 0, medium 5, low 15, false 15, maybe-false 0
- findings:
  - `[low]` `[reject]` blind: `fact_by_key` misses a key whose fact id another key already put in the outbox (`INSERT OR IGNORE`), so its resend re-encodes — the event id covers host, project, name and the output manifest (page included, which embeds token/name/title), so it needs the same location and byte-identical outputs from a different key (e.g. a renamed source). The outcome is a wasted encode answered `published` instead of `duplicate`, and the URL still serves; the fix needs a new lookup path.
  - `[low]` `[reject]` blind: a still image or zero-duration video is published as a one-frame mp4 — a client error. The suggested `duration <= 0` guard would also reject MediaRecorder webm, whose ffprobe duration is N/A, so the fix breaks real inputs.
  - `[low]` `[reject]` blind: `.vtt` captions are copied unvalidated — carried (follow-up 1): a browser ignores a bad track and the page still plays.
  - `[low]` `[patch]` blind: a missing `heavy` binary is reported as "ffmpeg is not installed" — confirmed: `tool` is derived from `argv[:2]` after `heavy` is prepended. Fixed: the `ToolNotFound` handler now names the binary the runner failed to launch (`video.py` `_Job.run`), and `test_the_encoder_maps_runner_outcomes_to_typed_errors` asserts "heavy is not installed".
  - `[false]` `[reject]` blind: the heartbeat thread and the worker call `Delivery.progress()` concurrently — the worker is blocked inside the port call while the heartbeat runs, and the live `NatsDelivery.progress` goes through `_bridge` onto the loop and swallows its own errors.
  - `[false]` `[reject]` blind: prune runs before the ledger commit — carried (#31).
  - `[false]` `[reject]` blind: `SIGNAL_EXITS` (129-131/134/137/139/143) can catch a deterministic ffmpeg media error — ffmpeg 7 exits 256 minus the errno or the tag's first byte. Those codes map only to errno 113-127 (EHOSTUNREACH, EDQUOT, ECANCELED, …), which are host faults. Every AVERROR tag lands elsewhere: 0xF8 tags give 8, then B=190, E=187, I=183, P=176, U=171, EXPERIMENTAL=88.
  - `[low]` `[reject]` blind: weak live-proof checks — carried (follow-up 1); the new part is that `LocalVideoSink` drops content_type/cache_control. That sink is a proof vehicle, and storing metadata adds state the R2 sink (3.3) gets natively.
  - `[low]` `[reject]` blind: README pins the 3.14.4 interpreter path — every `ops/live` proof script and README entry uses the same pin, by repo convention. Changing one diverges from the rest.
  - `[low]` `[defer]` blind: captions hardcoded English; dangling poster/captions refs ignored — carried (#12 defer, #3 false: validate.py binds every ref to `files[]`).
  - `[false]` `[reject]` blind: smaller gaps (`finished()` re-hash, old `video_base` baked in, `recover()` in a second instance, no settings wiring) — carried (follow-up 1 re-hash and config rows, #6, #32).
  - `[low]` `[reject]` edge: `recover()` would sweep unrelated subdirectories of a misconfigured work root — needs an operator to point the work root at a shared directory; the fix adds a name guard.
  - `[low]` `[reject]` edge: Python-side ENOSPC in fetch/write naks — carried (follow-up 1).
  - `[low]` `[reject]` edge: media-induced ENOMEM, or a fault phrase in ffprobe stdout on a failing exit, naks instead of rejecting — needs a pathological resolution or a crafted tag with ffprobe failing after printing it. Harm is bounded at 20 naks then `failed`, from the operator's own producers (#16 trust reasoning).
  - `[false]` `[reject]` edge: heavy exits 1 when there is no user D-Bus and the source is rejected — `heavy` probes `systemctl --user show batch.slice` first and falls back to `nice`/`ionice` when the user manager is unreachable; the scope-start failure that remains is already in `MACHINE_FAULTS`.
  - `[false]` `[reject]` edge: burn_title silently dropped without a font — carried (#2).
  - `[low]` `[defer]` edge: `finished()` hashing and `list_keys`/`delete` run outside the heartbeat — carried (#19 deferral for sink-side heartbeat; follow-up 1 re-hash row: seconds).
  - `[false]` `[reject]` edge: same-key cleanup races a later command — carried (#7/#29).
  - `[medium]` `[defer]` edge: the same token and name from another project slug overwrites and prunes that location's media without `token_conflict` — real (`_check_token` keys on name, the lock on location). Token ownership is token resolution, which the intent assigns to 3.3, and it is unreachable while the live unit is unwired. Added to frontmatter `deferred`.
  - `[low]` `[reject]` edge: playlist-style inputs reach local or remote URLs without `-protocol_whitelist` — carried (#16).
  - `[low]` `[reject]` edge: `accepted` re-sent on every redelivery — carried (follow-up 1).
  - `[false]` `[reject]` edge: claim "ffmpeg refusing the source → one rejected" fails for ENOMEM, unknown encoder, no such filter or the signal exits — a missing encoder or filter is this build's fault, not the source's, and the signal exits map only to host errnos (see the `SIGNAL_EXITS` row); the ENOMEM part is the low row above.
  - `[medium]` `[patch]` verification-gap: the download heartbeat test passes with the heartbeat loop disabled (step and tick progress calls satisfy `> 8`) — fixed: the test now counts progress calls made inside the blocked `fetch_to` alone (≥ 5). A mutation check (beat loop → `while False`) now fails it. The sink-side half stays carried (#19).
  - `[medium]` `[defer]` verification-gap: `needs_encode` reasons, rotation/SAR parsing, metadata stripping, hvc1 and HDR argv unpinned — carried (#11/#18 remainder).
  - `[medium]` `[patch]` verification-gap: the duplicate guard's `deleted` condition is unpinned — added `test_a_deleted_location_republished_with_the_same_key_is_published_not_duplicate` (tombstone, then a resend publishes and re-encodes). Mutating `or head["deleted"]` away now fails it.
  - `[low]` `[reject]` verification-gap (other): the proof script leaves its HTTP server open on an early exception — an operator script that exits right after; it never passes falsely.
  - `[false]` `[reject]` verification-gap (other): files ≥ `KEY_SCAN_LIMIT` get empty policy data — the intent requires exactly this.
  - `[false]` `[reject]` intent: classification goes past the sign rule — the >= 128 regression is fixed (follow-up 1). What remains (`SIGNAL_EXITS`, `MACHINE_FAULTS`, ENOSPC) only covers host faults, per the intent's machine/media line (carried #21).
  - `[medium]` `[patch]` intent: `done.json` sits at `<key>/`, not `out/` — carried (#24): it moved deliberately so a video named `done.json` cannot collide, and the README documents it. No action this pass.
  - `[false]` `[reject]` intent: `token_conflict` refuses any non-matching key under the prefix, not only another page — the wider refusal protects orphan media of another name from the prune; no outcome is worse than a refusal the client can see.
  - `[low]` `[reject]` intent: `entry_url` for r2-video subjects video/gallery to the 2048-char URL check, so an over-long name answers `contract_violation` instead of `kind_not_served` in the unwired unit — both are final rejections, and that name could never be served. The page/file part is carried (follow-up 1).
  - `[false]` `[reject]` intent: the crash is simulated by a `BaseException` and a restart, not a real kill — the intent requires fakes.
  - `[false]` `[reject]` intent: no concurrent same-key test — carried (#7).
  - `[false]` `[reject]` intent: additions beyond the intent (heartbeat, resend reuse, `fact_by_key`) — `fact_by_key` is in the Code Map, and the others add no bad outcome.
  - `[false]` `[reject]` intent: R2 and live surfaces stay off the live path — by design; the intent keeps the live unit unwired until 3.3.

## Design Notes

- `insufficient_disk` is an immediate non-final `failed`, not a nak: 20 backoff deliveries would hold the client's 30-min wait for ~an hour while disk stays full; the client resends after space frees.
- A timeout is `rejected` (`media_timeout`): the same encode of the same file would time out again on every delivery and block the single heavy slot for days.
- Resume is by idempotency key, not command_id: a resend with a new command_id after a crash also reuses the finished encode.
- Relative player sources keep one page byte-identical for v.delo.sh (3.3) and the local proof; crawlers only read the absolute og: tags.
- Deferred from 3.1 (slug-scoped r2-video ordering location) stays with 3.3.

## Verification

**Commands:**
- `cd services/artifact-service && python3 -m pytest tests -q -p no:cacheprovider` -- expected: all pass.
- `cd services/agent-hooks && python3 -m pytest tests -q -p no:cacheprovider` -- expected: all pass except the known `test_hub_migration` copilot-path failure.
- `mise run smoketest:schemas` -- expected: exit 0.
- `~/.local/share/mise/installs/python/3.14.4/bin/python3.14 ops/live/artifact-service-video-encode-proof.py` -- expected: exit 0, PASS lines for accepted/published/fact/page/decode.


## Auto Run Result

Status: done

**Summary.** artifact-service encodes `kind: video` on the heavy lane. The command gets an `accepted` reply, then the location lock, the duplicate/superseded check and the token-conflict check. Next comes either resume of a sha-verified finished encode, or the disk check, a streamed materialize with re-hash, the policy check and an encode under `heavy` with `+WPI` progress. After that: a fact over the output manifest, sink put (media first, page last), verify, prune, one commit, reply and ack. Video is served only when `Ports.video` and `Ports.encoder` are both wired. The live unit wires neither until 3.3, so production still answers `kind_not_served`. Belsky level: every video producer (skillex video.py in 3.5, bb-emit, sidecars) reaches one encoder with one crash/disk/rejection discipline, and 3.3/3.4 plug R2 and galleries into the same path.

This run was the second follow-up review on the `done` spec. It found no high. It patched two test gaps that let a regression pass, plus one misleading error message.

**Files changed (whole story)**
- `artifact_service/video.py` -- runner, workspace, encoder, page renderer, `LocalVideoSink`, fault classification. This pass: a missing binary is named by what failed to launch (heavy vs ffmpeg).
- `artifact_service/pipeline.py` -- served gate, `_process_video`, cleanup rules, `VideoSink` port, heartbeat.
- `artifact_service/contract.py` -- `DEFAULT_VIDEO_BASE`, r2-video entry URL, reply branch, fact over outputs.
- `artifact_service/ledger.py` -- `fact_by_key`.
- `artifact_service/adapters/s3_store.py` -- `S3Staging.fetch_to`.
- `tests/conftest.py` -- video fakes and `make_video_command`.
- `tests/test_video.py` -- I/O-matrix and regression tests. This pass: the heartbeat test counts only progress calls made inside the blocked download; a new tombstone→republish test; an assertion that a missing heavy is named.
- `tests/test_pipeline.py` -- kind_not_served narrowed to gallery and unserved video.
- `ops/live/artifact-service-video-encode-proof.py` + evidence JSON (re-run this pass).
- `services/artifact-service/README.md` -- the video lane, error codes and exit-code classification.

**Review findings (this pass): 35** — high 0, medium 5, low 15, false 15.
- **Patched (3):**
  - medium: the download heartbeat test passed with the heartbeat loop disabled. Mutation-checked: it now fails when the loop is disabled.
  - medium: the duplicate guard's `deleted` condition was unpinned. Mutation-checked: removing the condition now fails the new test.
  - low: "ffmpeg is not installed" was reported when `heavy` was the missing binary.
- **Deferred (1 new):** medium — the same token and name from another project slug overwrite and prune that location's media. This is token resolution, assigned to 3.3, and is unreachable while the unit is unwired. It was added to frontmatter `deferred`. Carried deferrals are unchanged (#11/#18, #12, #19).
- **Rejected (27):**
  - `fact_by_key` misses a fact id shared across keys: a rare wasted encode, and the URL still serves.
  - Still-image sources: a guard would reject MediaRecorder webm, whose duration is N/A.
  - `.vtt` validation: carried.
  - Concurrent `progress()`: the worker is blocked, and the live progress call is loop-bridged.
  - Prune before commit: carried #31.
  - `SIGNAL_EXITS` vs ffmpeg codes: those codes map only to host errnos 113-127, and no AVERROR tag lands there.
  - Proof assertions and local-sink metadata: carried, and a proof vehicle.
  - Pinned interpreter path: the repo-wide convention.
  - Smaller gaps: carried #6, #32 and follow-up 1.
  - `recover()` on a misconfigured root: needs an operator error, and the fix adds a guard.
  - Python ENOSPC: carried.
  - Media ENOMEM and stdout fault phrases: pathological, and bounded at 20 naks.
  - heavy without D-Bus: heavy falls back to nice/ionice.
  - burn_title: carried #2.
  - Same-key race: carried #7/#29.
  - protocol_whitelist: carried #16.
  - `accepted` on redelivery: carried.
  - "Refusal naks" claim: a missing encoder or filter is the host's fault, and the signal exits map to host errnos.
  - Proof server left open: an operator script that never passes falsely.
  - Policy empty data for big files: the intent requires it.
  - Widened classification: host faults only, carried #21.
  - Broader `token_conflict`: refusing protects other names.
  - Video URL-length check: both outcomes are final rejections.
  - Simulated crash: the intent requires fakes.
  - Concurrent same-key test: carried #7.
  - Additions beyond the intent: no harm.
  - Live surfaces off-path: by design.
  - The `done.json` location row is carried #24 (deliberate and documented). No action this pass.

**Follow-up review recommended: false.** This is a follow-up pass, and it patched no high (patched counts by verdict: high 0, medium 2, low 1). The work has converged.

**Verification (after the patches)**
- artifact-service: `478 passed`. test_video.py alone: 101 passed, and the real-ffmpeg tests ran.
- Mutation checks: disabling the heartbeat beat loop fails `test_heartbeat_sends_progress_while_a_download_blocks`. Removing `or head["deleted"]` fails `test_a_deleted_location_republished_with_the_same_key_is_published_not_duplicate`.
- agent-hooks: `505 passed, 1 failed`. The failure is the known `test_hub_migration::test_cli_discovery_works_with_user_service_path` copilot-path failure.
- `mise run smoketest:schemas`: exit 0.
- Live proof: exit 0 with `PASS all checks`. That covers accepted then published, the heavy-prefixed transcode, progress, work-dir removal, fact and replies, the v.delo.sh entry URL, the page served as text/html, relative player sources, absolute og tags, the served h264/aac video decoding end to end, and the poster. Evidence was refreshed in `ops/live/evidence/artifact-service-3-2/video-encode-proof.json`.

**Residual risks:**
- The carried deferrals.
- The new cross-location token deferral, for 3.3.
- The live unit is still unwired (by design until 3.3).
- Sink-side heartbeat behaviour stays unpinned until a slow R2 sink exists (#19).
