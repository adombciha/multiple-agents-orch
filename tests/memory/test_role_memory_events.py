"""Plan rejections, owner plan revisions, QA overrides and owner feedback are role memory events."""

from __future__ import annotations

import json
from unittest.mock import Mock

import pytest

import orchestrator.roles.manager
from orchestrator.cli.owner_actions import apply_review_decision
from orchestrator.delivery import acceptance
from orchestrator.delivery.delivery_preview import delivery_snapshot_id
from orchestrator.memory import brain
from tests.cli.test_gui import make_git_delivery_service
from tests.delivery.test_acceptance import TEST_NODE, run_qa, show
from tests.delivery.test_acceptance import app as acceptance_app  # noqa: F401
from tests.delivery.test_acceptance_ui import CRITERION

EVENTS_SQL = "SELECT family, event_type, key, detail FROM memory_events ORDER BY seq"
FEEDBACK = "AC-01 should cover both messages."


def _events(app):
    return brain.read(app, EVENTS_SQL)


def _reject_plan(app, monkeypatch):
    app.state["run_id"] = "run-1"
    app.requirements_path.write_text("Implement app.py.", encoding="utf-8")
    app.plan_path.write_text("Plan for app.py.", encoding="utf-8")
    app.state.update(state="REVIEWING_PLAN", last_developer_role="developer_junior")
    monkeypatch.setattr(app, "consult_specialists", Mock(return_value=""))
    verdict = json.dumps({"status": "REJECTED", "feedback": ["Gap"]})
    monkeypatch.setattr(app, "call_agent", Mock(return_value=verdict))


def _plan_pause(tmp_path, **extra):
    app = make_git_delivery_service(tmp_path).orchestrator
    app.state.update(
        run_id="run-1",
        state="WAITING_FOR_OWNER",
        human_review_source="Architect",
        human_review_kind="approve_plan",
        resume_state="IMPLEMENTING",
        pass_state="IMPLEMENTING",
        plan_requires_owner_approval=True,
        acceptance_criteria=[CRITERION],
        **extra,
    )
    app.save_state()
    return app


def _pause(app, source, **extra):
    app.state.update(
        run_id="run-1",
        state="WAITING_FOR_OWNER",
        human_review_source=source,
        human_review_kind="review",
        resume_state="IMPLEMENTING",
        pass_state="REVIEWING_CODE",
        **extra,
    )


