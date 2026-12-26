"""A local model never replaces a cloud Architect or Reviewer on its own (#199)."""

from __future__ import annotations

import json
import sys
import time
from unittest.mock import Mock

import pytest

from orchestrator import main as orchestrator_main
from orchestrator.core.backends import backend_available as real_backend_available
from orchestrator.core.errors import LocalReviewRefused
from orchestrator.core.state import AgentOrchestrator
from test_review_verdict_source import APPROVED, _review_app

REVIEWS = [("reviewer", "REVIEWING_CODE"), ("architect", "REVIEWING_PLAN")]


def _app(tmp_path, monkeypatch, state="REVIEWING_CODE", role="reviewer"):
    app = _review_app(tmp_path, monkeypatch, state, role)
    app.config["role_model_routes"][role] = [["codex", "auto"], ["ollama", "auto"]]
    return app


def _models(monkeypatch, codex=None, verdict=APPROVED):
    """Codex fails unless given; Ollama would approve if it were ever asked."""
    codex = codex or Mock(side_effect=RuntimeError("codex crashed"))
    ollama = Mock(return_value=json.dumps(verdict))
    monkeypatch.setattr("orchestrator.core.backends.call_codex", codex)
    monkeypatch.setattr("orchestrator.core.backends.call_ollama", ollama)
    return codex, ollama


def _persist(app):
    """`step` and the CLI reload config and state from disk."""
    app.config_path.write_text(json.dumps(app.config), encoding="utf-8")
    app.save_state()


def _rank_ollama_first(app, monkeypatch):
    app.config["ollama_router_enabled"] = True
    monkeypatch.setattr(
        "orchestrator.core.backends.route_ollama_model_with_router",
        lambda _app, _role, candidates, *args, **kwargs: sorted(
            candidates, key=lambda name: name != "ollama"
        ),
    )


def _cool_down(app, monkeypatch, *backends) -> float:
    until = time.time() + 300
    app.state["quota_exhausted_backends"] = dict.fromkeys(backends, until)
    monkeypatch.setattr(
        "orchestrator.core.backends.backend_available", real_backend_available
    )
    return until


def _assert_paused(app, state):
    assert app.state["state"] == "WAITING_FOR_OWNER"
    assert app.state["resume_state"] == app.state["pass_state"] == state
    return app.state["human_review_details"]


@pytest.mark.parametrize("role, state", REVIEWS)
def test_failed_cloud_route_pauses_instead_of_asking_ollama(
    tmp_path, monkeypatch, role, state
):
    app = _app(tmp_path, monkeypatch, state, role)
    _, ollama = _models(monkeypatch)
    _persist(app)

    assert app.step() is False

    ollama.assert_not_called()
    details = _assert_paused(app, state)
    assert "codex crashed" in details
    assert "python3 orchestrator.py continue" in details
    assert f"python3 orchestrator.py set-backend {role} ollama" in details
    assert "first configured backend is codex" in details


def test_quota_cooldown_pauses_and_names_when_it_ends(tmp_path, monkeypatch):
    app = _app(tmp_path, monkeypatch)
    codex, ollama = _models(monkeypatch)
    until = _cool_down(app, monkeypatch, "codex")
    _persist(app)

    app.step()

    codex.assert_not_called()
    ollama.assert_not_called()
    details = _assert_paused(app, "REVIEWING_CODE")
    ends = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(until))
    assert f"codex is in quota cooldown until {ends}" in details


def test_router_ranking_ollama_first_still_uses_codex(tmp_path, monkeypatch):
    app = _app(tmp_path, monkeypatch)
    codex, ollama = _models(monkeypatch, codex=Mock(return_value=json.dumps(APPROVED)))
    _rank_ollama_first(app, monkeypatch)
    _persist(app)

    app.step()

    codex.assert_called_once()
    ollama.assert_not_called()
    assert app.state["state"] == "WAITING_FOR_DELIVERY"


def test_router_ranking_ollama_first_pauses_when_codex_fails(tmp_path, monkeypatch):
    app = _app(tmp_path, monkeypatch)
    codex, ollama = _models(monkeypatch)
    _rank_ollama_first(app, monkeypatch)
    _persist(app)

    app.step()

    codex.assert_called_once()
    ollama.assert_not_called()
    _assert_paused(app, "REVIEWING_CODE")


