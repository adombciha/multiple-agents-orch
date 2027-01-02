"""Cloud Architect/Reviewer fallback to local Ollama is recorded and prominently marked (#84, #66)."""

from __future__ import annotations

import json
import sys
import time
from unittest.mock import Mock

import pytest

from orchestrator.backends.vendor_quota import (
    backend_available as real_backend_available,
)
from orchestrator.cli import gui_view
from orchestrator.cli import main as orchestrator_main
from orchestrator.core import status as status_module
from orchestrator.core.state import AgentOrchestrator
from orchestrator.delivery import verification
from orchestrator.roles.reviewer import REVIEW_SCHEMA
from tests.roles.test_review_verdict_source import APPROVED, _review_app

REVIEWS = [("reviewer", "REVIEWING_CODE"), ("architect", "REVIEWING_PLAN")]


def _app(tmp_path, monkeypatch, state="REVIEWING_CODE", role="reviewer"):
    app = _review_app(tmp_path, monkeypatch, state, role)
    app.config["role_model_routes"][role] = [["codex", "auto"], ["ollama", "auto"]]
    return app


def _models(monkeypatch, codex=None, verdict=APPROVED):
    """Codex fails unless given; Ollama answers with the verdict."""
    codex = codex or Mock(side_effect=RuntimeError("codex crashed"))
    ollama = Mock(return_value=json.dumps(verdict))
    monkeypatch.setattr("orchestrator.backends.backends.call_codex", codex)
    monkeypatch.setattr("orchestrator.backends.ollama_client.call_ollama", ollama)
    return codex, ollama


def _persist(app):
    """`step` and the CLI reload config and state from disk."""
    app.config_path.write_text(json.dumps(app.config), encoding="utf-8")
    app.save_state()


def _rank_ollama_first(app, monkeypatch):
    app.config["ollama_router_enabled"] = True
    monkeypatch.setattr(
        "orchestrator.backends.model_router.route_ollama_model_with_router",
        lambda _app, _role, candidates, *args, **kwargs: sorted(
            candidates, key=lambda name: name != "ollama"
        ),
    )


def _cool_down(app, monkeypatch, *backends) -> float:
    until = time.time() + 300
    app.state["quota_exhausted_backends"] = dict.fromkeys(backends, until)
    monkeypatch.setattr(
        "orchestrator.backends.vendor_quota.backend_available", real_backend_available
    )
    return until


@pytest.mark.parametrize("role, state", REVIEWS)
def test_failed_cloud_route_falls_back_to_ollama_and_marks_verdict(
    tmp_path, monkeypatch, role, state
):
    verdict_payload = (
        APPROVED if role == "reviewer" else {"status": "APPROVED", "feedback": []}
    )
    app = _app(tmp_path, monkeypatch, state, role)
    codex, ollama = _models(monkeypatch, verdict=verdict_payload)
    warning = Mock()
    monkeypatch.setattr("orchestrator.core.log.log_warning", warning)
    _persist(app)

    assert app.step() is True

    codex.assert_called_once()
    ollama.assert_called_once()
    verdict = app.state["review_verdicts"][role]
    assert verdict == {
        "status": "APPROVED",
        "backend": "ollama",
        "model": "gemma4:e2b",
        "configured_route": "codex/auto",
        "route_index": 1,
        "attempts": 2,
        "fallback": True,
    }
    json_path = (
        app.reviewer_output_json_path
        if role == "reviewer"
        else app.plan_review_json_path
    )
    assert json.loads(json_path.read_text(encoding="utf-8"))["reviewed_by"] == {
        "backend": "ollama",
        "model": "gemma4:e2b",
        "configured_route": "codex/auto",
        "route_index": 1,
        "attempts": 2,
        "fallback": True,
    }
    assert any("ollama/gemma4:e2b" in str(c.args[0]) for c in warning.call_args_list)
    rendered = verification.render_verdicts(app)
    assert "local model fallback" in rendered
    assert "fallback=true" in rendered


