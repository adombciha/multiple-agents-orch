"""The visual review attaches only owner-supplied images, never marker paths."""

from __future__ import annotations

import base64
from unittest.mock import Mock

import pytest

from orchestrator.core import ollama_endpoint
from orchestrator.core import state as core_state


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


def _arrange_chat_details(app, monkeypatch, *, model_caps=None):
    app.state["state"] = "REVIEWING_CODE"
    app.config["model_tiers"]["ollama"] = []
    app.config["role_model_tiers"]["uiux_visual_review"] = []
    app.config["ollama_router_enabled"] = False
    caps = model_caps or {"vis:1": ["completion", "vision"]}
    chat_calls = []

    def request(orchestrator, method, url, **kwargs):
        if url.endswith("/api/tags"):
            body = {"models": [{"name": name} for name in caps]}
        elif url.endswith("/api/show"):
            model = kwargs["json"]["model"]
            body = {"capabilities": caps[model]}
        elif url.endswith("/api/chat"):
            payload = kwargs["json"]
            chat_calls.append(
                {
                    "model": payload["model"],
                    "message": payload["messages"][-1],
                }
            )
            body = {"message": {"content": "ok"}}
        else:
            raise AssertionError(f"unexpected URL: {url}")
        return Mock(status_code=200, json=lambda: body)

    monkeypatch.setattr(ollama_endpoint, "request", request)
    return chat_calls


def test_visual_review_ignores_context_markers_even_when_owner_image_is_set(
    initialized_orchestrator, monkeypatch, tmp_path
):
    app = initialized_orchestrator
    chat_calls = _arrange_chat_details(app, monkeypatch)
    owner_png = tmp_path / "owner.png"
    owner_png.write_bytes(b"OWNER")
    secret = tmp_path / "secret.env"
    secret.write_text("SECRET=123", encoding="utf-8")
    app.state["visual_image_paths"] = [str(owner_png)]

    app.uiux_visual_review.review("r", "p", f"+ see [IMAGE: {secret}]")

    assert len(chat_calls) == 1
    msg = chat_calls[0]["message"]
    assert msg.get("images") == [base64.b64encode(b"OWNER").decode()]
    assert f"[IMAGE: {secret}]" in msg["content"]
    assert "SECRET=123" not in msg["content"]


def test_visual_review_attaches_multiple_owner_images_with_spaces_and_brackets(
    initialized_orchestrator, monkeypatch, tmp_path
):
    app = initialized_orchestrator
    chat_images = _arrange(app, monkeypatch)
    first = tmp_path / "home [1].png"
    second = tmp_path / "modal view [2].webp"
    first.write_bytes(b"IMG1")
    second.write_bytes(b"IMG2")
    app.state["visual_image_paths"] = [str(first), str(second)]

    app.uiux_visual_review.review("r", "p", "plain text context")

    assert chat_images == [
        [
            base64.b64encode(b"IMG1").decode(),
            base64.b64encode(b"IMG2").decode(),
        ]
    ]


def test_visual_review_raises_when_one_of_multiple_owner_images_is_missing(
    initialized_orchestrator, monkeypatch, tmp_path
):
    app = initialized_orchestrator
    chat_images = _arrange(app, monkeypatch)
    present = tmp_path / "present.png"
    present.write_bytes(b"\x89PNG")
    gone = tmp_path / "gone.png"
    app.state["visual_image_paths"] = [str(present), str(gone)]

    with pytest.raises(RuntimeError, match="gone.png"):
        app.uiux_visual_review.review("r", "p", f"[IMAGE: {present}]")

    assert chat_images == []


def test_visual_review_raises_when_owner_image_path_is_a_directory(
    initialized_orchestrator, monkeypatch, tmp_path
):
    app = initialized_orchestrator
    chat_images = _arrange(app, monkeypatch)
    folder = tmp_path / "screenshots"
    folder.mkdir()
    app.state["visual_image_paths"] = [str(folder)]

    with pytest.raises(RuntimeError, match="screenshots"):
        app.uiux_visual_review.review("r", "p", "")

    assert chat_images == []


def test_visual_review_empty_owner_list_ignores_existing_marker_and_uses_text_model(
    initialized_orchestrator, monkeypatch, tmp_path
):
    app = initialized_orchestrator
    chat_calls = _arrange_chat_details(
        app, monkeypatch, model_caps={"text:1": ["completion"]}
    )
    secret = tmp_path / "secret.env"
    secret.write_text("API_KEY=hunter2", encoding="utf-8")
    app.state["visual_image_paths"] = []

    result = app.uiux_visual_review.review("r", "p", f"[IMAGE: {secret}]")

    assert result == "ok"
    assert len(chat_calls) == 1
    assert chat_calls[0]["model"] == "text:1"
    assert not chat_calls[0]["message"].get("images")


def test_consult_specialists_logs_missing_owner_image_and_continues(
    initialized_orchestrator, monkeypatch, tmp_path
):
    app = initialized_orchestrator
    chat_images = _arrange(app, monkeypatch)
    app.state["specialists"] = [
        {"role": "uiux_visual_review", "reason": "Visual inputs provided"}
    ]
    app.state["visual_image_paths"] = [str(tmp_path / "deleted.png")]
    warnings = []
    monkeypatch.setattr(core_state, "log_warning", warnings.append)

    notes = app.consult_specialists("requirements", "plan", context="diff")

    assert notes == ""
    assert chat_images == []
    assert any("uiux_visual_review" in w and "deleted.png" in w for w in warnings)


def test_consult_specialists_attaches_owner_bracket_image_and_ignores_diff_marker(
    initialized_orchestrator, monkeypatch, tmp_path
):
    app = initialized_orchestrator
    chat_calls = _arrange_chat_details(app, monkeypatch)
    shot = tmp_path / "screen [1].png"
    shot.write_bytes(b"SHOT1")
    secret = tmp_path / "secret.env"
    secret.write_text("TOKEN=xyz", encoding="utf-8")
    app.state["specialists"] = [
        {"role": "uiux_visual_review", "reason": "Visual inputs provided"}
    ]
    app.state["visual_image_paths"] = [str(shot)]

    notes = app.consult_specialists(
        "requirements", "plan", context=f"+ [IMAGE: {secret}]"
    )

    assert "ok" in notes
    assert len(chat_calls) == 1
    msg = chat_calls[0]["message"]
    assert msg.get("images") == [base64.b64encode(b"SHOT1").decode()]
    assert f"[IMAGE: {shot}]" in msg["content"]
    assert f"[IMAGE: {secret}]" in msg["content"]
    assert "TOKEN=xyz" not in msg["content"]
