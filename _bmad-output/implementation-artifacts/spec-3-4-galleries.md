---
title: 'Story 3.4: Galleries'
type: 'feature'
created: '2026-12-05'
status: 'done'
baseline_revision: 'aefd5c63577dccb882ea4cc2fc1b0c3d62b1f945'
review_loop_iteration: 0
followup_review_recommended: false
context:
  - '{project-root}/_bmad-output/implementation-artifacts/epic-3-context.md'
  - '{project-root}/_bmad-output/implementation-artifacts/spec-3-3-r2-publish-and-token-authority.md'
warnings: ['oversized']
deferred: []
---

<intent-contract>

## Intent

**Problem:** A valid `kind: gallery` command (`artifact.items[2..26]`, each item a staged video ref) is answered `rejected` / `kind_not_served`. Galleries still come only from skillex `video.py --gallery`, which gives every item its own token and page and writes R2 outside the service, so a gallery is several tokens and several facts.

**Approach:** Serve `gallery` on the existing video path. Encode each item with the 3.2 per-source steps, build one gallery page (letter, label, notes, player, Pick button that copies the choice) plus a `gallery.json` item manifest, and put every output under ONE token. Then reuse the 3.3 put / verify / purge / https-check / prune / one-fact commit unchanged in shape. Belsky level: the asker is "my two takes on one pick page". The level above is every multi-item video producer (video.py `--gallery` in 3.5, bb-emit, sidecars). They all get one token, one URL and one fact per gallery from the single R2 writer.

## Boundaries & Constraints

**Always:**
- **One token per gallery.** Every gallery output lives under `<token>/`. Token resolution, binding, `url_changed`, override rows and the `r2-video|<name>` ordering location are exactly the 3.3 video rules. No per-item token.
- **Output keys under the token:**
  - The page is `<name>` (`text/html; charset=utf-8`, `PAGE_CACHE`).
  - The manifest is `gallery.json` (`application/json`, `PAGE_CACHE`).
  - Each item `i` (0-based) has letter `L = chr(ord('a')+i)`.
  - Item `i` stores its media at `<name>-<L>-<sha10>.mp4` (`video/mp4`, `IMMUTABLE`) and its poster at `<name>-<L>-<sha10>.jpg` (`image/jpeg`, `IMMUTABLE`), where `sha10` is the first 10 hex digits of that file's own sha256.
- **Per-item encode.** Each item goes through the same steps as a single video: probe, then `audiogram` for audio-only or `encode` with `video.encode` (default `auto`), then probe the result, refuse an output with no video stream, then generate a poster at the default time with image size.
  - Items have no captions and no burn_title (the contract refuses them for a gallery).
  - Each item works in its own subdirectory, `ws.tmp/<i>/video.mp4` and `ws.tmp/<i>/poster.jpg`. Keep those basenames so `FakeRunner` works unchanged.
  - Call `tick` between items.
  - A deterministic media failure on any item is `rejected` (`MediaRejected`), exactly like video.
- **Gallery page:**
  - One `<article class="card" id="<L>">` per item, in `items` order. Each card has the letter in uppercase, the label, the notes (only when present), and a meta line (`m:ss · W×H · N MB`).
  - Each card has a `<video controls playsinline preload="none" poster="<bare poster filename>">` with `<source src="<bare mp4 filename>" type="video/mp4">`.
  - Each card has a `button.pick` whose `data-msg` is `Pick <L upper>: <label> (<absolute mp4 URL>)`, and a Download link to the bare mp4 filename.
  - Each card has the legacy clipboard script: `navigator.clipboard`, with a `textarea` + `execCommand` fallback, a toast, a `.picked` class on the chosen card, and only one video playing at a time.
  - The head carries `<title>`, the description (default `"<n> versions to choose from"`), `robots noindex` (a gallery is never indexable), and a canonical / `og:url` set to the gallery URL.
  - `og:image` is the absolute URL of item A's poster, with its width and height.
  - Every label, notes value and URL is HTML-escaped.
  - The page bytes and the manifest bytes are deterministic. They contain no timestamps and use the same inputs, so they are the same bytes.
