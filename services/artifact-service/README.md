# artifact-service

The single writer behind `bloodbank.project.artifact.create` (initiative I-16). A command in,
one terminal reply out, one `project.artifact.published` fact from a transactional outbox.
Design: `_bmad-output/planning-artifacts/architecture-artifact-service/ARCHITECTURE-SPINE.md`
(AD-10 order, AD-11 crash and replay, AD-12 concurrency). Rules while under construction: the
`artifact-service` skill (`~/code/skillex/all-skills/artifact-service/SKILL.md`).

Status (story 1.7): the chain is live-proved as an installed systemd unit (see "Unit and live proof" below). The stdlib-only core is wrapped in a live NATS runtime, stores to real MinIO,
enforces content policy and writes the hubs. It consumes the durable `bloodbank-artifact-service` on
`BLOODBANK_COMMANDS`, runs fast and heavy lanes with `+WPI` progress acks, drains the outbox and
writes a metrics textfile. `run` materializes each command, refuses credential-named files and
private-key material (`rejected`, nothing written), writes inline artifacts to the `projects`
bucket through an S3 adapter, verifies each object with an anonymous https GET (sha256), prunes
stale keys after verify, rewrites the day and project hub pages (when `options.index` is true) and
answers the command with `indexes`. The in-memory fake stays behind `--fake-storage`. Share
(audience `external`, host `minio-share`, bucket `share`) is served since 2.3: see "Share" below. `publish.py` and `video.py` send the command
through this service (story 1.6, default since 2.5, the only path since 5.5); the hourly parity reconciler has a `command` leg for the whole command door.

## Layout

| Path | Role |
| --- | --- |
| `artifact_service/contract.py` | validate a command via `core.validate`; build the reply and the `artifact_service` fact |
| `artifact_service/ledger.py` | sqlite (WAL, 0600): `ledger`, `location`, `outbox`, `dead_letter`; one transaction per commit |
| `artifact_service/pipeline.py` | AD-10 order over injected ports; per-location serial, in-flight drop, backoff |
| `artifact_service/runtime.py` | stdlib: canonical durable config, `/jsz` overlap preflight, consumer plan, lane classification, `Lanes`, `ProgressThrottle` |
| `artifact_service/adapters/nats_bus.py` | the only nats-py module: `JsDelivery`, `JsBus`, `ensure_consumer`, `Runtime.run()` |
| `artifact_service/adapters/s3_store.py` | boto3 `Store` (lazy import): host -> bucket map (`minio-projects` -> `projects`), `Content-Type` + `Cache-Control`, paged listing, `make_client(env)` |
| `artifact_service/adapters/https_verify.py` | stdlib `Verifier`: anonymous https GET of `<public_base>/<bucket>/<key>`, sha256 of the body; `HttpsVideoCheck` (story 3.3) for v.delo.sh pages and media |
| `artifact_service/adapters/r2_store.py` | story 3.3: `R2VideoSink` (bucket `video`, sha256 in object metadata, multipart from 64 MiB), `CloudflarePurge`, `make_r2_client`/`purge_from_env` (boto3 lazy) |
| `artifact_service/policy.py` | stdlib: `ContentPolicy` over an ordered rule tuple (`credential_file`, `key_material`); same patterns as `publish.py` `guard()` |
| `artifact_service/hubs.py` | stdlib: `PAGE`, `render_day`/`render_project` (canonical renderer; output pinned by the golden fixtures under `tests/fixtures/hubs`, which matched the legacy render until 5.5 deleted it), `mc_time`, `StoreHubs` over any store with `list_objects` |
| `artifact_service/video.py` | stdlib: the one encoder (story 3.2): probe, encode/remux, audiogram, poster, captions and the player page behind a `Runner` port; `VideoEncoder`, `Workspace`, `SubprocessRunner`, `LocalVideoSink` |
| `artifact_service/logscrub.py` | stdlib: `RedactingFilter` (S3 secret, hub token, share tokens, presigned params) on the root handlers; clamps botocore/boto3/urllib3/s3transfer/nats to WARNING |
| `artifact_service/fake_storage.py` | `MemoryStore` (with `list_objects`), `MemoryVerifier` (behind `--fake-storage`), `AllowAllPolicy` (tests only) |
| `artifact_service/metrics.py` | node-exporter textfile: label-free gauges plus `CommandStats` (`artifact_service_commands_total{state,kind,host}`, `artifact_service_command_seconds_sum/_count{kind}`, `artifact_service_last_success_timestamp`), atomic 0644 write |
| `artifact_service/__main__.py` | `run`, `--status`, `--dead-letters` |
| `tests/` | fakes for every port; crash, replay, duplicate, supersede, dead-letter, concurrency, runtime, lanes, CLI |

