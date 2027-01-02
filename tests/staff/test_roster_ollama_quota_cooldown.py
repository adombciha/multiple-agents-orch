import json
import sys
import time
from unittest.mock import Mock

import pytest

from orchestrator import AgentOrchestrator
from orchestrator.backends import vendor_quota
from orchestrator.cli import main as orchestrator_main
from orchestrator.staff import roster


def test_roster_snapshot_treats_expired_ollama_quota_cooldown_as_available(
    initialized_orchestrator,
):
    app = initialized_orchestrator
    app.state["quota_exhausted_backends"] = {"ollama": time.time() - 60}

    data = roster.snapshot(app)

    assert data["available_roles"]["developer_junior"]["status"] == "available"
    assert "ollama" not in data["unavailable_backends"]
    assert "ollama" not in app.state["quota_exhausted_backends"]


def test_roster_snapshot_keeps_ollama_staff_offline_during_quota_cooldown(
    initialized_orchestrator,
):
    app = initialized_orchestrator
    app.state["quota_exhausted_backends"] = {"ollama": time.time() + 300}

    data = roster.snapshot(app)

    assert data["available_roles"]["developer_junior"]["status"] == "offline"
    assert "ollama" in data["unavailable_backends"]


def test_developing_plan_keeps_junior_task_on_ollama_after_quota_cooldown_expired(
    initialized_orchestrator, monkeypatch
):
    initialized_orchestrator.requirements_path.write_text(
        "requirements", encoding="utf-8"
    )
    initialized_orchestrator.state["quota_exhausted_backends"] = {
        "ollama": time.time() - 60
    }
    monkeypatch.setattr(
        initialized_orchestrator,
        "call_manager",
        Mock(
            return_value=json.dumps(
                {
                    "tasks": [
                        {
                            "id": "T-1",
                            "description": "implement",
                            "target_files": ["app.py"],
                            "rd_level": "junior",
                            "qa_level": "junior",
                        }
                    ],
                    "staffing": {
                        "rd": {"junior": 1, "middle": 1},
                        "qa": {"junior": 1},
                    },
                    "specialists": [],
                }
            )
        ),
    )

    (initialized_orchestrator.workspace / "app.py").touch()
    initialized_orchestrator.step_developing_plan()

    assert initialized_orchestrator.state["tasks"][0]["rd_level"] == "junior"


def test_roster_cli_during_a_run_reports_expired_ollama_cooldown_without_crashing(
    initialized_orchestrator, monkeypatch, capsys
):
    """`roster` is read-only and unlocked: while a run holds the lock it must still
    answer, and leave state.json to the run that owns it."""
    app = initialized_orchestrator
    app.state["quota_exhausted_backends"] = {"ollama": time.time() - 60}
    app.save_state()
    monkeypatch.chdir(app.workspace)
    monkeypatch.setattr(sys, "argv", ["orchestrator.py", "roster"])

    with app.execution_lock():
        assert not orchestrator_main.main()

    junior = next(
        line
        for line in capsys.readouterr().out.splitlines()
        if "developer_junior" in line
    )
    assert "available" in junior
    assert "ollama" in app.read_state_snapshot()["quota_exhausted_backends"]


@pytest.mark.parametrize("backend", ["ollama", "codex"])
def test_backend_available_skips_saving_when_another_orchestrator_holds_the_lock(
    initialized_orchestrator, backend
):
    app = initialized_orchestrator
    app.state["quota_exhausted_backends"] = {backend: time.time() - 60}
    app.save_state()
    reader = AgentOrchestrator(app.workspace)
    reader.load_config_and_state()

    with app.execution_lock():
        assert vendor_quota.backend_available(reader, backend)

    assert backend not in reader.state["quota_exhausted_backends"]
    assert backend in app.read_state_snapshot()["quota_exhausted_backends"]
