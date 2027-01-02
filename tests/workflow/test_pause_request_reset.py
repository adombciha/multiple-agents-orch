import json
import sys
from unittest.mock import Mock

import pytest

from orchestrator.cli import gui_service
from orchestrator.cli.main import main
from orchestrator.cli.run_lifecycle import clear_run_state
from orchestrator.core.state import AgentOrchestrator
from tests.helpers.ai_company import write_ai_company
from tests.workflow.test_workflow_e2e import git


@pytest.mark.parametrize("content", ["pause\n", "cancel-model\n"])
def test_clear_run_state_removes_pending_owner_pause_request(
    initialized_orchestrator, monkeypatch, content
):
    app = initialized_orchestrator
    app.pause_request_path.write_text(content)
    monkeypatch.setattr(app, "cleanup_worktree", Mock(return_value=True))

    clear_run_state(app, "PLANNING", reason="reset")

    assert not app.pause_request_path.exists()
    assert app.state["state"] == "PLANNING"


def test_clear_run_state_keeps_pause_request_when_worktree_cleanup_fails(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    app.pause_request_path.write_text("pause\n")
    monkeypatch.setattr(app, "cleanup_worktree", Mock(return_value=False))

    with pytest.raises(RuntimeError, match="cleanup failed"):
        clear_run_state(app, "PLANNING", reason="reset")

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


@pytest.mark.parametrize("has_pause_file", [False, True])
def test_clear_run_state_succeeds_without_pause_file_and_under_execution_lock(
    initialized_orchestrator, monkeypatch, has_pause_file
):
    app = initialized_orchestrator
    if has_pause_file:
        app.pause_request_path.write_text("pause\n", encoding="utf-8")
    else:
        assert not app.pause_request_path.exists()
    monkeypatch.setattr(app, "cleanup_worktree", Mock(return_value=True))

    with app.execution_lock():
        clear_run_state(app, "PLANNING", reason="reset")

    assert not app.pause_request_path.exists()
    assert app.state["state"] == "PLANNING"


def test_cli_pause_then_reject_and_separate_run_replans_without_pausing(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    app.request_path.write_text("Implement feature X", encoding="utf-8")
    app.state["state"] = "PLANNING"
    app.save_state()

    monkeypatch.chdir(app.workspace)
    monkeypatch.setattr(sys, "argv", ["orchestrator.py", "pause"])
    assert main() in (None, 0)
    assert app.pause_request_path.exists()
    assert (
        json.loads(app.pause_request_path.read_text(encoding="utf-8"))["source"]
        == "cli"
    )

    monkeypatch.setattr(app, "step", Mock())
    app.run_to_end()
    assert app.state["state"] == "WAITING_FOR_OWNER"
    assert app.pause_request_path.exists()

    monkeypatch.setattr(AgentOrchestrator, "cleanup_worktree", Mock(return_value=True))
    monkeypatch.setattr(sys, "argv", ["orchestrator.py", "reject"])
    assert main() in (None, 0)

    assert not app.pause_request_path.exists()
    assert app.request_path.read_text(encoding="utf-8") == "Implement feature X"
    assert app.read_state_snapshot()["state"] == "PLANNING"

    steps = []

    def fake_step(self):
        steps.append(self.state["state"])
        self.state["state"] = "FAILED"
        self.save_state()

    monkeypatch.setattr(AgentOrchestrator, "step", fake_step)
    monkeypatch.setattr(sys, "argv", ["orchestrator.py", "run"])
    assert main() in (None, 0)

    assert steps == ["PLANNING"]
    assert not app.pause_request_path.exists()


@pytest.mark.parametrize(
    ("argv", "expected_state"),
    [
        (["orchestrator.py", "reset"], "PLANNING"),
        (["orchestrator.py", "reset", "--state", "IMPLEMENTING"], "IMPLEMENTING"),
    ],
)
def test_cli_reset_clears_pending_pause_request_and_prompt(
    initialized_orchestrator, monkeypatch, argv, expected_state
):
    app = initialized_orchestrator
    app.request_path.write_text("Old task", encoding="utf-8")
    app.state["state"] = "IMPLEMENTING"
    app.save_state()

    monkeypatch.chdir(app.workspace)
    monkeypatch.setattr(sys, "argv", ["orchestrator.py", "pause"])
    main()

    monkeypatch.setattr(app, "step", Mock())
    app.run_to_end()
    assert app.state["state"] == "WAITING_FOR_OWNER"
    assert app.pause_request_path.exists()

    monkeypatch.setattr(AgentOrchestrator, "cleanup_worktree", Mock(return_value=True))
    monkeypatch.setattr(sys, "argv", argv)
    assert main() in (None, 0)

    assert not app.pause_request_path.exists()
    assert not app.request_path.exists()
    assert app.read_state_snapshot()["state"] == expected_state


def test_cli_reset_preserves_pause_request_and_prompt_when_cleanup_fails(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    app.request_path.write_text("Old task", encoding="utf-8")
    app.state["state"] = "PLANNING"
    app.save_state()
    app.pause_request_path.write_text("pause\n", encoding="utf-8")
    monkeypatch.setattr(app, "step", Mock())
    app.run_to_end()
    assert app.state["state"] == "WAITING_FOR_OWNER"

    monkeypatch.setattr(AgentOrchestrator, "cleanup_worktree", Mock(return_value=False))
    monkeypatch.chdir(app.workspace)
    monkeypatch.setattr(sys, "argv", ["orchestrator.py", "reset"])

    assert main() == 1
    assert app.pause_request_path.exists()
    assert app.request_path.read_text(encoding="utf-8") == "Old task"
    assert app.read_state_snapshot()["state"] == "WAITING_FOR_OWNER"


def test_gui_reset_and_reject_clear_pending_pause_request(
    tmp_path, no_git, monkeypatch
):
    write_ai_company(tmp_path)
    service = gui_service.GuiService(tmp_path)
    app = service.orchestrator
    app.load_config_and_state()
    app.request_path.write_text("Task prompt", encoding="utf-8")
    app.state["state"] = "PLANNING"
    app.save_state()
    app.request_pause()
    monkeypatch.setattr(app, "step", Mock())
    app.run_to_end()
    assert app.state["state"] == "WAITING_FOR_OWNER"
    assert app.pause_request_path.exists()

    monkeypatch.setattr(app, "cleanup_worktree", Mock(return_value=False))
    with pytest.raises(RuntimeError, match="cleanup failed"):
        service.reset()
    assert app.pause_request_path.exists()
    assert app.request_path.exists()
    assert app.read_state_snapshot()["state"] == "WAITING_FOR_OWNER"

    monkeypatch.setattr(app, "cleanup_worktree", Mock(return_value=True))
    service.review("reject")
    assert app.read_state_snapshot()["state"] == "FAILED"

    reject_status = service.reset(keep_request=True)
    assert reject_status["state"] == "PLANNING"
    assert reject_status["pause_requested"] is False
    assert not app.pause_request_path.exists()
    assert app.request_path.read_text(encoding="utf-8") == "Task prompt"

    steps = []

    def fake_step():
        steps.append(app.state["state"])
        app.state["state"] = "FAILED"
        app.save_state()

    monkeypatch.setattr(app, "step", fake_step)
    app.run_to_end()
    assert steps == ["PLANNING"]

    app.request_pause()
    assert app.pause_request_path.exists()
    reset_status = service.reset()
    assert reset_status["state"] == "PLANNING"
    assert reset_status["pause_requested"] is False
    assert reset_status["can_submit"] is True
    assert not app.pause_request_path.exists()
    assert not app.request_path.exists()


def test_real_worktree_reset_clears_or_preserves_pause_request(tmp_path, monkeypatch):
    monkeypatch.setattr(AgentOrchestrator, "get_windows_host_ip", lambda self: None)
    git(tmp_path, "init", "-b", "master")
    git(tmp_path, "config", "user.name", "Offline Test")
    git(tmp_path, "config", "user.email", "offline@example.com")
    (tmp_path / ".gitignore").write_text(".ai-company*\n", encoding="utf-8")
    (tmp_path / "app.py").write_text("base\n", encoding="utf-8")
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-m", "baseline")

    app = AgentOrchestrator(tmp_path)
    app.init_project()
    app.state.update(state="WAITING_FOR_OWNER", human_review_source="Owner")
    app.request_path.write_text("Task prompt", encoding="utf-8")
    app.save_state()
    app.setup_worktree()
    worktree = app.ai_dir / "worktree"
    (worktree / "draft.txt").write_text("uncommitted\n", encoding="utf-8")
    app.request_pause()

    real_run = app.run_command

    def fail_remove(cmd, **kwargs):
        if cmd[:3] == ["git", "worktree", "remove"]:
            return 1, "remove denied"
        return real_run(cmd, **kwargs)

    monkeypatch.setattr(app, "run_command", fail_remove)
    with pytest.raises(RuntimeError, match="cleanup failed"):
        clear_run_state(app, "PLANNING", discard_worktree=True, reason="reset")
    assert app.pause_request_path.exists()
    assert worktree.exists()

    monkeypatch.setattr(app, "run_command", real_run)
    clear_run_state(app, "PLANNING", discard_worktree=True, reason="reset")
    assert not app.pause_request_path.exists()
    assert not worktree.exists()
    assert app.state["state"] == "PLANNING"
    assert list((tmp_path / ".ai-company-archive").glob("reset-*"))
