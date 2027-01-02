from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Mapping
from contextlib import suppress
from copy import deepcopy
from pathlib import Path
from typing import TYPE_CHECKING, Any

from orchestrator.core.config import merge_defaults
from orchestrator.core.types import OrchestratorConfig

if TYPE_CHECKING:
    from orchestrator.core.state import AgentOrchestrator

WEIGHT_MIN = 0.2
WEIGHT_MAX = 3.0
ALPHA = 0.3
EVENT_SCALE = 0.1
ROUTING_KEYS = (
    "backends",
    "role_model_backends",
    "role_model_tiers",
    "role_model_routes",
)


def clamp(value: float, lo: float = WEIGHT_MIN, hi: float = WEIGHT_MAX) -> float:
    return max(lo, min(hi, value))


def _ewma_update(current: float, score: float) -> float:
    target = current + score * EVENT_SCALE
    return clamp((1 - ALPHA) * current + ALPHA * target)


def _write_atomic(path: Path, text: str) -> None:
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            delete=False,
        ) as handle:
            temporary = Path(handle.name)
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            with suppress(OSError):
                temporary.unlink(missing_ok=True)


def _config_changes(old: Mapping[str, Any], new: Mapping[str, Any]) -> dict[str, Any]:
    """Nested keys of `new` that are missing from `old` or differ from it."""
    changes: dict[str, Any] = {}
    for key, value in new.items():
        if isinstance(value, dict) and isinstance(old.get(key), dict):
            nested = _config_changes(old[key], value)
            if nested:
                changes[key] = nested
        elif key not in old or old[key] != value:
            changes[key] = value
    return changes


def write_config_changes(path: Path, changes: Mapping[str, Any]) -> None:
    """Add `changes` to the config file as it is on disk now.

    Writing the merged in-memory config instead would freeze defaults into the
    file (breaking the backends.developer/qa shortcut) and undo owner edits.
    """
    on_disk = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    text = json.dumps(
        merge_defaults(on_disk, changes),
        indent=2,
        ensure_ascii=False,
        allow_nan=False,
    )
    _write_atomic(path, text)


def restore_config_keys(path: Path, role: str, values: Mapping[str, Any]) -> None:
    """Set or delete `role`'s routing entries on disk, as recorded in `values`.

    Unlike write_config_changes this can delete keys, and never merges defaults.
    """
    data = json.loads(path.read_text(encoding="utf-8"))
    for key in ROUTING_KEYS:
        if values[key] == {"absent": True}:
            data.get(key, {}).pop(role, None)
        else:
            data.setdefault(key, {})[role] = values[key]
    order = data.get("fixed_route_order", [])
    if not values["fixed_route_order"] and role in order:
        data["fixed_route_order"] = [name for name in order if name != role]
    elif values["fixed_route_order"] and role not in order:
        data["fixed_route_order"] = [*order, role]
    for key in (*ROUTING_KEYS, "fixed_route_order"):
        if key not in values["present_keys"] and data.get(key) in ({}, []):
            del data[key]
    _write_atomic(path, json.dumps(data, indent=2, ensure_ascii=False, allow_nan=False))


def _save_config(orchestrator: AgentOrchestrator, config: OrchestratorConfig) -> None:
    """Publish the staged configuration only after its atomic disk replacement."""
    with orchestrator.execution_lock():
        write_config_changes(
            orchestrator.config_path, _config_changes(orchestrator.config, config)
        )
        orchestrator.config = config


def get_weight(config: Mapping[str, Any], role: str, level: str) -> float:
    """Internal staff trust weight for a role/level (e.g. role='rd'|'qa')."""
    return float(config.get("worker_weights", {}).get(role, {}).get(level, 1.0))


def record_staff_event(
    orchestrator: AgentOrchestrator, role: str, level: str, score: float
) -> float:
    """Update an internal staff member's trust weight (ollama-backed roles only)."""
    config = deepcopy(orchestrator.config)
    weights = config.setdefault("worker_weights", {}).setdefault(role, {})
    updated = round(_ewma_update(float(weights.get(level, 1.0)), score), 3)
    weights[level] = updated
    _save_config(orchestrator, config)
    return updated


def get_vendor_rating(
    config: Mapping[str, Any], backend: str, model: str | None
) -> float:
    key = f"{backend}/{model or 'unknown'}"
    return float(config.get("vendor_scores", {}).get(key, {}).get("rating", 1.0))


def record_vendor_event(
    orchestrator: AgentOrchestrator, backend: str, model: str | None, score: float
) -> float:
    """Update a paid vendor's scorecard rating; internal staff (ollama) never lands here."""
    key = f"{backend}/{model or 'unknown'}"
    config = deepcopy(orchestrator.config)
    vendors = config.setdefault("vendor_scores", {})
    entry = vendors.setdefault(key, {"rating": 1.0, "jobs": 0, "failures": 0})
    updated = round(_ewma_update(float(entry.get("rating", 1.0)), score), 3)
    entry["rating"] = updated
    entry["jobs"] = int(entry.get("jobs", 0)) + 1
    if score < 0:
        entry["failures"] = int(entry.get("failures", 0)) + 1
    _save_config(orchestrator, config)
    return updated


def record_event(
    orchestrator: AgentOrchestrator,
    role: str,
    level: str,
    backend: str,
    model: str | None,
    score: float,
) -> float:
    """Route a performance event to the internal staff weight or the vendor scorecard.

    Whether a (role, level) counts as staff or vendor for this event depends on which
    physical backend actually delivered it, not the role's default configuration.
    """
    if backend == "ollama":
        return record_staff_event(orchestrator, role, level, score)
    return record_vendor_event(orchestrator, backend, model, score)


def record_worker_event(
    orchestrator: AgentOrchestrator,
    kind: str,
    level: str,
    backend: str,
    worker_role: str,
    score: float,
) -> float:
    """Score a worker; look up the vendor model only when a vendor delivered."""
    model = (
        None
        if backend == "ollama"
        else orchestrator.get_active_model_for_role(worker_role, backend)
    )
    return record_event(orchestrator, kind, level, backend, model, score)
