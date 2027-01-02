"""brain-training.db keeps each model call's text, see docs/designs/role-memory.md."""

import sqlite3
from contextlib import closing
from unittest.mock import Mock

import pytest

from orchestrator.memory import training_log
from tests.memory.test_brain_db_baseline import (
    app as git_app,  # noqa: F401 - pytest fixture
)


@pytest.fixture
def app(initialized_orchestrator):
    initialized_orchestrator.state["run_id"] = "run-1"
    return initialized_orchestrator


def query(app, sql):
    with closing(sqlite3.connect(app.workspace / "brain-training.db")) as conn:
        return conn.execute(sql).fetchall()


def call(app, callback):
    return app._call_with_usage(
        "developer_senior", "codex", "gpt-cfg", "prompt", "sys", callback
    )


def record(app, prompt, output="out", system_prompt="sys", ok=True):
    training_log.record_call(
        app,
        role="developer_senior",
        backend="codex",
        model="m",
        system_prompt=system_prompt,
        prompt=prompt,
        output=output,
        ok=ok,
    )


def test_success_and_failure_calls_each_write_one_row_with_the_answering_model(app):
    def succeed():
        app._resolved_cloud_model = "gpt-real"
        return "out"

    assert call(app, succeed) == "out"
    with pytest.raises(RuntimeError, match="boom"):
        call(app, Mock(side_effect=RuntimeError("boom")))

    rows = query(
        app,
        "SELECT run_id, attempt, family, backend, model, ok, output_sha IS NULL"
        " FROM calls ORDER BY id",
    )
    assert rows == [
        ("run-1", 1, "developer", "codex", "gpt-real", 1, 0),
        ("run-1", 1, "developer", "codex", "gpt-cfg", 0, 1),
    ]


def test_same_prompt_is_stored_once(app):
    call(app, lambda: "first")
    call(app, lambda: "second")

    texts = sorted(row[0] for row in query(app, "SELECT text FROM blobs"))
    assert texts == ["first", "prompt", "second", "sys"]


def test_21st_run_drops_oldest_run_and_orphan_blobs(app):
    for number in range(21):
        app.state["run_id"] = f"r{number}"
        record(app, "shared")
        if number == 0:
            record(app, "only in r0")
        if number == 5:
            record(app, "failed", output=None, system_prompt=None, ok=False)

    runs = {row[0] for row in query(app, "SELECT run_id FROM calls")}
    assert runs == {f"r{number}" for number in range(1, 21)}
    texts = {row[0] for row in query(app, "SELECT text FROM blobs")}
    assert texts == {"shared", "failed", "out", "sys"}


def test_no_run_id_writes_nothing(app):
    app.state.pop("run_id")

    assert call(app, lambda: "out") == "out"

    assert not (app.workspace / "brain-training.db").exists()


@pytest.mark.parametrize(
    "prompt, brain_db", [("p", "missing/brain.db"), ("\udcff", "")]
)
def test_failed_training_write_only_warns(app, monkeypatch, prompt, brain_db):
    if brain_db:
        app.config["brain_db"] = brain_db
    warning = Mock()
    monkeypatch.setattr("orchestrator.core.log.log_warning", warning)

    response = app._call_with_usage(
        "developer_senior", "codex", "gpt-cfg", prompt, "sys", lambda: "out"
    )

    assert response == "out"
    assert "training log write failed" in warning.call_args.args[0]


def test_training_db_and_sidecars_are_not_user_changes(git_app):  # noqa: F811
    before = git_app.existing_changes_snapshot(include_baseline=True)
    names = {f"brain-training.db{s}" for s in ("", "-journal", "-wal", "-shm")}
    for name in names:
        (git_app.workspace / name).write_bytes(b"training")
    after = git_app.existing_changes_snapshot(include_baseline=True)

    assert names.isdisjoint(after["files"])
    assert after["fingerprint"] == before["fingerprint"]

    nested = git_app.workspace / "sub"
    nested.mkdir()
    (nested / "brain-training.db").write_bytes(b"user file")
    user = git_app.existing_changes_snapshot(include_baseline=True)
    assert "sub/brain-training.db" in user["files"]
