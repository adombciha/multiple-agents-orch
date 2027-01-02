"""The Architect's plan review and the Reviewer's code review use separate files (#203)."""

from __future__ import annotations

import json
from unittest.mock import Mock

import pytest

from orchestrator.cli import main
from orchestrator.memory import role_memory
from tests.workflow.test_orchestrator import approve_test_implementation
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


def _approve_plan(app, monkeypatch):
    _setup_workspace_files(app)
    monkeypatch.setattr(
        app,
        "call_agent",
        Mock(return_value='{"status":"APPROVED","feedback":["ok"]}'),
    )
    app.step_reviewing_plan()


def _qa_fix_prompt(app, monkeypatch):
    """Run one QA-driven fix task and return the Developer prompt."""
    app.state.update(
        state="IMPLEMENTING",
        code_revisions=1,
        tasks=[
            {
                "id": "T-FIX",
                "description": "Fix app.py",
                "target_files": ["app.py"],
                "status": "pending",
                "rd_level": "senior",
                "qa_level": "senior",
                "output_contract": {"format": "file_blocks"},
            }
        ],
        staffing={"rd": {"senior": 1}, "qa": {"senior": 1}},
    )
    app.qa_report_path.write_text("QA_STATUS: FAILED\nQA_MARKER", encoding="utf-8")
    app.test_results_path.write_text("Exit Code: 1", encoding="utf-8")
    call = Mock(return_value="[FILE_START: app.py]\nvalue = 2\n[FILE_END: app.py]")
    monkeypatch.setattr(app, "call_agent", call)
    approve_test_implementation(app)
    app.step_implementing()
    return call.call_args.args[1]


def test_architect_plan_review_is_not_written_as_code_review(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator

    _approve_plan(app, monkeypatch)

    assert app.plan_review_path.read_text(encoding="utf-8").startswith(
        "PLAN_STATUS: APPROVED"
    )
    saved = json.loads(app.plan_review_json_path.read_text(encoding="utf-8"))
    assert saved["status"] == "APPROVED"
    assert not app.reviewer_output_path.exists()
    assert not app.reviewer_output_json_path.exists()


def test_qa_fix_prompt_has_no_code_review_block_when_only_a_plan_review_exists(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    _approve_plan(app, monkeypatch)

    prompt = _qa_fix_prompt(app, monkeypatch)

    assert "--- QA Feedback" in prompt and "QA_MARKER" in prompt
    assert "Code Review Feedback" not in prompt
    assert "PLAN_STATUS" not in prompt


def test_code_review_block_still_appears_after_a_real_code_review(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    _approve_plan(app, monkeypatch)
    app.reviewer_output_path.write_text("REJECTED\nREVIEW_MARKER", encoding="utf-8")

    prompt = _qa_fix_prompt(app, monkeypatch)

    assert "Code Review Feedback" in prompt and "REVIEW_MARKER" in prompt


def test_replan_reads_plan_review_not_code_review(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    _setup_workspace_files(app)
    app.state.update(state="DEVELOPING_PLAN", plan_revisions=1)
    app.plan_review_path.write_text(
        "PLAN_STATUS: REJECTED\n\n- ARCHITECT_MARKER\n", encoding="utf-8"
    )
    app.reviewer_output_path.write_text(
        "REJECTED\nCODE_REVIEW_MARKER", encoding="utf-8"
    )
    manager = Mock(return_value=_manager_plan_response())
    monkeypatch.setattr(app, "call_manager", manager)

    app.step_developing_plan()

    prompt = manager.call_args.args[0]
    assert "Previous plan review feedback:" in prompt
    assert "ARCHITECT_MARKER" in prompt
    assert "CODE_REVIEW_MARKER" not in prompt


def _write_review_files(app):
    for name in REVIEW_FILES:
        getattr(app, name).write_text("previous attempt", encoding="utf-8")


@pytest.mark.parametrize("reason", ["reject", "reset"])
def test_reject_and_reset_remove_previous_review_files(
    initialized_orchestrator, monkeypatch, reason
):
    app = initialized_orchestrator
    _write_review_files(app)
    app.qa_report_path.write_text("qa", encoding="utf-8")
    app.test_results_path.write_text("tests", encoding="utf-8")
    monkeypatch.setattr(app, "cleanup_worktree", Mock(return_value=True))
    monkeypatch.setattr(role_memory, "record_outcome", Mock())

    main.clear_run_state(app, "PLANNING", discard_worktree=True, reason=reason)

    assert [name for name in REVIEW_FILES if getattr(app, name).exists()] == []
    # reset --state REVIEWING_CODE reads the test results unconditionally.
    assert app.qa_report_path.exists() and app.test_results_path.exists()


def test_failed_worktree_cleanup_keeps_review_files(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    _write_review_files(app)
    monkeypatch.setattr(app, "cleanup_worktree", Mock(return_value=False))

    with pytest.raises(RuntimeError, match="run state was preserved"):
        main.clear_run_state(app, "PLANNING", discard_worktree=True, reason="reset")

    assert all(getattr(app, name).exists() for name in REVIEW_FILES)


def test_start_archives_the_plan_review(initialized_orchestrator, monkeypatch):
    app = initialized_orchestrator
    app.request_path.write_text("Fix app.py", encoding="utf-8")
    app.state["state"] = "FAILED"
    app.save_state()
    app.plan_review_path.write_text("PLAN_STATUS: REJECTED", encoding="utf-8")
    from orchestrator.cli import run_lifecycle

    archive = Mock(return_value=True)
    monkeypatch.setattr(run_lifecycle, "_archive_run_files", archive)
    monkeypatch.setattr(role_memory, "record_outcome", Mock())

    assert run_lifecycle.archive_previous_run(app)

    assert app.plan_review_path in archive.call_args.args[1]
