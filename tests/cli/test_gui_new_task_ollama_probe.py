import json
from unittest.mock import Mock

import pytest

from orchestrator.backends import ollama_endpoint
from orchestrator.cli import gui_service, run_lifecycle
from orchestrator.cli import main as cli
from orchestrator.cli.main import AgentOrchestrator
from orchestrator.staff import roster
from tests.helpers.ai_company import write_ai_company


def _gui_new_task(app, task="task"):
    service = gui_service.GuiService(app.workspace)
    service.orchestrator = app
    service._start_worker = lambda prepare: prepare() or True
    service.status = Mock(return_value={})
    service._new_task(task)


def _junior_status(app):
    return roster.snapshot(app)["available_roles"]["developer_junior"]["status"]


def test_gui_new_task_records_unreachable_ollama(initialized_orchestrator, monkeypatch):
    app = initialized_orchestrator
    monkeypatch.setattr(ollama_endpoint, "get_windows_host_ip", lambda: None)

    _gui_new_task(app)

    assert app.state["ollama_reachable"] is False
    saved = json.loads(app.state_path.read_text(encoding="utf-8"))
    assert saved["ollama_reachable"] is False
    assert _junior_status(app) == "offline"


def test_gui_new_task_records_reachable_ollama(initialized_orchestrator, monkeypatch):
    app = initialized_orchestrator
    monkeypatch.setattr(ollama_endpoint, "available", lambda _url: True)

    _gui_new_task(app)

    assert app.state["ollama_reachable"] is True
    assert _junior_status(app) == "available"


def test_cli_and_gui_start_build_the_same_initial_state(
    initialized_orchestrator, tmp_path, monkeypatch
):
    def fake_configure(app):
        app.state["ollama_reachable"] = False

    from orchestrator.cli import run_lifecycle

    monkeypatch.setattr(run_lifecycle, "configure_ollama", fake_configure)
    monkeypatch.setattr(gui_service, "configure_ollama", fake_configure, raising=False)
    cli_app = initialized_orchestrator
    gui_workspace = tmp_path / "gui-workspace"
    gui_workspace.mkdir()
    write_ai_company(gui_workspace)
    gui_app = AgentOrchestrator(gui_workspace)
    gui_app.load_config_and_state()

    cli._cmd_start(cli_app, cli._build_parser().parse_args(["start", "task"]))
    _gui_new_task(gui_app)

    states = [dict(cli_app.state), dict(gui_app.state)]
    for state in states:
        assert state.pop("run_id")
    assert states[0] == states[1]
    assert states[0]["ollama_reachable"] is False
    assert states[0]["qa_failed_model_routes"] == []
    assert states[0]["visual_image_paths"] == []


@pytest.mark.parametrize("reachable", [True, False])
def test_gui_new_task_probes_fixed_ollama_url(tmp_path, no_git, monkeypatch, reachable):
    fixed_url = "http://10.0.0.5:11434"
    write_ai_company(tmp_path, config_overrides={"ollama_url": fixed_url})
    app = AgentOrchestrator(tmp_path)
    app.load_config_and_state()
    probed = []

    def fake_available(url):
        probed.append(url)
        return reachable

    gateway = Mock(
        side_effect=AssertionError("gateway should not be queried for fixed URL")
    )
    monkeypatch.setattr(ollama_endpoint, "available", fake_available)
    monkeypatch.setattr(ollama_endpoint, "get_windows_host_ip", gateway)

    _gui_new_task(app)

    assert probed == [fixed_url]
    gateway.assert_not_called()
    assert app.state["ollama_reachable"] is reachable
    expected_status = "available" if reachable else "offline"
    assert _junior_status(app) == expected_status


def test_gui_new_task_auto_probes_windows_host_and_keeps_auto_config(
    tmp_path, no_git, monkeypatch
):
    write_ai_company(tmp_path, config_overrides={"ollama_url": "auto"})
    app = AgentOrchestrator(tmp_path)
    app.load_config_and_state()
    probed = []

    def fake_available(url):
        probed.append(url)
        return url == "http://192.0.2.10:11434"

    monkeypatch.setattr(ollama_endpoint, "available", fake_available)
    monkeypatch.setattr(ollama_endpoint, "get_windows_host_ip", lambda: "192.0.2.10")

    _gui_new_task(app)

    assert probed == ["http://localhost:11434", "http://192.0.2.10:11434"]
    assert app.state["ollama_reachable"] is True
    assert app._resolved_ollama_url == "http://192.0.2.10:11434"
    assert app.config["ollama_url"] == "auto"
    saved_config = json.loads(app.config_path.read_text(encoding="utf-8"))
    assert saved_config["ollama_url"] == "auto"