State lives at `~/.local/state/artifact-service/state.sqlite3`. With fake storage the runtime uses
`fake-storage.sqlite3` next to it, so the real ledger never holds a `published` row for bytes
nobody stored.

## Run

```bash
# --no-masking: the access key id is the service's readable name and the runtime never logs env or secrets (AD-19)
op run --no-masking --env-file ops/systemd/artifact-service/artifact-service.env.op -- python3 -m artifact_service run   # real MinIO
python3 -m artifact_service run --fake-storage   # or ARTIFACT_SERVICE_FAKE_STORAGE=1: in-memory fake, own sqlite
python3 -m artifact_service --status [--fake-storage]        # counts by state, outbox, dead letters (JSON, read-only)
python3 -m artifact_service --dead-letters [--fake-storage]  # dead-letter rows (JSON, read-only)
```

Settings come from env: `ARTIFACT_SERVICE_NATS_URL`, `ARTIFACT_SERVICE_NATS_MONITOR_URL`,
`ARTIFACT_SERVICE_STATE`, `ARTIFACT_SERVICE_FAKE_STORAGE`, `ARTIFACT_SERVICE_TEXTFILE`,
`ARTIFACT_SERVICE_PUBLIC_BASE`, `ARTIFACT_SERVICE_S3_ENDPOINT` (default `https://s3.delo.sh`), `LOG_LEVEL`.
The hub token is `ARTIFACT_SERVICE_HUB_TOKEN` (`op://DeLoSecrets/osv2ikrkqowlquv6vkyn3xx6au/credential`, item
"Artifacts hub token", the one the legacy `publish.py` used; 12-64 lowercase hex). With real storage
a missing or malformed token exits 2 before NATS or the ledger is touched; `--fake-storage` without
it runs with no hubs. It never enters `Settings`, logs or errors.
To rotate it: write a new value to the vault item, restart the unit, then run `python3 -m artifact_service
retire-hubs` (dry run), then `--apply`, under the unit's `op run --env-file`. Old hub links then answer 404.
The credentials are `ARTIFACT_SERVICE_S3_ACCESS_KEY` and `ARTIFACT_SERVICE_S3_SECRET_KEY`, resolved by
`op run` from `op://DeLoSecrets/<item-uuid>/{username,credential}` (item "MinIO projects writer
(artifact-service)"; MinIO user `artifact-service`, policy `artifact-service-projects-rw`: write on
`projects` only, source in the `~/docker` repo `stacks/persistence/minio/policies/`). They are never
stored in `Settings`, logs or files.

The R2 and Cloudflare credentials are the service's OWN (story 5.4, DW-32): the five `ARTIFACT_SERVICE_R2_*` /
`ARTIFACT_SERVICE_CF_*` refs name one item, "Cloudflare R2 - video writer (artifact-service)"
(`he4o3os42dxug2wms35uz1cwrc`), holding an R2 token scoped to bucket `video` (Item Read + Write) and a Cache
Purge token scoped to zone v.delo.sh, both minted for this unit alone. They are not the shared item agents' legacy
`video.py` wrote with (disabled in 5.5), and not the agents' read-only item. Agents hold only the scoped MinIO user
`artifact-agent` (stage and read, mc alias `artifacts`) and a bucket-`video` read-only R2 token (mc alias
`artifacts-video`). `python3 ops/live/artifact-scoped-credentials-proof.py` (and `--ssh mac`) proves the split live and
`python3 ops/live/artifact-writer-inventory.py --strict` lists every root or shared-key writer left and gated story 5.5's lock. Story 5.5 then locked writes: `delo`/`delodrive` are bound to MinIO user `agent-general` (cannot write `projects`, `share`, `artifact-private`), `deloroot` and the Mac's root service account are gone, both shared R2 tokens are disabled, and the client carries no storage-write code (`python3 ops/live/artifact-lock-proof.py [--ssh mac]`, cutover `ops/live/artifact-lock-cutover.json`, rollback `_bmad-output/implementation-artifacts/spec-5-5-before/ROLLBACK.md`).
At start the runtime reads `/jsz` and refuses to run
when another durable on `BLOODBANK_COMMANDS` has a filter overlapping `bloodbank.cmd.project.artifact.create`
(it exits 1 naming that durable and creates no consumer). With `/jsz` down it binds an existing
durable but refuses to create a missing one. A durable whose config drifted is updated to the
canonical one (`ack_wait` 120 s, `max_deliver` 20, explicit ack, deliver policy `all`).