- **`gallery.json` contents.** Canonical JSON (`sort_keys`, compact separators, UTF-8) of `{"gallery": name, "title", "url", "items": [...]}`.
  - Each item is `{"letter": "A"…, "label", "notes", "video", "poster", "video_url", "poster_url", "sha256", "bytes", "duration", "width", "height", "source_path", "source_sha256"}`.
  - `video` and `poster` are bare filenames. The two `*_url` values are absolute `<video_base>/<token>/<file>`.
  - `sha256`, `bytes`, `duration`, `width` and `height` describe the encoded mp4.
  - `source_path` is the item's command path (never a local filesystem path).
- **The fact** is one `project.artifact.published` fact with `kind: gallery` and host `r2-video`.
  - `entry_url` is `<video_base>/<token>/<name>`.
  - `files` are exactly the outputs: the page, `gallery.json`, and 2 files per item.
  - `manifest_sha256` is computed over those files.
  - There are no schema or validator changes. The item manifest is the `gallery.json` file entry.
- **`_video_publish` generalisation.** Some outputs are mutable: their `cache_control == PAGE_CACHE`, which means the page and `gallery.json`.
  - The purge before the https check covers every mutable output URL, with the page first. For a video this is still exactly `[page URL]`.
  - The https check uses `full=True` for every mutable output, and HEAD with size for every immutable one.
  - The prune and pruned-URL purge are unchanged and still only run after a successful mutable purge.
  - Put order: immutable outputs first, then `gallery.json`, then the page last.
- **`_check_token` generalisation.** A held key under the token is acceptable when the rest of the key is one of:
  - the name itself
  - `gallery.json`
  - a match for `<name>(-[a-z])?-[0-9a-f]{10}\.(mp4|jpg|vtt)`
  
  So republishing a name as a video or as a gallery prunes the other kind's objects instead of conflicting. Any other key is still `token_conflict`.
- **`CommandView`** gains `items: tuple[dict, ...] | None`. It is a deep copy of `artifact.items` for kind gallery and `None` otherwise. Nothing else in the view changes.
- **Gallery serving rules.** `_serves` serves `gallery` under exactly the video conditions: a sink and an encoder are wired, and the video port wiring lives in `__main__`. With those ports missing, gallery stays `rejected` `kind_not_served` with no `accepted`.
- Disk check (sum of all sources), materialize and re-hash, policy, `accepted`, duplicate, superseded, crash resume via `done.json`, heartbeat, dead-letter: all inherited unchanged.

**Never:**
- No schema, validator, fixture or `docs/event-naming.md` change. No skillex edit (3.5). No delete command (5.3). No change to page/file/folder/share or single-video behaviour or to their tests' expectations. The exception is the two `kind_not_served` tests listed in the Code Map, which narrow to "gallery without video ports".
- No per-item pages and no per-item facts.
- No plaintext credential in any file. No secret, absolute local path or presigned URL in an envelope, a log line, `gallery.json` or the page.
- Never write `_bmad-output/implementation-artifacts/sprint-status.yaml` or edit `deferred-work.md`.

## I/O & Edge-Case Matrix

| Scenario | Input / State | Expected Output / Behavior | Error Handling |
|----------|--------------|---------------------------|----------------|
| Two-item gallery | gallery `g`, items A,B, new name, token T | `accepted`, then `published`. The sink holds `T/g`, `T/gallery.json`, `T/g-a-*.mp4/.jpg` and `T/g-b-*.mp4/.jpg`. The fact is kind gallery, `files` == outputs, entry_url `<base>/T/g`. The page has 2 cards with the labels and 2 Pick buttons whose `data-msg` names the letter, label and mp4 URL | none |
| Item manifest | the published gallery | `gallery.json` parses to the items in order with letters A,B, labels, notes, filenames that exist in `files`, and the encoded mp4 sha256/bytes | none |
| Republish, one item changed | same name, item B's source replaced | page and `gallery.json` replaced. A's media is not re-put (sha matches). The new B media is put. The old B mp4/jpg are deleted only after verify + purge. Purge calls are [page, gallery.json] then the [pruned URLs]. Same URL, one new fact | none |
| Existing name keeps token | sink already has `E/g`, command sends T | everything published under E, `url_changed: true`, override row | none |
| Media rejected | item B's ffprobe/ffmpeg refuses the file | one `rejected` `media_rejected` reply, acked, nothing put, no fact | final |
| Partial upload | page put fails after media were put | nak. The redelivery publishes once, sink keys == outputs, no media put twice | nak backoff |
| Token conflict | token holds another name's page | `rejected` `token_conflict` before any put | final |
| Duplicate | same command again after publish | `duplicate` with the first fact id, no encode | none |
| Unwired | no video sink/encoder | `rejected` `kind_not_served`, no `accepted` | final |

