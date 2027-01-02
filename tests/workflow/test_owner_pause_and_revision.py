"""Offline tests for OwnerPauseKind enum and unified revision/FIX-task helper (#85)."""

from __future__ import annotations

import json
from unittest.mock import Mock

import pytest

from orchestrator.cli import gui_view, main
from orchestrator.core.status import (
    OwnerPauseKind,
    next_actions,
    owner_review_kind,
    pause_display_text,
    workflow_decision,
)
from orchestrator.staff import scoring


@pytest.mark.parametrize(
    ("source", "resume", "passed", "kind", "extra_state"),
    [
        (
            "Architect",
            "IMPLEMENTING",
            "IMPLEMENTING",
            OwnerPauseKind.APPROVE_PLAN,
            {"plan_requires_owner_approval": True},
        ),
        ("Architect", "DEVELOPING_PLAN", "IMPLEMENTING", OwnerPauseKind.REVISE, {}),
        ("Reviewer", "IMPLEMENTING", "IMPLEMENTING", OwnerPauseKind.REVISE, {}),
        ("QA", "IMPLEMENTING", "REVIEWING_CODE", OwnerPauseKind.REVISE, {}),
        ("QA", "TESTING", "TESTING", OwnerPauseKind.RETRY_TESTING, {}),
        (
            "Orchestrator",
            "REVIEWING_CODE",
            "REVIEWING_CODE",
            OwnerPauseKind.ACCEPT_EXISTING,
            {"owner_acceptance_pending": True},
        ),
        ("Developer", "IMPLEMENTING", "IMPLEMENTING", OwnerPauseKind.RESUME, {}),
        ("QA_RESPONSE", "TESTING", "TESTING", OwnerPauseKind.RESUME, {}),
        ("Requirements", "PLANNING", "PLANNING", OwnerPauseKind.RESUME, {}),
    ],
)
def test_every_pause_kind_flows_from_pause_to_state_gui_and_cli_copy(
    initialized_orchestrator, source, resume, passed, kind, extra_state
):
    app = initialized_orchestrator
    app.state.update(extra_state)

    app.pause_for_human_review(
        source, "Structured pause details", resume, passed, decision_kind=kind
    )

    assert app.state["human_review_kind"] == kind.value
    assert owner_review_kind(app.state) is kind
    expected_title, expected_explanation = pause_display_text(kind, source)
    decision = workflow_decision(app.state)
    assert decision["kind"] is kind
    assert decision["title"] == expected_title
    assert expected_explanation in decision["explanation"]

    cli_actions = next_actions(app.state)
    assert cli_actions
    assert cli_actions[0]["description"] == decision["explanation"]

    html = gui_view.render_page(
        {
            **app.state,
            "review": {"source": source, "reason": "Structured pause details"},
        }
    )
    assert expected_title in html
    assert expected_explanation in html


def test_owner_revise_does_not_escalate_or_penalize_and_adds_output_contract(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    app.state.update(
        state="WAITING_FOR_OWNER",
        human_review_source="Reviewer",
        human_review_kind=OwnerPauseKind.REVISE.value,
        human_review_details="Update app.py to handle empty input.",
        resume_state="IMPLEMENTING",
        pass_state="IMPLEMENTING",
        last_developer_role="developer_junior",
        tasks=[{"id": "T1", "target_files": ["app.py"], "status": "completed"}],
    )
    escalate = Mock()
    penalize = Mock()
    monkeypatch.setattr(app, "escalate_developer_backend", escalate)
    monkeypatch.setattr(scoring, "record_worker_event", penalize)

    main.apply_review_decision(app, "revise")

    escalate.assert_not_called()
    penalize.assert_not_called()
    assert app.state["state"] == "IMPLEMENTING"
    task = app.state["tasks"][-1]
    assert task["id"] == "HUMAN-REVIEW-1"
    assert task["target_files"] == ["app.py"]
    assert task["output_contract"] == {
        "format": "file_blocks",
        "response_must_start_with": "[FILE_START:",
        "allow_prose": False,
    }


def test_reviewer_and_architect_rejections_use_unified_request_revision(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    app.request_path.write_text("Edit app.py.", encoding="utf-8")
    app.requirements_path.write_text("Edit app.py.", encoding="utf-8")
    app.plan_path.write_text("Plan for app.py.", encoding="utf-8")
    app.state.update(
        state="REVIEWING_PLAN",
        last_developer_role="developer_junior",
        tasks=[{"id": "T1", "target_files": ["app.py"], "status": "completed"}],
    )
    escalate = Mock()
    monkeypatch.setattr(app, "escalate_developer_backend", escalate)
    monkeypatch.setattr(app, "consult_specialists", Mock(return_value=""))
    monkeypatch.setattr(
        app,
        "call_agent",
        Mock(
            return_value=json.dumps({"status": "REJECTED", "feedback": ["Need tests"]})
        ),
    )

    app.step_reviewing_plan()

    escalate.assert_called_once()
    assert app.state["plan_revisions"] == 1
    assert app.state["state"] == "DEVELOPING_PLAN"

    # Reviewer rejection escalates, penalizes, and creates canonical FIX-REV task.
    penalize = Mock()
    monkeypatch.setattr(scoring, "record_worker_event", penalize)
    app.reviewer._revise_code("REJECTED\n\n- Fix app.py edge case")
    assert escalate.call_count == 2
    penalize.assert_called_once()
    fix_task = app.state["tasks"][-1]
    assert fix_task["id"] == "FIX-REV-1"
    assert fix_task["output_contract"]["format"] == "file_blocks"
    assert app.state["code_revisions"] == 1