Exit codes of `run`: 0 clean stop; 1 transient failure (systemd restarts it); 2 storage not
configured (S3 credentials or the hub token missing or malformed; nothing is created, no NATS connect); 3 another durable's filter
overlaps ours. 2 and 3 are permanent, and the unit
sets `RestartPreventExitStatus=2 3`. `run` cannot be combined with `--status` / `--dead-letters`.
A clean stop removes the metrics textfile.

## Unit and live proof (story 1.7)

`ops/systemd/artifact-service/bloodbank-artifact-service.service` is installed (copied to
`~/.config/systemd/user/`) and `enable`d. It runs from the shared checkout `~/code/33GOD/bloodbank` and carries a
`ConditionPathExists=` on `services/artifact-service/artifact_service/__main__.py` there, so until epic 1 lands in
that checkout the enabled unit is skipped cleanly at login (no restart loop); the first `systemctl --user start`
after the pull begins the soak gate. Real storage by default; the header shows the optional fake-storage drop-in, the
`loop-clone.conf` drop-in (the bridge that runs the unit from the loop clone), and the rollback (`spec-5-5-before/ROLLBACK.md`,
`systemctl --user disable --now bloodbank-artifact-service`, `max_age` untouched).

`publish.py` always uses the service (default since 2.5, only path since 5.5), so the unit must run the code the clients speak. While an epic is only in
the loop clone the bridge stays installed; once the epic lands, `ops/bmad-loop-epic.sh` runs `ops/bmad-loop-landed.sh` (a
separate script started by path: a running bash keeps reading the copy of the script it opened, so a line a landing adds to
`bmad-loop-epic.sh` itself never runs in that landing) both before `bmad-loop run` and after its push. That pulls the shared
checkout and runs `ops/systemd/redeploy-landed.py --apply --clone <clone>`. It retires the bridge when the
clone HEAD is an ancestor of the shared HEAD (or the service subtree is identical), and restarts every active
`bloodbank-*` unit whose tracked files, or whose imported dependencies (`WATCH`: the artifact units load `core.validate` from
`services/agent-hooks/core` and the schemas under `schemas/bloodbank/project`), are newer than its process. It never starts a stopped
unit; without `--apply` it only prints the plan. Tests: `python3 -m unittest discover -s ops/systemd -p 'test_redeploy_landed.py'`.

End-to-end proof (the reusable gate for every later I-16 story that changes the command path; needs the unit running,
nats-py, docker for Candystore, `systemctl --user`; it holds no credentials and drives the real client scripts):

```bash
~/.local/share/mise/installs/python/3.14.4/bin/python3.14 ops/live/artifact-service-e2e-proof.py [--tag T] [--skip-crash] [--unit U]
```

Steps: A page, F folder with a binary, D reruns (`duplicate`, no new fact), K stop the unit -> `pending` with a spooled
entry -> start -> reply and fact -> past the 120 s dedupe window `bus.py --replay` (the stored reply makes two replies
for that command_id; the ledger, outbox and Candystore keep one row/fact), P parity. Exit 1 on any failed check.
Evidence: `ops/live/evidence/artifact-service-1-7/`.

Parity (read-only; opens the service sqlite `mode=ro`, Candystore SELECT only, the client spool read only):

```bash
python3 ops/live/artifact-parity.py --legs command --json --no-metrics --no-state   # --service-db / --command-spool to override
python3 -m unittest discover -s ops/live -p 'test_artifact_parity.py'
```

The `command` leg misses: `command-ledger:<id>` (non-final `failed` row), `command-fact:<id>` (published row whose
fact is not in Candystore), `command-outbox:<event_id>` (fact never published), `command-rejected:<id>` (client
`.rejected/` record) and `command-pending:<id>` (stale spool entry); all older than `--grace-minutes`.

