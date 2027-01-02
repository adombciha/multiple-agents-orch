"""`brain list` and `brain show` inspect role memories read-only (role memory step 7)."""

import json
import sys
import time
from unittest.mock import Mock

import pytest

from orchestrator.cli import main as orchestrator_main
from orchestrator.memory import brain, role_memory

RUN = "run-1"
KEY = "tests/test_a.py::test_x"


@pytest.fixture
def app(initialized_orchestrator, monkeypatch):
    monkeypatch.setattr(
        initialized_orchestrator, "cleanup_worktree", Mock(return_value=True)
    )
    initialized_orchestrator.state.update(run_id=RUN, run_attempt=1)
    return initialized_orchestrator


def add_memory(app, family, kind, status, content, **cols):
    now = time.time()
    row = {
        "family": family,
        "kind": kind,
        "status": status,
        "content": content,
        "source": "owner",
        "created_at": now,
        "updated_at": now,
        **cols,
    }
    names = ", ".join(row)
    marks = ", ".join("?" for _ in row)
    return brain.write(
        app,
        f"INSERT INTO role_memories ({names}) VALUES ({marks})",
        tuple(row.values()),
    )


def run_cli(app, monkeypatch, capsys, *argv):
    app.save_state()
    monkeypatch.chdir(app.workspace)
    monkeypatch.setattr(sys, "argv", ["orchestrator.py", *argv])
    code = orchestrator_main.main() or 0
    return code, capsys.readouterr().out


def test_brain_list_hides_retired_unless_all(app, monkeypatch, capsys):
    live = add_memory(app, "qa", "lesson", "active", "live memory")
    gone = add_memory(app, "qa", "lesson", "retired", "gone memory")

    code, out = run_cli(app, monkeypatch, capsys, "brain", "list")
    code_all, out_all = run_cli(app, monkeypatch, capsys, "brain", "list", "--all")

    assert code == code_all == 0
    assert f"#{live} " in out and f"#{gone} " not in out
    assert f"#{live} " in out_all and f"#{gone} " in out_all


def test_brain_list_role_filter_lists_only_that_family(app, monkeypatch, capsys):
    qa = add_memory(app, "qa", "lesson", "active", "qa memory")
    dev = add_memory(app, "developer", "lesson", "active", "dev memory")

    code, out = run_cli(app, monkeypatch, capsys, "brain", "list", "--role", "qa")

    assert code == 0
    assert f"#{qa} " in out and f"#{dev} " not in out


def test_brain_list_status_retired_shows_retired_without_all(app, monkeypatch, capsys):
    live = add_memory(app, "qa", "lesson", "active", "live memory")
    gone = add_memory(app, "qa", "lesson", "retired", "gone memory")

    code, out = run_cli(
        app, monkeypatch, capsys, "brain", "list", "--status", "retired"
    )

    assert code == 0
    assert f"#{gone} " in out and f"#{live} " not in out


def test_brain_list_truncates_content_to_one_line_of_80_chars(app, monkeypatch, capsys):
    content = "first line\nsecond line " + "x" * 100 + "UNIQUETAIL"
    add_memory(app, "qa", "lesson", "active", content)

    code, out = run_cli(app, monkeypatch, capsys, "brain", "list")

    assert code == 0
    assert "first line second line" in out
    assert "UNIQUETAIL" not in out
    assert len(out.strip().splitlines()) == 1


def test_brain_show_unknown_id_returns_1(app, monkeypatch, capsys):
    code, out = run_cli(app, monkeypatch, capsys, "brain", "show", "999")

    assert code == 1
    assert "No role memory with id 999" in out


def test_brain_show_prints_source_events_injections_and_retired_reason(
    app, monkeypatch, capsys
):
    seq1 = role_memory.record_event(app, "qa", "test_failed", key=KEY)
    seq2 = role_memory.record_event(app, "qa", "test_failed", key=KEY)
    memory_id = add_memory(
        app,
        "qa",
        "lesson",
        "retired",
        "check the fixture",
        trigger_key=KEY,
        source_events=json.dumps([seq1]),
        retired_reason="evidence",
    )
    brain.write(
        app,
        "INSERT INTO memory_injections (ai_dir, run_id, attempt, memory_id, first_seq)"
        " VALUES (?, ?, ?, ?, ?)",
        (str(app.ai_dir), RUN, 1, memory_id, seq1),
    )

    code, out = run_cli(app, monkeypatch, capsys, "brain", "show", str(memory_id))

    assert code == 0
    assert "evidence" in out
    assert f"seq {seq1}" in out
    assert f"seq {seq2} test_failed {KEY}" in out


def test_brain_show_tolerates_malformed_source_events(app, monkeypatch, capsys):
    memory_id = add_memory(app, "qa", "lesson", "active", "x", source_events="not json")

    code, out = run_cli(app, monkeypatch, capsys, "brain", "show", str(memory_id))

    assert code == 0
    assert "not json" in out


def test_bare_brain_lists_list_and_show(app, monkeypatch, capsys):
    code, out = run_cli(app, monkeypatch, capsys, "brain")

    assert code == 1
    assert "list" in out and "show" in out