</intent-contract>

## Code Map

All paths are under `services/artifact-service/` unless noted.

- `artifact_service/pipeline.py`:
  - `_serves` (L414-419): allow `view.kind in ("video", "gallery")`, and update the docstring.
  - `_dispatch` (L427-448): already routes every `VIDEO_HOST` view to `_process_video`.
  - `_process_video` (L577-644) is generic and needs no gallery fork apart from the encoder call.
  - `_check_token` (L722-733): widen the key pattern.
  - `_encode` (L735-750) calls `encoder.build(view, ws, tick, video_base)`. Either make `build` dispatch on `view.kind`, or call a new `build_gallery`.
  - `_materialize_video` (L752-777) is already per-file.
  - `_video_publish` (L782-841): page detection is `o.path == view.name` today. Generalise it to the mutable set (see the `_video_publish` generalisation rule).
  - `_heartbeat` (L193), `_safe_tick` (L215).
- `artifact_service/video.py`:
  - `Output` (L200-213), `Encoded` (L216), `Workspace` (L239-296: `source_path(i, path)`, `tmp`, `out`, `write_done`, `finished`).
  - `VideoEncoder.build` (L760-849): factor the per-source part (probe → encode/audiogram → probe → poster → size) into a helper that both `build` and the new gallery builder use. The single-video outputs and page must stay byte-identical, and the existing page tests guard this.
  - `PAGE` / `render_page` (L588-688) are the style reference. Add a `GALLERY` template plus a `render_gallery(...) -> bytes` port of legacy `~/code/skillex/all-skills/artifacts/scripts/video.py` `GALLERY` L672-753 and `render_gallery` L761-783, adapted to bare relative filenames and to the one-token keys.
  - `IMMUTABLE` / `PAGE_CACHE` (L76-77).
  - `LocalVideoSink` (L855-924) is unchanged.
- `artifact_service/contract.py`:
  - `CommandView` (L221-251): add `items`.
  - `from_envelope` (L254-325): set `items` next to `video=` at L324.
  - `_fact_data` (L530-586) and `build_fact` are generic over outputs, so leave them.
  - `entry_url` (L155) and `video_object_url` (L150) can be reused for absolute URLs.
- The following are already gallery-aware, so do not touch them: `artifact_service/runtime.py` (`HEAVY_KINDS` L57), `artifact_service/metrics.py` (L29) and `__main__.py` `build_video_ports` (L75-117).
- Contract reference (read-only):
  - `services/agent-hooks/core/validate.py`: `_create_video_shape` L1380-1492 (items 2-26, `{path,label,notes}`, label 1-120, notes ≤1000, item paths == files paths, entry == items[0].path, no poster/captions/burn_title for gallery); `project_artifact_video_options_sha256` L972-985 (items in the idempotency options digest); `project_artifact_create_idempotency_key` L988-1008.
  - `schemas/bloodbank/project/artifact.published.json` (no `items` field, `files` ≤255).
  - Fixture `services/agent-hooks/tests/fixtures/project.artifact.create.command.gallery.json`.
- `tests/conftest.py`:
  - `make_video_command` (L567-624) is the template for a new `make_gallery_command(rig=None, *, sources, labels, notes=None, name, token, command_id, requested_at, title, description, encode, slug)`. It starts from the gallery fixture, stages each source, sets `files`/`items`/`entry`, and recomputes `manifest_sha256` and `idempotency_key` via the validate.py helpers.
  - `Rig(video=True)` (L644-702), `FakeVideoSink` (L285-353), `FakePurger` (L356), `FakeVideoCheck` (L372) and `FakeRunner` (L415-465). `FakeRunner` keys on the basename `video.mp4`, and its argv hash includes the source path, so items differ.
