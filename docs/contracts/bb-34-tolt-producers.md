# BB-34: five-fact producer contract

Status: **accepted and landed Bloodbank source** in `594668f`; the launch
provenance clarification landed with `d264c72`. The original November 7
candidate was independently reviewed. Source acceptance is not proof of live
producer adoption, current installed validator parity, or end-to-end delivery.
BB-91 retains the coordinated low-water mount, installed validator identity,
and genuine event/Candystore/HTTP proof after TOLT-100 adoption. No producer,
board, router, mobile or release changes are authorized by this document.

## Reconciled decision and sources

The exact persisted scout record is
`/home/delorenj/.claude/projects/-home-delorenj-code-tolt/0614d092-5e9a-4ee8-bd33-288e88f18c69/workflows/wf_0f5bd884-cdb.json`.
Read `result.findings` and `result.contract`: status **completed**, timestamp
**2026-11-08T01:08:00.668Z** (November 7 20:08 EST), four agents **done**.
The accompanying `agents/hermes/pm/runtime/workers/BB-34/scout-reconciliation.md`
resolves the prior unavailable-scout blocker. Scout names were proposals, not
existing schemas or approvals. Bloodbank PM selected and accepted five facts:

| Type | Subject | Schema |
| --- | --- | --- |
| `bloodbank.game.implementation.started` | `bloodbank.evt.game.implementation.started` | `schemas/bloodbank/game/implementation.started.json` |
| `bloodbank.game.pack.released` | `bloodbank.evt.game.pack.released` | `schemas/bloodbank/game/pack.released.json` |
| `bloodbank.game.concept_pool.breached` | `bloodbank.evt.game.concept_pool.breached` | `schemas/bloodbank/game/concept_pool.breached.json` |
| `bloodbank.game.item.created` | `bloodbank.evt.game.item.created` | `schemas/bloodbank/game/item.created.json` |
| `bloodbank.project.app_launch.recorded` | `bloodbank.evt.project.app_launch.recorded` | `schemas/bloodbank/project/app_launch.recorded.json` |

Five fact/entity addresses avoid discriminator-dependent consumer semantics.
This unblocks TOLT production, dogfoods Bloodbank and reuses small authoritative
source transitions rather than building a new orchestration platform. The
previous delivery-observation schema/union is abandoned. Local `concept_pool`
naming is retained; no established bus schema duplicates the existing local
Forge low-water fact. Deployment completion remains artifact installation or
publication, not app launch. Producer adoption and live delivery must be
established separately for each owner.

Source paths below are relative to Forge
`/home/delorenj/code/tolt/lost-things-forge` or TOLT
`/home/delorenj/code/tolt/tower-of-lost-things`. Those repos remain read-only.
The previous slice verified primary/sole-worker `job.py` and `concept_alerts.py`
byte parity; this invocation uses completed scout findings and narrow source
reads, not another discovery/worker dispatch.

