import json
import sys
from unittest.mock import Mock

import pytest

from orchestrator.cli import gui_service
from orchestrator.cli.main import main
from orchestrator.cli.owner_actions import apply_review_decision
from orchestrator.cli.run_lifecycle import clear_run_state
from orchestrator.core.state import AgentOrchestrator
from tests.helpers.ai_company import write_ai_company


def exhaust_code_revisions(app):
    app.state["code_revisions"] = 2
    return app.escalate_to_replan_or_pause(
        "QA", "failed", "IMPLEMENTING", "REVIEWING_CODE"
    )


def test_clear_run_state_restores_the_plan_escalation_budget(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    app.config["max_plan_escalations"] = 1
    exhaust_code_revisions(app)
    assert app.state["plan_escalations"] == 1
    monkeypatch.setattr(app, "cleanup_worktree", Mock(return_value=True))

    clear_run_state(app, "PLANNING", discard_worktree=True, reason="reset")

    assert app.state["plan_escalations"] == 0
    assert exhaust_code_revisions(app) is True
    assert app.state["state"] == "DEVELOPING_PLAN"


@pytest.mark.parametrize("command", ["reject", "reset"])
def test_cli_reject_and_reset_clear_plan_escalations(
    initialized_orchestrator, monkeypatch, command
):
    app = initialized_orchestrator
    app.request_path.write_text("Task prompt", encoding="utf-8")
    app.state["plan_escalations"] = 1
    app.save_state()
    monkeypatch.setattr(AgentOrchestrator, "cleanup_worktree", Mock(return_value=True))
    monkeypatch.chdir(app.workspace)
    monkeypatch.setattr(sys, "argv", ["orchestrator.py", command])

    main()

    state = json.loads(app.state_path.read_text(encoding="utf-8"))
    assert state["plan_escalations"] == 0


def test_gui_reset_and_reject_restore_plan_escalation_budget(
    tmp_path, no_git, monkeypatch
):
    write_ai_company(tmp_path, config_overrides={"max_plan_escalations": 1})
    service = gui_service.GuiService(tmp_path)
    app = service.orchestrator
    app.load_config_and_state()
    app.request_path.write_text("Task prompt", encoding="utf-8")
    assert exhaust_code_revisions(app) is True
    assert exhaust_code_revisions(app) is False
    assert app.state["state"] == "WAITING_FOR_OWNER"
    assert app.state["plan_escalations"] == 1
    monkeypatch.setattr(app, "cleanup_worktree", Mock(return_value=True))

    service.review("reject")
    assert app.read_state_snapshot()["state"] == "FAILED"
    assert app.read_state_snapshot()["plan_escalations"] == 1

    reject_status = service.reset(keep_request=True)
    assert reject_status["state"] == "PLANNING"
    assert app.request_path.read_text(encoding="utf-8") == "Task prompt"
    assert app.read_state_snapshot()["plan_escalations"] == 0
    assert exhaust_code_revisions(app) is True
    assert app.state["state"] == "DEVELOPING_PLAN"
    assert app.state["plan_escalations"] == 1

    reset_status = service.reset()
    assert reset_status["state"] == "PLANNING"
    assert not app.request_path.exists()
    assert app.read_state_snapshot()["plan_escalations"] == 0
    assert exhaust_code_revisions(app) is True
    assert app.state["state"] == "DEVELOPING_PLAN"


def test_multi_escalation_budget_is_fully_restored_after_clear_run_state(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    app.config["max_plan_escalations"] = 2
    assert exhaust_code_revisions(app) is True
    assert exhaust_code_revisions(app) is True
    assert exhaust_code_revisions(app) is False
    assert app.state["state"] == "WAITING_FOR_OWNER"
    assert app.state["plan_escalations"] == 2
    monkeypatch.setattr(app, "cleanup_worktree", Mock(return_value=True))

    clear_run_state(app, "PLANNING", discard_worktree=True, reason="reset")

    assert app.state["plan_escalations"] == 0
    assert exhaust_code_revisions(app) is True
    assert app.state["plan_escalations"] == 1
    assert exhaust_code_revisions(app) is True
    assert app.state["plan_escalations"] == 2
    assert exhaust_code_revisions(app) is False
    assert app.state["state"] == "WAITING_FOR_OWNER"


def test_legacy_state_without_plan_escalations_key_works_and_resets(
    tmp_path, no_git, monkeypatch
):
    write_ai_company(tmp_path)
    app = AgentOrchestrator(tmp_path)
    app.load_config_and_state()
    assert "plan_escalations" not in app.state
    monkeypatch.setattr(app, "cleanup_worktree", Mock(return_value=True))

    clear_run_state(app, "PLANNING", discard_worktree=True, reason="reset")

    assert app.state["plan_escalations"] == 0

    legacy_dir = tmp_path / "legacy2"
    legacy_dir.mkdir()
    write_ai_company(legacy_dir)
    legacy = AgentOrchestrator(legacy_dir)
    legacy.load_config_and_state()
    assert "plan_escalations" not in legacy.state
    assert exhaust_code_revisions(legacy) is True
    assert legacy.state["plan_escalations"] == 1
    assert legacy.state["state"] == "DEVELOPING_PLAN"


def test_worktree_cleanup_failure_preserves_plan_escalations(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    app.state["state"] = "FAILED"
    app.state["plan_escalations"] = 1
    app.save_state()
    monkeypatch.setattr(AgentOrchestrator, "cleanup_worktree", Mock(return_value=False))

    with pytest.raises(RuntimeError, match="cleanup failed"):
        clear_run_state(app, "PLANNING", discard_worktree=True, reason="reset")

    assert app.state["plan_escalations"] == 1
    assert (
        json.loads(app.state_path.read_text(encoding="utf-8"))["plan_escalations"] == 1
    )

    monkeypatch.chdir(app.workspace)
    monkeypatch.setattr(sys, "argv", ["orchestrator.py", "reject"])
    assert main() == 1
    assert (
        json.loads(app.state_path.read_text(encoding="utf-8"))["plan_escalations"] == 1
    )


@pytest.mark.parametrize(
    ("source", "resume_state", "pass_state"),
    [
        ("Architect", "DEVELOPING_PLAN", "IMPLEMENTING"),
        ("Manager", "DEVELOPING_PLAN", "IMPLEMENTING"),
        ("Reviewer", "IMPLEMENTING", "IMPLEMENTING"),
    ],
)
def test_review_revise_keeps_exhausted_plan_escalation_budget(
    initialized_orchestrator, source, resume_state, pass_state
):
    app = initialized_orchestrator
    app.config["max_plan_escalations"] = 1
    app.state.update(
        plan_escalations=1,
        plan_revisions=1,
        code_revisions=2,
    )
    app.pause_for_human_review(
        source, "Fix the breakdown", resume_state, pass_state, decision_kind="revise"
    )

    apply_review_decision(app, "revise", reset_revisions=True)

    assert app.state["plan_escalations"] == 1
    assert (
        json.loads(app.state_path.read_text(encoding="utf-8"))["plan_escalations"] == 1
    )
    assert exhaust_code_revisions(app) is False
    assert app.state["state"] == "WAITING_FOR_OWNER"


@pytest.mark.parametrize(
    ("argv", "expected_state"),
    [
        (["reject"], "PLANNING"),
        (["reset", "--state", "IMPLEMENTING"], "IMPLEMENTING"),
    ],
)
def test_cli_reject_or_custom_reset_from_owner_pause_allows_replan_again(
    initialized_orchestrator, monkeypatch, argv, expected_state
):
    app = initialized_orchestrator
    app.config["max_plan_escalations"] = 1
    app.request_path.write_text("Task prompt", encoding="utf-8")
    assert exhaust_code_revisions(app) is True
    assert exhaust_code_revisions(app) is False
    assert app.state["state"] == "WAITING_FOR_OWNER"
    assert app.state["plan_escalations"] == 1

    monkeypatch.setattr(AgentOrchestrator, "cleanup_worktree", Mock(return_value=True))
    monkeypatch.chdir(app.workspace)
    monkeypatch.setattr(sys, "argv", ["orchestrator.py", *argv])

    assert main() in (None, 0)

    reloaded = AgentOrchestrator(app.workspace)
    reloaded.load_config_and_state()
    assert reloaded.state["state"] == expected_state
    assert reloaded.state["plan_escalations"] == 0
    assert exhaust_code_revisions(reloaded) is True
    assert reloaded.state["state"] == "DEVELOPING_PLAN"
    assert reloaded.state["plan_escalations"] == 1
