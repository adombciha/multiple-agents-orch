import json
from unittest.mock import Mock

from orchestrator.staff import roster


def test_roster_snapshot_omits_levels_with_zero_staffing_limit(
    initialized_orchestrator,
):
    initialized_orchestrator.config["staffing_limits"]["rd"]["senior"] = 0

    data = roster.snapshot(initialized_orchestrator)

    available_roles = data["available_roles"]
    assert "developer_senior" not in available_roles
    assert "developer_middle" in available_roles
    assert "developer_junior" in available_roles
    assert "qa_senior" in available_roles


def test_roster_snapshot_omits_levels_with_missing_or_invalid_staffing_limit(
    initialized_orchestrator,
):
    initialized_orchestrator.config["staffing_limits"]["qa"] = {
        "senior": "x",
        "middle": 2,
    }

    data = roster.snapshot(initialized_orchestrator)

    available_roles = data["available_roles"]
    assert "qa_senior" not in available_roles
    assert "qa_junior" not in available_roles
    assert "qa_middle" in available_roles


def test_developing_plan_moves_task_off_level_with_zero_staffing_limit(
    initialized_orchestrator, monkeypatch
):
    initialized_orchestrator.config["staffing_limits"]["rd"]["senior"] = 0
    initialized_orchestrator.requirements_path.write_text(
        "requirements", encoding="utf-8"
    )
    (initialized_orchestrator.workspace / "app.py").touch()
    call_manager = Mock(
        return_value=json.dumps(
            {
                "tasks": [
                    {
                        "id": "T-1",
                        "description": "implement",
                        "target_files": ["app.py"],
                        "rd_level": "senior",
                        "qa_level": "junior",
                    }
                ],
                "staffing": {
                    "rd": {"senior": 1, "middle": 1},
                    "qa": {"junior": 1},
                },
                "specialists": [],
            }
        )
    )
    monkeypatch.setattr(initialized_orchestrator, "call_manager", call_manager)

    initialized_orchestrator.step_developing_plan()

    assert initialized_orchestrator.state["state"] == "REVIEWING_PLAN"
    assert initialized_orchestrator.state["tasks"][0]["rd_level"] == "middle"
    assert (
        initialized_orchestrator.state["worker_assignments"]["rd"]["T-1"]
        == "rd-middle-1"
    )
    prompt = call_manager.call_args.args[0]
    workload_section = prompt.split("Workload:\n", 1)[1]
    assert "developer_senior" not in workload_section
    assert "developer_middle" in workload_section
