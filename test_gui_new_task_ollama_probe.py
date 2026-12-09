import json
from unittest.mock import Mock

from conftest import write_ai_company
from orchestrator import gui
from orchestrator import main as cli
from orchestrator.core import ollama_endpoint, roster
from orchestrator.main import AgentOrchestrator


def _gui_new_task(app, task="task"):
    service = gui.GuiService(app.workspace)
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

    monkeypatch.setattr(cli, "configure_ollama", fake_configure)
    monkeypatch.setattr(gui, "configure_ollama", fake_configure, raising=False)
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
