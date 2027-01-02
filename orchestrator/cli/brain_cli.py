"""Handlers of the `brain` subcommands; each takes (orchestrator, args) and returns None or 1."""

from __future__ import annotations

import argparse
import json
import time
from collections.abc import Callable
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast

from orchestrator.core.log import log_error, log_success
from orchestrator.memory import brain, memory_inject, memory_report

if TYPE_CHECKING:
    from orchestrator.core.state import AgentOrchestrator


def search(orchestrator: AgentOrchestrator, args: argparse.Namespace) -> int | None:
    results = brain.recall(orchestrator, args.query, limit=10)
    if not results:
        print("No matching memories.")
    for item in results:
        print(f"- {item}\n")
    return None


def prune(orchestrator: AgentOrchestrator, args: argparse.Namespace) -> int | None:
    deleted = brain.prune(orchestrator, keep_last=args.keep)
    log_success(f"Pruned {deleted} old memories; kept the most recent {args.keep}.")
    return None


def report(orchestrator: AgentOrchestrator, args: argparse.Namespace) -> int | None:
    if args.runs < 1:
        log_error("--runs must be at least 1.")
        return 1
    print(memory_report.render(orchestrator, runs=args.runs))
    return None


_LIST_CONTENT_CHARS = 80


def list_memories(
    orchestrator: AgentOrchestrator, args: argparse.Namespace
) -> int | None:
    filters = [("family", args.role), ("kind", args.kind), ("status", args.status)]
    clauses = [f"{column} = ?" for column, value in filters if value]
    params = tuple(value for _, value in filters if value)
    if not (args.status or args.all):
        clauses.append("status != 'retired'")
    if getattr(args, "enforceable", False):
        clauses.append(
            "status = 'active' AND kind = 'lesson' AND trigger_key IS NOT NULL"
        )
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = brain.read(
        orchestrator,
        "SELECT id, family, kind, status, injected_attempts, helped, not_helped,"
        f" content FROM role_memories{where} ORDER BY id",
        params,
    )
    if not rows:
        print("No role memories.")
    for mem_id, family, kind, status, injected, helped, not_helped, content in rows:
        text = " ".join(content.split())[:_LIST_CONTENT_CHARS]
        print(
            f"#{mem_id} {family} {kind} {status} injected={injected}"
            f" helped={helped} not_helped={not_helped} {text}"
        )
    return None


_SHOW_FIELDS = (
    "family, kind, status, content, trigger_kind, trigger_key, trigger_files,"
    " injected_attempts, helped, not_helped, source, source_events, retired_reason"
)


def _print_source_events(orchestrator: AgentOrchestrator, raw: str) -> None:
    print("Source events:")
    try:
        seqs = json.loads(raw)
    except ValueError:
        seqs = None
    if not isinstance(seqs, list) or not all(type(seq) is int for seq in seqs):
        print(f"  {raw}")
        return
    for seq in seqs:
        rows = brain.read(
            orchestrator,
            "SELECT run_id, attempt, family, event_type, key, detail"
            " FROM memory_events WHERE seq = ?",
            (seq,),
        )
        found = " | ".join(map(str, rows[0])) if rows else "missing"
        print(f"  seq {seq}: {found}")


def _print_injections(
    orchestrator: AgentOrchestrator,
    memory_id: int,
    family: str,
    trigger_key: str | None,
) -> None:
    rows = brain.read(
        orchestrator,
        "SELECT ai_dir, run_id, attempt, first_seq FROM memory_injections"
        " WHERE memory_id = ? ORDER BY run_id, attempt",
        (memory_id,),
    )
    if not rows:
        print("Injections: none")
        return
    print("Injections:")
    column, value = ("key", trigger_key) if trigger_key else ("family", family)
    for ai_dir, run_id, attempt, first_seq in rows:
        print(f"  {run_id}#{attempt} injected after seq {first_seq}")
        later = brain.read(
            orchestrator,
            "SELECT seq, event_type, key FROM memory_events WHERE ai_dir = ?"
            f" AND run_id = ? AND attempt = ? AND seq > ? AND {column} = ?"
            " ORDER BY seq",
            (ai_dir, run_id, attempt, first_seq, value),
        )
        for seq, event_type, key in later:
            print(f"    seq {seq} {event_type} {key}")


