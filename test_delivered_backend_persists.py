"""The Developer delivery record survives a pause and a resume in a new process."""

from __future__ import annotations

import json

from orchestrator import AgentOrchestrator
from orchestrator.main import clear_run_state, new_run_state
from test_rd_penalty_delivered_backend import (
    ROLE,
    _codex_failures,
    _deliver,
    _fail,
    _fail_in_qa,
    _reject_in_review,
    _vendor_first_app,
)


def _resume(app, monkeypatch):
    """What `continue`/`step` does: a new orchestrator that only has the disk state."""
    resumed = AgentOrchestrator(app.workspace)
    resumed.load_config_and_state()
    return _vendor_first_app(resumed, monkeypatch)


def _persisted_state(app):
    return json.loads(app.state_path.read_text(encoding="utf-8"))


def _paused_after_ollama_delivery(app, monkeypatch):
    _vendor_first_app(app, monkeypatch)
    _deliver(app, "ollama")
    app.save_state()
    return _resume(app, monkeypatch)


def test_qa_failure_after_reload_penalizes_backend_that_delivered(
    initialized_orchestrator, monkeypatch
):
    app = _paused_after_ollama_delivery(initialized_orchestrator, monkeypatch)
    before = app.config["worker_weights"]["rd"]["senior"]

    _fail_in_qa(app, monkeypatch)

    assert _codex_failures(app) == 0
    assert app.config["worker_weights"]["rd"]["senior"] < before
    assert "delivered_backends" in _persisted_state(app)


def test_reviewer_rejection_after_reload_penalizes_backend_that_delivered(
    initialized_orchestrator, monkeypatch
):
    app = _paused_after_ollama_delivery(initialized_orchestrator, monkeypatch)
    before = app.config["worker_weights"]["rd"]["senior"]

    _reject_in_review(app, monkeypatch)

    assert _codex_failures(app) == 0
    assert app.config["worker_weights"]["rd"]["senior"] < before


def test_old_state_without_delivery_record_falls_back_to_configured_backend(
    initialized_orchestrator, monkeypatch
):
    initialized_orchestrator.save_state()
    assert "delivered_backends" not in _persisted_state(initialized_orchestrator)
    app = _resume(initialized_orchestrator, monkeypatch)

    _fail_in_qa(app, monkeypatch)

    assert _codex_failures(app) > 0


def test_malformed_delivery_record_falls_back_to_default(initialized_orchestrator):
    app = initialized_orchestrator
    app.state["delivered_backends"] = {ROLE: "ollama"}

    assert app.delivered_backend(ROLE, "codex") == "codex"


def test_reset_clears_delivery_record(initialized_orchestrator):
    app = initialized_orchestrator
    _deliver(app, "ollama")

    clear_run_state(app, "PLANNING")

    assert "delivered_backends" not in app.state
    assert app.delivered_backend(ROLE, "codex") == "codex"


def test_new_run_state_has_no_delivery_record(initialized_orchestrator):
    app = initialized_orchestrator
    _deliver(app, "ollama")

    app.state = new_run_state()

    assert app.delivered_backend(ROLE, "codex") == "codex"


def test_failed_call_clears_persisted_record(initialized_orchestrator, monkeypatch):
    app = initialized_orchestrator
    _deliver(app, "ollama")
    app.save_state()
    assert ROLE in _persisted_state(app)["delivered_backends"]

    _fail(app, monkeypatch)
    app.save_state()

    assert ROLE not in _persisted_state(app)["delivered_backends"]
