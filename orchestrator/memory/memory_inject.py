"""Role memory injection: owner decisions, and learned memories after the baseline,
go into the system prompt of every backend."""

from __future__ import annotations

import json
import re
import time
from collections.abc import Iterable, Iterator, Mapping
from typing import TYPE_CHECKING, Any

from orchestrator.memory import brain, role_memory
from orchestrator.memory.role_memory import FAMILIES, family_of
from orchestrator.roles.base_agent import inject_ponytail_prompt

if TYPE_CHECKING:
    from orchestrator.core.state import AgentOrchestrator

MemoryRow = tuple[Any, ...]

# Characters of the [ROLE_MEMORY] block each backend can carry; the tightest route wins.
MEMORY_CHAR_BUDGET = {"ollama": 2000, "codex": 6000, "agy": 6000}
MAX_LESSONS = 3
MAX_TRIAL_LESSONS = 1
MIN_EXPERTISE_TERM_HITS = 2
MAX_EXPERTISE_BM25 = -1e-6
_ESCAPED_MARKERS = ("[FILE_START:", "[ROLE_MEMORY]", "[/ROLE_MEMORY]")
_STOPWORDS = frozenset(
    {
        "about",
        "after",
        "all",
        "also",
        "and",
        "any",
        "are",
        "been",
        "before",
        "being",
        "but",
        "can",
        "could",
        "did",
        "does",
        "done",
        "each",
        "for",
        "from",
        "had",
        "has",
        "have",
        "how",
        "into",
        "just",
        "make",
        "more",
        "most",
        "must",
        "not",
        "only",
        "onto",
        "other",
        "over",
        "shall",
        "should",
        "some",
        "such",
        "than",
        "that",
        "the",
        "their",
        "them",
        "then",
        "there",
        "these",
        "they",
        "this",
        "those",
        "under",
        "use",
        "used",
        "using",
        "very",
        "was",
        "were",
        "what",
        "when",
        "where",
        "which",
        "who",
        "why",
        "will",
        "with",
        "would",
        "you",
        "your",
    }
)


def _family_routes(config: Mapping[str, Any], family: str) -> Iterator[Any]:
    routes = config.get("role_model_routes", {})
    for role, entries in (routes.items() if isinstance(routes, dict) else ()):
        if family_of(role) == family and isinstance(entries, list):
            yield from entries


def family_budget(config: Mapping[str, Any], family: str) -> int:
    """Tightest budget over the backends a family routes to; unknown backends are conservative."""
    fallback = min(MEMORY_CHAR_BUDGET.values())
    budgets = [
        MEMORY_CHAR_BUDGET.get(entry[0], fallback)
        for entry in _family_routes(config, family)
        if isinstance(entry, (list, tuple)) and entry and isinstance(entry[0], str)
    ]
    return min(budgets, default=fallback)


def known_families(config: Mapping[str, Any]) -> list[str]:
    routes = config.get("role_model_routes", {})
    roles = routes if isinstance(routes, dict) else {}
    families = [*FAMILIES, *(family_of(role) for role in roles)]
    return list(dict.fromkeys(f for f in families if f is not None))


def decisions_for(
    orchestrator: AgentOrchestrator, family: str
) -> list[tuple[int, str]]:
    rows = brain.read(
        orchestrator,
        "SELECT id, content FROM role_memories WHERE kind = 'decision'"
        " AND family IN (?, 'all') ORDER BY id",
        (family,),
    )
    return [(int(row[0]), str(row[1])) for row in rows]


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


def system_prompt_for(
    orchestrator: AgentOrchestrator, role: str, system_prompt: str | None
) -> str | None:
    """The system prompt of one call: ponytail first, then the family's role memory."""
    config = orchestrator.config
    prompt = inject_ponytail_prompt(
        system_prompt, bool(config.get("use_ponytail", False)), role
    )
    family = family_of(role)
    if config.get("role_memory_enabled", True) is False or family is None:
        return prompt
    decisions = [content for _, content in decisions_for(orchestrator, family)]
    lessons: list[MemoryRow] = []
    expertise: list[MemoryRow] = []
    if orchestrator.state.get("run_id") and role_memory.learned_enabled(orchestrator):
        lessons, expertise = _learned(orchestrator, family)
        lessons, expertise = _fit(orchestrator, family, decisions, lessons, expertise)
        _record_injections(orchestrator, [row[0] for row in (*lessons, *expertise)])
    block = render_block(
        decisions, [row[1] for row in lessons], [row[1] for row in expertise]
    )
    if not block:
        return prompt
    return f"{prompt}\n\n{block}" if prompt else block


