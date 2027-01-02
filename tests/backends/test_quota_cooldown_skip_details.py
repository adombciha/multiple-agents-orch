import re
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


def test_error_reports_remaining_cooldown_seconds(reviewer_app):
    app, codex, agy = reviewer_app
    now = backends.time.time()
    app.state["quota_exhausted_backends"] = {
        "agy": now + 300,
        "codex": now + 3000,
    }

    with pytest.raises(RuntimeError) as excinfo:
        app.call_role_model_routes("reviewer", "p")

    message = str(excinfo.value)
    agy_left = int(re.search(r"agy/test-model.*?(\d+)s left", message).group(1))
    codex_left = int(re.search(r"codex/gpt-5.6-sol.*?(\d+)s left", message).group(1))
    assert 290 <= agy_left <= 300
    assert 2990 <= codex_left <= 3000


def test_cooldown_skip_falls_through_to_available_route(reviewer_app):
    app, codex, agy = reviewer_app
    app.state["quota_exhausted_backends"] = {
        "agy": backends.time.time() + 300,
    }

    assert app.call_role_model_routes("reviewer", "p") == "APPROVED"
    agy.assert_not_called()
    codex.assert_called_once()
