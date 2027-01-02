"""Runs that need no confirmation still write their artifacts before `delivered`."""

from __future__ import annotations

import itertools
import json
from unittest.mock import Mock

import pytest

from orchestrator import AgentOrchestrator
from orchestrator.cli.gui_service import GuiService
from orchestrator.cli.owner_actions import _deliver_waiting_workflow, apply_continue
from orchestrator.cli.run_lifecycle import clear_run_state
from tests.helpers.ai_company import write_ai_company
from tests.workflow.test_orchestrator import _init_gui_delivery_git_repo

UNCONFIRMED = {"require_delivery_confirmation": False}
ARTIFACTS = ("final_report_path", "meeting_memory_path")


@pytest.fixture(autouse=True)
def model(monkeypatch):
    """Every non-Reviewer reply differs, so a repeated CHANGELOG entry shows."""
    calls = itertools.count()

    def reply(role, *args, **kwargs):
        if role == "reviewer":
            return json.dumps(
                {"status": "APPROVED", "feedback": [], "process_feedback": []}
            )
        return f"- Change number {next(calls)}"

    mock = Mock(side_effect=reply)
    monkeypatch.setattr(AgentOrchestrator, "call_agent", mock)
    return mock


def _write_review_inputs(app):
    app.request_path.write_text("request", encoding="utf-8")
    app.requirements_path.write_text("requirements", encoding="utf-8")
    app.plan_path.write_text("plan", encoding="utf-8")
    app.test_results_path.write_text("1 passed", encoding="utf-8")


def _app(root, config_overrides=UNCONFIRMED, **state):
    write_ai_company(
        root,
        config_overrides=config_overrides,
        state_overrides={
            "state": "REVIEWING_CODE",
            "workflow_mode": "delivery",
            "run_id": "run-1",
            **state,
        },
    )
    app = AgentOrchestrator(root)
    app.load_config_and_state()
    _write_review_inputs(app)
    return app


def _reopen(app):
    fresh = AgentOrchestrator(app.workspace)
    fresh.load_config_and_state()
    return fresh


def _entries(app):
    text = (app.workspace / "CHANGELOG.md").read_text(encoding="utf-8")
    return [line for line in text.splitlines() if line.startswith("- ")]


def _assert_delivered(app):
    assert app.state["state"] == "COMPLETED"
    assert app.state["delivery"]["delivered"] is True
    assert "legacy" not in app.state["delivery"]
    for artifact in ARTIFACTS:
        assert getattr(app, artifact).exists()
    assert len(_entries(app)) == 1


def test_run_without_git_writes_report_before_it_is_delivered(
    tmp_path, no_git, monkeypatch
):
    app = _app(tmp_path)
    delivered_at_report = []
    call_manager = app.manager.call_manager

    def report(*args, **kwargs):
        delivered_at_report.append(app.state["delivery"]["delivered"])
        return call_manager(*args, **kwargs)

    monkeypatch.setattr(app.manager, "call_manager", report)

    app.run_to_end()

    assert delivered_at_report == [False]
    _assert_delivered(app)
    _assert_delivered(_reopen(app))


def test_git_run_with_worktree_mode_disabled_finishes_without_confirmation(
    tmp_path, no_git, monkeypatch
):
    app = _app(
        tmp_path,
        {**UNCONFIRMED, "use_worktree": False},
        state="WAITING_FOR_DELIVERY",
    )
    app.has_git = True
    monkeypatch.setattr(
        app.manager, "_inspect_delivery_state", Mock(return_value=("stat", "patch", ""))
    )
    preview, cleanup = Mock(), Mock()
    monkeypatch.setattr(app, "create_delivery_preview", preview)
    monkeypatch.setattr(app, "cleanup_worktree", cleanup)

    app.run_to_end()

    _assert_delivered(app)
    preview.assert_not_called()
    cleanup.assert_not_called()


