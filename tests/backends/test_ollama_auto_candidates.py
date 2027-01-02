"""Ollama `auto` routing may only pick among the models the owner configured."""

from unittest.mock import Mock

import pytest
import requests

from orchestrator.backends import (
    model_router,
    ollama_client,
    ollama_endpoint,
    vendor_quota,
)

INSTALLED = {"a:1": {}, "b:1": {}, "c:1": {}}


def _arrange(app, monkeypatch, *, role_tiers=None, model_tiers=(), installed=INSTALLED):
    """Configure tiers for qa_middle and stub discovery plus the router."""
    app.config["role_model_backends"]["qa_middle"] = "ollama"
    app.config["role_model_tiers"]["qa_middle"] = list(role_tiers or [])
    app.config["model_tiers"]["ollama"] = list(model_tiers)
    monkeypatch.setattr(
        ollama_client, "discover_ollama_chat_models", Mock(return_value=dict(installed))
    )
    router = Mock(side_effect=lambda app, role, candidates, *a, **k: list(candidates))
    monkeypatch.setattr(model_router, "route_ollama_model_with_router", router)
    return router


def _warnings(monkeypatch):
    captured = []
    monkeypatch.setattr("orchestrator.core.log.log_warning", captured.append)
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

    assert ollama_client.ollama_auto_candidates(
        app, "qa_middle", force_refresh=True
    ) == ["b:1"]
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

    assert list(ollama_client.discover_ollama_chat_models(app, only=["b:1"])) == ["b:1"]
    assert list(ollama_client.discover_ollama_chat_models(app)) == ["a:1", "b:1"]