Earlier proofs, with the runtime started by hand under `op run`. Live store proof:
`op run --no-masking --env-file ops/systemd/artifact-service/artifact-service.env.op -- python3 ops/live/artifact-service-store-proof.py`
(A, A2 with fewer files, late resend B; anonymous GET checks; fact in Candystore; scope: a put to
`artifact-staging` is denied; `share` joined the grant in 2.3). Policy + hubs proof (runtime up under `op run`): `op run --no-masking --env-file ops/systemd/artifact-service/artifact-service.env.op -- python3 ops/live/artifact-service-policy-hubs-proof.py`
(a published page with `indexes`; both hubs served anonymously; a `.env` and a key-material
command are `rejected` and their URLs are 404). Bus-only probe: `python3 ops/live/artifact-service-command-probe.py`;
stream size: `python3 ops/live/command-stream-report.py`. Both need nats-py (the mise python has it).
Evidence: `ops/live/evidence/artifact-service-1-3/`, `artifact-service-1-4/` (before/after MinIO state, proof transcript), `artifact-service-1-5/` (proof transcript, textfile samples, leak check; the runtime stderr log was kept local and is not committed, the leak check records the grep commands used on it), `artifact-service-1-6/` and `artifact-service-1-7/` (the unit end to end).

A verify mismatch, a 404, a 5xx or a network error is transient: the pipeline naks with backoff and
delivery 20 answers `failed` with a dead letter. A host with no bucket entry is `rejected`
(`host_unavailable`; none is unmapped now that `minio-share` is served). A credential-named file or private-key material is `rejected` (`credential_file` / `key_material`)
before any write. A hub error never fails the command: the reply simply has no `indexes`. The S3 client drops `Expect: 100-continue`, because behind Cloudflare a
denied put otherwise hangs until the read timeout.

## Share (story 2.3)

`audience: external` maps to host `minio-share` and bucket `share`; objects land at `share/<token>/<name>/<path>`
and are verified with an anonymous https GET like any other host. The service credential holds three policies:
`artifact-service-projects-rw`, `artifact-service-staging-ro` and `artifact-service-share-rw` (list, put and delete
on `share`; reads stay anonymous, and the `share` bucket policy itself stays GetObject-only with no listing). The
token lives in exactly one envelope field, `command.data.artifact.share_token`; the reply, the fact, the ledger,
the location row, dead-letter rows, metrics and the journal hold `share_token_sha256` or nothing. Same token and
bytes is `duplicate`; the same bytes under a new token is a new artifact. A share has no hub pages.

## Private (story 5.1)

