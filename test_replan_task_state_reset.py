"""A re-planned task that reuses an old id must not inherit its per-task state."""

import json
from unittest.mock import Mock

from orchestrator.core import backends
from orchestrator.main import _all_available_developer_routes_failed_contract

PER_TASK_STATE = {
    "task_developer_calls": 6,
    "task_contract_failures": {
        "agy/m": {"count": 1, "signature": "s", "error": "no file blocks"}
    },
    "task_error_signatures": {"s": 2},
    "task_failed_model_routes": ["agy/m"],
    "task_developer_promotions": {"developer_junior": "developer_middle"},
    "task_backend_overrides": "codex",
}


def _task(description, target, task_id="task-2"):
    return {
        "id": task_id,
        "description": description,
        "target_files": [target],
        "complexity": "routine",
        "rd_level": "junior",
        "qa_level": "junior",
    }


def _replan(app, monkeypatch, old_task, new_task, per_task):
    """Run DEVELOPING_PLAN over a previous one-task plan that left per-task state."""
    app.requirements_path.write_text("requirements", encoding="utf-8")
    app.request_path.write_text("requirements", encoding="utf-8")
    for path in new_task["target_files"]:
        (app.workspace / path).write_text("", encoding="utf-8")
    app.state.update(tasks=[old_task], plan_escalations=1, **per_task)
    plan = {
        "tasks": [new_task],
        "staffing": {"rd": {"junior": 1}, "qa": {"junior": 1}},
        "acceptance_criteria": [
            {
                "requirement": "fixed",
                "kind": "manual",
                "check": "inspect",
                "task_ids": [new_task["id"]],
            }
        ],
    }
    monkeypatch.setattr(app, "call_manager", Mock(return_value=json.dumps(plan)))
    monkeypatch.setattr(app, "call_agent", Mock(return_value="plan"))
    app.step_developing_plan()
    assert app.state["state"] == "REVIEWING_PLAN"


def test_replanned_task_with_reused_id_starts_with_clean_per_task_state(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator

    _replan(
        app,
        monkeypatch,
        {**_task("old", "a.py"), "status": "pending"},
        _task("new", "b.py"),
        {key: {"task-2": value} for key, value in PER_TASK_STATE.items()},
    )

    assert [key for key in PER_TASK_STATE if "task-2" in app.state[key]] == []


def test_replan_keeps_per_task_state_for_unchanged_tasks(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    task = _task("same", "a.py", "T-1")

    _replan(
        app,
        monkeypatch,
        {**task, "status": "completed"},
        task,
        {"task_developer_calls": {"T-1": 2}},
    )

    assert app.state["tasks"][0]["status"] == "completed"
    assert app.state["task_developer_calls"] == {"T-1": 2}


def test_replan_does_not_skip_old_contract_failed_route_for_new_task(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    monkeypatch.setattr(backends, "backend_available", lambda *args: True)
    app.config["role_model_routes"] = {"developer_junior": [["agy", "m"]]}
    failures = PER_TASK_STATE["task_contract_failures"]

    _replan(
        app,
        monkeypatch,
        {**_task("old", "a.py"), "status": "pending"},
        _task("new", "b.py"),
        {"task_contract_failures": {"task-2": dict(failures)}},
    )

    assert not _all_available_developer_routes_failed_contract(app, "task-2")
