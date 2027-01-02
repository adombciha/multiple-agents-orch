"""Edge, error, and caller-level tests for plan review / code review file split (#203)."""

from __future__ import annotations

import argparse
import json
from unittest.mock import Mock

import pytest

from orchestrator.cli import main
from orchestrator.memory import role_memory
from tests.workflow.test_replan_resets_plan_revisions_edges import (
    _manager_plan_response,
    _setup_workspace_files,
)

REVIEW_FILES = (
    "reviewer_output_path",
    "reviewer_output_json_path",
    "plan_review_path",
    "plan_review_json_path",
)


def _write_all_review_files(app, content: str = "previous attempt") -> None:
    for name in REVIEW_FILES:
        getattr(app, name).write_text(content, encoding="utf-8")


def test_architect_rejection_writes_only_plan_review_and_reaches_replan(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    _setup_workspace_files(app)
    app.state.update(state="REVIEWING_PLAN", plan_revisions=0)
    monkeypatch.setattr(app, "escalate_developer_backend", Mock())
    monkeypatch.setattr(
        app,
        "call_agent",
        Mock(
            return_value=json.dumps(
                {"status": "REJECTED", "feedback": ["Missing error path"]}
            )
        ),
    )

    app.step_reviewing_plan()

    assert app.state["state"] == "DEVELOPING_PLAN"
    assert app.state["plan_revisions"] == 1
    assert app.plan_review_path.read_text(encoding="utf-8").startswith(
        "PLAN_STATUS: REJECTED"
    )
    assert "Missing error path" in app.plan_review_path.read_text(encoding="utf-8")
    saved = json.loads(app.plan_review_json_path.read_text(encoding="utf-8"))
    assert saved == {"status": "REJECTED", "feedback": ["Missing error path"]}
    assert not app.reviewer_output_path.exists()
    assert not app.reviewer_output_json_path.exists()

    manager = Mock(return_value=_manager_plan_response())
    monkeypatch.setattr(app, "call_manager", manager)
    app.step_developing_plan()

    prompt = manager.call_args.args[0]
    assert "Previous plan review feedback:" in prompt
    assert "Missing error path" in prompt


def test_pending_plan_feedback_takes_priority_over_plan_review_file(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    _setup_workspace_files(app)
    app.state.update(
        state="DEVELOPING_PLAN",
        plan_revisions=1,
        pending_plan_feedback="OWNER_PRIORITY_FEEDBACK",
    )
    app.plan_review_path.write_text(
        "PLAN_STATUS: REJECTED\n\n- ARCHITECT_FILE_FEEDBACK\n", encoding="utf-8"
    )
    app.reviewer_output_path.write_text(
        "REJECTED\nREVIEWER_CODE_FEEDBACK", encoding="utf-8"
    )
    manager = Mock(return_value=_manager_plan_response())
    monkeypatch.setattr(app, "call_manager", manager)

    app.step_developing_plan()

    prompt = manager.call_args.args[0]
    assert "Previous plan review feedback:" in prompt
    assert "OWNER_PRIORITY_FEEDBACK" in prompt
    assert "ARCHITECT_FILE_FEEDBACK" not in prompt
    assert "REVIEWER_CODE_FEEDBACK" not in prompt


def test_replan_does_not_fallback_to_reviewer_output_when_plan_review_missing(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    _setup_workspace_files(app)
    app.state.update(state="DEVELOPING_PLAN", plan_revisions=1)
    app.plan_review_path.unlink(missing_ok=True)
    app.reviewer_output_path.write_text(
        "REJECTED\nSTALE_CODE_REVIEW_ONLY", encoding="utf-8"
    )
    manager = Mock(return_value=_manager_plan_response())
    monkeypatch.setattr(app, "call_manager", manager)

    app.step_developing_plan()

    prompt = manager.call_args.args[0]
    assert "Previous plan review feedback:" not in prompt
    assert "STALE_CODE_REVIEW_ONLY" not in prompt


def test_initial_plan_ignores_stale_plan_review_when_plan_revisions_is_zero(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    _setup_workspace_files(app)
    app.state.update(state="DEVELOPING_PLAN", plan_revisions=0)
    app.plan_review_path.write_text(
        "PLAN_STATUS: REJECTED\n\n- STALE_PLAN_FEEDBACK\n", encoding="utf-8"
    )
    manager = Mock(return_value=_manager_plan_response())
    monkeypatch.setattr(app, "call_manager", manager)

    app.step_developing_plan()

    prompt = manager.call_args.args[0]
    assert "Previous plan review feedback:" not in prompt
    assert "STALE_PLAN_FEEDBACK" not in prompt


def test_delivery_evidence_reports_no_code_review_when_only_plan_review_exists(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    _setup_workspace_files(app)
    monkeypatch.setattr(
        app,
        "call_agent",
        Mock(return_value='{"status":"APPROVED","feedback":["ok"]}'),
    )
    app.step_reviewing_plan()

    _qa_report, review = app.manager._delivery_evidence()
    assert review == "No code review available."
    assert "PLAN_STATUS" not in review

    app.reviewer_output_path.write_text(
        "REVIEW_STATUS: APPROVED\nLooks good.", encoding="utf-8"
    )
    _qa_report, review = app.manager._delivery_evidence()
    assert review == "REVIEW_STATUS: APPROVED\nLooks good."


def test_clear_run_state_propagates_oserror_when_review_unlink_fails(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    app.state["state"] = "FAILED"
    app.reviewer_output_path.write_text("old review", encoding="utf-8")
    app.reviewer_output_json_path.write_text("{}", encoding="utf-8")
    app.plan_review_json_path.write_text("{}", encoding="utf-8")
    # A directory at plan_review_path makes Path.unlink() raise a real OSError.
    app.plan_review_path.mkdir()
    (app.plan_review_path / "keep").write_text("x", encoding="utf-8")
    monkeypatch.setattr(app, "cleanup_worktree", Mock(return_value=True))
    monkeypatch.setattr(role_memory, "record_outcome", Mock())

    with pytest.raises(OSError):
        main.clear_run_state(app, "PLANNING", discard_worktree=True, reason="reset")

    assert app.state["state"] == "FAILED"


def test_clear_run_state_succeeds_when_review_files_are_absent_or_partial(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    monkeypatch.setattr(app, "cleanup_worktree", Mock(return_value=True))
    monkeypatch.setattr(role_memory, "record_outcome", Mock())

    # Only one of the four review files exists.
    app.plan_review_path.write_text("PLAN_STATUS: APPROVED", encoding="utf-8")
    main.clear_run_state(app, "PLANNING", discard_worktree=True, reason="reset")
    assert not app.plan_review_path.exists()
    assert app.state["state"] == "PLANNING"

    # None of the four review files exist.
    main.clear_run_state(app, "PLANNING", discard_worktree=True, reason="reject")
    assert all(not getattr(app, name).exists() for name in REVIEW_FILES)


def test_cli_reject_removes_review_files_and_keeps_request_and_qa(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    _setup_workspace_files(app)
    _write_all_review_files(app)
    app.qa_report_path.write_text("QA_STATUS: FAILED", encoding="utf-8")
    app.test_results_path.write_text("Exit Code: 1", encoding="utf-8")
    app.state.update(state="FAILED", run_attempt=2)
    app.save_state()
    monkeypatch.setattr(app, "cleanup_worktree", Mock(return_value=True))
    monkeypatch.setattr(role_memory, "record_outcome", Mock())

    rc = main._cmd_reject(app, argparse.Namespace(run=False))

    assert rc is None
    assert [name for name in REVIEW_FILES if getattr(app, name).exists()] == []
    assert app.request_path.exists()
    assert app.qa_report_path.exists()
    assert app.test_results_path.exists()
    persisted = json.loads(app.state_path.read_text(encoding="utf-8"))
    assert persisted["state"] == "PLANNING"
    assert persisted["run_attempt"] == 3


def test_cli_reset_to_reviewing_code_clears_reviews_and_reviewer_still_runs(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    _setup_workspace_files(app)
    _write_all_review_files(app)
    app.qa_report_path.write_text("QA_STATUS: PASSED", encoding="utf-8")
    app.test_results_path.write_text("1 passed", encoding="utf-8")
    app.state.update(state="FAILED")
    app.save_state()
    monkeypatch.setattr(app, "cleanup_worktree", Mock(return_value=True))
    monkeypatch.setattr(role_memory, "record_outcome", Mock())

    rc = main._cmd_reset(app, argparse.Namespace(state="REVIEWING_CODE"))

    assert rc is None
    assert [name for name in REVIEW_FILES if getattr(app, name).exists()] == []
    assert not app.request_path.exists()
    assert app.qa_report_path.exists()
    assert app.test_results_path.exists()
    assert json.loads(app.state_path.read_text(encoding="utf-8"))["state"] == (
        "REVIEWING_CODE"
    )

    # ReviewerAgent opens test_results.txt unconditionally and handles missing
    # reviewer_output.json cleanly, writing only reviewer_output.* on completion.
    monkeypatch.setattr(
        app,
        "call_agent",
        Mock(
            return_value=json.dumps(
                {
                    "status": "APPROVED",
                    "feedback": ["Code matches requirements."],
                    "process_feedback": [],
                }
            )
        ),
    )
    app.step_reviewing_code()

    assert app.reviewer_output_path.exists()
    assert app.reviewer_output_json_path.exists()
    assert not app.plan_review_path.exists()
    assert not app.plan_review_json_path.exists()


def test_archive_previous_run_copies_plan_review_to_archive_directory(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    app.request_path.write_text("Fix app.py", encoding="utf-8")
    app.plan_review_path.write_text(
        "PLAN_STATUS: APPROVED\n\n- Looks solid.\n", encoding="utf-8"
    )
    app.reviewer_output_path.write_text("APPROVED\n", encoding="utf-8")
    app.state["state"] = "FAILED"
    app.save_state()
    monkeypatch.setattr(role_memory, "record_outcome", Mock())

    from orchestrator.cli import run_lifecycle

    assert run_lifecycle.archive_previous_run(app) is True

    archive_dirs = list((app.workspace / ".ai-company-archive").glob("run-*"))
    assert len(archive_dirs) == 1
    archived_plan_review = archive_dirs[0] / "plan_review.md"
    assert archived_plan_review.exists()
    assert (
        archived_plan_review.read_text(encoding="utf-8")
        == "PLAN_STATUS: APPROVED\n\n- Looks solid.\n"
    )
    assert (archive_dirs[0] / "reviewer_output.md").read_text(encoding="utf-8") == (
        "APPROVED\n"
    )
