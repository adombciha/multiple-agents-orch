"""approve judges contract-failed routes from the routes the last Developer call
selected (#84), not from a second router answer."""

import json
import time
from unittest.mock import Mock

import pytest

from orchestrator.backends import (
    model_calls,
    model_router,
    ollama_client,
    vendor_quota,
)
from orchestrator.cli import main
from orchestrator.core import state as state_module
from orchestrator.core.errors import DeveloperCallLimitReached
from orchestrator.core.state import AgentOrchestrator
from orchestrator.roles import task_planning

MODELS = ["a", "b", "c", "d"]
PROSE = "no file blocks here"


def _router(monkeypatch, models, ranked):
    """Fake Ollama discovery and router; returns both mocks."""
    discover = Mock(return_value=list(models))
    rank = Mock(return_value=list(ranked))
    monkeypatch.setattr(ollama_client, "ollama_auto_candidates", discover)
    monkeypatch.setattr(model_router, "route_ollama_model_with_router", rank)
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

    # Option A (#84): untried Ollama candidates c, d remain available, so approve resumes
    # without calling the router, and the next call prioritizes c, d ahead of failed a, b.
    assert main.apply_approve(fresh) is True
    assert fresh.state["state"] == "IMPLEMENTING"
    discover.assert_called_once_with(fresh, "developer_junior", force_refresh=True)
    rank.assert_not_called()

    # Next call tries untried models c and d; once all four fail, approve refuses.
    _router(monkeypatch, MODELS, MODELS)
    monkeypatch.setitem(model_calls.ADAPTERS, "ollama", Mock(return_value=PROSE))
    with pytest.raises(RuntimeError):
        fresh.call_role_model_routes("developer_junior", "p")
    assert fresh.state["task_last_routes"]["T1"]["routes"] == [
        ["ollama", "c"],
        ["ollama", "d"],
    ]
    fresh.state.update(
        state="WAITING_FOR_OWNER",
        human_review_source="Developer",
        resume_state="IMPLEMENTING",
        pass_state="IMPLEMENTING",
    )
    discover2, rank2 = _router(monkeypatch, MODELS, new_order)
    assert main.apply_approve(fresh) is False
    assert fresh.state["state"] == "WAITING_FOR_OWNER"
    discover2.assert_called_once_with(fresh, "developer_junior", force_refresh=True)
    rank2.assert_not_called()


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
    task_planning._carry_over_task_state(
        replanned, [{"id": "T1", "description": "new"}], json.dumps
    )
    assert "T1" not in replanned["task_last_routes"]

    from orchestrator.cli import run_lifecycle

    run_lifecycle._reset_run_fields(app)

    assert "task_last_routes" not in app.state


def test_non_developer_calls_record_nothing(initialized_orchestrator, monkeypatch):
    app = initialized_orchestrator
    app.config["ollama_router_enabled"] = False
    app.config["role_model_routes"]["manager"] = [["codex", "auto"]]
    app.state.update(state="IMPLEMENTING", active_task_id="T1")
    monkeypatch.setitem(model_calls.ADAPTERS, "codex", Mock(return_value="ok"))

    assert app.call_role_model_routes("manager", "p") == "ok"
    assert "task_last_routes" not in app.state


def test_continue_uses_recorded_routes_without_calling_router(
    initialized_orchestrator, monkeypatch
):
    app = _paused_after_developer_call(initialized_orchestrator, monkeypatch)
    app.config_path.write_text(json.dumps(app.config), encoding="utf-8")
    app.save_state()
    fresh = AgentOrchestrator(app.workspace)
    fresh.load_config_and_state()
    discover, rank = _router(monkeypatch, ["a", "b"], ["b", "a"])

    assert main.apply_continue(fresh) is False
    assert fresh.state["state"] == "WAITING_FOR_OWNER"
    discover.assert_called_once_with(fresh, "developer_junior", force_refresh=True)
    rank.assert_not_called()

    assert main.apply_continue(fresh, clear_route_failures=True) is True
    assert fresh.state["state"] == "IMPLEMENTING"


