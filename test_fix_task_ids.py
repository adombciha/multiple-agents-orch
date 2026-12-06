"""Revision fix tasks must not reuse an earlier task's id (and its per-task state)."""

from unittest.mock import Mock

from orchestrator import main as orchestrator_main

REJECTED = '{"status":"REJECTED","feedback":["fix it"],"process_feedback":[]}'


def _done(task_id):
    return {
        "id": task_id,
        "description": "d",
        "target_files": ["app.py"],
        "status": "completed",
        "rd_level": "junior",
        "qa_level": "junior",
    }


def _prepare_stage_files(app):
    app.requirements_path.write_text("requirements", encoding="utf-8")
    app.plan_path.write_text("plan", encoding="utf-8")
    app.test_results_path.write_text("tests", encoding="utf-8")


def test_reviewer_fix_after_reset_revisions_gets_fresh_id(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    _prepare_stage_files(app)
    old_ids = ["T-1", "FIX-REV-1", "FIX-REV-2", "HUMAN-REVIEW-1"]
    app.state["tasks"] = [_done(i) for i in old_ids]
    app.state["code_revisions"] = 1
    app.state["task_developer_calls"] = {"FIX-REV-2": 6}
    monkeypatch.setattr(app, "call_agent", Mock(return_value=REJECTED))
    monkeypatch.setattr(app, "escalate_developer_backend", Mock())

    app.step_reviewing_code()

    ids = [t["id"] for t in app.state["tasks"]]
    new_id = ids[-1]
    assert new_id not in old_ids
    assert new_id == "FIX-REV-3"
    assert len(ids) == len(set(ids))
    assert app.state["task_developer_calls"].get(new_id, 0) == 0


def test_qa_fix_after_replan_ignores_stale_per_task_state(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    app.requirements_path.write_text("requirements", encoding="utf-8")
    app.plan_path.write_text("plan", encoding="utf-8")
    app.state["tasks"] = [_done("T-1")]
    app.state["staffing"] = {"rd": {"junior": 1}, "qa": {"junior": 1}}
    app.state["code_revisions"] = 0
    app.state["task_developer_calls"] = {"FIX-QA-1": 6}
    app.state["task_contract_failures"] = {"FIX-QA-1": {"agy/m": {"count": 1}}}
    monkeypatch.setattr(app, "run_command", Mock(return_value=(1, "tests failed")))
    monkeypatch.setattr(
        app, "call_agent", Mock(return_value="QA_STATUS: FAILED\napp.py fails.")
    )
    monkeypatch.setattr(app, "escalate_developer_backend", Mock())

    app.step_testing()

    new_id = app.state["tasks"][-1]["id"]
    assert new_id == "FIX-QA-2"
    assert new_id not in app.state["task_developer_calls"]
    assert new_id not in app.state["task_contract_failures"]


def test_human_review_revise_skips_used_id(initialized_orchestrator):
    app = initialized_orchestrator
    app.state.update(
        {
            "state": "WAITING_FOR_OWNER",
            "human_review_source": "Reviewer",
            "human_review_details": "Fix it.",
            "pass_state": "COMPLETED",
            "resume_state": "IMPLEMENTING",
            "code_revisions": 2,
            "tasks": [_done("HUMAN-REVIEW-1")],
        }
    )

    orchestrator_main.apply_review_decision(app, "revise", True)

    ids = [t["id"] for t in app.state["tasks"]]
    assert ids[-1] == "HUMAN-REVIEW-2"
    assert app.state["code_revisions"] == 1
    assert len(ids) == len(set(ids))


def test_revision_task_id_treats_split_children_as_used(initialized_orchestrator):
    app = initialized_orchestrator
    app.state["code_revisions"] = 1

    app.state["tasks"] = [_done("FIX-QA-1-1")]
    assert app.revision_task_id("FIX-QA") == "FIX-QA-2"

    app.state["tasks"] = [_done("FIX-QA-10")]
    assert app.revision_task_id("FIX-QA") == "FIX-QA-1"

    app.state["tasks"] = [_done("HUMAN-REVIEW-AC-123")]
    assert app.revision_task_id("HUMAN-REVIEW") == "HUMAN-REVIEW-1"

    app.state["tasks"] = []
    app.state["task_developer_calls"] = None
    app.state.pop("task_error_signatures", None)
    assert app.revision_task_id("FIX-REV") == "FIX-REV-1"
    app.state.clear()
    assert app.revision_task_id("FIX-REV") == "FIX-REV-0"


def test_continue_then_reviewer_rejection_does_not_hit_inherited_call_limit(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    _prepare_stage_files(app)
    app.state["tasks"] = [_done("T-1")]
    app.config["max_plan_escalations"] = 0
    monkeypatch.setattr(app, "call_agent", Mock(return_value=REJECTED))
    monkeypatch.setattr(app, "escalate_developer_backend", Mock())

    for _ in range(2):  # two automatic revisions, each burning the call budget
        app.step_reviewing_code()
        app.state["task_developer_calls"] = {app.state["tasks"][-1]["id"]: 6}
        app.state["tasks"][-1]["status"] = "completed"
    app.step_reviewing_code()  # third rejection: no budget left, owner pause
    assert app.state["state"] == "WAITING_FOR_OWNER"

    orchestrator_main.apply_continue(app)
    app.state["tasks"][-1]["status"] = "completed"
    app.state["state"] = "REVIEWING_CODE"
    app.step_reviewing_code()

    ids = [t["id"] for t in app.state["tasks"]]
    assert len(ids) == len(set(ids))
    assert app.state["task_developer_calls"].get(ids[-1], 0) == 0
