"""Role memory report: metrics, baseline progress, memory_report.md and `brain report` (step 6)."""

import json
import sys
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

import pytest

from orchestrator.cli import gui_service
from orchestrator.cli import main as orchestrator_main
from orchestrator.cli.run_lifecycle import archive_previous_run
from orchestrator.memory import brain, memory_report, role_memory

RUN = "run-1"
KEY = "tests/test_a.py::test_x"
JUNIT_OK = ("qa", "junit_status", "", "ok")


@pytest.fixture
def app(initialized_orchestrator, monkeypatch):
    monkeypatch.setattr(
        initialized_orchestrator, "cleanup_worktree", Mock(return_value=True)
    )
    initialized_orchestrator.state.update(run_id=RUN, run_attempt=1)
    return initialized_orchestrator


def close_attempt(app, *events, **state):
    """Record events for the current attempt, close it with a reject, bump the attempt."""
    for family, event_type, key, detail in events:
        role_memory.record_event(app, family, event_type, key=key, detail=detail)
    app.state.update(state)
    role_memory.record_outcome(app, app.state, "reject")
    app.state["run_attempt"] = int(app.state["run_attempt"]) + 1
    app.state.pop("tasks", None)
    app.state.pop("workflow_mode", None)


def failed(key):
    return ("qa", "test_failed", key, "")


def test_key_failing_in_two_of_three_attempts_counts_once_in_metric_one(app):
    close_attempt(app, failed(KEY), JUNIT_OK)
    close_attempt(app, JUNIT_OK)
    close_attempt(app, failed(KEY), JUNIT_OK)

    metrics = memory_report.attempt_metrics(app)
    text = memory_report.render(app)

    assert [m["repeated_failures"] for m in metrics] == [0, 0, 1]
    repeated = text.split("## Repeated trigger keys")[1].split("## Chronic")[0]
    assert KEY in repeated


def test_key_failing_every_attempt_is_chronic_and_not_counted(app):
    for _ in range(3):
        close_attempt(app, failed(KEY), JUNIT_OK)

    metrics = memory_report.attempt_metrics(app)
    text = memory_report.render(app)

    assert [m["repeated_failures"] for m in metrics] == [0, 0, 0]
    repeated, chronic = text.split("## Repeated trigger keys")[1].split(
        "## Chronic failures"
    )
    assert KEY not in repeated
    assert KEY in chronic


def test_key_failing_two_attempts_in_a_row_is_repeated_not_chronic(app):
    for _ in range(2):
        close_attempt(app, failed(KEY), JUNIT_OK)

    metrics = memory_report.attempt_metrics(app)
    text = memory_report.render(app)

    assert [m["repeated_failures"] for m in metrics] == [0, 1]
    repeated, chronic = text.split("## Repeated trigger keys")[1].split(
        "## Chronic failures"
    )
    assert KEY in repeated
    assert KEY not in chronic.split("## ")[0]


def test_fix_qa_tasks_are_excluded_from_first_pass_share(app):
    tasks = [
        {"id": "T1", "status": "completed", "revisions": 0, "target_files": ["a.py"]},
        {"id": "T2", "status": "completed", "revisions": 2, "target_files": ["b.py"]},
        {
            "id": "FIX-QA-1",
            "status": "completed",
            "revisions": 0,
            "target_files": ["a.py"],
        },
    ]
    close_attempt(app, tasks=tasks)

    rows = brain.read(app, "SELECT first_pass_tasks, counted_tasks FROM attempts")
    metric = memory_report.attempt_metrics(app)[0]

    assert rows == [(1, 2)]
    assert (metric["first_pass_tasks"], metric["counted_tasks"]) == (1, 2)
    assert "1/2" in memory_report.render(app)


def test_owner_feedback_differing_only_in_punctuation_counts_as_repeat(app):
    close_attempt(app, ("manager", "owner_feedback", "", "Use UTC times."))
    close_attempt(app, ("manager", "owner_feedback", "", "use utc times"))

    metrics = memory_report.attempt_metrics(app)

    assert [m["owner_repeats"] for m in metrics] == [0, 1]


def test_baseline_progress_shows_n_of_20_and_skips_research(app):
    close_attempt(app)
    close_attempt(app, workflow_mode="research")
    close_attempt(app)

    assert role_memory.completed_attempts(app) == 2
    assert "2/20" in memory_report.render(app)
    assert role_memory.learned_enabled(app) is False
    app.config["role_memory_baseline_override"] = True
    assert role_memory.learned_enabled(app) is True


def test_record_outcome_writes_memory_report(app):
    close_attempt(app)

    text = (app.ai_dir / "memory_report.md").read_text(encoding="utf-8")

    assert "Role memory report" in text


def test_gui_status_reports_include_memory(app):
    close_attempt(app)

    reports = gui_service.GuiService(app.workspace).status()["reports"]

    assert "Role memory report" in reports["memory"]


def test_memory_report_survives_starting_a_new_run(app):
    app.state.update(state="FAILED")
    app.save_state()

    assert archive_previous_run(app) is True
    app.clear_run_artifacts()

    text = (app.ai_dir / "memory_report.md").read_text(encoding="utf-8")
    assert "1/20" in text


@pytest.mark.parametrize(
    ("argv", "code"),
    [
        (["brain", "report"], 0),
        (["brain", "report", "--runs", "0"], 1),
        (["brain"], 1),
    ],
)
def test_brain_report_cli_prints_report_and_rejects_zero_runs(
    app, monkeypatch, capsys, argv, code
):
    close_attempt(app)
    app.save_state()
    monkeypatch.chdir(app.workspace)
    monkeypatch.setattr(sys, "argv", ["orchestrator.py", *argv])

    assert (orchestrator_main.main() or 0) == code
    if code == 0:
        assert "Role memory report" in capsys.readouterr().out


def test_backend_calls_are_counted_per_attempt(app):
    now = datetime.now(timezone.utc)
    lines = [
        {
            "run_id": RUN,
            "backend": backend,
            "timestamp": (now - timedelta(seconds=n)).isoformat(),
        }
        for n, backend in ((2, "codex"), (1, "ollama"))
    ]
    lines.append({"run_id": "other", "backend": "agy", "timestamp": now.isoformat()})
    lines.append({"run_id": RUN, "backend": "agy", "timestamp": "not a time"})
    usage = app.ai_dir / app.config.get("llm_usage_log", "llm_usage.jsonl")
    usage.write_text("\n".join(json.dumps(line) for line in lines), encoding="utf-8")
    close_attempt(app)

    metric = memory_report.attempt_metrics(app)[0]

    assert metric["backend_calls"] == {"codex": 1, "ollama": 1}
