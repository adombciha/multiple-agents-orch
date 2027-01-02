"""Edge cases of the role memory report (step 6): chronic rules, windows, legacy rows, failures."""

import json
import pathlib
import sqlite3
import sys
from datetime import datetime, timezone
from unittest.mock import Mock

import pytest

from orchestrator.cli import gui_service, gui_view
from orchestrator.cli import main as orchestrator_main
from orchestrator.memory import brain, memory_report, role_memory

RUN = "run-edge"
KEY = "tests/test_b.py::test_y"
JUNIT_OK = ("qa", "junit_status", "", "ok")


@pytest.fixture
def app(initialized_orchestrator, monkeypatch):
    monkeypatch.setattr(
        initialized_orchestrator, "cleanup_worktree", Mock(return_value=True)
    )
    initialized_orchestrator.state.update(run_id=RUN, run_attempt=1)
    return initialized_orchestrator


def close_attempt(app, *events, **state):
    for family, event_type, key, detail in events:
        role_memory.record_event(app, family, event_type, key=key, detail=detail)
    app.state.update(state)
    role_memory.record_outcome(app, app.state, "reject")
    app.state["run_attempt"] = int(app.state["run_attempt"]) + 1
    app.state.pop("tasks", None)
    app.state.pop("workflow_mode", None)


def section(text, title):
    return text.split(f"## {title}")[1].split("## ")[0]


def test_dev_error_key_counts_as_executed_without_junit_status(app):
    dev_error = ("developer", "dev_error", KEY, "")
    close_attempt(app, dev_error)
    close_attempt(app)
    close_attempt(app, dev_error)

    metrics = memory_report.attempt_metrics(app)
    text = memory_report.render(app)

    assert [m["repeated_failures"] for m in metrics] == [0, 0, 1]
    assert KEY in section(text, "Repeated trigger keys")
    assert KEY not in section(text, "Chronic failures")


def test_dev_error_failing_two_attempts_in_a_row_is_repeated(app):
    for _ in range(2):
        close_attempt(app, ("developer", "dev_error", KEY, ""))

    metrics = memory_report.attempt_metrics(app)
    text = memory_report.render(app)

    assert [m["repeated_failures"] for m in metrics] == [0, 1]
    assert KEY in section(text, "Repeated trigger keys")
    assert KEY not in section(text, "Chronic failures")


def test_test_key_skipped_by_an_attempt_without_junit_ok_stays_chronic(app):
    failed = ("qa", "test_failed", KEY, "")
    close_attempt(app, failed, JUNIT_OK)
    close_attempt(app)  # tests did not run: not an executed attempt for KEY
    close_attempt(app, failed, JUNIT_OK)
    close_attempt(app, failed, JUNIT_OK)

    metrics = memory_report.attempt_metrics(app)
    text = memory_report.render(app)

    assert [m["repeated_failures"] for m in metrics] == [0, 0, 0, 0]
    assert KEY in section(text, "Chronic failures")
    assert KEY not in section(text, "Repeated trigger keys")


def test_test_key_failing_twice_around_a_skipped_attempt_is_repeated(app):
    failed = ("qa", "test_failed", KEY, "")
    close_attempt(app, failed, JUNIT_OK)
    close_attempt(app)  # tests did not run: not an executed attempt for KEY
    close_attempt(app, failed, JUNIT_OK)

    metrics = memory_report.attempt_metrics(app)
    text = memory_report.render(app)

    assert [m["repeated_failures"] for m in metrics] == [0, 0, 1]
    assert KEY in section(text, "Repeated trigger keys")
    assert KEY not in section(text, "Chronic failures")


def test_dev_error_failing_three_attempts_in_a_row_is_chronic(app):
    for _ in range(3):
        close_attempt(app, ("developer", "dev_error", KEY, ""))

    metrics = memory_report.attempt_metrics(app)
    text = memory_report.render(app)

    assert [m["repeated_failures"] for m in metrics] == [0, 0, 0]
    assert KEY in section(text, "Chronic failures")
    assert KEY not in section(text, "Repeated trigger keys")


