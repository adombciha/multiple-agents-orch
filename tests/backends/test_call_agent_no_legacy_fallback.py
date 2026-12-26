"""Empty-route roles dispatch once through core/model_calls without legacy fallback."""

from unittest.mock import Mock

import pytest

from orchestrator.core import backends, model_calls, state
from orchestrator.core.errors import LocalReviewRefused


def test_legacy_fallback_helpers_are_removed_from_state():
    assert not hasattr(state, "_fall_back_to_ollama")
    assert not hasattr(state.AgentOrchestrator, "call_agy_quota_fallback")


def test_empty_routes_codex_failure_raises_without_falling_back_to_agy_or_ollama(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    app.config["ollama_router_enabled"] = False
    app.config["role_model_routes"]["manager"] = []
    app.config["backends"]["manager"] = "codex"
    call_codex = Mock(side_effect=RuntimeError("codex down"))
    call_agy = Mock(return_value="unexpected agy")
    call_ollama = Mock(return_value="unexpected ollama")
    monkeypatch.setattr(app, "call_codex", call_codex)
    monkeypatch.setattr(app, "call_agy", call_agy)
    monkeypatch.setattr(app, "call_agent_ollama_fallback", call_ollama)

    with pytest.raises(RuntimeError, match="codex down"):
        app.call_agent("manager", "prompt")

    call_codex.assert_called_once()
    call_agy.assert_not_called()
    call_ollama.assert_not_called()


def test_empty_routes_codex_quota_error_does_not_fall_back_to_agy_or_ollama(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    app.config["ollama_router_enabled"] = False
    app.config["role_model_routes"]["manager"] = []
    app.config["backends"]["manager"] = "codex"
    call_codex = Mock(side_effect=RuntimeError("429 Too Many Requests"))
    call_agy = Mock(return_value="unexpected agy")
    call_ollama = Mock(return_value="unexpected ollama")
    monkeypatch.setattr(app, "call_codex", call_codex)
    monkeypatch.setattr(app, "call_agy", call_agy)
    monkeypatch.setattr(app, "call_agent_ollama_fallback", call_ollama)

    with pytest.raises(RuntimeError, match="429 Too Many Requests"):
        app.call_agent("manager", "prompt")

    call_agy.assert_not_called()
    call_ollama.assert_not_called()
    assert backends.backend_available(app, "codex") is False


def test_empty_routes_agy_failure_raises_without_falling_back_to_ollama(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    app.config["ollama_router_enabled"] = False
    app.config["role_model_routes"]["manager"] = []
    app.config["backends"]["manager"] = "agy"
    monkeypatch.setattr(app, "get_active_model_for_role", Mock(return_value="agy-m"))
    call_agy = Mock(side_effect=RuntimeError("agy down"))
    call_ollama = Mock(return_value="unexpected ollama")
    monkeypatch.setattr(app, "call_agy", call_agy)
    monkeypatch.setattr(app, "call_agent_ollama_fallback", call_ollama)

    with pytest.raises(RuntimeError, match="agy down"):
        app.call_agent("manager", "prompt")

    call_agy.assert_called_once()
    call_ollama.assert_not_called()


@pytest.mark.parametrize(
    "backend, expected",
    [
        ("codex", "routed-codex"),
        ("agy", "routed-agy"),
        ("ollama", "routed-ollama"),
    ],
)
def test_empty_routes_dispatches_through_model_calls_adapters(
    initialized_orchestrator, monkeypatch, backend, expected
):
    app = initialized_orchestrator
    app.config["ollama_router_enabled"] = False
    app.config["role_model_routes"]["manager"] = []
    app.config["backends"]["manager"] = backend
    monkeypatch.setattr(
        backends, "ollama_auto_candidates", Mock(return_value=["gemma4:latest"])
    )
    fakes = {
        "codex": Mock(return_value="routed-codex"),
        "agy": Mock(return_value="routed-agy"),
        "ollama": Mock(return_value="routed-ollama"),
    }
    for name, fake in fakes.items():
        monkeypatch.setitem(model_calls.ADAPTERS, name, fake)

    assert app.call_agent("manager", "prompt", "sys") == expected

    for name, fake in fakes.items():
        if name == backend:
            fake.assert_called_once()
        else:
            fake.assert_not_called()


def test_empty_routes_unknown_backend_raises_value_error(initialized_orchestrator):
    app = initialized_orchestrator
    app.config["role_model_routes"]["manager"] = []
    app.config["backends"]["manager"] = "nosuch"

    with pytest.raises(ValueError, match=r"^Unsupported backend: nosuch$"):
        app.call_agent("manager", "prompt")


def test_empty_routes_cloud_reviewer_raises_runtime_error_without_calling_agy_or_ollama(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    app.config["ollama_router_enabled"] = False
    app.config["role_model_routes"]["reviewer"] = []
    app.config["backends"]["reviewer"] = "codex"
    call_codex = Mock(side_effect=RuntimeError("codex down"))
    forbidden = Mock(side_effect=AssertionError("must not fall back"))
    monkeypatch.setattr(app, "call_codex", call_codex)
    monkeypatch.setattr(app, "call_agy", forbidden)
    monkeypatch.setattr(app, "call_agent_ollama_fallback", forbidden)

    with pytest.raises(RuntimeError, match="codex down") as exc_info:
        app.call_agent("reviewer", "Review.")

    assert not isinstance(exc_info.value, LocalReviewRefused)
    forbidden.assert_not_called()


def test_empty_routes_keeps_call_role_model_routes_returning_none(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    app.config["role_model_routes"]["manager"] = []
    forbidden = Mock(side_effect=AssertionError("must not run"))
    for name in ("codex", "agy", "ollama"):
        monkeypatch.setitem(model_calls.ADAPTERS, name, forbidden)

    assert app.call_role_model_routes("manager", "prompt") is None
    forbidden.assert_not_called()
