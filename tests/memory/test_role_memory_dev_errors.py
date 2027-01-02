"""Developer retries record dev_error role memory events keyed by a normalized error."""

from __future__ import annotations

import json
from unittest.mock import Mock

import pytest

from orchestrator.core.errors import developer_error_key, developer_error_signature
from orchestrator.memory import brain, role_memory

EVENTS_SQL = "SELECT event_type, key, files FROM memory_events ORDER BY seq"


@pytest.fixture
def dev_app(implementation_app, monkeypatch):
    app = implementation_app
    app.state["run_id"] = "run-1"
    monkeypatch.setattr(app, "escalate_developer_backend", Mock())
    monkeypatch.setattr(app, "maybe_hire_vendor", Mock())
    return app


def _events(app):
    return brain.read(app, EVENTS_SQL)


def test_error_key_ignores_digits_paths_and_quoted_text():
    a = "SyntaxError in app.py at line 3"
    b = "SyntaxError in src/lib/util.py at line 97"
    assert developer_error_key(a) == developer_error_key(b)
    assert developer_error_signature(a) == developer_error_signature(b)
    c = "NameError: name 'foo' is not defined"
    d = "NameError: name 'bar' is not defined"
    assert developer_error_key(c) == developer_error_key(d)
    assert developer_error_signature(c) == developer_error_signature(d)


def test_error_key_uses_first_line_and_keeps_contractions():
    assert developer_error_key("Boom happened\ntrace A") == developer_error_key(
        "Boom happened\nother trace B"
    )
    assert developer_error_key("I don't know, won't work") == "I don't know, won't work"
    assert len(developer_error_key("word " * 100)) <= 120


def test_different_errors_keep_different_keys():
    assert developer_error_key("OLD text did not match.") != developer_error_key(
        "Invalid Python syntax in new content."
    )


def test_routes_failed_error_records_no_event(dev_app):
    app = dev_app
    task = app.state["tasks"][0]
    error = "All configured routes failed for developer_senior: codex: 429"

    app.developer.retry_task_or_pause(task, error)

    assert _events(app) == []
    assert task["revisions"] == 1


def test_incomplete_file_changes_records_dev_error_with_target_files(dev_app):
    app = dev_app
    task = {"id": "T1", "target_files": ["app.py", "lib/util.py"], "revisions": 0}
    error = "Task T1 produced incomplete file changes."

    app.developer.retry_task_or_pause(task, error)

    assert _events(app) == [
        ("dev_error", developer_error_key(error), json.dumps(["app.py", "lib/util.py"]))
    ]


def test_step_implementing_failure_records_dev_error(dev_app, monkeypatch):
    app = dev_app
    app.record_implementation_approval("approve")
    reply = "[FILE_START: other.py]\nVALUE = 1\n[FILE_END: other.py]"
    monkeypatch.setattr(app, "call_agent", Mock(return_value=reply))

    app.step_implementing()

    events = _events(app)
    assert len(events) == 1
    assert events[0][0] == "dev_error"
    assert events[0][2] == json.dumps(["app.py"])


def test_step_implementing_success_records_task_completed(dev_app, monkeypatch):
    app = dev_app
    app.record_implementation_approval("approve")
    reply = "[FILE_START: app.py]\nVALUE = 1\n[FILE_END: app.py]"
    monkeypatch.setattr(app, "call_agent", Mock(return_value=reply))

    app.step_implementing()

    assert app.state["state"] == "TESTING"
    assert _events(app) == [("task_completed", "T1", json.dumps(["app.py"]))]


def test_step_implementing_retry_success_still_records_task_completed(
    dev_app, monkeypatch
):
    app = dev_app
    app.record_implementation_approval("approve")
    app.state["tasks"][0]["revisions"] = 1
    reply = "[FILE_START: app.py]\nVALUE = 1\n[FILE_END: app.py]"
    monkeypatch.setattr(app, "call_agent", Mock(return_value=reply))

    app.step_implementing()

    assert app.state["tasks"][0]["status"] == "completed"
    assert _events(app) == [("task_completed", "T1", json.dumps(["app.py"]))]


def test_third_repeated_error_is_recorded_before_replan(dev_app, monkeypatch):
    app = dev_app
    app.config["max_revisions"] = 10
    replan = Mock()
    monkeypatch.setattr(app, "escalate_to_replan_or_pause", replan)
    task = app.state["tasks"][0]

    for line in (12, 97, 143):
        app.developer.retry_task_or_pause(
            task, f"OLD text did not match at line {line}."
        )

    events = _events(app)
    assert [event[0] for event in events] == ["dev_error"] * 3
    assert len({event[1] for event in events}) == 1
    replan.assert_called_once()


def test_no_run_id_records_nothing(dev_app):
    app = dev_app
    app.state.pop("run_id")

    assert role_memory.record_task_error(app, {"id": "T1"}, "boom") is None
    assert _events(app) == []


def test_developer_no_longer_writes_lesson(dev_app, monkeypatch):
    remember = Mock()
    monkeypatch.setattr("orchestrator.memory.brain.remember", remember)

    dev_app.developer.retry_task_or_pause(dev_app.state["tasks"][0], "SyntaxError")

    remember.assert_not_called()