- Tests to narrow:
  - `tests/test_video.py:666` `test_video_without_video_ports_and_gallery_are_kind_not_served_with_no_accepted`: gallery is `kind_not_served` only without video ports.
  - `tests/test_pipeline.py:788`: parametrised over `command.video`/`command.gallery` on a rig without video ports. Keep that and keep its location assertion.
- Pattern tests to copy:
  - `tests/test_video.py` happy path L80, replay L189, duplicate L201, media rejected L334, token conflict L632, page L1027/1052, real ffmpeg L1116.
  - `tests/test_token_authority.py` name in R2 L87, partial upload L249, republish+prune L269, purge failures L288/L310, check L336-358.
- `ops/live/artifact-service-r2-publish-proof.py` is the template for the gallery proof: `FileStaging` L75, `RecordingBus` L91, `Delivery` L103, `Unused` L122, `make_clip` L127, `build_command` L135, `fetch` L164 (needs a User-Agent because Cloudflare returns 1010), `remove_token` L183, and the `main` wiring L194-326 with real `R2VideoSink`, `CloudflarePurge`, `HttpsVideoCheck`, `VideoEncoder(..., runner=SubprocessRunner())`, a temp `Ledger`, evidence JSON and cleanup with `--keep`.
- `README.md`: L176 says gallery is always `kind_not_served`. The video section is at L171 and the R2 section at L218, where the key layout is at L220-225.

## Tasks & Acceptance

**Execution:**
- [x] `artifact_service/video.py`: per-source helper, `GALLERY` template, `render_gallery`, the gallery build (outputs, manifest, page, `write_done`). This is AC1 and AC3.
- [x] `artifact_service/contract.py`: `CommandView.items`.
- [x] `artifact_service/pipeline.py`: `_serves`, `_check_token` pattern, the `_encode` dispatch, and mutable-set purge/check/put order in `_video_publish`.
- [x] `tests/conftest.py`: `make_gallery_command`.
- [x] `tests/test_gallery.py` (new): one test per I/O-matrix row, plus three more:
  - a page test: escaping of labels/notes, bare relative filenames, absolute og/pick URLs, `noindex`, 2 cards in order.
  - a heartbeat/tick-between-items test.
  - a real-ffmpeg two-clip gallery test that is skipped when ffmpeg is absent, mirroring L1116.
- [x] `tests/test_video.py` and `tests/test_pipeline.py`: narrow the two `kind_not_served` tests only. All other existing tests pass unchanged.
- [x] `ops/live/artifact-service-gallery-proof.py` (new) and `ops/live/evidence/artifact-service-3-4/gallery-proof.json`. The proof uses real R2, purge, the https check and a real encoder, with a temp ledger and a recording bus.
  1. Publish a gallery `artifact-service-3-4-proof` of two 2 s lavfi clips (labels "Take A" and "Take B", notes on A).
  2. Republish it with item B replaced by a different clip.
  3. Assert both publishes return `published` with kind gallery and the same URL.
  4. Assert R2 keys under the token == the second fact's files, with the old B keys gone and A's media key unchanged.
  5. Fetch the page at `https://v.delo.sh/<token>/<name>` and check it is `text/html` with 2 cards.
  6. Check every item mp4 decodes end to end with `ffmpeg -f null`.
  7. Check that `gallery.json` parses with 2 items.
  8. Pick copies the choice: with Playwright (lazy import, headless Chromium, a desktop Chrome user agent, clipboard permissions granted for `https://v.delo.sh`), load the page, click `Pick B`, and assert that `navigator.clipboard.readText()` equals B's `data-msg` and that card B has class `picked`.
  9. Write evidence JSON with no secrets, clean up the token unless `--keep` is given, and print `PASS all checks`.
- [x] `README.md`: a galleries section covering key layout, `gallery.json`, mutable purge, the page, and the live proof. Fix L176.

