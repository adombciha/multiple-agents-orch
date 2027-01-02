import json
import sys
from unittest.mock import Mock

import pytest

from orchestrator.cli import gui_service
from orchestrator.cli import main as orchestrator_main
from orchestrator.core.state import AgentOrchestrator
from tests.helpers.ai_company import write_ai_company


def saved_state(workspace):
    return json.loads((workspace / ".ai-company" / "state.json").read_text())


def test_gui_worker_records_missing_plan_as_owner_pause(tmp_path, monkeypatch):
    write_ai_company(tmp_path, state_overrides={"state": "IMPLEMENTING"})
    service = gui_service.GuiService(tmp_path)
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


def test_step_planning_missing_request_raises_before_worktree_or_model(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    app.setup_worktree = Mock()
    call_manager = Mock(side_effect=AssertionError("model must not be called"))
    monkeypatch.setattr(app.manager, "call_manager", call_manager)

    with pytest.raises(RuntimeError, match=r"(?i)request"):
        app.step()

    app.setup_worktree.assert_not_called()
    call_manager.assert_not_called()
    assert saved_state(app.workspace)["state"] == "PLANNING"


def test_step_planning_research_mode_keeps_skipping_worktree_and_checks_request_first(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    app.state["workflow_mode"] = "research"
    app.state["research_roles"] = ["sales", "ra"]
    app.save_state()
    app.setup_worktree = Mock()
    call_manager = Mock()
    monkeypatch.setattr(app.manager, "call_manager", call_manager)

    app.run_to_end()

    paused = saved_state(app.workspace)
    assert paused["state"] == "WAITING_FOR_OWNER"
    assert paused["resume_state"] == "PLANNING"
    assert paused["human_review_source"] == "Orchestrator"
    assert "request" in paused["human_review_details"].lower()
    app.setup_worktree.assert_not_called()
    call_manager.assert_not_called()

    app.state["state"] = "PLANNING"
    app.save_state()
    app.request_path.write_text("Research market trends", encoding="utf-8")
    requirements = {
        "project_overview": "Market study",
        "functional_requirements": ["Analyze market trends"],
        "technical_specifications": [],
        "scope_boundaries": ["Research only"],
    }
    monkeypatch.setattr(
        app.manager,
        "call_manager",
        Mock(
            side_effect=[
                '{"use_sales": false}',
                json.dumps(requirements),
                '{"tracks": [{"role": "sales", "focus": "market"}]}',
            ]
        ),
    )

    app.step()

    app.setup_worktree.assert_not_called()
    assert saved_state(app.workspace)["state"] == "RESEARCHING"


@pytest.mark.parametrize("present_attr", ["requirements_path", "plan_path"])
def test_implementing_requires_both_requirements_and_plan_before_model_calls(
    initialized_orchestrator, monkeypatch, present_attr
):
    app = initialized_orchestrator
    app.state.update(
        state="IMPLEMENTING",
        tasks=[
            {
                "id": "FIX-1",
                "description": "Repair app.py",
                "status": "pending",
                "target_files": ["app.py"],
                "rd_level": "senior",
                "qa_level": "senior",
            }
        ],
    )
    app.save_state()
    getattr(app, present_attr).write_text("existing artifact", encoding="utf-8")

    allocate = Mock(side_effect=AssertionError("allocate_workers must not be called"))
    call_agent = Mock(side_effect=AssertionError("call_agent must not be called"))
    monkeypatch.setattr(app, "allocate_workers", allocate)
    monkeypatch.setattr(app.developer, "call_agent", call_agent)

    with pytest.raises(RuntimeError, match=r"(?i)(requirements|plan)"):
        app.step()

    allocate.assert_not_called()
    call_agent.assert_not_called()

    app.run_to_end()

    paused = saved_state(app.workspace)
    assert paused["state"] == "WAITING_FOR_OWNER"
    assert paused["resume_state"] == "IMPLEMENTING"
    assert paused["human_review_source"] == "Orchestrator"
    assert "plan" in paused["human_review_details"].lower()
    assert app.human_report_path.exists()
    allocate.assert_not_called()
    call_agent.assert_not_called()


@pytest.mark.parametrize(
    ("stage", "expected_keyword"),
    [
        ("PLANNING", "request"),
        ("IMPLEMENTING", "plan"),
    ],
)
def test_cli_step_and_run_report_missing_stage_inputs_cleanly(
    tmp_path, no_git, monkeypatch, capsys, stage, expected_keyword
):
    write_ai_company(tmp_path, state_overrides={"state": stage})
    monkeypatch.chdir(tmp_path)

    monkeypatch.setattr(sys, "argv", ["orchestrator.py", "step"])
    assert orchestrator_main.main() == 1
    out = capsys.readouterr().out
    assert "Traceback" not in out
    assert expected_keyword in out.lower()
    assert saved_state(tmp_path)["state"] == stage

    monkeypatch.setattr(sys, "argv", ["orchestrator.py", "run"])
    assert (orchestrator_main.main() or 0) == 0
    paused = saved_state(tmp_path)
    assert paused["state"] == "WAITING_FOR_OWNER"
    assert paused["resume_state"] == stage
    assert paused["human_review_source"] == "Orchestrator"
    assert expected_keyword in paused["human_review_details"].lower()
    report = (tmp_path / ".ai-company" / "human_report.md").read_text(encoding="utf-8")
    assert expected_keyword in report.lower()


def test_cli_continue_and_recovery_commands_work_after_missing_input_pause(
    tmp_path, no_git, monkeypatch
):
    write_ai_company(tmp_path, state_overrides={"state": "PLANNING"})
    monkeypatch.chdir(tmp_path)

    monkeypatch.setattr(sys, "argv", ["orchestrator.py", "run"])
    assert (orchestrator_main.main() or 0) == 0
    assert saved_state(tmp_path)["state"] == "WAITING_FOR_OWNER"

    monkeypatch.setattr(sys, "argv", ["orchestrator.py", "continue"])
    assert (orchestrator_main.main() or 0) == 0
    repaused = saved_state(tmp_path)
    assert repaused["state"] == "WAITING_FOR_OWNER"
    assert repaused["resume_state"] == "PLANNING"
    assert "request" in repaused["human_review_details"].lower()

    (tmp_path / ".ai-company" / "request.md").write_text(
        "Restored request", encoding="utf-8"
    )
    requirements = {
        "project_overview": "Restored project",
        "functional_requirements": ["Deliver restored request"],
        "technical_specifications": [],
        "scope_boundaries": ["Only restored scope"],
    }
    monkeypatch.setattr(
        "orchestrator.roles.manager.ManagerAgent.call_manager",
        Mock(side_effect=['{"use_sales": false}', json.dumps(requirements)]),
    )
    monkeypatch.setattr(
        "orchestrator.roles.developer.DeveloperAgent.step_developing_plan",
        lambda self: (
            self.orchestrator.state.update(
                {
                    "state": "WAITING_FOR_OWNER",
                    "human_review_source": "Manager",
                    "resume_state": "DEVELOPING_PLAN",
                    "pass_state": "DEVELOPING_PLAN",
                }
            ),
            self.orchestrator.save_state(),
        ),
    )
    monkeypatch.setattr(sys, "argv", ["orchestrator.py", "continue"])
    assert (orchestrator_main.main() or 0) == 0
    assert (tmp_path / ".ai-company" / "requirements.md").exists()

    monkeypatch.setattr(sys, "argv", ["orchestrator.py", "reset"])
    assert (orchestrator_main.main() or 0) == 0
    assert saved_state(tmp_path)["state"] == "PLANNING"

    monkeypatch.setattr(sys, "argv", ["orchestrator.py", "start", "Build CLI tool"])
    assert (orchestrator_main.main() or 0) == 0
    assert saved_state(tmp_path)["state"] == "PLANNING"
    assert (tmp_path / ".ai-company" / "request.md").read_text(
        encoding="utf-8"
    ) == "Build CLI tool"

    app = AgentOrchestrator(tmp_path)
    app.load_config_and_state()
    app.state["state"] = "IMPLEMENTING"
    app.save_state()

    monkeypatch.setattr(sys, "argv", ["orchestrator.py", "run"])
    assert (orchestrator_main.main() or 0) == 0
    paused_impl = saved_state(tmp_path)
    assert paused_impl["state"] == "WAITING_FOR_OWNER"
    assert paused_impl["resume_state"] == "IMPLEMENTING"

    monkeypatch.setattr(sys, "argv", ["orchestrator.py", "reject"])
    assert (orchestrator_main.main() or 0) == 0
    assert saved_state(tmp_path)["state"] == "PLANNING"
    assert (tmp_path / ".ai-company" / "request.md").read_text(
        encoding="utf-8"
    ) == "Build CLI tool"


def test_gui_continue_worker_records_missing_request_without_stale_worker_error(
    tmp_path, no_git
):
    write_ai_company(tmp_path, state_overrides={"state": "PLANNING"})
    service = gui_service.GuiService(tmp_path)

    service.continue_task()
    worker = service.worker
    if worker:
        worker.join(timeout=5)
        assert not worker.is_alive()

    status = service.status()
    assert status["state"] == "WAITING_FOR_OWNER"
    assert status["worker_status"] == {"phase": "idle", "error": ""}
    assert status["review"]["source"] == "Orchestrator"
    assert "request" in status["review"]["reason"].lower()
    saved = saved_state(tmp_path)
    assert saved["resume_state"] == "PLANNING"
