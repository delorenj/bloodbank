---
title: 'Story 3.1: Video contract'
type: 'feature'
created: '2026-12-04'
status: 'done'
baseline_revision: 'c7fc32a8b48a5949d6eba344689b6f44cf049912'
review_loop_iteration: 0
followup_review_recommended: false
context:
  - '{project-root}/_bmad-output/implementation-artifacts/epic-3-context.md'
  - '{project-root}/docs/event-naming.md'
warnings: ['oversized']
deferred:
  - summary: >-
      The artifact-service ordering location for r2-video is the slug-scoped wire location, but the R2 URL (<token>/<name>) does not depend on the slug, so the same name published from two projects would not be serialized against one head.
    evidence: |-
      CommandView.from_envelope sets location = wire_location ("r2-video|<slug>||<name>") for r2-video, while minio-share deliberately drops the slug because the URL is slug-independent. video.py resolves a name's token across the whole bucket, so two projects publishing "demo" reach the same R2 prefix. Unreachable today (the pipeline rejects r2-video with kind_not_served before any lock or write); it matters once story 3.3 decides token authority and the physical ordering key (e.g. "r2-video|<name>").
    location: >-
      services/artifact-service/artifact_service/contract.py:254
    severity: medium (unverified)
---

<intent-contract>

## Intent

**Problem:** `bloodbank.project.artifact.create` refuses kinds `video`/`gallery`, the `artifact.video` / `artifact.items[]` fields and the reply `url_changed` ("refused until story 3.1"), so video tokens, posters and captions can only travel as side channels outside the one door.

**Approach:** Add the AD-4a video and gallery shapes additively to the schema and the stdlib validator (the one source of truth), derive host `r2-video` for internal video/gallery, define the video idempotency key over source manifest plus options, let replies carry `r2-video` artifacts and `url_changed`, and make the live artifact-service answer a now-valid video command with a deterministic `rejected` until story 3.2 serves it. Belsky level: the asker is "my video command validates"; the level above is every video/gallery producer (video.py, bb-emit, future sidecars) and every reply consumer, all reading one contract.

## Boundaries & Constraints

**Always:**
- Additive only: every existing page/file/folder command, reply and fixture stays valid byte-for-byte with its current idempotency_key. `additionalProperties: false` at every level of `command_data`/`reply_data`.
- Both gates agree: whatever the JSON Schema refuses for these shapes, `assert_contract` refuses too (and vice versa for shape rules the schema can express).
- Host is derived, never sent: kind `video`/`gallery` + audience `internal` -> `r2-video`; audience `external` with kind video/gallery stays refused at schema and validator level ("external video").
- Video/gallery command shape (AD-4a): `artifact.video {title (req, 1..300), description? (0..1000), poster? {ref}|{at_seconds 0..86400}, captions? {ref}, indexable? bool, burn_title? bool, encode? auto|always|never, token (req, ^[0-9a-f]{16,64}$), token_source (req, existing|minted|explicit)}`; gallery adds `artifact.items[2..26] {path (safe_path, in files), label (1..120), notes? (0..1000)}`.
- Every `files[]` entry of a video/gallery command carries `ref` (never `inline`). For kind video: `entry` is the source; `poster.ref`/`captions.ref` each equal the `ref` of a files[] entry that is not the entry; files[] holds exactly entry + those referenced files. For kind gallery: files[] paths == the set of `items[].path` (unique), `entry == items[0].path`, and `video` carries no `poster`, `captions` or `burn_title`.
- For video/gallery: `url_date`, `share_token` and `artifact.title` are refused (the title travels in `video.title` only). Kind video forbids `items`; page/file/folder forbid `video` and `items`.
- Idempotency (AD-5 for r2-video): `options_sha256 = sha256(canonical JSON of {"video": video minus token_source, "items": items (gallery only)})` with `sort_keys=True, separators=(",",":"), ensure_ascii=False`, UTF-8; `idempotency_key = uuid5(NS, "r2-video|<slug>||<name>|<manifest_sha256>|<options_sha256>")`. The fact id stays `project_artifact_published_ids` over the fact's OUTPUT manifest (unchanged formula), so it covers outputs, not the key.
- Reply: `reply_artifact.host` adds `r2-video`, `kind` adds video/gallery; r2-video requires `entry_url` (https, path ending `/<token hex16-64>/<name>`) and forbids `url_date`/`share_token_sha256`/`indexes`. `reply_artifact.manifest_sha256` is the request manifest for every kind. `reply_data.url_changed` (boolean) only with an `artifact` whose host is `r2-video`. Validator recomputes `artifact_id` for r2-video but not `idempotency_key` (options are not in the reply).
- Client and service code stays stdlib-only; contract helpers live in `services/agent-hooks/core/validate.py` and are reused, never re-implemented.