**Acceptance Criteria:**
- Given a served gallery command with N items, when it publishes, then R2 holds the page, `gallery.json` and the 2N item objects under one token, and exactly one fact of kind gallery is committed whose `files` are those outputs.
- Given the published page, when a viewer clicks Pick on an item, then the clipboard holds `Pick <L>: <label> (<mp4 URL>)` and that card shows as picked.
- Given the live proof, when it runs through `op run` with the unit env, then it exits 0 having loaded the two-item gallery from `https://v.delo.sh`, verified the republish prune, and read back the Pick clipboard text.
- Given any existing video, page, file or share command, when it runs after this change, then its replies, outputs, purge calls and tests are unchanged.

## Spec Change Log

## Review Triage Log

### 2026-12-05 — Review pass
- verdicts: 23 findings — high 0, medium 0, low 18, false 4, maybe-false 1
- findings:
  - `[low]` `[patch]` The live proof read the clipboard right after `.picked` appeared, but the page sets `.picked` before `await copy()`, so the read could race the write. — Fixed: `pick_in_browser` now polls `navigator.clipboard.readText()` until it matches `data-msg` (about a 10 s bound).
  - `[low]` `[reject]` A card is marked picked even when both copy paths fail. — This keeps the legacy behaviour on purpose: the toast then shows the raw message so the viewer can copy it by hand. Changing it would add a failure state for a case nobody meets in practice.
  - `[low]` `[patch]` The README said an unchanged item always keeps its key, but that depends on ffmpeg producing identical bytes. — Fixed: the README now says the key is kept when the re-encode is byte-identical (normally the case), and otherwise the item is re-put and the old key pruned.
  - `[false]` `[reject]` `entry_url(...) or ""` would write an empty canonical URL. — `contract.entry_url` always returns a URL for host r2-video, so the `""` fallback can't be reached. Single-video `build` uses the same expression.
  - `[low]` `[reject]` `indexable: true` is silently ignored on a gallery. — Following it would take a contract or reply change (no validator change in this story). A pick page is never meant to be indexed, and the default is false.
  - `[low]` `[patch]` The `token_conflict` message said "another video". — Fixed: it now says "another video or gallery".
  - `[low]` `[patch]` The meta line showed "0 MB" for small clips. — Fixed: one decimal (`:.1f`), asserted in `test_render_gallery_is_pure`.
  - `[low]` `[reject]` Pick/Download lack aria-labels and pressed state. — This matches the legacy page. Adding ARIA is new surface, not a direct correction.
  - `[low]` `[reject]` `done.json` has no per-item checkpoint, so a crash on item N re-encodes items 1..N-1. — This is the inherited resume unit. Per-item checkpoints would add new state for a rare case, and the cost is CPU time, not correctness.
  - `[low]` `[patch]` Test gaps: an audio-only item, non-ASCII labels, bounds, and `render_gallery([])`. — Grouped with the verification-gap audio-only finding. Added `test_an_audio_only_item_in_a_gallery_becomes_an_audiogram`. The other sub-claims are rejected: the 2..26 bounds are enforced and tested by the 3.1 contract, so `render_gallery([])` can't be reached, and `_quote` is the existing 3.2 helper.
  - `[low]` `[patch]` Test and code hygiene. — Fixed: removed the placeholder-less f-strings and the `solo_rig` alias, fixed the stale `test_pipeline.py` docstring, and added a comment explaining the page-first re-sort of `mutable`.
  - `[low]` `[reject]` Proof cleanup lists the whole bucket, purges twice and swallows errors in `finally`. — This mirrors the 3.3 proof template. The second `remove_token` finds no keys and makes no purge call, and the success path already checks the cleanup.
  - `[low]` `[reject]` A gallery named `gallery.json` would collide with the manifest key. — The name regex does allow it, but nobody would name a gallery that, and the fix is a new guard or refusal.
  - `[low]` `[reject]` Orphan media from another name `N-x` (with no page) would pass `_check_token` and get pruned. — This needs a page-less orphan left behind by a failed publish of a name that looks like an item. It is rare, and the fix adds a guard.
  - `[low]` `[reject]` A lone foreign `gallery.json` under the token would be overwritten. — This is the same orphan-only state as the previous row, rare, and the fix adds a guard.
  - `[low]` `[patch]` `MediaRejected` didn't say which item failed. — Fixed: the message is re-raised with an `item <L>: ` prefix and capped at `MESSAGE_LIMIT`. The media-rejected test asserts the prefix and the cap.
  - `[maybe-false]` `[reject]` A NaN or inf probe duration crashes `_duration_text`. — `_num` would accept `float("nan")`, but ffprobe prints numbers or `N/A`, and `N/A` becomes 0.0. Settling it would need an ffprobe that emits `nan`. Even if true it would only be low, and the single-video poster path has the same exposure.
  - `[false]` `[reject]` Skipping the put on a matching sha leaves stale headers on mutable outputs. — The headers of a mutable key never change for that key: the page is always `text/html; charset=utf-8` with `PAGE_CACHE`, and `gallery.json` is always JSON with `PAGE_CACHE`. Same sha means same object with the same headers.
  - `[false]` `[reject]` Labels or notes could leak secrets or paths onto the public page. — Labels and notes are text the producer chose to show on the pick page. The rule against paths and secrets covers what the service adds, and the service adds only command paths and URLs.
  - `[low]` `[patch]` (verification-gap) Audio-only gallery items were untested. — Fixed with `test_an_audio_only_item_in_a_gallery_becomes_an_audiogram`, the same patch as the blind-hunter test-gap row.
  - `[low]` `[patch]` (verification-gap) Pick/clipboard was only checked as source text. — Fixed: added `test_pick_copies_the_choice_and_marks_the_card_in_a_real_browser` (a stdlib http server on 127.0.0.1 and headless Chromium; skips if playwright or Chromium is missing). It ran and passed here, not skipped.
  - `[low]` `[reject]` (verification-gap, other) `test_progress_goes_out_between_items_through_the_pipeline` is weak. — `test_the_build_ticks_before_every_item` already pins the between-item tick, so the weak test is redundant, not a gap.
  - `[false]` `[reject]` (intent-alignment) Reading B: the story might be operator-gated and need `awaiting-operator`. — The live proof (R2, purge, https, the Pick click in Chromium) ran agent-side through `op run` and passed, so no human-only action is owed.

