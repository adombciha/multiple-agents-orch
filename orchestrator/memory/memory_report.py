"""Role memory report: metrics computed from brain.db, no model call (docs/designs/role-memory.md)."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Mapping
from datetime import datetime
from typing import TYPE_CHECKING, Any

from orchestrator.backends import telemetry
from orchestrator.memory import brain, role_memory

if TYPE_CHECKING:
    from orchestrator.core.state import AgentOrchestrator

FAILURE_EVENTS = ("test_failed", "dev_error")
PLAN_EVENTS = ("plan_rejected", "plan_revised_by_owner")
REPEAT_SIMILARITY = 0.6
CHRONIC_MIN_FAILURES = 3
DEFAULT_RUNS = 20

Attempt = tuple[
    Any, ...
]  # (run_id, attempt, outcome, recorded_at, first_pass_tasks, counted_tasks)
Events = dict[tuple[str, int], list[tuple[str, str, str]]]


def _attempts(orch: AgentOrchestrator) -> list[Attempt]:
    return brain.read(
        orch,
        "SELECT run_id, attempt, outcome, recorded_at, first_pass_tasks, counted_tasks"
        " FROM attempts WHERE ai_dir = ? ORDER BY recorded_at, rowid",
        (str(orch.ai_dir),),
    )


def _events(orch: AgentOrchestrator) -> Events:
    rows = brain.read(
        orch,
        "SELECT run_id, attempt, event_type, key, detail FROM memory_events"
        " WHERE ai_dir = ? ORDER BY seq",
        (str(orch.ai_dir),),
    )
    grouped: Events = {}
    for run_id, attempt, event_type, key, detail in rows:
        grouped.setdefault((run_id, attempt), []).append(
            (event_type, key or "", detail or "")
        )
    return grouped


def _attempt_events(attempt: Attempt, events: Events) -> list[tuple[str, str, str]]:
    return events.get((attempt[0], attempt[1]), [])


def _failed_keys(attempt: Attempt, events: Events) -> set[tuple[str, str]]:
    return {
        (event_type, key)
        for event_type, key, _ in _attempt_events(attempt, events)
        if event_type in FAILURE_EVENTS
    }


def _failure_keys(
    attempts: list[Attempt], events: Events
) -> tuple[dict[tuple[str, str], int], dict[tuple[str, str], int]]:
    """(repeated, chronic): trigger key -> failed attempts; chronic = at least
    CHRONIC_MIN_FAILURES failures and failed in every executed attempt since the first.
    """
    failed = [_failed_keys(attempt, events) for attempt in attempts]
    junit_ok = [
        any(
            event_type == "junit_status" and detail == "ok"
            for event_type, _, detail in _attempt_events(attempt, events)
        )
        for attempt in attempts
    ]
    repeated: dict[tuple[str, str], int] = {}
    chronic: dict[tuple[str, str], int] = {}
    for trigger in set().union(*failed) if failed else ():
        first = next(i for i, keys in enumerate(failed) if trigger in keys)
        count = sum(trigger in keys for keys in failed)
        if count < 2:
            continue
        executed = [
            i
            for i in range(first, len(attempts))
            if trigger[0] == "dev_error" or junit_ok[i]
        ]
        always = all(trigger in failed[i] for i in executed)
        is_chronic = always and count >= CHRONIC_MIN_FAILURES
        (chronic if is_chronic else repeated)[trigger] = count
    return repeated, chronic


def _normalize(text: str) -> str:
    return re.sub(r"[\W_]+", "", text.lower())


def _trigrams(text: str) -> set[str]:
    if len(text) < 3:
        return {text}
    return {text[i : i + 3] for i in range(len(text) - 2)}


def _similar(first: str, second: str) -> bool:
    a, b = _normalize(first), _normalize(second)
    if a == b:
        return True
    left, right = _trigrams(a), _trigrams(b)
    return len(left & right) / len(left | right) >= REPEAT_SIMILARITY


def _timestamp(record: Mapping[str, Any]) -> float | None:
    try:
        return datetime.fromisoformat(record["timestamp"]).timestamp()
    except (KeyError, ValueError, TypeError):
        return None


def _backend_calls(
    orch: AgentOrchestrator, attempts: list[Attempt]
) -> list[dict[str, int]]:
    records, _skipped = telemetry._usage_records(orch, every_run=True)
    stamped = [(record, _timestamp(record)) for record in records]
    previous: dict[str, float] = {}
    result = []
    for attempt in attempts:
        run_id, end = attempt[0], attempt[3]
        start = previous.get(run_id, float("-inf"))
        counts = Counter(
            str(record.get("backend"))
            for record, stamp in stamped
            if stamp is not None
            and record.get("run_id") == run_id
            and start < stamp <= end
        )
        previous[run_id] = end
        result.append(dict(counts))
    return result


def attempt_metrics(
    orch: AgentOrchestrator, runs: int = DEFAULT_RUNS
) -> list[dict[str, Any]]:
    """Metrics of the last `runs` attempts; repeats are judged against the full history."""
    attempts = _attempts(orch)
    events = _events(orch)
    _repeated, chronic = _failure_keys(attempts, events)
    calls = _backend_calls(orch, attempts)
    seen_failures: set[tuple[str, str]] = set()
    earlier_feedback: list[str] = []
    metrics = []
    for index, attempt in enumerate(attempts):
        own = _attempt_events(attempt, events)
        failed = _failed_keys(attempt, events)
        feedback = [
            detail for event_type, _, detail in own if event_type == "owner_feedback"
        ]
        metrics.append(
            {
                "run_id": attempt[0],
                "attempt": attempt[1],
                "outcome": attempt[2],
                "repeated_failures": len((failed & seen_failures) - chronic.keys()),
                "first_pass_tasks": attempt[4],
                "counted_tasks": attempt[5],
                "plan_first_pass": not any(e[0] in PLAN_EVENTS for e in own),
                "owner_repeats": sum(
                    any(_similar(text, old) for old in earlier_feedback)
                    for text in feedback
                ),
                "backend_calls": calls[index],
            }
        )
        seen_failures |= failed
        earlier_feedback.extend(feedback)
    return metrics[-runs:]


def _task_share(metric: Mapping[str, Any]) -> str:
    counted = metric["counted_tasks"]
    return f"{metric['first_pass_tasks']}/{counted}" if counted else "-"


def _row(metric: Mapping[str, Any]) -> str:
    calls = ", ".join(f"{k}: {v}" for k, v in sorted(metric["backend_calls"].items()))
    cells = (
        f"{metric['run_id']}#{metric['attempt']}",
        metric["outcome"],
        str(metric["repeated_failures"]),
        _task_share(metric),
        "yes" if metric["plan_first_pass"] else "no",
        str(metric["owner_repeats"]),
        calls or "-",
    )
    return "| " + " | ".join(cells) + " |"


def _key_list(title: str, keys: dict[tuple[str, str], int]) -> list[str]:
    lines = [f"## {title}", ""]
    lines += [
        f"- `{key}` (failed in {count} attempts)"
        for (_, key), count in sorted(keys.items(), key=lambda item: item[0][1])
    ] or ["None"]
    return lines + [""]


def render(orch: AgentOrchestrator, runs: int = DEFAULT_RUNS) -> str:
    done = role_memory.completed_attempts(orch)
    if role_memory.learned_enabled(orch):
        baseline = f"Learned memory: on ({done} attempts recorded)"
    else:
        baseline = (
            f"Baseline: {done}/{role_memory.BASELINE_ATTEMPTS} attempts recorded"
            " (learned memory off)"
        )
    trigram = "available" if brain.trigram_available(orch) else "unavailable"
    metrics = attempt_metrics(orch, runs)
    lines = ["# Role memory report", "", baseline, f"Trigram search: {trigram}", ""]
    if not metrics:
        lines += ["No attempts recorded yet.", ""]
    else:
        last = metrics[-1]
        lines += [
            f"Last attempt: run {last['run_id']}, attempt {last['attempt']}, outcome {last['outcome']}",
            "",
            "| Attempt | Outcome | Repeated failures | First-pass tasks | Plan first pass | Owner repeats | Backend calls |",
            "| --- | --- | --- | --- | --- | --- | --- |",
            *(_row(metric) for metric in metrics),
            "",
        ]
    attempts, events = _attempts(orch), _events(orch)
    repeated, chronic = _failure_keys(attempts, events)
    lines += _key_list("Repeated trigger keys", repeated)
    lines += _key_list("Chronic failures", chronic)
    lines += _retro_lines(orch)
    return "\n".join(lines)


def _retro_lines(orch: AgentOrchestrator) -> list[str]:
    """Queue length, dropped retrospectives and memories waiting for `brain approve`."""
    ai_dir = (str(orch.ai_dir),)
    queued = brain.read(
        orch, "SELECT COUNT(*) FROM pending_retrospectives WHERE ai_dir = ?", ai_dir
    )
    dropped = brain.read(
        orch,
        "SELECT family, key, detail FROM memory_events WHERE ai_dir = ?"
        " AND event_type = 'retro_dropped' ORDER BY seq",
        ai_dir,
    )
    pending = brain.read(
        orch,
        "SELECT id, family, kind, content FROM role_memories"
        " WHERE status = 'pending_approval' ORDER BY id",
    )
    lines = ["## Retrospectives", "", f"Queue: {queued[0][0] if queued else 0}", ""]
    lines += ["Dropped:"]
    lines += [f"- {f} {k or '-'}: {d}" for f, k, d in dropped] or ["None"]
    lines += ["", "## Pending approval", ""]
    lines += [f"- #{i} {f} {k}: {c[:80]}" for i, f, k, c in pending] or ["None"]
    return lines + [""] + _learning_lines(orch)


def _learning_lines(orch: AgentOrchestrator) -> list[str]:
    """Promoted lessons that could become enforced checks, and memories left out of prompts."""
    candidates = brain.read(
        orch,
        "SELECT id, family, content, trigger_key FROM role_memories"
        " WHERE status = 'active' AND kind = 'lesson' AND trigger_key IS NOT NULL"
        " ORDER BY id",
    )
    dropped = brain.read(
        orch,
        "SELECT DISTINCT family, key, detail FROM memory_events WHERE ai_dir = ?"
        " AND event_type = 'memory_dropped' ORDER BY family, key",
        (str(orch.ai_dir),),
    )
    lines = ["## Upgrade candidates", ""]
    lines += [f"- #{i} {f}: {c[:80]} ({k})" for i, f, c, k in candidates] or ["None"]
    lines += ["", "## Dropped from prompt", ""]
    lines += [f"- {f} #{k}: {d}" for f, k, d in dropped] or ["None"]
    return lines + [""]


def write_report(orch: AgentOrchestrator) -> None:
    """Rewrite ai_dir/memory_report.md; it is a view of brain.db, so a failed write is only warned."""
    from orchestrator.core.log import describe_error, log_warning

    path = orch.ai_dir / role_memory.MEMORY_REPORT_NAME
    try:
        path.write_text(render(orch), encoding="utf-8")
    except OSError as error:
        log_warning(f"Role memory report write failed: {describe_error(error)}")
