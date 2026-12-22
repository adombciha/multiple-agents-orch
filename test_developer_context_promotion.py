"""A Developer input that fits no route's context promotes the task for free."""

import json
from unittest.mock import Mock

import pytest

from orchestrator.core import backends, cloud_routing, role_memory
from orchestrator.core import state as state_mod
from orchestrator.core.errors import LocalReviewRefused
from orchestrator.main import apply_continue

BIG_DESCRIPTION = "Implement app.py " + "x" * 30000


def _setup(app, monkeypatch, level, routes, candidates=("m1:8b", "m2:8b")):
    app.config["ollama_router_enabled"] = False
    app.config["ollama_num_ctx"] = 4096
    app.config["role_model_routes"][f"developer_{level}"] = routes
    for path in (app.request_path, app.requirements_path, app.plan_path):
        path.write_text("Only modify app.py.")
    app.state["tasks"][0].update(
        description=BIG_DESCRIPTION, rd_level=level, status="pending"
    )
    worker = f"rd-{level}-1"
    monkeypatch.setattr(
        app,
        "allocate_workers",
        Mock(return_value=([(worker, level)], {"T1": worker})),
    )
    monkeypatch.setattr(
        backends, "ollama_auto_candidates", lambda *a, **k: list(candidates)
    )
    post = Mock(side_effect=AssertionError("inference must not run"))
    monkeypatch.setattr(backends, "ollama_post", post)
    app.record_implementation_approval("approve")
    return post


def test_context_overflow_on_every_local_route_promotes_without_score_or_revision(
    implementation_app, monkeypatch
):
    app = implementation_app
    post = _setup(app, monkeypatch, "junior", [["ollama", "auto"]])

    app.step_implementing()

    task = app.state["tasks"][0]
    assert app.state["state"] == "IMPLEMENTING"
    assert post.call_count == 0
    assert "revisions" not in task and "last_error" not in task
    assert not app.state.get("last_developer_error")
    assert app.config["worker_weights"]["rd"]["junior"] == 1.0
    assert app.state["task_developer_promotions"]["T1"] == {
        "developer_junior": "developer_middle"
    }
    promotion = task["context_promotions"][0]
    assert promotion["from"] == "developer_junior"
    assert promotion["to"] == "developer_middle"
    assert "tokens" in promotion["reason"] and "(4096)" in promotion["reason"]
    assert app.state.get("task_developer_calls", {}).get("T1", 0) == 0
    assert app.state.get("task_error_signatures", {}).get("T1", {}) == {}


def test_context_overflow_at_the_top_tier_pauses_with_tokens_and_budget(
    implementation_app, monkeypatch
):
    app = implementation_app
    post = _setup(app, monkeypatch, "senior", [["ollama", "auto"]])
    before = app.config["worker_weights"]["rd"]["senior"]

    app.step_implementing()

    task = app.state["tasks"][0]
    assert app.state["state"] == "WAITING_FOR_OWNER"
    details = app.state["human_review_details"]
    assert "tokens" in details and "(4096)" in details
    assert "revisions" not in task and "context_promotions" not in task
    assert app.config["worker_weights"]["rd"]["senior"] == before
    assert post.call_count == 0


def _mixed_routes(app, monkeypatch):
    post = _setup(
        app,
        monkeypatch,
        "junior",
        [["ollama", "auto"], ["codex", "auto"]],
        candidates=("m1:8b",),
    )
    return post


def test_one_context_overflow_and_one_real_failure_keep_the_penalty(
    implementation_app, monkeypatch
):
    app = implementation_app
    _mixed_routes(app, monkeypatch)
    monkeypatch.setattr(
        app, "call_codex", Mock(side_effect=RuntimeError("codex crashed"))
    )

    app.step_implementing()

    task = app.state["tasks"][0]
    assert task["revisions"] == 1
    assert "codex crashed" in task["last_error"]
    assert app.config["worker_weights"]["rd"]["junior"] < 1.0
    assert "context_promotions" not in task
    assert app.state["task_developer_calls"]["T1"] == 1