@pytest.mark.parametrize(
    "backend, routes, cooling, details",
    [
        (
            "codex",
            [["codex", "auto"], ["ollama", "auto"]],
            (),
            ("codex/auto: codex crashed",),
        ),
        (
            "codex",
            [["codex", "auto"], ["agy", "agy-x"], ["ollama", "auto"]],
            ("codex",),
            (
                "codex/auto: skipped (codex quota cooldown",
                "agy/agy-x: agy crashed",
            ),
        ),
        (
            "codex",
            [["codex", "auto"], ["agy", "agy-x"], ["ollama", "auto"]],
            ("codex", "agy"),
            (
                "codex/auto: skipped (codex quota cooldown",
                "agy/agy-x: skipped (agy quota cooldown",
            ),
        ),
        (
            "agy",
            [["agy", "agy-x"], ["ollama", "auto"]],
            (),
            ("agy/agy-x: agy crashed",),
        ),
        (
            "agy",
            [["agy", "agy-x"], ["ollama", "auto"]],
            ("agy",),
            ("agy/agy-x: skipped (agy quota cooldown",),
        ),
    ],
)
def test_without_routes_every_local_fallback_is_refused(
    tmp_path, monkeypatch, backend, routes, cooling, details
):
    app = _app(tmp_path, monkeypatch)
    app.config["role_model_routes"]["reviewer"] = routes
    app.config["backends"]["reviewer"] = backend
    _, ollama = _models(monkeypatch)
    monkeypatch.setattr(
        "orchestrator.core.backends.call_agy",
        Mock(side_effect=RuntimeError("agy crashed")),
    )
    _cool_down(app, monkeypatch, *cooling)

    with pytest.raises(LocalReviewRefused) as refused:
        app.call_agent("reviewer", "Review.")

    ollama.assert_not_called()
    assert f"first configured backend is {backend}" in str(refused.value)
    for fragment in details:
        assert fragment in str(refused.value)


def test_role_configured_for_ollama_first_still_reviews_locally(tmp_path, monkeypatch):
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


def test_cloud_to_cloud_fallback_is_unchanged(tmp_path, monkeypatch):
    app = _app(tmp_path, monkeypatch)
    app.config["role_model_routes"]["reviewer"] = [
        ["codex", "auto"],
        ["agy", "agy-x"],
        ["ollama", "auto"],
    ]
    _, ollama = _models(monkeypatch)
    agy = Mock(return_value=json.dumps(APPROVED))
    monkeypatch.setattr("orchestrator.core.backends.call_agy", agy)
    _persist(app)

    app.step()

    agy.assert_called_once()
    ollama.assert_not_called()
    assert app.state["state"] == "WAITING_FOR_DELIVERY"
    assert app.state["review_verdicts"]["reviewer"]["backend"] == "agy"


def test_other_roles_still_fall_back_to_ollama(tmp_path, monkeypatch):
    app = _app(tmp_path, monkeypatch, role="manager")
    _, ollama = _models(monkeypatch)

    assert app.call_agent("manager", "Plan.")

    ollama.assert_called_once()


@pytest.mark.parametrize("role, state", REVIEWS)
def test_continue_after_a_refusal_asks_codex_again(tmp_path, monkeypatch, role, state):
    app = _app(tmp_path, monkeypatch, state, role)
    codex, ollama = _models(monkeypatch)
    _persist(app)
    app.step()

    assert orchestrator_main.apply_continue(app)
    app.step()

    assert codex.call_count == 2
    ollama.assert_not_called()
    _assert_paused(app, state)


def test_set_backend_ollama_then_continue_reviews_locally(tmp_path, monkeypatch):
    app = _app(tmp_path, monkeypatch)
    codex, ollama = _models(monkeypatch)
    _persist(app)
    app.step()
    # `main` builds its own orchestrator, so patch the class.
    monkeypatch.setattr(AgentOrchestrator, "consult_specialists", Mock(return_value=""))
    monkeypatch.setattr(AgentOrchestrator, "step_waiting_for_delivery", Mock())
    monkeypatch.chdir(tmp_path)

    for argv in (["set-backend", "reviewer", "ollama"], ["continue"]):
        monkeypatch.setattr(sys, "argv", ["orchestrator.py", *argv])
        assert not orchestrator_main.main()

    codex.assert_called_once()
    ollama.assert_called_once()
    app.load_config_and_state()
    assert app.state["state"] == "WAITING_FOR_DELIVERY"
