"""Edge cases for role memory step 13: first routes, deliveries and task_result."""

import json
from unittest.mock import Mock

import pytest

from orchestrator.backends import backends, model_router, ollama_client
from orchestrator.memory import role_memory
from orchestrator.roles.task_planning import _carry_over_task_state
from tests.memory.test_role_memory_task_results import (
    DELIVERY,
    FIRST,
    REPLY,
    RUN,
    call,
    detail,
    record,
    results,
    set_task,
)


@pytest.fixture
def app(initialized_orchestrator, monkeypatch):
    app = initialized_orchestrator
    monkeypatch.setattr(app, "cleanup_worktree", Mock(return_value=True))
    app.state.update(
        run_id=RUN, run_attempt=1, state="IMPLEMENTING", active_task_id="T1"
    )
    return app


@pytest.fixture
def routed(app, monkeypatch):
    """Route through the real call path; only the provider functions are fake."""
    monkeypatch.setattr(
        ollama_client, "ollama_auto_candidates", Mock(return_value=["qwen3:8b"])
    )
    monkeypatch.setattr(
        model_router, "route_ollama_model_with_router", Mock(return_value=None)
    )
    monkeypatch.setattr(ollama_client, "call_ollama", Mock(return_value=REPLY))
    monkeypatch.setattr(backends, "call_agy", Mock(return_value=REPLY))
    app.config["role_model_routes"] = {
        "developer_junior": [["ollama", "auto"], ["agy", "gemini-x"]]
    }
    return app


def test_agy_delivery_records_the_resolved_cloud_model(app):
    def callback():
        app._resolved_cloud_model = "gemini-resolved"
        return "ok"

    app._call_with_usage("developer_middle", "agy", "auto", "p", None, callback)

    assert app.state["task_deliveries"]["T1"] == [
        RUN,
        "developer_middle",
        "agy",
        "gemini-resolved",
    ]


def test_ollama_delivery_ignores_a_stale_resolved_cloud_model(app):
    app._resolved_cloud_model = "gpt-stale"

    app._call_with_usage(
        "developer_junior", "ollama", "qwen3:8b", "p", None, lambda: "ok"
    )

    assert app.state["task_deliveries"]["T1"][3] == "qwen3:8b"


def test_failed_call_records_no_delivery(app):
    def callback():
        raise RuntimeError("model down")

    with pytest.raises(RuntimeError, match="model down"):
        app._call_with_usage(
            "developer_junior", "ollama", "qwen3:8b", "p", None, callback
        )

    assert "T1" not in (app.state.get("task_deliveries") or {})


def test_retry_in_the_same_run_keeps_the_first_route_time(routed, monkeypatch):
    call(routed)
    first = list(routed.state["task_first_routes"]["T1"])

    call(routed)

    assert routed.state["task_first_routes"]["T1"] == first


def test_no_first_route_when_no_route_is_left(routed, monkeypatch):
    monkeypatch.setattr(ollama_client, "ollama_auto_candidates", Mock(return_value=[]))
    routed.config["role_model_routes"]["developer_junior"] = [["ollama", "auto"]]

    with pytest.raises(RuntimeError):
        call(routed)

    assert "T1" not in (routed.state.get("task_first_routes") or {})


def test_each_routed_task_gets_its_own_result(app):
    set_task(app)
    app.state["tasks"] += [
        {"id": "T2", "status": "failed", "target_files": ["b.py"]},
        {"id": "T3", "status": "pending", "target_files": ["c.py"]},
    ]
    app.state["task_first_routes"]["T2"] = [RUN, "developer_senior", "agy", "g", 5]

    record(app)

    rows = results(app)
    assert [(row[1], json.loads(row[2])) for row in rows] == [
        ("T1", ["a.py"]),
        ("T2", ["b.py"]),
    ]
    second = json.loads(rows[1][3])
    assert second["status"] == "failed"
    assert second["first_route"] == ["developer_senior", "agy", "g", 5]
    assert [second[k] for k in ("role", "backend", "model")] == [None] * 3


@pytest.mark.parametrize("delivery", ["bad", [RUN, "developer_junior"], None])
def test_malformed_delivery_reads_as_no_delivery(app, delivery):
    set_task(app)
    app.state["task_deliveries"] = {"T1": delivery}

    record(app)

    assert [detail(app)[k] for k in ("role", "backend", "model")] == [None] * 3


def test_task_result_is_written_for_a_failed_attempt(app):
    set_task(app, status="failed")

    record(app, reason="failed")

    assert detail(app)["status"] == "failed"


@pytest.mark.parametrize("task_id", ["FIX-REV-2", "HUMAN-REVIEW-1", "T9"])
def test_fix_task_follows_the_fix_prefixes(app, task_id):
    set_task(app, task_id)

    record(app)

    assert detail(app)["fix_task"] is task_id.startswith(("FIX-", "HUMAN-"))


def test_record_event_uses_the_given_state_for_run_and_attempt(app):
    role_memory.record_event(
        app,
        "developer",
        "task_result",
        key="T1",
        state={"run_id": "run-other", "run_attempt": 4},
    )

    assert [row[4:] for row in results(app)] == [("run-other", 4)]


def test_record_event_without_a_run_in_the_given_state_writes_nothing(app):
    assert role_memory.record_event(app, "developer", "x", state={}) is None


def test_new_task_reusing_an_id_drops_its_first_route_and_delivery(app):
    set_task(app)
    new_tasks = [{"id": "T1", "description": "something else"}]

    _carry_over_task_state(app.state, new_tasks, lambda t: t.get("description"))

    assert "T1" not in app.state["task_first_routes"]
    assert "T1" not in app.state["task_deliveries"]


def test_revision_ids_skip_ids_only_seen_in_first_routes(app):
    app.state["tasks"] = []
    app.state["code_revisions"] = 1
    app.state["task_first_routes"] = {"FIX-QA-1": list(FIRST)}
    app.state["task_deliveries"] = {"FIX-QA-2": list(DELIVERY)}

    assert app.revision_task_id("FIX-QA") == "FIX-QA-3"
