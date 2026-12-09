from unittest.mock import Mock

import pytest

from orchestrator.core import backends
from orchestrator.main import apply_approve, apply_continue

FAILED = ["agy/test-model", "codex/gpt-5.6-sol"]


@pytest.fixture
def reviewer_app(initialized_orchestrator, monkeypatch):
    app = initialized_orchestrator
    app.config["ollama_router_enabled"] = False
    app.config["role_model_routes"]["reviewer"] = [
        ["agy", "test-model"],
        ["codex", "gpt-5.6-sol"],
    ]
    codex = Mock(return_value="APPROVED")
    agy = Mock()
    monkeypatch.setattr(app, "call_codex", codex)
    monkeypatch.setattr(backends, "run_agy_stream", agy)
    app.state["failed_model_routes"] = list(FAILED)
    return app, codex, agy


def _pause_as_orchestrator(app):
    app.state["state"] = "REVIEWING_CODE"
    app.pause_for_human_review(
        "Orchestrator",
        "All configured routes failed for reviewer: x",
        "REVIEWING_CODE",
        "REVIEWING_CODE",
    )


def test_skipped_failed_routes_are_named_in_the_error(reviewer_app):
    app, codex, agy = reviewer_app

    with pytest.raises(RuntimeError) as excinfo:
        app.call_role_model_routes("reviewer", "Review prompt")

    message = str(excinfo.value)
    assert "agy/test-model" in message
    assert "codex/gpt-5.6-sol" in message
    assert "failed earlier in this run" in message
    codex.assert_not_called()
    agy.assert_not_called()


@pytest.mark.parametrize("caller", [apply_approve, apply_continue])
def test_owner_resume_after_orchestrator_pause_clears_global_failed_routes(
    reviewer_app, caller
):
    app, codex, agy = reviewer_app
    _pause_as_orchestrator(app)

    assert caller(app)

    assert app.state["failed_model_routes"] == []
    assert app.state["state"] == "REVIEWING_CODE"
    assert app.call_role_model_routes("reviewer", "Review prompt") == "APPROVED"
    assert codex.called or agy.called


def test_approve_keeps_contract_failures_without_flag(reviewer_app, monkeypatch):
    app, _, _ = reviewer_app
    failures = {"codex/x": {"count": 1, "error": "e"}}
    app.state["active_task_id"] = "T1"
    app.state["task_contract_failures"] = {"T1": dict(failures)}
    monkeypatch.setattr(backends, "discover_ollama_chat_models", Mock(return_value={}))
    _pause_as_orchestrator(app)

    assert apply_approve(app)

    assert app.state["failed_model_routes"] == []
    assert app.state["task_contract_failures"]["T1"] == failures
