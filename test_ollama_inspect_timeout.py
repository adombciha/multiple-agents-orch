"""A configured Ollama model must not be dropped because /api/show was slow."""

from unittest.mock import Mock

import pytest
import requests

from orchestrator.core import backends
from orchestrator.core.config import DEFAULT_CONFIG

COMPLETION = {"capabilities": ["completion"]}


def _install(app, monkeypatch, installed, show):
    """Patch /api/tags to list `installed`; `show(model, timeout)` answers /api/show."""
    monkeypatch.setattr(
        backends.requests,
        "get",
        Mock(
            return_value=Mock(
                status_code=200,
                json=lambda: {"models": [{"name": name} for name in installed]},
            )
        ),
    )
    shown = []

    def post(url, json, timeout):
        assert url.endswith("/api/show")
        shown.append((json["model"], timeout))
        payload = show(json["model"], timeout)
        return Mock(status_code=200, json=lambda: payload)

    monkeypatch.setattr(backends.requests, "post", post)
    return shown


def _slow(error):
    def show(model, timeout):
        if model == "slow:7b":
            return COMPLETION
        raise error

    return show


def _configure(app, where):
    if where == "role_model_tiers":
        app.config["role_model_tiers"]["qa_middle"] = ["qwen3.5:9b"]
    elif where == "model_tiers":
        app.config.setdefault("model_tiers", {})["ollama"] = ["qwen3.5:9b"]
    else:
        app.config.setdefault("role_models", {})["qa_middle"] = "qwen3.5:9b"


def test_configured_model_survives_show_timeout(
    initialized_orchestrator, monkeypatch, capsys
):
    app = initialized_orchestrator
    _configure(app, "role_model_tiers")
    _install(app, monkeypatch, {"qwen3.5:9b", "slow:7b"}, _slow(requests.Timeout("t")))
    catalog = backends.discover_ollama_chat_models(app, force_refresh=True)
    assert "qwen3.5:9b" in catalog
    assert "slow:7b" in catalog
    out = capsys.readouterr().out
    assert "qwen3.5:9b" in out and "keeping it as a candidate" in out


@pytest.mark.parametrize("where", ["model_tiers", "role_models"])
def test_configured_model_in_model_tiers_or_role_models_survives_connection_error(
    initialized_orchestrator, monkeypatch, where
):
    app = initialized_orchestrator
    _configure(app, where)
    _install(
        app,
        monkeypatch,
        {"qwen3.5:9b", "slow:7b"},
        _slow(requests.ConnectionError("down")),
    )
    catalog = backends.discover_ollama_chat_models(app, force_refresh=True)
    assert "qwen3.5:9b" in catalog


def test_unconfigured_model_with_show_timeout_is_still_excluded(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    _install(app, monkeypatch, {"random:1b"}, _slow(requests.Timeout("t")))
    assert "random:1b" not in backends.discover_ollama_chat_models(
        app, force_refresh=True
    )


def test_model_without_completion_capability_is_excluded(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    _configure(app, "role_model_tiers")
    _install(
        app,
        monkeypatch,
        {"qwen3.5:9b"},
        lambda model, timeout: {"capabilities": ["embedding"]},
    )
    assert "qwen3.5:9b" not in backends.discover_ollama_chat_models(
        app, force_refresh=True
    )


def test_uncertain_inspection_is_not_cached(initialized_orchestrator, monkeypatch):
    app = initialized_orchestrator
    _configure(app, "role_model_tiers")
    state = {"fail": True}

    def show(model, timeout):
        if state["fail"]:
            raise requests.Timeout("t")
        return COMPLETION

    shown = _install(app, monkeypatch, {"qwen3.5:9b"}, show)
    backends.discover_ollama_chat_models(app, force_refresh=True)
    assert getattr(app, "_ollama_chat_models_cache", None) is None

    state["fail"] = False
    calls_before = len(shown)
    catalog = backends.discover_ollama_chat_models(app)
    assert len(shown) > calls_before
    assert catalog["qwen3.5:9b"]["capabilities"] == ["completion"]
    assert app._ollama_chat_models_cache is not None


def test_show_uses_ollama_inspect_timeout(initialized_orchestrator, monkeypatch):
    app = initialized_orchestrator
    app.config["ollama_inspect_timeout"] = 123
    app.config["ollama_router_timeout"] = 7
    shown = _install(
        app, monkeypatch, {"a:1b", "b:2b"}, lambda model, timeout: COMPLETION
    )
    backends.discover_ollama_chat_models(app, force_refresh=True)
    assert shown and all(timeout == 123 for _, timeout in shown)
    assert DEFAULT_CONFIG["ollama_inspect_timeout"] == 120
