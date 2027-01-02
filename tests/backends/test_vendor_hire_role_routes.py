"""Tests for vendor firefighting obeying the struggling role's route table."""

from __future__ import annotations

from orchestrator.backends import ollama_client
from orchestrator.staff import scoring


def test_vendor_missing_from_role_routes_is_not_hired(initialized_orchestrator):
    app = initialized_orchestrator
    app.state["last_developer_role"] = "developer_junior"
    app.state["active_task_id"] = "T-1"
    task = {
        "id": "T-1",
        "revisions": app.config["max_revisions"] - 1,
    }

    assert app.maybe_hire_vendor(task) is None
    assert "T-1" not in app.state.get("task_backend_overrides", {})
    assert app.get_backend("developer_junior") == "ollama"


def test_hire_picks_only_vendors_the_role_routes_contain(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    app.state["last_developer_role"] = "developer_junior"
    app.state["active_task_id"] = "T-1"
    app.config["role_model_routes"]["developer_junior"] = [
        ["ollama", "auto"],
        ["agy", "auto:gemini-neon-medium"],
    ]
    task = {
        "id": "T-1",
        "revisions": app.config["max_revisions"] - 1,
    }
    monkeypatch.setattr(
        scoring,
        "get_vendor_rating",
        lambda config, backend, model: {"codex": 2.0, "agy": 1.0}.get(backend, 0.0),
    )

    hired = app.maybe_hire_vendor(task)

    assert hired == "agy"
    assert app.state["task_backend_overrides"]["T-1"] == "agy"


def test_hired_vendor_is_the_route_called_next(initialized_orchestrator, monkeypatch):
    app = initialized_orchestrator
    app.state["last_developer_role"] = "developer_junior"
    app.state["active_task_id"] = "T-1"
    app.config["role_model_routes"]["developer_junior"] = [
        ["ollama", "auto"],
        ["agy", "auto:gemini-neon-medium"],
    ]
    task = {
        "id": "T-1",
        "revisions": app.config["max_revisions"] - 1,
    }

    hired = app.maybe_hire_vendor(task)
    assert hired == "agy"

    app.state["state"] = "IMPLEMENTING"
    app.config["ollama_router_enabled"] = False
    monkeypatch.setattr(
        ollama_client, "ollama_auto_candidates", lambda *args, **kwargs: ["qwen:7b"]
    )
    response = "[FILE_START: a.py]\nx\n[FILE_END: a.py]"
    calls: list[str] = []

    def record(name: str):
        def _call(*args, **kwargs):
            calls.append(name)
            return response

        return _call

    monkeypatch.setattr(app, "call_agy", record("agy"))
    monkeypatch.setattr(app, "call_codex", record("codex"))
    monkeypatch.setattr(app, "call_agent_ollama_fallback", record("ollama"))
    monkeypatch.setattr(app, "prepare_implementation", lambda: None)

    result = app.call_role_model_routes("developer_junior", "do it", "sys")

    assert result == response
    assert calls
    assert calls[0] == "agy"
    assert "ollama" not in calls
