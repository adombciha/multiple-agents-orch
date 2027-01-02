"""brain.db schema version 2 and role_memory.record_event (role memory step 1)."""

import json
import sqlite3
import time
from contextlib import closing
from types import SimpleNamespace

import pytest

from orchestrator.memory import brain, role_memory

TABLES = {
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


def test_old_brain_db_upgrades_to_version_2_and_keeps_old_memories(app):
    with closing(sqlite3.connect(app.workspace / "brain.db")) as conn, conn:
        conn.execute(
            "CREATE VIRTUAL TABLE memories USING fts5(kind UNINDEXED, content, created_at UNINDEXED)"
        )
        conn.execute(
            "INSERT INTO memories VALUES ('lesson', 'use legacywidget', ?)",
            (time.time(),),
        )

    assert brain.recall(app, "legacywidget") == ["use legacywidget"]
    assert query(app, "PRAGMA user_version") == [(2,)]
    assert TABLES | {"role_memories_fts"} <= table_names(app)
    assert brain.trigram_available(app) is True


def test_record_event_seq_increases_and_stores_attribution(app):
    def record():
        return role_memory.record_event(
            app,
            "developer",
            "developer_error",
            key="k",
            files=["a.py"],
            detail="x" * 600,
        )

    first, second = record(), record()

    assert second > first
    sql = (
        "SELECT ai_dir, run_id, attempt, files, detail FROM memory_events WHERE seq = ?"
    )
    ai_dir, run_id, attempt, files, detail = brain.read(app, sql, (first,))[0]
    assert (ai_dir, run_id, attempt) == (str(app.ai_dir), "run-1", 1)
    assert json.loads(files) == ["a.py"]
    assert len(detail) == 500

    app.state["run_attempt"] = 3
    assert brain.read(app, sql, (record(),))[0][2] == 3


def test_record_event_without_run_id_writes_nothing(app):
    app.state = {}

    assert role_memory.record_event(app, "developer", "developer_error") is None
    if (app.workspace / "brain.db").exists():
        assert query(app, "SELECT * FROM memory_events") == []


def test_fts_creation_failure_keeps_other_tables(app, monkeypatch):
    monkeypatch.setattr(
        brain,
        "_ROLE_MEMORIES_FTS_SQL",
        brain._ROLE_MEMORIES_FTS_SQL.replace("'trigram'", "'no_such_tokenizer'"),
    )

    assert isinstance(
        role_memory.record_event(app, "developer", "developer_error"), int
    )
    assert TABLES <= table_names(app)
    assert "role_memories_fts" not in table_names(app)
    assert brain.trigram_available(app) is False
    assert query(app, "PRAGMA user_version") == [(2,)]


def test_record_event_unwritable_db_warns_and_returns_none(app, capsys):
    app.config["brain_db"] = "missing-dir/brain.db"

    assert role_memory.record_event(app, "developer", "developer_error") is None
    assert "Company memory (brain)" in "".join(capsys.readouterr())
    assert brain.read(app, "SELECT 1", ()) == []


@pytest.mark.parametrize(
    "role, family",
    [
        ("developer_senior", "developer"),
        ("developer_junior", "developer"),
        ("qa_middle", "qa"),
        ("assistant", None),
        ("router", None),
        ("memory_retro_developer", None),
        ("manager", "manager"),
        ("reviewer", "reviewer"),
        ("sre", "sre"),
    ],
)
def test_family_of(role, family):
    assert role_memory.family_of(role) == family
