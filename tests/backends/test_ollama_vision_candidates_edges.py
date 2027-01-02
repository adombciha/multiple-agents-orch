"""Edge-case and end-to-end tests for vision-capable Ollama candidate filtering."""

from __future__ import annotations

from unittest.mock import Mock

import pytest
import requests

from orchestrator.backends import (
    model_router,
    ollama_client,
    ollama_endpoint,
    vendor_quota,
)

TEXT = {"capabilities": ["completion"]}
VISION = {"capabilities": ["completion", "vision"]}


def _arrange(app, monkeypatch, installed, *, role_tiers=None, model_tiers=()):
    app.config["role_model_backends"]["uiux_visual_review"] = "ollama"
    app.config["role_model_tiers"]["uiux_visual_review"] = list(role_tiers or [])
    app.config["model_tiers"]["ollama"] = list(model_tiers)
    discovery = Mock(return_value=dict(installed))
    monkeypatch.setattr(ollama_client, "discover_ollama_chat_models", discovery)
    monkeypatch.setattr(
        model_router,
        "route_ollama_model_with_router",
        Mock(side_effect=lambda app, role, candidates, *a, **k: list(candidates)),
    )
    return discovery


def test_tiered_role_keeps_only_vision_models_and_passes_only_scope(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    discovery = _arrange(
        app,
        monkeypatch,
        {"text:1": TEXT, "vis:1": VISION},
        role_tiers=["text:1", "vis:1"],
    )

    assert ollama_client.ollama_auto_candidates(
        app, "uiux_visual_review", images=True
    ) == ["vis:1"]
    assert discovery.call_args.kwargs["only"] == ["text:1", "vis:1"]


def test_model_tiers_fallback_filters_text_models_for_images(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    discovery = _arrange(
        app,
        monkeypatch,
        {"text:1": TEXT, "vis:1": VISION},
        model_tiers=["text:1", "vis:1"],
    )

    assert ollama_client.ollama_auto_candidates(
        app, "uiux_visual_review", images=True
    ) == ["vis:1"]
    assert discovery.call_args.kwargs["only"] == ["text:1", "vis:1"]


def test_tiered_role_with_only_text_model_configured_warns_only_about_vision(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    _arrange(
        app,
        monkeypatch,
        {"text:1": TEXT},
        role_tiers=["text:1"],
    )
    warnings = []
    monkeypatch.setattr("orchestrator.core.log.log_warning", warnings.append)

    assert (
        ollama_client.ollama_auto_candidates(app, "uiux_visual_review", images=True)
        == []
    )
    assert len(warnings) == 1
    assert "vision" in warnings[0]
    assert "None of the configured Ollama models" not in warnings[0]


def test_missing_configured_models_with_images_only_logs_missing_warning(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    _arrange(app, monkeypatch, {}, role_tiers=["missing:1"])
    warnings = []
    monkeypatch.setattr("orchestrator.core.log.log_warning", warnings.append)

    assert (
        ollama_client.ollama_auto_candidates(app, "uiux_visual_review", images=True)
        == []
    )
    assert len(warnings) == 1
    assert "missing:1" in warnings[0]
    assert "vision" not in warnings[0]


@pytest.mark.parametrize(
    ("metadata", "expected"),
    [
        (None, ["m:1"]),
        ("unknown", ["m:1"]),
        (["completion"], ["m:1"]),
        ({"family": "gemma"}, ["m:1"]),
        ({"capabilities": None}, ["m:1"]),
        ({"capabilities": []}, []),
    ],
)
def test_image_filter_handles_unknown_and_empty_capabilities(
    initialized_orchestrator, monkeypatch, metadata, expected
):
    app = initialized_orchestrator
    _arrange(app, monkeypatch, {"m:1": metadata})
    monkeypatch.setattr("orchestrator.core.log.log_warning", lambda *_: None)

    assert (
        ollama_client.ollama_auto_candidates(app, "uiux_visual_review", images=True)
        == expected
    )


def test_no_vision_model_does_not_taint_subsequent_assistant_call(
    initialized_orchestrator, monkeypatch, tmp_path
):
    app = initialized_orchestrator
    app.state["state"] = "DEVELOPING_PLAN"
    app.config["model_tiers"]["ollama"] = []
    app.config["role_model_tiers"]["uiux_visual_review"] = []
    app.config["ollama_router_enabled"] = False
    chat_calls = []

    def request(orchestrator, method, url, **kwargs):
        if url.endswith("/api/tags"):
            body = {"models": [{"name": "qwen:1"}, {"name": "deepseek:1"}]}
        elif url.endswith("/api/show"):
            body = {"capabilities": ["completion"]}
        elif url.endswith("/api/chat"):
            payload = kwargs["json"]
            chat_calls.append((payload["model"], "images" in payload["messages"][-1]))
            body = {"message": {"content": "assistant ok"}}
        else:
            raise AssertionError(f"unexpected URL: {url}")
        return Mock(status_code=200, json=lambda: body)

    monkeypatch.setattr(ollama_endpoint, "request", request)
    png = tmp_path / "screen.png"
    png.write_bytes(b"\x89PNG")
    app.state["visual_image_paths"] = [str(png)]

    with pytest.raises(RuntimeError, match="All configured routes failed"):
        app.uiux_visual_review.review("req", "plan", f"[IMAGE: {png}]")

    assert chat_calls == []
    assert app.state.get("failed_model_routes", []) == []

    assert app.call_role_model_routes("assistant", "Summarize") == "assistant ok"
    assert chat_calls == [("deepseek:1", False)]


def test_visual_review_agent_only_filters_when_existing_image_is_attached(
    initialized_orchestrator, monkeypatch, tmp_path
):
    app = initialized_orchestrator
    app.state["state"] = "DEVELOPING_PLAN"
    app.config["model_tiers"]["ollama"] = []
    app.config["role_model_tiers"]["uiux_visual_review"] = []
    app.config["ollama_router_enabled"] = True
    app.config["ollama_router_model"] = "d3:4b"
    chat_calls = []

    def request(orchestrator, method, url, **kwargs):
        if url.endswith("/api/tags"):
            body = {
                "models": [
                    {"name": "d3:4b"},
                    {"name": "text:1"},
                    {"name": "vis:1"},
                ]
            }
        elif url.endswith("/api/show"):
            model = kwargs["json"]["model"]
            body = {
                "capabilities": (
                    ["completion", "vision"] if model == "vis:1" else ["completion"]
                )
            }
        elif url.endswith("/v1/systemone"):
            choices = list(kwargs["json"]["questions"]["selected_model"]["criteria"])
            preferred = "text:1" if "text:1" in choices else choices[0]
            body = {
                "answers": {
                    "selected_model": {
                        "choice": preferred,
                        "probabilities": {
                            c: 0.9 if c == preferred else 0.1 for c in choices
                        },
                        "confidence": 0.9,
                    }
                }
            }
        elif url.endswith("/api/chat"):
            payload = kwargs["json"]
            chat_calls.append(
                (payload["model"], bool(payload["messages"][-1].get("images")))
            )
            body = {"message": {"content": "review ok"}}
        else:
            raise AssertionError(f"unexpected URL: {url}")
        return Mock(status_code=200, json=lambda: body)

    monkeypatch.setattr(ollama_endpoint, "request", request)
    missing = tmp_path / "missing.png"
    assert (
        app.uiux_visual_review.review("req", "plan", f"[IMAGE: {missing}]")
        == "review ok"
    )
    assert chat_calls == [("text:1", False)]

    png = tmp_path / "screen.png"
    png.write_bytes(b"\x89PNG")
    app.state["visual_image_paths"] = [str(png)]
    assert (
        app.uiux_visual_review.review("req", "plan", f"[IMAGE: {png}]") == "review ok"
    )
    assert chat_calls == [("text:1", False), ("vis:1", True)]


def test_show_timeout_on_configured_model_keeps_it_for_image_review(
    initialized_orchestrator, monkeypatch, tmp_path
):
    app = initialized_orchestrator
    app.state["state"] = "DEVELOPING_PLAN"
    app.config["role_model_backends"]["uiux_visual_review"] = "ollama"
    app.config["role_model_tiers"]["uiux_visual_review"] = ["cfg:1", "text:1"]
    app.config["model_tiers"]["ollama"] = []
    app.config["ollama_router_enabled"] = False
    chat_models = []

    def request(orchestrator, method, url, **kwargs):
        if url.endswith("/api/tags"):
            body = {"models": [{"name": "cfg:1"}, {"name": "text:1"}]}
        elif url.endswith("/api/show"):
            if kwargs["json"]["model"] == "cfg:1":
                raise requests.Timeout("cold start")
            body = {"capabilities": ["completion"]}
        elif url.endswith("/api/chat"):
            chat_models.append(kwargs["json"]["model"])
            body = {"message": {"content": "cfg ok"}}
        else:
            raise AssertionError(f"unexpected URL: {url}")
        return Mock(status_code=200, json=lambda: body)

    monkeypatch.setattr(ollama_endpoint, "request", request)
    png = tmp_path / "screen.png"
    png.write_bytes(b"\x89PNG")

    result = app.call_role_model_routes(
        "uiux_visual_review", "Review", None, [str(png)]
    )

    assert result == "cfg ok"
    assert chat_models == ["cfg:1"]


def test_multi_backend_route_skips_ollama_without_vision_and_falls_back(
    initialized_orchestrator, monkeypatch, tmp_path
):
    app = initialized_orchestrator
    app.state["state"] = "DEVELOPING_PLAN"
    app.config["role_model_routes"]["uiux_visual_review"] = [
        ["ollama", "auto"],
        ["agy", "gemini-3-flash"],
    ]
    _arrange(app, monkeypatch, {"text:1": TEXT})
    monkeypatch.setattr(vendor_quota, "backend_available", Mock(return_value=True))
    ollama_call = Mock(side_effect=AssertionError("text-only Ollama must not run"))
    monkeypatch.setattr(app, "call_ollama", ollama_call)
    agy_call = Mock(return_value="agy-ok")
    monkeypatch.setattr(app, "call_agy", agy_call)
    png = tmp_path / "screen.png"
    png.write_bytes(b"\x89PNG")

    result = app.call_role_model_routes(
        "uiux_visual_review", "Review", None, [str(png)]
    )

    assert result == "agy-ok"
    ollama_call.assert_not_called()
    agy_call.assert_called_once()
    assert app.state.get("failed_model_routes", []) == []


def test_implementing_developer_call_keeps_text_models_and_skips_force_refresh(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    app.state.update(state="IMPLEMENTING", active_task_id="T1")
    app.config["role_model_backends"]["developer_junior"] = "ollama"
    app.config["role_model_tiers"]["developer_junior"] = []
    app.config["role_model_routes"]["developer_junior"] = [["ollama", "auto"]]
    app.config["model_tiers"]["ollama"] = []
    monkeypatch.setattr(
        ollama_client,
        "discover_ollama_chat_models",
        Mock(return_value={"text:1": TEXT}),
    )
    monkeypatch.setattr(
        model_router,
        "route_ollama_model_with_router",
        Mock(side_effect=lambda app, role, candidates, *a, **k: list(candidates)),
    )
    monkeypatch.setattr(vendor_quota, "backend_available", Mock(return_value=True))

    calls = []
    real_candidates = ollama_client.ollama_auto_candidates

    def spy_candidates(orchestrator, role, force_refresh=False, *, images=False):
        calls.append((role, force_refresh, images))
        return real_candidates(orchestrator, role, force_refresh, images=images)

    monkeypatch.setattr(ollama_client, "ollama_auto_candidates", spy_candidates)
    called_models = []

    def call_ollama(prompt, system_prompt=None, **kwargs):
        called_models.append(kwargs["model"])
        return "[FILE_START: app.py]\nx = 1\n[FILE_END: app.py]\n"

    monkeypatch.setattr(app, "call_ollama", call_ollama)

    result = app.call_role_model_routes("developer_junior", "Implement", None)

    assert "[FILE_START: app.py]" in result
    assert calls == [("developer_junior", False, False)]
    assert called_models == ["text:1"]
