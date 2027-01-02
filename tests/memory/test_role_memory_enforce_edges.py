"""Edge cases of `brain enforce <id>` (role memory step 12) seen from the CLI."""

import argparse
import contextlib
import json
import time
from unittest.mock import Mock

import pytest

from orchestrator.cli import brain_cli, run_lifecycle
from orchestrator.cli import main as orchestrator_main
from orchestrator.core.state import AgentOrchestrator
from orchestrator.memory import brain, memory_inject

KEY = "tests/test_b.py::test_y"
LESSON = "Re-run test_b after touching parser.py."
REQUEST = brain_cli.enforce_request_text(LESSON)


@pytest.fixture
def app(initialized_orchestrator, monkeypatch):
    monkeypatch.setattr(run_lifecycle, "configure_ollama", Mock())
    return initialized_orchestrator


def add_lesson(app):
    now = time.time()
    memory_id = brain.write(
        app,
        "INSERT INTO role_memories (family, kind, content, status, trigger_kind,"
        " trigger_key, trigger_files, source, created_at, updated_at)"
        " VALUES ('developer','lesson',?,'active','test',?,'[]','retro',?,?)",
        (LESSON, KEY, now, now),
    )
    memory_inject.sync_fts(app)
    return memory_id


def enforce(app, memory_id):
    args = argparse.Namespace(brain_command="enforce", id=memory_id)
    return orchestrator_main._cmd_brain(app, args)


def write_state(app, state: dict):
    app.state_path.write_text(json.dumps(state), encoding="utf-8")


@pytest.mark.parametrize(
    ("raw_state", "reason"),
    [
        ("{not json", "Cannot read workflow state."),
        ("[1, 2]", "Workflow state is invalid."),
    ],
    ids=["corrupt", "not-a-dict"],
)
def test_enforce_with_an_unreadable_state_prints_the_reason_and_request(
    app, capsys, raw_state, reason
):
    memory_id = add_lesson(app)
    app.state_path.write_text(raw_state, encoding="utf-8")

    assert enforce(app, memory_id) == 1

    output = capsys.readouterr().out
    assert f"Request not started: {reason}" in output
    assert REQUEST in output
    assert app.state_path.read_text(encoding="utf-8") == raw_state
    assert not app.request_path.exists()


@pytest.mark.parametrize(
    ("previous", "old_request"),
    [
        ({"state": "PLANNING"}, None),
        ({"state": "FAILED"}, "old failed request"),
        ({"state": "COMPLETED"}, "old legacy request"),
    ],
    ids=["planning-without-request", "failed", "completed-without-delivery-key"],
)
def test_enforce_starts_from_every_startable_state(app, previous, old_request):
    memory_id = add_lesson(app)
    write_state(app, previous)
    if old_request is not None:
        app.request_path.write_text(old_request)

    assert enforce(app, memory_id) is None

    assert json.loads(app.state_path.read_text())["state"] == "PLANNING"
    assert app.request_path.read_text() == REQUEST


def test_enforce_refuses_a_delivered_run_whose_worktree_still_exists(app, capsys):
    memory_id = add_lesson(app)
    write_state(app, {"state": "COMPLETED", "delivery": {"delivered": True}})
    (app.ai_dir / "worktree").mkdir()
    before = app.state_path.read_bytes()

    assert enforce(app, memory_id) == 1

    output = capsys.readouterr().out
    assert "has not been delivered" in output
    assert REQUEST in output
    assert app.state_path.read_bytes() == before
    assert not app.request_path.exists()


def test_enforce_with_a_corrupt_config_json_fails_without_touching_state(app, capsys):
    memory_id = add_lesson(app)
    write_state(app, {"state": "COMPLETED", "delivery": {"delivered": True}})
    app.config_path.write_text("{broken", encoding="utf-8")
    before = app.state_path.read_bytes()

    assert enforce(app, memory_id) == 1

    assert "Cannot read config.json" in capsys.readouterr().out
    assert app.state_path.read_bytes() == before
    assert not app.request_path.exists()


