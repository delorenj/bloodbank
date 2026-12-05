---
title: 'Story 2.3: Share through the service'
type: 'feature'
created: '2026-12-04'
status: 'done'
baseline_revision: '30bc0ebbf41f0885bb1ae5d36bd868ce2df818de'
story_baseline_revision: 'b0f4e4a50197803082cb7627131db380bfc24920'
skillex_baseline_revision: '1ae854c7630b83a13fe68a7a063cfd698419fd0b'
review_loop_iteration: 0
followup_review_recommended: false
context:
  - '{project-root}/_bmad-output/implementation-artifacts/epic-2-context.md'
warnings: ['oversized']
deferred:
  - summary: >-
      The share link lint misses some internal links: multi-label hosts (a.b.delo.sh), non-UTF-8 text, text types outside SHARE_LINT_EXT (.xml, .csv, .yaml, .map, .webmanifest, .ipynb) and files over 5 MB.
    evidence: |-
      Verified on the regex: at `b` the lookbehind (?<![\w.-]) fails after a dot, and from `a` the run [\w-]+ cannot cross `.b`, so a.b.delo.sh has no hit. The regex, extension list and 5 MB limit are publish.py's legacy lint, copied by design (spec Always: parity-tested; matrix row "Lint scope": legacy parity), so the gap predates this story and lives in both copies. Fixing it changes both copies and the parity test together.
    location: >-
      services/artifact-service/artifact_service/policy.py:48 (INTERNAL_LINK, SHARE_LINT_EXT, LINT_SIZE_LIMIT); skillex artifacts/scripts/publish.py INTERNAL_LINK
    severity: medium
---

<intent-contract>

## Intent

**Problem:** `ARTIFACTS_VIA_SERVICE=1 publish.py --share` exits 1 ("not served by artifact-service yet"), so outsider links still go straight to the `share` bucket with the client's own link lint. The contract, ledger, reply and fact already carry share (`share_token_sha256` only), but the service has no `share` bucket mapping, no grant on it, and no `internal_link` rule.

**Approach:** Serve share through the one door, for every producer: map `minio-share` to bucket `share` and grant the `artifact-service` MinIO user list/put/delete there; append the `internal_link` rule (with `options.allow_link`) to the service's content policy; refuse external video in the validator; teach `bus.build_create_command` to build an `external` command (token in `data.artifact.share_token` only) and route `publish.py --share/--share-token/--allow-link` through it, printing the URL from the token the client holds.

## Boundaries & Constraints

**Always:** the token is in exactly one envelope field, `command.data.artifact.share_token`, plus the client's 0600 spool entry; replies, facts, ledger, location, dead-letter rows, metrics and journald hold `share_token_sha256` or nothing. Share commands carry no `url_date`, `options.index: false`, and AD-5 key `minio-share|<slug>||<name>|<sha256(token)>|<manifest>`. The link lint runs only in the service (AD-14) and only for host `minio-share`; its regex and extension list equal publish.py's legacy copy (parity-tested). Client stays stdlib-only, parses as 3.9. Flag unset keeps the legacy share path byte-identical. Save MinIO "before" state before granting. Path-limited commits in `~/docker` and `~/code/skillex/all-skills`, push, then bump the skillex gitlink and push.

**Never:** no lint or policy code in the client service path; no token or share URL in any envelope other than the command, any log line, metric label, `.rejected/` record or stderr notice; no anonymous policy change on `share` (stays GetObject-only, no list); no default-flag change (2.5); no `sprint-status.yaml` write; never print a credential.

## I/O & Edge-Case Matrix

