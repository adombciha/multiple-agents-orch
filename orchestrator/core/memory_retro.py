"""Role memory retrospectives: queue, gated model calls, trial memories (docs/designs/role-memory.md)."""

from __future__ import annotations

import json
import re
import time
from pathlib import Path

from orchestrator.core import backends, brain, memory_inject, memory_report, role_memory
from orchestrator.roles.base_agent import extract_json_response

MAX_RETROS_PER_ATTEMPT = 2
MAX_RETRO_TRIES = 3
MAX_MEMORIES_PER_RETRO = 3
MAX_MEMORY_CHARS = 300
QUEUE_EXPIRY_ATTEMPTS = 6
MAX_QUERY_TERMS = 20
NEGATIVE_EVENTS = ("plan_rejected", "plan_revised_by_owner", "verdict_overridden")
FAMILY_ORDER = ("developer", "manager", "architect", "qa")
APPROVAL_FAMILIES = {"qa", "reviewer", "architect"}
_FORBIDDEN = ("[FILE_START:", "[ROLE_MEMORY", "System Instructions")
_KINDS = ("lesson", "expertise")
_TRIGGER_KINDS = {"test_failed": "test", "dev_error": "error"}


def query_terms(text: str, files=()) -> list[str]:
    """File stems, ASCII words of 3+ chars, then 3-char CJK chunks; lowercased, deduped."""
    terms = [Path(f).stem for f in files]
    terms += re.findall(r"[A-Za-z0-9_]{3,}", text)
    for run in re.findall(r"[一-鿿]+", text):
        terms += [run[i : i + 3] for i in range(0, len(run) - 2, 3)]
    return list(dict.fromkeys(term.lower() for term in terms))[:MAX_QUERY_TERMS]


def _learning_on(orch) -> bool:
    return (
        orch.config.get("role_memory_enabled", True) is not False
        and bool(orch.state.get("run_id"))
        and role_memory.learned_enabled(orch)
    )


def _insert(orch, state: dict, family: str, key: str, seqs: list[int]) -> None:
    brain.write(
        orch,
        "INSERT INTO pending_retrospectives (ai_dir, run_id, attempt, family,"
        " trigger_key, event_seqs, failed_tries, created_family_attempt)"
        " VALUES (?,?,?,?,?,?,0,?)",
        (
            str(orch.ai_dir),
            state.get("run_id"),
            int(state.get("run_attempt", 1)),
            family,
            key,
            json.dumps(seqs),
            role_memory.completed_attempts(orch),
        ),
    )


def _developer_items(orch, rows: list[tuple]) -> list[tuple[str, list[int]]]:
    attempts, events = memory_report._attempts(orch), memory_report._events(orch)
    repeated, _chronic = memory_report._failure_keys(attempts, events)
    items = []
    for event_type, key in sorted(repeated):
        seqs = [
            seq
            for seq, _family, kind, row_key in rows
            if kind == event_type
            and row_key == key
            and kind in memory_report.FAILURE_EVENTS
        ]
        covered = brain.read(
            orch,
            "SELECT 1 FROM role_memories WHERE trigger_key = ? UNION ALL"
            " SELECT 1 FROM pending_retrospectives"
            " WHERE ai_dir = ? AND trigger_key = ?",
            (key, str(orch.ai_dir), key),
        )
        # The same key can repeat under two event types.
        if seqs and not covered and key not in dict(items):
            items.append((key, seqs))
    return items


def enqueue(orch, state: dict) -> None:
    """Queue retrospectives for the attempt just recorded (called once per attempt)."""
    if not _learning_on(orch):
        return
    rows = brain.read(
        orch,
        "SELECT seq, family, event_type, key FROM memory_events"
        " WHERE ai_dir=? AND run_id=? AND attempt=? ORDER BY seq",
        (str(orch.ai_dir), state.get("run_id"), int(state.get("run_attempt", 1))),
    )
    for key, seqs in _developer_items(orch, rows):
        _insert(orch, state, "developer", key, seqs)
    negative = dict.fromkeys(f for _, f, kind, _ in rows if kind in NEGATIVE_EVENTS)
    for family in negative:
        seqs = [
            seq
            for seq, row_family, kind, _ in rows
            if row_family == family
            and (kind in NEGATIVE_EVENTS or kind == "owner_feedback")
        ]
        _insert(orch, state, family, "", seqs)


def drain_if_due(orch) -> None:
    """Run the queue once per attempt, at the start of a PLANNING run_to_end."""
    state = orch.state
    attempt = int(state.get("run_attempt", 1))
    if state.get("state") != "PLANNING" or state.get("memory_retro_attempt") == attempt:
        return
    if not _learning_on(orch) or not _queue(orch):
        return
    state["memory_retro_attempt"] = attempt
    orch.save_state()
    drain(orch)