def test_approve_resumes_when_call_stopped_by_developer_call_limit(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    app.config["role_model_routes"]["developer_junior"] = [["ollama", "auto"]]
    app.config["ollama_router_enabled"] = True
    app.config["developer_contract_retries_per_route"] = 0
    app.config["max_developer_calls_per_task"] = 1
    app.state.update(
        state="IMPLEMENTING",
        active_task_id="T1",
        tasks=[{"id": "T1", "rd_level": "junior", "revisions": 2}],
    )
    _router(monkeypatch, MODELS, MODELS)
    monkeypatch.setattr(AgentOrchestrator, "record_implementation_approval", Mock())
    monkeypatch.setitem(model_calls.ADAPTERS, "ollama", Mock(return_value=PROSE))

    with pytest.raises(DeveloperCallLimitReached):
        app.call_role_model_routes("developer_junior", "p")

    assert app.state["task_last_routes"]["T1"]["routes"] == [
        ["ollama", "a"],
        ["ollama", "b"],
    ]
    assert list(app.state["task_contract_failures"]["T1"]) == ["ollama/a"]

    app.state.update(
        state="WAITING_FOR_OWNER",
        human_review_source="Developer",
        resume_state="IMPLEMENTING",
        pass_state="IMPLEMENTING",
    )
    discover, rank = _router(monkeypatch, MODELS, ["a"])

    assert main.apply_approve(app) is True
    discover.assert_called_once_with(app, "developer_junior", force_refresh=True)
    rank.assert_not_called()


def test_backend_override_does_not_invalidate_recorded_routes(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    app.config["role_model_routes"]["developer_junior"] = [
        ["ollama", "auto"],
        ["agy", "m"],
    ]
    app.config["ollama_router_enabled"] = True
    app.config["max_ollama_routes_per_call"] = 1
    app.config["developer_contract_retries_per_route"] = 0
    app.state.update(
        state="IMPLEMENTING",
        active_task_id="T1",
        tasks=[{"id": "T1", "rd_level": "junior", "revisions": 2}],
    )
    _router(monkeypatch, MODELS, MODELS)
    monkeypatch.setattr(AgentOrchestrator, "record_implementation_approval", Mock())
    monkeypatch.setitem(model_calls.ADAPTERS, "ollama", Mock(return_value=PROSE))
    monkeypatch.setitem(model_calls.ADAPTERS, "agy", Mock(return_value=PROSE))

    with pytest.raises(RuntimeError):
        app.call_role_model_routes("developer_junior", "p")

    app.state.update(
        state="WAITING_FOR_OWNER",
        human_review_source="Developer",
        resume_state="IMPLEMENTING",
        pass_state="IMPLEMENTING",
        task_backend_overrides={"T1": "agy"},
    )
    discover, rank = _router(monkeypatch, ["a"], ["a"])

    assert main.apply_approve(app) is False
    discover.assert_called_once_with(app, "developer_junior", force_refresh=True)
    rank.assert_not_called()


def test_second_developer_call_overwrites_last_routes_but_keeps_first_routes(
    initialized_orchestrator, monkeypatch
):
    app = _paused_after_developer_call(
        initialized_orchestrator, monkeypatch, [PROSE, RuntimeError("timeout")]
    )
    first_recorded = list(app.state["task_first_routes"]["T1"])
    assert first_recorded[2:4] == ["ollama", "a"]
    assert main.apply_approve(app) is True

    _router(monkeypatch, MODELS, ["c", "d", "a", "b"])
    monkeypatch.setitem(model_calls.ADAPTERS, "ollama", Mock(return_value=PROSE))
    with pytest.raises(RuntimeError):
        app.call_role_model_routes("developer_junior", "p")

    assert app.state["task_last_routes"]["T1"]["routes"] == [
        ["ollama", "c"],
        ["ollama", "d"],
    ]
    assert app.state["task_first_routes"]["T1"] == first_recorded

    app.state.update(
        state="WAITING_FOR_OWNER",
        human_review_source="Developer",
        resume_state="IMPLEMENTING",
        pass_state="IMPLEMENTING",
    )
    discover, rank = _router(monkeypatch, ["a", "c", "d"], ["c", "d", "a"])

    assert main.apply_approve(app) is False
    discover.assert_called_once_with(app, "developer_junior", force_refresh=True)
    rank.assert_not_called()


def test_empty_selected_routes_fall_back_only_when_ollama_candidates_change(
    initialized_orchestrator, monkeypatch
):
    app = _paused_after_developer_call(initialized_orchestrator, monkeypatch)
    app.state["state"] = "IMPLEMENTING"
    _router(monkeypatch, [], [])

    with pytest.raises(RuntimeError):
        app.call_role_model_routes("developer_junior", "p")

    assert app.state["task_last_routes"]["T1"]["routes"] == []
    assert app.state["task_last_routes"]["T1"]["ollama_candidates"] == []
    app.state.update(
        state="WAITING_FOR_OWNER",
        human_review_source="Developer",
        resume_state="IMPLEMENTING",
        pass_state="IMPLEMENTING",
    )
    discover_down, rank_down = _router(monkeypatch, [], [])
    assert main.apply_approve(app) is True
    discover_down.assert_called_once_with(app, "developer_junior", force_refresh=True)
    rank_down.assert_not_called()

    app.state.update(
        state="WAITING_FOR_OWNER",
        human_review_source="Developer",
        resume_state="IMPLEMENTING",
        pass_state="IMPLEMENTING",
    )
    discover_up, _ = _router(monkeypatch, ["c", "d"], ["c", "d"])
    assert main.apply_approve(app) is True
    assert discover_up.call_count >= 1


@pytest.mark.parametrize(
    "corrupt_value",
    ["missing", None, {"T1": "not-a-dict"}, {"T2": {"inputs": [], "routes": []}}],
    ids=["missing-key", "none", "non-dict-entry", "other-task-only"],
)
def test_missing_or_malformed_record_falls_back_to_route_expansion(
    initialized_orchestrator, monkeypatch, corrupt_value
):
    app = _paused_after_developer_call(initialized_orchestrator, monkeypatch)
    if corrupt_value == "missing":
        app.state.pop("task_last_routes", None)
    else:
        app.state["task_last_routes"] = corrupt_value

    discover, _ = _router(monkeypatch, ["a", "b"], ["a", "b"])
    assert main.apply_approve(app) is False
    discover.assert_called_once()

    discover2, _ = _router(monkeypatch, ["c", "d"], ["c", "d"])
    assert main.apply_approve(app) is True
    discover2.assert_called_once()


@pytest.mark.parametrize(
    ("cooling_backend", "expected"),
    [("agy", False), ("ollama", True)],
    ids=["untried-backend-cooling", "failed-backend-cooling"],
)
def test_partial_backend_cooldown_filters_only_cooling_recorded_routes(
    initialized_orchestrator, monkeypatch, cooling_backend, expected
):
    app = initialized_orchestrator
    app.config["role_model_routes"]["developer_junior"] = [
        ["ollama", "auto"],
        ["agy", "m"],
    ]
    app.config["ollama_router_enabled"] = False
    app.config["max_ollama_routes_per_call"] = 1
    app.config["developer_contract_retries_per_route"] = 0
    app.state.update(
        state="IMPLEMENTING",
        active_task_id="T1",
        tasks=[{"id": "T1", "rd_level": "junior", "revisions": 2}],
    )
    _router(monkeypatch, MODELS, MODELS)
    monkeypatch.setattr(AgentOrchestrator, "record_implementation_approval", Mock())
    monkeypatch.setitem(model_calls.ADAPTERS, "ollama", Mock(return_value=PROSE))
    monkeypatch.setitem(
        model_calls.ADAPTERS, "agy", Mock(side_effect=RuntimeError("timeout"))
    )

    with pytest.raises(RuntimeError):
        app.call_role_model_routes("developer_junior", "p")

    app.state.update(
        state="WAITING_FOR_OWNER",
        human_review_source="Developer",
        resume_state="IMPLEMENTING",
        pass_state="IMPLEMENTING",
        quota_exhausted_backends={cooling_backend: time.time() + 3600},
    )
    discover, rank = _router(monkeypatch, ["a"], ["a"])

    assert main.apply_approve(app) is expected
    if cooling_backend == "ollama":
        discover.assert_not_called()
    else:
        discover.assert_called_once_with(app, "developer_junior", force_refresh=True)
    rank.assert_not_called()


def test_in_place_config_mutation_invalidates_recorded_routes(
    initialized_orchestrator, monkeypatch
):
    app = _paused_after_developer_call(initialized_orchestrator, monkeypatch)
    app.config["role_model_routes"]["developer_junior"].append(["agy", "m"])

    assert main.apply_approve(app) is True


def test_role_model_tiers_change_invalidates_recorded_routes(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    app.config.setdefault("role_model_backends", {})["developer_junior"] = "ollama"
    app.config.setdefault("role_model_tiers", {})["developer_junior"] = ["a", "b"]
    app = _paused_after_developer_call(app, monkeypatch)
    app.config["role_model_tiers"]["developer_junior"] = ["c", "d"]
    _router(monkeypatch, ["c", "d"], ["c", "d"])

    assert main.apply_approve(app) is True


def test_replan_preserves_last_routes_for_unchanged_task(
    initialized_orchestrator, monkeypatch
):
    app = _paused_after_developer_call(initialized_orchestrator, monkeypatch)
    t2_task = {"id": "T2", "description": "keep me", "rd_level": "junior"}
    app.state["tasks"].append(dict(t2_task))
    app.state["task_last_routes"]["T2"] = {
        "inputs": ["developer_junior"],
        "routes": [["ollama", "c"]],
    }
    replanned = dict(app.state)
    task_planning._carry_over_task_state(
        replanned,
        [{"id": "T1", "description": "changed"}, dict(t2_task)],
        json.dumps,
    )

    assert "T1" not in replanned["task_last_routes"]
    assert replanned["task_last_routes"]["T2"] == {
        "inputs": ["developer_junior"],
        "routes": [["ollama", "c"]],
    }


def test_developer_call_outside_implementing_records_nothing(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    app.config["ollama_router_enabled"] = False
    app.config["role_model_routes"]["developer_junior"] = [["codex", "auto"]]
    app.state.update(state="REVIEWING_CODE", active_task_id="T1")
    monkeypatch.setitem(model_calls.ADAPTERS, "codex", Mock(return_value="ok"))

    assert app.call_role_model_routes("developer_junior", "p") == "ok"
    assert "task_last_routes" not in app.state


def _paused_with_mixed_routes(app, monkeypatch, initial_models):
    app.config["role_model_routes"]["developer_junior"] = [
        ["codex", "auto"],
        ["agy", "m"],
        ["ollama", "auto"],
    ]
    app.config["ollama_router_enabled"] = True
    app.config["developer_contract_retries_per_route"] = 0
    app.state.update(
        state="IMPLEMENTING",
        active_task_id="T1",
        tasks=[{"id": "T1", "rd_level": "junior", "revisions": 2}],
    )
    discover, _ = _router(monkeypatch, initial_models, initial_models)
    monkeypatch.setattr(AgentOrchestrator, "record_implementation_approval", Mock())
    for backend in ("codex", "agy", "ollama"):
        monkeypatch.setitem(model_calls.ADAPTERS, backend, Mock(return_value=PROSE))
    with pytest.raises(RuntimeError):
        app.call_role_model_routes("developer_junior", "p")
    assert discover.call_count == 1
    app.state.update(
        state="WAITING_FOR_OWNER",
        human_review_source="Developer",
        resume_state="IMPLEMENTING",
        pass_state="IMPLEMENTING",
    )
    return app


@pytest.mark.parametrize(
    ("before_models", "after_models", "expected", "router_called"),
    [
        ([], ["a"], True, None),
        (["a"], ["a", "b"], True, None),
        ([], [], False, False),
    ],
    ids=["ollama-recovered", "allowed-model-added", "ollama-still-down"],
)
def test_mixed_routes_recheck_ollama_candidates(
    initialized_orchestrator,
    monkeypatch,
    before_models,
    after_models,
    expected,
    router_called,
):
    app = _paused_with_mixed_routes(
        initialized_orchestrator, monkeypatch, before_models
    )
    discover, rank = _router(monkeypatch, after_models, after_models)

    assert main.apply_approve(app) is expected
    if router_called is False:
        discover.assert_called_once_with(app, "developer_junior", force_refresh=True)
        rank.assert_not_called()
    else:
        assert discover.call_count >= 1


def test_legacy_record_without_ollama_candidates_falls_back_to_expansion(
    initialized_orchestrator, monkeypatch
):
    app = _paused_with_mixed_routes(initialized_orchestrator, monkeypatch, [])
    app.state["task_last_routes"]["T1"].pop("ollama_candidates", None)
    discover, _ = _router(monkeypatch, ["a"], ["a"])

    assert main.apply_approve(app) is True
    assert discover.call_count >= 1


@pytest.mark.parametrize("new_order", [MODELS, ["c", "a", "b", "d"]])
def test_without_a_record_approve_does_not_depend_on_router_order(
    initialized_orchestrator, monkeypatch, new_order
):
    app = _paused_after_developer_call(initialized_orchestrator, monkeypatch)
    app.state.pop("task_last_routes")
    _, rank = _router(monkeypatch, MODELS, new_order)

    assert main.apply_approve(app) is True
    rank.assert_not_called()


def test_without_a_record_approve_refuses_when_every_candidate_failed(
    initialized_orchestrator, monkeypatch
):
    app = _paused_after_developer_call(initialized_orchestrator, monkeypatch)
    app.state.pop("task_last_routes")
    _, rank = _router(monkeypatch, ["a", "b"], ["a", "b"])

    assert main.apply_approve(app) is False
    assert app.state["state"] == "WAITING_FOR_OWNER"
    rank.assert_not_called()


def test_without_a_record_an_untried_cloud_route_allows_retry(
    initialized_orchestrator, monkeypatch
):
    app = _paused_after_developer_call(initialized_orchestrator, monkeypatch)
    app.state.pop("task_last_routes")
    app.config["role_model_routes"]["developer_junior"].append(["agy", "m"])
    _, rank = _router(monkeypatch, ["a", "b"], ["a", "b"])

    assert main.apply_approve(app) is True

    app.state["task_contract_failures"]["T1"]["agy/m"] = "bad"
    app.state.update(
        state="WAITING_FOR_OWNER",
        human_review_source="Developer",
        resume_state="IMPLEMENTING",
        pass_state="IMPLEMENTING",
    )
    assert main.apply_approve(app) is False
    rank.assert_not_called()


def test_without_a_record_a_zero_ollama_limit_ignores_local_models(
    initialized_orchestrator, monkeypatch
):
    app = _paused_after_developer_call(initialized_orchestrator, monkeypatch)
    app.state.pop("task_last_routes")
    app.config["max_ollama_routes_per_call"] = 0
    app.config["role_model_routes"]["developer_junior"] = [
        ["agy", "m"],
        ["ollama", "auto"],
    ]
    app.state["task_contract_failures"] = {"T1": {"agy/m": "bad"}}
    _, rank = _router(monkeypatch, MODELS, MODELS)

    assert main.apply_approve(app) is False
    rank.assert_not_called()


def test_without_a_record_continue_checks_all_usable_candidates_without_router(
    initialized_orchestrator, monkeypatch
):
    app = _paused_after_developer_call(initialized_orchestrator, monkeypatch)
    app.state.pop("task_last_routes")
    _, rank = _router(monkeypatch, ["a", "b"], ["a", "b"])

    assert main.apply_continue(app) is False
    assert app.state["state"] == "WAITING_FOR_OWNER"
    rank.assert_not_called()

    _, rank2 = _router(monkeypatch, MODELS, MODELS)
    assert main.apply_continue(app) is True
    assert app.state["state"] == "IMPLEMENTING"
    rank2.assert_not_called()


def test_without_a_record_duplicate_ollama_entries_discover_only_once(
    initialized_orchestrator, monkeypatch
):
    app = _paused_after_developer_call(initialized_orchestrator, monkeypatch)
    app.state.pop("task_last_routes")
    app.config["role_model_routes"]["developer_junior"] = [
        ["ollama", "auto"],
        ["ollama", "auto"],
    ]
    discover, rank = _router(monkeypatch, ["a", "b"], ["a", "b"])

    assert main.apply_approve(app) is False
    discover.assert_called_once()
    rank.assert_not_called()


@pytest.mark.parametrize("bad_limit", [None, "not-a-number"])
def test_without_a_record_invalid_ollama_limit_falls_back_to_including_local_models(
    initialized_orchestrator, monkeypatch, bad_limit
):
    app = _paused_after_developer_call(initialized_orchestrator, monkeypatch)
    app.state.pop("task_last_routes")
    app.config["max_ollama_routes_per_call"] = bad_limit
    app.config["role_model_routes"]["developer_junior"] = [
        ["agy", "m"],
        ["ollama", "auto"],
    ]
    app.state["task_contract_failures"] = {"T1": {"agy/m": "bad"}}
    discover, rank = _router(monkeypatch, MODELS, MODELS)

    assert main.apply_approve(app) is True
    discover.assert_called_once()
    rank.assert_not_called()


@pytest.mark.parametrize("limit", [0, -3])
def test_without_a_record_non_positive_ollama_limit_skips_discovery(
    initialized_orchestrator, monkeypatch, limit
):
    app = _paused_after_developer_call(initialized_orchestrator, monkeypatch)
    app.state.pop("task_last_routes")
    app.config["max_ollama_routes_per_call"] = limit
    app.config["role_model_routes"]["developer_junior"] = [
        ["agy", "m"],
        ["ollama", "auto"],
    ]
    app.state["task_contract_failures"] = {"T1": {"agy/m": "bad"}}
    discover, rank = _router(monkeypatch, MODELS, MODELS)

    assert main.apply_approve(app) is False
    discover.assert_not_called()
    rank.assert_not_called()


def test_stale_record_with_new_candidate_beyond_limit_allows_retry_without_router(
    initialized_orchestrator, monkeypatch
):
    app = _paused_after_developer_call(initialized_orchestrator, monkeypatch)
    app.state["task_last_routes"]["T1"]["ollama_candidates"] = ["a", "b"]
    discover, rank = _router(monkeypatch, ["a", "b", "c"], ["a", "b", "c"])

    assert main.apply_approve(app) is True
    assert discover.call_count >= 1
    rank.assert_not_called()


def test_without_a_record_cooling_cloud_backend_is_skipped_in_fallback(
    initialized_orchestrator, monkeypatch
):
    app = _paused_after_developer_call(initialized_orchestrator, monkeypatch)
    app.state.pop("task_last_routes")
    app.config["role_model_routes"]["developer_junior"] = [
        ["agy", "m"],
        ["ollama", "auto"],
    ]
    app.state["quota_exhausted_backends"] = {"agy": time.time() + 3600}
    discover, rank = _router(monkeypatch, ["a", "b"], ["a", "b"])

    assert main.apply_approve(app) is False
    discover.assert_called_once()
    rank.assert_not_called()

    app.state["quota_exhausted_backends"]["ollama"] = time.time() + 3600
    discover2, rank2 = _router(monkeypatch, ["a", "b"], ["a", "b"])

    assert main.apply_approve(app) is True
    discover2.assert_not_called()
    rank2.assert_not_called()


def _pause_via_call_agent_with_empty_routes(app, monkeypatch, backend):
    app.config["role_model_routes"]["developer_junior"] = []
    app.config["backends"]["developer_junior"] = backend
    app.config["ollama_router_enabled"] = False
    app.config["developer_contract_retries_per_route"] = 0
    app.state.update(
        state="IMPLEMENTING",
        active_task_id="T1",
        tasks=[{"id": "T1", "rd_level": "junior", "revisions": 2}],
    )
    monkeypatch.setattr(AgentOrchestrator, "prepare_implementation", Mock())
    monkeypatch.setattr(vendor_quota, "backend_available", Mock(return_value=True))
    monkeypatch.setattr(AgentOrchestrator, "record_implementation_approval", Mock())
    monkeypatch.setitem(model_calls.ADAPTERS, backend, Mock(return_value=PROSE))
    with pytest.raises(RuntimeError, match="All configured routes failed"):
        app.call_agent("developer_junior", "p")
    app.state.update(
        state="WAITING_FOR_OWNER",
        human_review_source="Developer",
        resume_state="IMPLEMENTING",
        pass_state="IMPLEMENTING",
    )
    return app


def test_empty_routes_switching_backend_invalidates_record_and_allows_retry(
    initialized_orchestrator, monkeypatch
):
    app = _pause_via_call_agent_with_empty_routes(
        initialized_orchestrator, monkeypatch, "codex"
    )
    assert "T1" in app.state["task_last_routes"]
    assert main.apply_approve(app) is False
    assert main.apply_continue(app) is False

    app.config["backends"]["developer_junior"] = "agy"
    assert model_calls.recorded_task_routes(app, "T1", "developer_junior") is None
    assert main.apply_approve(app) is True

    app.state.update(
        state="WAITING_FOR_OWNER",
        human_review_source="Developer",
        resume_state="IMPLEMENTING",
        pass_state="IMPLEMENTING",
    )
    assert main.apply_continue(app) is True


def test_empty_routes_ollama_new_candidate_invalidates_record_and_allows_retry(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    app.config["max_ollama_routes_per_call"] = 2
    _router(monkeypatch, ["a", "b"], ["a", "b"])
    _pause_via_call_agent_with_empty_routes(app, monkeypatch, "ollama")
    discover_same, rank_same = _router(monkeypatch, ["a", "b"], ["a", "b"])
    assert main.apply_approve(app) is False
    discover_same.assert_called_once_with(app, "developer_junior", force_refresh=True)
    rank_same.assert_not_called()

    discover_new, rank_new = _router(monkeypatch, ["a", "b", "c"], ["a", "b", "c"])
    assert model_calls.recorded_task_routes(app, "T1", "developer_junior") is None
    discover_new.assert_called_once_with(app, "developer_junior", force_refresh=True)
    assert main.apply_approve(app) is True
    rank_new.assert_not_called()

    app.state.update(
        state="WAITING_FOR_OWNER",
        human_review_source="Developer",
        resume_state="IMPLEMENTING",
        pass_state="IMPLEMENTING",
    )
    _, rank_cont = _router(monkeypatch, ["a", "b", "c"], ["a", "b", "c"])
    assert main.apply_continue(app) is True
    rank_cont.assert_not_called()


def test_empty_routes_without_record_checks_configured_backend_routes(
    initialized_orchestrator, monkeypatch
):
    app = _pause_via_call_agent_with_empty_routes(
        initialized_orchestrator, monkeypatch, "codex"
    )
    app.state.pop("task_last_routes")

    assert main.apply_approve(app) is False
    assert main.apply_continue(app) is False

    app.config["backends"]["developer_junior"] = "agy"
    assert main.apply_approve(app) is True