| Scenario | Input / State | Expected Output / Behavior | Error Handling |
|----------|--------------|---------------------------|----------------|
| Share | `--share` folder, service up | token minted (`secrets.token_hex(12)`); objects at `share/<token>/<name>/<path>`; receipt `published`, `share:true`, `share_token`, URL `…/share/<token>/<name>/<entry>` last; reply/fact carry `share_token_sha256`, no `entry_url`, no token | none |
| Same token, same bytes | `--share-token T` rerun | `duplicate`, same idempotency key, same URL | none |
| New token, same bytes | `--share` again | new `artifact_id`/key, `published` at the new prefix; old share untouched | none |
| Bad token | `--share-token XYZ` | exit 1 local error, nothing spooled | — |
| Internal link | page with `grafana.delo.sh`, `192.168.1.5`, `op://`, `s3.delo.sh/projects/…` | `rejected`, `internal_link`, message names path and hit (≤12), nothing written | exit 1; entry to `.rejected/` with token redacted |
| Allowed link | same page, `--allow-link grafana.delo.sh` | `options.allow_link` sent; `published` | none |
| Lint scope | link in `.png`, file > 5 MB, or internal host | not linted (legacy parity) | — |
| External video | `audience: external`, kind `video`/`gallery` | validator refuses (`contract_violation`, explicit message) | — |
| Share + staging | share folder > 512 KiB | refs staged as in 2.2; same token rules | as 2.2 |
| Pending | service down | `pending`, exit 0, share URL last; spool keeps it | — |

</intent-contract>

## Code Map

- `services/artifact-service/artifact_service/adapters/s3_store.py` -- `BUCKETS` (L43) gets `"minio-share": "share"`; `HttpsVerifier` reuses it (missing share key is anonymous 404, verified live).
- `services/artifact-service/artifact_service/policy.py` -- `DEFAULT_RULES` (L57); add `INTERNAL_LINK`, `SHARE_LINT_EXT`, `LINT_SIZE_LIMIT = 5_000_000`, rule `internal_link(view, item)`.
- `services/artifact-service/artifact_service/contract.py` -- READ-ONLY: share already handled (`CommandView` token/prefix L241-L250, `_reply_artifact`/`_fact_data` hash-only, `recover_ids` secrets → reply scrub).
- `services/artifact-service/artifact_service/pipeline.py` -- READ-ONLY: hubs skip share (L548), location row stores hash (L452), dead letter scrubbed (L687).
- `services/agent-hooks/core/validate.py` -- `assert_contract` create block (~L1150-L1189): kinds check precedes audience; add external-video refusal before the deferred-kind refusal.
- `services/artifact-service/tests/test_s3_store.py` -- L270-L291 pin share as `host_unavailable`; flip to served.
- `services/artifact-service/tests/test_policy.py` -- `test_rules_equal_publish_py` (L172) parity pattern; `pr` fixture.
- `services/artifact-service/tests/test_pipeline.py` -- share tests L483-L510, `make_command(share=True, token=…)` in `conftest.py` L313.
- `services/agent-hooks/tests/` -- validator create tests (find by `share_token`).
- `~/code/skillex/all-skills/artifacts/scripts/bus.py` -- `build_create_command` (L879, audience hardcoded internal, `derive_ids("minio-projects"…)` L929), `command_self_check` (L821, url_date always required), `entry_url_for` (L788), `_reject_entry` (L1377, stores `entry_url`).
- `~/code/skillex/all-skills/artifacts/scripts/publish.py` -- `main` L553-L558 refusal; legacy share block L559-L568 (token regex, plan shape); `via_service_publish` L428; `share_lint`/`INTERNAL_LINK` L66-L156 stay legacy-only; docstring L28-L39, `LEGACY_HINT` L372.
- `~/code/skillex/all-skills/artifacts/scripts/test_publish_service.py` -- `make_reply` (L46, projects-only), `test_share_and_too_many_files_refuse_locally` (L741), `ReplyShape` (L1618), `gate`.
- `ops/live/artifact-service-e2e-proof.py` -- pattern: core-NATS sub on reply + fact subjects, `publish()`, Candystore `psql`, sqlite read.
- MinIO: `share` bucket exists, anonymous `GetObject` only, un-versioned; user `artifact-service` has `artifact-service-projects-rw,artifact-service-staging-ro`. `~/docker/stacks/persistence/minio/policies/` holds the policy files + README.

## Tasks & Acceptance

