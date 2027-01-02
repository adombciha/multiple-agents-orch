from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
from typing import Any

from orchestrator.core.types import OrchestratorConfig

DEFAULT_AGY_SELECTOR = "auto:gemini-neon-medium"
# `agy models` no longer lists any Flash model, so saved selectors move to Neon.
RETIRED_AGY_SELECTORS = {
    f"auto:gemini-flash-{effort}": f"auto:gemini-neon-{effort}"
    for effort in ("low", "medium", "high")
}

DEFAULT_CONFIG: OrchestratorConfig = {
    "ollama_url": "auto",
    "ollama_model": "gemma4:latest",
    "ollama_keep_alive": 0,
    "ollama_timeout": 1800,
    "ollama_resource_dir": "",
    "ollama_resource_wait_seconds": 60,
    "ollama_num_predict": 8192,
    "ollama_num_ctx": 32768,  # Hardware budget; requests use only the estimated context needed.
    "ollama_think": "high",
    "ollama_router_model": "d3:4b",
    "ollama_router_enabled": True,
    "router_backend": "ollama",  # "ollama" (local /v1/systemone) or "gemini" (Decisions API, key from GEMINI_API_KEY)
    "gemini_router_model": "gemini-decision-1",
    "fixed_route_order": [],  # Roles whose backend order is never reordered by the router
    "ollama_router_min_confidence": 0.5,
    "ollama_router_timeout": 10,
    "ollama_inspect_timeout": 120,  # /api/show capability inspection; generous because cold models are slow
    "telemetry_enabled": True,
    "llm_usage_log": "llm_usage.jsonl",
    "max_visual_image_bytes": 10 * 1024 * 1024,
    "test_command": "python3 -m pytest -q",
    "max_revisions": 2,
    "max_plan_escalations": 1,  # After max_revisions narrow fixes fail a stage, give the Manager this many chances to replan before pausing for a human
    "max_developer_calls_per_task": 6,
    "developer_contract_retries_per_route": 1,
    "developer_retry_response_chars": 3000,
    "max_ollama_routes_per_call": 2,
    "qa_local_only": False,
    "ollama_router_max_criterion_chars": 160,
    "ollama_router_max_payload_chars": 6000,
    "backends": {
        "manager": "codex",
        "architect": "codex",
        "developer": "codex",
        "reviewer": "codex",
        "qa": "ollama",
        "developer_senior": "codex",
        "developer_middle": "codex",
        "developer_junior": "ollama",
        "qa_senior": "ollama",
        "qa_middle": "ollama",
        "qa_junior": "ollama",
        "assistant": "ollama",
        "ra": "agy",
        "security": "ollama",
        "devops": "ollama",
        "uiux": "ollama",
        "uiux_visual_review": "ollama",
        "fae": "ollama",
        "integration": "ollama",
        "sales": "agy",
        "sre": "agy",
    },
    "use_ponytail": False,  # Enforces minimalist senior developer/reviewer principles (YAGNI)
    "use_worktree": True,  # Enforces isolated git worktrees for agent roles
    "require_delivery_confirmation": True,
    "gui_port": 8765,
    "backend_escalation_path": ["ollama", "agy", "codex"],
    "vendor_quota_check_enabled": False,  # Probe vendor CLIs' interactive /usage screen (via tmux) before hiring; off by default (slow, needs tmux)
    "vendor_quota_check_threshold_pct": 95,
    "model_tiers": {
        "ollama": ["gemma4:latest", "qwen3.8:latest", "deepseek-r1:7b"],
        "agy": [DEFAULT_AGY_SELECTOR],
        "codex": ["auto"],
    },
    "role_models": {
        "manager": "auto",
        "reviewer": "auto",
        "developer_senior": "auto",
        "developer_middle": "auto",
        "developer_junior": "gemma4:latest",
        "qa_senior": "deepseek-r1:7b",
        "qa_middle": "ornith:9b",
        "qa_junior": "gemma4:latest",
        "assistant": "gemma4:latest",
        "architect": "auto",
        "ra": DEFAULT_AGY_SELECTOR,
        "security": "deepseek-r1:7b",
        "devops": "qwen3.8:latest",
        "uiux": "qwen3.5:9b",
        "uiux_visual_review": "gemma4:latest",
        "fae": "qwen3.5:9b",
        "integration": "granite4.2:8b",
        "sales": DEFAULT_AGY_SELECTOR,
        "sre": DEFAULT_AGY_SELECTOR,
    },
    "role_model_backends": {
        "manager": "codex",
        "reviewer": "codex",
        "developer_senior": "codex",
        "developer_middle": "codex",
        "developer_junior": "ollama",
        "qa_senior": "ollama",
        "qa_middle": "ollama",
        "qa_junior": "ollama",
        "assistant": "ollama",
        "architect": "codex",
        "ra": "agy",
        "security": "ollama",
        "devops": "ollama",
        "uiux": "ollama",
        "uiux_visual_review": "ollama",
        "fae": "ollama",
        "integration": "ollama",
        "sales": "agy",
        "sre": "agy",
    },
    "role_model_tiers": {
        "manager": ["auto", DEFAULT_AGY_SELECTOR],
        "reviewer": ["auto", DEFAULT_AGY_SELECTOR],
        "qa_senior": ["deepseek-r1:7b", "gemma4:latest"],
        "qa_middle": ["ornith:9b", "gemma4:latest"],
        "architect": ["auto", DEFAULT_AGY_SELECTOR],
        "developer_senior": ["auto"],
        "developer_middle": ["auto", DEFAULT_AGY_SELECTOR],
        "developer_junior": [],
        "ra": [DEFAULT_AGY_SELECTOR],
        "sales": [DEFAULT_AGY_SELECTOR],
    },
    "role_model_routes": {
        "manager": [
            ["codex", "auto"],
            ["agy", DEFAULT_AGY_SELECTOR],
            ["ollama", "auto"],
        ],
        "architect": [
            ["codex", "auto"],
            ["agy", DEFAULT_AGY_SELECTOR],
            ["ollama", "auto"],
        ],
        "developer_senior": [
            ["codex", "auto"],
            ["agy", DEFAULT_AGY_SELECTOR],
            ["ollama", "auto"],
        ],
        "developer_middle": [
            ["codex", "auto"],
            ["agy", DEFAULT_AGY_SELECTOR],
            ["ollama", "auto"],
        ],
        "developer_junior": [
            ["ollama", "auto"],
        ],
        "qa_senior": [
            ["ollama", "auto"],
        ],
        "qa_middle": [
            ["ollama", "auto"],
        ],
        "qa_junior": [
            ["ollama", "auto"],
        ],
        "reviewer": [
            ["codex", "auto"],
            ["agy", DEFAULT_AGY_SELECTOR],
            ["ollama", "auto"],
        ],
        "security": [
            ["ollama", "auto"],
        ],
        # Role memory retrospectives: one route each, the family leader's first route.
        "memory_retro_developer": [["codex", "auto"]],
        "memory_retro_qa": [["ollama", "auto"]],
        "memory_retro_manager": [["codex", "auto"]],
        "memory_retro_architect": [["codex", "auto"]],
        "memory_retro_reviewer": [["codex", "auto"]],
        "devops": [
            ["ollama", "auto"],
        ],
        "uiux": [["ollama", "auto"]],
        "uiux_visual_review": [
            ["ollama", "auto"],
        ],
        "fae": [["ollama", "auto"]],
        "integration": [
            ["ollama", "auto"],
        ],
        "ra": [
            ["agy", DEFAULT_AGY_SELECTOR],
            ["ollama", "auto"],
        ],
        "sales": [
            ["agy", DEFAULT_AGY_SELECTOR],
            ["ollama", "auto"],
        ],
        "sre": [
            ["agy", DEFAULT_AGY_SELECTOR],
            ["ollama", "auto"],
        ],
        "assistant": [
            ["ollama", "auto"],
        ],
    },
    "reasoning_effort": {
        "manager": "medium",
        "architect": "medium",
        "reviewer": "medium",
        "developer_senior": "low",
    },
    "staffing_limits": {
        "rd": {"senior": 1, "middle": 2, "junior": 3},
        "qa": {"senior": 1, "middle": 2, "junior": 3},
    },
    # Internal staff trust weights (ollama-backed roles only). Vendors (codex/agy)
    # are billed per token and use vendor_scores below instead of a headcount weight.
    "worker_weights": {
        "rd": {"senior": 1.0, "middle": 1.0, "junior": 1.0},
        "qa": {"senior": 1.5, "middle": 1.0, "junior": 0.6},
    },
    "qa_vote_threshold": 0.6,
    "weight_adjustment_max_delta": 0.3,
    "vendor_scores": {},
    "vendor_hire_min_jobs": 5,
    "staff_promotion_min_tasks": 10,
    "staff_promotion_min_first_pass": 0.7,
    "staff_promotion_max_handoff": 0.2,
    "brain_db": "brain.db",
}


