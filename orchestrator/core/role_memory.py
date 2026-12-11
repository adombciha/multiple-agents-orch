"""Role memory: which memory family a role belongs to, and the event log in brain.db."""

from __future__ import annotations

import json
import time

from orchestrator.core import brain

FAMILIES = ("developer", "qa", "manager", "architect", "reviewer")
_NO_FAMILY = frozenset({"assistant", "router"})
MAX_DETAIL_CHARS = 500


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
