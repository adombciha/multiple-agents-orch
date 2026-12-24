"""approve judges contract-failed routes from the routes the last Developer call
selected (#84), not from a second router answer."""

import json
import time
from unittest.mock import Mock

import pytest

from orchestrator import main
from orchestrator.core import backends, model_calls
from orchestrator.core import state as state_module
from orchestrator.core.state import AgentOrchestrator
from orchestrator.roles import developer

MODELS = ["a", "b", "c", "d"]
PROSE = "no file blocks here"


def _router(monkeypatch, models, ranked):
    """Fake Ollama discovery and router; returns both mocks."""
    discover = Mock(return_value=list(models))
    rank = Mock(return_value=list(ranked))
    monkeypatch.setattr(backends, "ollama_auto_candidates", discover)
    monkeypatch.setattr(backends, "route_ollama_model_with_router", rank)
    return discover, rank


def _paused_after_developer_call(app, monkeypatch, replies=None):
    """One failed developer_junior call, then the owner pause it leads to."""
    app.config["role_model_routes"]["developer_junior"] = [["ollama", "auto"]]
    app.config["ollama_router_enabled"] = True
    app.config["developer_contract_retries_per_route"] = 0
    app.state.update(
        state="IMPLEMENTING",
        active_task_id="T1",
        tasks=[{"id": "T1", "rd_level": "junior", "revisions": 2}],
    )
    _router(monkeypatch, MODELS, MODELS)
    monkeypatch.setattr(AgentOrchestrator, "record_implementation_approval", Mock())
    fake = Mock(side_effect=replies) if replies else Mock(return_value=PROSE)
    monkeypatch.setitem(model_calls.ADAPTERS, "ollama", fake)
    with pytest.raises(RuntimeError):
        app.call_role_model_routes("developer_junior", "p")
    app.state.update(
        state="WAITING_FOR_OWNER",
        human_review_source="Developer",
        resume_state="IMPLEMENTING",
        pass_state="IMPLEMENTING",
    )
    return app


@pytest.mark.parametrize("new_order", [MODELS, ["c", "a", "b", "d"]])
def test_approve_answer_does_not_depend_on_a_new_router_order(
    initialized_orchestrator, monkeypatch, new_order
):
    app = _paused_after_developer_call(initialized_orchestrator, monkeypatch)
    app.config_path.write_text(json.dumps(app.config), encoding="utf-8")
    app.save_state()
    fresh = AgentOrchestrator(app.workspace)
    fresh.load_config_and_state()
    discover, rank = _router(monkeypatch, MODELS, new_order)

    assert main.apply_approve(fresh) is False
    assert fresh.state["state"] == "WAITING_FOR_OWNER"
    discover.assert_not_called()
    rank.assert_not_called()


def test_approve_resumes_when_a_selected_route_was_not_contract_failed(
    initialized_orchestrator, monkeypatch
):
    app = _paused_after_developer_call(
        initialized_orchestrator, monkeypatch, [PROSE, RuntimeError("timeout")]
    )
    _router(monkeypatch, MODELS, ["a"])

    assert main.apply_approve(app) is True


def test_record_is_ignored_when_the_role_changed(initialized_orchestrator, monkeypatch):
    app = _paused_after_developer_call(initialized_orchestrator, monkeypatch)
    app.state["task_developer_promotions"] = {
        "T1": {"developer_junior": "developer_middle"}
    }
    app.config["role_model_routes"]["developer_middle"] = [["agy", "m"]]

    assert main.apply_approve(app) is True


def _add_cloud_route(app, monkeypatch):
    app.config["role_model_routes"]["developer_junior"] = [
        ["ollama", "auto"],
        ["agy", "m"],
    ]


def _change_allowed_models(app, monkeypatch):
    app.config["model_tiers"]["ollama"] = ["e", "f"]
    _router(monkeypatch, ["e", "f"], ["e", "f"])


def _raise_route_limit(app, monkeypatch):
    app.config["max_ollama_routes_per_call"] = 3


@pytest.mark.parametrize(
    "change", [_add_cloud_route, _change_allowed_models, _raise_route_limit]
)
def test_record_is_ignored_when_the_route_settings_changed(
    initialized_orchestrator, monkeypatch, change
):
    app = _paused_after_developer_call(initialized_orchestrator, monkeypatch)
    change(app, monkeypatch)

    assert main.apply_approve(app) is True


def test_recorded_route_of_a_cooling_backend_is_not_counted_as_available(
    initialized_orchestrator, monkeypatch
):
    app = _paused_after_developer_call(initialized_orchestrator, monkeypatch)
    app.state["quota_exhausted_backends"] = {"ollama": time.time() + 3600}

    assert main.apply_approve(app) is True


def test_clear_route_failures_still_overrides_the_record(
    initialized_orchestrator, monkeypatch
):
    app = _paused_after_developer_call(initialized_orchestrator, monkeypatch)

    assert main.apply_approve(app, clear_route_failures=True) is True


def test_reset_and_replan_drop_the_record(initialized_orchestrator, monkeypatch):
    app = _paused_after_developer_call(initialized_orchestrator, monkeypatch)
    assert app.state["task_last_routes"]["T1"]["routes"] == [
        ["ollama", "a"],
        ["ollama", "b"],
    ]
    assert "task_last_routes" in state_module.PER_TASK_STATE_KEYS
    replanned = dict(app.state)
    developer._carry_over_task_state(
        replanned, [{"id": "T1", "description": "new"}], json.dumps
    )
    assert "T1" not in replanned["task_last_routes"]

    main._reset_run_fields(app)

    assert "task_last_routes" not in app.state


def test_non_developer_calls_record_nothing(initialized_orchestrator, monkeypatch):
    app = initialized_orchestrator
    app.config["ollama_router_enabled"] = False
    app.config["role_model_routes"]["manager"] = [["codex", "auto"]]
    app.state.update(state="IMPLEMENTING", active_task_id="T1")
    monkeypatch.setitem(model_calls.ADAPTERS, "codex", Mock(return_value="ok"))

    assert app.call_role_model_routes("manager", "p") == "ok"
    assert "task_last_routes" not in app.state
