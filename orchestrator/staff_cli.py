"""The `staff` subcommands: promote, revert and report."""

from __future__ import annotations

import json
import time
from datetime import datetime

from orchestrator.core import backends, brain, scoring, staff
from orchestrator.core.state import log_error, log_success, log_warning


def _model_ready(orchestrator, model: str) -> bool:
    if not backends.discover_installed_ollama_models(orchestrator, force_refresh=True):
        log_error("Cannot reach Ollama (or it has no installed models).")
        return False
    chat_models = backends.discover_ollama_chat_models(
        orchestrator, force_refresh=True, only=[model]
    )
    if model not in chat_models:
        log_error(f"Ollama model '{model}' is not installed or cannot chat.")
        return False
    return True


def _record(orchestrator, role: str, model: str, before: dict, after: dict):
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


def _apply(orchestrator, role: str, row_id: int, values: dict) -> int:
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


def promote(orchestrator, args) -> int:
    role, model = args.role, args.model
    if not _model_ready(orchestrator, model):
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
    after = staff.promotion_values(orchestrator, role, model)
    row_id = _record(orchestrator, role, model, before, after)
    if row_id is None:
        return 1
    return _apply(orchestrator, role, row_id, after)


def _revertible(orchestrator, promotion_id: int) -> tuple | None:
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


def _refuse_changed(promotion_id: int, current: dict, after: dict) -> int:
    log_error(f"The config changed since promotion #{promotion_id}:")
    for key, value in after.items():
        if current.get(key) != value:
            print(
                f" - {key}: now {json.dumps(current.get(key))}, "
                f"promoted {json.dumps(value)}"
            )
    print("Add --force to write the pre-promotion values back anyway.")
    return 1


def _mark_reverted(orchestrator, promotion_id: int) -> bool:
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


def revert(orchestrator, args) -> int:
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


def _when(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp).isoformat(timespec="seconds")


def report(orchestrator, args) -> int:
    try:
        rows = staff.promotion_list(orchestrator)
    except RuntimeError as error:  # unlocked command: main() does not catch it
        log_error(str(error))
        return 1
    if not rows:
        print("No staff promotions recorded.")
    for row_id, ai_dir, role, model, _, _, _, applied_at, reverted_at in rows:
        status = "active" if reverted_at is None else f"reverted {_when(reverted_at)}"
        print(f"#{row_id} {ai_dir} {role} {model} {_when(applied_at)} {status}")
    return 0


HANDLERS = {"report": report, "promote": promote, "revert": revert}
