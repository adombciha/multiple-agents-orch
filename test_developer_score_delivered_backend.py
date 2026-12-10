"""A Developer task's score goes to the backend whose response was applied."""

from unittest.mock import Mock

import pytest

from orchestrator.core import backends

FILE_BLOCKS = "[FILE_START: app.py]\nVALUE = 1\n[FILE_END: app.py]"


@pytest.fixture
def scored_app(implementation_app, monkeypatch):
    app = implementation_app
    monkeypatch.setattr("orchestrator.roles.developer.brain.inject_prompt", Mock())
    app.config["ollama_router_enabled"] = False
    monkeypatch.setattr(
        backends, "ollama_auto_candidates", Mock(return_value=["qwen3:8b"])
    )
    app.record_implementation_approval("approve")
    return app


def _staff_task_at(app, level, monkeypatch, routes):
    worker = f"rd-{level}-1"
    app.state["tasks"][0]["rd_level"] = level
    app.config["role_model_routes"][f"developer_{level}"] = routes
    monkeypatch.setattr(
        app,
        "allocate_workers",
        Mock(return_value=([(worker, level)], {"T1": worker})),
    )


def test_completion_credits_ollama_staff_when_codex_route_hits_quota(
    scored_app, monkeypatch
):
    app = scored_app
    _staff_task_at(app, "senior", monkeypatch, [["codex", "auto"], ["ollama", "auto"]])
    monkeypatch.setattr(
        backends,
        "call_codex",
        Mock(side_effect=RuntimeError("429 Too Many Requests")),
    )
    monkeypatch.setattr(backends, "call_ollama", Mock(return_value=FILE_BLOCKS))

    app.step_implementing()

    assert app.state["state"] == "TESTING"
    assert "codex/offline" not in app.config.get("vendor_scores", {})
    assert app.config["worker_weights"]["rd"]["senior"] > 1.0


def test_completion_credits_the_vendor_that_delivered_for_an_ollama_level(
    scored_app, monkeypatch
):
    app = scored_app
    _staff_task_at(app, "junior", monkeypatch, [["ollama", "auto"], ["codex", "auto"]])
    monkeypatch.setattr(
        backends, "call_ollama", Mock(side_effect=RuntimeError("model crashed"))
    )
    monkeypatch.setattr(backends, "call_codex", Mock(return_value=FILE_BLOCKS))
    before = app.config["worker_weights"]["rd"]["junior"]

    app.step_implementing()

    assert app.state["state"] == "TESTING"
    assert app.config["vendor_scores"]["codex/offline"]["jobs"] == 1
    assert app.config["worker_weights"]["rd"]["junior"] == before


def test_completion_without_a_recorded_call_uses_configured_backend(
    scored_app, monkeypatch
):
    app = scored_app
    monkeypatch.setattr(app, "call_agent", Mock(return_value=FILE_BLOCKS))

    app.step_implementing()

    assert app.state["state"] == "TESTING"
    assert app.config["vendor_scores"]["codex/offline"]["jobs"] == 1


def test_delivered_backend_is_recorded_only_on_success(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    monkeypatch.setattr(backends, "call_codex", Mock(return_value="ok"))
    monkeypatch.setattr(
        backends, "call_ollama", Mock(side_effect=RuntimeError("model crashed"))
    )

    app.call_codex("prompt", role="developer_senior", model="offline")
    assert app.delivered_backend("developer_senior", "x") == "codex"

    with pytest.raises(RuntimeError, match="model crashed"):
        app.call_ollama("prompt", role="developer_senior", model="offline")
    assert app.delivered_backend("developer_senior", "x") == "codex"
    assert app.delivered_backend("developer_junior", "x") == "x"
