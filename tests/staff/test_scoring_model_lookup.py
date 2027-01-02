"""Regression tests ensuring staff scoring skips Ollama model discovery/routing."""

from __future__ import annotations

import json
from unittest.mock import Mock

from orchestrator.backends import backends, ollama_client
from orchestrator.cli.owner_actions import apply_review_decision
from orchestrator.staff import scoring


def test_staff_event_skips_model_lookup(initialized_orchestrator, monkeypatch):
    app = initialized_orchestrator
    before = app.config["worker_weights"]["rd"]["junior"]
    lookup = Mock(side_effect=AssertionError("no lookup for staff"))
    monkeypatch.setattr(app, "get_active_model_for_role", lookup)

    scoring.record_worker_event(app, "rd", "junior", "ollama", "developer_junior", -0.5)

    lookup.assert_not_called()
    assert app.config["worker_weights"]["rd"]["junior"] != before


def test_vendor_event_still_records_model(initialized_orchestrator, monkeypatch):
    app = initialized_orchestrator
    lookup = Mock(return_value="auto")
    monkeypatch.setattr(app, "get_active_model_for_role", lookup)

    scoring.record_worker_event(app, "rd", "senior", "codex", "developer_senior", 1.0)

    lookup.assert_called_once_with("developer_senior", "codex")
    assert "codex/auto" in app.config["vendor_scores"]


def test_qa_failure_skips_model_lookup_for_ollama_rd(qa_app, monkeypatch):
    app = qa_app
    app.state["tasks"][0]["rd_level"] = "junior"
    assert app.get_backend("developer_junior") == "ollama"
    monkeypatch.setattr(
        app, "run_command", Mock(return_value=(1, "AssertionError in app.py"))
    )
    monkeypatch.setattr(
        app,
        "call_agent",
        Mock(return_value="QA_STATUS: FAILED\napp.py: assertion failed."),
    )
    lookup = Mock(side_effect=AssertionError("no lookup for staff"))
    monkeypatch.setattr(app, "get_active_model_for_role", lookup)
    record = Mock()
    monkeypatch.setattr("orchestrator.roles.qa.scoring.record_event", record)

    app.step_testing()

    lookup.assert_not_called()
    record.assert_called_once_with(app, "rd", "junior", "ollama", None, -0.5)


def test_reviewer_rejection_skips_model_lookup_for_ollama_rd(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    app.request_path.write_text("Only modify app.py.", encoding="utf-8")
    app.requirements_path.write_text("Implement app.py.", encoding="utf-8")
    app.plan_path.write_text("Implement app.py.", encoding="utf-8")
    app.test_results_path.write_text("Exit code: 0\n1 passed", encoding="utf-8")
    app.qa_report_path.write_text("QA_STATUS: PASSED\nAll passed.", encoding="utf-8")
    app.state.update(
        state="REVIEWING_CODE",
        last_developer_role="developer_junior",
        tasks=[{"id": "T1", "target_files": ["app.py"], "status": "completed"}],
    )
    assert app.get_backend("developer_junior") == "ollama"
    monkeypatch.setattr(app, "consult_specialists", Mock(return_value=""))
    monkeypatch.setattr(
        app,
        "call_agent",
        Mock(
            return_value=json.dumps(
                {
                    "status": "REJECTED",
                    "feedback": ["app.py: fix the broken return value."],
                    "process_feedback": [],
                }
            )
        ),
    )
    monkeypatch.setattr(app, "escalate_developer_backend", Mock())
    lookup = Mock(side_effect=AssertionError("no lookup for staff"))
    monkeypatch.setattr(app, "get_active_model_for_role", lookup)
    record = Mock()
    monkeypatch.setattr("orchestrator.staff.scoring.record_event", record)

    app.step_reviewing_code()

    lookup.assert_not_called()
    record.assert_called_once_with(app, "rd", "junior", "ollama", None, -0.5)


def test_apply_review_decision_qa_override_skips_model_lookup(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    app.state.update(
        state="WAITING_FOR_OWNER",
        human_review_source="QA",
        pass_state="REVIEWING_CODE",
        qa_dissenting_levels=["senior"],
    )
    assert app.get_backend("qa_senior") == "ollama"
    lookup = Mock(side_effect=AssertionError("no lookup for staff"))
    monkeypatch.setattr(app, "get_active_model_for_role", lookup)
    record = Mock()
    monkeypatch.setattr("orchestrator.cli.owner_actions.scoring.record_event", record)

    apply_review_decision(app, "pass")

    lookup.assert_not_called()
    record.assert_called_once_with(app, "qa", "senior", "ollama", None, -0.5)


def test_developer_completion_skips_model_lookup_for_ollama_rd(
    implementation_app, monkeypatch
):
    app = implementation_app
    app.state["tasks"][0]["rd_level"] = "junior"
    app.record_implementation_approval("approve")
    assert app.get_backend("developer_junior") == "ollama"
    monkeypatch.setattr(
        app,
        "allocate_workers",
        Mock(return_value=([("rd-junior-1", "junior")], {"T1": "rd-junior-1"})),
    )
    monkeypatch.setattr(
        app,
        "call_agent",
        Mock(return_value="[FILE_START: app.py]\nVALUE = 1\n[FILE_END: app.py]"),
    )
    lookup = Mock(side_effect=AssertionError("no lookup for staff"))
    monkeypatch.setattr(app, "get_active_model_for_role", lookup)
    record = Mock()
    monkeypatch.setattr("orchestrator.roles.developer.scoring.record_event", record)

    app.step_implementing()

    lookup.assert_not_called()
    record.assert_called_once_with(app, "rd", "junior", "ollama", None, 1.0)


def test_developer_escalation_skips_model_lookup_for_ollama_staff(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    app.state["last_developer_role"] = "developer_junior"
    assert app.get_backend("developer_junior") == "ollama"
    lookup = Mock(side_effect=AssertionError("no lookup for staff"))
    monkeypatch.setattr(backends, "get_active_model_for_role", lookup)
    monkeypatch.setattr(app, "get_active_model_for_role", lookup)
    monkeypatch.setattr(ollama_client, "discover_ollama_chat_models", lookup)
    before = app.config["worker_weights"]["rd"]["junior"]

    app.escalate_developer_backend()

    lookup.assert_not_called()
    assert app.config["worker_weights"]["rd"]["junior"] != before
    assert app.state["developer_promotions"]["developer_junior"] == "developer_middle"


def test_developer_escalation_still_records_vendor_model(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    app.state["active_task_id"] = "T-1"
    app.state["task_backend_overrides"] = {"T-1": "codex"}
    app.state["last_developer_role"] = "developer_senior"
    lookup = Mock(return_value="auto")
    monkeypatch.setattr(app, "get_active_model_for_role", lookup)

    app.escalate_developer_backend()

    lookup.assert_called_once_with("developer_senior", "codex")
    assert app.config["vendor_scores"]["codex/auto"]["failures"] == 1
