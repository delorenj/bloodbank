# BB-113 independent source reviews

Reviewed source: `a488832164225afc233e2fbbffd9ab7a7a46ef96`. Both results are source/private-fixture scope, not deployed acceptance.

## SPEC — PASS (final exact-SHA narrow re-review)

The reviewer found no newly identified blocking regression versus `53926b704d0340f2955af09cac15b89575636bd3`. Cap, shared flusher cooldown, overflow metric, shutdown retry and new test were reviewed. Independent duplicate-coalescing tests passed 3/3. A default-cap `Server.dispatch` probe with stubbed owner and journal verified 512 retained distinct IDs, one dropped increment and continued coalescing for an admitted ID. Prior real-socket claim-race and duplicate-budget probes both passed; the latter returned in 0.101s for a 0.1s budget, and verified workspace attribution survived the claim race.

Earlier SPEC evidence covered supported synthetic native shapes, missing/conflicting/unregistered/offline evidence, real linked worktree, three-state migration and pending-outbox bytes, plus a separate disposable PostgreSQL Candystore consumer test. These are not installed-client or live-integration proofs. The state-2 cancellation/accounting limitation remains: a duplicate increment may be lost before a delayed overload claim commits. Overflow counts are deliberately dropped and reported, not a durable completeness guarantee. Existing fail-open unjournaled execution has crash/cache-eviction limitations.

## QUALITY — PASS (narrow exact-SHA correction)

The reviewer found no actionable blocker in the delta from `53926b704d0340f2955af09cac15b89575636bd3`. Distinct pending aggregates are capped at 512; existing IDs coalesce, overflow is counted and warned, and failure stops the single flusher until its reconcile-interval cooldown. Counts remain best-effort and in memory until committed.

Independent real AF_UNIX probe using a test cap of 10 and an injected accounting fault returned all requests while retaining 10 aggregates, reporting 20 dropped over three waves, and making one attempt during cooldown; after recovery the ten retained counts were in SQLite. Independent coalescing suite: 3 passed. Independent `mise run hub:test`: 49 passed, 2 subtests. No installed clients, production registry/consumer, deployment, crash/power-loss, sustained production-cap stress or host-wide resource exhaustion was tested.

## Final integration gates

On merge `a1a3f3add649a10a99a6e19181d4b53f4740898f`, preserving the exact reviewed source: `mise run hub:test` exited 0 (49 passed, 2 subtests); seven focused suites exited 0 (130 passed); unmodified `mise run smoketest:schemas` exited 0 (263 schemas, 250 consistency checks, 76 bindings). Runs used an isolated Python virtual environment and private fixtures.