def test_enforce_without_config_json_uses_the_default_brain_db(app, capsys):
    memory_id = add_lesson(app)
    write_state(app, {"state": "IMPLEMENTING"})
    app.request_path.write_text("old")
    app.config_path.unlink()

    assert enforce(AgentOrchestrator(app.workspace), memory_id) == 1

    output = capsys.readouterr().out
    assert REQUEST in output
    assert "in progress" in output
    assert not app.config_path.exists()


def test_enforce_starts_through_the_same_entry_point_as_start(app):
    memory_id = add_lesson(app)
    write_state(app, {"state": "COMPLETED", "delivery": {"delivered": True}})

    assert enforce(app, memory_id) is None

    run_lifecycle.configure_ollama.assert_called_once_with(app)
    saved = json.loads(app.state_path.read_text())
    expected = run_lifecycle.new_run_state(
        ollama_reachable=saved.get("ollama_reachable", True)
    )
    assert set(expected) <= set(saved)
    assert saved["state"] == "PLANNING"
    assert saved.get("tasks") == []


def test_enforce_returns_1_when_the_start_itself_fails(app, monkeypatch, capsys):
    memory_id = add_lesson(app)
    write_state(app, {"state": "FAILED"})

    def broken_init():
        raise OSError("disk full")

    monkeypatch.setattr(app, "init_project", broken_init)

    assert enforce(app, memory_id) == 1

    assert "disk full" in capsys.readouterr().out
    assert not app.request_path.exists()


def test_start_request_passes_research_and_images_into_the_new_run(app, tmp_path):
    image = tmp_path / "shot.png"
    image.write_bytes(b"\x89PNG\r\n\x1a\n")
    write_state(app, {"state": "FAILED"})

    assert (
        orchestrator_main.start_request(
            app, "build it", image_args=[str(image)], research=True
        )
        is True
    )

    saved = json.loads(app.state_path.read_text())
    expected = run_lifecycle.new_run_state(
        image_paths=[str(image.resolve())],
        research=True,
        ollama_reachable=saved.get("ollama_reachable", True),
    )
    expected.pop("run_id", None)
    assert {key: saved[key] for key in expected} == expected
    assert app.request_path.read_text() == "build it"


def test_brain_parser_accepts_enforce_with_an_integer_id():
    parser = orchestrator_main._build_parser()

    assert parser.parse_args(["brain", "enforce", "7"]).id == 7
    with pytest.raises(SystemExit):
        parser.parse_args(["brain", "enforce", "seven"])


def test_brain_without_a_subcommand_lists_enforce(app, capsys):
    args = argparse.Namespace(brain_command=None)

    assert orchestrator_main._cmd_brain(app, args) == 1

    assert "restore or enforce." in capsys.readouterr().out


def test_cli_brain_enforce_runs_inside_the_execution_lock(app, monkeypatch, capsys):
    memory_id = add_lesson(app)
    write_state(app, {"state": "IMPLEMENTING"})
    app.request_path.write_text("old")
    events = []

    @contextlib.contextmanager
    def fake_lock(self):
        events.append("enter")
        yield
        events.append("exit")

    def spy_enforce(orchestrator, args):
        events.append("enforce")
        return real_enforce(orchestrator, args)

    real_enforce = brain_cli.enforce
    monkeypatch.setattr(AgentOrchestrator, "execution_lock", fake_lock)
    monkeypatch.setattr(brain_cli, "enforce", spy_enforce)
    monkeypatch.chdir(app.workspace)
    monkeypatch.setattr(
        "sys.argv", ["orchestrator.py", "brain", "enforce", str(memory_id)]
    )

    assert orchestrator_main.main() == 1

    assert events == ["enter", "enforce", "exit"]
    assert REQUEST in capsys.readouterr().out
