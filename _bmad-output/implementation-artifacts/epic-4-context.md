# Epic 4 Context: Vault sink from the published fact

<!-- Generated from planning artifacts. Regenerate with compile-epic-context if planning docs change. -->

## Goal

Make the DeLoDocs vault a pure consumer of the `project.artifact.published` fact, so every published artifact lands in the vault from the fact alone and vault content no longer depends on the artifact-sidecar's `artifact.created` event. Belsky level: the asker is "my publish run showing up in the vault"; the level above is every artifact destination, so the sink is built as the reference shape for any later sink (a new destination is a new durable owned by its own component). Rollback is disabling the new projector durable; facts keep flowing.

## Stories

- Story 4.1: Projector consumes published
- Story 4.2: Pointer notes
- Story 4.3: Backfill and live proof

## Requirements & Constraints

- Every published artifact reaches the vault from the fact only. The sink never calls the service, a producer or Candystore, and never deletes anything.
- Date folder is the fact's `url_date`, else `published_at` converted to America/New_York.
- Bytes are fetched only for `minio-projects` (anonymous https GET) and sha-checked against the fact's manifest; a mismatch must not land bytes silently.
- `r2-video`, `minio-share` and any artifact over 64 MiB get a pointer note only (title, kind, host, date, entry URL when public). `minio-projects` files also get the pointer note next to them.
- Share artifacts carry `share_token_sha256` only: no share token or share URL may ever appear in the vault, in notes, logs or metrics.
- Unmapped projects are held, never dropped. A replayed fact never writes a duplicate.
- While the old `artifact.created` durable still runs (until story 5.2), the two inputs must not write the same vault path twice; the existing no-clobber rule decides.
- No secrets in files; credentials are `op://DeLoSecrets/...` refs. Never call `/usr/bin/op`. Metrics labels never carry ids.
- Backfill is explicit, never automatic: print a dry-run count first, cap files and bytes per run, rate-limit so DeLoDocs' Syncthing is not flooded, and be idempotent on re-run.
- Success: parity `vault` leg (published facts with no projection) reads 0, and a live publish through the service appears in the vault within 60 s.

## Technical Decisions

- The sink is a new durable on `bloodbank.evt.project.artifact.published` inside `services/artifact-vault-projector` (main.py, resolver.py, vault_moves.py and their tests). Stdlib-only Python, as every service in this repo; tests use a fake HTTP fetcher and need no network.
- New durable uses DeliverPolicy NEW plus the explicit backfill command (4.3) for history; historical facts are not re-published through the service.
- Existing projector behaviors apply unchanged: project-to-`Projects/<Name>` mapping, hold on unmapped, no-clobber with deterministic `-<sha8>` suffix.
- Layout: `<mapped Projects/<Name>>/<YYYY-MM-DD>/<name>/...` for files plus `<name>.md` pointer note.
- Fact fields the sink relies on: host (`minio-projects`, `minio-share`, `r2-video`; `minio-private` arrives in epic 5), manifest with sha256 per path, `url_date`, `published_at`, entry link, `origin.basis` `artifact_service`. Fact ids are idempotency keys (uuid5), so replay detection can key on them.
- `ops/live/artifact-parity.py` gets its `vault` leg rebased to count published facts with no projection; it opens the service sqlite read-only (`mode=ro`), never via an API.
- Epic 5.1 later extends the sink: `minio-private` fetched with its own read-only `op://` credential, pointer note without a URL. Keep the host handling extensible (readers that hard-code the host enum are an open audit item).
- Contract naming rules live in `docs/event-naming.md`; vocabulary via `bb contract`. Contract changes pass `mise run smoketest:schemas`.

## Cross-Story Dependencies

- 4.1 (fetch, sha-check, write, mapping, replay, two-input safety) gates 4.2 (pointer notes extend the same projector) and 4.3 (backfill reuses the same write path and the parity leg counts its projections).
- Consumes epics 1 to 3: the `artifact_service` fact for page/file/folder (epic 1) and for `r2-video` and gallery artifacts (epic 3, pointer note only).
- Epic 5 follow-ups: 5.1 adds `minio-private`; 5.2 retires the sidecar's `artifact.created` so the two-input overlap ends; parity `vault` leg joins the 7-day zero-streak success criterion.
- Live proofs run from the shared checkout (`~/code/33GOD/bloodbank`) after the code is pushed and pulled there; a projector unit change needs the unit installed and running there. Story 4.3 needs one real publish through the service plus a video and a share publish observed (from 4.2).