def test_key_failing_once_is_neither_repeated_nor_chronic(app):
    close_attempt(app, ("qa", "test_failed", KEY, ""), JUNIT_OK)
    close_attempt(app, JUNIT_OK)

    text = memory_report.render(app)

    assert KEY not in text
    assert "None" in section(text, "Repeated trigger keys")
    assert "None" in section(text, "Chronic failures")


def test_runs_window_keeps_repeats_judged_on_full_history(app):
    failed = ("qa", "test_failed", KEY, "")
    close_attempt(app, failed, JUNIT_OK)
    close_attempt(app, JUNIT_OK)
    close_attempt(app, failed, JUNIT_OK)

    metrics = memory_report.attempt_metrics(app, runs=1)
    text = memory_report.render(app, runs=1)

    assert [(m["attempt"], m["repeated_failures"]) for m in metrics] == [(3, 1)]
    assert f"{RUN}#3" in text
    assert f"{RUN}#1" not in text
    assert f"{RUN}#2" not in text


def test_empty_history_renders_zero_baseline_and_no_attempts(app):
    text = memory_report.render(app)

    assert text.startswith("# Role memory report")
    assert "0/20" in text
    assert "learned memory off" in text
    assert "No attempts recorded yet." in text
    assert memory_report.attempt_metrics(app) == []


def test_unreadable_brain_db_still_renders_with_zero_baseline(app, monkeypatch, capsys):
    close_attempt(app)

    def broken(_orch):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(brain, "_connect", broken)

    text = memory_report.render(app)

    assert "0/20" in text
    assert "No attempts recorded yet." in text
    assert "disk I/O error" in capsys.readouterr().out


def test_legacy_row_without_task_counts_renders_dash(app):
    brain.write(
        app,
        "INSERT INTO attempts (ai_dir, run_id, attempt, outcome, recorded_at)"
        " VALUES (?,?,?,?,?)",
        (str(app.ai_dir), "old-run", 1, "rejected", 1.0),
    )

    metric = memory_report.attempt_metrics(app)[0]
    row = next(
        line for line in memory_report.render(app).splitlines() if "old-run#1" in line
    )

    assert metric["counted_tasks"] is None
    assert "| - |" in row
    assert "None/" not in row


def test_attempt_without_counted_tasks_renders_dash(app):
    close_attempt(app)

    row = next(
        line for line in memory_report.render(app).splitlines() if f"{RUN}#1" in line
    )

    assert "0/0" not in row
    assert "| - |" in row


def test_other_workspaces_are_not_counted(app):
    brain.write(
        app,
        "INSERT INTO attempts (ai_dir, run_id, attempt, outcome, recorded_at)"
        " VALUES (?,?,?,?,?)",
        ("/elsewhere/.ai-company", "x", 1, "rejected", 1.0),
    )
    close_attempt(app)

    assert role_memory.completed_attempts(app) == 1
    assert [m["run_id"] for m in memory_report.attempt_metrics(app)] == [RUN]
    assert "1/20" in memory_report.render(app)


def test_equal_recorded_at_keeps_insertion_order(app, monkeypatch):
    monkeypatch.setattr(role_memory.time, "time", lambda: 1_700_000_000.0)
    for _ in range(3):
        close_attempt(app)

    assert [m["attempt"] for m in memory_report.attempt_metrics(app)] == [1, 2, 3]


def test_twenty_attempts_turn_learned_memory_on(app):
    for _ in range(20):
        close_attempt(app)

    text = memory_report.render(app)

    assert role_memory.learned_enabled(app) is True
    assert "Learned memory: on (20 attempts recorded)" in text
    assert "Baseline:" not in text


@pytest.mark.parametrize(
    ("value", "expected"), [(True, True), ("yes", False), (1, False)]
)
def test_only_a_true_override_enables_learned_memory(app, value, expected):
    app.config["role_memory_baseline_override"] = value

    assert role_memory.learned_enabled(app) is expected
    assert ("Learned memory: on" in memory_report.render(app)) is expected


