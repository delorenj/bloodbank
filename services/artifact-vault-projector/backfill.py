"""Explicit, bounded, rate-limited, idempotent backfill of recorded published facts.

`Backfill` takes the recorded facts (see fact_history.py: verbatim envelopes,
newest per artifact_id) and pushes each missing one through the sink's OWN
`Projector.handle()` path, so validation, mapping, holds, the fetch + sha
check, no-clobber `-<sha8>` and pointer notes are exactly the live behavior.
Nothing is re-published; the sink runtime never reads the history, only this
operator command does.

plan()  the dry run: counts only, writes nothing (no vault file, no state row,
        no fetch). It decides with `prepare_published(record_holds=False)`, the
        same code the real run uses.
run()   plan, then process candidates oldest first within the per-run caps
        (planned vault files and bytes) and the rate limit.

Idempotent: a fact already projected, or carrying an unresolved hold, is not a
candidate (holds belong to the --resolve / --hold-retry workflow), so a second
run after completion processes 0 facts and writes nothing.

`Budget` is the one per-run vault-write budget (planned files, planned bytes,
files per second). The backfill spends it, and so does every path that
re-projects held facts (`--hold-resolve-map`, `--resolve --apply`,
`--hold-retry`, the live resolver): a released hold backlog reaches the
Syncthing-synced vault at the same pace as history, never in one burst.
"""
from __future__ import annotations

import logging
import time
from typing import Any, Callable

import fact_history

log = logging.getLogger("artifact-vault-projector")

DEFAULT_MAX_FILES = 500
DEFAULT_MAX_BYTES = 256 * 1024 * 1024
DEFAULT_RATE = 10.0  # planned vault files per second


def plan_cost(plan: Any) -> tuple[int, int]:
    """Planned vault (files, bytes) of a published plan: a fetchable fact is its files plus
    one note; a pointer-only fact is one note and no bytes; no plan (it holds) is nothing."""
    if plan is None:
        return 0, 0
    if plan.files:
        return len(plan.files) + 1, sum(f.bytes for f in plan.files)
    return 1, 0


