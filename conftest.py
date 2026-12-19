"""Shared pytest fixtures for the root-level test suite."""

from __future__ import annotations

import copy
import json
import os
from pathlib import Path
from unittest.mock import Mock

import pytest
import requests
import requests.adapters

import orchestrator
from orchestrator import DEFAULT_CONFIG, AgentOrchestrator
from orchestrator.core import backends, cloud_routing, doctor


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


@pytest.fixture(autouse=True)
def restore_default_config():
    """Ensure DEFAULT_CONFIG is not mutated by other tests."""
    original = copy.deepcopy(DEFAULT_CONFIG)
    yield
    DEFAULT_CONFIG.clear()
    DEFAULT_CONFIG.update(original)


@pytest.fixture(autouse=True)
def skip_fsync(monkeypatch):
    """No test exercises crash durability, but production writes fsync every
    state/status/lock update. On slow-fsync disks (WSL2: 45 ms+ per call) that
    made the suite ~30x slower than on CI. Tests that check fsync failure
    handling still patch os.fsync themselves."""
    monkeypatch.setattr(os, "fsync", lambda fd: None)


@pytest.fixture(autouse=True)
def block_real_http(monkeypatch):
    """Tests must stay offline. A real Ollama on localhost:11434 used to be
    reached through the router and reorder routes (issue #24). Fail every
    requests transport call the way an absent server does; tests that need
    HTTP mock requests.get/post or Session.request above this layer."""

    def refuse(self, request, *args, **kwargs):
        raise requests.ConnectionError(f"Tests are offline; blocked {request.url}")

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", refuse)


@pytest.fixture(autouse=True)
def guard_plugin_installed(monkeypatch):
    """doctor tests must not depend on whether this machine has the agy plugin installed."""
    monkeypatch.setattr(doctor, "installed_guard_dir", lambda: doctor.GUARD_SOURCE)


@pytest.fixture
def no_git(monkeypatch):
    monkeypatch.setattr(
        orchestrator.subprocess,
        "run",
        Mock(return_value=Mock(returncode=1, stdout="false\n", stderr="")),
    )


@pytest.fixture
def initialized_orchestrator(tmp_path, no_git, monkeypatch):
    write_ai_company(tmp_path)
    app = AgentOrchestrator(tmp_path)
    app.load_config_and_state()
    monkeypatch.setattr(backends, "_router_cooldowns", {})
    monkeypatch.setattr(cloud_routing, "_catalog_failures", {})
    return app


QA_REQUEST = "Only modify app.py. Do not run real model performance tests."


@pytest.fixture
def qa_app(initialized_orchestrator, monkeypatch):
    app = initialized_orchestrator
    app.request_path.write_text(QA_REQUEST)
    app.requirements_path.write_text(QA_REQUEST)
    app.plan_path.write_text("Implement app.py and isolated offline tests.")
    app.state.update(
        state="TESTING",
        tasks=[
            {
                "id": "T1",
                "status": "completed",
                "target_files": ["app.py"],
                "rd_level": "senior",
                "qa_level": "senior",
            }
        ],
    )
    monkeypatch.setattr(
        app,
        "allocate_workers",
        Mock(return_value=([("qa-1", "senior")], {"T1": "qa-1"})),
    )
    monkeypatch.setattr(
        app, "run_command", Mock(return_value=(0, "719 passed\n46 subtests passed"))
    )
    monkeypatch.setattr(app, "escalate_developer_backend", Mock())
    monkeypatch.setattr(
        app, "get_active_model_for_role", Mock(return_value="offline-model")
    )
    monkeypatch.setattr("orchestrator.roles.qa.scoring.record_event", Mock())
    return app


@pytest.fixture
def implementation_app(initialized_orchestrator, monkeypatch):
    app = initialized_orchestrator
    app.request_path.write_text("Only modify app.py after owner approval.")
    app.requirements_path.write_text(app.request_path.read_text())
    app.plan_path.write_text("Implement app.py and verify offline.")
    app.state.update(
        state="IMPLEMENTING",
        plan_requires_owner_approval=True,
        tasks=[
            {
                "id": "T1",
                "description": "Implement app.py",
                "status": "pending",
                "target_files": ["app.py"],
                "rd_level": "senior",
                "qa_level": "senior",
            }
        ],
    )
    monkeypatch.setattr(
        app,
        "allocate_workers",
        Mock(return_value=([("rd-senior-1", "senior")], {"T1": "rd-senior-1"})),
    )
    monkeypatch.setattr(app, "get_active_model_for_role", Mock(return_value="offline"))
    monkeypatch.setattr(
        "requests.sessions.Session.request",
        Mock(side_effect=AssertionError("Unexpected network")),
    )
    app.save_state()
    return app
