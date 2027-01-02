from unittest.mock import Mock

from orchestrator.backends.local_resources import LocalResourceBusy
from orchestrator.cli import run_lifecycle
from orchestrator.core.state import AgentOrchestrator
from tests.roles.test_qa_json_contract import configure_routes, result

FALLBACK_VERDICT = {
    "worker": "qa-1",
    "level": "senior",
    "status": "PASSED",
    "backend": "ollama",
    "model": "first:v1",
    "configured_route": "codex/auto",
    "route_index": 1,
    "attempts": 2,
    "fallback": True,
}


def _fallback_round(app, monkeypatch):
    configure_routes(app, monkeypatch, [result()])
    app.config["role_model_routes"]["qa_senior"] = [
        ["codex", "auto"],
        ["ollama", "auto"],
    ]
    monkeypatch.setattr(
        "orchestrator.backends.backends.call_codex",
        Mock(side_effect=RuntimeError("codex crashed")),
    )
    app.step_testing()


def test_preview_names_the_qa_fallback_that_answered(qa_app, monkeypatch):
    app = qa_app
    _fallback_round(app, monkeypatch)
    assert app.state["qa_verdicts"] == [FALLBACK_VERDICT]
    fields = app._preview_state_fields()
    assert fields["qa_verdicts"] == [FALLBACK_VERDICT]
    fields["qa_verdicts"].append({"worker": "x"})
    fields["qa_verdicts"][0]["status"] = "FAILED"
    assert app.state["qa_verdicts"] == [FALLBACK_VERDICT]


def test_qa_verdicts_survive_a_reload(qa_app, monkeypatch):
    app = qa_app
    _fallback_round(app, monkeypatch)
    resumed = AgentOrchestrator(app.workspace)
    resumed.load_config_and_state()
    assert resumed.state["qa_verdicts"] == [FALLBACK_VERDICT]
    assert resumed._preview_state_fields()["qa_verdicts"] == [FALLBACK_VERDICT]


def test_qa_rerun_replaces_the_previous_round(qa_app, monkeypatch):
    app = qa_app
    _fallback_round(app, monkeypatch)
    configure_routes(app, monkeypatch, ["{}"] * 4)
    app.config["role_model_routes"]["qa_senior"] = [["ollama", "auto"]]
    app.step_testing()
    assert app.state["qa_verdicts"] == [
        {"worker": "qa-1", "level": "senior", "status": None}
    ]


def test_qa_verdicts_cleared_when_testing_starts(qa_app, monkeypatch):
    app = qa_app
    app.state["qa_verdicts"] = [{"worker": "old", "status": "PASSED"}]
    monkeypatch.setattr(app, "call_agent", Mock(side_effect=LocalResourceBusy("busy")))
    app.step_testing()
    assert "qa_verdicts" not in app.state


def test_reset_drops_qa_verdicts(qa_app):
    assert "qa_verdicts" in run_lifecycle.RESET_DROPPED_STATE_KEYS
    app = qa_app
    app.state["qa_verdicts"] = [{"worker": "qa-1"}]
    run_lifecycle._reset_run_fields(app)
    assert "qa_verdicts" not in app.state


def test_mocked_qa_call_records_status_without_source(qa_app, monkeypatch):
    app = qa_app
    monkeypatch.setattr(app, "call_agent", Mock(return_value=result()))
    app.step_testing()
    assert app.state["qa_verdicts"] == [
        {"worker": "qa-1", "level": "senior", "status": "PASSED"}
    ]