def _active_task(state: Mapping[str, Any]) -> dict[str, Any] | None:
    active = state.get("active_task_id")
    for task in state.get("tasks") or ():
        if isinstance(task, dict) and active and task.get("id") == active:
            return task
    return None


def _attempt_key(orch: AgentOrchestrator) -> tuple[str, Any, int]:
    return (
        str(orch.ai_dir),
        orch.state.get("run_id"),
        int(orch.state.get("run_attempt", 1)),
    )


def _retry_keys(orch: AgentOrchestrator) -> set[str]:
    rows = brain.read(
        orch,
        "SELECT key FROM memory_events WHERE ai_dir = ? AND run_id = ? AND attempt = ?"
        " AND event_type IN ('test_failed', 'dev_error')",
        _attempt_key(orch),
    )
    return {row[0] for row in rows if row[0]}


def _trigger_files(raw: Any) -> set[str]:
    try:
        files = json.loads(raw or "[]")
    except ValueError:
        return set()
    return (
        {f for f in files if isinstance(f, str)} if isinstance(files, list) else set()
    )


def _lessons(
    orch: AgentOrchestrator, family: str, files: set[str], retry: set[str]
) -> list[MemoryRow]:
    """(id, content, status, created_at) of at most MAX_LESSONS lessons, one trial at most."""
    rows = brain.read(
        orch,
        "SELECT id, content, status, created_at, trigger_key, trigger_files"
        " FROM role_memories WHERE kind = 'lesson' AND family = ?"
        " AND status IN ('active', 'trial') ORDER BY created_at, id",
        (family,),
    )
    matching = [
        row for row in rows if row[4] in retry or _trigger_files(row[5]) & files
    ]
    matching.sort(key=lambda row: (row[4] not in retry, row[3], row[0]))
    chosen: list[MemoryRow] = []
    for row in matching:
        trials = sum(item[2] == "trial" for item in chosen)
        if row[2] == "trial" and trials >= MAX_TRIAL_LESSONS:
            continue
        chosen.append(row[:4])
    return chosen[:MAX_LESSONS]


def _task_text(
    orch: AgentOrchestrator, family: str, task: Mapping[str, Any] | None
) -> str:
    if family == "developer" and task:
        return str(task.get("description") or "")
    path = orch.request_path
    return path.read_text(encoding="utf-8") if path.is_file() else ""


def _expertise_terms(text: str, files: Iterable[str]) -> list[str]:
    """Query terms filtered for stopwords so generic prose does not hit expertise."""
    # Lazy import: memory_retro imports this module.
    from orchestrator.memory.memory_retro import query_terms

    return [term for term in query_terms(text, files) if term not in _STOPWORDS]


def _matching_term_count(content: str, terms: list[str]) -> int:
    lowered = content.lower()
    tokens = set(re.findall(r"[A-Za-z0-9_]{3,}", lowered))
    return sum(
        (term in tokens if term.isascii() else term in lowered) for term in terms
    )


def _expertise(
    orch: AgentOrchestrator, family: str, text: str, files: Iterable[str]
) -> MemoryRow | None:
    terms = _expertise_terms(text, files)
    if len(terms) < MIN_EXPERTISE_TERM_HITS:
        return None
    columns = "m.id, m.content, m.status, m.created_at"
    filters = (
        "m.kind = 'expertise' AND m.family IN (?, 'all')"
        " AND m.status IN ('active', 'trial')"
    )
    if brain.trigram_available(orch):
        match = " OR ".join('"' + term.replace('"', '""') + '"' for term in terms)
        rows = brain.read(
            orch,
            f"SELECT {columns}, bm25(role_memories_fts) FROM role_memories_fts"
            " JOIN role_memories m ON m.id = role_memories_fts.rowid"
            f" WHERE role_memories_fts MATCH ? AND {filters}"
            " ORDER BY bm25(role_memories_fts) LIMIT 10",
            (match, family),
        )
        for row in rows:
            score = row[4]
            if (
                score is not None
                and float(score) <= MAX_EXPERTISE_BM25
                and _matching_term_count(row[1], terms) >= MIN_EXPERTISE_TERM_HITS
            ):
                return row[:4]
        return None
    likes = " OR ".join("m.content LIKE ?" for _ in terms)
    rows = brain.read(
        orch,
        f"SELECT {columns} FROM role_memories m WHERE ({likes}) AND {filters}"
        " ORDER BY m.id LIMIT 20",
        (*(f"%{term}%" for term in terms), family),
    )
    for row in rows:
        if _matching_term_count(row[1], terms) >= MIN_EXPERTISE_TERM_HITS:
            return row
    return None