def test_skipped_cloud_route_plus_context_overflow_is_not_context_only(
    implementation_app, monkeypatch
):
    app = implementation_app
    _mixed_routes(app, monkeypatch)
    backends.mark_backend_quota_exhausted(app, "codex")

    app.step_implementing()

    task = app.state["tasks"][0]
    assert task["revisions"] == 1
    assert "context_promotions" not in task


def test_call_role_model_routes_raises_input_context_exceeded_only_when_every_route_overflowed(
    implementation_app, monkeypatch
):
    app = implementation_app
    _setup(app, monkeypatch, "junior", [["ollama", "auto"]])

    with pytest.raises(backends.InputContextExceeded) as only_context:
        app.call_role_model_routes("developer_junior", BIG_DESCRIPTION)
    assert str(only_context.value).startswith(
        "All configured routes failed for developer_junior"
    )

    app.config["role_model_routes"]["developer_junior"] = [
        ["ollama", "auto"],
        ["codex", "auto"],
    ]
    monkeypatch.setattr(
        app, "call_codex", Mock(side_effect=RuntimeError("codex crashed"))
    )
    with pytest.raises(RuntimeError) as mixed:
        app.call_role_model_routes("developer_junior", BIG_DESCRIPTION)
    assert not isinstance(mixed.value, backends.InputContextExceeded)


def test_context_promotion_is_bounded_through_senior_and_resumable_with_continue(
    implementation_app, monkeypatch
):
    app = implementation_app
    post = _setup(app, monkeypatch, "junior", [["ollama", "auto"]])
    app.config["role_model_routes"]["developer_middle"] = [["ollama", "auto"]]
    app.config["role_model_routes"]["developer_senior"] = [["ollama", "auto"]]
    weights_before = dict(app.config["worker_weights"]["rd"])

    app.step_implementing()
    assert app.state["state"] == "IMPLEMENTING"
    assert app.state["task_developer_promotions"]["T1"] == {
        "developer_junior": "developer_middle"
    }

    app.step_implementing()
    task = app.state["tasks"][0]
    assert app.state["state"] == "IMPLEMENTING"
    assert app.state["task_developer_promotions"]["T1"] == {
        "developer_junior": "developer_senior"
    }
    assert [(p["from"], p["to"]) for p in task["context_promotions"]] == [
        ("developer_junior", "developer_middle"),
        ("developer_middle", "developer_senior"),
    ]
    assert "revisions" not in task and "last_error" not in task
    assert app.state.get("task_developer_calls", {}).get("T1", 0) == 0

    app.step_implementing()
    assert app.state["state"] == "WAITING_FOR_OWNER"
    details = app.state["human_review_details"]
    assert "developer_senior" in details
    assert "tokens" in details and "(4096)" in details
    assert "continue" in details.lower()
    assert len(task["context_promotions"]) == 2
    assert "revisions" not in task
    assert app.config["worker_weights"]["rd"] == weights_before
    assert post.call_count == 0

    # Standing rule: the command named in the pause message must work in this state.
    assert apply_continue(app) is True
    assert app.state["state"] == "IMPLEMENTING"


def test_promoted_tier_gets_clean_prompt_persists_action_items_and_skips_error_hooks(
    implementation_app, monkeypatch
):
    app = implementation_app
    _setup(app, monkeypatch, "junior", [["ollama", "auto"]])
    app.config["role_model_routes"]["developer_middle"] = [["codex", "auto"]]
    record_error = Mock()
    hire_vendor = Mock()
    monkeypatch.setattr(role_memory, "record_task_error", record_error)
    monkeypatch.setattr(app, "maybe_hire_vendor", hire_vendor)

    app.step_implementing()

    assert record_error.call_count == 0
    assert hire_vendor.call_count == 0
    saved_tasks = json.loads(app.action_items_path.read_text(encoding="utf-8"))
    assert saved_tasks[0]["context_promotions"][0]["to"] == "developer_middle"

    captured = {}

    def fake_codex(prompt, system_prompt=None, role=None, model=None):
        captured["prompt"] = prompt
        captured["role"] = role
        return "[FILE_START: app.py]\nVALUE = 1\n[FILE_END: app.py]"

    monkeypatch.setattr(app, "call_codex", fake_codex)
    app.step_implementing()

    task = app.state["tasks"][0]
    assert captured["role"] == "developer_middle"
    assert "Previous attempt" not in captured["prompt"]
    assert task["status"] == "completed"
    assert int(task.get("revisions", 0)) == 0