`audience: private` (page, file or folder; never video or gallery) maps to host `minio-private` and bucket
`artifact-private`: objects land at `artifact-private/<slug>/<name>/<path>`, with no date and no token, so one
slug and name re-published is one location that supersedes itself. The bucket has **no anonymous grant** (an
anonymous GET answers 403), so the service verifies it with `S3Verifier`, an authenticated `get_object` by its own
credential (the `artifact-service-private-rw` policy joins the user's other policies); `RoutingVerifier` sends
`minio-projects` and `minio-share` to the anonymous https verifier and everything else to `S3Verifier`, and
`HttpsVerifier` refuses `minio-private` on its own. A missing key verifies as absent, any other error is transient.
A private artifact has no hub pages (`options.index` is accepted and ignored), and the reply and the fact carry no
`entry_url`, `url_date`, `share_token_sha256` or `indexes`. The vault sink reads it with its own read-only
credential (`artifact-vault-projector-private-ro`, see `services/artifact-vault-projector/main.py`) and writes a
pointer note with no link. Live proof: `ops/live/artifact-service-private-proof.py` (evidence
`ops/live/evidence/artifact-service-5-1/`).

The content policy gains the `internal_link` rule: a shared (`minio-share`) text file (`.html .htm .js .mjs .css
.json .md .txt .svg`, at most 5,000,000 bytes) that links into a private surface (`*.delo.sh` services, the
`projects` bucket, 192.168.x.x and 10.x.x.x addresses, `*.ts.net` hosts, `op://`, localhost) is `rejected` with code `internal_link` and
nothing written. A hit that contains one of the command's `options.allow_link` substrings is allowed. The regex and
extension list equal the legacy `publish.py` copy (parity-tested). The validator refuses external video and
gallery by kind. Live proof: `~/.local/share/mise/installs/python/3.14.4/bin/python3.14
ops/live/artifact-service-share-proof.py` (evidence `ops/live/evidence/artifact-service-2-3/`, including the MinIO
state saved before the grant).

## Delete (story 5.3)

`bloodbank.project.artifact.delete` (reply `bloodbank.rpy.project.artifact.delete`) removes one artifact location on any
of the four hosts and announces `bloodbank.project.artifact.deleted` (contract: `docs/event-naming.md` 11.4.2). The
command names `host`, `name` and the one locator the host needs (`url_date` for `minio-projects`, `share_token` for
`minio-share`); it has no files and no bytes. The consumer is the same durable as create, now with
`filter_subjects [create, delete]` (the plain `filter_subject` of an older durable is drift and is updated at start;
the overlap preflight checks both subjects), so a delete and a create of one URL share a stream order, a fetch loop,
the per-location lock and the AD-12 watermark. A delete runs on the fast lane. A rollback to a build older than
story 5.3 rewrites the durable back to the create-only `filter_subject`, so deletes stay unconsumed in the stream
until this build starts again.

Order: replay of a final row, then `host_not_served` for an `r2-video` delete with no video sink (both before the
lock, as create does), then, under the location lock, the AD-12 check (`superseded`, nothing deleted), then list the
location's keys (`r2-video`: every `<token>/` prefix the name ever held, the ledger binding plus
`VideoSink.find_tokens`), queue the public URLs in the ledger table `purge_queue` (`r2-video` only), delete the
objects (`r2-video`: each token's page last, so a redelivery still finds the token), purge the Cloudflare edge,
release the name's token binding, rewrite the hubs of a `minio-projects` page (best effort), then ONE commit of the
ledger row, the outbox fact (only for `deleted`) and the location row (`deleted = 1`, watermark = max(head,
`requested_at`)), and only then clear the queue. A purge that fails naks; the redelivery finds nothing left to list, purges the queued URLs and still answers
`deleted` with the true object count (`objects_deleted` for `r2-video` is the queued-URL count). `absent` (nothing
there, or already deleted) writes the tombstone row but no fact. A republish of the same bytes after a delete is
`published`, never `duplicate`. The staging bucket is never touched (ILM is the only reaper), and the vault sink
never deletes on the fact. The `Bus` port takes an optional `subject`, so replies, replays and outbox facts go out on
the envelope's own subject. Metrics count `deleted` (a success state) and `absent`. Clients: `video.py --delete` and
`publish.py --delete` in skillex `all-skills/artifacts`. Live proof: `ops/live/artifact-service-delete-proof.py`
(evidence `ops/live/evidence/artifact-service-5-3/`).

## Claim check: staged refs (story 2.1)

A file that does not fit inline travels as `ref: "sha256:<hex>"`. The real runtime resolves it through
`adapters/s3_store.py` `S3Staging`, which reads `artifact-staging/sha256/<hex>` with the service's own
credential (policy `artifact-service-staging-ro`: `GetObject` plus `ListBucket`, no write and no delete;
policy source in the `~/docker` repo `stacks/persistence/minio/policies/`). The bucket is private
(anonymous GET is 403), unversioned, ILM expiry 10 days; the service never deletes a staged blob, ILM is
the only reaper. The pipeline re-hashes every byte it reads, and every file is materialized before the
first write, so a bad or missing blob publishes nothing. Errors: wrong bytes are `rejected`
`digest_mismatch` (permanent); a page, share or private artifact whose declared bytes total over 1 GiB (`FAST_LANE_MAX_BYTES`) is `rejected` `too_large` before any fetch (publish larger media as a video, or split it); a missing or vanished blob is `failed` `staged_blob_missing`,
`retryable: true`, not final (re-stage and resend); any other S3 error is transient (nak with backoff).
`--fake-storage` wires no staging, so refs answer `failed` `staging_unavailable`. `ListBucket` is granted so
a missing key is `NoSuchKey`, not a 403 that would burn 20 deliveries. Live proof (stages a 3 MiB blob with
`mc`, publishes a mixed inline and ref command, anonymous sha256 compare; `--negatives` adds the missing
ref): `ops/live/artifact-service-staging-proof.py`, evidence `ops/live/evidence/artifact-service-2-1/`.

## Video (story 3.2)

A `kind: video` command is encoded by the service on the heavy lane (concurrency 1), so an agent's CPU never
encodes again. It is **served only when `Ports.video` (a `VideoSink`) and `Ports.encoder` (a `VideoEncoder`) are
both set** (story 3.3 adds `Ports.purger` and `Ports.video_check`; the live wiring supplies all four together);
otherwise the reply is `rejected` `kind_not_served` with no `accepted`. `gallery` is served under exactly the
same condition (story 3.4, "Galleries" below). A
fact must never name a `v.delo.sh` URL whose bytes were not written there. `video.LocalVideoSink` is the
local-directory sink for the 3.2 proof and the tests; the live unit uses the R2 sink (see "R2 publish and token
authority (story 3.3)").

Order for a served command: final-row replay, then one interim `accepted` reply (not ledgered, best effort),
the location lock, the head (duplicate or superseded, as for pages), then resume-or-(free-disk check, stream
each staged ref to `<work_root>/<idempotency_key>/src/` and re-hash it, policy, encode under `heavy` with `+WPI`
progress), build the fact over the OUTPUT manifest, put the media then the page last, verify every object,
prune the token, one commit (ledger row, fact, head), reply, ack, outbox. Nothing reaches the sink before the
encode finished and the fact was built.

Outputs under the token: `<name>-<sha10>.mp4`, `<name>-<sha10>.jpg`, optional `<name>-<sha10>.vtt` (immutable
cache) and the page `<name>` (`max-age=60`). The page's `og:`/`twitter:` tags are absolute under the video base
(default `https://v.delo.sh`, `Pipeline(video_base=...)`); its player `src`/`poster`/`<track>` are bare relative
filenames, so one page plays from v.delo.sh, the proof server or any static host.

Work dir: `<work_root>/<idempotency_key>/done.json` (beside `out/`, so a video named `done.json` cannot collide
with it) is written last and lists every output with its sha256; a directory whose outputs still match it is a
finished encode and a redelivery (or a resend with a new `command_id`, same key) reuses it instead of encoding
twice. It is removed after every terminal answer; a transient nak keeps only a finished encode;
`VideoEncoder.recover()` (run in `Pipeline.__init__`) removes directories without `done.json` and finished ones
older than 24 h.

| Answer | Code | When |
| --- | --- | --- |
| `rejected` | `media_rejected` | ffprobe or ffmpeg exited > 0, or the file has no video or audio stream (final, never retried) |
| `rejected` | `media_timeout` | a tool outlived its timeout (default 7200 s per call): the same file would time out again |
| `rejected` | `token_conflict` | the token's prefix already holds another name's page (the prune would delete that video) |
| `rejected` | `digest_mismatch` | a staged blob does not match its declared sha256 and length |
| `failed` (retryable, not final) | `insufficient_disk` | free space under the work root < 2 x source bytes + a 1 GiB reserve (nothing is fetched), or, after the probe, < the encode's output bound + the reserve: a transcode is bounded by `duration x (maxrate 8 Mbit/s + 160 kbit/s audio) x 1.1`, a remux by the source size, so a low-bitrate source that would grow is refused before ffmpeg writes; the client resends once space frees |
| `failed` (retryable, not final) | `staged_blob_missing`, `staging_unavailable` | as for pages |

Transient (nak with backoff, `failed` + dead letter at delivery 20): an ffmpeg that died by a signal (a negative
return code, or a shell-style 129-131/134/137/139/143; ffmpeg 7's own error exits such as 183 stay
`media_rejected`), a host fault in stderr (out of memory, a missing encoder or filter, `heavy`'s scope failing to
start), a missing tool, a sink or verify error. ffmpeg running out of disk answers `insufficient_disk`. Rejection
messages never carry absolute paths (the work dir reads `<work>`).
Live proof (real ffmpeg and `heavy`, a local sink served over http, the video fully decoded):
`~/.local/share/mise/installs/python/3.14.4/bin/python3.14 ops/live/artifact-service-video-encode-proof.py`,
evidence `ops/live/evidence/artifact-service-3-2/`.

## R2 publish and token authority (story 3.3)

The live unit serves video. `adapters/r2_store.py` is the one R2 writer: `R2VideoSink` (bucket `video`, keys
`<token>/<name>` for the page and `<token>/<name>-<sha10>.<ext>` for media, no key prefix, the legacy `video.py`
layout) and `CloudflarePurge`. Every put sets `ContentType`, `CacheControl`, `ContentDisposition: inline` and the
object metadata `sha256`; a file of 64 MiB or more goes multipart (64 MiB parts, 4 workers). `sha256(key)` answers
from `head_object` metadata and never reads bytes back, so an object written without that metadata (a legacy
one) is simply put again. boto3 is imported lazily inside `make_r2_client` and nowhere else.

**One name, one URL.** Before `accepted` the pipeline resolves the token read-only: the ledger binding for the
name (`video_token`), else the newest R2 page for the name (`sink.find_token`, a bucket listing, so it also
covers names published by legacy `video.py`), else the token the command sent. Inside the location lock the
binding is written with `INSERT OR IGNORE` and re-read: the bound token is final and wins over the pre-lock
resolution, so two machines publishing one new name cannot mint two URLs. When the final token differs from the
sent one the replies that carry the artifact (accepted, published, duplicate) add `url_changed: true`, the
ledger records an override row (`video_token_override`: command, name, sent token, kept token, time) and one INFO
line says so (no paths). A `token_conflict` rejection releases the binding it just made. A resend carrying the
bound token is a new idempotency key and re-encodes once.

The r2-video ordering location is `r2-video|<name>` (the slug is dropped, like share), so two projects sending one
name serialize on one head. `artifact_id` still derives from the wire location, which includes the slug.

**Publish order** (inside the heartbeat, so a slow put never trips the ack wait): put each output, media first and
the page last, skipping a key whose stored sha256 already equals the output's (a redelivery after a partial
upload re-puts nothing it already wrote) -> verify from the metadata -> purge the page URL -> anonymous https
check (the page is fetched with `Cache-Control: no-cache` and hashed; media is a HEAD with `200` and
`Content-Length` equal to the bytes) -> prune keys not in the new set -> purge the pruned URLs -> commit.
Purge is best effort: a failed page purge is logged and the prune is skipped this time (old media stays until the
next publish of the name, so no cached page ever points at deleted media); a failed pruned-URL purge is logged.
An https-check mismatch or error is transient (nak with backoff, `failed` at exhaustion). The purge is
`POST /client/v4/zones/<zone>/purge_cache` with a bearer token, at most 30 URLs per call, every batch tried; an
empty list makes no call.

**Wiring.** Video is served only when all five values are set and storage is real:

| Setting (env) | Source in `ops/systemd/artifact-service/artifact-service.env.op` |
| --- | --- |
| `ARTIFACT_SERVICE_R2_ACCESS_KEY`, `_R2_SECRET_KEY`, `_R2_ENDPOINT` | `op://DeLoSecrets/yd5qvshbstx2kfn2gualwm2jwa/{access_key_id,secret_access_key,endpoint}` |
| `ARTIFACT_SERVICE_CF_PURGE_TOKEN`, `_CF_ZONE_ID` | the same item, fields `purge_token`, `zone_id` |
| `ARTIFACT_SERVICE_VIDEO_BASE` (default `https://v.delo.sh`) | plain setting, `Settings.video_base` |
| `ARTIFACT_SERVICE_VIDEO_WORK` (default `<state dir>/video-work`) | plain setting, `Settings.video_work_root` |

With none of the five set, or with fake storage, video stays `kind_not_served` and one INFO line says so. A
partial set (R2 without the purge, or the other way round, or R2 with only some values) is the same unwired
state with an ERROR line naming the missing variable; it never exits 2, so page and file keep serving. The
credentials live only in the boto3 client and the purge object, never in `Settings`, logs or errors.
`__main__.build_video_ports` builds the four ports; boto3 must be installed in the unit's python.
A running unit needs a restart to pick the wiring up.

Live proof (real R2, purge, https check and ffmpeg; publishes a 2 s clip twice with two minted tokens and a new
title, expects `url_changed` and one URL, decodes the video from `https://v.delo.sh`, then removes its objects):
`op run --env-file=ops/systemd/artifact-service/artifact-service.env.op -- ~/.local/share/mise/installs/python/3.14.4/bin/python3.14 ops/live/artifact-service-r2-publish-proof.py`
(`--keep` leaves the objects), evidence `ops/live/evidence/artifact-service-3-3/`.

The producer side (story 3.5; default-on since the epic 3 gate, the only path since 5.5): skillex `video.py` (and `publish.py <video>` / `--gallery`) is a thin client that resolves the token read-only, prints the URL, sends one `kind: video|gallery` command with staged refs and waits up to 30 minutes for the terminal reply; live proof `python3 ops/live/artifact-service-video-client-proof.py`, evidence `ops/live/evidence/artifact-service-3-5/`.

## Galleries (story 3.4)

A `kind: gallery` command (2..26 `artifact.items`, each a staged video ref) takes the video path unchanged: same
serving condition, token authority, heavy lane, `done.json` resume, publish order and one-fact commit. What differs
is the build (`VideoEncoder.build_gallery`) and one rule in the publish.

**One token per gallery.** Every output lives under `<token>/`; there is no per-item token, page or fact.

| Key | Content | Cache |
| --- | --- | --- |
| `<name>` | the gallery page (`text/html; charset=utf-8`) | `max-age=60` |
| `gallery.json` | the item manifest (`application/json`) | `max-age=60` |
| `<name>-<L>-<sha10>.mp4` | item `i`'s encoded media, `L` = `a`, `b`, ... in `items` order | immutable |
| `<name>-<L>-<sha10>.jpg` | its poster | immutable |

`sha10` is the first ten hex digits of that file's own sha256 of the re-encoded bytes. A changed item gets a new
key and its old key is pruned after verify and purge. An unchanged item keeps its key (and is not put again) when
its re-encode is byte-identical, which is normally the case; otherwise it is re-put under a new key and the old
one is pruned the same way.

**Per item**, the same steps as a video: probe, `audiogram` (audio-only) or `encode` (`video.encode`, default
`auto`), probe the result (no video stream is refused), poster at the default time. Each item works in
`tmp/<i>/`, progress goes out between items and inside every ffmpeg run, and a deterministic media failure on any
item is `rejected` `media_rejected` with nothing put. Items carry no captions and no burn title (the contract
refuses them).

**`gallery.json`** is canonical JSON (sorted keys, compact, UTF-8, no timestamps):
`{"gallery", "title", "url", "items": [{"letter", "label", "notes", "video", "poster", "video_url", "poster_url",
"sha256", "bytes", "duration", "width", "height", "source_path", "source_sha256"}]}`. `video`/`poster` are bare
filenames, the `*_url` values absolute under the token, `sha256`/`bytes`/`duration`/`width`/`height` describe the
encoded mp4, and `source_path` is the command's item path (never a local path). The published fact has no `items`
field, so this file is the item manifest; its `files` are exactly the outputs (page, `gallery.json`, 2 per item).

**The page** has one card per item (`<article class="card" id="a">`): the uppercase letter, label, notes when
present, a `m:ss · W×H · N MB` line, a `preload="none"` player over the bare relative filenames, a Download link
and a Pick button. Pick copies `Pick B: <label> (<absolute mp4 URL>)` with `navigator.clipboard` (a `textarea` plus
`execCommand` fallback), toasts, marks the card `.picked`, and only one video plays at a time. A gallery is always
`noindex`; `og:image` is item A's poster. Page and manifest bytes are deterministic and every label, note and URL
is HTML-escaped.

**Mutable outputs** are decided by `cache_control == PAGE_CACHE` (the page and `gallery.json`), not by name. They
are put after all media, `gallery.json` before the page; the purge before the https check covers every mutable
URL, page first (for a video that is still exactly the page URL); they are checked with a full-body hash while
media is a HEAD with its length. The prune and the pruned-URL purge are the 3.3 ones, so a replaced item's old
object goes only after verify and purge. Because the token check accepts `gallery.json` and
`<name>(-<letter>)?-<sha10>.(mp4|jpg|vtt)` as this name's own, republishing a name as the other kind prunes the
old kind's objects instead of answering `token_conflict`.

Live proof (real R2, purge, https check, ffmpeg and headless Chromium; publishes a two-item gallery, republishes it
with item B replaced, checks the prune, the page, `gallery.json`, that both mp4s decode and that clicking Pick B
puts B's message on the clipboard, then removes its objects):
`op run --env-file=ops/systemd/artifact-service/artifact-service.env.op -- ~/.local/share/mise/installs/python/3.14.4/bin/python3.14 ops/live/artifact-service-gallery-proof.py`
(`--keep` leaves the objects; needs the `playwright` package and Chromium), evidence
`ops/live/evidence/artifact-service-3-4/`.

## Ports

`Delivery` (one message: payload, `num_delivered`, headers, `ack`/`nak`/`progress`), `Store`
(`put`/`list_keys`/`delete`), `Verifier` (`sha256`), `Bus` (`publish_reply`/`publish_fact`, each with an optional `subject`),
`Policy` (`check` returns a `Refusal` or None; `ContentPolicy` is the service's), `Hubs` (optional; `StoreHubs` rewrites the day and project pages), `Staging` (optional,
`fetch`, and `fetch_to(sha256, dest)` to stream a large blob to a file; `S3Staging` has both), `VideoSink` and
`VideoEncoder` (optional, together: kind video, story 3.2; the `Runner` behind the encoder runs ffprobe, ffmpeg
and `heavy`; `VideoSink` also answers `find_token(name)` and `find_tokens(name)` (every token holding the page), and `put_file` takes the output's sha256), `Purger`
(`purge(urls)`) and `VideoCheck` (`check(url, sha256, size, full)`), both optional and wired with the R2 sink
(story 3.3), and a clock. An adapter plugs into one port; the pipeline never changes.

## Tests

```bash
cd services/artifact-service && python3 -m pytest tests -q -p no:cacheprovider
```

Needs `jsonschema` (the validator) and nothing else: no nats-py, no boto3. Runtime imports live
only under `artifact_service/adapters/` (`nats_bus.py`, `s3_store.py`; boto3 is imported lazily inside `make_client`).
