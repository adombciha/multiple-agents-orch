"""Role memory step 13: each task's first route and delivery, recorded as task_result."""

import json
import time
from unittest.mock import Mock

import pytest

from orchestrator.backends import backends, model_router, ollama_client
from orchestrator.cli.run_lifecycle import archive_previous_run, clear_run_state
from orchestrator.memory import brain, role_memory
from tests.workflow.test_orchestrator import approve_test_implementation

RUN = "run-1"
REPLY = "[FILE_START: a.py]\nx = 1\n[FILE_END: a.py]"
FIRST = [RUN, "developer_junior", "ollama", "qwen3:8b", 1000.7]
DELIVERY = [RUN, "developer_junior", "ollama", "qwen3:8b"]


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
        role: [["ollama", "auto"], ["agy", "gemini-x"]]
        for role in ("developer_junior", "developer_middle", "reviewer")
    }
    return app


def set_task(app, task_id="T1", **extra):
    task = {
        "id": task_id,
        "description": "edit a.py",
        "status": "completed",
        "target_files": ["a.py"],
        "rd_level": "junior",
        "complexity": "routine",
        **extra,
    }
    app.state["tasks"] = [task]
    app.state["task_first_routes"] = {task_id: list(FIRST)}
    app.state["task_deliveries"] = {task_id: list(DELIVERY)}


def results(app):
    return brain.read(
        app,
        "SELECT family, key, files, detail, run_id, attempt FROM memory_events"
        " WHERE event_type = 'task_result' ORDER BY seq",
    )


def detail(app):
    rows = results(app)
    assert len(rows) == 1
    return json.loads(rows[0][3])


def record(app, reason="reset"):
    role_memory.record_outcome(app, app.state, reason)


def call(app, role="developer_junior"):
    return app.call_role_model_routes(role, "implement a.py")


# --- task_deliveries and _actual_model ---


def test_delivery_records_task_role_backend_and_actual_model(app):
    app._call_with_usage(
        "developer_junior", "ollama", "qwen3:8b", "p", None, lambda: "ok"
    )

    assert app.state["task_deliveries"]["T1"] == DELIVERY


def test_codex_delivery_records_resolved_model(app):
    def callback():
        app._resolved_cloud_model = "gpt-x"
        return "ok"

    app._call_with_usage("developer_junior", "codex", "auto", "p", None, callback)

    assert app.state["task_deliveries"]["T1"][3] == "gpt-x"


@pytest.mark.parametrize(
    "role, task_id", [("reviewer", "T1"), ("developer_junior", None)]
)
def test_non_developer_or_no_active_task_records_no_delivery(app, role, task_id):
    app.state["active_task_id"] = task_id

    app._call_with_usage(role, "ollama", "qwen3:8b", "p", None, lambda: "ok")

    assert "task_deliveries" not in app.state


# --- first_route ---


def first_route(app, task_id="T1"):
    return app.state["task_first_routes"][task_id]


def test_first_route_keeps_the_original_role_after_escalation(routed):
    call(routed)
    call(routed, "developer_middle")

    assert first_route(routed)[:4] == DELIVERY
    assert routed.state["task_deliveries"]["T1"][1] == "developer_middle"


def test_first_route_keeps_the_original_backend_after_firefighting(routed):
    call(routed)
    routed.state["task_backend_overrides"] = {"T1": "agy"}
    call(routed)

    assert first_route(routed)[2] == "ollama"
    assert routed.state["task_deliveries"]["T1"][2] == "agy"


def test_first_route_follows_the_router_order(routed, monkeypatch):
    monkeypatch.setattr(
        model_router,
        "route_ollama_model_with_router",
        lambda app, role, options, *a, **k: (
            ["ollama", "agy"] if "agy" in options else None
        ),
    )
    routed.config["role_model_routes"]["developer_junior"].reverse()

    call(routed)

    assert first_route(routed)[2] == "ollama"


def test_first_route_stays_on_the_quota_cooled_backend(routed):
    routed.config["role_model_routes"]["developer_junior"].reverse()
    routed.state["quota_exhausted_backends"] = {"agy": time.time() + 3600}

    call(routed)

    assert first_route(routed)[2] == "agy"
    assert routed.state["task_deliveries"]["T1"][2] == "ollama"


def test_first_route_from_a_previous_run_is_overwritten(routed):
    routed.state["task_first_routes"] = {
        "T1": ["run-0", "developer_senior", "agy", "old", 1.0]
    }

    call(routed)

    assert first_route(routed)[:4] == DELIVERY


@pytest.mark.parametrize(
    "role, task_id", [("reviewer", "T1"), ("developer_junior", None)]
)
def test_no_first_route_without_a_developer_task(routed, role, task_id):
    routed.state["active_task_id"] = task_id

    call(routed, role)

    assert not routed.state.get("task_first_routes")


