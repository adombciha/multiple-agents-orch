import sys
from unittest.mock import Mock

import pytest

from orchestrator.core.state import AgentOrchestrator
from orchestrator.main import clear_run_state, main


@pytest.mark.parametrize("content", ["pause\n", "cancel-model\n"])
def test_clear_run_state_removes_pending_owner_pause_request(
    initialized_orchestrator, monkeypatch, content
):
    app = initialized_orchestrator
    app.pause_request_path.write_text(content)
    monkeypatch.setattr(app, "cleanup_worktree", Mock(return_value=True))

    clear_run_state(app, "PLANNING")

    assert not app.pause_request_path.exists()
    assert app.state["state"] == "PLANNING"


def test_clear_run_state_keeps_pause_request_when_worktree_cleanup_fails(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    app.pause_request_path.write_text("pause\n")
    monkeypatch.setattr(app, "cleanup_worktree", Mock(return_value=False))

    with pytest.raises(RuntimeError, match="cleanup failed"):
        clear_run_state(app, "PLANNING")

    assert app.pause_request_path.exists()


def test_cli_reject_run_after_honored_pause_replans_instead_of_pausing_again(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    app.state["state"] = "PLANNING"
    app.save_state()
    app.pause_request_path.write_text("pause\n")
    monkeypatch.setattr(app, "step", Mock())
    app.run_to_end()
    assert app.state["state"] == "WAITING_FOR_OWNER"
    assert app.pause_request_path.exists()

    steps = []

    def fake_step(self):
        steps.append(self.state["state"])
        self.state["state"] = "FAILED"
        self.save_state()

    monkeypatch.setattr(AgentOrchestrator, "step", fake_step)
    monkeypatch.setattr(AgentOrchestrator, "cleanup_worktree", Mock(return_value=True))
    monkeypatch.chdir(app.workspace)
    monkeypatch.setattr(sys, "argv", ["orchestrator.py", "reject", "--run"])

    main()

    assert steps == ["PLANNING"]
    assert not app.pause_request_path.exists()
