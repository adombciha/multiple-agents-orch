"""Attempt numbers and outcomes in brain.db (role memory step 2)."""

import argparse
import json
import sqlite3
from contextlib import closing
from unittest.mock import Mock

import pytest

from orchestrator.cli import gui_service
from orchestrator.cli.main import _cmd_reject, _cmd_reset
from orchestrator.cli.run_lifecycle import (
    archive_previous_run,
    clear_run_state,
    new_run_state,
)
from orchestrator.memory import role_memory


@pytest.fixture
def app(initialized_orchestrator, monkeypatch):
    monkeypatch.setattr(
        initialized_orchestrator, "cleanup_worktree", Mock(return_value=True)
    )
    return initialized_orchestrator


def seed(app, state, **extra):
    app.state.update(run_id="run-1", state=state, **extra)
    app.save_state()


def attempts(app):
    path = app.workspace / "brain.db"
    if not path.exists():
        return []
    with closing(sqlite3.connect(path)) as conn:
        return conn.execute("SELECT run_id, attempt, outcome FROM attempts").fetchall()


def saved(app):
    return json.loads(app.state_path.read_text(encoding="utf-8"))


def test_cli_reject_records_rejected_and_bumps_attempt(app):
    seed(app, "WAITING_FOR_OWNER", run_attempt=1)
    _cmd_reject(app, argparse.Namespace(run=False))
    assert attempts(app) == [("run-1", 1, "rejected")]
    assert saved(app)["run_attempt"] == 2
    assert saved(app)["run_id"] == "run-1"


def test_reject_of_failed_run_records_failed(app):
    seed(app, "FAILED")
    _cmd_reject(app, argparse.Namespace(run=False))
    assert attempts(app) == [("run-1", 1, "failed")]


def test_reset_records_abandoned_once(app):
    seed(app, "WAITING_FOR_OWNER", run_attempt=1)
    _cmd_reset(app, argparse.Namespace(state="PLANNING"))
    _cmd_reset(app, argparse.Namespace(state="PLANNING"))
    assert attempts(app) == [("run-1", 1, "abandoned")]
    assert saved(app)["run_attempt"] == 1


def test_gui_reset_keep_request_records_failed_and_bumps_attempt(app, monkeypatch):
    seed(app, "FAILED")
    service = gui_service.GuiService(app.workspace)
    monkeypatch.setattr(
        service.orchestrator, "cleanup_worktree", Mock(return_value=True)
    )
    service.reset(keep_request=True)
    assert attempts(app) == [("run-1", 1, "failed")]
    assert saved(app)["run_attempt"] == 2


def test_fresh_gui_new_task_records_outcome_in_configured_db(app, monkeypatch):
    config = json.loads(app.config_path.read_text(encoding="utf-8"))
    config["brain_db"] = "custom.db"
    app.config_path.write_text(json.dumps(config), encoding="utf-8")
    seed(app, "FAILED")
    service = gui_service.GuiService(app.workspace)
    monkeypatch.setattr(service, "_start_worker", lambda prepare: prepare() or True)
    monkeypatch.setattr(gui_service, "configure_ollama", Mock())

    service._new_task("next task")

    with closing(sqlite3.connect(app.workspace / "custom.db")) as conn:
        rows = conn.execute("SELECT run_id, outcome FROM attempts").fetchall()
    assert rows == [("run-1", "failed")]
    assert not (app.workspace / "brain.db").exists()


@pytest.mark.parametrize(
    "extra, outcome",
    [({}, "completed"), ({"workflow_mode": "research"}, "research")],
)
def test_start_after_finished_run_records_outcome(app, extra, outcome):
    previous = {
        "state": "COMPLETED",
        "run_id": "run-1",
        "delivery": {"delivered": True},
        **extra,
    }
    app.state_path.write_text(json.dumps(previous), encoding="utf-8")
    assert archive_previous_run(app) is True
    assert attempts(app) == [("run-1", 1, outcome)]


def test_worktree_cleanup_failure_records_nothing(app):
    seed(app, "FAILED", run_attempt=1)
    app.cleanup_worktree.return_value = False
    with pytest.raises(RuntimeError):
        clear_run_state(app, "PLANNING", discard_worktree=True, reason="reject")
    assert attempts(app) == []
    assert app.state["run_attempt"] == 1


def test_brain_write_failure_still_resets_with_warning(app, capsys):
    seed(app, "FAILED")
    app.config["brain_db"] = "missing-dir/brain.db"
    clear_run_state(app, "PLANNING", reason="reset")
    assert app.state["state"] == "PLANNING"
    captured = capsys.readouterr()
    assert "Company memory (brain)" in captured.out + captured.err


def test_old_state_without_run_attempt_counts_as_1(app):
    seed(app, "WAITING_FOR_OWNER")
    app.state.pop("run_attempt", None)
    app.save_state()
    _cmd_reject(app, argparse.Namespace(run=False))
    assert attempts(app) == [("run-1", 1, "rejected")]
    assert saved(app)["run_attempt"] == 2


@pytest.mark.parametrize(
    "state, reason, outcome",
    [
        ({"workflow_mode": "research", "state": "FAILED"}, "reject", "research"),
        ({"state": "FAILED"}, "start", "failed"),
        ({"state": "FAILED"}, "reset", "failed"),
        ({"state": "COMPLETED", "delivery": {"delivered": True}}, "start", "completed"),
        ({"state": "COMPLETED", "delivery": None}, "start", "abandoned"),
        ({"state": "PLANNING"}, "start", "abandoned"),
        ({"state": "WAITING_FOR_OWNER"}, "reject", "rejected"),
        ({"state": "WAITING_FOR_OWNER"}, "reset", "abandoned"),
    ],
)
def test_derive_outcome(state, reason, outcome):
    assert role_memory.derive_outcome(state, reason) == outcome


def test_new_run_state_starts_at_attempt_1():
    assert new_run_state()["run_attempt"] == 1