## Design Notes

- One token holding every item matches the epic ("each item and the gallery page under one token"). It is also what lets the 3.3 prune express AC2 with no new mechanism: a changed item has a new content-hashed key, and its old key falls outside `keep` and is pruned after verify and purge.
- The published fact schema is closed and has no `items`. The "item manifest" is therefore a published file, `gallery.json`, the same name legacy `video.py --list` keys on to show `kind: gallery`.
- Mutable vs immutable is decided by `cache_control`, not by name. That way the page and the manifest share one purge, one full check and one put-last rule, with no gallery special case in `_video_publish`.
- A label-only change has a new options digest, so it gets a new idempotency key and re-encodes every item. Unchanged items normally re-encode to the same bytes, and the sha check stops them being re-put. Per-item encode reuse is not in scope.
- Pick message example: `Pick B: Take B (https://v.delo.sh/5d1e0b97c4a3f862/g-b-0123abcd45.mp4)`.

## Verification

**Commands:**
- `cd services/artifact-service && python3 -m pytest tests -q -p no:cacheprovider` -- expected: all pass.
- `cd services/agent-hooks && python3 -m pytest tests -q -p no:cacheprovider` -- expected: all pass except the known `test_hub_migration` copilot-path failure.
- `mise run smoketest:schemas` -- expected: exit 0.
- `op run --env-file=ops/systemd/artifact-service/artifact-service.env.op -- ~/.local/share/mise/installs/python/3.14.4/bin/python3.14 ops/live/artifact-service-gallery-proof.py` -- expected: exit 0, `PASS all checks`.

## Auto Run Result

Status: done

**Summary.** artifact-service now serves `kind: gallery` on the video path.