def test_empty_errors_list_is_not_treated_as_context_only(
    implementation_app, monkeypatch
):
    app = implementation_app
    _setup(app, monkeypatch, "junior", [["ollama", "auto"]])
    app.config["max_ollama_routes_per_call"] = 0

    with pytest.raises(RuntimeError) as exc_info:
        app.call_role_model_routes("developer_junior", BIG_DESCRIPTION)
    assert not isinstance(exc_info.value, backends.InputContextExceeded)


@pytest.mark.parametrize(
    "state_key,state_value",
    [
        ("task_failed_model_routes", {"T1": ["codex/auto"]}),
        (
            "task_contract_failures",
            {"T1": {"codex/auto": {"count": 1, "error": "missing file block"}}},
        ),
    ],
)
def test_skipped_failed_or_contract_route_plus_overflow_is_not_context_only(
    implementation_app, monkeypatch, state_key, state_value
):
    app = implementation_app
    _mixed_routes(app, monkeypatch)
    app.state[state_key] = state_value

    app.step_implementing()

    task = app.state["tasks"][0]
    assert task["revisions"] == 1
    assert "context_promotions" not in task


def test_discovery_error_mixed_with_context_overflow_is_not_context_only(
    implementation_app, monkeypatch
):
    app = implementation_app
    _mixed_routes(app, monkeypatch)
    monkeypatch.setattr(
        app,
        "call_codex",
        Mock(
            side_effect=cloud_routing.ModelDiscoveryError(
                "codex", "unavailable", "catalog down"
            )
        ),
    )

    with pytest.raises(RuntimeError) as exc_info:
        app.call_role_model_routes("developer_junior", BIG_DESCRIPTION)
    assert not isinstance(exc_info.value, backends.InputContextExceeded)
    assert not isinstance(exc_info.value, cloud_routing.ModelDiscoveryError)


def test_raise_routes_failed_preserves_local_refused_and_discovery_precedence(
    implementation_app,
):
    app = implementation_app
    app.config["role_model_routes"]["reviewer"] = [
        ["codex", "auto"],
        ["ollama", "auto"],
    ]

    with pytest.raises(LocalReviewRefused):
        state_mod._raise_routes_failed(
            app,
            "reviewer",
            ["ollama/m1:8b: Estimated Ollama input (5000 tokens)"],
            discovery_error=None,
            local_refused=True,
            context_only=True,
        )

    discovery = cloud_routing.ModelDiscoveryError("codex", "down", "unavailable")
    with pytest.raises(cloud_routing.ModelDiscoveryError):
        state_mod._raise_routes_failed(
            app,
            "developer_junior",
            ["ollama/m1:8b: Estimated Ollama input (5000 tokens)"],
            discovery_error=discovery,
            local_refused=False,
            context_only=True,
        )


def test_failed_routes_for_preserves_setdefault_for_all_scopes():
    qa_state: dict = {}
    qa_routes = state_mod._failed_routes_for(qa_state, structured_qa=True, task_id="T1")
    qa_routes.append("ollama/m1")
    assert qa_state == {"qa_failed_model_routes": ["ollama/m1"]}

    task_state: dict = {}
    task_routes = state_mod._failed_routes_for(
        task_state, structured_qa=False, task_id="T1"
    )
    task_routes.append("codex/auto")
    assert task_state == {"task_failed_model_routes": {"T1": ["codex/auto"]}}

    global_state: dict = {}
    global_routes = state_mod._failed_routes_for(
        global_state, structured_qa=False, task_id=None
    )
    global_routes.append("agy/auto")
    assert global_state == {"failed_model_routes": ["agy/auto"]}
