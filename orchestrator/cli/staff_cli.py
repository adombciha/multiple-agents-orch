"""The `staff` subcommands: promote, revert and report."""

from __future__ import annotations

import argparse
import json
import time
from collections.abc import Callable, Collection, Mapping
from typing import TYPE_CHECKING, Any

from orchestrator.backends import ollama_client
from orchestrator.core.log import log_error, log_success, log_warning
from orchestrator.memory import brain
from orchestrator.staff import scoring, staff

if TYPE_CHECKING:
    from orchestrator.core.state import AgentOrchestrator


def _full_name(installed: Collection[str], model: str) -> str:
    """The installed model a name cut to staff.MODEL_CHARS (as task results and
    the report's promote command keep it) stands for, when exactly one matches."""
    if model in installed or len(model) != staff.MODEL_CHARS:
        return model
    matches = [name for name in installed if name[: staff.MODEL_CHARS] == model]
    return matches[0] if len(matches) == 1 else model


def _ready_model(orchestrator: AgentOrchestrator, model: str) -> str | None:
    """The full installed name of `model` when it can chat, else None (logged)."""
    installed = ollama_client.discover_installed_ollama_models(
        orchestrator, force_refresh=True
    )
    if not installed:
        log_error("Cannot reach Ollama (or it has no installed models).")
        return None
    model = _full_name(installed, model)
    chat_models = ollama_client.discover_ollama_chat_models(
        orchestrator, force_refresh=True, only=[model]
    )
    if model not in chat_models:
        log_error(f"Ollama model '{model}' is not installed or cannot chat.")
        return None
    return model


def _record(
    orchestrator: AgentOrchestrator,
    role: str,
    model: str,
    before: Mapping[str, Any],
    after: Mapping[str, Any],
) -> int | None:
    return brain.write(
        orchestrator,
        "INSERT INTO staff_promotions (ai_dir, role, model, from_role,"
        " config_before, config_after, applied_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            str(orchestrator.ai_dir),
            role,
            model,
            staff.FROM_ROLE[role],
            json.dumps(before),
            json.dumps(after),
            time.time(),
        ),
    )


def _apply(
    orchestrator: AgentOrchestrator, role: str, row_id: int, values: Mapping[str, Any]
) -> int:
    try:
        scoring.restore_config_keys(orchestrator.config_path, role, values)
    except (OSError, ValueError) as error:
        log_error(f"Could not write {orchestrator.config_path}: {error}")
        sql = "DELETE FROM staff_promotions WHERE id=?"
        if brain.write(orchestrator, sql, (row_id,)) is None:
            log_error(
                f"Promotion #{row_id} is still recorded; clear it with "
                f"python3 orchestrator.py staff revert {row_id} --force"
            )
        return 1
    log_success(
        f"Promotion #{row_id} applied. Undo with: "
        f"python3 orchestrator.py staff revert {row_id}"
    )
    return 0


def _warn_if_not_candidate(
    orchestrator: AgentOrchestrator, role: str, model: str
) -> None:
    results = staff.load_results(orchestrator)[0]
    found = staff.candidates(orchestrator, results)
    names = {c["model"] for c in found if c["role"] == role}
    if model[: staff.MODEL_CHARS] not in names:
        log_warning(
            f"{model} is not on the candidate list for {role}; applying anyway."
        )


def promote(orchestrator: AgentOrchestrator, args: argparse.Namespace) -> int:
    role = args.role
    model = _ready_model(orchestrator, args.model)
    if model is None:
        return 1
    active = staff.active_promotion(orchestrator, role)
    if active is not None:
        log_error(f"{role} already has the active promotion #{active[0]}.")
        return 1
    if orchestrator.get_backend(role) == "ollama":
        log_warning(
            f"{role} is already staffed by ollama; this promotion will not raise "
            "the staff share."
        )
    try:
        before = staff.snapshot(orchestrator.config_path, role)
    except (OSError, ValueError) as error:
        log_error(f"Could not read {orchestrator.config_path}: {error}")
        return 1
    _warn_if_not_candidate(orchestrator, role, model)
    after = staff.promotion_values(orchestrator, role, model)
    row_id = _record(orchestrator, role, model, before, after)
    if row_id is None:
        return 1
    return _apply(orchestrator, role, row_id, after)


def _revertible(
    orchestrator: AgentOrchestrator, promotion_id: int
) -> tuple[Any, ...] | None:
    """The row `revert` may act on; logs why and returns None otherwise."""
    row = staff.promotion_by_id(orchestrator, promotion_id)
    if row is None:
        log_error(f"No staff promotion #{promotion_id}.")
    elif row[8] is not None:
        log_error(f"Staff promotion #{promotion_id} is already reverted.")
    elif row[1] != str(orchestrator.ai_dir):
        log_error(f"Staff promotion #{promotion_id} belongs to {row[1]}.")
    else:
        return row
    return None


def _refuse_changed(
    promotion_id: int, current: Mapping[str, Any], after: Mapping[str, Any]
) -> int:
    log_error(f"The config changed since promotion #{promotion_id}:")
    for key, value in after.items():
        if current.get(key) != value:
            print(
                f" - {key}: now {json.dumps(current.get(key))}, "
                f"promoted {json.dumps(value)}"
            )
    print("Add --force to write the pre-promotion values back anyway.")
    return 1


def _mark_reverted(orchestrator: AgentOrchestrator, promotion_id: int) -> bool:
    written = brain.write(
        orchestrator,
        "UPDATE staff_promotions SET reverted_at=?"
        " WHERE id=? AND ai_dir=? AND reverted_at IS NULL",
        (time.time(), promotion_id, str(orchestrator.ai_dir)),
    )
    if written is None:
        return False
    row = staff.promotion_by_id(orchestrator, promotion_id)
    return row is not None and row[8] is not None


def revert(orchestrator: AgentOrchestrator, args: argparse.Namespace) -> int:
    row = _revertible(orchestrator, args.id)
    if row is None:
        return 1
    role, path = row[2], orchestrator.config_path
    before, after = json.loads(row[5]), json.loads(row[6])
    try:
        current = staff.snapshot(path, role)
        if current != after and not args.force:
            return _refuse_changed(args.id, current, after)
        scoring.restore_config_keys(path, role, before)
    except (OSError, ValueError) as error:
        log_error(f"Could not revert {path}: {error}")
        return 1
    if _mark_reverted(orchestrator, args.id):
        log_success(f"Promotion #{args.id} reverted.")
        return 0
    log_error(f"Could not record that promotion #{args.id} was reverted.")
    try:
        # `current`, not `after`: with --force a failed revert keeps owner edits.
        scoring.restore_config_keys(path, role, current)
    except (OSError, ValueError) as error:
        log_error(f"Could not put {path} back; it holds the reverted values: {error}")
    return 1


def report(orchestrator: AgentOrchestrator, args: argparse.Namespace) -> int:
    try:
        print(staff.render_report(orchestrator, check_installed=True))
    except (RuntimeError, OSError, ValueError) as error:
        # unlocked command: main() does not catch it
        log_error(str(error))
        return 1
    return 0


HANDLERS: dict[str, Callable[[AgentOrchestrator, argparse.Namespace], int]] = {
    "report": report,
    "promote": promote,
    "revert": revert,
}
