"""Failures caught by broad handlers must stay observable (logged, paused, or raised)."""

import subprocess
from unittest.mock import Mock

import pytest

import orchestrator
from orchestrator import AgentOrchestrator
from orchestrator.backends import backends, model_router, ollama_client, vendor_quota
from orchestrator.memory import brain


def test_agy_fallback_logs_the_agy_failure(
    initialized_orchestrator, monkeypatch, capsys
):
    app = initialized_orchestrator
    app.config["ollama_router_enabled"] = False
    app.config["role_model_routes"]["qa"] = [["agy", "agy-m"], ["ollama", "auto"]]
    monkeypatch.setattr(vendor_quota, "backend_available", Mock(return_value=True))
    monkeypatch.setattr(
        ollama_client, "ollama_auto_candidates", Mock(return_value=["gemma4:latest"])
    )
    monkeypatch.setattr(app, "call_agy", Mock(side_effect=RuntimeError("agy exploded")))
    fallback = Mock(return_value="ollama answer")
    monkeypatch.setattr(app, "call_agent_ollama_fallback", fallback)

    assert app.call_agent("qa", "prompt") == "ollama answer"

    out = capsys.readouterr().out
    assert "agy/agy-m failed: agy exploded" in out
    assert "trying next route" in out
    fallback.assert_called_once()


def test_run_loop_pause_keeps_exception_type(initialized_orchestrator, monkeypatch):
    app = initialized_orchestrator
    monkeypatch.setattr(app, "step", Mock(side_effect=KeyError("tasks")))
    pause = Mock()
    monkeypatch.setattr(app, "pause_for_human_review", pause)

    app.run_to_end()

    pause.assert_called_once_with(
        "Orchestrator", "KeyError: 'tasks'", "PLANNING", "PLANNING"
    )


def test_run_loop_pause_names_exceptions_without_message(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    monkeypatch.setattr(app, "step", Mock(side_effect=AssertionError()))
    pause = Mock()
    monkeypatch.setattr(app, "pause_for_human_review", pause)

    app.run_to_end()

    assert pause.call_args.args[1] == "AssertionError"


def test_missing_git_binary_means_no_git(tmp_path, monkeypatch):
    from tests.helpers.ai_company import write_ai_company

    write_ai_company(tmp_path)
    monkeypatch.setattr(
        orchestrator.subprocess, "run", Mock(side_effect=FileNotFoundError("git"))
    )

    assert AgentOrchestrator(tmp_path).has_git is False


def test_git_detection_does_not_hide_programming_errors(tmp_path, monkeypatch):
    from tests.helpers.ai_company import write_ai_company

    write_ai_company(tmp_path)
    monkeypatch.setattr(
        orchestrator.subprocess, "run", Mock(side_effect=TypeError("bad call"))
    )

    with pytest.raises(TypeError, match="bad call"):
        AgentOrchestrator(tmp_path)


@pytest.mark.parametrize(
    "error", [FileNotFoundError("tmux"), subprocess.TimeoutExpired("tmux", 5)]
)
def test_tmux_pane_returns_none_on_process_errors(monkeypatch, error):
    monkeypatch.setattr(backends.subprocess, "run", Mock(side_effect=error))

    assert vendor_quota._tmux_pane("session") is None


def test_tmux_pane_does_not_hide_programming_errors(monkeypatch):
    monkeypatch.setattr(backends.subprocess, "run", Mock(side_effect=TypeError("bad")))

    with pytest.raises(TypeError):
        vendor_quota._tmux_pane("session")


def test_router_failure_logs_the_error_message(
    initialized_orchestrator, monkeypatch, capsys
):
    app = initialized_orchestrator
    tags = Mock(status_code=200)
    tags.json.return_value = {
        "models": [{"name": name} for name in ["d3:4b", "a:1", "b:1"]]
    }
    monkeypatch.setattr(ollama_client.requests, "get", Mock(return_value=tags))
    monkeypatch.setattr(
        ollama_client.requests,
        "post",
        Mock(side_effect=RuntimeError("router exploded")),
    )

    assert (
        model_router.route_ollama_model_with_router(app, "qa", ["a:1", "b:1"]) is None
    )

    assert "RuntimeError: router exploded" in capsys.readouterr().out


@pytest.fixture
def broken_brain_app(initialized_orchestrator):
    app = initialized_orchestrator
    app.config["brain_db"] = "broken-brain"
    (app.workspace / "broken-brain").mkdir()  # sqlite cannot open a directory
    return app


def test_brain_remember_failure_is_logged(broken_brain_app, capsys):
    assert brain.remember(broken_brain_app, "lesson", "some lesson") is None

    assert "Company memory (brain) write failed" in capsys.readouterr().out


def test_brain_recall_failure_is_logged(broken_brain_app, capsys):
    assert brain.recall(broken_brain_app, "anything") == []

    assert "Company memory (brain) recall failed" in capsys.readouterr().out


def test_brain_prune_failure_is_logged(broken_brain_app, capsys):
    assert brain.prune(broken_brain_app, keep_last=1) == 0

    assert "Company memory (brain) prune failed" in capsys.readouterr().out


def test_brain_recall_empty_query_does_not_warn(broken_brain_app, capsys):
    assert brain.recall(broken_brain_app, "   ") == []

    assert "brain" not in capsys.readouterr().out
