"""Tester checks for brain.db schema version 2 and role_memory.record_event (step 1)."""

import json
import sqlite3
from contextlib import closing
from types import SimpleNamespace

import pytest

from orchestrator.core import brain, role_memory

ROLE_TABLES = {
    "role_memories",
    "memory_events",
    "memory_injections",
    "attempts",
    "pending_retrospectives",
}


@pytest.fixture
def app(tmp_path):
    return SimpleNamespace(
        workspace=tmp_path,
        ai_dir=tmp_path / ".ai-company",
        config={},
        state={"run_id": "run-1"},
    )


def query(app, sql):
    with closing(sqlite3.connect(app.workspace / "brain.db")) as conn:
        return conn.execute(sql).fetchall()


def table_names(app):
    return {row[0] for row in query(app, "SELECT name FROM sqlite_master")}


def test_fresh_workspace_gets_version_2_and_old_memory_api_still_works(app):
    brain.remember(app, "lesson", "  freshgadget needs a retry  ")

    assert brain.recall(app, "freshgadget") == ["freshgadget needs a retry"]
    assert "freshgadget" in brain.inject_prompt(app, "fix freshgadget")
    assert query(app, "PRAGMA user_version") == [(2,)]
    assert ROLE_TABLES <= table_names(app)


def test_prune_on_version_2_db_touches_only_old_memories(app):
    for index in range(3):
        brain.remember(app, "lesson", f"note {index}")
    seq = role_memory.record_event(app, "qa", "qa_failure")

    assert brain.prune(app, keep_last=1) == 2
    assert brain.read(app, "SELECT count(*) FROM memories") == [(1,)]
    assert brain.read(app, "SELECT seq FROM memory_events") == [(seq,)]


def test_events_survive_reconnects_and_seq_keeps_increasing(app):
    first = role_memory.record_event(app, "developer", "developer_error")
    # Every call opens a new connection; the v2 migration must not wipe data.
    brain.remember(app, "lesson", "unrelated")
    second = role_memory.record_event(app, "developer", "developer_error")

    assert isinstance(first, int) and second > first
    assert brain.read(app, "SELECT seq FROM memory_events ORDER BY seq") == [
        (first,),
        (second,),
    ]
    assert query(app, "PRAGMA user_version") == [(2,)]


def test_record_event_stores_family_type_key_and_defaults(app):
    seq = role_memory.record_event(app, "qa", "qa_failure", key="T1")

    row = brain.read(
        app,
        "SELECT family, event_type, key, files, detail, created_at"
        " FROM memory_events WHERE seq = ?",
        (seq,),
    )[0]
    family, event_type, key, files, detail, created_at = row
    assert (family, event_type, key, detail) == ("qa", "qa_failure", "T1", "")
    assert json.loads(files) == []
    assert isinstance(created_at, float) and created_at > 0


def test_record_event_keeps_short_detail_and_tuple_files(app):
    seq = role_memory.record_event(
        app, "developer", "developer_error", files=("a.py", "b/c.py"), detail="short"
    )

    files, detail = brain.read(
        app, "SELECT files, detail FROM memory_events WHERE seq = ?", (seq,)
    )[0]
    assert json.loads(files) == ["a.py", "b/c.py"]
    assert detail == "short"


def test_record_event_rows_are_committed_for_other_connections(app):
    seq = role_memory.record_event(app, "manager", "manager_replan")

    assert query(app, f"SELECT family FROM memory_events WHERE seq = {seq}") == [
        ("manager",)
    ]


def test_write_with_bad_sql_warns_and_returns_none(app, capsys):
    assert brain.write(app, "INSERT INTO no_such_table VALUES (1)") is None
    assert "Company memory (brain) write failed" in "".join(capsys.readouterr())


def test_read_with_bad_sql_warns_and_returns_empty_list(app, capsys):
    assert brain.read(app, "SELECT * FROM no_such_table") == []
    assert "Company memory (brain) read failed" in "".join(capsys.readouterr())


def test_unique_constraints_reject_duplicate_attempt_and_injection(app, capsys):
    attempt_sql = "INSERT INTO attempts (ai_dir, run_id, attempt) VALUES (?, ?, ?)"
    assert brain.write(app, attempt_sql, ("d", "run-1", 1)) is not None
    assert brain.write(app, attempt_sql, ("d", "run-1", 1)) is None

    injection_sql = (
        "INSERT INTO memory_injections (ai_dir, run_id, attempt, memory_id)"
        " VALUES (?, ?, ?, ?)"
    )
    assert brain.write(app, injection_sql, ("d", "run-1", 1, 7)) is not None
    assert brain.write(app, injection_sql, ("d", "run-1", 1, 7)) is None
    assert brain.read(app, "SELECT count(*) FROM attempts") == [(1,)]
    assert brain.read(app, "SELECT count(*) FROM memory_injections") == [(1,)]


def test_version_2_db_is_not_migrated_again(app, monkeypatch):
    monkeypatch.setattr(
        brain,
        "_ROLE_MEMORIES_FTS_SQL",
        brain._ROLE_MEMORIES_FTS_SQL.replace("'trigram'", "'no_such_tokenizer'"),
    )
    role_memory.record_event(app, "developer", "developer_error")
    assert brain.trigram_available(app) is False
    monkeypatch.undo()

    # The plan accepts that a later SQLite with trigram does not back-fill the table.
    assert isinstance(role_memory.record_event(app, "developer", "x"), int)
    assert "role_memories_fts" not in table_names(app)
    assert brain.trigram_available(app) is False
