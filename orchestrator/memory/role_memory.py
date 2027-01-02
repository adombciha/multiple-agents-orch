"""Role memory: which memory family a role belongs to, and the event log in brain.db."""

from __future__ import annotations

import json
import time
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from orchestrator.core.errors import developer_error_key
from orchestrator.memory import brain

if TYPE_CHECKING:
    from orchestrator.core.state import AgentOrchestrator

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
UNUSED_TRIAL_EXPIRY_ATTEMPTS = 30
MAX_MEMORY_EVENTS = 5000
MAX_ATTEMPTS = 500
EXPERTISE_NEGATIVE_EVENTS = (
    "plan_rejected",
    "plan_revised_by_owner",
    "verdict_overridden",
    "test_failed",
    "dev_error",
    "owner_feedback",
)


def family_of(role: str) -> str | None:
    if role in _NO_FAMILY or role.startswith("memory_retro_"):
        return None
    for family in ("developer", "qa"):
        if role.startswith(f"{family}_"):
            return family
    return role


def record_event(
    orchestrator: AgentOrchestrator,
    family: str,
    event_type: str,
    *,
    key: str = "",
    files: tuple[str, ...] | list[str] = (),
    detail: str = "",
    state: Mapping[str, Any] | None = None,
) -> int | None:
    """Append one memory event; returns its seq, or None without a run or on a DB error.
    `state` attributes it to another run than the current one."""
    state = orchestrator.state if state is None else state
    run_id = state.get("run_id")
    if not run_id:
        return None
    return brain.write(
        orchestrator,
        "INSERT INTO memory_events (ai_dir, run_id, attempt, family, event_type, key,"
        " files, detail, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
        (
            str(orchestrator.ai_dir),
            run_id,
            int(state.get("run_attempt", 1)),
            family,
            event_type,
            key,
            json.dumps(list(files)),
            detail[:MAX_DETAIL_CHARS],
            time.time(),
        ),
    )


def derive_outcome(state: Mapping[str, Any], reason: str) -> str:
    """How an attempt ended; reason is "reject", "reset" or "start" (a new run)."""
    if state.get("workflow_mode") == "research":
        return "research"
    if state.get("state") == "FAILED":
        return "failed"
    if reason == "start":
        delivered = (state.get("delivery") or {}).get("delivered")
        return "completed" if delivered else "abandoned"
    return "rejected" if reason == "reject" else "abandoned"


def completed_attempts(orchestrator: AgentOrchestrator) -> int:
    """Attempts recorded for this workspace, research runs excluded."""
    rows = brain.read(
        orchestrator,
        "SELECT COUNT(*) FROM attempts WHERE ai_dir = ? AND outcome != 'research'",
        (str(orchestrator.ai_dir),),
    )
    return int(rows[0][0]) if rows else 0


def learned_enabled(orchestrator: AgentOrchestrator) -> bool:
    """Learned memory starts after the baseline, or when the owner overrides it."""
    return (
        completed_attempts(orchestrator) >= BASELINE_ATTEMPTS
        or orchestrator.config.get("role_memory_baseline_override") is True
    )


def _task_counts(state: Mapping[str, Any]) -> tuple[int, int]:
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


def _decision_ids(orchestrator: AgentOrchestrator) -> str:
    rows = brain.read(
        orchestrator, "SELECT id FROM role_memories WHERE kind = 'decision' ORDER BY id"
    )
    return json.dumps([row[0] for row in rows])


def _run_record(
    state: Mapping[str, Any], key: str, task_id: str, size: int
) -> list[Any] | None:
    """This run's [run_id, ...] record for a task; None when absent or malformed."""
    record = (state.get(key) or {}).get(task_id)
    if isinstance(record, list) and len(record) == size:
        return record if record[0] == state.get("run_id") else None
    return None


def _short_model(model: Any) -> Any:
    """Keep the task_result detail within MAX_DETAIL_CHARS."""
    return model[:80] if isinstance(model, str) else model


def _task_result_detail(
    state: Mapping[str, Any], task: Mapping[str, Any], first: list[Any]
) -> str:
    """The JSON detail of one task_result (role memory step 13)."""
    task_id = str(task.get("id", ""))
    delivery = _run_record(state, "task_deliveries", task_id, 4) or [None] * 4
    _, role, backend, model = delivery
    _, first_role, first_backend, first_model, first_time = first
    return json.dumps(
        {
            "status": task.get("status"),
            "planned_level": task.get("rd_level"),
            "complexity": task.get("complexity"),
            "first_route": [
                first_role,
                first_backend,
                _short_model(first_model),
                int(first_time),
            ],
            "role": role,
            "backend": backend,
            "model": _short_model(model),
            "escalated": bool(
                (state.get("task_developer_promotions") or {}).get(task_id)
            ),
            "firefighted": bool(
                (state.get("task_backend_overrides") or {}).get(task_id)
            ),
            "revisions": int(task.get("revisions") or 0),
            "fix_task": task_id.startswith(_FIX_TASK_PREFIXES),
        },
        ensure_ascii=False,
    )


def record_task_results(
    orchestrator: AgentOrchestrator, state: Mapping[str, Any]
) -> None:
    """One task_result per task first routed in this run, finished or not."""
    for task in state.get("tasks") or ():
        if not isinstance(task, dict):
            continue
        task_id = str(task.get("id", ""))
        first = _run_record(state, "task_first_routes", task_id, 5)
        if first is None:
            continue
        record_event(
            orchestrator,
            "developer",
            "task_result",
            key=task_id,
            files=task.get("target_files") or (),
            detail=_task_result_detail(state, task, first),
            state=state,
        )