def test_call_role_model_routes_only_tries_allowed_models(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    _arrange(app, monkeypatch, role_tiers=["b:1"])
    app.config["role_model_routes"]["qa_middle"] = [["ollama", "auto"]]
    monkeypatch.setattr(vendor_quota, "backend_available", Mock(return_value=True))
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
    monkeypatch.setattr(vendor_quota, "backend_available", Mock(return_value=True))
    app.state["tasks"] = [{"id": "T1", "rd_level": "junior"}]
    app.state["task_contract_failures"] = {"T1": {"ollama/b:1": "bad"}}
    app.state["task_failed_model_routes"] = {"T1": ["ollama/b:1"]}

    from orchestrator.cli import owner_actions

    assert (
        owner_actions._all_available_developer_routes_failed_contract(app, "T1") is True
    )
    router.assert_not_called()


def test_router_still_ranks_restricted_candidates_after_discovery(
    initialized_orchestrator, monkeypatch
):
    """Restricted discovery must not hide the installed router model from routing."""
    app = initialized_orchestrator
    app.config["role_model_backends"]["qa_middle"] = "ollama"
    app.config["role_model_tiers"]["qa_middle"] = ["b:1", "c:1"]
    app.config["model_tiers"]["ollama"] = []
    app.config["ollama_router_enabled"] = True
    app.config["ollama_router_model"] = "d3:4b"
    shown = []
    routed_choices = []

    def request(orchestrator, method, url, **kwargs):
        if url.endswith("/api/tags"):
            body = {
                "models": [
                    {"name": "d3:4b"},
                    {"name": "a:1"},
                    {"name": "b:1"},
                    {"name": "c:1"},
                ]
            }
        elif url.endswith("/api/show"):
            shown.append(kwargs["json"]["model"])
            body = {"capabilities": ["completion"]}
        elif url.endswith("/v1/systemone"):
            choices = set(kwargs["json"]["questions"]["selected_model"]["criteria"])
            routed_choices.append(choices)
            body = {
                "answers": {
                    "selected_model": {
                        "choice": "c:1",
                        "probabilities": {"b:1": 0.2, "c:1": 0.8},
                        "confidence": 0.8,
                    }
                }
            }
        else:
            raise AssertionError(f"unexpected URL: {url}")
        return Mock(status_code=200, json=lambda: body)

    monkeypatch.setattr(ollama_endpoint, "request", request)

    selected = app.get_active_model_for_role("qa_middle", "ollama")

    assert shown == ["b:1", "c:1"]
    assert routed_choices == [{"b:1", "c:1"}]
    assert selected == "c:1"


@pytest.mark.parametrize(
    ("configured", "installed_name"),
    [("gemma4", "gemma4:latest"), ("gemma4:latest", "gemma4")],
)
def test_tag_matching_matches_latest_in_both_directions(
    initialized_orchestrator, monkeypatch, configured, installed_name
):
    app = initialized_orchestrator
    app.config["role_model_backends"]["qa_middle"] = "ollama"
    app.config["role_model_tiers"]["qa_middle"] = [configured]
    app.config["model_tiers"]["ollama"] = []
    shown = []

    def request(orchestrator, method, url, **kwargs):
        if url.endswith("/api/tags"):
            body = {"models": [{"name": installed_name}, {"name": "other:1"}]}
        else:
            shown.append(kwargs["json"]["model"])
            body = {"capabilities": ["completion"]}
        return Mock(status_code=200, json=lambda: body)

    monkeypatch.setattr(ollama_endpoint, "request", request)

    assert ollama_client.ollama_auto_candidates(
        app, "qa_middle", force_refresh=True
    ) == [installed_name]
    assert shown == [installed_name]


def test_inspection_failure_keeps_only_configured_model_and_skips_cache(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    app.config["role_model_backends"]["qa_middle"] = "ollama"
    app.config["role_model_tiers"]["qa_middle"] = ["b:1"]
    app.config["model_tiers"]["ollama"] = []
    shown = []

    def request(orchestrator, method, url, **kwargs):
        if url.endswith("/api/tags"):
            return Mock(
                status_code=200,
                json=lambda: {"models": [{"name": "a:1"}, {"name": "b:1"}]},
            )
        shown.append(kwargs["json"]["model"])
        raise requests.Timeout("cold start")

    monkeypatch.setattr(ollama_endpoint, "request", request)

    assert ollama_client.ollama_auto_candidates(
        app, "qa_middle", force_refresh=True
    ) == ["b:1"]
    assert shown == ["b:1"]
    assert getattr(app, "_ollama_chat_models_cache", None) is None


def test_role_tiers_with_only_auto_selectors_fall_back_to_model_tiers(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    _arrange(
        app,
        monkeypatch,
        role_tiers=["auto", "auto:fast", ""],
        model_tiers=["c:1"],
    )

    assert ollama_client.ollama_auto_candidates(app, "qa_middle") == ["c:1"]


def test_non_ollama_role_tiers_fall_back_to_ollama_model_tiers(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    _arrange(app, monkeypatch, model_tiers=["c:1"])
    app.config["role_model_backends"]["manager"] = "codex"
    app.config["role_model_tiers"]["manager"] = ["a:1"]

    assert ollama_client.ollama_auto_candidates(app, "manager") == ["c:1"]


def test_router_model_in_tiers_is_excluded_from_candidates(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    app.config["role_model_backends"]["qa_middle"] = "ollama"
    app.config["role_model_tiers"]["qa_middle"] = ["d3:4b"]
    app.config["model_tiers"]["ollama"] = []
    app.config["ollama_router_model"] = "d3:4b"
    warnings = _warnings(monkeypatch)
    shown = []

    def request(orchestrator, method, url, **kwargs):
        if url.endswith("/api/tags"):
            body = {"models": [{"name": "d3:4b"}, {"name": "a:1"}]}
        else:
            shown.append(kwargs["json"]["model"])
            body = {"capabilities": ["completion"]}
        return Mock(status_code=200, json=lambda: body)

    monkeypatch.setattr(ollama_endpoint, "request", request)

    assert (
        ollama_client.ollama_auto_candidates(app, "qa_middle", force_refresh=True) == []
    )
    assert shown == []
    assert any("d3:4b" in text for text in warnings)


def test_call_role_model_routes_skips_ollama_when_no_configured_model_installed(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    _arrange(app, monkeypatch, role_tiers=["x:1"], installed={"a:1": {}})
    app.config["role_model_routes"]["qa_middle"] = [
        ["ollama", "auto"],
        ["codex", "auto"],
    ]
    warnings = _warnings(monkeypatch)
    monkeypatch.setattr(vendor_quota, "backend_available", Mock(return_value=True))
    ollama_call = Mock()
    monkeypatch.setattr(app, "call_agent_ollama_fallback", ollama_call)
    monkeypatch.setattr(app, "call_codex", Mock(return_value="codex-ok"))

    assert app.call_role_model_routes("qa_middle", "prompt") == "codex-ok"
    ollama_call.assert_not_called()
    assert any("x:1" in text for text in warnings)


def test_two_different_restricted_scopes_do_not_share_cache(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    app.config["role_model_backends"]["qa_senior"] = "ollama"
    app.config["role_model_backends"]["qa_middle"] = "ollama"
    app.config["role_model_tiers"]["qa_senior"] = ["a:1"]
    app.config["role_model_tiers"]["qa_middle"] = ["b:1"]
    app.config["model_tiers"]["ollama"] = []

    def request(orchestrator, method, url, **kwargs):
        if url.endswith("/api/tags"):
            body = {"models": [{"name": "a:1"}, {"name": "b:1"}]}
        else:
            body = {"capabilities": ["completion"]}
        return Mock(status_code=200, json=lambda: body)

    monkeypatch.setattr(ollama_endpoint, "request", request)

    assert ollama_client.ollama_auto_candidates(app, "qa_senior") == ["a:1"]
    assert ollama_client.ollama_auto_candidates(app, "qa_middle") == ["b:1"]


def test_endpoint_invalidation_returns_empty_for_restricted_discovery(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    app.config["ollama_url"] = "auto"
    app._resolved_ollama_url = "http://host-a:11434"
    monkeypatch.setattr(
        ollama_endpoint, "resolve", Mock(return_value="http://host-a:11434")
    )

    def request(orchestrator, method, url, **kwargs):
        if url.endswith("/api/tags"):
            body = {"models": [{"name": "a:1"}, {"name": "b:1"}]}
        else:
            orchestrator._resolved_ollama_url = "http://host-b:11434"
            body = {"capabilities": ["completion"]}
        return Mock(status_code=200, json=lambda: body)

    monkeypatch.setattr(ollama_endpoint, "request", request)

    assert (
        ollama_client.discover_ollama_chat_models(app, force_refresh=True, only=["b:1"])
        == {}
    )