def test_architect_rejection_records_plan_rejected(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    _reject_plan(app, monkeypatch)

    app.step_reviewing_plan()

    rows = _events(app)
    assert [row[:2] for row in rows] == [("manager", "plan_rejected")]
    assert app.state["state"] == "DEVELOPING_PLAN"


def test_architect_rejection_at_max_revisions_still_records_and_pauses(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    _reject_plan(app, monkeypatch)
    app.state["plan_revisions"] = app.config.get("max_revisions", 2)

    app.step_reviewing_plan()

    assert [row[:2] for row in _events(app)] == [("manager", "plan_rejected")]
    assert app.state["state"] == "WAITING_FOR_OWNER"


def test_owner_plan_revise_records_plan_revised_and_owner_feedback(tmp_path):
    app = _plan_pause(tmp_path)

    apply_review_decision(app, "revise", plan_feedback=FEEDBACK)

    rows = _events(app)
    assert ("manager", "plan_revised_by_owner", "", "") in rows
    assert ("manager", "owner_feedback", "", FEEDBACK) in rows
    assert len(rows) == 2


def test_owner_plan_revise_without_feedback_records_only_plan_revised(tmp_path):
    app = _plan_pause(tmp_path)
    app.state.update(human_review_kind="revise", resume_state="DEVELOPING_PLAN")

    apply_review_decision(app, "revise")

    assert [row[:2] for row in _events(app)] == [("manager", "plan_revised_by_owner")]


def test_plan_feedback_outside_plan_review_records_nothing(tmp_path):
    app = _plan_pause(tmp_path)
    app.state.pop("acceptance_criteria")

    with pytest.raises(acceptance.AcceptanceError):
        acceptance.update_plan_feedback(app, FEEDBACK)

    assert _events(app) == []


def test_owner_pass_over_qa_records_verdict_overridden(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    _pause(app, "QA", qa_dissenting_levels=["senior", "middle"])
    record = Mock()
    monkeypatch.setattr("orchestrator.cli.owner_actions.scoring.record_event", record)

    apply_review_decision(app, "pass")

    assert [row[:2] for row in _events(app)] == [("qa", "verdict_overridden")]
    assert record.call_count == 2
    assert "human_review_source" not in app.state


def test_qa_override_without_dissenting_levels_still_records(initialized_orchestrator):
    app = initialized_orchestrator
    _pause(app, "QA", qa_dissenting_levels=[])

    apply_review_decision(app, "pass")

    assert [row[:2] for row in _events(app)] == [("qa", "verdict_overridden")]


def test_pass_over_non_qa_pause_records_no_verdict_overridden(initialized_orchestrator):
    app = initialized_orchestrator
    _pause(app, "Reviewer")

    apply_review_decision(app, "pass")

    assert _events(app) == []


def test_code_revise_records_no_plan_events(initialized_orchestrator):
    app = initialized_orchestrator
    _pause(app, "Reviewer", human_review_details="Fix app.py")
    before = app.state.get("code_revisions", 0)

    apply_review_decision(app, "revise")

    assert _events(app) == []
    assert app.state["code_revisions"] == before + 1
    assert app.state["tasks"][-1]["id"].startswith("HUMAN-REVIEW")


def test_delivery_revise_records_owner_feedback(acceptance_app):  # noqa: F811
    app = acceptance_app
    app.state["run_id"] = "run-1"
    run_qa(app, f"{TEST_NODE} PASSED [100%]")
    snapshot_id = delivery_snapshot_id(show(app))

    acceptance.revise(app, snapshot_id, ["AC-02"], "Verify again")

    assert _events(app) == [("manager", "owner_feedback", "", "Verify again")]


def test_no_run_id_records_nothing(initialized_orchestrator):
    app = initialized_orchestrator
    _pause(app, "QA", qa_dissenting_levels=["senior"])
    app.state.pop("run_id")

    apply_review_decision(app, "pass")

    assert _events(app) == []
    assert app.state["state"] == "REVIEWING_CODE"


def test_manager_no_longer_writes_meeting_memory():
    assert not hasattr(orchestrator.roles.manager, "brain")


def _run_ids(app):
    return brain.read(app, "SELECT run_id, family, event_type FROM memory_events")


def test_owner_revise_from_manager_pause_records_plan_revised(tmp_path):
    app = _plan_pause(tmp_path)
    app.state.update(human_review_source="Manager", human_review_kind="review")

    apply_review_decision(app, "revise")

    assert _run_ids(app) == [("run-1", "manager", "plan_revised_by_owner")]
    assert "human_review_source" not in app.state


def test_architect_approval_records_no_event(initialized_orchestrator, monkeypatch):
    app = initialized_orchestrator
    _reject_plan(app, monkeypatch)
    verdict = json.dumps({"status": "APPROVED", "feedback": []})
    monkeypatch.setattr(app, "call_agent", Mock(return_value=verdict))

    app.step_reviewing_plan()

    assert _events(app) == []


def test_owner_feedback_detail_is_the_validated_reason(tmp_path):
    app = _plan_pause(tmp_path)

    apply_review_decision(app, "revise", plan_feedback=f"  {FEEDBACK}\n")

    feedback = [row for row in _events(app) if row[1] == "owner_feedback"]
    assert feedback == [("manager", "owner_feedback", "", FEEDBACK)]


def test_plan_feedback_with_pass_decision_records_nothing(tmp_path):
    app = _plan_pause(tmp_path)

    with pytest.raises(acceptance.AcceptanceError):
        apply_review_decision(app, "pass", plan_feedback=FEEDBACK)

    assert _events(app) == []
    assert app.state["human_review_source"] == "Architect"


def test_blank_plan_feedback_records_nothing(tmp_path):
    app = _plan_pause(tmp_path)

    with pytest.raises(acceptance.AcceptanceError):
        acceptance.update_plan_feedback(app, "   ")

    assert _events(app) == []


@pytest.mark.parametrize(
    ("ids", "reason"), [(["AC-99"], "Verify again"), (["AC-02"], "  ")]
)
def test_rejected_delivery_revise_records_nothing(
    acceptance_app, ids, reason  # noqa: F811
):
    app = acceptance_app
    app.state["run_id"] = "run-1"
    run_qa(app, f"{TEST_NODE} PASSED [100%]")
    snapshot_id = delivery_snapshot_id(show(app))

    with pytest.raises(acceptance.AcceptanceError):
        acceptance.revise(app, snapshot_id, ids, reason)

    assert _events(app) == []


def test_completed_step_writes_no_company_memory(tmp_path, monkeypatch):
    from tests.delivery.test_delivery_report_evidence import _setup

    app = _setup(tmp_path, monkeypatch)
    app.request_path.write_text("request", encoding="utf-8")
    app.requirements_path.write_text("requirements", encoding="utf-8")
    app.state["tasks"] = []
    monkeypatch.setattr("orchestrator.delivery.acceptance.plan_rows", lambda state: [])
    monkeypatch.setattr(app.manager, "call_manager", Mock(return_value="summary"))
    monkeypatch.setattr(
        app.assistant, "generate_meeting_memory", Mock(return_value="memory")
    )
    monkeypatch.setattr(app.assistant, "generate_changelog", Mock(return_value="- x"))
    monkeypatch.setattr(app.manager, "_review_worker_weights", Mock())
    monkeypatch.setattr(app, "create_delivery_preview", Mock())

    app.manager.step_completed()

    assert app.meeting_memory_path.read_text(encoding="utf-8")
    assert brain.read(app, "SELECT kind FROM memories") == []
