"""Contracts for the route selection and retry logic moved into core/model_calls."""

import time
from unittest.mock import Mock

import pytest

from orchestrator.backends import model_calls
from orchestrator.core import state

MOVED_FROM_STATE = (
    "_QUOTED_TEXT",
    "_PATH_TEXT",
    "DEVELOPER_ERROR_KEY_CHARS",
    "developer_error_key",
    "developer_error_signature",
    "ROUTER_BACKEND_DESCRIPTIONS",
    "REVIEW_ROLES",
    "_skip_failed_route",
    "_skip_quota_route",
    "_first_backend",
    "_local_review_refused",
    "_review_routes",
    "_refuse_local_review",
    "_raise_routes_failed",
    "_failed_routes_for",
)

ROUTES = [["codex", "auto"], ["agy", "agy-m"]]


@pytest.fixture
def fake_adapters(monkeypatch):
    fakes = {
        name: Mock(side_effect=AssertionError("adapter not expected"))
        for name in ("ollama", "codex", "agy")
    }
    for name, fake in fakes.items():
        monkeypatch.setitem(model_calls.ADAPTERS, name, fake)
    return fakes


def test_state_no_longer_has_the_moved_names():
    for name in MOVED_FROM_STATE:
        assert not hasattr(state, name), f"orchestrator.core.state still defines {name}"


def test_state_method_forwards_every_argument(initialized_orchestrator, monkeypatch):
    app = initialized_orchestrator
    mock_call = Mock(return_value="x")
    monkeypatch.setattr(model_calls, "call_role_model_routes", mock_call)
    validator = Mock(return_value=True)
    schema = {"type": "object"}

    result = app.call_role_model_routes(
        "manager",
        "the prompt",
        "the system prompt",
        ["shot.png"],
        validator,
        schema,
    )

    assert result == "x"
    mock_call.assert_called_once_with(
        app,
        "manager",
        "the prompt",
        "the system prompt",
        ["shot.png"],
        validator,
        schema,
    )


def test_routes_move_on_after_a_quota_error_when_called_directly(
    initialized_orchestrator, fake_adapters
):
    app = initialized_orchestrator
    app.config["ollama_router_enabled"] = False
    app.config["role_model_routes"]["manager"] = [list(route) for route in ROUTES]
    fake_adapters["codex"].side_effect = RuntimeError("You exceeded your current quota")
    fake_adapters["agy"].side_effect = None
    fake_adapters["agy"].return_value = "done"

    assert model_calls.call_role_model_routes(app, "manager", "p", "s") == "done"
    assert app.state["quota_exhausted_backends"]["codex"] > time.time()


def test_empty_routes_return_none_without_calling_an_adapter(
    initialized_orchestrator, fake_adapters
):
    app = initialized_orchestrator
    app.config["ollama_router_enabled"] = False
    app.config["role_model_routes"]["manager"] = []

    assert model_calls.call_role_model_routes(app, "manager", "p", "s") is None
    for fake in fake_adapters.values():
        fake.assert_not_called()
