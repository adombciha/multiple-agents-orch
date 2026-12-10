"""Edge and stage-caller tests for resetting plan_revisions on Manager re-plan."""

from __future__ import annotations

import json
from unittest.mock import Mock

import pytest

from orchestrator.core import backends


def _setup_workspace_files(app):
    app.request_path.write_text("Fix app.py", encoding="utf-8")
    app.requirements_path.write_text("Fix app.py", encoding="utf-8")
    app.plan_path.write_text("Initial plan", encoding="utf-8")
    (app.workspace / "app.py").write_text("value = 1\n", encoding="utf-8")


def _manager_plan_response(task_id="T-2", description="Fix app.py properly"):
    return json.dumps(
        {
            "tasks": [
                {
                    "id": task_id,
                    "description": description,
                    "target_files": ["app.py"],
                    "complexity": "routine",
                    "rd_level": "senior",
                    "qa_level": "senior",
                }
            ],
            "staffing": {"rd": {"senior": 1}, "qa": {"senior": 1}},
        }
    )


def _persisted_state(app):
    return json.loads(app.state_path.read_text(encoding="utf-8"))


def test_replan_does_not_leak_stale_reviewer_output_into_manager_prompt(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    _setup_workspace_files(app)
    app.test_results_path.write_text("tests passed", encoding="utf-8")
    app.config["max_revisions"] = 2
    app.config["max_plan_escalations"] = 1
    app.state.update(
        state="REVIEWING_CODE",
        plan_revisions=2,
        code_revisions=2,
        tasks=[
            {
                "id": "T-1",
                "description": "Old task",
                "target_files": ["app.py"],
                "status": "completed",
                "rd_level": "senior",
                "qa_level": "senior",
            }
        ],
        staffing={"rd": {"senior": 1}, "qa": {"senior": 1}},
    )
    app.reviewer_output_path.write_text(
        "PLAN_STATUS: APPROVED\n\n- Stale plan approval.\n", encoding="utf-8"
    )
    monkeypatch.setattr(app, "escalate_developer_backend", Mock())

    def agent_router(role, prompt, *args, **kwargs):
        if role == "reviewer":
            return json.dumps(
                {
                    "status": "REJECTED",
                    "feedback": ["STALE_CODE_REVIEW_MARKER"],
                    "process_feedback": [],
                }
            )
        if role == "architect":
            return json.dumps(
                {"status": "REJECTED", "feedback": ["Missing rollback step"]}
            )
        raise AssertionError(f"Unexpected role: {role}")

    monkeypatch.setattr(app, "call_agent", agent_router)

    # Reviewer exhaustion overwrites reviewer_output.md with code review and escalates.
    app.step_reviewing_code()

    assert app.state["state"] == "DEVELOPING_PLAN"
    assert app.state["plan_revisions"] == 0
    assert app.state["code_revisions"] == 0
    assert _persisted_state(app)["plan_revisions"] == 0
    assert "STALE_CODE_REVIEW_MARKER" in app.reviewer_output_path.read_text(
        encoding="utf-8"
    )

    manager_mock = Mock(return_value=_manager_plan_response())
    monkeypatch.setattr(app, "call_manager", manager_mock)
    app.step_developing_plan()

    first_prompt = manager_mock.call_args.args[0]
    assert "Previous plan review feedback:" not in first_prompt
    assert '"plan_revisions": 0' in first_prompt
    assert app.state["state"] == "REVIEWING_PLAN"

    # Once Architect rejects the re-plan, the new feedback IS forwarded.
    app.step_reviewing_plan()
    assert app.state["state"] == "DEVELOPING_PLAN"
    assert app.state["plan_revisions"] == 1

    app.step_developing_plan()
    second_prompt = manager_mock.call_args.args[0]
    assert "Previous plan review feedback:" in second_prompt
    assert "Missing rollback step" in second_prompt
    assert '"plan_revisions": 1' in second_prompt


def test_qa_replan_does_not_leak_stale_approved_plan_review_into_manager_prompt(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    _setup_workspace_files(app)
    app.config["max_revisions"] = 2
    app.config["max_plan_escalations"] = 1
    app.state.update(
        state="TESTING",
        plan_revisions=2,
        code_revisions=2,
        tasks=[
            {
                "id": "T-1",
                "target_files": ["app.py"],
                "status": "completed",
                "rd_level": "senior",
                "qa_level": "senior",
            }
        ],
        staffing={"rd": {"senior": 1}, "qa": {"senior": 1}},
    )
    app.reviewer_output_path.write_text(
        "PLAN_STATUS: APPROVED\n\n- STALE_PLAN_APPROVAL_MARKER\n", encoding="utf-8"
    )
    monkeypatch.setattr(app, "run_command", Mock(return_value=(1, "tests failed")))
    monkeypatch.setattr(app, "escalate_developer_backend", Mock())
    monkeypatch.setattr(
        app,
        "call_agent",
        Mock(return_value="QA_STATUS: FAILED\napp.py fails assertion"),
    )

    app.step_testing()
    assert app.state["state"] == "DEVELOPING_PLAN"
    assert app.state["plan_revisions"] == 0

    manager_mock = Mock(return_value=_manager_plan_response())
    monkeypatch.setattr(app, "call_manager", manager_mock)
    app.step_developing_plan()

    prompt = manager_mock.call_args.args[0]
    assert "Previous plan review feedback:" not in prompt
    assert "STALE_PLAN_APPROVAL_MARKER" not in prompt
    assert '"plan_revisions": 0' in prompt


def test_replanned_plan_gets_full_architect_revision_budget_then_pauses(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    _setup_workspace_files(app)
    app.config["max_revisions"] = 2
    app.config["max_plan_escalations"] = 1
    app.state.update(
        state="TESTING",
        plan_revisions=2,
        code_revisions=2,
        tasks=[
            {
                "id": "T-1",
                "target_files": ["app.py"],
                "status": "completed",
                "rd_level": "senior",
                "qa_level": "senior",
            }
        ],
        staffing={"rd": {"senior": 1}, "qa": {"senior": 1}},
    )
    monkeypatch.setattr(app, "run_command", Mock(return_value=(1, "tests failed")))
    monkeypatch.setattr(app, "escalate_developer_backend", Mock())
    monkeypatch.setattr(
        app,
        "call_manager",
        Mock(
            side_effect=[
                _manager_plan_response("T-2", "First replan"),
                _manager_plan_response("T-2", "Second replan"),
                _manager_plan_response("T-2", "Third replan"),
            ]
        ),
    )

    def agent_router(role, prompt, *args, **kwargs):
        if role.startswith("qa_"):
            return "QA_STATUS: FAILED\napp.py fails assertion"
        if role == "architect":
            return json.dumps({"status": "REJECTED", "feedback": ["Refine plan"]})
        raise AssertionError(f"Unexpected role: {role}")

    monkeypatch.setattr(app, "call_agent", agent_router)

    # QA exhaustion triggers escalation and resets plan_revisions.
    app.step_testing()
    assert app.state["state"] == "DEVELOPING_PLAN"
    assert app.state["plan_revisions"] == 0

    for expected_rev in (1, 2):
        app.step_developing_plan()
        assert app.state["state"] == "REVIEWING_PLAN"
        app.step_reviewing_plan()
        assert app.state["state"] == "DEVELOPING_PLAN"
        assert app.state["plan_revisions"] == expected_rev

    # Exceeding max_revisions (2) on the 3rd Architect rejection pauses for owner.
    app.step_developing_plan()
    assert app.state["state"] == "REVIEWING_PLAN"
    app.step_reviewing_plan()

    assert app.state["state"] == "WAITING_FOR_OWNER"
    assert app.state["human_review_source"] == "Architect"
    assert app.state["human_review_kind"] == "revise"
    assert app.state["resume_state"] == "DEVELOPING_PLAN"
    assert app.state["pass_state"] == "IMPLEMENTING"
    assert app.state["plan_revisions"] == 2
    assert _persisted_state(app)["plan_revisions"] == 2


def test_replanned_plan_with_zero_max_revisions_pauses_on_first_architect_rejection(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    _setup_workspace_files(app)
    app.config["max_revisions"] = 0
    app.config["max_plan_escalations"] = 1
    app.state.update(plan_revisions=2, code_revisions=1)

    assert app.escalate_to_replan_or_pause(
        "QA", "failed", "IMPLEMENTING", "REVIEWING_CODE"
    )
    assert app.state["plan_revisions"] == 0

    monkeypatch.setattr(
        app,
        "call_agent",
        Mock(
            return_value=json.dumps({"status": "REJECTED", "feedback": ["No budget"]})
        ),
    )
    monkeypatch.setattr(app, "escalate_developer_backend", Mock())
    app.state["state"] = "REVIEWING_PLAN"
    app.step_reviewing_plan()

    assert app.state["state"] == "WAITING_FOR_OWNER"
    assert app.state["plan_revisions"] == 0


def test_developer_call_limit_escalation_resets_plan_revisions(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    _setup_workspace_files(app)
    app.config["use_worktree"] = False
    app.config["max_revisions"] = 2
    app.config["max_plan_escalations"] = 1
    app.config["max_developer_calls_per_task"] = 1
    app.config["role_model_routes"]["developer_senior"] = [["agy", "model-a"]]
    app.state.update(
        state="IMPLEMENTING",
        plan_revisions=2,
        code_revisions=2,
        tasks=[
            {
                "id": "T-LIMIT",
                "description": "Update app.py",
                "target_files": ["app.py"],
                "output_contract": {"format": "file_edits"},
                "status": "pending",
                "rd_level": "senior",
                "qa_level": "senior",
            }
        ],
        staffing={"rd": {"senior": 1}, "qa": {"senior": 1}},
    )
    app.record_implementation_approval("approve")
    bad_edit = (
        "[FILE_EDIT_START: app.py]\n[OLD]\nmissing\n[NEW]\nvalue = 2\n"
        "[FILE_EDIT_END: app.py]"
    )
    monkeypatch.setattr(app, "call_agy", Mock(return_value=bad_edit))
    monkeypatch.setattr(backends, "backend_available", Mock(return_value=True))

    app.step_implementing()

    assert app.state["state"] == "DEVELOPING_PLAN"
    assert app.state["plan_escalations"] == 1
    assert app.state["plan_revisions"] == 0
    assert app.state["code_revisions"] == 0
    persisted = _persisted_state(app)
    assert persisted["plan_revisions"] == 0
    assert persisted["code_revisions"] == 0


def test_developer_repeated_error_signature_escalation_resets_plan_revisions(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    _setup_workspace_files(app)
    app.config["max_revisions"] = 10
    app.config["max_plan_escalations"] = 1
    app.state.update(
        state="IMPLEMENTING",
        plan_revisions=2,
        code_revisions=2,
        active_task_id="T-SIG",
        tasks=[],
    )
    task = {"id": "T-SIG", "revisions": 0}
    monkeypatch.setattr(app, "escalate_developer_backend", Mock())
    monkeypatch.setattr(app, "maybe_hire_vendor", Mock())
    monkeypatch.setattr("orchestrator.roles.developer.brain.remember", Mock())

    for line_no in (12, 47, 99):
        app.developer.retry_task_or_pause(
            task, f"OLD text did not match at line {line_no}."
        )

    assert app.state["state"] == "DEVELOPING_PLAN"
    assert app.state["plan_escalations"] == 1
    assert app.state["plan_revisions"] == 0
    assert app.state["code_revisions"] == 0
    persisted = _persisted_state(app)
    assert persisted["plan_revisions"] == 0
    assert persisted["code_revisions"] == 0


def test_multi_escalation_resets_plan_revisions_each_time_then_preserves_on_exhaustion(
    initialized_orchestrator,
):
    app = initialized_orchestrator
    app.config["max_revisions"] = 2
    app.config["max_plan_escalations"] = 2

    app.state.update(plan_revisions=2, code_revisions=2)
    assert app.escalate_to_replan_or_pause(
        "QA", "first fail", "IMPLEMENTING", "REVIEWING_CODE"
    )
    assert app.state["plan_escalations"] == 1
    assert app.state["plan_revisions"] == 0
    assert app.state["code_revisions"] == 0

    # Re-plan uses 1 Architect revision before failing again.
    app.state.update(plan_revisions=1, code_revisions=2)
    assert app.escalate_to_replan_or_pause(
        "Reviewer", "second fail", "IMPLEMENTING", "IMPLEMENTING"
    )
    assert app.state["plan_escalations"] == 2
    assert app.state["plan_revisions"] == 0
    assert app.state["code_revisions"] == 0

    # Re-plan uses 2 Architect revisions, then 3rd failure exhausts escalations.
    app.state.update(plan_revisions=2, code_revisions=2)
    assert not app.escalate_to_replan_or_pause(
        "QA", "third fail", "IMPLEMENTING", "REVIEWING_CODE"
    )
    assert app.state["state"] == "WAITING_FOR_OWNER"
    assert app.state["plan_escalations"] == 2
    assert app.state["plan_revisions"] == 2
    assert _persisted_state(app)["plan_revisions"] == 2


@pytest.mark.parametrize(
    ("source", "pass_state", "expected_kind"),
    [
        ("QA", "REVIEWING_CODE", "revise"),
        ("Reviewer", "IMPLEMENTING", "revise"),
        ("Developer", "IMPLEMENTING", "resume"),
    ],
)
@pytest.mark.parametrize("max_escalations", [0, 1])
def test_exhausted_escalation_preserves_persisted_plan_revisions_and_review_kind(
    initialized_orchestrator, source, pass_state, expected_kind, max_escalations
):
    app = initialized_orchestrator
    app.config["max_plan_escalations"] = max_escalations
    app.state.update(
        plan_revisions=2,
        code_revisions=2,
        plan_escalations=max_escalations,
    )

    assert not app.escalate_to_replan_or_pause(
        source, "failed", "IMPLEMENTING", pass_state
    )

    assert app.state["state"] == "WAITING_FOR_OWNER"
    assert app.state["human_review_source"] == source
    assert app.state["human_review_kind"] == expected_kind
    assert app.state["plan_revisions"] == 2
    assert app.state["code_revisions"] == 2
    persisted = _persisted_state(app)
    assert persisted["plan_revisions"] == 2
    assert persisted["code_revisions"] == 2


def test_escalation_from_legacy_state_missing_plan_revisions_sets_zero(
    initialized_orchestrator,
):
    app = initialized_orchestrator
    app.config["max_plan_escalations"] = 1
    app.state.pop("plan_revisions", None)
    app.state.pop("plan_escalations", None)
    app.state["code_revisions"] = 2

    assert app.escalate_to_replan_or_pause(
        "QA", "failed", "IMPLEMENTING", "REVIEWING_CODE"
    )

    assert app.state["state"] == "DEVELOPING_PLAN"
    assert app.state["plan_escalations"] == 1
    assert app.state["plan_revisions"] == 0
    assert app.state["code_revisions"] == 0
    persisted = _persisted_state(app)
    assert persisted["plan_revisions"] == 0
    assert persisted["code_revisions"] == 0
