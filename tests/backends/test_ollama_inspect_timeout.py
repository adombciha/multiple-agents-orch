"""A configured Ollama model must not be dropped because /api/show was slow."""

from unittest.mock import Mock

import pytest
import requests

from orchestrator.backends import ollama_client, ollama_endpoint
from orchestrator.core.config import DEFAULT_CONFIG

COMPLETION = {"capabilities": ["completion"]}


def _install(app, monkeypatch, installed, show):
    """Patch /api/tags to list `installed`; `show(model, timeout)` answers /api/show."""
    monkeypatch.setattr(
        ollama_client.requests,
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

    monkeypatch.setattr(ollama_client.requests, "post", post)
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
    catalog = ollama_client.discover_ollama_chat_models(app, force_refresh=True)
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
    catalog = ollama_client.discover_ollama_chat_models(app, force_refresh=True)
    assert "qwen3.5:9b" in catalog


def test_unconfigured_model_with_show_timeout_is_still_excluded(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    _install(app, monkeypatch, {"random:1b"}, _slow(requests.Timeout("t")))
    assert "random:1b" not in ollama_client.discover_ollama_chat_models(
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
    assert "qwen3.5:9b" not in ollama_client.discover_ollama_chat_models(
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
    ollama_client.discover_ollama_chat_models(app, force_refresh=True)
    assert getattr(app, "_ollama_chat_models_cache", None) is None

    state["fail"] = False
    calls_before = len(shown)
    catalog = ollama_client.discover_ollama_chat_models(app)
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
    ollama_client.discover_ollama_chat_models(app, force_refresh=True)
    assert shown and all(timeout == 123 for _, timeout in shown)
    assert DEFAULT_CONFIG["ollama_inspect_timeout"] == 120


@pytest.mark.parametrize("where", ["role_model_tiers", "model_tiers", "role_models"])
def test_isolated_config_sources_and_ignored_entries(
    initialized_orchestrator, monkeypatch, where
):
    app = initialized_orchestrator
    app.config["role_model_tiers"] = {"other": ["auto", "", None, 123]}
    app.config["model_tiers"] = {"ollama": ["auto", "", None]}
    app.config["role_models"] = {"other": "auto", "empty": "", "bad": None}
    if where == "role_model_tiers":
        app.config["role_model_tiers"]["qa_middle"] = ["custom-cold:9b"]
    elif where == "model_tiers":
        app.config["model_tiers"]["ollama"] = ["custom-cold:9b"]
    else:
        app.config["role_models"]["qa_middle"] = "custom-cold:9b"

    def show(model, timeout):
        raise requests.Timeout("cold start")

    _install(app, monkeypatch, {"custom-cold:9b", "auto:latest"}, show)
    catalog = ollama_client.discover_ollama_chat_models(app, force_refresh=True)
    assert catalog == {"custom-cold:9b": {}}


@pytest.mark.parametrize(
    "configured_name, installed_name",
    [
        ("cold-model", "cold-model:latest"),
        ("cold-model:latest", "cold-model"),
    ],
)
def test_configured_model_matches_latest_tag_variant_on_timeout(
    initialized_orchestrator, monkeypatch, configured_name, installed_name
):
    app = initialized_orchestrator
    app.config["role_model_tiers"] = {"qa_middle": [configured_name]}
    app.config["model_tiers"] = {"ollama": []}
    app.config["role_models"] = {}

    def show(model, timeout):
        raise requests.Timeout("cold start")

    _install(app, monkeypatch, {installed_name}, show)
    catalog = ollama_client.discover_ollama_chat_models(app, force_refresh=True)
    assert installed_name in catalog
    assert catalog[installed_name] == {}


def test_unconfigured_timeout_is_not_cached_and_evicts_stale_cache(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    app.config["role_model_tiers"] = {}
    app.config["model_tiers"] = {"ollama": []}
    app.config["role_models"] = {}
    app._ollama_chat_models_cache = (
        0,
        frozenset({"stale:1b"}),
        {"stale:1b": COMPLETION},
    )
    state = {"fail": True}

    def show(model, timeout):
        if model == "unconfigured:1b" and state["fail"]:
            raise requests.Timeout("slow")
        return COMPLETION

    shown = _install(app, monkeypatch, {"unconfigured:1b", "ok:7b"}, show)
    first = ollama_client.discover_ollama_chat_models(app, force_refresh=True)
    assert "ok:7b" in first
    assert "unconfigured:1b" not in first
    assert getattr(app, "_ollama_chat_models_cache", None) is None

    state["fail"] = False
    calls_before = len(shown)
    second = ollama_client.discover_ollama_chat_models(app)
    assert len(shown) > calls_before
    assert set(second) == {"ok:7b", "unconfigured:1b"}
    assert app._ollama_chat_models_cache is not None


def test_router_model_is_skipped_before_show_inspection(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    router = app.config["ollama_router_model"]
    app.config["role_model_tiers"] = {"qa_middle": [router]}

    def show(model, timeout):
        assert model != router
        return COMPLETION

    shown = _install(app, monkeypatch, {router, "ok:7b"}, show)
    catalog = ollama_client.discover_ollama_chat_models(app, force_refresh=True)
    assert router not in catalog
    assert "ok:7b" in catalog
    assert all(model != router for model, _ in shown)


def test_tags_uses_router_timeout_and_missing_inspect_timeout_defaults_to_120(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    app.config["ollama_router_timeout"] = 7
    app.config.pop("ollama_inspect_timeout", None)
    tag_timeouts = []

    def get(url, timeout):
        assert url.endswith("/api/tags")
        tag_timeouts.append(timeout)
        return Mock(status_code=200, json=lambda: {"models": [{"name": "a:1b"}]})

    monkeypatch.setattr(ollama_client.requests, "get", get)
    show_timeouts = []

    def post(url, json, timeout):
        assert url.endswith("/api/show")
        show_timeouts.append(timeout)
        return Mock(status_code=200, json=lambda: COMPLETION)

    monkeypatch.setattr(ollama_client.requests, "post", post)
    catalog = ollama_client.discover_ollama_chat_models(app, force_refresh=True)
    assert "a:1b" in catalog
    assert tag_timeouts == [7]
    assert show_timeouts == [120]


def test_configured_model_survives_show_timeout_with_default_auto_url(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    app.config["ollama_url"] = "auto"
    app.config["role_model_tiers"] = {"qa_middle": ["custom-cold:9b"]}
    app.config["model_tiers"] = {"ollama": []}
    app.config["role_models"] = {}
    monkeypatch.setattr(
        ollama_endpoint, "available", lambda url: url == "http://localhost:11434"
    )
    monkeypatch.setattr(
        ollama_client.requests,
        "get",
        Mock(
            return_value=Mock(
                status_code=200,
                json=lambda: {
                    "models": [
                        {"name": "custom-cold:9b"},
                        {"name": "fast:7b"},
                    ]
                },
            )
        ),
    )

    def post(url, json, timeout, **kwargs):
        assert url == "http://localhost:11434/api/show"
        if json["model"] == "custom-cold:9b":
            raise requests.Timeout("cold model loading")
        return Mock(status_code=200, json=lambda: COMPLETION)

    monkeypatch.setattr(ollama_client.requests, "post", post)
    catalog = ollama_client.discover_ollama_chat_models(app, force_refresh=True)
    assert "custom-cold:9b" in catalog
    assert "fast:7b" in catalog


def test_auto_url_gateway_change_mid_loop_returns_empty(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    app.config["ollama_url"] = "auto"
    app.config["role_model_tiers"] = {"qa_middle": ["custom-cold:9b"]}
    app.config["model_tiers"] = {"ollama": []}
    app.config["role_models"] = {}
    gateways = iter(["192.0.2.10", "192.0.2.20"])
    monkeypatch.setattr(ollama_endpoint, "get_windows_host_ip", lambda: next(gateways))
    monkeypatch.setattr(
        ollama_endpoint, "available", lambda url: "localhost" not in url
    )
    monkeypatch.setattr(
        ollama_client.requests,
        "get",
        Mock(
            return_value=Mock(
                status_code=200,
                json=lambda: {"models": [{"name": "custom-cold:9b"}]},
            )
        ),
    )
    monkeypatch.setattr(
        ollama_client.requests,
        "post",
        Mock(
            side_effect=[
                requests.ConnectionError("old gateway"),
                Mock(status_code=200, json=lambda: COMPLETION),
            ]
        ),
    )
    assert ollama_client.discover_ollama_chat_models(app, force_refresh=True) == {}