def test_quota_cooldown_falls_back_to_ollama_with_metadata_and_gui_warning(
    tmp_path, monkeypatch
):
    app = _app(tmp_path, monkeypatch)
    codex, ollama = _models(monkeypatch)
    _cool_down(app, monkeypatch, "codex")
    _persist(app)

    app.step()

    codex.assert_not_called()
    ollama.assert_called_once()
    assert app.state["state"] == "WAITING_FOR_DELIVERY"
    verdict = app.state["review_verdicts"]["reviewer"]
    assert verdict["backend"] == "ollama"
    assert verdict["fallback"] is True
    assert verdict["route_index"] == 1
    assert verdict["attempts"] == 1

    preview = app._build_delivery_preview("merge")
    assert preview["review_verdicts"]["reviewer"] == verdict
    status_module.write_snapshot(app)
    snap = status_module.read_snapshot(app.status_path)
    assert snap["review_verdicts"]["reviewer"] == verdict
    assert snap["delivered_backends"]["reviewer"] == ["run-1", "ollama"]

    html = gui_view.render_page(
        {
            "state": "WAITING_FOR_DELIVERY",
            "git": preview,
            "delivery_preview_presented": True,
            "delivery_snapshot_id": "snap-1",
            "review_verdicts": app.state["review_verdicts"],
        }
    )
    assert "local-fallback-warning" in html
    assert "本機模型降級核准" in html
    assert "降級審查" in html
    assert "ollama/gemma4:e2b" in html


def test_router_ranking_ollama_first_still_uses_codex(tmp_path, monkeypatch):
    app = _app(tmp_path, monkeypatch)
    codex, ollama = _models(monkeypatch, codex=Mock(return_value=json.dumps(APPROVED)))
    _rank_ollama_first(app, monkeypatch)
    _persist(app)

    app.step()

    codex.assert_called_once()
    ollama.assert_not_called()
    assert app.state["state"] == "WAITING_FOR_DELIVERY"
    assert app.state["review_verdicts"]["reviewer"]["fallback"] is False


def test_router_ranking_ollama_first_tries_codex_before_falling_back_to_ollama(
    tmp_path, monkeypatch
):
    app = _app(tmp_path, monkeypatch)
    codex, ollama = _models(monkeypatch)
    _rank_ollama_first(app, monkeypatch)
    _persist(app)

    app.step()

    codex.assert_called_once()
    ollama.assert_called_once()
    assert app.state["state"] == "WAITING_FOR_DELIVERY"
    assert app.state["review_verdicts"]["reviewer"]["backend"] == "ollama"
    assert app.state["review_verdicts"]["reviewer"]["fallback"] is True


@pytest.mark.parametrize(
    "backend, routes, cooling, expected_attempts, expected_index",
    [
        ("codex", [["codex", "auto"], ["ollama", "auto"]], (), 2, 1),
        (
            "codex",
            [["codex", "auto"], ["agy", "agy-x"], ["ollama", "auto"]],
            ("codex",),
            2,
            2,
        ),
        (
            "codex",
            [["codex", "auto"], ["agy", "agy-x"], ["ollama", "auto"]],
            ("codex", "agy"),
            1,
            2,
        ),
        ("agy", [["agy", "agy-x"], ["ollama", "auto"]], (), 2, 1),
        ("agy", [["agy", "agy-x"], ["ollama", "auto"]], ("agy",), 1, 1),
    ],
)
def test_cloud_failures_and_cooldowns_fall_back_to_ollama_with_accurate_metadata(
    tmp_path, monkeypatch, backend, routes, cooling, expected_attempts, expected_index
):
    app = _app(tmp_path, monkeypatch)
    app.config["role_model_routes"]["reviewer"] = routes
    app.config["backends"]["reviewer"] = backend
    _, ollama = _models(monkeypatch)
    monkeypatch.setattr(
        "orchestrator.backends.backends.call_agy",
        Mock(side_effect=RuntimeError("agy crashed")),
    )
    _cool_down(app, monkeypatch, *cooling)

    reply = app.call_agent("reviewer", "Review.", response_schema=REVIEW_SCHEMA)

    assert json.loads(reply) == APPROVED
    ollama.assert_called_once()
    source = app.delivery_source("reviewer")
    assert source["backend"] == "ollama"
    assert source["fallback"] is True
    assert source["route_index"] == expected_index
    assert source["attempts"] == expected_attempts


