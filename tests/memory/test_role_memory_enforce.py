"""Role memory step 12: `brain enforce <id>` starts a request from an active lesson."""

import argparse
import json
import time
from unittest.mock import Mock

import pytest

from orchestrator.cli import brain_cli
from orchestrator.cli import main as orchestrator_main
from orchestrator.core.state import AgentOrchestrator
from orchestrator.memory import brain, memory_inject

KEY = "tests/test_a.py::test_x"
LESSON_TEXT = "Run test_a after editing app.py."


@pytest.fixture
def app(initialized_orchestrator, monkeypatch):
    from orchestrator.cli import run_lifecycle

    monkeypatch.setattr(run_lifecycle, "configure_ollama", Mock())
    return initialized_orchestrator


def add_memory(app, *, kind="lesson", status="active", key=KEY):
    now = time.time()
    memory_id = brain.write(
        app,
        "INSERT INTO role_memories (family, kind, content, status, trigger_kind,"
        " trigger_key, trigger_files, source, created_at, updated_at)"
        " VALUES ('developer',?,?,?,'test',?,'[]','retro',?,?)",
        (kind, LESSON_TEXT, status, key, now, now),
    )
    memory_inject.sync_fts(app)
    return memory_id


def enforce(app, memory_id):
    args = argparse.Namespace(brain_command="enforce", id=memory_id)
    return orchestrator_main._cmd_brain(app, args)


def set_state(app, state, **extra):
    app.state.update(state=state, **extra)
    app.save_state()


def test_enforce_with_a_run_in_progress_prints_the_request_and_leaves_state_unchanged(
    app, capsys
):
    memory_id = add_memory(app)
    set_state(app, "IMPLEMENTING")
    app.request_path.write_text("old")
    before = app.state_path.read_bytes(), app.request_path.read_bytes()

    assert enforce(app, memory_id) == 1

    output = capsys.readouterr().out
    assert brain_cli.enforce_request_text(LESSON_TEXT) in output
    assert "in progress" in output
    assert (app.state_path.read_bytes(), app.request_path.read_bytes()) == before


def test_enforce_with_an_undelivered_completed_run_does_not_rewrite_state(app, capsys):
    memory_id = add_memory(app)
    set_state(app, "COMPLETED", delivery={"delivered": False})
    before = app.state_path.read_bytes()

    assert enforce(app, memory_id) == 1

    assert "has not been delivered" in capsys.readouterr().out
    assert app.state_path.read_bytes() == before
    assert json.loads(before)["state"] == "COMPLETED"
    assert not app.request_path.exists()


def test_enforce_starts_a_new_planning_run_with_the_request_text(app):
    memory_id = add_memory(app)
    set_state(app, "COMPLETED", delivery={"delivered": True})

    assert enforce(app, memory_id) is None

    assert json.loads(app.state_path.read_text())["state"] == "PLANNING"
    assert app.request_path.read_text() == (
        f"Add a test or lint rule that prevents this: {LESSON_TEXT}"
    )


def test_enforce_reads_brain_db_from_config_json(app, capsys):
    config = json.loads(app.config_path.read_text())
    config["brain_db"] = "custom.db"
    app.config_path.write_text(json.dumps(config))
    app.config["brain_db"] = "custom.db"
    memory_id = add_memory(app)
    set_state(app, "IMPLEMENTING")
    app.request_path.write_text("old")
    fresh = AgentOrchestrator(app.workspace)

    assert enforce(fresh, memory_id) == 1

    assert LESSON_TEXT in capsys.readouterr().out


@pytest.mark.parametrize(
    "memory",
    [
        {"status": "trial"},
        {"status": "retired"},
        {"status": "pending_approval"},
        {"kind": "decision"},
        {"key": None},
        None,
    ],
    ids=["trial", "retired", "pending", "decision", "no-key", "missing"],
)
def test_enforce_refuses_memories_that_are_not_active_lessons_with_a_trigger_key(
    app, capsys, memory
):
    memory_id = 999 if memory is None else add_memory(app, **memory)
    set_state(app, "COMPLETED", delivery={"delivered": True})
    before = app.state_path.read_bytes()

    assert enforce(app, memory_id) == 1

    expected = (
        "No role memory with id 999."
        if memory is None
        else f"Role memory #{memory_id} is not an active lesson with a trigger key."
    )
    assert expected in capsys.readouterr().out
    assert app.state_path.read_bytes() == before
    assert not app.request_path.exists()


def test_enforce_outside_a_project_creates_nothing(tmp_path, capsys):
    assert enforce(AgentOrchestrator(tmp_path), 1) == 1

    assert "Project not initialized" in capsys.readouterr().out
    assert not (tmp_path / "brain.db").exists()
    assert not (tmp_path / ".ai-company").exists()


def test_enforce_takes_the_run_lock():
    assert "enforce" in orchestrator_main._LOCKED_BRAIN_SUBCOMMANDS


def test_start_request_refuses_while_a_run_is_in_progress(app, capsys):
    set_state(app, "IMPLEMENTING")
    app.request_path.write_text("old")

    assert orchestrator_main.start_request(app, "x") is False

    assert "already active" in capsys.readouterr().out
    assert app.request_path.read_text() == "old"
