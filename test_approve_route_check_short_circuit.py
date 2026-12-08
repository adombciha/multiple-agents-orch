from unittest.mock import Mock

import pytest

from orchestrator.core import backends
from orchestrator.main import AgentOrchestrator, apply_approve


def _pause(app, monkeypatch, source="Developer", **extra):
    app.state.update(
        state="WAITING_FOR_OWNER",
        human_review_source=source,
        resume_state="IMPLEMENTING",
        pass_state="IMPLEMENTING",
        active_task_id="T-1",
        tasks=[{"id": "T-1", "rd_level": "junior", "revisions": 2}],
        **extra,
    )
    app.save_state()
    monkeypatch.setattr(backends, "backend_available", Mock(return_value=True))
    monkeypatch.setattr(AgentOrchestrator, "record_implementation_approval", Mock())


def _assert_approves_without_lookup(app, monkeypatch):
    lookups = [Mock(side_effect=AssertionError("must not be called")) for _ in "ab"]
    monkeypatch.setattr(backends, "discover_ollama_chat_models", lookups[0])
    monkeypatch.setattr(backends, "route_ollama_model_with_router", lookups[1])

    assert apply_approve(app) is True

    assert app.state["state"] == "IMPLEMENTING"
    assert app.state["tasks"][0]["revisions"] == 0
    assert [lookup.call_count for lookup in lookups] == [0, 0]


@pytest.mark.parametrize("source", ["Developer", "Orchestrator"])
def test_approve_without_contract_failures_skips_ollama_discovery_and_router(
    initialized_orchestrator, monkeypatch, source
):
    app = initialized_orchestrator
    _pause(app, monkeypatch, source)

    _assert_approves_without_lookup(app, monkeypatch)


@pytest.mark.parametrize(
    "failures",
    [{"T-1": {}}, {"T-9": {"agy/m": {"error": "bad output"}}}],
    ids=["empty-entry", "other-task"],
)
def test_approve_with_empty_contract_failure_entry_skips_discovery(
    initialized_orchestrator, monkeypatch, failures
):
    app = initialized_orchestrator
    _pause(app, monkeypatch, task_contract_failures=failures)

    _assert_approves_without_lookup(app, monkeypatch)


def test_approve_with_contract_failures_still_checks_routes(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    failures = {"T-1": {"ollama/gemma4:latest": {"error": "bad output"}}}
    _pause(app, monkeypatch, task_contract_failures=failures)
    discover = Mock(return_value=["gemma4:latest"])
    monkeypatch.setattr(backends, "discover_ollama_chat_models", discover)
    monkeypatch.setattr(
        backends, "route_ollama_model_with_router", Mock(return_value=None)
    )

    assert apply_approve(app) is False

    assert app.state["state"] == "WAITING_FOR_OWNER"
    discover.assert_called_once()
