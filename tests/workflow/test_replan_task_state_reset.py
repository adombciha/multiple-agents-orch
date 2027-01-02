"""A re-planned task that reuses an old id must not inherit its per-task state."""

import json
from unittest.mock import Mock

from orchestrator.backends import vendor_quota
from orchestrator.cli.owner_actions import (
    _all_available_developer_routes_failed_contract,
)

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
    monkeypatch.setattr(vendor_quota, "backend_available", lambda *args: True)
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


def _replan_many(app, monkeypatch, old_tasks, new_tasks, state_overrides):
    """Run DEVELOPING_PLAN over a multi-task previous plan."""
    app.requirements_path.write_text("requirements", encoding="utf-8")
    app.request_path.write_text("requirements", encoding="utf-8")
    for task in new_tasks:
        for path in task["target_files"]:
            (app.workspace / path).write_text("", encoding="utf-8")
    app.state.update(tasks=old_tasks, **state_overrides)
    plan = {
        "tasks": new_tasks,
        "staffing": {"rd": {"junior": 1}, "qa": {"junior": 1}},
        "acceptance_criteria": [
            {
                "requirement": "fixed",
                "kind": "manual",
                "check": "inspect",
                "task_ids": [task["id"] for task in new_tasks],
            }
        ],
    }
    monkeypatch.setattr(app, "call_manager", Mock(return_value=json.dumps(plan)))
    monkeypatch.setattr(app, "call_agent", Mock(return_value="plan"))
    app.step_developing_plan()


def test_replan_mixed_tasks_preserves_unchanged_dropped_and_global_state(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    keep_pending = _task("keep pending", "keep.py", "T-keep")
    old_completed = {**_task("old done", "old.py", "T-reused"), "status": "completed"}
    dropped = {**_task("dropped fix", "drop.py", "FIX-1"), "status": "pending"}

    per_task = {
        key: {
            "T-keep": value,
            "T-reused": value,
            "FIX-1": value,
        }
        for key, value in PER_TASK_STATE.items()
    }
    global_state = {
        "plan_escalations": 1,
        "code_revisions": 2,
        "failed_model_routes": ["codex/old"],
        "qa_failed_model_routes": ["agy/qa"],
    }

    _replan_many(
        app,
        monkeypatch,
        [{**keep_pending, "status": "pending"}, old_completed, dropped],
        [
            keep_pending,
            _task("new scope", "new.py", "T-reused"),
            _task("brand new", "fresh.py", "T-new"),
        ],
        {**per_task, **global_state},
    )

    assert app.state["state"] == "REVIEWING_PLAN"
    statuses = {task["id"]: task["status"] for task in app.state["tasks"]}
    assert statuses == {
        "T-keep": "pending",
        "T-reused": "pending",
        "T-new": "pending",
    }

    persisted = json.loads(app.state_path.read_text(encoding="utf-8"))
    for state_view in (app.state, persisted):
        for key, value in PER_TASK_STATE.items():
            assert state_view[key]["T-keep"] == value
            assert state_view[key]["FIX-1"] == value
            assert "T-reused" not in state_view[key]
            assert "T-new" not in state_view[key]
        for key, value in global_state.items():
            assert state_view[key] == value

    assert app.revision_task_id("FIX", 1) == "FIX-2"


def test_replan_handles_missing_and_none_per_task_state_dicts(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    keys = list(PER_TASK_STATE)
    for key in keys[:3]:
        app.state.pop(key, None)
    for key in keys[3:]:
        app.state[key] = None

    _replan(
        app,
        monkeypatch,
        {**_task("old", "a.py"), "status": "pending"},
        _task("new", "b.py"),
        {},
    )

    assert app.state["state"] == "REVIEWING_PLAN"
    for key in keys[3:]:
        assert app.state[key] is None


def test_replan_resets_per_task_state_when_complexity_changes_with_same_description(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    old_task = {**_task("same desc", "a.py"), "status": "pending"}
    new_task = {**_task("same desc", "a.py"), "complexity": "complex"}

    _replan(
        app,
        monkeypatch,
        old_task,
        new_task,
        {key: {"task-2": value} for key, value in PER_TASK_STATE.items()},
    )

    assert [key for key in PER_TASK_STATE if "task-2" in app.state[key]] == []


def test_replanned_task_with_reused_id_gets_fresh_developer_call_budget(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    monkeypatch.setattr(vendor_quota, "backend_available", lambda *args: True)
    app.config["role_model_routes"] = {"developer_junior": [["agy", "m"]]}
    app.config["max_developer_calls_per_task"] = 6

    with monkeypatch.context() as ctx:
        _replan(
            app,
            ctx,
            {**_task("old", "a.py"), "status": "pending"},
            _task("new", "b.py"),
            {key: {"task-2": value} for key, value in PER_TASK_STATE.items()},
        )

    call_agy = Mock(return_value="[FILE_START: b.py]\nx = 1\n[FILE_END: b.py]")
    monkeypatch.setattr(app, "call_agy", call_agy)
    monkeypatch.setattr(app, "prepare_implementation", lambda: None)
    app.state["state"] = "IMPLEMENTING"
    app.state["active_task_id"] = "task-2"

    response = app.call_agent("developer_junior", "implement", "system")

    assert "[FILE_START: b.py]" in response
    assert call_agy.call_count == 1
    assert app.state["task_developer_calls"] == {"task-2": 1}


def test_failed_replan_validation_does_not_clear_existing_per_task_state(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    app.requirements_path.write_text("requirements", encoding="utf-8")
    app.request_path.write_text("requirements", encoding="utf-8")
    per_task = {key: {"task-2": value} for key, value in PER_TASK_STATE.items()}
    app.state.update(
        tasks=[{**_task("old", "a.py"), "status": "pending"}],
        plan_escalations=1,
        **per_task,
    )
    bad_plan = {
        "tasks": [_task("new", "missing.py")],
        "staffing": {"rd": {"junior": 1}, "qa": {"junior": 1}},
        "acceptance_criteria": [
            {
                "requirement": "fixed",
                "kind": "manual",
                "check": "inspect",
                "task_ids": ["task-2"],
            }
        ],
    }
    monkeypatch.setattr(app, "call_manager", Mock(return_value=json.dumps(bad_plan)))
    monkeypatch.setattr(app, "call_agent", Mock(return_value="plan"))

    app.step_developing_plan()

    assert app.state["state"] == "WAITING_FOR_OWNER"
    for key, value in PER_TASK_STATE.items():
        assert app.state[key] == {"task-2": value}
