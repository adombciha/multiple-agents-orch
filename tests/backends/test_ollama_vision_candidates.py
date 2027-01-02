"""Image-bearing Ollama calls may only be routed to vision-capable models."""

from unittest.mock import Mock

from orchestrator.backends import model_router, ollama_client, vendor_quota

TEXT = {"capabilities": ["completion"]}
VISION = {"capabilities": ["completion", "vision"]}


def _arrange(app, monkeypatch, installed, router=None):
    app.config["model_tiers"]["ollama"] = []
    monkeypatch.setattr(
        ollama_client, "discover_ollama_chat_models", Mock(return_value=dict(installed))
    )
    router = router or (lambda app, role, candidates, *a, **k: list(candidates))
    monkeypatch.setattr(
        model_router, "route_ollama_model_with_router", Mock(side_effect=router)
    )


def test_image_call_only_offers_vision_models(initialized_orchestrator, monkeypatch):
    app = initialized_orchestrator
    _arrange(app, monkeypatch, {"text:1": TEXT, "vis:1": VISION})

    assert ollama_client.ollama_auto_candidates(
        app, "uiux_visual_review", images=True
    ) == ["vis:1"]
    assert ollama_client.ollama_auto_candidates(app, "uiux_visual_review") == [
        "text:1",
        "vis:1",
    ]


def test_unknown_capabilities_stay_candidates_for_images(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    _arrange(app, monkeypatch, {"cfg:1": {}, "text:1": TEXT})

    assert ollama_client.ollama_auto_candidates(
        app, "uiux_visual_review", images=True
    ) == ["cfg:1"]


def test_no_vision_model_returns_empty_and_warns(initialized_orchestrator, monkeypatch):
    app = initialized_orchestrator
    _arrange(app, monkeypatch, {"text:1": TEXT, "text:2": TEXT})
    warnings = []
    monkeypatch.setattr("orchestrator.core.log.log_warning", warnings.append)

    assert (
        ollama_client.ollama_auto_candidates(app, "uiux_visual_review", images=True)
        == []
    )
    assert len(warnings) == 1
    assert "uiux_visual_review" in warnings[0] and "vision" in warnings[0]


def test_visual_review_routes_skip_text_models_and_keep_them_available(
    initialized_orchestrator, monkeypatch, tmp_path
):
    app = initialized_orchestrator
    app.state["state"] = "DEVELOPING_PLAN"
    app.config["role_model_routes"]["uiux_visual_review"] = [["ollama", "auto"]]
    order = ["qwen:1", "deepseek:1", "gemma:1"]
    _arrange(
        app,
        monkeypatch,
        {"deepseek:1": TEXT, "gemma:1": VISION, "qwen:1": TEXT},
        router=lambda app, role, candidates, *a, **k: [
            m for m in order if m in candidates
        ],
    )
    monkeypatch.setattr(vendor_quota, "backend_available", Mock(return_value=True))
    called = []

    def call_ollama(prompt, system_prompt=None, **kwargs):
        model = kwargs["model"]
        called.append(model)
        if kwargs.get("image_paths") and model != "gemma:1":
            raise RuntimeError(
                "Ollama connection failed: 500 this model is missing data "
                "required for image input"
            )
        return "ok"

    monkeypatch.setattr(app, "call_ollama", call_ollama)
    png = tmp_path / "s.png"
    png.write_bytes(b"\x89PNG")

    result = app.call_role_model_routes(
        "uiux_visual_review", "Review", None, [str(png)]
    )

    assert result == "ok"
    assert called == ["gemma:1"]
    assert app.state.get("failed_model_routes", []) == []
