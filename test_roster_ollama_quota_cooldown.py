import json
import time
from unittest.mock import Mock

from orchestrator.core import roster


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
