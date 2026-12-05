# Epic 3 Context: Video and galleries through the service

<!-- Generated from planning artifacts. Regenerate with compile-epic-context if planning docs change. -->

## Goal

Move video and gallery publishing onto the single artifact command so `video.py` becomes a thin client and `services/artifact-service` is the only writer of R2 `video`. The service takes over probing, encoding, poster, captions, player page, R2 upload and cache purge on a heavy lane, so agents are never slowed by an encode and one name always has one URL. Belsky level: the asker is "my video.py run"; the level above is every video or gallery producer and every destination that consumes the published fact. Rollback is `ARTIFACTS_VIA_SERVICE=0` for video.py.

## Stories

- Story 3.1: Video contract
- Story 3.2: Service video encode
- Story 3.3: R2 publish and token authority
- Story 3.4: Galleries
- Story 3.5: video.py thin client

## Requirements & Constraints

- Kinds `video` and `gallery` become valid command kinds (before this epic the schema refuses them). Additions are additive only; `data` stays `additionalProperties: false` at every level.
- The service is the only R2 `video` writer and the only emitter of the `project.artifact.published` fact (origin basis `artifact_service`). Video/gallery host is `r2-video`; external (share) video is rejected at the schema level.
- Every command gets a terminal reply: published, duplicate, superseded, rejected or failed. Video/gallery replies also carry an interim `accepted` that does not end the client's wait, and `url_changed` when the service keeps a different token than the client sent.
- Deterministic media failures (ffprobe/ffmpeg reject the file) are `rejected`, never retried up to the 20-delivery limit. Transient failures nak with backoff, and exhaustion yields `failed` plus a dead-letter row (ids, hash, error only).
- Clients stay stdlib-only Python (macOS system python). CLIs, flags and receipts of `video.py` and `publish.py` are unchanged; the receipt adds `state` and `command_id`, the URL stays the last stdout line, and `ok` is true for published, duplicate and pending. Exit 1 only on rejected/failed or a local error before the spool write.
- Credentials (R2 token, Cloudflare purge token) are `op://DeLoSecrets/...` refs resolved at unit start; never plaintext on disk. No secrets, absolute paths or share URLs in any envelope. Metrics labels are never ids.
- Policy (credential names, key material) lives only in the service; clients carry no copy.
- Test rules: service tests run with no nats-py/boto3 installed (fakes; runtime imports only in `artifact_service/adapters/`); client tests run in the skillex scripts dir. Contract changes must pass `mise run smoketest:schemas`.

## Technical Decisions

- **Command shape (AD-4a):** `artifact.video {title, description, poster ref|at_seconds, captions ref, indexable, token, token_source existing|minted|explicit, burn_title}` and `artifact.items[]` for galleries. The video source is always a staged `ref` (`sha256:<hex>`, never inline), re-hashed by the service. Staging is bucket `artifact-staging`, key `sha256/<hex>`, 10-day expiry, private.
- **Idempotency (AD-5):** for video/gallery the idempotency key covers the source sha and options; the fact id covers the outputs, and the ledger maps key to fact ids. Same key to different outputs is not the page/file "key equals published id" shortcut.
- **Heavy lane (AD-12):** concurrency 1, transcode runs under `heavy`; an `accepted` reply goes out first, then `+WPI` progress acks keep the 120 s ack_wait alive through long encodes. Redelivery of an in-flight `command_id` is acked away, never processed in parallel. Per-location ordering is by stream sequence; a lower-sequence delivery is `superseded`.
- **Crash safety (AD-10/11):** order is validate, ledger, location head, materialize and re-hash, policy, write, verify anonymously over https, prune, hubs, then one sqlite transaction (ledger reply plus outbox fact), reply, ack, outbox publishes the fact. Redelivery after a mid-encode failure resumes idempotently; media is content-hashed so partial uploads do not create duplicate R2 objects.
- **Disk hygiene:** multi-GB sources need a free-disk check before materializing, work in a temp dir, and cleanup on success, failure and crash recovery.
- **Token authority (AD-13, open question 3):** the client resolves the token read-only from R2 or mints one and prints the deterministic URL immediately. The service has the final say: if the name already has a token in R2 it keeps it and replies `url_changed`; a concurrent first publish of one name from two machines is decided by the same rule and recorded. The client's receipt shows the final URL.
- **Layout (AD-15):** R2 `video/<token>/<name>` plus content-hashed media; the Cloudflare cache is purged after upload; public URL is `https://v.delo.sh/<token>/<name>`.
- **Code moves:** probe/encode/poster/captions/page and the gallery builder move from skillex `video.py` into `artifact_service/video.py`; R2 logic goes into `adapters/r2_store.py`; the heavy lane lives in `pipeline.py`. Schema in `schemas/bloodbank/project/artifact.create.json` (one file holds `command_data` and `reply_data`), validator in `services/agent-hooks/core/validate.py`, naming rules in `docs/event-naming.md`.
- **Client timing (AD-13):** spool entry (0600) is written before the network; wait up to 30 minutes for the terminal reply, then report `pending` with the same URL. `--list` stays read-only; `--delete` stays on the legacy path until story 5.3. `publish.py <video>` still hands off to `video.py`.
- **Fact:** a gallery is one artifact of kind gallery with an item manifest, one token and one fact; republishing with a changed item updates the page and prunes the old item only after verify.

## UX & Interaction Patterns

- The gallery page shows each item with its label and a Pick button that copies the choice back to the user; the player page must actually play the encoded clip.
- The producer sees the final URL immediately, then a `pending` or terminal receipt; `url_changed` is surfaced in the receipt rather than hidden.

## Cross-Story Dependencies

- 3.1 (contract) gates everything: 3.2, 3.3, 3.4 and 3.5 all consume the video/items fields and the `url_changed` reply field.
- 3.2 (encode to a local output dir, no R2 write) precedes 3.3 (R2 upload, purge, token authority); 3.4 reuses the 3.2 builder and 3.3 token/R2 path; 3.5 (client) lands last and needs the service side working for its live proof.
- Builds on Epic 2: staging refs (2.1), client staging and spool (2.2), and the flag defaulting machinery (2.5). Story 3.5 commits in the skillex repo.
- Epic 4 (vault sink) consumes the `r2-video` fact as a pointer note only; Epic 5 later moves `video.py --delete` onto the delete command and locks R2 writes to the service.
- As built, `BLOODBANK_COMMANDS.max_age` is still 1d (the 7d raise is blocked on staleness guards), so a command that waits longer than a day relies on the client spool alone.
