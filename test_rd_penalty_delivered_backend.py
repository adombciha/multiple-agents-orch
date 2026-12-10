"""Developer penalties go to the backend that delivered the code, not the configured one."""

from __future__ import annotations

import json
from unittest.mock import Mock

import pytest

ROLE = "developer_senior"


def _vendor_first_app(app, monkeypatch):
    app.config["role_model_routes"][ROLE] = [["codex", "auto"], ["ollama", "auto"]]
    assert app.get_backend(ROLE) == "codex"
    monkeypatch.setattr(app, "get_active_model_for_role", Mock(return_value="offline"))
    app.request_path.write_text("Only modify app.py.", encoding="utf-8")
    app.requirements_path.write_text("Implement app.py.", encoding="utf-8")
    app.plan_path.write_text("Implement app.py.", encoding="utf-8")
    app.state.update(
        last_developer_role=ROLE,
        tasks=[
            {
                "id": "T1",
                "status": "completed",
                "target_files": ["app.py"],
                "rd_level": "senior",
                "qa_level": "senior",
            }
        ],
    )
    return app


def _deliver(app, backend, role=ROLE):
    app._call_with_usage(role, backend, "m", "p", None, lambda: "ok")


def _fail(app, monkeypatch):
    """A real `call_agent` whose every route fails."""
    failure = Mock(side_effect=RuntimeError("every route failed"))
    monkeypatch.setattr(app, "call_role_model_routes", failure)
    with pytest.raises(RuntimeError, match="every route failed"):
        app.call_agent(ROLE, "p")


def _codex_failures(app):
    return sum(
        score.get("failures", 0)
        for key, score in app.config.get("vendor_scores", {}).items()
        if key.startswith("codex/")
    )


def _reject_in_review(app, monkeypatch):
    app.test_results_path.write_text("Exit code: 0\n1 passed", encoding="utf-8")
    app.qa_report_path.write_text("QA_STATUS: PASSED\nAll passed.", encoding="utf-8")
    app.state["state"] = "REVIEWING_CODE"
    monkeypatch.setattr(app, "consult_specialists", Mock(return_value=""))
    rejection = {
        "status": "REJECTED",
        "feedback": ["app.py: fix return value."],
        "process_feedback": [],
    }
    monkeypatch.setattr(app, "call_agent", Mock(return_value=json.dumps(rejection)))
    app.step_reviewing_code()


def test_reviewer_rejection_penalizes_ollama_staff_that_delivered_not_configured_codex(
    initialized_orchestrator, monkeypatch
):
    app = _vendor_first_app(initialized_orchestrator, monkeypatch)
    _deliver(app, "ollama")
    before = app.config["worker_weights"]["rd"]["senior"]

    _reject_in_review(app, monkeypatch)

    assert app.config["worker_weights"]["rd"]["senior"] < before
    assert _codex_failures(app) == 0


def test_qa_failure_penalizes_ollama_staff_that_delivered_not_configured_codex(
    initialized_orchestrator, monkeypatch
):
    app = _vendor_first_app(initialized_orchestrator, monkeypatch)
    _deliver(app, "ollama")
    app.state["state"] = "TESTING"
    monkeypatch.setattr(
        app,
        "allocate_workers",
        Mock(return_value=([("qa-1", "senior")], {"T1": "qa-1"})),
    )
    monkeypatch.setattr(app, "run_command", Mock(return_value=(1, "AssertionError")))
    monkeypatch.setattr(
        app,
        "call_agent",
        Mock(return_value="QA_STATUS: FAILED\napp.py: assertion failed."),
    )
    monkeypatch.setattr("orchestrator.roles.qa.brain.remember", Mock())
    before = app.config["worker_weights"]["rd"]["senior"]

    app.step_testing()

    assert app.config["worker_weights"]["rd"]["senior"] < before
    assert _codex_failures(app) == 0


def test_penalty_falls_back_to_configured_backend_without_a_recorded_delivery(
    initialized_orchestrator, monkeypatch
):
    app = _vendor_first_app(initialized_orchestrator, monkeypatch)
    before = app.config["worker_weights"]["rd"]["senior"]

    _reject_in_review(app, monkeypatch)

    assert app.config["vendor_scores"]["codex/offline"]["failures"] >= 1
    assert app.config["worker_weights"]["rd"]["senior"] == before


def test_failed_call_clears_an_older_delivery_for_the_role(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    _deliver(app, "ollama")
    _deliver(app, "ollama", role="developer_junior")

    _fail(app, monkeypatch)

    assert app.delivered_backend(ROLE, "default") == "default"
    assert app.delivered_backend("developer_junior", "default") == "ollama"


def test_escalation_after_all_routes_fail_blames_configured_backend(
    initialized_orchestrator, monkeypatch
):
    app = _vendor_first_app(initialized_orchestrator, monkeypatch)
    _deliver(app, "ollama")
    _fail(app, monkeypatch)
    before = app.config["worker_weights"]["rd"]["senior"]

    app.escalate_developer_backend()

    assert app.config["vendor_scores"]["codex/offline"]["failures"] == 1
    assert app.config["worker_weights"]["rd"]["senior"] == before