**Never:**
- No encode, R2 write, token resolution, gallery build or client change (stories 3.2-3.5). No skillex edits.
- No version token in `type`; no new event/command actions; no change to `artifact.published` schema or its id formula.
- Never write `_bmad-output/implementation-artifacts/sprint-status.yaml`.
- Never let a video command reach the page/file/folder write path in artifact-service.

## I/O & Edge-Case Matrix

| Scenario | Input / State | Expected Output / Behavior | Error Handling |
|----------|--------------|---------------------------|----------------|
| Video command | fixture `command.video` (source ref, poster ref, captions ref, token, token_source minted) | passes `assert_contract` + `validate_envelope`; bb-emit derives the same key | No error expected |
| Gallery command | fixture `command.gallery` (2 items, ref files) | passes both gates | No error expected |
| Inline video bytes | video command whose file has `inline` | refused by both gates | ContractViolation naming `ref` |
| External video/gallery | audience external | refused by both gates | message contains "external video" |
| Missing token / bad token_source | video without `token`, or token_source `random` | refused by both gates | ContractViolation |
| Dangling poster/captions ref | `poster.ref` not in files[] or equal to entry; extra unreferenced file | refused by validator | ContractViolation |
| Gallery mismatch | items paths != files paths, entry != items[0].path, 1 or 27 items, poster in gallery video | refused | ContractViolation |
| url_date / share_token / artifact.title on video | present | refused by both gates | ContractViolation |
| video/items on a page | page with `video` | refused by both gates | ContractViolation |
| Key covers source + options | change source sha, title, poster, token, items label | new key | n/a |
| token_source only differs | minted vs existing, all else equal | same key | n/a |
| Fact id covers outputs | two video commands with different keys, identical output manifest | same fact id, != either key | n/a |
| Video reply | published r2-video reply with `url_changed: true` | passes both gates; artifact_id recomputed | n/a |
| Bad video reply | url_changed on minio-projects reply; r2-video without entry_url or with url_date | refused | ContractViolation |
| Service before 3.2 | valid video command delivered to artifact-service | reply `rejected`, code `kind_not_served`, retryable false; nothing stored | no retries |

</intent-contract>

## Code Map