**Execution:**
- `services/artifact-service/artifact_service/adapters/s3_store.py` -- add the share bucket entry; fix the comment.
- `services/artifact-service/artifact_service/policy.py` -- `internal_link` rule: only `view.host == "minio-share"`, extension in `SHARE_LINT_EXT`, `len(data) <= 5_000_000`; decode `errors="replace"`; hits not containing any `view.allow_link` substring; `Refusal("internal_link", "refusing to share <path>: internal links/addresses found (remove them, or pass --allow-link SUBSTRING for a deliberate one): <up to 12 sorted unique hits>")`; append to `DEFAULT_RULES`; update docstring.
- `services/agent-hooks/core/validate.py` -- `audience == "external"` with kind `video`/`gallery` → `ContractViolation` naming "external video" (checked before the deferral).
- `services/artifact-service/tests/test_policy.py`, `test_s3_store.py`, `test_pipeline.py` -- internal link rejected (nothing written, reply has no token), allow_link passes, internal audience never linted, non-lint ext and >5 MB skipped, ≤12 hits; INTERNAL_LINK/SHARE_LINT_EXT parity with publish.py; share host served through S3Store + HttpsVerifier + pipeline (new token → new artifact; same token+bytes → duplicate); token never in sqlite bytes or captured log records of a share run.
- `services/agent-hooks/tests/` -- external video/gallery negative probe.
- `~/code/skillex/all-skills/artifacts/scripts/bus.py` -- `build_create_command(..., url_date=None, share_token=None, allow_link=None)`: share → audience external, `share_token`, no `url_date`, index false, `allow_link` in options when given, key via `derive_ids("minio-share", slug, None, name, manifest, sha256(token))`; `command_self_check` per audience (token 16-64 lowercase hex); `share_url_for(token, name, entry, base)`; `_reject_entry` writes `entry_url` with the token replaced by `<share-token>` for external commands.
- `~/code/skillex/all-skills/artifacts/scripts/publish.py` -- drop the refusal; `via_service_publish` takes the share token (validated, minted if absent) and allow links; plan/receipt keep legacy share shape (`share`, `share_token`, `name`, `files`, `entry_url`) plus `state`, `command_id`, `idempotency_key`, `event_ids`; docstring and `LEGACY_HINT` updated.
- `~/code/skillex/all-skills/artifacts/scripts/test_publish_service.py` -- `make_reply` share-aware; tests for every matrix row (contract gate on the share command, token only in command + spool file, receipt/URL, `--share-token` reuse, new token new key, bad token, allow_link sent, no client lint, `.rejected/` redaction, pending, staged share); replace the share-refusal test.
- MinIO via `mc` (alias `delo`) -- save before state to `ops/live/evidence/artifact-service-2-3/before/`; create `~/docker/stacks/persistence/minio/policies/artifact-service-share-rw.json` (ListBucket/GetBucketLocation on `share`; Put/Delete on `share/*`), create + attach; README rows; commit those paths in `~/docker` and push; read-back + scope check into evidence.
- `ops/live/artifact-service-share-proof.py` -- reusable live proof (see AC); evidence in `ops/live/evidence/artifact-service-2-3/`.
- `services/artifact-service/README.md`, skillex `artifacts/SKILL.md` (via-service share), `artifact-service/SKILL.md` (2.3 row).

**Acceptance Criteria:**
- Given the service running this story's code with real storage, when `ops/live/artifact-service-share-proof.py` runs, then a real `--share` publish is `published` and anonymous GETs of `share/<token>/<name>/` files match the source sha256; the captured reply and fact, the Candystore fact row, the sqlite file (+WAL) and the unit journal since the run started contain no token (hash present in reply/fact); a `--share-token` rerun is `duplicate`; a new token is a new artifact; an internal-link page is `rejected`/`internal_link` and the same page with `--allow-link` is `published`.
- Given the `artifact-service` credential, when used, then it can put/list/delete in `share`, the attached policies equal the committed files, and `share` stays anonymous GetObject-only.
- Given both test suites and the validator tests, when run, then every matrix row is covered and green, and `mise run smoketest:schemas` exits 0.

## Spec Change Log

## Review Triage Log