def test_split_subtasks_inherit_the_first_route(app, monkeypatch):
    app.requirements_path.write_text("requirements", encoding="utf-8")
    app.plan_path.write_text("plan", encoding="utf-8")
    set_task(
        app,
        "FIX-REV-1",
        status="pending",
        rd_level="middle",
        qa_level="junior",
        target_files=["a.py", "b.py"],
    )
    app.state["staffing"] = {"rd": {"middle": 1}, "qa": {"junior": 1}}
    app.config["backends"]["developer_middle"] = "ollama"
    monkeypatch.setattr(
        app,
        "call_agent",
        Mock(
            side_effect=[REPLY, "[FILE_START: b.py]\ny = 1\n[FILE_END: b.py]"],
        ),
    )
    approve_test_implementation(app)

    app.step_implementing()

    ids = [task["id"] for task in app.state["tasks"]]
    assert ids == ["FIX-REV-1-1", "FIX-REV-1-2"]
    assert app.state["task_first_routes"] == {task_id: FIRST for task_id in ids}


# --- task_result at the outcome ---


def test_first_pass_task_records_one_task_result(app):
    set_task(app)
    app.state["task_developer_promotions"] = {"T1": {}}

    record(app)

    family, key, files, *_ = results(app)[0]
    assert (family, key, json.loads(files)) == ("developer", "T1", ["a.py"])
    assert detail(app) == {
        "status": "completed",
        "planned_level": "junior",
        "complexity": "routine",
        "first_route": ["developer_junior", "ollama", "qwen3:8b", 1000],
        "role": "developer_junior",
        "backend": "ollama",
        "model": "qwen3:8b",
        "escalated": False,
        "firefighted": False,
        "revisions": 0,
        "fix_task": False,
    }


@pytest.mark.parametrize(
    "key, value, flag",
    [
        (
            "task_developer_promotions",
            {"developer_junior": "developer_middle"},
            "escalated",
        ),
        ("task_backend_overrides", "agy", "firefighted"),
    ],
)
def test_task_result_flags_escalation_and_firefighting(app, key, value, flag):
    set_task(app)
    app.state[key] = {"T1": value}

    record(app)

    assert detail(app)[flag] is True


def test_task_result_marks_fix_tasks(app):
    set_task(app, "FIX-QA-1", revisions=2)

    record(app)

    assert (detail(app)["fix_task"], detail(app)["revisions"]) == (True, 2)


def test_unfinished_task_is_still_recorded(app):
    set_task(app, status="pending")

    record(app)

    assert detail(app)["status"] == "pending"


def test_delivery_from_a_previous_run_is_not_counted(app):
    set_task(app)
    app.state["task_deliveries"]["T1"][0] = "run-0"

    record(app)

    assert [detail(app)[k] for k in ("role", "backend", "model")] == [None] * 3


@pytest.mark.parametrize(
    "record_value",
    [None, ["run-0", *FIRST[1:]], "bad", [RUN], {"run": RUN}],
)
def test_task_without_a_first_route_of_this_run_records_nothing(app, record_value):
    set_task(app)
    app.state["task_first_routes"] = {"T1": record_value}
    app.state["tasks"].append("not a task")

    record(app)

    assert results(app) == []


def test_repeated_outcome_records_the_task_once(app):
    set_task(app)

    record(app)
    record(app)

    assert len(results(app)) == 1


def test_reset_records_the_result_before_dropping_the_task_records(app):
    set_task(app)

    clear_run_state(app, "PLANNING", reason="reset")

    assert "task_deliveries" not in app.state
    assert "task_first_routes" not in app.state
    assert detail(app)["backend"] == "ollama"
    assert brain.read(app, "SELECT run_id, outcome FROM attempts") == [
        (RUN, "abandoned")
    ]


def test_archiving_attributes_the_result_to_the_previous_run(app):
    set_task(app)
    previous = {
        **app.state,
        "state": "FAILED",
        "run_id": "run-old",
        "run_attempt": 3,
        "task_first_routes": {"T1": ["run-old", *FIRST[1:]]},
    }
    app.state_path.write_text(json.dumps(previous), encoding="utf-8")
    app.state = {**app.state, "run_id": "run-new", "run_attempt": 1}

    assert archive_previous_run(app) is True

    assert [row[4:] for row in results(app)] == [("run-old", 3)]


def test_task_result_does_not_make_an_idle_expertise_judged(app):
    set_task(app)
    memory_id = brain.write(
        app,
        "INSERT INTO role_memories (family, kind, content, status, source,"
        " created_at, updated_at)"
        " VALUES ('developer', 'expertise', 'e', 'trial', 'retro', 1, 1)",
    )
    brain.write(
        app,
        "INSERT INTO memory_injections (ai_dir, run_id, attempt, memory_id, first_seq)"
        " VALUES (?, ?, 1, ?, 0)",
        (str(app.ai_dir), RUN, memory_id),
    )

    record(app)

    assert len(results(app)) == 1
    assert brain.read(
        app, "SELECT injected_attempts, helped, not_helped FROM role_memories"
    ) == [(1, 0, 0)]


def test_long_model_name_is_truncated_and_detail_stays_valid_json(app):
    set_task(app)
    app.state["task_first_routes"]["T1"][3] = "m" * 200
    app.state["task_deliveries"]["T1"][3] = "m" * 200

    record(app)

    assert len(results(app)[0][3]) <= role_memory.MAX_DETAIL_CHARS
    assert detail(app)["model"] == "m" * 80
    assert detail(app)["first_route"][2] == "m" * 80
