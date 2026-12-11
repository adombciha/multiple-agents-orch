"""Handlers of the `brain` subcommands; each takes (orchestrator, args) and returns None or 1."""

from __future__ import annotations

import argparse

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


HANDLERS = {"search": search, "prune": prune, "report": report}