def test_role_configured_for_ollama_first_still_reviews_locally_without_fallback(
    tmp_path, monkeypatch
):
    app = _app(tmp_path, monkeypatch)
    app.config["role_model_routes"]["reviewer"] = [
        ["ollama", "auto"],
        ["codex", "auto"],
    ]
    codex, ollama = _models(monkeypatch)
    _persist(app)

    app.step()

    ollama.assert_called_once()
    codex.assert_not_called()
    assert app.state["state"] == "WAITING_FOR_DELIVERY"
    assert app.state["review_verdicts"]["reviewer"]["fallback"] is False
    assert app.state["review_verdicts"]["reviewer"]["route_index"] == 0
    assert app.state["review_verdicts"]["reviewer"]["attempts"] == 1


def test_cloud_to_cloud_fallback_is_unchanged(tmp_path, monkeypatch):
    app = _app(tmp_path, monkeypatch)
    app.config["role_model_routes"]["reviewer"] = [
        ["codex", "auto"],
        ["agy", "agy-x"],
        ["ollama", "auto"],
    ]
    _, ollama = _models(monkeypatch)
    agy = Mock(return_value=json.dumps(APPROVED))
    monkeypatch.setattr("orchestrator.backends.backends.call_agy", agy)
    _persist(app)

    app.step()

    agy.assert_called_once()
    ollama.assert_not_called()
    assert app.state["state"] == "WAITING_FOR_DELIVERY"
    verdict = app.state["review_verdicts"]["reviewer"]
    assert verdict["backend"] == "agy"
    assert verdict["fallback"] is True
    assert verdict["route_index"] == 1
    assert verdict["attempts"] == 2


def test_other_roles_still_fall_back_to_ollama(tmp_path, monkeypatch):
    app = _app(tmp_path, monkeypatch, role="manager")
    _, ollama = _models(monkeypatch)

    assert app.call_agent("manager", "Plan.")

    ollama.assert_called_once()


@pytest.mark.parametrize("role, state", REVIEWS)
def test_cloud_only_failure_raises_without_ollama_route(
    tmp_path, monkeypatch, role, state
):
    app = _app(tmp_path, monkeypatch, state, role)
    app.config["role_model_routes"][role] = [["codex", "auto"]]
    codex, ollama = _models(monkeypatch)
    _persist(app)

    with pytest.raises(RuntimeError, match="codex crashed"):
        app.step()

    codex.assert_called_once()
    ollama.assert_not_called()


def test_set_backend_ollama_marks_local_review_as_primary_not_fallback(
    tmp_path, monkeypatch
):
    app = _app(tmp_path, monkeypatch)
    codex, ollama = _models(monkeypatch)
    _persist(app)
    monkeypatch.setattr(AgentOrchestrator, "consult_specialists", Mock(return_value=""))
    monkeypatch.setattr(AgentOrchestrator, "step_waiting_for_delivery", Mock())
    monkeypatch.chdir(tmp_path)

    for argv in (["set-backend", "reviewer", "ollama"], ["run"]):
        monkeypatch.setattr(sys, "argv", ["orchestrator.py", *argv])
        assert not orchestrator_main.main()

    codex.assert_not_called()
    ollama.assert_called_once()
    app.load_config_and_state()
    assert app.state["state"] == "WAITING_FOR_DELIVERY"
    assert app.state["review_verdicts"]["reviewer"]["fallback"] is False