def test_gui_new_task_reprobes_ollama_across_runs_in_same_service(
    tmp_path, no_git, monkeypatch
):
    write_ai_company(tmp_path, config_overrides={"ollama_url": "auto"})
    service = gui_service.GuiService(tmp_path)
    service._start_worker = lambda prepare: prepare() or True
    service.status = Mock(return_value={})

    ollama_up = True
    monkeypatch.setattr(ollama_endpoint, "available", lambda _url: ollama_up)
    monkeypatch.setattr(ollama_endpoint, "get_windows_host_ip", lambda: None)

    service._new_task("first task")
    assert service.orchestrator.state["ollama_reachable"] is True
    assert _junior_status(service.orchestrator) == "available"

    service.orchestrator.state["state"] = "COMPLETED"
    service.orchestrator.state["delivery"] = {"delivered": True}
    service.orchestrator.save_state()
    ollama_up = False

    service._new_task("second task")

    assert service.orchestrator.state["ollama_reachable"] is False
    saved = json.loads(service.orchestrator.state_path.read_text(encoding="utf-8"))
    assert saved["ollama_reachable"] is False
    assert _junior_status(service.orchestrator) == "offline"


def test_gui_new_task_worker_surfaces_unexpected_probe_error(
    tmp_path, no_git, monkeypatch
):
    write_ai_company(tmp_path)
    service = gui_service.GuiService(tmp_path)
    run_to_end = Mock()
    service.orchestrator.run_to_end = run_to_end
    monkeypatch.setattr(
        gui_service, "configure_ollama", Mock(side_effect=RuntimeError("probe boom"))
    )

    service._new_task("task")
    worker = service.worker
    if worker:
        worker.join(timeout=5)
        assert not worker.is_alive()

    assert service.worker_status["phase"] == "failed"
    assert "probe boom" in service.worker_status["error"]
    persisted = json.loads(
        (service.orchestrator.ai_dir / "gui_worker.json").read_text(encoding="utf-8")
    )
    assert persisted["phase"] == "failed"
    assert "probe boom" in persisted["error"]
    run_to_end.assert_not_called()
    assert not service.orchestrator.request_path.exists()


def test_gui_new_task_worker_runs_probe_before_run_to_end(
    tmp_path, no_git, monkeypatch
):
    write_ai_company(tmp_path)
    service = gui_service.GuiService(tmp_path)
    observed = {}

    def fake_run_to_end():
        observed["ollama_reachable"] = service.orchestrator.state.get(
            "ollama_reachable"
        )
        observed["junior_status"] = _junior_status(service.orchestrator)
        service.orchestrator.state["state"] = "COMPLETED"
        service.orchestrator.state["delivery"] = {"delivered": True}
        service.orchestrator.save_state()

    service.orchestrator.run_to_end = fake_run_to_end
    monkeypatch.setattr(ollama_endpoint, "get_windows_host_ip", lambda: None)

    service._new_task("task")
    worker = service.worker
    if worker:
        worker.join(timeout=5)
        assert not worker.is_alive()

    assert service.worker_status["phase"] == "idle"
    assert observed == {"ollama_reachable": False, "junior_status": "offline"}


def test_new_run_state_returns_fresh_independent_dicts_and_supports_research_and_images():
    first = run_lifecycle.new_run_state(
        image_paths=("/tmp/a.png",), research=True, ollama_reachable=False
    )
    second = run_lifecycle.new_run_state()

    assert first["visual_image_paths"] == ["/tmp/a.png"]
    assert isinstance(first["visual_image_paths"], list)
    assert first["workflow_mode"] == "research"
    assert first["research_roles"] == ["sales", "ra"]
    assert first["ollama_reachable"] is False

    assert second["visual_image_paths"] == []
    assert second["workflow_mode"] == "delivery"
    assert second["research_roles"] == []
    assert second["ollama_reachable"] is True
    assert first["run_id"] != second["run_id"]

    first["tasks"].append({"id": "T-1"})
    first["model_tier_indices"]["developer"] = 2
    first["failed_model_routes"].append("ollama/qwen3:8b")
    first["qa_failed_model_routes"].append("ollama/qwen3:8b")
    assert second["tasks"] == []
    assert second["model_tier_indices"]["developer"] == 0
    assert second["failed_model_routes"] == []
    assert second["qa_failed_model_routes"] == []
