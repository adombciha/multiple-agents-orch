import json
from unittest.mock import Mock

import pytest

from conftest import write_ai_company
from orchestrator import gui
from orchestrator.core.state import AgentOrchestrator


def saved_state(workspace):
    return json.loads((workspace / ".ai-company" / "state.json").read_text())


def test_gui_worker_records_missing_plan_as_owner_pause(tmp_path, monkeypatch):
    write_ai_company(tmp_path, state_overrides={"state": "IMPLEMENTING"})
    service = gui.GuiService(tmp_path)
    monkeypatch.setattr("os.fsync", Mock())
    monkeypatch.setattr(
        "orchestrator.core.state.subprocess.run",
        Mock(return_value=Mock(returncode=1, stdout="", stderr="")),
    )

    service._run_to_decision()

    state = saved_state(tmp_path)
    assert state["state"] == "WAITING_FOR_OWNER"
    assert state["resume_state"] == "IMPLEMENTING"
    assert state["human_review_source"] == "Orchestrator"
    assert "plan" in state["human_review_details"].lower()
    assert service.status()["worker_status"]["phase"] == "idle"


def test_run_to_end_pauses_with_cause_when_request_is_missing(initialized_orchestrator):
    app = initialized_orchestrator
    app.setup_worktree = Mock()

    app.run_to_end()

    state = saved_state(app.workspace)
    assert state["state"] == "WAITING_FOR_OWNER"
    assert state["resume_state"] == "PLANNING"
    assert "request" in state["human_review_details"]
    app.setup_worktree.assert_not_called()


def test_step_raises_runtime_error_when_plan_is_missing(tmp_path, no_git):
    write_ai_company(tmp_path, state_overrides={"state": "IMPLEMENTING"})
    app = AgentOrchestrator(tmp_path)
    app.load_config_and_state()

    with pytest.raises(RuntimeError, match="(?i)plan"):
        app.step()