| Owner / child | Actual adoption seam, not a claim it is implemented |
| --- | --- |
| Forge / TOLT-100 implementation | `skills/ltf-make-game/scripts/job.py` `cmd_phase`: first durable build phase `running` after preparation/live-tree/upstream certification. Existing `claim.id` from `_reserve_from_pool` is canonical across retries. Reservation/init/PM dispatch/revision is not commencement. A persisted transition does not prove code was written before a crash. |
| Forge / TOLT-100 low stock | `skills/ltf-make-game/scripts/concept_alerts.py` `record` and `observe`, called by `job.py` intake. Extend the existing `ltf.concept-low-water/1` episode/outbox; no second count trigger. `concepts.py` pool is the complete production-authorized, unclaimed novel collection; held/incomplete results are excluded or unknown. |
| TOLT / TOLT-98 pack | `tools/register.mjs` publish; `tools/catalog.mjs` immutable PCK/catalog swap; `tools/content.mjs` version-list refresh; `tools/player.mjs` player publication; `ops/site/hub/play.js` exact-version loading. Add post-publication readback only after all required artifacts are actually playable. Forge `job.py` publication-check is corroboration, not upload/registry-only readiness. |
| TOLT / TOLT-101 item | TOLT `tools/register.mjs` ready-vs-draft batch and verified content-main push; Forge `foundry/cron/items-daily.sh`; TOLT `tools/items.mjs`/`tools/forge/item.mjs` candidate registration. TOLT-101 is game-owned. Emit only ready item + required art landed on remote content main. `plan.made`, draft/art attempt, candidate registration, vetting and live publication are distinct. |
| TOLT / TOLT-99 startup | `game/core/app.gd` actual `_ready()`/APP_START. Native bridge must supply actual iOS bundle values. `game/core/diag.gd` diagnostics are local only; `tools/build-stamp.mjs` Linux Android-derived code is NOT final native iOS identity. `tools/testflight.mjs` Mac build selection and `tools/ios.mjs` final archive can differ. |

## Payload contract (all schemas revision 1)

The five JSON Schemas are precise, closed at each payload-object level. All
inherit the canonical CloudEvents base. Required envelope fields include exact
four-token `type`, five-token `subject`, `domain`, `kind=event`, UUID `id`,
actual producer `source`/`producer`/`service`/`actor`, `ordering_key`, JSON
content type, matching `.v1` and `/versions/1` handles, `correlationid`, explicit
nullable `causationid`, original `time` and `data`. No command delivery fields
are invented. Provider/CLI/model identity belongs in `actor`, never the address.

Game data shared across only the four game facts:
`schema_version:1`, `project_slug:string slug`, `observed_at:UTC RFC3339`,
`summary:string[1..200]`, `correlation_id:UUID`, `cause_event_id:UUID|null`,
`provenance:{basis,record_ref,source_commit}`. `record_ref` is a logical
`urn:` or `repo://` URI, never an absolute file path; `source_commit` is
40/64 lowercase hex or null for runtime observations. Game lineage twins must
match the envelope; roots are null, and self-causation is forbidden. Reuse an
actual causal chain when one exists; a Plane ticket or local claim is not a
bus parent. Persist one root correlation before attempts if no upstream exists.

