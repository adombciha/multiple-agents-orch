"""Helpers for initializing .ai-company workspaces in tests."""

from __future__ import annotations

import copy
import json
from pathlib import Path

from orchestrator import DEFAULT_CONFIG

QA_REQUEST = "Only modify app.py. Do not run real model performance tests."


def write_ai_company(
    workspace: Path,
    *,
    config_overrides: dict | None = None,
    state_overrides: dict | None = None,
) -> tuple[dict, dict]:
    def merge(base: dict, overrides: dict) -> dict:
        for key, value in overrides.items():
            if isinstance(value, dict) and isinstance(base.get(key), dict):
                merge(base[key], value)
            else:
                base[key] = value
        return base

    ai_dir = workspace / ".ai-company"
    ai_dir.mkdir()

    config = copy.deepcopy(DEFAULT_CONFIG)
    config["ollama_url"] = "http://localhost:11434"
    if config_overrides:
        merge(config, config_overrides)

    state = {
        "state": "PLANNING",
        "plan_revisions": 0,
        "code_revisions": 0,
        "model_tier_indices": {
            "developer": 0,
            "reviewer": 0,
            "manager": 0,
            "qa": 0,
        },
        "tasks": [],
        "staffing": {
            "rd": {"senior": 1, "middle": 0, "junior": 0},
            "qa": {"senior": 1, "middle": 0, "junior": 0},
        },
    }
    if state_overrides:
        state.update(state_overrides)

    (ai_dir / "config.json").write_text(json.dumps(config), encoding="utf-8")
    (ai_dir / "state.json").write_text(json.dumps(state), encoding="utf-8")
    return config, state