def test_worktree_run_auto_delivers_via_snapshot_when_confirmation_is_off(tmp_path):
    _init_gui_delivery_git_repo(tmp_path)
    app = AgentOrchestrator(tmp_path)
    app.init_project()
    app.setup_worktree()
    config = json.loads(app.config_path.read_text(encoding="utf-8"))
    app.config_path.write_text(json.dumps({**config, **UNCONFIRMED}), encoding="utf-8")
    app.state.update(state="REVIEWING_CODE", workflow_mode="delivery")
    app.save_state()
    _write_review_inputs(app)
    (app.ai_dir / "worktree" / "app.py").write_text("feature\n", encoding="utf-8")

    app.run_to_end()

    _assert_delivered(app)
    assert (tmp_path / "app.py").read_text(encoding="utf-8") == "feature\n"


@pytest.mark.parametrize("blocker", ["setting", "criteria", "directory", "symlink"])
def test_confirmation_is_required(tmp_path, no_git, blocker):
    app = _app(tmp_path)
    assert app.manager.delivers_unconfirmed() is True

    if blocker == "setting":
        app.config["require_delivery_confirmation"] = True
    elif blocker == "criteria":
        app.state["acceptance_criteria"] = [{"id": "AC-01"}]
    elif blocker == "directory":
        (app.ai_dir / "worktree").mkdir()
    else:
        (app.ai_dir / "worktree").symlink_to(tmp_path / "missing")

    assert app.manager.delivers_unconfirmed() is False


def test_error_before_delivery_resumes_with_continue(tmp_path, no_git, monkeypatch):
    app = _app(tmp_path)
    monkeypatch.setattr(
        app.assistant,
        "generate_meeting_memory",
        Mock(side_effect=[RuntimeError("boom"), "memory"]),
    )

    app.run_to_end()

    assert app.state["state"] == "WAITING_FOR_OWNER"
    assert app.state["delivery"]["delivered"] is False

    assert apply_continue(app) is True
    app.run_to_end()

    _assert_delivered(app)


def _interrupt_after_changelog(app, monkeypatch):
    monkeypatch.setattr(
        app.manager, "_review_worker_weights", Mock(side_effect=KeyboardInterrupt)
    )
    with pytest.raises(KeyboardInterrupt):
        app.run_to_end()


def _continue(app):
    assert apply_continue(app) is True
    app.run_to_end()


def _deliver(app):
    assert _deliver_waiting_workflow(app, None) == 0


@pytest.mark.parametrize("resume", [_continue, _deliver, AgentOrchestrator.run_to_end])
def test_hard_interrupt_after_changelog_does_not_write_it_twice(
    tmp_path, no_git, monkeypatch, resume
):
    app = _app(tmp_path)
    _interrupt_after_changelog(app, monkeypatch)

    fresh = _reopen(app)
    resume(fresh)

    _assert_delivered(_reopen(fresh))


@pytest.mark.parametrize("reason", ["reject", "reset"])
def test_rejected_attempt_does_not_reuse_the_old_report(
    tmp_path, no_git, monkeypatch, model, reason
):
    app = _app(tmp_path, None)
    monkeypatch.setattr(app, "create_delivery_preview", Mock())
    app.run_to_end()
    old_report = app.final_report_path.read_text(encoding="utf-8")

    clear_run_state(app, "PLANNING", discard_worktree=True, reason=reason)

    assert "delivery_artifacts_prepared" not in app.state
    assert "changelog_written" not in app.state
    app.state.update(state="REVIEWING_CODE", run_id="run-1")
    app.save_state()
    model.reset_mock()
    app.run_to_end()

    assert any(call.args[0] == "manager" for call in model.call_args_list)
    assert app.final_report_path.read_text(encoding="utf-8") != old_report


def test_gui_delivery_finishes_an_interrupted_unconfirmed_run(
    tmp_path, no_git, monkeypatch
):
    _interrupt_after_changelog(_app(tmp_path), monkeypatch)

    result = GuiService(tmp_path).delivery(confirm=False)

    assert result["state"] == "COMPLETED"
    assert "delivery_confirmation_required" not in result
    assert len(_entries(_reopen(AgentOrchestrator(tmp_path)))) == 1


def test_continue_still_refuses_when_confirmation_is_on(tmp_path, no_git):
    app = _app(tmp_path, None, state="WAITING_FOR_DELIVERY")

    with pytest.raises(RuntimeError, match="Delivery confirmation is required"):
        apply_continue(app)