- `schemas/bloodbank/project/artifact.create.json` -- the command+reply schema. Edit `$defs.command_artifact` (kind enum L256, `allOf` L311-356: the internal->url_date rule must become internal AND kind page/file/folder), add `$defs.command_video`, `$defs.video_ref` (`^sha256:[0-9a-f]{64}$`), `$defs.gallery_item`; `$defs.reply_artifact` (host/kind enums L468-479, allOf L522-577); `$defs.reply_data` (add `url_changed`). Update top-level `description` (drops "refused until story 3.1").
- `services/agent-hooks/core/validate.py` -- the one source of truth. L919-946 constants: drop the 3.1 entries from `_CREATE_DEFERRED_ARTIFACT_KEYS`, `_CREATE_DEFERRED_REPLY_KEYS`, `_CREATE_DEFERRED_KINDS` (keep the mechanism for private/5.1), add video/gallery to `PROJECT_ARTIFACT_CREATE_KINDS`. L949 `project_artifact_create_idempotency_key`: branch for r2-video. Add `project_artifact_create_host(artifact)` and `project_artifact_video_options_sha256(artifact)`. L1111-1287 `_assert_project_artifact_create_command`: allowed keys L1145-1151 add `video`/`items`; kind/audience checks L1157-1179; url_date/share_token L1183-1204 must branch on host; files loop L1213-1238; add video/gallery cross-field checks after it; key error message L1283-1286. L1290-1353 `_create_reply_artifact`: remove r2-video deferral L1303-1308, add r2-video rules, skip key recompute for r2-video. L1356+ reply: allow `url_changed`.
- `services/agent-hooks/core/validate.py:527-586` -- `project_artifact_location`, `project_artifact_idempotency_key`, `project_artifact_published_ids`, `project_artifact_manifest_sha256`: reuse; unchanged.
- `services/agent-hooks/tests/fixtures/project.artifact.create.*.json` -- positive fixtures (ref fixture is the template: slug/name `bloodbank`, NS key). Add `command.video.json`, `command.gallery.json`, `reply.video.published.json`; add `project.artifact.published.video.json` (artifact-service r2-video fact caused by the video command, output files page + mp4 + poster + vtt).
- `services/agent-hooks/tests/test_project_artifact_create.py` -- helpers `rebind`, `reply_key`, `Gates.both_fail` (L100-135). Replace `test_video_and_gallery_refused_until_story_3_1` (L373) and `test_video_and_items_fields_refused_until_story_3_1` (L393); keep `test_external_video_and_gallery_refused` (L379, its share base still applies).
- `services/agent-hooks/tests/test_project_artifact_published.py:67` -- `video_sample()` already proves the r2-video fact; add the fact-covers-outputs test here or in the create tests.
- `services/agent-hooks/tests/test_bb_emit_artifact_create.py` -- add a video payload `--check` test (bb-emit imports `project_artifact_create_idempotency_key` at `bin/bb-emit:115`, uses it at L555; no bb-emit change expected).
- `services/artifact-service/artifact_service/contract.py:228-306` -- `CommandView.from_envelope` maps host via `PROJECT_ARTIFACT_CREATE_AUDIENCE_HOSTS[audience]` (would make a video `minio-projects`). Switch to `project_artifact_create_host`; r2-video prefix `"<video.token>/"`, location = wire location.
- `services/artifact-service/artifact_service/pipeline.py:298-330` -- `_run`: after `validate_command`, before `_prebuild`, answer r2-video with `_answer_error(..., "rejected", "kind_not_served", ..., retryable=False)` (L628 helper).
- `services/artifact-service/artifact_service/runtime.py:57,244` -- `HEAVY_KINDS`/`lane_for` already route video to the heavy lane; read-only.
- `services/artifact-service/tests/test_pipeline.py` -- fake-port pipeline tests; add the kind_not_served test.
- `docs/event-naming.md:871-989` -- §11.4.1: replace the "Refused until their story ships" 3.1 text, document video/gallery shapes, host rule, key formula, reply `url_changed`, fixtures list and a video dry-run line.

## Tasks & Acceptance

**Execution:**
- [ ] `schemas/bloodbank/project/artifact.create.json` -- add video/gallery shapes, conditionals and reply r2-video/url_changed rules per Boundaries -- AC1-3 at the schema gate.
- [ ] `services/agent-hooks/core/validate.py` -- add host/options helpers, video key branch, command and reply cross-field checks; remove the 3.1 deferrals -- AC1-4 at the stdlib gate.
- [ ] `services/agent-hooks/tests/fixtures/` -- add `project.artifact.create.command.video.json`, `project.artifact.create.command.gallery.json`, `project.artifact.create.reply.video.published.json`, `project.artifact.published.video.json` with derived values computed by the helpers -- positive fixtures.
- [ ] `services/agent-hooks/tests/test_project_artifact_create.py` -- positive fixture tests plus one negative per I/O-matrix row, key-coverage and token_source-invariance tests, fact-covers-outputs test; drop the "refused until 3.1" tests.
- [ ] `services/agent-hooks/tests/test_bb_emit_artifact_create.py` -- `--check` of the video and gallery payloads passes and prints the derived key.
- [ ] `services/artifact-service/artifact_service/contract.py` + `pipeline.py` -- derived host, r2-video prefix, `kind_not_served` rejection before `_prebuild` -- the live service never mishandles a now-valid command.
- [ ] `services/artifact-service/tests/test_pipeline.py` -- valid video command -> one `rejected`/`kind_not_served` reply, no storage write, no fact.
- [ ] `docs/event-naming.md` -- update §11.4.1 as in the Code Map.

