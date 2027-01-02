from unittest.mock import Mock

import pytest

from orchestrator.backends import backends


@pytest.fixture
def reviewer_app(initialized_orchestrator, monkeypatch):
    app = initialized_orchestrator
    app.config["ollama_router_enabled"] = False
    app.config["role_model_routes"]["reviewer"] = [
        ["agy", "test-model"],
        ["codex", "gpt-5.6-sol"],
    ]
    codex = Mock(return_value="APPROVED")
    agy = Mock()
    monkeypatch.setattr(app, "call_codex", codex)
    monkeypatch.setattr(backends, "run_agy_stream", agy)
    return app, codex, agy


def test_all_routes_in_quota_cooldown_name_each_route_in_the_error(reviewer_app):
    app, codex, agy = reviewer_app
    now = backends.time.time()
    app.state["quota_exhausted_backends"] = {
        "agy": now + 300,
        "codex": now + 300,
    }

    with pytest.raises(RuntimeError) as excinfo:
        app.call_role_model_routes("reviewer", "p")

    message = str(excinfo.value)
    assert "agy/test-model" in message
    assert "codex/gpt-5.6-sol" in message
    assert "quota cooldown" in message
    assert not message.endswith(": ")
    codex.assert_not_called()
    agy.assert_not_called()


def test_cooldown_skip_and_fresh_route_failure_are_both_reported(reviewer_app):
    app, codex, agy = reviewer_app
    app.state["quota_exhausted_backends"] = {
        "agy": backends.time.time() + 300,
    }
    codex.side_effect = RuntimeError("boom")

    with pytest.raises(RuntimeError) as excinfo:
        app.call_role_model_routes("reviewer", "p")

    message = str(excinfo.value)
    assert "agy/test-model" in message
    assert "quota cooldown" in message
    assert "codex/gpt-5.6-sol: boom" in message
    agy.assert_not_called()
    codex.assert_called_once()


def test_expired_cooldown_route_is_tried_not_reported_as_skipped(reviewer_app):
    app, codex, agy = reviewer_app
    app.config["role_model_routes"]["reviewer"] = [["codex", "gpt-5.6-sol"]]
    app.state["quota_exhausted_backends"] = {
        "codex": backends.time.time() - 1,
    }

    result = app.call_role_model_routes("reviewer", "p")

    assert result == "APPROVED"
    assert "codex" not in app.state["quota_exhausted_backends"]
    codex.assert_called_once()
    agy.assert_not_called()