### 2026-12-04 — Review pass
- verdicts: 29 findings — high 1, medium 8, low 13, false 7, maybe-false 0
- findings:
  - `[high]` `[patch]` (blind) `before/share-ls-head.txt` held five full 24-hex token prefixes of live shares (bearer links) — redacted to `<token:XXXX..>/`; a grep of the evidence directory finds no 24-hex run except 64-hex digests.
  - `[medium]` `[patch]` (blind) INTERNAL_LINK's `[\w-]+\.ts\.net` branch is quadratic on a long word run and would pin the single consumer — `(?<![\w-])` prefixed in both copies (policy.py and publish.py; the leftmost matches are unchanged and the parity test is green); a 2 MB word-run test lints in under 2 s.
  - `[medium]` `[defer]` (blind) Lint evasions: multi-label `a.b.delo.sh`, non-UTF-8 text, missing extensions, files over 5 MB — the legacy regex and scope are copied by design for parity, so the gap predates this story; deferred (see frontmatter).
  - `[low]` `[patch]` (blind) The README claims "LAN and tailnet addresses" — now "192.168.x.x and 10.x.x.x addresses, `*.ts.net` hosts" in the README and skillex artifacts/SKILL.md.
  - `[low]` `[patch]` (blind) The policy.py docstring said messages never carry content — now: credential/key messages carry the path only; internal_link carries the path plus the regex-matched link text.
  - `[low]` `[patch]` (blind) allow_link matched case-sensitively against a re.I hit — both sides are now lowercased, with a test for both directions.
  - `[low]` `[reject]` (blind) A user-supplied 16-hex token is guessable — the legacy path accepts the same 16-64 hex; minted tokens are 96-bit; a supplied token is the caller's choice, and an entropy floor adds a guard for a rare case.
  - `[medium]` `[patch]` (blind) No share prune or update test; the proof leaves its shares; there is no revoke — share prune test added (grouped with the VG prune gap); leftover proof shares are harmless test pages; unshare/revoke is not part of this story's intent.
  - `[false]` `[reject]` (blind) The leak sweep skips the command stream, dead letters and bb replay — the command is the one place the spec puts the token (BLOODBANK_COMMANDS holds commands); dead-letter rows live in the sqlite file, which the sweep reads byte by byte (+WAL/SHM).
  - `[low]` `[reject]` (blind) The live proof checks no Content-Type/Cache-Control on share — S3Store.put sets both on one code path for every host, unit-tested; adding header checks to the proof is more than a direct correction.
  - `[low]` `[reject]` (blind) A pending share prints a URL that a later internal_link rejection makes 404 — specified by matrix row "Pending" and AD-14 (no client lint); the rejection reaches the owner as a `.rejected/` notice.
  - `[low]` `[reject]` (blind) share-rw ListBucket lets the service list every token prefix — every share prefix is a token, so a prefix condition cannot narrow it; the service is the trusted writer, and the legacy `delo` admin alias already lists.
  - `[false]` `[reject]` (blind) The external cross-field rules are enforced only on the client — validate.py L1175-1195 refuses external without share_token or with url_date; pipeline hubs skip share regardless of index.
  - `[low]` `[reject]` (blind) The live proof hard-codes machine-local paths — like every ops/live proof, it is a big-chungus operator proof; making paths configurable is more than a direct correction.
  - `[medium]` `[patch]` (edge) Quadratic INTERNAL_LINK — same root cause and fix as the blind row above.
  - `[false]` `[reject]` (edge) An empty allow_link string disables the lint — validate.py L1250 `_published_str(link, ..., lo=1)` refuses an empty entry before the service sees it.
  - `[low]` `[patch]` (edge) bus `_SHARE_TOKEN.match` with `$` accepts a trailing newline — now `fullmatch` at both sites, with a trailing-newline test.
  - `[medium]` `[patch]` (edge) The external-video guard was keyed on `_CREATE_DEFERRED_KINDS`, which epic 3 empties — now keyed on a fixed `_CREATE_EXTERNAL_REFUSED_KINDS`, still ahead of the deferral.
  - `[low]` `[reject]` (edge) Files over 5 MB are not linted — specified by matrix row "Lint scope" (legacy parity); the evasion side is in the deferred lint item.
  - `[low]` `[patch]` (edge) allow_link case mismatch — same root cause and fix as the blind row.
  - `[low]` `[reject]` (edge) `--pending` and the spool entry's last_error show the bearer URL — by design (Design Notes): the 0600 spool entry holds the token and `--pending` shows it to its owner; `.rejected/` and stderr are redacted and tested.
  - `[medium]` `[patch]` (edge) The validate.py comment claims the guard outlives epic 3 while it was keyed on the deferral map — same root cause and fix as the external-video row.
  - `[medium]` `[patch]` (verification-gap) No test asserts the real reply's `error.message` for internal_link — the pipeline test now asserts it starts with `refusing to share index.html: internal links/addresses found` and contains `grafana.delo.sh` and `s3.delo.sh/projects` (no fallback occurred).
  - `[medium]` `[patch]` (verification-gap) Prune on the share host is untested — `test_pipeline.py` has a minio-share prune test: only `<token>/shared/stale.txt` is deleted, and `<token>/shared-2/` and `<other>/shared/` survive.
  - `[low]` `[reject]` (verification-gap) internal_link stops at the first offending file, while the legacy lint aggregates across files — the AD-14 policy port is per file with first refusal wins; each rejection names the next file; changing it alters the policy port for a rare multi-file case.
  - `[false]` `[reject]` (verification-gap) The source-text assertion in `test_no_client_side_lint_the_service_decides` is not verification — the same test's `forbid_legacy()` and its one-command-sent assertion verify the behaviour; the extra assertion does no harm.
  - `[false]` `[reject]` (intent) The proof ran against the loop clone, not the deployed unit — AC 1 says "the service running this story's code"; the documented throwaway drop-in does exactly that (re-run after the patches: 114/114, drop-in removed). The shared checkout gets the code when the orchestrator lands epic 2.
  - `[false]` `[reject]` (intent) The spec names test_pipeline.py, but the diff does not touch it — share pipeline coverage sits in test_s3_store.py and test_policy.py, and test_pipeline.py now has the share prune test.
  - `[false]` `[reject]` (intent) The smoketest and suite runs are not in the patch — they ran in Verify: 363/471+1 pre-existing/130 passed, and smoketest:schemas exited 0.