**Acceptance Criteria:**
- Given the schema and validator, when a video or gallery command matching AD-4a is checked, then both gates accept it, and the same fields on a page/file/folder are refused (before this story they were refused for every kind).
- Given a video command, when its files carry `inline`, its token is missing, or `token_source` is not existing|minted|explicit, then both gates refuse it; a reply for it may carry `url_changed`.
- Given audience external with kind video or gallery, when checked, then both the schema and the validator refuse it.
- Given the fixtures and the key formula, when source sha or any option except token_source changes, then the key changes; and the fact id equals `project_artifact_published_ids` over the output manifest regardless of the key.
- Given the video fixture data, when piped to `bb emit --check --type bloodbank.project.artifact.create`, then it exits 0 and prints the AD-5 key equal to the fixture's `idempotency_key`.

## Spec Change Log

## Review Triage Log

### 2026-12-04 — Review pass
- verdicts: 24 findings — high 0, medium 0, low 16, false 6, maybe-false 2
- findings:
  - `[low]` `[reject]` (blind) A `kind_not_served` rejection is a final ledger row, so a resend of the same command_id after story 3.2 would replay it — no producer sends video commands before 3.5 (video.py is unchanged until then), so only a hand-made pre-3.2 command could hit it; making it non-final adds a ledger branch.
  - `[low]` `[reject]` (blind) `options_sha256` hashes Python's float spelling of `poster.at_seconds` (12 vs 12.0) — every producer is stdlib Python (video.py, bb-emit) and the validator recomputes from the same parsed JSON; normalisation would add a canonicalisation branch for a producer that does not exist.
  - `[low]` `[reject]` (blind) Omitting a default option (encode auto, indexable false) versus sending it yields a different key — one deterministic producer; worst case is one redundant encode whose outputs dedupe at the fact id; normalising defaults adds code.
  - `[low]` `[reject]` (blind) r2-video replies skip the idempotency_key recompute — spec-mandated (options are not in the reply; the uuid shape is still checked at reply level); the fix would edit the spec.
  - `[low]` `[reject]` (blind) No media-type checks on video sources, posters or captions — spec Design Notes deliberately leave this to ffprobe in 3.2 (client MIME guesses vary); the fix would edit the spec.
  - `[false]` `[reject]` (blind) r2-video prefix `<token>/` drops `<name>` — the R2 layout is `video/<token>/<name>` plus content-hashed media under the token (video.py keys `{token}/{name}`, `{token}/{name}-<hash>.mp4`), one token holds one video, so `<token>/` is the correct prefix.
  - `[maybe-false]` `[defer]` (blind) r2-video ordering location includes the slug while the URL does not — unreachable until 3.2/3.3 (rejected before any lock); settled when 3.3 fixes token authority and the physical ordering key; recorded in `deferred` as medium (unverified).
  - `[false]` `[reject]` (blind) `url_changed` cannot be checked because the reply has no token — the reply's `entry_url` carries the final token (validator pins it to `/<token>/<name>`), which the client compares to the URL it printed.
  - `[low]` `[reject]` (blind) reply manifest_sha256/file_count mean request inputs while the fact describes outputs — spec-mandated uniform rule (reply = request manifest for every kind; the >255-file folder already differs); the fix would edit the spec.
  - `[low]` `[reject]` (blind) `kind_not_served` is not in an error-code registry — `error.code` is free-form by the existing contract (digest_mismatch, staged_blob_missing are likewise unlisted); a registry is new public surface.
  - `[false]` `[reject]` (blind) `bb contract --json` is not tested for video kinds — `bb contract` lists domains, entities and actions, not artifact kinds/hosts; video+private is refused by the unchanged 5.1 deferral for every kind.
  - `[low]` `[reject]` (blind) Emptied 3.1 deferral maps leave unreachable branches — harmless, the mechanism is still live for `audience: private` (5.1).
  - `[low]` `[patch]` (blind) Test hygiene: three blank lines before `class Hygiene`, `VIDEO_HOST` re-export, long doc line — patched the E303 blank line (direct deletion); the re-export and line length are cosmetic and rejected.
  - `[low]` `[patch]` (edge) metrics `HOSTS` lacked `r2-video`, so video outcomes were labelled host="unknown" — added `r2-video` to `metrics.HOSTS`; `test_metrics.py` cardinality/label regex now derived from the sets.
  - `[low]` `[reject]` (edge) at_seconds numeric spelling changes the key — same root cause and rejection as the blind float finding.
  - `[low]` `[patch]` (edge) A lone surrogate in a video title/label (or share token) made `bin/bb-emit` crash with UnicodeEncodeError while deriving the key — added `ValueError` to bb-emit's except tuple so assert_contract's clean "not serializable JSON" refusal is reached (the service's `recover_ids` already catches ValueError).
  - `[low]` `[reject]` (edge) `data.options` on a video command is accepted but unused/unkeyed — no producer sends it; refusing it adds a schema conditional and a validator branch the spec did not settle.
  - `[low]` `[reject]` (edge) poster.ref may name a second file whose bytes equal the source — a producer bug only, the path still differs from the entry and 3.2's probe judges the media; guarding adds a branch.
  - `[low]` `[reject]` (edge) r2-video reply accepts any uuid idempotency_key — same as the blind reply-key finding (spec-mandated).
  - `[maybe-false]` `[reject]` (edge) kind_not_served final row replays after 3.2 — same root cause and rejection as the blind finding; would only be low.
  - `[low]` `[patch]` (edge) `docs/event-naming.md` claimed "every other option" moves the video key — reworded: the source manifest and every `artifact.video` / `artifact.items` field move it, `token_source`, `data.options` and a file's `media_type`/`bytes` do not.
  - `[false]` `[reject]` (intent) AC3 schema-level external refusal is only indirect — `test_external_video_and_gallery_refused` runs `both_fail`, which asserts the JSON Schema itself returns errors (`schema_fails`), so the schema refuses external video.
  - `[false]` `[reject]` (intent) The diff touches artifact-service outside the epic's 3.1 technical notes — required by the spec's Never bound (a now-valid video command must not reach the page/file/folder write path); covered by `test_a_valid_video_command_is_rejected_kind_not_served_and_stores_nothing`.
  - `[false]` `[reject]` (intent) The operator-actions clause is not addressed — the story has no human-only action: the live proof (`bb emit --check` of a video command) is agent-runnable and was run; status is `done`.

## Design Notes

- `token` stays in the key (it chooses the URL on a first publish; the service keeps an existing token per 3.3 and answers `url_changed`), but `token_source` is provenance: a rerun of an unchanged source resolves `existing` instead of `minted`, and must still be `duplicate`, not a second encode.
- `encode` is not in AD-4a's list but `video.py --encode` must survive the thin client unchanged (AD-13), so it is added now rather than as a second contract change.
- No media-type constraint on sources: client MIME guesses vary (`.mkv`), and ffprobe in 3.2 is the deterministic judge (`rejected`).
- `kind_not_served` instead of a transient: a retry cannot help until 3.2 ships, and no producer sends video commands until 3.5.

## Verification

**Commands:**
- `cd services/agent-hooks && python3 -m pytest tests -q -p no:cacheprovider` -- expected: all pass (the known pre-existing `test_hub_migration` copilot-path failure excepted).
- `cd services/artifact-service && python3 -m pytest tests -q -p no:cacheprovider` -- expected: all pass.
- `mise run smoketest:schemas` -- expected: exit 0.
- `jq .data services/agent-hooks/tests/fixtures/project.artifact.create.command.video.json | bin/bb-emit --check --type bloodbank.project.artifact.create` -- expected: exit 0, key equals the fixture's `idempotency_key`.

## Auto Run Result

Status: done

**Summary.** `bloodbank.project.artifact.create` now accepts kinds `video` and `gallery` with the AD-4a `artifact.video` object and `artifact.items[2..26]`, additively (every page/file/folder fixture and key is unchanged). Host is derived as `r2-video` for internal video/gallery; external video/gallery stays refused by both gates. Every video/gallery file is a staged `ref`; a video's files are exactly the source (`entry`) plus the files its `poster.ref`/`captions.ref` name; a gallery's files are exactly its item paths with `entry == items[0].path`. The key is `uuid5(NS, "r2-video|<slug>||<name>|<manifest_sha256>|<options_sha256>")` over the source manifest and the canonical options (minus `token_source`); the fact id stays the output-manifest formula. Replies accept `r2-video` artifacts (entry_url pinned to `/<token>/<name>`) and `url_changed`. The live artifact-service derives the new host and answers a valid video/gallery command `rejected`/`kind_not_served` (stores nothing) until story 3.2 serves it. Belsky level: every video/gallery producer (video.py, bb-emit, future sidecars) and every reply consumer now read one contract.

**Files changed.**
- `schemas/bloodbank/project/artifact.create.json` — video/gallery `$defs` and conditionals; reply `r2-video` host/kinds and `url_changed`.
- `services/agent-hooks/core/validate.py` — `project_artifact_create_host`, `project_artifact_video_options_sha256`, video key branch, `_create_video_shape`, reply r2-video rules; 3.1 deferrals removed.
- `services/agent-hooks/tests/fixtures/project.artifact.create.command.{video,gallery}.json`, `project.artifact.create.reply.video.published.json`, `project.artifact.published.video.json` — new positive fixtures.
- `services/agent-hooks/tests/test_project_artifact_create.py` — `VideoContract`/`VideoFixturesAgree` positives and one negative per matrix row; old "refused until 3.1" tests replaced.
- `services/agent-hooks/tests/test_project_artifact_published.py`, `test_bb_emit_artifact_create.py` — video fact fixture and `--check` of video/gallery payloads.
- `bin/bb-emit` — key derivation also tolerates ValueError (lone surrogate) so the contract's clean refusal is reached.
- `services/artifact-service/artifact_service/{contract.py,pipeline.py,metrics.py}` — derived host, r2-video prefix/title, `kind_not_served` gate before `_prebuild`, `r2-video` metrics host.
- `services/artifact-service/tests/{test_pipeline.py,test_metrics.py}` — kind_not_served test; metrics cardinality derived from the label sets.
- `docs/event-naming.md` §11.4.1 — video/gallery shapes, host rule, key formula, reply `url_changed`, fixtures and a video dry-run line.

**Review findings.** 24 findings (high 0, medium 0, low 16, false 6, maybe-false 2). Patches applied (4, all low): metrics `r2-video` host, bb-emit ValueError, doc key wording, test blank line. Deferred (1): r2-video ordering location is slug-scoped while the URL is not (medium, unverified; for story 3.3). Rejected: final kind_not_served row, float/default spelling in the options hash, reply key not recomputed, no media-type checks, error-code registry, unused `data.options`, duplicate-bytes poster, dead deferral branches, cosmetic re-export/line length (low, unlikely or spec-mandated); prefix without name, url_changed unverifiable, bb contract coverage, AC3 indirect, service coupling, operator clause (false). Full reasons in the Review Triage Log.

**Follow-up review recommendation:** false — this pass patched 0 high and 0 medium entries (4 low).

**Verification.**
- `cd services/agent-hooks && python3 -m pytest tests -q -p no:cacheprovider` — 505 passed, 1 failed: the known pre-existing `test_hub_migration::test_cli_discovery_works_with_user_service_path` (finds copilot at `/usr/bin/copilot`), unrelated.
- `cd services/artifact-service && python3 -m pytest tests -q -p no:cacheprovider` — 377 passed.
- `mise run smoketest:schemas` — exit 0.
- Live proof: `jq .data services/agent-hooks/tests/fixtures/project.artifact.create.command.video.json | python3 cli/bb.py emit --check --type bloodbank.project.artifact.create` — PASS, exit 0, `idempotency_key 66059787-1601-563b-a68d-24ba42f0bba4` equal to the fixture's; the gallery fixture likewise derives `e4b8dbb6-1d6c-5748-8386-7fa2b0d95752`.
- Matrix test audit: every I/O row has a passing test (VideoContract, NegativeReply, bb-emit and pipeline tests ran in the suites above).

**Residual risks.** The r2-video ordering location (deferred above) and the final `kind_not_served` ledger row both become live concerns in 3.2/3.3. The options hash is Python-spelling-sensitive for floats; fine while every producer is stdlib Python.