def test_delivers_unconfirmed_checks_git_worktree_flag_and_defaults(tmp_path, no_git):
    app = _app(tmp_path)
    app.has_git = True
    app.config["use_worktree"] = True
    assert not (app.ai_dir / "worktree").exists()
    assert app.manager.delivers_unconfirmed() is False

    app.config["use_worktree"] = False
    assert app.manager.delivers_unconfirmed() is True

    (app.ai_dir / "worktree").mkdir()
    assert app.manager.delivers_unconfirmed() is False
    (app.ai_dir / "worktree").rmdir()

    app.config.pop("use_worktree", None)
    assert app.manager.delivers_unconfirmed() is False

    app.has_git = False
    app.config.pop("require_delivery_confirmation", None)
    assert app.manager.delivers_unconfirmed() is False


def _gui_deliver(app):
    result = GuiService(app.workspace).delivery(confirm=False)
    assert result["state"] == "COMPLETED"
    assert "delivery_confirmation_required" not in result


@pytest.mark.parametrize(
    "finish", [_continue, _deliver, AgentOrchestrator.run_to_end, _gui_deliver]
)
def test_switching_confirmation_off_while_waiting_finishes_without_rewriting_artifacts(
    tmp_path, no_git, model, finish
):
    app = _app(
        tmp_path,
        UNCONFIRMED,
        state="WAITING_FOR_DELIVERY",
        delivery={"delivered": False, "report_done": False},
        delivery_artifacts_prepared=True,
        changelog_written=True,
        delivery_preview={"snapshot": "old"},
        delivery_preview_presented=True,
        presented_delivery_snapshot={"snapshot": "old"},
        delivery_confirmed=False,
    )
    app.final_report_path.write_text("existing report\n", encoding="utf-8")
    app.meeting_memory_path.write_text("existing memory\n", encoding="utf-8")
    (tmp_path / "CHANGELOG.md").write_text(
        "## [Unreleased]\n\n- Existing entry\n", encoding="utf-8"
    )
    model.reset_mock()

    finish(app)

    reopened = _reopen(app)
    _assert_delivered(reopened)
    assert reopened.state["delivery"].get("delivered_at")
    for stale_key in (
        "delivery_preview",
        "delivery_preview_presented",
        "presented_delivery_snapshot",
        "delivery_confirmed",
    ):
        assert stale_key not in reopened.state
    assert model.call_count == 0
    assert reopened.final_report_path.read_text(encoding="utf-8") == "existing report\n"
    assert _entries(reopened) == ["- Existing entry"]


@pytest.mark.parametrize(
    "blocker", ["criteria", "directory", "symlink", "git_worktree_mode"]
)
def test_apply_continue_refuses_waiting_delivery_when_blocked_even_if_setting_false(
    tmp_path, no_git, blocker
):
    app = _app(tmp_path, UNCONFIRMED, state="WAITING_FOR_DELIVERY")
    if blocker == "criteria":
        app.state["acceptance_criteria"] = [{"id": "AC-01"}]
    elif blocker == "directory":
        (app.ai_dir / "worktree").mkdir()
    elif blocker == "symlink":
        (app.ai_dir / "worktree").symlink_to(tmp_path / "missing")
    else:
        app.has_git = True
        app.config["use_worktree"] = True

    with pytest.raises(RuntimeError, match="Delivery confirmation is required"):
        apply_continue(app)