### 2026-12-04 — Review pass
- verdicts: 7 findings — high 0, medium 0, low 0, false 7, maybe-false 0
- findings:
  - `[false]` `[reject]` (blind) The test now depends on `data.command_id` without checking the reply shape — `build_reply` always sets `data.command_id` (contract.py:424) and validates the reply; a missing key would still fail the test loudly.
  - `[false]` `[reject]` (blind) Sibling `_drive` tests have the same ordering race — the other caller (test_nats_adapter.py:440) asserts metric counts, not order; L381 drives one command; `test_pipeline.py` indexes replies from the synchronous rig, which has no lanes.
  - `[false]` `[reject]` (blind) Nothing shows the flake is gone — Verify ran the test 15/15 green (was 1/6 before the fix, and 1/8 at the story baseline `b0f4e4a`) plus the whole artifact-service suite 3x green; that evidence belongs in this record, not in the test.
  - `[false]` `[reject]` (blind) `_drive` raises KeyError when `answered` is never reached — after the 10 s deadline the next fetch sets `seen["text"]` and stops the loop, so the test reaches its assertions and fails on them.
  - `[false]` `[reject]` (blind) The compound assert hides which half failed and lets duplicate replies collapse — pytest's assertion rewriting reports both operands, and `len(replies) == 2` together with a two-id set allows exactly one reply per command.
  - `[false]` `[reject]` (intent) The repair diff covers no matrix row — this pass repairs an epic-1 ordering flake only; the matrix rows are covered by `dfcc377`'s tests, which ran green this pass (363/130/471+1 pre-existing).
  - `[false]` `[reject]` (intent) The tree carries a `sprint-status.yaml` change against the Never list — that edit is the orchestrator's bookkeeping, not part of this diff, and this run neither wrote nor committed it.

## Design Notes

