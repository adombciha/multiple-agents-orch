"""Handlers of the `brain` subcommands; each takes (orchestrator, args) and returns None or 1."""

from __future__ import annotations

import argparse
import json

from orchestrator.core import brain, memory_report
from orchestrator.core.state import log_error, log_success


def search(orchestrator, args: argparse.Namespace) -> int | None:
    results = brain.recall(orchestrator, args.query, limit=10)
    if not results:
        print("No matching memories.")
    for item in results:
        print(f"- {item}\n")
    return None


def prune(orchestrator, args: argparse.Namespace) -> int | None:
    deleted = brain.prune(orchestrator, keep_last=args.keep)
    log_success(f"Pruned {deleted} old memories; kept the most recent {args.keep}.")
    return None


def report(orchestrator, args: argparse.Namespace) -> int | None:
    if args.runs < 1:
        log_error("--runs must be at least 1.")
        return 1
    print(memory_report.render(orchestrator, runs=args.runs))
    return None


_LIST_CONTENT_CHARS = 80


def list_memories(orchestrator, args: argparse.Namespace) -> int | None:
    filters = [("family", args.role), ("kind", args.kind), ("status", args.status)]
    clauses = [f"{column} = ?" for column, value in filters if value]
    params = tuple(value for _, value in filters if value)
    if not (args.status or args.all):
        clauses.append("status != 'retired'")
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


def _print_source_events(orchestrator, raw: str) -> None:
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


def _print_injections(orchestrator, memory_id: int, family: str, trigger_key) -> None:
    rows = brain.read(
        orchestrator,
        "SELECT ai_dir, run_id, attempt, first_seq FROM memory_injections"
        " WHERE memory_id = ? ORDER BY run_id, attempt",
        (memory_id,),
    )
    if not rows:
        print("Injections: none")
        return
    print("Injections (helped/not_helped are judged and written in step 11):")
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


def show(orchestrator, args: argparse.Namespace) -> int | None:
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


HANDLERS = {
    "search": search,
    "prune": prune,
    "report": report,
    "list": list_memories,
    "show": show,
}