| Family | Required specific fields and meaning |
| --- | --- |
| implementation | `implementation_id:UUID` = existing claim ID; `job_id:string[1..160]`; `concept_id:UUID`; `milestone=build_started`; `game_kind=new_game`; provenance basis `forge_build_phase_running`. Once per canonical implementation, not retry attempt. |
| low water | `pool_id:slug` (local candidate `curated-plane-novel`); existing `episode_id:canonical UUID4`; `episode_schema=ltf.concept-low-water/1`; `eligible_count:integer[0..5]`; `threshold=5`; `complete=true`; basis `forge_low_water_episode`. Original episode count/created time are frozen. |
| item | `item_id:slug`; `item_name:string[1..160]`; `content_status=ready`; `item_sha256` and `art_sha256`: exact committed record/art bytes; nullable `request_id` matching `req-<digits>`; `registry_status=not_observed/candidate/approved/rejected/live`; basis `forge_item_landed`, non-null content authority commit. `not_observed` is honest; ready never implies approved/live. |
| pack | `title:string[1..160]`; `pack:{id:slug,version:integer>=1,sha256:lowercase64}` (tested PCK bytes); `source_ticket:UUID|null`; `source_job:string[1..160]|null`; `changelog:string[1..4000]`; `release_kind:initial/update` (owner's actual initial-vs-revised content classification, not catalog/readback revision); `catalog_revision:string[1..160]`; `game_commit:40/64 hex`; non-null content `provenance.source_commit`; basis `tolt_pack_readback`. |

Pack also requires `playable_url`: verified HTTPS exact `/play/<id>?v=<version>`
without credentials, fragment or fallback version. Query parsing retains blank
values and is strict: extra keys (even blank), malformed fields, empty or
duplicate v values are rejected. The raw query must be literal `v=<integer>`;
percent-encoded key/value aliases and any `#` delimiter (even empty) are rejected.
A 200 page is NOT proof:
`play.js` can silently fall back. `verification` requires true
`catalog_verified`, `exact_version_verified`, `artifact_verified`,
`player_assets_verified`, `load_verified`. `channels` is 1–3 unique entries
`{channel:web/private_app/testflight,verified:true,evidence_ref,native_build}`;
verified web playback is required by this publication contract. Native channel
entries require `{bundle_id,app_version,build_number}`; web uses null.
Advertise only actually verified surfaces. Store/TestFlight uses `bundled_only`
(`tools/ios-pack-refresh.mjs`, `game/core/catalog.gd`); a newly published web
pack does NOT appear in an already-installed TestFlight build.

### App launch has independent project data, no game payload requirements

Required data: `schema_version:1`, `project:{slug}`, original UTC `observed_at`,
`summary`, `installation_id:canonical UUID4`,
`installation_id_origin=persisted_csprng_uuid4`,
`native_build:{bundle_id,app_version,build_number}`,
`native_identity_source=ios_bundle`, `final_native_identity_verified=true`,
`bundle_manifest_sha256:lowercase64`, `installation_verified=true`,
`bundle_verified=true`, `native_boot_verified=true`,
`provenance:{basis:tolt_native_first_startup,record_ref}`.
App launch uses envelope lineage only, with canonical correlation/cause UUIDs,
explicit null root cause and self-cause rejection. It does not depend on shared
game data, a pack ID, game job, `project_slug` or payload lineage twins.

`native_build.app_version` is actual **CFBundleShortVersionString**;
`build_number` is actual **final CFBundleVersion** read from the installed iOS
bundle, not a Linux/Android `Diag.build_info().code` or intended release value.
Both are dotted-numeric strings; bundle ID is the installed native identifier.
Native app version and pack integer version are unrelated axes.

`channel=testflight/app_store/private_app/unknown` and
`testflight_eligible:boolean` are explicit. TestFlight requires eligible=true
and `channel_evidence:{basis:verified_testflight_runtime,evidence_ref:<logical>}`.
Unknown or other channels require eligible=false. Evidence basis is closed by
channel: testflight permits only `verified_testflight_runtime`; app_store and
private_app permit only `verified_other_distribution`; unknown permits only
`unverified` or `sandbox_receipt_only`. The shared `native_build` definition is
reused by launch and native pack channels for the same dotted-numeric native
app-version shape; no game payload fields are inherited by app launch. `unverified` or
`sandbox_receipt_only` evidence is not sufficient for TestFlight; sandbox can
also mean other distribution. Unknown stays unknown, not silently upgraded.
Source owner must verify actual runtime provenance; schema-valid assertions
alone are not authenticity proof. No actual-device TestFlight evidence is
claimed here. Only eligible TestFlight observations qualify for the intended
TestFlight notification; unknown observations must never be formatted as such.

Generate a cryptographically random installation UUID once, persist separately
from gameplay saves, and retain it through updates. Uninstall normally resets
it and can count again; backup/restore or copied app data may preserve/clone it.
This is per installation/build, not per human or physical device forever.

### TOLT-99 launch provenance clarification (November 8, 2026)

**Accepted source clarification, not producer activation or device proof.**
The four required `true` flags name successful checks at their stated source
boundary; they do not promise independent backend authentication of an earlier
offline execution. The existing fact is a first native startup **reported by
its source**, not a remote-attestation certificate. No type, subject, field,
constant, schema revision, UUID derivation or TestFlight rule changes here.
The runtime validator checks structural consistency, not truth of observations.

The applicable trust model is **reviewed-source, client-observed telemetry**:
the TOLT owner trusts its reviewed non-debug iOS startup/identity implementation
to report its local checks honestly. Anonymous HTTPS input is NOT authenticated
as that implementation. A forged POST can be indistinguishable from an honest
one; schema/privacy/rate checks and release matching do not remove this limit.
Do not use these facts for security, billing, unique-device/person counts or
proof an individual historical execution/persistence occurred. If a consumer
requires independently authenticated runtime facts, this clarification cannot
satisfy it: request a distinct approved fact under naming §3.1, not an in-place
reinterpretation, `false` branch or invented address.

**Source-local verification is not “server verified because the client said
true.”** No client verification booleans or canonical envelopes are accepted by
the narrow observation endpoint. The reviewed capture path must actually
perform the checks below; the server retains their source-policy basis and
explicitly labels the runtime portion client-observed. The server independently
performs only the comparisons it can perform. Publishing an envelope is
conditional on this honest-source assumption, not evidence that the assumption
was established for that POST.

| Exact flag | Positive check, verifier and evidence | Limit / withholding condition |
| --- | --- | --- |
| `installation_verified` | **Client:** generate UUID4 with CSPRNG only when no identity exists; persist separately from saves; read back the pending and final committed file (or read valid existing identity); fail closed on corrupt/missing persistence. **Server:** check canonical UUID4 and immutable installation/build uniqueness; retain reference to the reviewed identity implementation and original observation digest. | Persistence was checked locally. The server cannot prove a remote file, CSPRNG origin, hardware identity or non-cloning from UUID syntax/POST/release hash. A failed local readback must not produce a sendable observation. Uninstall/restore/copy limitations above remain. |
| `native_boot_verified` | **Client:** call capture synchronously at actual `app._ready()`/APP_START in a non-debug iOS shell, before deferred transport; require the native bridge to load and return valid runtime metadata. **Server:** bind admission policy to the reviewed capture/bridge implementation shipped by the matched release, not to an arbitrary client's requested flags. | This occurrence and original time remain client-observed; no server-side authentication of past offline `_ready` is claimed. Upload, installation command, pack load, a valid manifest or a release receipt is not startup evidence. Missing/debug/failed native capture is local-only. |
| `bundle_verified` | **Client:** read/hash the running main bundle's exact installed `Info.plist` bytes. **Server:** match that reported SHA256 AND full native tuple to a trusted release-owner record of the same final artifact/byte definition; retain both observation and release-record digests. | Not a hash of the entire IPA/PCK, code-signature validation or proof the POST came from that bundle. Hash shape alone is insufficient. Missing or mismatched final-artifact evidence withholds canonical publication. |
| `final_native_identity_verified` | **Client:** obtain actual `CFBundleIdentifier`, `CFBundleShortVersionString` and final `CFBundleVersion` from `NSBundle.mainBundle`. **Server:** compare all three exact strings to release-owned final-build evidence after Mac build reselection, bound to the same manifest hash and reviewed source policy. | Not Linux/Android diagnostics, an intended version, upload success or an archive name. Matching a claimed tuple proves the comparison, not authenticity of the remote installation. Missing/ambiguous/mismatched final-build evidence withholds canonical publication. |

Concrete inspected source at game HEAD
`a6da78f0379b4fc4f87ba2ac2a01a3d1cd36b976`:
`game/core/app.gd::_ready`, `native_launch.gd::{capture_startup,native_metadata}`,
`native_installation.gd::{open,_commit,_read}`, and
`native/launch/metadata.mm::tolt_native_metadata`.
The local UUID file uses flush/rename/readback and recoverable pending state;
this is not proven iOS power-loss persistence or directory fsync.
The seven-field observation currently contains no runtime attestation material.
`ops/feedback/launch-{server,contract,ledger}.mjs` implements manual
exact-observation admission today; this proposal does not claim it is automatic.

#### Automatic constrained admission: game-owner obligations

1. Keep the existing narrow HTTPS route and exact canonical observation
   allowlist, 4096-byte input cap, real UTC calendar validation, body/time/rate
   limits and privacy exclusions. No caller-selected producer, project, envelope,
   verification flags, policy, evidence URI or channel verdict. The server owns
   those choices. UUID syntax/record lookup is not proof of source authenticity.
2. Use a **release/source policy**, not a per-observation approval map. Its
   trusted evidence identifies the reviewed capture, persistence, bridge and
   normalizer source versions and their positive/negative guard tests. Apply
   the same policy automatically to new installations/build observations; an
   observation digest binds immutable bytes, never asks a human to approve them.
   Policy/evidence refresh is release-owned and recoverable without restarting
   for each unseen observation.
3. Select trusted final-build records by exact bundle ID + marketing version +
   final build + exact installed-manifest SHA256. Records come from release-owner
   output in an owner-controlled store, not paths/URLs/booleans supplied in POST.
   Keep the referenced release record and its digest immutable. `tools/ios.mjs`
   `archive_output` seals the actual archive tuple/plist after Mac reselection;
   its `ios-receipt.json` initially says not-installed/not-observed. An archive
   seal alone does not establish delivered/installed byte equality. If later
   packaging/distribution changes `Info.plist`, do not normalize away a mismatch:
   the release owner must provide corresponding final-artifact evidence, with
   the same raw-byte definition. No registry-sync prerequisite is introduced.
4. For a well-formed new observation, atomically retain original bytes/digest,
   first receipt, semantic identity and a recoverable **projection intent**.
   Missing source/release evidence => `observed-only/pending-evidence`;
   contradictory tuple/hash => `observed-only/held-evidence-mismatch`. These are
   private ingress dispositions, NOT new bus types/fields or a v1 envelope with
   false/made-up flags. Durable observed-only acceptance may return the existing
   receipt shape after the server assumes recovery responsibility; `event_id`
   then reserves semantic identity, not a claim a canonical event was published.
   Identical retries return the first receipt; different bytes for the same
   installation/build identity conflict. Disabled intake still fails closed.
5. Automatically re-evaluate retained projection intents on bounded existing
   startup/intake/drain or release-evidence refresh invocations, INCLUDING
   previously received observations. No per-launch human approval/restart and
   no new clock. Source-policy absence or evidence mismatch never becomes
   verified merely through time, retries or operator inactivity. Game-owned
   per-record fairness must keep one held observation from starving others.
6. Only after the stated source checks are accepted under this trust model AND
   exact trusted final-build comparison succeeds may the normalizer construct
   the first canonical v1 envelope. Its summary must say client-observed
   startup/release match, not authenticated/attested execution. Set
   `provenance.record_ref` to the server's durable evidence record, e.g.
   `urn:tolt:native-launch:receipt:<event_id>`. That record retains original
   observation SHA/time; source-policy version and reviewed-source references;
   each flag's verifier/check/result and client-observed versus server-compared
   scope; trusted final-release reference/digest; and independent distribution
   decision. No new payload fields are needed.
7. Freeze that first envelope, source/actor, evidence reference, correlation,
   ID, ordering and original observation time; never restamp at receipt or
   reconstruct it using newer release/channel evidence. Persist envelope/outbox
   with the qualifying transition or recover from the retained projection
   intent before claiming emitted. Await JetStream PubAck/exact readback with
   `Nats-Msg-Id=id`; source receipt, broker receipt, HTTP and device proof stay
   distinct. A later channel discovery cannot mutate/remint this launch.

**Distribution is separate.** The server selects `testflight` only from
owner-controlled evidence that actually establishes TestFlight **runtime
distribution**, with a logical evidence reference, bound to the reported
installation + exact native tuple + manifest and applicable to the original
observation. A record labelled `verified_testflight_runtime` without underlying
runtime evidence is insufficient. Client hints, sandbox receipt filename,
store/bundled-only build settings, ASC upload/availability and final-release
matching alone are never such evidence. The current seven-field POST supplies
no independently verifiable distribution proof; with no separately qualifying
server-owned runtime evidence, output **unknown / eligible=false**, with basis
`sandbox_receipt_only` for that limited hint, otherwise `unverified`, and null
evidence reference. Unknown telemetry can qualify once startup provenance and
final-build requirements above are met; it does not need a TestFlight decision.
App Store/private selection similarly requires its own qualified distribution
evidence and remains ineligible. This adds no per-launch operator or phone gate;
actual installed/native/TestFlight proof remains a separate future acceptance.

## Exact stable identities and known synthetic vectors

Keep namespace `uuid5(uuid.NAMESPACE_URL, "https://33god.dev/bloodbank/game")`
= `d8d05b87-993a-5550-9d73-a647951c7fac`, also for the independent project
launch fact (namespace reuse does not impose game fields).
Encode the following ordered arrays using Python-equivalent
`json.dumps(parts,ensure_ascii=True,separators=(",",":"))`; UUID5-hash that
string in this namespace. UUID spellings are lowercase canonical with hyphens;
pack version is a JSON integer. No timestamps, attempts, display labels,
notification topics, catalog revisions or channels enter the ID.

| Fact | Array | Ordering |
| --- | --- | --- |
| implementation | `[type,project_slug,implementation_id]` | `game:<project>:implementation:<implementation_id>` |
| pack | `[type,project_slug,pack.id,pack.version,pack.sha256]` | `game:<project>:pack:<pack.id>` |
| low water | `[type,project_slug,pool_id,episode_id]` | `game:<project>:concept_pool:<pool_id>` |
| item | `[type,project_slug,item_id]` | `game:<project>:item:<item_id>` |
| app launch | `[type,project.slug,installation_id,native_build.bundle_id,native_build.app_version,native_build.build_number]` | `project:<slug>:installation:<installation_id>` |

The exact synthetic input envelopes are
`services/agent-hooks/tests/tolt_contract_fixtures.py`; frozen expected vectors:

| Fixture | Expected UUID5 |
| --- | --- |
| implementation | `47eb32b3-f0d2-516d-a7f9-b77d32a7c681` |
| ready pack | `aee4ab32-7326-578d-8b2b-b73e77d2bd2f` |
| low water | `14b91329-a325-5640-bcb7-6dc398f12e8c` |
| item | `47ee22cb-0503-5f7a-adde-0f629c8bb307` |
| app launch | `38ef5256-6902-5bfb-baa1-6762ec34656b` |

One immutable pack/version/hash creates one release fact across repeated
readbacks, channels, unrelated catalog revisions and rollbacks. Freeze the
first verified channel set and envelope; later channel additions do not create
another release or overwrite it. If separately notifying channel availability
is wanted, that needs a future distinct fact, not mutable re-release bytes.
Pack IDs/versions must not be recycled for changed bytes; such a source conflict
must be held visibly even though different hashes mathematically yield IDs.
Same item ID never remints because of art/name/status/content-commit changes.

## Source durability and ntfy cutover obligations

Production/gameplay stays fail-open while retaining pending facts. Atomically
persist the source transition plus immutable envelope/outbox intent, or retain
recoverable durable intent reconciled from authoritative state before marking
emitted. Local persistence failure must be visible, not swallowed as success.
Network I/O is outside source locks. Original observation time and original
immutable envelope `time` remain separate from broker/Candystore receipt time;
offline delivery does not rewrite either. Replays use identical saved bytes/ID.

Adapt existing `services/artifact-sidecar/sidecar.py` SQLite outbox and
`main.py` awaited JetStream publish precedent, not its artifact registry coupling.
Send `Nats-Msg-Id=id`; advance only after matching BLOODBANK_EVENTS PubAck/sequence
or verified durable stream readback. Raw core PUB/PONG is not durability proof.
Retain failed/pending/exhausted rows, use bounded backoff (precedent 20 attempts)
and explicit retry of exhausted state. No new clock. Durable uniqueness ledgers
must outlive JetStream's finite duplicate window. Same ID/different envelope is
a surfaced conflict; Candystore ON CONFLICT alone does not diagnose it.

Reuse Forge's existing `ltf.concept-low-water/1` episode: complete <=5 including
initial zero creates UUID4 once; complete >5 rearms; unknown neither means zero
nor rearms. Never add another threshold worker. Extend the existing episode
identity and frozen count/time to a bus outbox. Keep its ntfy
pending/sending/uncertain/delivered state intact. Direct infra-to-Bloodbank
cutover MUST prohibit dual pushes and retroactive notifications of already
delivered/uncertain episodes. Unknown send outcomes are reconcile-only, never
automatically resent. An active low episode is not a fresh alert at migration.

TOLT-99 must persist the native first-start fact before async delivery, survive
process death/offline/update, and use a narrow durable server ingress/outbox
with the same uniqueness scope. Remove client pending only after durable server
acceptance; acknowledge duplicates successfully. No generic envelope endpoint,
app broker credentials, embedded shared secrets or claimed ingress adoption.

**Topic decision:** Bloodbank PM selected dedicated `https://ntfy.delo.sh/tolt`.
Monitoring-pm's MONI-1 handoff reported acceptance, configuration and a labeled
wiring HTTP 200 with message readback; it did not establish iOS subscription,
wake or phone presentation. Runtime routing remains configurable. Normal
priority **3**, low-stock **4**. One family disposition/semantic-ID-and-destination
ledger; suppress domain-entity/domain mirrors. Do not reuse deploys or deployment
semantics for wake eligibility. HTTP acceptance, Candystore durability and actual
iOS presentation are three separate proofs. Ordinary routing was installed and
enabled; low-water ownership activation and genuine seam proof remain separate.

## Reproducible source-only verification and handoff

The following verification notes record the original source-only handoff;
they are historical and do not describe the current worktree or deployment.
Use saved complete envelopes, NOT `bb emit` (which generates a new UUID4):

```sh
python3 services/agent-hooks/tests/test_tolt_contract.py
python3 cli/bb.py verify-envelope --file saved-envelope.json
mise run smoketest:schemas
python3 cli/bb.py contract --json
git diff --check
```

`verify-envelope` checks the stdlib contract on full input; the focused suite
also calls `validate_envelope` for full JSON Schema validation. No intentionally
red CLI acceptance test remains. Fixture outbox tests exercise the existing
local adapter using fake failure/ack callbacks; this is not live broker proof.
No broad ASM/production-Redis suite is run.

The ignored worktree Plane marker was copied from primary only after primary
marker, primary/worktree `.project.json` and `role.yaml` all matched canonical
board `10d06f8d-c110-4ce5-beaa-0914534b090a`. The existing plane-binding test reads
that marker directly; `.scripts/80-registry.sh` also cats it, and
`.scripts/42-ticket-provider.sh` mirrors the canonical board into it. No source
fallback was changed to hide failure. This runtime marker stays ignored.

Exact outputs, command/exits, complete diff including untracked source, source
hashes and manifest are in the authorized BB-34 spool `reconcile-evidence/`.
The bounded `reconcile-report.md` names the fingerprint for independent SPEC
then QUALITY. No self-approval, commit/push/main/PR or production work occurred.
Remaining risk/acceptance belongs to source owners: real source-transaction
crash recovery and conflict holds, authenticated/truthful native/channel
provenance, device persistence, one-notification cutover, MONI1 topic/wake
acceptance, installed identities and actual PubAck/Candystore/ntfy/device proof.
Local schemas are authority; no invented registry-sync prerequisite.
