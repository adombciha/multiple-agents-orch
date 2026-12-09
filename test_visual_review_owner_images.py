"""The visual review attaches only owner-supplied images, never marker paths."""

from __future__ import annotations

import base64
from unittest.mock import Mock

import pytest

from orchestrator.core import ollama_endpoint


def _arrange(app, monkeypatch):
    app.state["state"] = "REVIEWING_CODE"
    app.config["model_tiers"]["ollama"] = []
    app.config["role_model_tiers"]["uiux_visual_review"] = []
    app.config["ollama_router_enabled"] = False
    chat_images = []

    def request(orchestrator, method, url, **kwargs):
        if url.endswith("/api/tags"):
            body = {"models": [{"name": "vis:1"}]}
        elif url.endswith("/api/show"):
            body = {"capabilities": ["completion", "vision"]}
        elif url.endswith("/api/chat"):
            chat_images.append(kwargs["json"]["messages"][-1].get("images"))
            body = {"message": {"content": "ok"}}
        else:
            raise AssertionError(f"unexpected URL: {url}")
        return Mock(status_code=200, json=lambda: body)

    monkeypatch.setattr(ollama_endpoint, "request", request)
    return chat_images


def test_visual_review_does_not_attach_files_named_only_in_context_markers(
    initialized_orchestrator, monkeypatch, tmp_path
):
    app = initialized_orchestrator
    chat_images = _arrange(app, monkeypatch)
    secret = tmp_path / "secret.env"
    secret.write_text("API_KEY=hunter2")

    app.uiux_visual_review.review("r", "p", f"+ see [IMAGE: {secret}]")

    assert len(chat_images) == 1
    assert not chat_images[0]


def test_visual_review_attaches_owner_image_whose_name_contains_bracket(
    initialized_orchestrator, monkeypatch, tmp_path
):
    app = initialized_orchestrator
    chat_images = _arrange(app, monkeypatch)
    shot = tmp_path / "shot [1].png"
    shot.write_bytes(b"\x89PNG")
    app.state["visual_image_paths"] = [str(shot)]

    app.uiux_visual_review.review("r", "p", f"[IMAGE: {shot}]")

    assert chat_images == [[base64.b64encode(b"\x89PNG").decode()]]


def test_visual_review_attaches_owner_images_even_without_context_markers(
    initialized_orchestrator, monkeypatch, tmp_path
):
    app = initialized_orchestrator
    chat_images = _arrange(app, monkeypatch)
    png = tmp_path / "a.png"
    png.write_bytes(b"\x89PNG")
    app.state["visual_image_paths"] = [str(png)]

    app.uiux_visual_review.review("r", "p", "")

    assert chat_images == [[base64.b64encode(b"\x89PNG").decode()]]


def test_visual_review_raises_when_owner_image_is_missing(
    initialized_orchestrator, monkeypatch, tmp_path
):
    app = initialized_orchestrator
    chat_images = _arrange(app, monkeypatch)
    app.state["visual_image_paths"] = [str(tmp_path / "gone.png")]

    with pytest.raises(RuntimeError, match="gone.png"):
        app.uiux_visual_review.review("r", "p", "")

    assert chat_images == []
