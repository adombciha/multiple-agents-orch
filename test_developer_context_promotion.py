"""A Developer input that fits no route's context promotes the task for free."""

from unittest.mock import Mock

import pytest

from orchestrator.core import backends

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