class Budget:
    """One run's vault-write budget: at most max_files planned files and max_bytes planned bytes,
    paced at `rate` planned files per second from the start of the run. The first planned item of
    a run always goes (progress is guaranteed); an item with no planned files costs nothing.
    `stopped_by` names the cap that stopped the run (`max-files` | `max-bytes`), else None."""

    def __init__(
        self,
        max_files: int = DEFAULT_MAX_FILES,
        max_bytes: int = DEFAULT_MAX_BYTES,
        rate: float = DEFAULT_RATE,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self.max_files = max_files
        self.max_bytes = max_bytes
        self.rate = rate
        self.clock = clock
        self.sleep = sleep
        self.start = clock()
        self.files = 0
        self.bytes = 0
        self.stopped_by: str | None = None

    def admit(self, files: int, size: int) -> bool:
        if not files or not self.files:
            return True
        if self.files + files > self.max_files:
            self.stopped_by = "max-files"
            return False
        if self.bytes + size > self.max_bytes:
            self.stopped_by = "max-bytes"
            return False
        return True

    def delay(self, files: int) -> float:
        """Seconds to wait before an item with `files` planned files may go."""
        if not files or not self.files or not self.rate > 0:
            return 0.0
        return max(0.0, self.start + self.files / self.rate - self.clock())

    def pace(self, files: int) -> None:
        wait = self.delay(files)
        if wait > 0:
            self.sleep(wait)

    def charge(self, files: int, size: int) -> None:
        self.files += files
        self.bytes += size

    def report(self) -> dict[str, Any]:
        return {"files": self.files, "bytes": self.bytes, "stopped_by": self.stopped_by}


class Backfill:
    def __init__(
        self,
        projector: Any,
        facts: list[dict[str, Any]],
        *,
        max_files: int = DEFAULT_MAX_FILES,
        max_bytes: int = DEFAULT_MAX_BYTES,
        rate: float = DEFAULT_RATE,
        unreadable: int = 0,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self.projector = projector
        self.max_files = max_files
        self.max_bytes = max_bytes
        self.rate = rate
        self.unreadable = unreadable
        self.clock = clock
        self.sleep = sleep
        published = [e for e in facts if e.get("type") == fact_history.PUBLISHED_TYPE]
        self.foreign = len(facts) - len(published)
        self.newest, self.superseded = fact_history.newest_per_artifact(published)
        self.duplicate_ids = len(published) - len(self.newest) - len(self.superseded)

    # ── planning ───────────────────────────────────────────────────────────

    def _classify(self, envelope: dict[str, Any], held_ids: set[str]):
        """(status, result, plan): status is `projected` or `held` (settled, not a candidate)
        or `candidate`; a candidate carries the prepare result/plan of its dry run."""
        event_id = str(envelope.get("id"))
        if self.projector.state.seen(event_id):
            return "projected", None, None
        if event_id in held_ids:
            return "held", None, None
        result, plan = self.projector.prepare_published(envelope, record_holds=False)
        return "candidate", result, plan

    _cost = staticmethod(plan_cost)

    def plan(self) -> dict[str, Any]:
        """The dry-run report. Writes nothing."""
        held_ids = self.projector.state.held_event_ids()
        report: dict[str, Any] = {
            "facts": len(self.newest) + len(self.superseded) + self.duplicate_ids,
            "unreadable": self.unreadable,
            "foreign_type": self.foreign,
            "duplicate_ids": self.duplicate_ids,
            "superseded": len(self.superseded),
            "already_projected": 0,
            "held": 0,
            "to_project": {"fetch": 0, "pointer": 0, "files": 0, "bytes": 0},
            "would_hold": {},
            "would_deadletter": {},
            "would_error": 0,
        }
        for env in self.newest:
            status, result, plan = self._classify(env, held_ids)
            if status == "projected":
                report["already_projected"] += 1
            elif status == "held":
                report["held"] += 1
            elif plan is not None:
                files, size = self._cost(plan)
                key = "fetch" if plan.files else "pointer"
                report["to_project"][key] += 1
                report["to_project"]["files"] += files
                report["to_project"]["bytes"] += size
            elif result["kind"] == "held":
                kind = str(result.get("hold_kind"))
                report["would_hold"][kind] = report["would_hold"].get(kind, 0) + 1
            elif result["kind"] == "deadletter":
                kind = str(result.get("hold_kind"))
                report["would_deadletter"][kind] = report["would_deadletter"].get(kind, 0) + 1
            elif result["kind"] == "duplicate":
                report["already_projected"] += 1
            else:
                report["would_error"] += 1
        return report

    # ── the run ────────────────────────────────────────────────────────────

    def run(self, announce: Callable[[dict[str, Any]], None] | None = None) -> dict[str, Any]:
        """Plan, then project candidates within the caps. Returns {"dry_run": ..., "run": ...}.
        announce(dry_run) is called with the counts before anything is written."""
        dry_run = self.plan()
        if announce is not None:
            announce(dry_run)
        held_ids = self.projector.state.held_event_ids()
        candidates = [e for e in self.newest if self._classify(e, held_ids)[0] == "candidate"]

        results: dict[str, int] = {}
        hold_kinds: dict[str, int] = {}
        processed = 0
        budget = Budget(self.max_files, self.max_bytes, self.rate, clock=self.clock, sleep=self.sleep)
        index = 0
        while index < len(candidates):
            env = candidates[index]
            result, plan = self.projector.prepare_published(env, record_holds=False)
            files, size = self._cost(plan)
            if not budget.admit(files, size):
                break
            budget.pace(files)
            try:
                outcome = self.projector.handle(env)
                kind = str(outcome.get("kind"))
                if outcome.get("hold_kind"):
                    hold_kinds[str(outcome["hold_kind"])] = hold_kinds.get(str(outcome["hold_kind"]), 0) + 1
            except Exception as exc:  # noqa: BLE001 - one bad fact must not stop the run
                log.error("backfill: fact %s crashed (%s); continuing", env.get("id"), type(exc).__name__)
                kind = "error"
            results[kind] = results.get(kind, 0) + 1
            processed += 1
            budget.charge(files, size)  # planned, whatever the outcome: the fetch and the pacing happened either way
            index += 1
        files_used, bytes_used, stopped_by = budget.files, budget.bytes, budget.stopped_by
        run: dict[str, Any] = {
            "processed": processed,
            "results": results,
            "hold_kinds": hold_kinds,
            "files": files_used,
            "bytes": bytes_used,
            "stopped_by": stopped_by,
            "remaining": len(candidates) - index,
        }
        return {"dry_run": dry_run, "run": run}
