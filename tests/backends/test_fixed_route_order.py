from unittest.mock import Mock

import pytest

from orchestrator.backends import model_router, ollama_client, vendor_quota
from orchestrator.core.config import DEFAULT_CONFIG


def _run_local_manager(app, monkeypatch, fixed):
    """Run manager with [ollama, agy] routes and a router that prefers agy."""
    app.config["fixed_route_order"] = fixed
    app.config["model_tiers"]["ollama"] = []
    app.config["role_model_tiers"].update(qa_senior=[], qa_middle=[])
    app.config["role_model_routes"]["manager"] = [
        ["ollama", "auto"],
        ["agy", "auto:gemini-flash-medium"],
    ]
    monkeypatch.setattr(
        ollama_client,
        "discover_ollama_chat_models",
        Mock(return_value={"local-model": {}}),
    )
    rank = Mock(
        side_effect=lambda _app, _role, choices, *_args, **_kwargs: (
            ["local-model"] if choices == ["local-model"] else ["agy", "ollama"]
        )
    )
    monkeypatch.setattr(model_router, "route_ollama_model_with_router", rank)
    monkeypatch.setattr(vendor_quota, "backend_available", Mock(return_value=True))
    local = Mock(return_value="local response")
    agy = Mock(return_value="cloud response")
    monkeypatch.setattr(app, "call_agent_ollama_fallback", local)
    monkeypatch.setattr(app, "call_agy", agy)
    result = app.call_role_model_routes("manager", "small local task")
    return result, rank, local, agy


def test_fixed_role_keeps_configured_backend_order_without_backend_ranking(
    initialized_orchestrator, monkeypatch
):
    result, rank, local, agy = _run_local_manager(
        initialized_orchestrator, monkeypatch, ["manager"]
    )

    assert result == "local response"
    local.assert_called_once()
    agy.assert_not_called()
    rank.assert_called()  # the router still picks among Ollama models
    assert not any("criteria" in call.kwargs for call in rank.call_args_list)


def test_role_not_in_fixed_route_order_is_still_reordered_by_router(
    initialized_orchestrator, monkeypatch
):
    result, rank, local, agy = _run_local_manager(
        initialized_orchestrator, monkeypatch, ["developer_senior"]
    )

    assert result == "cloud response"
    agy.assert_called_once()
    local.assert_not_called()
    assert any("criteria" in call.kwargs for call in rank.call_args_list)


@pytest.mark.parametrize("fixed", [[], ["manager"]])
def test_router_disabled_keeps_configured_order_whether_or_not_role_is_fixed(
    initialized_orchestrator, monkeypatch, fixed
):
    app = initialized_orchestrator
    app.config["ollama_router_enabled"] = False
    app.config["fixed_route_order"] = fixed
    app.config["role_model_routes"]["manager"] = [
        ["codex", "auto"],
        ["agy", "auto:gemini-flash-medium"],
    ]
    rank = Mock()
    monkeypatch.setattr(model_router, "route_ollama_model_with_router", rank)
    monkeypatch.setattr(vendor_quota, "backend_available", Mock(return_value=True))
    calls = []

    def codex(*_args, **_kwargs):
        calls.append("codex")
        raise RuntimeError("codex down")

    def agy(*_args, **_kwargs):
        calls.append("agy")
        return "ok"

    monkeypatch.setattr(app, "call_codex", codex)
    monkeypatch.setattr(app, "call_agy", agy)

    assert app.call_role_model_routes("manager", "plan this task") == "ok"
    assert calls == ["codex", "agy"]
    rank.assert_not_called()


def test_fixed_route_order_defaults_to_empty():
    assert DEFAULT_CONFIG["fixed_route_order"] == []


def _cloud_routes(app, monkeypatch, role, ranked):
    """Give role [codex, agy] routes; record call order; router ranks `ranked`."""
    app.config["role_model_routes"][role] = [
        ["codex", "auto"],
        ["agy", "auto:gemini-flash-medium"],
    ]
    rank = Mock(return_value=ranked)
    monkeypatch.setattr(model_router, "route_ollama_model_with_router", rank)
    monkeypatch.setattr(vendor_quota, "backend_available", Mock(return_value=True))
    calls = []

    def codex(*_args, **_kwargs):
        calls.append("codex")
        raise RuntimeError("codex down")

    def agy(*_args, **_kwargs):
        calls.append("agy")
        return "ok"

    monkeypatch.setattr(app, "call_codex", codex)
    monkeypatch.setattr(app, "call_agy", agy)
    return rank, calls


def test_fixed_cloud_only_role_ignores_router_preference_and_falls_back_in_order(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    app.config["ollama_router_enabled"] = True
    app.config["fixed_route_order"] = ["manager"]
    rank, calls = _cloud_routes(app, monkeypatch, "manager", ["agy", "codex"])

    assert app.call_role_model_routes("manager", "plan this task") == "ok"
    assert calls == ["codex", "agy"]
    rank.assert_not_called()  # no Ollama route, so nothing for the router to pick


def test_missing_fixed_route_order_key_keeps_router_reordering(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    app.config["ollama_router_enabled"] = True
    app.config.pop("fixed_route_order", None)
    rank, calls = _cloud_routes(app, monkeypatch, "manager", ["agy", "codex"])

    assert app.call_role_model_routes("manager", "plan this task") == "ok"
    assert calls == ["agy"]
    assert any("criteria" in call.kwargs for call in rank.call_args_list)


def test_task_backend_override_still_goes_first_for_fixed_role(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    app.config["ollama_router_enabled"] = True
    app.config["fixed_route_order"] = ["developer_senior"]
    app.state.update(state="IMPLEMENTING", active_task_id="T-1")
    app.state["task_backend_overrides"] = {"T-1": "agy"}
    rank, calls = _cloud_routes(app, monkeypatch, "developer_senior", None)

    # "ok" is no valid Developer contract, so every route fails; only order matters.
    with pytest.raises(RuntimeError, match="All configured routes failed"):
        app.call_role_model_routes("developer_senior", "build it")
    assert calls[0] == "agy"
    assert calls[-1] == "codex"
    assert not any("criteria" in call.kwargs for call in rank.call_args_list)
