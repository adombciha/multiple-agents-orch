import json
import sys
from unittest.mock import Mock

import pytest

from orchestrator.core.state import AgentOrchestrator
from orchestrator.main import clear_run_state, main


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

    clear_run_state(app, "PLANNING", discard_worktree=True)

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