def test_worktree_run_with_confirmation_off_still_requires_gui_and_cli_confirmation_when_criteria_present(
    tmp_path,
):
    _init_gui_delivery_git_repo(tmp_path)
    app = AgentOrchestrator(tmp_path)
    app.init_project()
    app.setup_worktree()
    config = json.loads(app.config_path.read_text(encoding="utf-8"))
    app.config_path.write_text(json.dumps({**config, **UNCONFIRMED}), encoding="utf-8")
    app.state.update(
        state="WAITING_FOR_DELIVERY",
        workflow_mode="delivery",
        delivery={"delivered": False, "report_done": False},
        tasks=[{"id": "T1", "target_files": ["app.py"], "status": "completed"}],
        acceptance_criteria=[
            {
                "id": "AC-01",
                "requirement": "req",
                "kind": "manual",
                "check": "chk",
                "task_ids": ["T1"],
            }
        ],
    )
    _write_review_inputs(app)
    app.record_implementation_approval("approve")
    app.save_state()
    (app.ai_dir / "worktree" / "app.py").write_text("feature\n", encoding="utf-8")

    app.run_to_end()

    with pytest.raises(RuntimeError, match="Delivery confirmation is required"):
        apply_continue(_reopen(app))

    gui_status = GuiService(tmp_path).delivery(confirm=False)
    assert gui_status["state"] == "WAITING_FOR_DELIVERY"
    assert gui_status["delivery_confirmation_required"] is True
    assert (tmp_path / "app.py").read_text(encoding="utf-8") == "base\n"

    cli_app = _reopen(app)
    assert _deliver_waiting_workflow(cli_app, None) == 0
    assert cli_app.state["state"] == "WAITING_FOR_DELIVERY"
    assert cli_app.state["delivery"]["delivered"] is False
    assert (tmp_path / "app.py").read_text(encoding="utf-8") == "base\n"


def test_non_git_run_with_acceptance_criteria_does_not_complete_unconfirmed(
    tmp_path, no_git, monkeypatch
):
    app = _app(
        tmp_path,
        UNCONFIRMED,
        state="WAITING_FOR_DELIVERY",
        delivery={"delivered": False, "report_done": False},
        acceptance_criteria=[
            {
                "id": "AC-01",
                "requirement": "req",
                "kind": "manual",
                "check": "chk",
                "task_ids": ["T1"],
            }
        ],
    )
    preview = Mock()
    monkeypatch.setattr(app, "create_delivery_preview", preview)

    app.run_to_end()

    assert app.state["state"] == "WAITING_FOR_DELIVERY"
    assert app.state["delivery"]["delivered"] is False
    assert app.state.get("delivery_artifacts_prepared") is True
    preview.assert_called_once()


def test_artifact_error_surfaces_in_gui_without_marking_delivered(
    tmp_path, no_git, monkeypatch
):
    _app(
        tmp_path,
        UNCONFIRMED,
        state="WAITING_FOR_DELIVERY",
        delivery={"delivered": False, "report_done": False},
    )
    service = GuiService(tmp_path)
    monkeypatch.setattr(
        service.orchestrator.manager,
        "call_manager",
        Mock(side_effect=RuntimeError("report boom")),
    )

    with pytest.raises(RuntimeError, match="report boom"):
        service.delivery(confirm=False)

    reopened = _reopen(service.orchestrator)
    assert reopened.state["state"] == "WAITING_FOR_DELIVERY"
    assert reopened.state["delivery"]["delivered"] is False


def test_changelog_error_fails_cli_deliver_without_marking_delivered(
    tmp_path, no_git, monkeypatch
):
    app = _app(
        tmp_path,
        UNCONFIRMED,
        state="WAITING_FOR_DELIVERY",
        delivery={"delivered": False, "report_done": False},
    )
    monkeypatch.setattr(
        app.assistant,
        "generate_changelog",
        Mock(side_effect=RuntimeError("changelog boom")),
    )

    assert _deliver_waiting_workflow(app, None) == 1
    reopened = _reopen(app)
    assert reopened.state["state"] == "WAITING_FOR_DELIVERY"
    assert reopened.state["delivery"]["delivered"] is False
    assert reopened.state.get("changelog_written") is not True


def test_completed_unconfirmed_run_is_idempotent_on_rerun(tmp_path, no_git, model):
    app = _app(tmp_path)
    app.run_to_end()
    _assert_delivered(app)

    model.reset_mock()
    fresh = _reopen(app)
    fresh.run_to_end()

    assert model.call_count == 0
    _assert_delivered(_reopen(fresh))


def test_research_workflow_with_confirmation_off_completes_without_delivery_step(
    tmp_path, no_git, monkeypatch
):
    app = _app(tmp_path, UNCONFIRMED, workflow_mode="research")
    delivery_step = Mock()
    monkeypatch.setattr(app, "step_waiting_for_delivery", delivery_step)

    app.run_to_end()

    assert app.state["state"] == "COMPLETED"
    delivery_step.assert_not_called()
    assert not (tmp_path / "CHANGELOG.md").exists()