def record_outcome(
    orchestrator: AgentOrchestrator, state: Mapping[str, Any], reason: str
) -> None:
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
    from orchestrator.memory import memory_report, memory_retro

    if not already:
        judge_injections(orchestrator, state, reason)
        memory_retro.enqueue(orchestrator, state)
        # After judging: a task_result is not evidence that an injected memory helped.
        record_task_results(orchestrator, state)
        prune_memory_history(orchestrator)
    memory_report.write_report(orchestrator)


def tracked_test_lesson_keys(orchestrator: AgentOrchestrator) -> set[str]:
    """Trigger keys of active or trial test lessons that need pass confirmation."""
    rows = brain.read(
        orchestrator,
        "SELECT trigger_key FROM role_memories WHERE kind = 'lesson'"
        " AND (trigger_kind IS NULL OR trigger_kind != 'error')"
        " AND status IN ('active', 'trial') AND trigger_key IS NOT NULL"
        " AND trigger_key != ''",
    )
    return {row[0] for row in rows if row and row[0]}


def prune_memory_history(orchestrator: AgentOrchestrator) -> None:
    """Expire long-uninjected trial memories and cap memory_events / attempts."""
    ai_dir = str(orchestrator.ai_dir)
    cutoff_rows = brain.read(
        orchestrator,
        "SELECT recorded_at FROM attempts WHERE ai_dir = ?"
        " ORDER BY recorded_at DESC LIMIT 1 OFFSET ?",
        (ai_dir, UNUSED_TRIAL_EXPIRY_ATTEMPTS - 1),
    )
    if cutoff_rows and cutoff_rows[0][0] is not None:
        cutoff = float(cutoff_rows[0][0])
        stale = brain.read(
            orchestrator,
            "SELECT id FROM role_memories WHERE source = 'retro' AND status = 'trial'"
            " AND injected_attempts = 0 AND created_at > 0 AND created_at < ?",
            (cutoff,),
        )
        if stale:
            brain.write(
                orchestrator,
                "UPDATE role_memories SET status = 'retired',"
                " retired_reason = COALESCE(retired_reason, 'expired'), updated_at = ?"
                " WHERE source = 'retro' AND status = 'trial'"
                " AND injected_attempts = 0 AND created_at > 0 AND created_at < ?",
                (time.time(), cutoff),
            )
            from orchestrator.memory import memory_inject

            memory_inject.sync_fts(orchestrator)
    brain.write(
        orchestrator,
        "DELETE FROM memory_events WHERE ai_dir = ? AND seq NOT IN ("
        "SELECT seq FROM memory_events WHERE ai_dir = ? ORDER BY seq DESC LIMIT ?)",
        (ai_dir, ai_dir, MAX_MEMORY_EVENTS),
    )
    brain.write(
        orchestrator,
        "DELETE FROM attempts WHERE ai_dir = ? AND rowid NOT IN ("
        "SELECT rowid FROM attempts WHERE ai_dir = ? ORDER BY recorded_at DESC LIMIT ?)",
        (ai_dir, ai_dir, MAX_ATTEMPTS),
    )


def _injected(
    orch: AgentOrchestrator, state: Mapping[str, Any]
) -> list[tuple[Any, ...]]:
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


def _verdict(
    memory: tuple[Any, ...],
    after: list[tuple[Any, ...]],
    state: Mapping[str, Any],
    reason: str,
) -> str | None:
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
        passed = any(e[1] == "test_passed" and e[2] == key for e in after)
        return "helped" if passed else None
    outcome = derive_outcome(state, reason)
    if any(e[0] == family and e[1] in EXPERTISE_NEGATIVE_EVENTS for e in after):
        return "not_helped"
    if outcome in {"failed", "rejected"}:
        return "not_helped"
    if outcome == "abandoned" and not after:
        return None
    return "helped"


def _next_status(
    status: str, injected: int, helped: int, not_helped: int
) -> tuple[str, str | None]:
    """(status, retired_reason) after one judged attempt."""
    if not_helped - helped >= RETIRE_MARGIN:
        return "retired", "evidence"
    if injected >= PROMOTE_MIN_INJECTIONS and helped - not_helped >= PROMOTE_MARGIN:
        return "active", None
    if status == "trial" and injected >= TRIAL_MAX_INJECTIONS:
        return "retired", "expired"
    return status, None


def judge_injections(
    orchestrator: AgentOrchestrator, state: Mapping[str, Any], reason: str
) -> None:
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
        from orchestrator.memory import memory_inject

        memory_inject.sync_fts(orchestrator)


def record_task_error(
    orchestrator: AgentOrchestrator, task: Mapping[str, Any], error: str
) -> int | None:
    """Record a Developer failure as a dev_error event; aggregated model-call failures are skipped."""
    if str(error).startswith(ROUTES_FAILED_PREFIX):
        return None
    return record_event(
        orchestrator,
        "developer",
        "dev_error",
        key=developer_error_key(error),
        files=task.get("target_files") or (),
    )


def record_task_completed(
    orchestrator: AgentOrchestrator, task: Mapping[str, Any]
) -> int | None:
    """Record a task the Developer finished, so error lessons are judged only on later results."""
    return record_event(
        orchestrator,
        "developer",
        "task_completed",
        key=str(task.get("id", "")),
        files=task.get("target_files") or (),
    )
