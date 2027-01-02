# ASM projection and subscriptions (BB-66 candidate)

`core.asm.read_projection(conn, scope, prefix='', config=None, now_ms=None)` reads the atomic arbiter. It returns `None` for an unknown scope, `{status: 'expired'}` while an inactivity marker remains, `{status: 'unresolved'}` for a legacy row, or a resolved projection. The marker has a finite TTL; thereafter an expired scope is indistinguishable from absent. `employee` and `parent_scope` may be null (unknown), never guessed. Parent scope is not an employee or reporting relation. Session and scope are distinct; no pane is required.

## Declarations

`schemas/asm-state-config.v1.json` and `validate_projection_config` define accepted config. `configure_projection(conn, scope, config, prefix='')` validates and atomically installs it on an existing scope; configuration survives live-row expiry. Derived named rules select `primary` (`working` or `session`) and optional `min_work_ms` and `min_projects`; independent booleans do not overwrite primary frames or legacy state. Defaults are busy, idle and burnout (working for 7,200,000 ms across three distinct projects). New rules require no arbiter change.

Subscription declarations have a nonempty unique project-slug array and positive threshold. Projects form a union. A completion counts only with a pinned event ID, known project and native tool ID matching an open frame. The lane/tool pair is its unique identity within a scope, session and configuration generation. Each rule records one threshold crossing in `asm:subscription:<scope>` and exposes count/fired in the live read. The stream is an observable, not BB-51 bus publication. After firing neither count nor completion set grows. Replayed pinned events do not refire, including after live expiry. Changing a declaration starts a new counter generation; an identical declaration preserves it. Native session change selects separate accounting; turn boundaries do not reset counters.

## Session fences and retention

For identified sessions a Redis set fences pinned event IDs independently of the live row; session accounting and config also survive live expiry. The fence and projection-aware transition streams have no TTL, and streams retain their existing MAXLEN limit. This prevents TTL deletion on expiry/gone/sweep; it is not an unbounded archival history and Redis persistence depends on deployment configuration. Existing history owner data is not modified. Legacy callers retain TTL behavior. No second transition publisher is added.

A session accepts at most 100,000 pinned event IDs; once the ceiling is reached new identified events are refused, not folded without deduplication. `read_projection` exposes `accounting: refused_identity_limit` while a live row exists, and a supplied record logger receives the refusal. Existing IDs are never evicted to admit new ones. No automatic deletion/rollover of fences is provided: persistent per-session keys, configurations and streams require a separately authorized history retention policy and monitoring before production. The cap is per session, not a global memory bound. Identity-less hooks cannot obtain replay protection; callers should provide a native session and hub-pinned event ID. Reusing native session IDs after terminal exit is rejected; a new native session ID is required.

## Accounting, attribution and lifetime

Each lane has a session frame and nested identified tool frames. Matching completion unwinds the appropriate frame. A conversation prompt marks the lane busy even without tool frames; turn completion clears the prompt and main tool frames, not the session. A child identifier addresses a separate lane. Work time is the union of active prompt or tool work across lanes within one scope/session, not the sum of parallel tasks. Projects observed during work contribute to burnout; no cross-scope aggregation occurs.

Publisher observation uses the existing `verified_workspace_project` resolver with cached registry and native payload workspace evidence, never the publisher cwd or a basename. Unavailable/ambiguous evidence is unknown. Pinned event replay is fenced before applying newly resolved attribution. Direct callers may supply verified project, employee and parent_scope facts.

`inactivity_ms` defaults to 86,400,000. Real hooks update activity and a revision; discovery, ack and stale do not. The sweeper compares the timestamp and revision atomically when removing an unobserved inactive row, so a racing hook, including in the same millisecond, prevents stale reap. Separately discovered live processes protect rows using existing discovery; this does not assert an atomic guarantee about /proc observations. The live index is not globally trimmed by one TTL; the sweeper removes stale pointers after checking individual rows. A safety TTL on each live hash is not proof of session exit.

## Verification and delivery

Disposable loopback Redis tests cover the arbiter, expiry, replay, threshold, headless discovered process, and a `publisher.run` Hermes payload with Telegram origin. No live Redis, deployment, clock change, or durable transition publisher was used. Independent SPEC then QUALITY reviews of the exact candidate remain required. Pillars: `belsky-doctrine`, `framework-agnostic`, `reversible-beats-cautious`; Momo 2/3 reuse platform and pluggable seams.
