"""Edge cases of brain-training.db as a caller sees them, see docs/designs/role-memory.md."""

import json
import sqlite3
from contextlib import closing
from unittest.mock import Mock

import pytest

from orchestrator.backends import telemetry
from orchestrator.backends.local_resources import LocalResourceBusy
from orchestrator.memory import training_log
from tests.memory.test_brain_db_baseline import (
    app as git_app,  # noqa: F401 - pytest fixture
)


@pytest.fixture
def app(initialized_orchestrator):
    initialized_orchestrator.state["run_id"] = "run-1"
    return initialized_orchestrator


def rows(path, sql):
    with closing(sqlite3.connect(path)) as conn:
        return conn.execute(sql).fetchall()


def record(app, run_id, prompt="shared"):
    app.state["run_id"] = run_id
    training_log.record_call(
        app,
        role="qa_senior",
        backend="ollama",
        model="m",
        system_prompt="sys",
        prompt=prompt,
        output="out",
        ok=True,
    )


def test_custom_brain_db_path_puts_training_db_in_the_same_folder(app):
    (app.workspace / "memory").mkdir()
    app.config["brain_db"] = "memory/brain.db"

    app._call_with_usage("qa_senior", "ollama", "q", "p", "s", lambda: "out")

    custom = app.workspace / "memory" / "brain-training.db"
    assert training_log.training_db_path(app) == custom
    assert custom.exists()
    assert not (app.workspace / "brain-training.db").exists()
    assert rows(custom, "SELECT role, family FROM calls") == [("qa_senior", "qa")]


@pytest.mark.parametrize("role", ["assistant", "router"])
def test_role_without_family_is_stored_with_null_family(app, role):
    # A stale cloud model must not leak into a non-cloud backend's row.
    app._resolved_cloud_model = "stale-cloud"

    app._call_with_usage(role, "ollama", "local-cfg", "p", "s", lambda: "out")

    assert rows(
        app.workspace / "brain-training.db", "SELECT role, family, model FROM calls"
    ) == [(role, None, "local-cfg")]


def test_recording_ignores_role_memory_and_telemetry_switches(app):
    app.config["role_memory_enabled"] = False
    app.config["telemetry_enabled"] = False

    app._call_with_usage("developer_senior", "codex", "c", "p", "s", lambda: "out")

    assert not telemetry._usage_path(app).exists()
    assert rows(app.workspace / "brain-training.db", "SELECT ok FROM calls") == [(1,)]


def test_busy_without_inference_attempt_is_not_recorded(app):
    busy = Mock(side_effect=LocalResourceBusy("busy"))

    with pytest.raises(LocalResourceBusy):
        app._call_with_usage("qa_senior", "ollama", "q", "p", "s", busy)

    assert not (app.workspace / "brain-training.db").exists()


def test_busy_after_an_inference_attempt_is_recorded_as_failed(app):
    def attempt_then_busy():
        app._ollama_chat_attempts = 1
        raise LocalResourceBusy("busy")

    with pytest.raises(LocalResourceBusy):
        app._call_with_usage("qa_senior", "ollama", "q", "p", "s", attempt_then_busy)

    assert rows(
        app.workspace / "brain-training.db", "SELECT ok, output_sha FROM calls"
    ) == [(0, None)]


def test_row_keeps_run_attempt_ai_dir_and_skips_missing_system_prompt(app):
    app.state["run_attempt"] = 3

    app._call_with_usage("qa_senior", "ollama", "q", "the prompt", None, lambda: "a")

    database = app.workspace / "brain-training.db"
    assert rows(database, "SELECT attempt, ai_dir, system_sha FROM calls") == [
        (3, str(app.ai_dir), None)
    ]
    assert {text for (text,) in rows(database, "SELECT text FROM blobs")} == {
        "the prompt",
        "a",
    }


def test_run_that_calls_again_is_kept_and_the_least_recent_run_is_dropped(app):
    for number in range(20):
        record(app, f"r{number}", prompt=f"only r{number}")
    record(app, "r0", prompt="r0 again")
    record(app, "r20")

    database = app.workspace / "brain-training.db"
    runs = {run for (run,) in rows(database, "SELECT run_id FROM calls")}
    assert runs == {"r0", *(f"r{number}" for number in range(2, 21))}
    texts = {text for (text,) in rows(database, "SELECT text FROM blobs")}
    assert "only r1" not in texts
    assert {"only r0", "r0 again", "only r2"} <= texts


def test_usage_log_has_no_content_and_names_the_same_answering_model(app):
    def succeed():
        app._resolved_cloud_model = "gpt-real"
        return "secret-output"

    app._call_with_usage(
        "developer_senior", "codex", "gpt-cfg", "secret-prompt", "secret-sys", succeed
    )

    log = telemetry._usage_path(app).read_text()
    assert "secret" not in log
    assert json.loads(log.splitlines()[-1])["model"] == "gpt-real"
    database = app.workspace / "brain-training.db"
    assert rows(database, "SELECT model FROM calls") == [("gpt-real",)]
    texts = {text for (text,) in rows(database, "SELECT text FROM blobs")}
    assert texts == {"secret-prompt", "secret-sys", "secret-output"}
    assert "brain-training.db" in telemetry.summary_markdown(app)


def test_failed_call_keeps_its_own_error_when_training_write_fails(app, monkeypatch):
    app.config["brain_db"] = "missing/brain.db"
    warning = Mock()
    monkeypatch.setattr("orchestrator.core.log.log_warning", warning)

    with pytest.raises(RuntimeError, match="model down"):
        app._call_with_usage(
            "qa_senior",
            "ollama",
            "q",
            "p",
            "s",
            Mock(side_effect=RuntimeError("model down")),
        )

    assert any("training log" in call.args[0] for call in warning.call_args_list)


def test_training_db_next_to_custom_brain_db_is_not_a_user_change(git_app):  # noqa: F811
    (git_app.workspace / "memory").mkdir()
    (git_app.workspace / "memory" / "keep.txt").write_text("tracked dir\n")
    git_app.config["brain_db"] = "memory/brain.db"
    before = git_app.existing_changes_snapshot(include_baseline=True)

    names = {f"memory/brain-training.db{s}" for s in ("", "-journal", "-wal", "-shm")}
    for name in names:
        (git_app.workspace / name).write_bytes(b"training")
    after = git_app.existing_changes_snapshot(include_baseline=True)

    assert names.isdisjoint(after["files"])
    assert after["fingerprint"] == before["fingerprint"]
