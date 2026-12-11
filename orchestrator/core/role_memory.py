"""Role memory: which memory family a role belongs to, and the event log in brain.db."""

from __future__ import annotations

import json
import time

from orchestrator.core import brain

FAMILIES = ("developer", "qa", "manager", "architect", "reviewer")
_NO_FAMILY = frozenset({"assistant", "router"})
MAX_DETAIL_CHARS = 500
ROUTES_FAILED_PREFIX = "All configured routes failed"


def family_of(role: str) -> str | None:
    if role in _NO_FAMILY or role.startswith("memory_retro_"):
        return None
    for family in ("developer", "qa"):
        if role.startswith(f"{family}_"):
            return family
    return role


def record_event(
    orchestrator,
    family: str,
    event_type: str,
    *,
    key: str = "",
    files: tuple[str, ...] | list[str] = (),
    detail: str = "",
) -> int | None:
    """Append one memory event; returns its seq, or None without a run or on a DB error."""
    run_id = orchestrator.state.get("run_id")
    if not run_id:
        return None
    return brain.write(
        orchestrator,
        "INSERT INTO memory_events (ai_dir, run_id, attempt, family, event_type, key,"
        " files, detail, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
        (
            str(orchestrator.ai_dir),
            run_id,
            int(orchestrator.state.get("run_attempt", 1)),
            family,
            event_type,
            key,
            json.dumps(list(files)),
            detail[:MAX_DETAIL_CHARS],
            time.time(),
        ),
    )


def derive_outcome(state: dict, reason: str) -> str:
    """How an attempt ended; reason is "reject", "reset" or "start" (a new run)."""
    if state.get("workflow_mode") == "research":
        return "research"
    if state.get("state") == "FAILED":
        return "failed"
    if reason == "start":
        delivered = (state.get("delivery") or {}).get("delivered")
        return "completed" if delivered else "abandoned"
    return "rejected" if reason == "reject" else "abandoned"


def record_outcome(orchestrator, state: dict, reason: str) -> None:
    """Record the attempt once; the UNIQUE key ignores a repeated reset or start."""
    run_id = state.get("run_id")
    if not run_id:
        return
    brain.write(
        orchestrator,
        "INSERT OR IGNORE INTO attempts (ai_dir, run_id, attempt, outcome,"
        " recorded_at, decision_ids, learned_enabled) VALUES (?,?,?,?,?,?,?)",
        (
            str(orchestrator.ai_dir),
            run_id,
            int(state.get("run_attempt", 1)),
            derive_outcome(state, reason),
            time.time(),
            "[]",
            0,
        ),
    )


def record_task_error(orchestrator, task: dict, error: str) -> int | None:
    """Record a Developer failure as a dev_error event; aggregated model-call failures are skipped."""
    if str(error).startswith(ROUTES_FAILED_PREFIX):
        return None
    # Lazy import: state imports this module's callers, so a top-level import cycles.
    from orchestrator.core.state import developer_error_key

    return record_event(
        orchestrator,
        "developer",
        "dev_error",
        key=developer_error_key(error),
        files=task.get("target_files") or (),
    )
