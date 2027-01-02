from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from orchestrator.backends import vendor_quota
from orchestrator.staff import scoring

if TYPE_CHECKING:
    from orchestrator.core.state import AgentOrchestrator

LEVELS = ("senior", "middle", "junior")
LEVEL_FALLBACK = {
    "senior": ("middle", "junior"),
    "middle": ("senior", "junior"),
    "junior": ("middle", "senior"),
}


def _staffable_levels(config: Mapping[str, Any], role: str) -> list[str]:
    """Levels whose staffing_limits allow a worker; missing/invalid limits count as 0 like AgentOrchestrator.staffing."""
    staffing_limits = config.get("staffing_limits")
    limits = staffing_limits.get(role, {}) if isinstance(staffing_limits, dict) else {}
    if not isinstance(limits, dict):
        return []

    def limit(level: str) -> int:
        try:
            return int(limits.get(level, 0))
        except (TypeError, ValueError):
            return 0

    return [level for level in LEVELS if limit(level) > 0]


def snapshot(orchestrator: AgentOrchestrator) -> dict[str, Any]:
    """Today's roll call: which RD/QA levels are staffed (ollama) or hireable (vendor).

    Ollama reachability is checked once at `init`/`start` (see main.configure_ollama)
    and cached in state["ollama_reachable"]; an expired quota cooldown is cleared here.
    """
    config = orchestrator.config
    ollama_up = orchestrator.state.get(
        "ollama_reachable", True
    ) and vendor_quota.backend_available(orchestrator, "ollama")
    available_roles: dict[str, dict[str, Any]] = {}
    for prefix, weight_role in (("developer", "rd"), ("qa", "qa")):
        for level in _staffable_levels(config, weight_role):
            role = f"{prefix}_{level}"
            backend = orchestrator.get_backend(role)
            if backend == "ollama":
                status = "available" if ollama_up else "offline"
                available_roles[role] = {
                    "backend": backend,
                    "type": "staff",
                    "status": status,
                    "weight": scoring.get_weight(config, weight_role, level),
                    "paid": False,
                }
            else:
                status = (
                    "available"
                    if vendor_quota.backend_available(orchestrator, backend)
                    else "offline"
                )
                model = orchestrator.get_active_model_for_role(role, backend)
                available_roles[role] = {
                    "backend": backend,
                    "type": "vendor",
                    "status": status,
                    "rating": scoring.get_vendor_rating(config, backend, model),
                    "paid": True,
                }

    unavailable_backends = sorted(
        {
            info["backend"]
            for info in available_roles.values()
            if info["status"] == "offline"
        }
    )
    return {
        "available_roles": available_roles,
        "unavailable_backends": unavailable_backends,
    }


def reassign_unavailable_levels(
    tasks: list[dict[str, Any]],
    roster_data: Mapping[str, Any],
    role_key: str,
    role_prefix: str,
    staffing: Mapping[str, Mapping[str, int]] | None = None,
) -> None:
    """Move a task off an offline level onto the nearest staffed/hireable one."""
    available_roles = roster_data.get("available_roles", {})
    capacity = staffing.get(role_key.removesuffix("_level"), {}) if staffing else None

    def usable(level: str) -> bool:
        return available_roles.get(f"{role_prefix}_{level}", {}).get(
            "status"
        ) == "available" and (capacity is None or capacity.get(level, 0) > 0)

    for task in tasks:
        level = task.get(role_key)
        if level not in LEVELS:
            continue
        if usable(level):
            continue
        for candidate in LEVEL_FALLBACK.get(level, ()):
            if usable(candidate):
                task[role_key] = candidate
                break