def _queue(orch) -> list[tuple]:
    rows = brain.read(
        orch,
        "SELECT id, family, trigger_key, event_seqs, failed_tries,"
        " created_family_attempt FROM pending_retrospectives WHERE ai_dir = ?",
        (str(orch.ai_dir),),
    )
    rank = {family: index for index, family in enumerate(FAMILY_ORDER)}
    return sorted(rows, key=lambda row: (rank.get(row[1], len(FAMILY_ORDER)), row[0]))


def _drop(orch, item: tuple, detail: str) -> None:
    brain.write(orch, "DELETE FROM pending_retrospectives WHERE id = ?", (item[0],))
    role_memory.record_event(
        orch, item[1], "retro_dropped", key=item[2] or "", detail=detail
    )


def _callable(orch, family: str) -> bool:
    routes = orch.config.get("role_model_routes", {}).get(f"memory_retro_{family}")
    return bool(routes) and any(
        backends.backend_available(orch, backend) for backend, _ in routes
    )


def drain(orch) -> None:
    """Process the queue in priority order with at most MAX_RETROS_PER_ATTEMPT calls."""
    from orchestrator.core.state import ModelCallCancelled

    done, calls = role_memory.completed_attempts(orch), 0
    try:
        for item in _queue(orch):
            if done - int(item[5] or 0) >= QUEUE_EXPIRY_ATTEMPTS:
                _drop(orch, item, "expired")
                continue
            if not _callable(orch, item[1]):
                continue
            if calls >= MAX_RETROS_PER_ATTEMPT:
                break
            calls += 1
            _process(orch, item)
    except ModelCallCancelled:
        pass  # run_to_end's consume_pause_request handles the pause
    finally:
        memory_report.write_report(orch)


def _item_events(orch, item: tuple) -> list[tuple]:
    seqs = json.loads(item[3] or "[]")
    rows = []
    for seq in seqs:
        rows += brain.read(
            orch,
            "SELECT event_type, key, files, detail FROM memory_events WHERE seq = ?",
            (seq,),
        )
    return [
        (kind, key or "", json.loads(files or "[]"), detail or "")
        for kind, key, files, detail in rows
    ]


def _trigger_text(events: list[tuple]) -> str:
    return "\n".join(
        f"{kind.replace('_', ' ')} {key} {' '.join(files)} {detail}"
        for kind, key, files, detail in events
    )


def _family_memories(orch, family: str, statuses: tuple[str, ...]) -> list[str]:
    marks = ",".join("?" * len(statuses))
    rows = brain.read(
        orch,
        f"SELECT content FROM role_memories WHERE family = ? AND status IN ({marks})"
        " ORDER BY id",
        (family, *statuses),
    )
    return [row[0] for row in rows]


def _prompt(family: str, trigger: str, active: list[str], retired: list[str]) -> str:
    kinds = '"lesson" or "expertise"' if family == "developer" else '"expertise"'
    lines = [
        f"You are reviewing what went wrong for the {family} role in a software team run.",
        "Trigger events:",
        trigger or "(none)",
        "Current memories of this role:",
        *(f"- {text}" for text in active or ["(none)"]),
        "Retired memories for the same trigger (they did not help):",
        *(f"- {text}" for text in retired or ["(none)"]),
        'Reply with JSON only: {"memories":[{"kind":"lesson"|"expertise","content":"..."}]}.',
        f"At most {MAX_MEMORIES_PER_RETRO} items, each at most {MAX_MEMORY_CHARS} characters.",
        f"Allowed kind for this role: {kinds}. A lesson is allowed only for developer.",
        "Use words from the trigger events. Reply with an empty list if nothing new is worth keeping.",
    ]
    return "\n".join(lines)


def _call(orch, family: str, prompt: str) -> list:
    failed = list(orch.state.get("failed_model_routes", []))
    try:
        response = orch.call_role_model_routes(f"memory_retro_{family}", prompt)
    finally:
        # The retro's route failures must not block the workflow's own routes.
        orch.state["failed_model_routes"] = failed
        orch.save_state()
    parsed = json.loads(extract_json_response(response or ""))
    if not isinstance(parsed, dict) or not isinstance(parsed.get("memories"), list):
        raise ValueError('retrospective reply has no "memories" list')
    return parsed["memories"]


