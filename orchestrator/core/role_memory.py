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
# Judging injected learned memories (docs/designs/role-memory.md).
PROMOTE_MIN_INJECTIONS = 3
PROMOTE_MARGIN = 2
RETIRE_MARGIN = 2
TRIAL_MAX_INJECTIONS = 6
EXPERTISE_NEGATIVE_EVENTS = (
    "plan_rejected",
    "plan_revised_by_owner",
    "verdict_overridden",
    "test_failed",
    "dev_error",
)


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
    learned = learned_enabled(orchestrator)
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
            int(learned),
            first_pass_tasks,
            counted_tasks,
        ),
    )
    # Lazy import: memory_report and memory_retro import this module.
    from orchestrator.core import memory_report, memory_retro

    if not already:
        judge_injections(orchestrator, state, reason)
        memory_retro.enqueue(orchestrator, state)
    memory_report.write_report(orchestrator)


def _injected(orch, state: dict) -> list[tuple]:
    return brain.read(
        orch,
        "SELECT m.id, m.family, m.kind, m.status, m.trigger_kind, m.trigger_key,"
        " m.trigger_files, m.injected_attempts, m.helped, m.not_helped, i.first_seq"
        " FROM memory_injections i JOIN role_memories m ON m.id = i.memory_id"
        " WHERE i.ai_dir = ? AND i.run_id = ? AND i.attempt = ?"
        " AND m.source = 'retro' AND m.status IN ('trial', 'active')",
        (str(orch.ai_dir), state.get("run_id"), int(state.get("run_attempt", 1))),
    )


def _file_set(raw: str) -> set[str]:
    """The file paths in a JSON list; empty when it is corrupt or not a list."""
    try:
        files = json.loads(raw or "[]")
    except (TypeError, ValueError):
        return set()
    if not isinstance(files, list):
        return set()
    return {item for item in files if isinstance(item, str)}


def _verdict(memory: tuple, after: list[tuple], state: dict, reason: str) -> str | None:
    """ "helped", "not_helped" or None from the events after the first injection."""
    family, kind, trigger_kind, key, files = (*memory[1:3], *memory[4:7])
    if kind == "lesson" and trigger_kind == "error":
        if any(e[1] == "dev_error" and e[2] == key for e in after):
            return "not_helped"
        done = any(
            e[1] == "task_completed" and _file_set(files) & _file_set(e[4])
            for e in after
        )
        return "helped" if done else None
    if kind == "lesson":
        if any(e[1] == "test_failed" and e[2] == key for e in after):
            return "not_helped"
        ok = any(e[1] == "junit_status" and e[3] == "ok" for e in after)
        return "helped" if ok else None
    if any(e[0] == family and e[1] in EXPERTISE_NEGATIVE_EVENTS for e in after):
        return "not_helped"
    if derive_outcome(state, reason) == "abandoned" and not after:
        return None
    return "helped"


def _next_status(status: str, injected: int, helped: int, not_helped: int):
    """(status, retired_reason) after one judged attempt."""
    if not_helped - helped >= RETIRE_MARGIN:
        return "retired", "evidence"
    if injected >= PROMOTE_MIN_INJECTIONS and helped - not_helped >= PROMOTE_MARGIN:
        return "active", None
    if status == "trial" and injected >= TRIAL_MAX_INJECTIONS:
        return "retired", "expired"
    return status, None


def judge_injections(orchestrator, state: dict, reason: str) -> None:
    """Score each learned memory injected in this attempt once, then promote or retire it."""
    events = brain.read(
        orchestrator,
        "SELECT seq, family, event_type, key, detail, files FROM memory_events"
        " WHERE ai_dir = ? AND run_id = ? AND attempt = ? ORDER BY seq",
        (
            str(orchestrator.ai_dir),
            state.get("run_id"),
            int(state.get("run_attempt", 1)),
        ),
    )
    changed = False
    for memory in _injected(orchestrator, state):
        after = [
            (f, kind, k or "", d or "", fl or "")
            for s, f, kind, k, d, fl in events
            if s > memory[10]
        ]
        verdict = _verdict(memory, after, state, reason)
        injected = memory[7] + 1
        helped = memory[8] + (verdict == "helped")
        not_helped = memory[9] + (verdict == "not_helped")
        status, retired = _next_status(memory[3], injected, helped, not_helped)
        changed |= status != memory[3]
        brain.write(
            orchestrator,
            "UPDATE role_memories SET injected_attempts = ?, helped = ?, not_helped = ?,"
            " status = ?, retired_reason = COALESCE(?, retired_reason), updated_at = ?"
            " WHERE id = ?",
            (injected, helped, not_helped, status, retired, time.time(), memory[0]),
        )
    if changed:
        from orchestrator.core import memory_inject

        memory_inject.sync_fts(orchestrator)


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


def record_task_completed(orchestrator, task: dict) -> int | None:
    """Record a task the Developer finished, so error lessons are judged only on later results."""
    return record_event(
        orchestrator,
        "developer",
        "task_completed",
        key=str(task.get("id", "")),
        files=task.get("target_files") or (),
    )
