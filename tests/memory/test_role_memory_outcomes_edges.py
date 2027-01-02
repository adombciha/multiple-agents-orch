"""Edge cases for attempt outcomes in brain.db (role memory step 2)."""

import argparse
import json
import sqlite3
from contextlib import closing
from unittest.mock import Mock

import pytest

from orchestrator.cli import gui_service
from orchestrator.cli.main import _cmd_reject
from orchestrator.cli.run_lifecycle import archive_previous_run, clear_run_state
from orchestrator.memory import brain


@pytest.fixture
def app(initialized_orchestrator, monkeypatch):
    monkeypatch.setattr(
        initialized_orchestrator, "cleanup_worktree", Mock(return_value=True)
    )
    return initialized_orchestrator


def rows(app, columns="run_id, attempt, outcome"):
    path = app.workspace / "brain.db"
    if not path.exists():
        return []
    with closing(sqlite3.connect(path)) as conn:
        return conn.execute(
            f"SELECT {columns} FROM attempts ORDER BY attempt"
        ).fetchall()


def saved(app):
    return json.loads(app.state_path.read_text(encoding="utf-8"))


def write_state(app, **state):
    app.state_path.write_text(json.dumps(state), encoding="utf-8")


def test_reject_without_run_id_records_nothing_but_still_bumps_attempt(app):
    app.state.pop("run_id", None)
    app.state.update(state="WAITING_FOR_OWNER", run_attempt=1)
    app.save_state()
    _cmd_reject(app, argparse.Namespace(run=False))
    assert rows(app) == []
    assert saved(app)["run_attempt"] == 2


def test_two_rejects_record_two_attempts_of_the_same_run(app):
    app.state.update(run_id="run-1", state="WAITING_FOR_OWNER", run_attempt=1)
    app.save_state()
    _cmd_reject(app, argparse.Namespace(run=False))
    _cmd_reject(app, argparse.Namespace(run=False))
    assert rows(app) == [("run-1", 1, "rejected"), ("run-1", 2, "rejected")]
    assert saved(app)["run_attempt"] == 3
    assert saved(app)["run_id"] == "run-1"


def test_start_after_reject_records_the_later_attempt_number(app):
    write_state(app, state="FAILED", run_id="run-1", run_attempt=2)
    assert archive_previous_run(app) is True
    assert rows(app) == [("run-1", 2, "failed")]


def test_row_keeps_ai_dir_and_step_2_defaults(app):
    app.state.update(run_id="run-1", state="FAILED")
    clear_run_state(app, "PLANNING", reason="reset")
    assert rows(app, "ai_dir, decision_ids, learned_enabled") == [
        (str(app.ai_dir), "[]", 0)
    ]


@pytest.mark.parametrize(
    "state",
    [
        {"state": "WAITING_FOR_OWNER"},
        {"state": "COMPLETED", "delivery": {"delivered": False}},
    ],
)
def test_start_refused_records_nothing(app, state):
    app.request_path.write_text("request", encoding="utf-8")
    write_state(app, run_id="run-1", **state)
    assert archive_previous_run(app) is False
    assert rows(app) == []


def test_untouched_planning_state_records_nothing(app):
    if app.request_path.exists():
        app.request_path.unlink()
    write_state(app, state="PLANNING", run_id="run-1")
    assert archive_previous_run(app) is True
    assert rows(app) == []


def test_archive_failure_then_retry_records_once(app):
    write_state(app, state="FAILED", run_id="run-1")
    blocker = app.workspace / ".ai-company-archive"
    blocker.write_text("not a directory", encoding="utf-8")
    assert archive_previous_run(app) is False
    blocker.unlink()
    assert archive_previous_run(app) is True
    assert rows(app) == [("run-1", 1, "failed")]


def test_gui_reset_without_keep_request_records_failed_and_keeps_attempt(
    app, monkeypatch
):
    app.state.update(run_id="run-1", state="FAILED", run_attempt=1)
    app.save_state()
    service = gui_service.GuiService(app.workspace)
    monkeypatch.setattr(
        service.orchestrator, "cleanup_worktree", Mock(return_value=True)
    )
    service.reset()
    assert rows(app) == [("run-1", 1, "failed")]
    assert saved(app)["run_attempt"] == 1


def test_non_sqlite_error_in_brain_write_reaches_the_caller(app, monkeypatch):
    app.state.update(run_id="run-1", state="FAILED")
    monkeypatch.setattr(brain, "write", Mock(side_effect=ValueError("bug")))
    with pytest.raises(ValueError, match="bug"):
        clear_run_state(app, "PLANNING", reason="reset")