def _fail(orch, item: tuple, error: Exception) -> None:
    from orchestrator.core.state import describe_error, log_warning

    tries, text = int(item[4] or 0) + 1, describe_error(error)
    log_warning(f"Role memory retrospective for {item[1]} failed: {text}")
    if tries >= MAX_RETRO_TRIES:
        _drop(orch, item, f"failed {tries} times: {text}")
        return
    brain.write(
        orch,
        "UPDATE pending_retrospectives SET failed_tries = ? WHERE id = ?",
        (tries, item[0]),
    )


def _process(orch, item: tuple) -> None:
    from orchestrator.core.local_resources import LocalResourceBusy

    family, key = item[1], item[2] or ""
    events = _item_events(orch, item)
    trigger = _trigger_text(events)
    retired = []
    if key:
        retired = [
            row[0]
            for row in brain.read(
                orch,
                "SELECT content FROM role_memories WHERE status = 'retired'"
                " AND trigger_key = ? ORDER BY id",
                (key,),
            )
        ]
    prompt = _prompt(
        family, trigger, _family_memories(orch, family, ("active",)), retired
    )
    try:
        memories = _call(orch, family, prompt)
    except LocalResourceBusy:
        return
    except Exception as error:  # noqa: BLE001 - a failed retrospective must not stop the run; counted and reported
        _fail(orch, item, error)
        return
    existing = _family_memories(
        orch, family, ("active", "trial", "retired", "pending_approval")
    )
    accepted = guard(family, memories, trigger, existing, key)
    for memory in accepted:
        _write(orch, item, events, memory)
    brain.write(orch, "DELETE FROM pending_retrospectives WHERE id = ?", (item[0],))
    if accepted:
        memory_inject.sync_fts(orch)


def _rejection(family: str, item, trigger_text: str, key: str) -> str | None:
    if not isinstance(item, dict) or item.get("kind") not in _KINDS:
        return "kind must be lesson or expertise"
    content = item.get("content")
    if not isinstance(content, str) or not content.strip():
        return "empty content"
    content = content.strip()
    if len(content) > MAX_MEMORY_CHARS:
        return f"longer than {MAX_MEMORY_CHARS} characters"
    if item["kind"] == "lesson" and (family != "developer" or not key):
        return "a lesson needs the developer family and a trigger key"
    if any(marker in content for marker in _FORBIDDEN):
        return "contains a forbidden marker"
    text = trigger_text.lower()
    if not any(term in text for term in query_terms(content)):
        return "shares no term with the trigger events"
    return None


def guard(
    family: str, items, trigger_text: str, existing: list[str], trigger_key: str = ""
) -> list[dict]:
    """The code gate between model output and role_memories; returns the accepted items."""
    from orchestrator.core.state import log_info

    accepted: list[dict] = []
    for item in list(items)[:MAX_MEMORIES_PER_RETRO]:
        reason = _rejection(family, item, trigger_text, trigger_key)
        if reason is None and item["kind"] == "expertise":
            seen = [*existing, *(a["content"] for a in accepted)]
            if any(memory_report._similar(item["content"], old) for old in seen):
                reason = "too similar to an existing memory"
        if reason:
            log_info(f"Retrospective memory for {family} rejected: {reason}.")
            continue
        accepted.append({"kind": item["kind"], "content": item["content"].strip()})
    return accepted


def _write(orch, item: tuple, events: list[tuple], memory: dict) -> None:
    from orchestrator.core.state import log_info

    if memory["kind"] == "lesson" and brain.read(
        orch, "SELECT 1 FROM role_memories WHERE trigger_key = ?", (item[2],)
    ):
        log_info(f"Retrospective lesson skipped: {item[2]} already has a memory.")
        return
    family, now = item[1], time.time()
    status = "pending_approval" if family in APPROVAL_FAMILIES else "trial"
    trigger_kind = trigger_key = None
    files = "[]"
    if memory["kind"] == "lesson":
        trigger_key = item[2]
        kinds = [kind for kind, key, _, _ in events if key == trigger_key]
        trigger_kind = _TRIGGER_KINDS.get(kinds[0] if kinds else "", "test")
        union = dict.fromkeys(f for _, _, event_files, _ in events for f in event_files)
        files = json.dumps(list(union))
    brain.write(
        orch,
        "INSERT INTO role_memories (family, kind, content, status, trigger_kind,"
        " trigger_key, trigger_files, source, source_events, created_at, updated_at)"
        " VALUES (?,?,?,?,?,?,?,'retro',?,?,?)",
        (
            family,
            memory["kind"],
            memory["content"],
            status,
            trigger_kind,
            trigger_key,
            files,
            item[3] or "[]",
            now,
            now,
        ),
    )
