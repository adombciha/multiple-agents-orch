from unittest.mock import Mock

import pytest

from orchestrator.backends import backends, model_router, ollama_client, vendor_quota
from orchestrator.cli.main import AgentOrchestrator
from orchestrator.cli.owner_actions import (
    apply_approve,
    apply_continue,
    apply_review_decision,
)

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
    monkeypatch.setattr(
        ollama_client, "discover_ollama_chat_models", Mock(return_value={})
    )
    _pause_as_orchestrator(app)

    assert apply_approve(app)

    assert app.state["failed_model_routes"] == []
    assert app.state["task_contract_failures"]["T1"] == failures


def test_refused_approve_keeps_global_failed_routes_until_flag_clears(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    failures = {"T1": {"ollama/gemma4:latest": {"count": 1, "error": "bad output"}}}
    app.state.update(
        state="WAITING_FOR_OWNER",
        human_review_source="Orchestrator",
        resume_state="IMPLEMENTING",
        pass_state="IMPLEMENTING",
        active_task_id="T1",
        tasks=[{"id": "T1", "rd_level": "junior", "revisions": 1}],
        failed_model_routes=list(FAILED),
        task_failed_model_routes={"T1": ["codex/gpt-5.6-sol"]},
        task_contract_failures=failures,
    )
    app.save_state()
    monkeypatch.setattr(vendor_quota, "backend_available", Mock(return_value=True))
    monkeypatch.setattr(
        ollama_client,
        "discover_ollama_chat_models",
        Mock(return_value=["gemma4:latest"]),
    )
    monkeypatch.setattr(
        model_router, "route_ollama_model_with_router", Mock(return_value=None)
    )
    monkeypatch.setattr(AgentOrchestrator, "record_implementation_approval", Mock())

    assert apply_approve(app) is False
    assert app.state["state"] == "WAITING_FOR_OWNER"
    assert app.state["failed_model_routes"] == FAILED
    assert app.state["task_failed_model_routes"] == {"T1": ["codex/gpt-5.6-sol"]}
    assert app.state["task_contract_failures"] == failures

    app.load_config_and_state()
    assert app.state["failed_model_routes"] == FAILED

    assert apply_approve(app, clear_route_failures=True) is True
    assert app.state["state"] == "IMPLEMENTING"
    assert app.state["failed_model_routes"] == []
    assert app.state["task_failed_model_routes"].get("T1", []) == []
    assert app.state["task_contract_failures"].get("T1", {}) == {}


def test_non_qa_approve_persists_cleared_global_routes_and_keeps_qa_routes(
    reviewer_app,
):
    app, _, _ = reviewer_app
    app.state["qa_failed_model_routes"] = ["ollama/qa:v1"]
    _pause_as_orchestrator(app)

    assert apply_approve(app) is True

    app.load_config_and_state()
    assert app.state["failed_model_routes"] == []
    assert app.state["qa_failed_model_routes"] == ["ollama/qa:v1"]


def test_qa_source_testing_retry_preserves_global_failed_routes(reviewer_app):
    app, _, _ = reviewer_app
    app.state["qa_failed_model_routes"] = ["ollama/qa:v1"]
    app.state["state"] = "TESTING"
    app.pause_for_human_review("QA", "QA failed", "TESTING", "TESTING")

    assert apply_approve(app) is True

    assert app.state["state"] == "TESTING"
    assert app.state["qa_failed_model_routes"] == []
    assert app.state["failed_model_routes"] == FAILED


def test_qa_source_advancing_past_testing_clears_global_and_keeps_qa_routes(
    reviewer_app,
):
    app, _, _ = reviewer_app
    app.state["qa_failed_model_routes"] = ["ollama/qa:v1"]
    app.state["state"] = "TESTING"
    app.pause_for_human_review("QA", "QA failed", "TESTING", "REVIEWING_CODE")

    assert apply_approve(app) is True

    assert app.state["state"] == "REVIEWING_CODE"
    assert app.state["failed_model_routes"] == []
    assert app.state["qa_failed_model_routes"] == ["ollama/qa:v1"]


def test_revise_decision_preserves_global_failed_routes(reviewer_app):
    app, _, _ = reviewer_app
    app.state["state"] = "REVIEWING_CODE"
    app.pause_for_human_review("Reviewer", "Needs fixes", "REVIEWING_CODE", "COMPLETED")

    apply_review_decision(app, "revise")

    assert app.state["state"] == "IMPLEMENTING"
    assert app.state["failed_model_routes"] == FAILED


def test_mixed_skipped_and_fresh_route_errors_are_both_reported(reviewer_app):
    app, codex, agy = reviewer_app
    app.state["failed_model_routes"] = ["agy/test-model"]
    codex.side_effect = RuntimeError("503 Service Unavailable")

    with pytest.raises(RuntimeError) as excinfo:
        app.call_role_model_routes("reviewer", "Review prompt")

    message = str(excinfo.value)
    assert "agy/test-model" in message
    assert "failed earlier in this run" in message
    assert "codex/gpt-5.6-sol: 503 Service Unavailable" in message
    agy.assert_not_called()
    codex.assert_called_once()
    assert app.state["failed_model_routes"] == FAILED


def test_transient_failures_record_skip_then_recover_after_owner_approve(reviewer_app):
    app, codex, agy = reviewer_app
    app.state["failed_model_routes"] = []
    agy.side_effect = TimeoutError("timed out")
    codex.side_effect = RuntimeError("connection reset")

    with pytest.raises(RuntimeError):
        app.call_role_model_routes("reviewer", "Review prompt")

    assert app.state["failed_model_routes"] == FAILED
    agy.reset_mock()
    codex.reset_mock()

    with pytest.raises(RuntimeError) as excinfo:
        app.call_role_model_routes("reviewer", "Review prompt")

    message = str(excinfo.value)
    assert "agy/test-model" in message
    assert "codex/gpt-5.6-sol" in message
    assert "failed earlier in this run" in message
    agy.assert_not_called()
    codex.assert_not_called()

    _pause_as_orchestrator(app)
    assert apply_approve(app) is True

    codex.side_effect = None
    codex.return_value = "APPROVED"
    assert app.call_role_model_routes("reviewer", "Review prompt") == "APPROVED"
    assert codex.called


def test_qa_skipped_failed_routes_are_named_in_the_error(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    app.config["ollama_router_enabled"] = False
    app.config["role_model_routes"]["qa_senior"] = [
        ["agy", "qa-a"],
        ["codex", "qa-b"],
    ]
    codex = Mock()
    agy = Mock()
    monkeypatch.setattr(app, "call_codex", codex)
    monkeypatch.setattr(backends, "run_agy_stream", agy)
    app.state["qa_failed_model_routes"] = ["agy/qa-a", "codex/qa-b"]

    with pytest.raises(RuntimeError) as excinfo:
        app.call_role_model_routes(
            "qa_senior", "Check", response_schema={"type": "object"}
        )

    message = str(excinfo.value)
    assert "agy/qa-a" in message
    assert "codex/qa-b" in message
    assert "failed earlier in this run" in message
    codex.assert_not_called()
    agy.assert_not_called()


def test_unavailable_backend_is_not_reported_as_failed_earlier(
    reviewer_app, monkeypatch
):
    app, codex, agy = reviewer_app
    monkeypatch.setattr(
        vendor_quota,
        "backend_available",
        lambda _orch, backend: backend != "agy",
    )

    with pytest.raises(RuntimeError) as excinfo:
        app.call_role_model_routes("reviewer", "Review prompt")

    message = str(excinfo.value)
    assert "codex/gpt-5.6-sol" in message
    assert "failed earlier in this run" in message
    assert "agy/test-model" not in message
    codex.assert_not_called()
    agy.assert_not_called()