def merge_defaults(
    defaults: Mapping[str, Any], values: Mapping[str, Any]
) -> dict[str, Any]:
    merged: dict[str, Any] = deepcopy(dict(defaults))
    for key, value in values.items():
        if isinstance(value, Mapping) and isinstance(merged.get(key), dict):
            merged[key] = merge_defaults(merged[key], value)
        else:
            merged[key] = value
    return merged


def _migrate_role_routes(
    migrated: dict[str, Any], removed: set[str], old_models: set[str]
) -> None:
    default_tiers = DEFAULT_CONFIG.get("model_tiers", {})
    default_routes = DEFAULT_CONFIG.get("role_model_routes", {})
    for role, routes in migrated.get("role_model_routes", {}).items():
        kept = [
            [
                backend,
                default_tiers.get(backend, [model])[0]
                if model in old_models
                else model,
            ]
            for backend, model in routes
            if backend not in removed
        ]
        role_defaults = default_routes.get(role, [])
        preferred = role_defaults[0] if role_defaults else None
        if (
            len(kept) != len(routes)
            and preferred
            and (not kept or kept[0][0] != preferred[0])
        ):
            kept.insert(0, deepcopy(preferred))
        migrated["role_model_routes"][role] = kept


def migrate_legacy_config(values: dict[str, Any]) -> dict[str, Any]:
    migrated = deepcopy(values)
    removed = {"claude", "grok"}
    old_models = {
        "grok-4.5",
        "gpt-5.6-luna",
        "claude-3-5-haiku",
        "claude-3-7-sonnet",
        "Gemini 3.5 Flash (Medium)",
    }
    for field, defaults_map in (
        ("backends", DEFAULT_CONFIG.get("backends", {})),
        ("role_model_backends", DEFAULT_CONFIG.get("role_model_backends", {})),
    ):
        for role, backend in migrated.get(field, {}).items():
            if backend in removed:
                migrated[field][role] = defaults_map.get(role, "ollama")
    default_role_models = DEFAULT_CONFIG.get("role_models", {})
    for role, model in migrated.get("role_models", {}).items():
        if model in old_models:
            migrated["role_models"][role] = default_role_models.get(role, model)
    for role, models in migrated.get("role_model_tiers", {}).items():
        migrated["role_model_tiers"][role] = [
            DEFAULT_AGY_SELECTOR
            if model.startswith("Gemini") and model in old_models
            else "auto"
            if model in old_models
            else model
            for model in models
        ]
    _migrate_role_routes(migrated, removed, old_models)
    for backend in removed:
        migrated.get("model_tiers", {}).pop(backend, None)
    for backend, models in migrated.get("model_tiers", {}).items():
        migrated["model_tiers"][backend] = [
            DEFAULT_AGY_SELECTOR
            if model == "Gemini 3.5 Flash (Medium)"
            else "auto"
            if model == "gpt-5.6-luna"
            else model
            for model in models
        ]
    if "backend_escalation_path" in migrated:
        migrated["backend_escalation_path"] = [
            b for b in migrated["backend_escalation_path"] if b not in removed
        ]
    return _replace_retired_agy_selectors(migrated)


def _replace_retired_agy_selectors(config: dict[str, Any]) -> dict[str, Any]:
    def current(model: str) -> str:
        return RETIRED_AGY_SELECTORS.get(model, model)

    replaced = dict(config)
    if "role_models" in config:
        replaced["role_models"] = {
            role: current(model) for role, model in config["role_models"].items()
        }
    for field in ("role_model_tiers", "model_tiers"):
        if field in config:
            replaced[field] = {
                key: [current(model) for model in models]
                for key, models in config[field].items()
            }
    if "role_model_routes" in config:
        replaced["role_model_routes"] = {
            role: [
                [backend, current(model) if backend == "agy" else model]
                for backend, model in routes
            ]
            for role, routes in config["role_model_routes"].items()
        }
    return replaced