The service side was built share-ready in epic 1 (contract, hash-only reply/fact/ledger, scrubbed errors, no hubs for share); this story turns it on. "External video" is enforced by kind in the validator (AD-4: external is page/file/folder) so it still holds when epic 3 adds video kinds; a video file inside a shared folder stays a plain file, as on the legacy `--raw` path.

The `.rejected/` record is a long-lived file the client prints on every later run, so it keeps a redacted URL (`…/share/<share-token>/<name>/<entry>`) rather than the bearer link; the live spool entry keeps the real URL so `--pending` can show it to its owner.

## Verification

**Commands:**
- `cd services/artifact-service && python3 -m pytest tests -q -p no:cacheprovider` -- expected: all pass
- `cd services/agent-hooks && python3 -m pytest tests -q -p no:cacheprovider` -- expected: all pass
- `cd ~/code/skillex/all-skills/artifacts/scripts && python3 -m pytest -q -p no:cacheprovider .` -- expected: all pass
- `mise run smoketest:schemas` -- expected: exit 0
- `~/.local/share/mise/installs/python/3.14.4/bin/python3.14 ops/live/artifact-service-share-proof.py` -- expected: every check ok, exit 0

## Auto Run Result

**Status: done** (no operator-owed action: the MinIO grant was made with the `delo` alias; the enabled unit serves share once the orchestrator lands epic 2 in the shared checkout).

**Summary.** `--share` now goes through the one door for every producer (commit `dfcc377`; skillex `b2e667c` + `234a1cd`, gitlink `0b2c45a`; `~/docker` `8641240`). The service maps `minio-share` -> bucket `share`, the `artifact-service` MinIO user has `artifact-service-share-rw`, and `share` stays anonymous GetObject-only. `policy.py` appends the parity-tested `internal_link` rule (host `minio-share` only, case-insensitive `options.allow_link`). The validator refuses external video/gallery by a fixed kind set. `bus.build_create_command(share_token=, allow_link=)` builds the external command; `publish.py --share/--share-token/--allow-link` route through it, and `.rejected/` records and stderr redact the token.

**Repair pass (this run).** Deterministic verification failed on `tests/test_nats_adapter.py::test_the_runtime_passes_policy_and_hubs_to_the_pipeline`: it asserted replies in arrival order, but the fast lane (4 workers) runs both commands at once, so the quick policy rejection often replies first. The flake predates this story (1 of 8 green at baseline `b0f4e4a`, 1 of 6 at `30bc0eb`). The test now matches replies by `data.command_id`, with the same assertions plus an exact two-reply check. No production code changed; the intent contract is untouched.

**Files changed (this run).**
- `services/artifact-service/tests/test_nats_adapter.py` — reply assertions keyed by command id, not arrival order.
- This spec — baseline moved to `30bc0eb` for the repair review (`story_baseline_revision` keeps `b0f4e4a`), triage log, this result.

**Review findings.** This pass: 7 findings, all `false` and rejected (reasons in the triage log). No patches, no deferrals. The earlier full-story pass (29 findings) is logged above, with one deferred item in the frontmatter.

**Follow-up review recommended: false.** This pass patched nothing.

**Verification.**
- `services/artifact-service` pytest: 363 passed, three runs in a row; the repaired test 15/15 in isolation.
- `services/agent-hooks` pytest: 471 passed, 1 failed — `test_hub_migration::test_cli_discovery_works_with_user_service_path` (`/usr/bin/copilot` vs a mise path), pre-existing and unrelated to this story.
- skillex `artifacts/scripts` pytest: 130 passed.
- `mise run smoketest:schemas`: exit 0.
- Live share proof: not re-run this pass (service code unchanged since the recorded 114/114 run after the review patches).
- Matrix audit: all 10 rows are covered by tests that ran and passed this run.

**Residual risks.**
- The enabled unit runs `~/code/33GOD/bloodbank`; it serves share (`host_unavailable` until then) only after epic 2 lands there.
- Legacy-parity lint evasions are deferred.
- Proof shares stay in the `share` bucket as harmless test pages.
- The pre-existing agent-hooks `test_hub_migration` failure is still open.
