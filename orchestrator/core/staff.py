"""Staff promotion records, see docs/designs/staff-promotion.md."""

from __future__ import annotations

import json
from pathlib import Path

from orchestrator.core import brain, scoring

FROM_ROLE = {
    "developer_middle": "developer_junior",
    "developer_senior": "developer_middle",
}
CONFIG_KEYS = scoring.ROUTING_KEYS + ("fixed_route_order",)
_SELECT = (
    "SELECT id, ai_dir, role, model, from_role, config_before, config_after,"
    " applied_at, reverted_at FROM staff_promotions"
)


def snapshot(path: Path, role: str) -> dict:
    """`role`'s routing entries as the config file on disk has them now."""
    data = json.loads(path.read_text(encoding="utf-8"))
    values = {
        key: data[key][role] if role in data.get(key, {}) else {"absent": True}
        for key in scoring.ROUTING_KEYS
    }
    values["fixed_route_order"] = role in data.get("fixed_route_order", [])
    values["present_keys"] = sorted(key for key in CONFIG_KEYS if key in data)
    return values


def promotion_values(orchestrator, role: str, model: str) -> dict:
    """The snapshot-shaped values that staff `role` with the ollama `model`."""
    routes = orchestrator.config.get("role_model_routes", {}).get(role, [])
    return {
        "backends": "ollama",
        "role_model_backends": "ollama",
        "role_model_tiers": [model],
        "role_model_routes": [
            ["ollama", model],
            *(list(route) for route in routes if route[0] != "ollama"),
        ],
        "fixed_route_order": True,
        "present_keys": sorted(CONFIG_KEYS),
    }


def _select(orchestrator, clause: str, params: tuple = ()) -> list[tuple]:
    # strict: an unreadable table must not look like "no promotions".
    return brain.read(orchestrator, f"{_SELECT} {clause}", params, strict=True)


def active_promotion(orchestrator, role: str) -> tuple | None:
    rows = _select(
        orchestrator,
        "WHERE ai_dir=? AND role=? AND reverted_at IS NULL",
        (str(orchestrator.ai_dir), role),
    )
    return rows[0] if rows else None


def promotion_list(orchestrator) -> list[tuple]:
    return _select(orchestrator, "ORDER BY id DESC")


def promotion_by_id(orchestrator, promotion_id: int) -> tuple | None:
    rows = _select(orchestrator, "WHERE id=?", (promotion_id,))
    return rows[0] if rows else None