def test_plan_events_clear_plan_first_pass(app):
    close_attempt(app, ("manager", "plan_rejected", "", "too broad"))
    close_attempt(app, ("manager", "plan_revised_by_owner", "", "x"))
    close_attempt(app)

    metrics = memory_report.attempt_metrics(app)

    assert [m["plan_first_pass"] for m in metrics] == [False, False, True]


def test_owner_feedback_only_repeats_against_earlier_attempts(app):
    same = ("manager", "owner_feedback", "", "Keep the API stable")
    close_attempt(app, same, same)
    close_attempt(app, ("manager", "owner_feedback", "", "Write docs in Japanese"))

    assert [m["owner_repeats"] for m in memory_report.attempt_metrics(app)] == [0, 0]


def test_backend_calls_split_between_attempts_of_one_run(app, monkeypatch):
    base = 1_700_000_000.0
    clock = iter([base + 10, base + 20])
    monkeypatch.setattr(role_memory.time, "time", lambda: next(clock))

    def stamp(offset):
        return datetime.fromtimestamp(base + offset, timezone.utc).isoformat()

    lines = [
        {"run_id": RUN, "backend": "codex", "timestamp": stamp(5)},
        {"run_id": RUN, "backend": "ollama", "timestamp": stamp(15)},
        {"run_id": RUN, "backend": "ollama", "timestamp": stamp(20)},
        {"run_id": RUN, "backend": "agy", "timestamp": stamp(25)},
        {"backend": "codex", "timestamp": stamp(6)},
    ]
    usage = app.ai_dir / app.config.get("llm_usage_log", "llm_usage.jsonl")
    usage.write_text("\n".join(json.dumps(line) for line in lines), encoding="utf-8")
    role_memory.record_outcome(app, app.state, "reject")
    app.state["run_attempt"] = 2
    role_memory.record_outcome(app, app.state, "reject")

    calls = [m["backend_calls"] for m in memory_report.attempt_metrics(app)]

    assert calls == [{"codex": 1}, {"ollama": 2}]


def test_record_outcome_without_run_id_writes_no_report(app):
    app.state.pop("run_id")

    role_memory.record_outcome(app, app.state, "reject")

    assert not (app.ai_dir / role_memory.MEMORY_REPORT_NAME).exists()


def test_report_write_failure_warns_and_keeps_the_attempt(app, monkeypatch, capsys):
    def refuse(self, *args, **kwargs):
        raise OSError("read-only file system")

    monkeypatch.setattr(pathlib.Path, "write_text", refuse)

    role_memory.record_outcome(app, app.state, "reject")

    assert "read-only file system" in capsys.readouterr().out
    assert role_memory.completed_attempts(app) == 1


def test_brain_report_cli_does_not_write_the_report_file(app, monkeypatch, capsys):
    close_attempt(app)
    close_attempt(app)
    report = app.ai_dir / role_memory.MEMORY_REPORT_NAME
    report.unlink()
    app.save_state()
    monkeypatch.chdir(app.workspace)
    monkeypatch.setattr(
        sys, "argv", ["orchestrator.py", "brain", "report", "--runs", "1"]
    )

    assert (orchestrator_main.main() or 0) == 0
    out = capsys.readouterr().out
    assert f"{RUN}#2" in out
    assert f"{RUN}#1" not in out
    assert not report.exists()


def test_bare_brain_names_the_report_subcommand(app, monkeypatch, capsys):
    app.save_state()
    monkeypatch.chdir(app.workspace)
    monkeypatch.setattr(sys, "argv", ["orchestrator.py", "brain"])

    assert orchestrator_main.main() == 1
    assert "report" in capsys.readouterr().out


def test_gui_page_labels_the_memory_report(app):
    close_attempt(app)
    app.save_state()

    page = gui_view.render_page(gui_service.GuiService(app.workspace).status())

    assert 'data-report="memory"' in page
    assert "記憶報告" in page