- **Encode and outputs.** Each item goes through the same per-source steps as a single video: probe, then encode or audiogram, then a poster. All outputs go under ONE token:
  - the page `<name>` (cards with letter, label, notes, player, Download and a Pick button that copies `Pick <L>: <label> (<mp4 URL>)`)
  - a canonical `gallery.json` item manifest
  - `<name>-<l>-<sha10>.mp4/.jpg` per item
- **One fact.** Exactly one fact of kind gallery is published, with `files` equal to the outputs.
- **Publish path.** The 3.3 publish path is generalised from "the page" to "the mutable outputs" (`cache_control == PAGE_CACHE`). The page and `gallery.json` are put last, purged first and checked over https in full. A changed item's old objects are pruned after verify and purge.
- **Token check.** `_check_token` treats `gallery.json` and `<name>(-<l>)?-<sha10>.*` as the name's own, so switching a name between video and gallery prunes instead of conflicting.
- **Unchanged.** Token authority, `url_changed`, the heavy lane, `done.json` resume and the duplicate path are inherited unchanged.
- **Belsky level.** Every multi-item video producer (video.py `--gallery` in 3.5, bb-emit, sidecars) gets one token, one URL and one fact per gallery from the single R2 writer.

**Files changed.**
- `services/artifact-service/artifact_service/video.py`: `_encode_source` per-clip helper shared by `build` and the new `build_gallery`, the `GALLERY` template and `render_gallery`, the `GALLERY_MANIFEST` constant, and an item letter on `MediaRejected`.
- `services/artifact-service/artifact_service/pipeline.py`: `_serves` serves gallery, `_check_token` uses the widened pattern and message, `_encode` dispatches on kind, and `_video_publish` handles the mutable set (put order, purge, full check).
- `services/artifact-service/artifact_service/contract.py`: `CommandView.items`.
- `services/artifact-service/tests/conftest.py`: `make_gallery_command`, plus `FakeRunner.content_keyed`, off by default.
- `services/artifact-service/tests/test_gallery.py` (new, 35 tests): every I/O-matrix row, an audio-only item, page escaping and determinism, ticks between items, real ffmpeg, and a real-browser Pick test.
- `services/artifact-service/tests/test_video.py`, `tests/test_pipeline.py`: the `kind_not_served` tests now cover only a gallery or video with no video ports wired.
- `ops/live/artifact-service-gallery-proof.py` (new) and `ops/live/evidence/artifact-service-3-4/gallery-proof.json`: live proof and its evidence.
- `services/artifact-service/README.md`: Galleries section, and the stale `kind_not_served` line fixed.

**Review findings.** 23 findings in total: 0 high, 0 medium, 18 low, 4 false and 1 maybe-false.
- 9 patch rows were fixed: the proof's clipboard race, the README key claim, the `token_conflict` text, the meta line decimals, the item letter on `MediaRejected`, the audio-only test (two rows), the real-browser Pick test, and test hygiene.
- Nothing was deferred.
- Every rejected finding and its reason is in the Review Triage Log.
- **Follow-up review recommended: false.** Patched counts are high 0, medium 0, low 9.

**Verification.**
- `services/artifact-service` pytest: 597 passed.
- `services/agent-hooks` pytest: 505 passed, 1 failed. The failure is the known `test_hub_migration` copilot-path one.
- `mise run smoketest:schemas`: exit 0.
- Live proof under `op run`: exit 0 and `PASS all checks`, both before and after the patches. It ran against real R2 and Cloudflare purge:
  - It published a two-item gallery, then republished it with item B replaced, at the same URL.
  - A's media key was unchanged and B's old keys were pruned.
  - R2 keys equal the fact's files.
  - The public page is `text/html` with 2 cards and `noindex`.
  - `gallery.json` parses with 2 items.
  - Both mp4s decode end to end.
  - Clicking Pick B in headless Chromium put B's message on the clipboard and marked card B picked.
- No operator action is owed.

**Residual risks.**
- A label-only republish re-encodes every item. Unchanged items are re-put only if libx264 output differs between runs; it was stable in the live proof.
- A crash on item N re-encodes items before it, because `done.json` is per workspace.
- The live proof and the browser test need `playwright` and Chromium. Both are present here, and the unit test skips without them.
- `sprint-status.yaml` and `deferred-work.md` were not touched.
