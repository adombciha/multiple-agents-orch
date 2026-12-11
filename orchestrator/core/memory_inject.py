"""Role memory injection: owner decisions go into the system prompt of every backend."""

from __future__ import annotations

import time

from orchestrator.core import brain
from orchestrator.core.role_memory import FAMILIES, family_of
from orchestrator.roles.base_agent import inject_ponytail_prompt

# Characters of the [ROLE_MEMORY] block each backend can carry; the tightest route wins.
MEMORY_CHAR_BUDGET = {"ollama": 2000, "codex": 6000, "agy": 6000}
_ESCAPED_MARKERS = ("[FILE_START:", "[ROLE_MEMORY]", "[/ROLE_MEMORY]")


def _family_routes(config: dict, family: str):
    routes = config.get("role_model_routes", {})
    for role, entries in (routes.items() if isinstance(routes, dict) else ()):
        if family_of(role) == family and isinstance(entries, list):
            yield from entries


def family_budget(config: dict, family: str) -> int:
    """Tightest budget over the backends a family routes to; unknown backends are conservative."""
    fallback = min(MEMORY_CHAR_BUDGET.values())
    budgets = [
        MEMORY_CHAR_BUDGET.get(entry[0], fallback)
        for entry in _family_routes(config, family)
        if isinstance(entry, (list, tuple)) and entry and isinstance(entry[0], str)
    ]
    return min(budgets, default=fallback)


def known_families(config: dict) -> list[str]:
    routes = config.get("role_model_routes", {})
    roles = routes if isinstance(routes, dict) else {}
    families = [*FAMILIES, *(family_of(role) for role in roles)]
    return list(dict.fromkeys(f for f in families if f is not None))


def decisions_for(orchestrator, family: str) -> list[tuple[int, str]]:
    return brain.read(
        orchestrator,
        "SELECT id, content FROM role_memories WHERE kind = 'decision'"
        " AND family IN (?, 'all') ORDER BY id",
        (family,),
    )


def _escape(text: str) -> str:
    for marker in _ESCAPED_MARKERS:
        text = text.replace(marker, "［" + marker[1:])
    return text


def render_block(decisions: list[str], lessons: list[str], expertise: list[str]) -> str:
    sections = (
        ("決定：", decisions),
        ("提醒（參考）：", lessons),
        ("經驗（參考）：", expertise),
    )
    lines = ["[ROLE_MEMORY]"]
    for title, items in sections:
        if items:
            lines.append(title)
            lines.extend(f"- {_escape(item)}" for item in items)
    if len(lines) == 1:
        return ""
    return "\n".join([*lines, "[/ROLE_MEMORY]"])


def system_prompt_for(orchestrator, role: str, system_prompt: str | None) -> str | None:
    """The system prompt of one call: ponytail first, then the family's owner decisions."""
    config = orchestrator.config
    prompt = inject_ponytail_prompt(
        system_prompt, config.get("use_ponytail", False), role
    )
    family = family_of(role)
    if config.get("role_memory_enabled", True) is False or family is None:
        return prompt
    decisions = decisions_for(orchestrator, family)
    if not decisions:
        return prompt
    block = render_block([content for _, content in decisions], [], [])
    return f"{prompt}\n\n{block}" if prompt else block


def decision_overflow(
    orchestrator, family: str, text: str, replace_id: int | None = None
) -> str | None:
    """A message when the decision would not fit some family's budget, else None."""
    config = orchestrator.config
    targets = (
        [name for name in known_families(config) if name != "all"]
        if family == "all"
        else [family]
    )
    for target in targets:
        kept = [
            c
            for row_id, c in decisions_for(orchestrator, target)
            if row_id != replace_id
        ]
        used = len(render_block([*kept, text], [], []))
        limit = family_budget(config, target)
        if used > limit:
            return f"Decision too long for {target}: {used} > {limit} characters."
    return None


def sync_fts(orchestrator) -> None:
    """Rebuild the external-content FTS index so it never drifts from role_memories."""
    if brain.trigram_available(orchestrator):
        brain.write(
            orchestrator,
            "INSERT INTO role_memories_fts(role_memories_fts) VALUES('rebuild')",
        )


def write_owner_memory(orchestrator, family: str, kind: str, text: str) -> int | None:
    now = time.time()
    memory_id = brain.write(
        orchestrator,
        "INSERT INTO role_memories (family, kind, content, status, source,"
        " created_at, updated_at) VALUES (?, ?, ?, 'active', 'owner', ?, ?)",
        (family, kind, text, now, now),
    )
    if memory_id is not None:
        sync_fts(orchestrator)
    return memory_id