def _learned(
    orch: AgentOrchestrator, family: str
) -> tuple[list[MemoryRow], list[MemoryRow]]:
    task = _active_task(orch.state)
    files = set(task.get("target_files") or ()) if task else set()
    lessons = _lessons(orch, family, files, _retry_keys(orch))
    found = _expertise(orch, family, _task_text(orch, family, task), sorted(files))
    return lessons, [found] if found else []


def _drop_order(
    lessons: list[MemoryRow], expertise: list[MemoryRow]
) -> list[MemoryRow]:
    """Expertise first, then trial lessons newest first, then active lessons newest first."""
    newest = sorted(lessons, key=lambda row: (row[3], row[0]), reverse=True)
    trial = [row for row in newest if row[2] == "trial"]
    return [*expertise, *trial, *(row for row in newest if row[2] != "trial")]


def _fit(
    orch: AgentOrchestrator,
    family: str,
    decisions: list[str],
    lessons: list[MemoryRow],
    expertise: list[MemoryRow],
) -> tuple[list[MemoryRow], list[MemoryRow]]:
    """Leave out learned memories until the block fits the family budget."""
    budget = family_budget(orch.config, family)
    dropped: set[int] = set()

    def kept(rows: list[MemoryRow]) -> list[MemoryRow]:
        return [row for row in rows if row[0] not in dropped]

    def size() -> int:
        contents = ([r[1] for r in kept(rows)] for rows in (lessons, expertise))
        return len(render_block(decisions, *contents))

    for row in _drop_order(lessons, expertise):
        if size() <= budget:
            break
        dropped.add(row[0])
        _report_dropped(orch, family, row[0], budget)
    return kept(lessons), kept(expertise)


def _report_dropped(
    orch: AgentOrchestrator, family: str, memory_id: int, budget: int
) -> None:
    from orchestrator.core.log import log_warning

    log_warning(
        f"Role memory #{memory_id} for {family} did not fit the {budget}-character"
        " budget; left out of the prompt."
    )
    seen = brain.read(
        orch,
        "SELECT 1 FROM memory_events WHERE ai_dir = ? AND run_id = ? AND attempt = ?"
        " AND event_type = 'memory_dropped' AND key = ?",
        (*_attempt_key(orch), str(memory_id)),
    )
    if not seen:
        role_memory.record_event(
            orch,
            family,
            "memory_dropped",
            key=str(memory_id),
            detail=f"did not fit the {budget}-character budget",
        )


def _record_injections(orch: AgentOrchestrator, memory_ids: list[int]) -> None:
    for memory_id in memory_ids:
        brain.write(
            orch,
            "INSERT OR IGNORE INTO memory_injections (ai_dir, run_id, attempt,"
            " memory_id, first_seq) VALUES (?, ?, ?, ?,"
            " (SELECT COALESCE(MAX(seq), 0) FROM memory_events))",
            (*_attempt_key(orch), memory_id),
        )


def decision_overflow(
    orchestrator: AgentOrchestrator,
    family: str,
    text: str,
    replace_id: int | None = None,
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


def sync_fts(orchestrator: AgentOrchestrator) -> None:
    """Rebuild the external-content FTS index so it never drifts from role_memories."""
    if brain.trigram_available(orchestrator):
        brain.write(
            orchestrator,
            "INSERT INTO role_memories_fts(role_memories_fts) VALUES('rebuild')",
        )


def write_owner_memory(
    orchestrator: AgentOrchestrator, family: str, kind: str, text: str
) -> int | None:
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
