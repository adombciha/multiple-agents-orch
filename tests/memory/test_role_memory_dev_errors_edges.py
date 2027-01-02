"""Edge cases for Developer dev_error role memory events and the normalized error key."""

from __future__ import annotations

import sqlite3
from unittest.mock import Mock

import pytest

from orchestrator.core.errors import developer_error_key, developer_error_signature
from orchestrator.memory import brain, role_memory

ROW_SQL = (
    "SELECT run_id, attempt, family, event_type, key, files, detail"
    " FROM memory_events ORDER BY seq"
)


@pytest.fixture
def dev_app(implementation_app, monkeypatch):
    app = implementation_app
    app.state["run_id"] = "run-7"
    app.config["max_revisions"] = 10
    monkeypatch.setattr(app, "escalate_developer_backend", Mock())
    monkeypatch.setattr(app, "maybe_hire_vendor", Mock())
    return app


def _events(app):
    return brain.read(
        app, "SELECT event_type, key, files FROM memory_events ORDER BY seq"
    )


@pytest.mark.parametrize(
    "first,second",
    [
        ('Cannot import `foo` from "pkg.mod"', 'Cannot import `bar` from "other"'),
        (r"File C:\proj\src\a.py missing", r"File D:\work\b.py missing"),
        ("File ~/x/y.txt missing", "File ./other/dir/z.json missing"),
        ("Bad value 'x y' in config.toml", "Bad value 'zz' in settings.yaml"),
    ],
)
def test_key_ignores_quotes_backticks_and_unix_or_windows_paths(first, second):
    assert developer_error_key(first) == developer_error_key(second)
    assert developer_error_signature(first) == developer_error_signature(second)


def test_key_follows_the_planned_normalization():
    assert (
        developer_error_key("SyntaxError in app.py at line 3")
        == "SyntaxError in at line"
    )
    assert (
        developer_error_key('Cannot import `x` from "y"') == 'Cannot import "" from ""'
    )
    assert developer_error_key("") == ""
    assert developer_error_key("\n\nlater line") == ""


def test_key_is_truncated_after_digits_are_removed():
    text = "E" + "1" * 300 + " real words" * 20
    key = developer_error_key(text)
    assert len(key) <= 120
    assert key.startswith("E real words")


def test_different_errors_keep_different_signatures():
    assert developer_error_signature(
        "OLD text did not match."
    ) != developer_error_signature("Invalid Python syntax in new content.")


def test_event_row_has_developer_family_run_attempt_and_empty_detail(dev_app):
    dev_app.state["run_attempt"] = 3
    task = {"id": "T9", "target_files": ["a.py"], "revisions": 0}
    error = "SyntaxError in a.py at line 4\nTraceback detail"

    seq = role_memory.record_task_error(dev_app, task, error)

    assert isinstance(seq, int)
    assert brain.read(dev_app, ROW_SQL) == [
        ("run-7", 3, "developer", "dev_error", "SyntaxError in at line", '["a.py"]', "")
    ]


def test_task_without_target_files_records_empty_files(dev_app):
    dev_app.developer.retry_task_or_pause({"id": "T2", "revisions": 0}, "boom")
    dev_app.developer.retry_task_or_pause(
        {"id": "T3", "target_files": None, "revisions": 0}, "boom"
    )

    assert _events(dev_app) == [
        ("dev_error", "boom", "[]"),
        ("dev_error", "boom", "[]"),
    ]


def test_empty_error_is_still_recorded(dev_app):
    task = {"id": "T1", "target_files": ["app.py"], "revisions": 0}

    dev_app.developer.retry_task_or_pause(task, "")

    assert _events(dev_app) == [("dev_error", "", '["app.py"]')]
    assert task["revisions"] == 1


def test_routes_failed_skip_only_applies_to_the_prefix(dev_app):
    task = {"id": "T1", "target_files": ["app.py"], "revisions": 0}

    assert (
        role_memory.record_task_error(
            dev_app, task, "All configured routes failed for developer_junior: x"
        )
        is None
    )
    assert _events(dev_app) == []

    error = "Task T1 failed: All configured routes failed for developer_junior"
    assert role_memory.record_task_error(dev_app, task, error) is not None
    assert _events(dev_app) == [("dev_error", developer_error_key(error), '["app.py"]')]


@pytest.mark.parametrize(
    "errors",
    [
        [
            "SyntaxError in app.py near 'foo'",
            "SyntaxError in src/lib/util.py near 'bar'",
            r"SyntaxError in C:\repo\x.py near `baz`",
        ],
        [
            "OLD text did not match.\nexpected: a",
            "OLD text did not match.\nexpected: b",
            "OLD text did not match.\nsomething else entirely",
        ],
    ],
)
def test_repeat_detection_uses_normalized_first_line(dev_app, monkeypatch, errors):
    replan = Mock()
    monkeypatch.setattr(dev_app, "escalate_to_replan_or_pause", replan)
    task = dev_app.state["tasks"][0]

    for error in errors:
        dev_app.developer.retry_task_or_pause(task, error)

    replan.assert_called_once()
    assert task["revisions"] == 2
    assert len({key for _, key, _ in _events(dev_app)}) == 1
    assert len(_events(dev_app)) == 3


def test_different_first_lines_do_not_escalate(dev_app, monkeypatch):
    replan = Mock()
    monkeypatch.setattr(dev_app, "escalate_to_replan_or_pause", replan)
    task = dev_app.state["tasks"][0]

    for error in (
        "OLD text did not match.",
        "Invalid Python syntax in new content.",
        "Task T1 produced incomplete file changes.",
    ):
        dev_app.developer.retry_task_or_pause(task, error)

    replan.assert_not_called()
    assert task["revisions"] == 3
    assert len({key for _, key, _ in _events(dev_app)}) == 3


def test_brain_write_failure_does_not_stop_the_retry(dev_app, monkeypatch):
    monkeypatch.setattr(
        brain, "_connect", Mock(side_effect=sqlite3.OperationalError("disk I/O error"))
    )
    task = dev_app.state["tasks"][0]

    assert role_memory.record_task_error(dev_app, task, "boom") is None
    dev_app.developer.retry_task_or_pause(task, "boom")

    assert task["revisions"] == 1
    assert task["last_error"] == "boom"
    assert dev_app.state["state"] == "IMPLEMENTING"