def show(orchestrator: AgentOrchestrator, args: argparse.Namespace) -> int | None:
    rows = brain.read(
        orchestrator,
        f"SELECT {_SHOW_FIELDS} FROM role_memories WHERE id = ?",
        (args.id,),
    )
    if not rows:
        log_error(f"No role memory with id {args.id}.")
        return 1
    family, kind, status, content, trigger_kind, trigger_key, trigger_files = rows[0][
        :7
    ]
    injected, helped, not_helped, source, source_events, retired = rows[0][7:]
    print(f"Role memory #{args.id}: {family} {kind} {status}")
    print(f"Content: {content}")
    print(f"Trigger: kind={trigger_kind} key={trigger_key} files={trigger_files}")
    print(f"injected={injected} helped={helped} not_helped={not_helped}")
    print(f"Source: {source}")
    print(f"Retired reason: {retired or '-'}")
    _print_source_events(orchestrator, source_events)
    _print_injections(orchestrator, args.id, family, trigger_key)
    return None


def _replace_memory(
    orchestrator: AgentOrchestrator, args: argparse.Namespace, text: str
) -> int | None:
    if args.role or args.kind:
        log_error("--replace cannot be combined with --role or --kind.")
        return 1
    rows = brain.read(
        orchestrator,
        "SELECT family, kind FROM role_memories WHERE id = ?",
        (args.replace,),
    )
    if not rows:
        log_error(f"No role memory with id {args.replace}.")
        return 1
    family, kind = rows[0]
    if kind == "decision":
        overflow = memory_inject.decision_overflow(
            orchestrator, family, text, replace_id=args.replace
        )
        if overflow:
            log_error(overflow)
            return 1
    updated = brain.write(
        orchestrator,
        "UPDATE role_memories SET content = ?, updated_at = ? WHERE id = ?",
        (text, time.time(), args.replace),
    )
    if updated is None:
        log_error("Could not update the role memory; see the warning above.")
        return 1
    memory_inject.sync_fts(orchestrator)
    log_success(f"Updated role memory #{args.replace}.")
    return None


def remember(orchestrator: AgentOrchestrator, args: argparse.Namespace) -> int | None:
    text = args.text.strip()
    if not text:
        log_error("The memory text must not be empty.")
        return 1
    if args.replace is not None:
        return _replace_memory(orchestrator, args, text)
    allowed = ["all", *memory_inject.known_families(orchestrator.config)]
    if args.role not in allowed:
        log_error(f"--role is required; use one of: {', '.join(allowed)}.")
        return 1
    kind = args.kind or "decision"
    if kind == "decision":
        overflow = memory_inject.decision_overflow(orchestrator, args.role, text)
        if overflow:
            log_error(overflow)
            return 1
    memory_id = memory_inject.write_owner_memory(orchestrator, args.role, kind, text)
    if memory_id is None:
        log_error("Could not save the role memory; see the warning above.")
        return 1
    log_success(f"Saved {args.role} {kind} as role memory #{memory_id}.")
    return None


def forget(orchestrator: AgentOrchestrator, args: argparse.Namespace) -> int | None:
    rows = brain.read(
        orchestrator, "SELECT kind FROM role_memories WHERE id = ?", (args.id,)
    )
    if not rows:
        log_error(f"No role memory with id {args.id}.")
        return 1
    if rows[0][0] == "decision":
        written = brain.write(
            orchestrator, "DELETE FROM role_memories WHERE id = ?", (args.id,)
        )
    else:
        written = brain.write(
            orchestrator,
            "UPDATE role_memories SET status = 'retired', retired_reason = 'owner',"
            " updated_at = ? WHERE id = ?",
            (time.time(), args.id),
        )
    if written is None:
        log_error("Could not change the role memory; see the warning above.")
        return 1
    memory_inject.sync_fts(orchestrator)
    log_success(f"Forgot role memory #{args.id}.")
    return None


