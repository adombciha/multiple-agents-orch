"""Ollama `auto` routing may only pick among the models the owner configured."""

from unittest.mock import Mock

import pytest

from orchestrator import main
from orchestrator.core import backends, ollama_endpoint
from orchestrator.core import state as core_state

INSTALLED = {"a:1": {}, "b:1": {}, "c:1": {}}


def _arrange(app, monkeypatch, *, role_tiers=None, model_tiers=(), installed=INSTALLED):
    """Configure tiers for qa_middle and stub discovery plus the router."""
    app.config["role_model_backends"]["qa_middle"] = "ollama"
    app.config["role_model_tiers"]["qa_middle"] = list(role_tiers or [])
    app.config["model_tiers"]["ollama"] = list(model_tiers)
    monkeypatch.setattr(
        backends, "discover_ollama_chat_models", Mock(return_value=dict(installed))
    )
    router = Mock(side_effect=lambda app, role, candidates, *a, **k: list(candidates))
    monkeypatch.setattr(backends, "route_ollama_model_with_router", router)
    return router


def _warnings(monkeypatch):
    captured = []
    monkeypatch.setattr(core_state, "log_warning", captured.append)
    return captured


def test_role_tiers_limit_auto_candidates(initialized_orchestrator, monkeypatch):
    app = initialized_orchestrator
    router = _arrange(app, monkeypatch, role_tiers=["b:1"])
    router.side_effect = None
    router.return_value = ["a:1", "b:1"]

    assert app.get_active_model_for_role("qa_middle", "ollama") == "b:1"
    assert router.call_args.args[2] == ["b:1"]


def test_model_tiers_used_when_role_has_no_tiers(initialized_orchestrator, monkeypatch):
    app = initialized_orchestrator
    router = _arrange(app, monkeypatch, model_tiers=["c:1"])

    assert app.get_active_model_for_role("qa_middle", "ollama") == "c:1"
    assert router.call_args.args[2] == ["c:1"]


def test_no_tiers_keeps_full_inventory(initialized_orchestrator, monkeypatch):
    app = initialized_orchestrator
    router = _arrange(app, monkeypatch)

    app.get_active_model_for_role("qa_middle", "ollama")
    assert router.call_args.args[2] == ["a:1", "b:1", "c:1"]


def test_codex_role_tiers_do_not_restrict_ollama(initialized_orchestrator, monkeypatch):
    app = initialized_orchestrator
    router = _arrange(app, monkeypatch)
    app.config["role_model_backends"]["manager"] = "codex"
    app.config["role_model_tiers"]["manager"] = ["auto", "auto:gemini-neon-medium"]

    app.get_active_model_for_role("manager", "ollama")
    assert router.call_args.args[2] == ["a:1", "b:1", "c:1"]


def test_missing_configured_models_returns_none_and_logs(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    router = _arrange(
        app, monkeypatch, role_tiers=["x:1", "y:1"], installed={"a:1": {}}
    )
    warnings = _warnings(monkeypatch)

    assert app.get_active_model_for_role("qa_middle", "ollama") is None
    router.assert_not_called()
    assert any("x:1" in text and "y:1" in text for text in warnings)


def test_unconfigured_installed_models_are_not_inspected(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    app.config["role_model_backends"]["qa_middle"] = "ollama"
    app.config["role_model_tiers"]["qa_middle"] = ["b:1"]
    app.config["model_tiers"]["ollama"] = []
    shown = []

    def request(orchestrator, method, url, **kwargs):
        if url.endswith("/api/tags"):
            body = {"models": [{"name": "a:1"}, {"name": "b:1"}]}
        else:
            shown.append(kwargs["json"])
            body = {"capabilities": ["completion"]}
        return Mock(status_code=200, json=lambda: body)

    monkeypatch.setattr(ollama_endpoint, "request", request)

    assert backends.ollama_auto_candidates(app, "qa_middle", force_refresh=True) == [
        "b:1"
    ]
    assert shown == [{"model": "b:1"}]


def test_restricted_and_full_discovery_do_not_share_a_cache_entry(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator

    def request(orchestrator, method, url, **kwargs):
        if url.endswith("/api/tags"):
            body = {"models": [{"name": "a:1"}, {"name": "b:1"}]}
        else:
            body = {"capabilities": ["completion"]}
        return Mock(status_code=200, json=lambda: body)

    monkeypatch.setattr(ollama_endpoint, "request", request)

    assert list(backends.discover_ollama_chat_models(app, only=["b:1"])) == ["b:1"]
    assert list(backends.discover_ollama_chat_models(app)) == ["a:1", "b:1"]


def test_call_role_model_routes_only_tries_allowed_models(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    _arrange(app, monkeypatch, role_tiers=["b:1"])
    app.config["role_model_routes"]["qa_middle"] = [["ollama", "auto"]]
    monkeypatch.setattr(backends, "backend_available", Mock(return_value=True))
    called = []

    def call_model(role, prompt, system_prompt=None, model=None, **kwargs):
        called.append(model)
        return "ok"

    monkeypatch.setattr(app, "call_agent_ollama_fallback", call_model)

    assert app.call_role_model_routes("qa_middle", "prompt") == "ok"
    assert called == ["b:1"]


def test_ollama_fallback_only_tries_allowed_models(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    _arrange(app, monkeypatch, role_tiers=["b:1"])
    called = []

    def call_ollama(prompt, system_prompt, **kwargs):
        called.append(kwargs["model"])
        return "ok"

    monkeypatch.setattr(app, "call_ollama", call_ollama)

    assert app.call_agent_ollama_fallback("qa_middle", "prompt") == "ok"
    assert called == ["b:1"]


def test_ollama_fallback_raises_naming_missing_configured_models(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    _arrange(app, monkeypatch, role_tiers=["x:1"], installed={"a:1": {}})
    warnings = _warnings(monkeypatch)
    call_ollama = Mock()
    monkeypatch.setattr(app, "call_ollama", call_ollama)

    with pytest.raises(RuntimeError, match="configured"):
        app.call_agent_ollama_fallback("qa_middle", "prompt")

    call_ollama.assert_not_called()
    assert any("x:1" in text for text in warnings)


def test_developer_contract_check_uses_only_allowed_models(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    router = _arrange(app, monkeypatch, role_tiers=["b:1"])
    app.config["role_model_backends"]["developer_junior"] = "ollama"
    app.config["role_model_tiers"]["developer_junior"] = ["b:1"]
    app.config["role_model_routes"]["developer_junior"] = [["ollama", "auto"]]
    monkeypatch.setattr(backends, "backend_available", Mock(return_value=True))
    app.state["tasks"] = [{"id": "T1", "rd_level": "junior"}]
    app.state["task_contract_failures"] = {"T1": {"ollama/b:1": "bad"}}
    app.state["task_failed_model_routes"] = {"T1": ["ollama/b:1"]}

    assert main._all_available_developer_routes_failed_contract(app, "T1") is True
    assert router.call_args.args[2] == ["b:1"]
