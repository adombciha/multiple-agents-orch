from copy import deepcopy

DEFAULT_AGY_SELECTOR = "auto:gemini-neon-medium"
# `agy models` no longer lists any Flash model, so saved selectors move to Neon.
RETIRED_AGY_SELECTORS = {
    f"auto:gemini-flash-{effort}": f"auto:gemini-neon-{effort}"
    for effort in ("low", "medium", "high")
}

DEFAULT_CONFIG = {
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


def merge_defaults(defaults: dict, values: dict) -> dict:
    merged = deepcopy(defaults)
    for key, value in values.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = merge_defaults(merged[key], value)
        else:
            merged[key] = value
    return merged


def migrate_legacy_config(values: dict) -> dict:
    migrated = deepcopy(values)
    removed = {"claude", "grok"}
    old_models = {"grok-4.5", "gpt-5.6-luna", "claude-3-5-haiku", "claude-3-7-sonnet"}
    old_models.add("Gemini 3.5 Flash (Medium)")

    for field in ("backends", "role_model_backends"):
        for role, backend in migrated.get(field, {}).items():
            if backend in removed:
                migrated[field][role] = DEFAULT_CONFIG[field].get(role, "ollama")

    for role, model in migrated.get("role_models", {}).items():
        if model in old_models:
            migrated["role_models"][role] = DEFAULT_CONFIG["role_models"].get(
                role, model
            )

    for role, models in migrated.get("role_model_tiers", {}).items():
        migrated["role_model_tiers"][role] = [
            DEFAULT_AGY_SELECTOR
            if model.startswith("Gemini") and model in old_models
            else "auto"
            if model in old_models
            else model
            for model in models
        ]

    for role, routes in migrated.get("role_model_routes", {}).items():
        tiers = DEFAULT_CONFIG["model_tiers"]
        kept = [
            [backend, tiers.get(backend, [model])[0] if model in old_models else model]
            for backend, model in routes
            if backend not in removed
        ]
        dropped = len(kept) != len(routes)
        preferred = DEFAULT_CONFIG["role_model_routes"].get(role, [None])[0]
        if dropped and preferred and (not kept or kept[0][0] != preferred[0]):
            kept.insert(0, deepcopy(preferred))
        migrated["role_model_routes"][role] = kept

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
            backend
            for backend in migrated["backend_escalation_path"]
            if backend not in removed
        ]
    return _replace_retired_agy_selectors(migrated)


def _replace_retired_agy_selectors(config: dict) -> dict:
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