def approve(orchestrator: AgentOrchestrator, args: argparse.Namespace) -> int | None:
    rows = brain.read(
        orchestrator, "SELECT status FROM role_memories WHERE id = ?", (args.id,)
    )
    if not rows:
        log_error(f"No role memory with id {args.id}.")
        return 1
    if rows[0][0] != "pending_approval":
        log_error(f"Role memory #{args.id} is not waiting for approval.")
        return 1
    written = brain.write(
        orchestrator,
        "UPDATE role_memories SET status = 'trial', updated_at = ? WHERE id = ?",
        (time.time(), args.id),
    )
    if written is None:
        log_error("Could not change the role memory; see the warning above.")
        return 1
    log_success(f"Approved role memory #{args.id}; it starts its trial.")
    return None


def restore(orchestrator: AgentOrchestrator, args: argparse.Namespace) -> int | None:
    rows = brain.read(
        orchestrator, "SELECT status FROM role_memories WHERE id = ?", (args.id,)
    )
    if not rows:
        log_error(f"No role memory with id {args.id}.")
        return 1
    if rows[0][0] != "retired":
        log_error(f"Role memory #{args.id} is not retired.")
        return 1
    written = brain.write(
        orchestrator,
        "UPDATE role_memories SET status = 'trial', injected_attempts = 0,"
        " helped = 0, not_helped = 0, retired_reason = NULL, updated_at = ?"
        " WHERE id = ?",
        (time.time(), args.id),
    )
    if written is None:
        log_error("Could not change the role memory; see the warning above.")
        return 1
    memory_inject.sync_fts(orchestrator)
    log_success(f"Restored role memory #{args.id}; it starts a new trial.")
    return None


def enforce_request_text(content: str) -> str:
    return f"Add a test or lint rule that prevents this: {content}"


def _brain_db_reader(orchestrator: AgentOrchestrator) -> AgentOrchestrator | None:
    """What brain.read needs, taken from config.json alone: load_config_and_state
    can rewrite state.json, and a refused enforce must change nothing."""
    config_path = orchestrator.config_path
    if not config_path.exists() and not orchestrator.state_path.exists():
        log_error(
            "Project not initialized. Please run 'python3 orchestrator.py init' first."
        )
        return None
    loaded = {}
    if config_path.exists():
        try:
            loaded = json.loads(config_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            log_error(f"Cannot read config.json: {error}")
            return None
    return cast(
        "AgentOrchestrator",
        SimpleNamespace(
            workspace=orchestrator.workspace,
            config={"brain_db": loaded.get("brain_db", "brain.db")},
        ),
    )


def enforce(orchestrator: AgentOrchestrator, args: argparse.Namespace) -> int | None:
    """Not in HANDLERS: `_cmd_brain` dispatches it before loading the state."""
    reader = _brain_db_reader(orchestrator)
    if reader is None:
        return 1
    rows = brain.read(
        reader,
        "SELECT kind, status, trigger_key, content FROM role_memories WHERE id = ?",
        (args.id,),
    )
    if not rows:
        log_error(f"No role memory with id {args.id}.")
        return 1
    kind, status, trigger_key, content = rows[0]
    if kind != "lesson" or status != "active" or not trigger_key:
        log_error(f"Role memory #{args.id} is not an active lesson with a trigger key.")
        return 1
    text = enforce_request_text(content)
    # Imported here because orchestrator.cli.main imports this module at module level.
    from orchestrator.cli.run_lifecycle import can_start_request, start_request

    if reason := can_start_request(orchestrator):
        print(f"Request not started: {reason}")
        print(text)
        return 1
    return None if start_request(orchestrator, text) else 1


HANDLERS: dict[str, Callable[[AgentOrchestrator, argparse.Namespace], int | None]] = {
    "search": search,
    "prune": prune,
    "report": report,
    "list": list_memories,
    "show": show,
    "remember": remember,
    "forget": forget,
    "approve": approve,
    "restore": restore,
}
