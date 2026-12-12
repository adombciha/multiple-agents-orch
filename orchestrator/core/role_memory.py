"""Role memory: which memory family a role belongs to, and the event log in brain.db."""

from __future__ import annotations

import json
import time

from orchestrator.core import brain

FAMILIES = ("developer", "qa", "manager", "architect", "reviewer")
_NO_FAMILY = frozenset({"assistant", "router"})
MAX_DETAIL_CHARS = 500
ROUTES_FAILED_PREFIX = "All configured routes failed"
BASELINE_ATTEMPTS = 20
MEMORY_REPORT_NAME = "memory_report.md"
_FIX_TASK_PREFIXES = ("FIX-QA", "FIX-REV", "HUMAN-REVIEW")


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


def completed_attempts(orchestrator) -> int:
    """Attempts recorded for this workspace, research runs excluded."""
    rows = brain.read(
        orchestrator,
        "SELECT COUNT(*) FROM attempts WHERE ai_dir = ? AND outcome != 'research'",
        (str(orchestrator.ai_dir),),
    )
    return int(rows[0][0]) if rows else 0


def learned_enabled(orchestrator) -> bool:
    """Learned memory starts after the baseline, or when the owner overrides it."""
    return (
        completed_attempts(orchestrator) >= BASELINE_ATTEMPTS
        or orchestrator.config.get("role_memory_baseline_override") is True
    )


def _task_counts(state: dict) -> tuple[int, int]:
    """(first_pass, counted) completed tasks that wrote files, FIX/HUMAN-REVIEW tasks excluded."""
    counted = first_pass = 0
    for task in state.get("tasks") or ():
        if (
            not isinstance(task, dict)
            or task.get("status") != "completed"
            or not task.get("target_files")
            or str(task.get("id", "")).startswith(_FIX_TASK_PREFIXES)
        ):
            continue
        counted += 1
        first_pass += int(task.get("revisions") or 0) == 0
    return first_pass, counted


def _decision_ids(orchestrator) -> str:
    rows = brain.read(
        orchestrator, "SELECT id FROM role_memories WHERE kind = 'decision' ORDER BY id"
    )
    return json.dumps([row[0] for row in rows])


def record_outcome(orchestrator, state: dict, reason: str) -> None:
    """Record the attempt once; the UNIQUE key ignores a repeated reset or start."""
    run_id = state.get("run_id")
    if not run_id:
        return
    first_pass_tasks, counted_tasks = _task_counts(state)
    attempt = int(state.get("run_attempt", 1))
    already = brain.read(
        orchestrator,
        "SELECT 1 FROM attempts WHERE ai_dir=? AND run_id=? AND attempt=?",
        (str(orchestrator.ai_dir), run_id, attempt),
    )
    brain.write(
        orchestrator,
        "INSERT OR IGNORE INTO attempts (ai_dir, run_id, attempt, outcome,"
        " recorded_at, decision_ids, learned_enabled, first_pass_tasks, counted_tasks)"
        " VALUES (?,?,?,?,?,?,?,?,?)",
        (
            str(orchestrator.ai_dir),
            run_id,
            attempt,
            derive_outcome(state, reason),
            time.time(),
            _decision_ids(orchestrator),
            0,
            first_pass_tasks,
            counted_tasks,
        ),
    )
    # Lazy import: memory_report and memory_retro import this module.
    from orchestrator.core import memory_report, memory_retro

    if not already:
        memory_retro.enqueue(orchestrator, state)
    memory_report.write_report(orchestrator)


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
