import json
import sys
import time
from unittest.mock import Mock

import pytest

from orchestrator.backends import backends, vendor_quota
from orchestrator.cli import main as orchestrator_main
from orchestrator.staff import roster


def _call_manager_plan_json():
    return json.dumps(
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


@pytest.mark.parametrize("legacy_value", [True, False, "invalid"])
def test_roster_snapshot_clears_legacy_non_numeric_ollama_cooldown_and_routes(
    initialized_orchestrator, legacy_value
):
    app = initialized_orchestrator
    app.state["quota_exhausted_backends"] = {"ollama": legacy_value}
    app.state["failed_model_routes"] = ["ollama/gemma4:latest", "codex/auto"]
    app.state["task_failed_model_routes"] = {
        "T-1": ["ollama/qwen3.8:latest", "agy/auto"]
    }
    app.save_state()

    data = roster.snapshot(app)

    for role in ("developer_junior", "qa_senior", "qa_middle", "qa_junior"):
        assert data["available_roles"][role]["status"] == "available"
    assert "ollama" not in data["unavailable_backends"]
    assert "ollama" not in app.state["quota_exhausted_backends"]
    assert app.state["failed_model_routes"] == ["codex/auto"]
    assert app.state["task_failed_model_routes"]["T-1"] == ["agy/auto"]

    app.load_config_and_state()
    assert "ollama" not in app.state["quota_exhausted_backends"]


def test_roster_snapshot_unreachable_ollama_short_circuits_quota_state(
    initialized_orchestrator,
):
    app = initialized_orchestrator
    expired_ollama = time.time() - 60
    app.state["ollama_reachable"] = False
    app.state["quota_exhausted_backends"] = {
        "ollama": expired_ollama,
        "codex": time.time() - 60,
    }
    app.state["failed_model_routes"] = ["ollama/gemma4:latest", "codex/auto"]

    data = roster.snapshot(app)

    for role in ("developer_junior", "qa_senior", "qa_middle", "qa_junior"):
        assert data["available_roles"][role]["status"] == "offline"
    assert data["available_roles"]["developer_senior"]["status"] == "available"
    assert data["available_roles"]["developer_middle"]["status"] == "available"
    assert data["unavailable_backends"] == ["ollama"]
    assert app.state["quota_exhausted_backends"] == {"ollama": expired_ollama}
    assert app.state["failed_model_routes"] == ["ollama/gemma4:latest"]


def test_roster_snapshot_ollama_cooldown_lifecycle_across_all_staff_roles(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    now = Mock(return_value=1000)
    monkeypatch.setattr(backends.time, "time", now)
    vendor_quota.mark_backend_quota_exhausted(app, "ollama")

    now.return_value = 1299
    during = roster.snapshot(app)

    for role in ("developer_junior", "qa_senior", "qa_middle", "qa_junior"):
        assert during["available_roles"][role]["status"] == "offline"
    assert during["available_roles"]["developer_senior"]["status"] == "available"
    assert during["available_roles"]["developer_middle"]["status"] == "available"
    assert during["unavailable_backends"] == ["ollama"]
    assert "ollama" in app.state["quota_exhausted_backends"]

    now.return_value = 1301
    after = roster.snapshot(app)

    for role in ("developer_junior", "qa_senior", "qa_middle", "qa_junior"):
        assert after["available_roles"][role]["status"] == "available"
    assert after["unavailable_backends"] == []
    assert "ollama" not in app.state["quota_exhausted_backends"]


def test_developing_plan_moves_junior_task_during_active_ollama_cooldown(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    app.requirements_path.write_text("requirements", encoding="utf-8")
    (app.workspace / "app.py").touch()
    app.state["quota_exhausted_backends"] = {"ollama": time.time() + 300}
    call_manager = Mock(return_value=_call_manager_plan_json())
    monkeypatch.setattr(app, "call_manager", call_manager)

    app.step_developing_plan()

    assert app.state["tasks"][0]["rd_level"] == "middle"
    prompt = call_manager.call_args.args[0]
    workload = json.loads(prompt.split("Workload:\n", 1)[1].split("\n\n", 1)[0])
    assert (
        workload["roster"]["available_roles"]["developer_junior"]["status"] == "offline"
    )
    assert "ollama" in workload["roster"]["unavailable_backends"]


def test_developing_plan_reports_ollama_available_in_workload_after_cooldown_expired(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    app.requirements_path.write_text("requirements", encoding="utf-8")
    (app.workspace / "app.py").touch()
    app.state["quota_exhausted_backends"] = {"ollama": time.time() - 60}
    call_manager = Mock(return_value=_call_manager_plan_json())
    monkeypatch.setattr(app, "call_manager", call_manager)

    app.step_developing_plan()

    prompt = call_manager.call_args.args[0]
    workload = json.loads(prompt.split("Workload:\n", 1)[1].split("\n\n", 1)[0])
    assert (
        workload["roster"]["available_roles"]["developer_junior"]["status"]
        == "available"
    )
    assert "ollama" not in workload["roster"]["unavailable_backends"]


def test_cli_roster_reports_ollama_status_and_persists_expired_cooldown_clear(
    initialized_orchestrator, monkeypatch, capsys
):
    app = initialized_orchestrator
    monkeypatch.chdir(app.workspace)
    monkeypatch.setattr(sys, "argv", ["orchestrator.py", "roster"])

    app.state["quota_exhausted_backends"] = {"ollama": time.time() + 300}
    app.save_state()
    assert not orchestrator_main.main()
    during_out = capsys.readouterr().out
    assert "developer_junior (staff, backend=ollama):" in during_out
    assert "offline" in during_out
    assert "Unavailable backends: ollama" in during_out
    app.load_config_and_state()
    assert "ollama" in app.state["quota_exhausted_backends"]

    app.state["quota_exhausted_backends"] = {"ollama": time.time() - 60}
    app.save_state()
    assert not orchestrator_main.main()
    after_out = capsys.readouterr().out
    junior_line = next(
        line for line in after_out.splitlines() if "developer_junior" in line
    )
    assert "available" in junior_line
    assert "offline" not in junior_line
    assert "Unavailable backends:" not in after_out
    app.load_config_and_state()
    assert "ollama" not in app.state["quota_exhausted_backends"]
