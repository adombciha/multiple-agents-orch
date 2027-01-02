"""What callers of call_role_model_routes still see after the move to core/model_calls."""

from unittest.mock import Mock

import pytest

from orchestrator.backends import model_calls
from orchestrator.backends.local_resources import LocalResourceBusy
from orchestrator.core.errors import (
    ImplementationApprovalError,
    developer_error_signature,
)

FILE_REPLY = "[FILE_START: a.py]\npass\n[FILE_END: a.py]"


@pytest.fixture
def fake_adapters(monkeypatch):
    fakes = {name: Mock() for name in ("ollama", "codex", "agy")}
    for name, fake in fakes.items():
        monkeypatch.setitem(model_calls.ADAPTERS, name, fake)
    return fakes


def _routed_app(app, role):
    app.config["ollama_router_enabled"] = False
    app.config["role_model_routes"][role] = [["codex", "auto"], ["agy", "agy-m"]]
    return app


def test_state_method_keeps_its_keyword_names_and_defaults(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    routed = Mock(return_value=None)
    monkeypatch.setattr(model_calls, "call_role_model_routes", routed)
    validator = Mock()

    assert app.call_role_model_routes("manager", "p") is None
    routed.assert_called_once_with(app, "manager", "p", None, None, None, None)

    routed.reset_mock()
    app.call_role_model_routes(role="manager", prompt="p", response_validator=validator)
    routed.assert_called_once_with(app, "manager", "p", None, None, validator, None)


@pytest.mark.parametrize(
    "stop",
    [ImplementationApprovalError("needs approval"), LocalResourceBusy("gpu in use")],
)
def test_stop_errors_reach_the_caller_without_trying_the_next_route(
    initialized_orchestrator, fake_adapters, stop
):
    app = _routed_app(initialized_orchestrator, "manager")
    fake_adapters["codex"].side_effect = stop

    with pytest.raises(type(stop)) as raised:
        model_calls.call_role_model_routes(app, "manager", "p")

    assert raised.value is stop
    fake_adapters["agy"].assert_not_called()
    assert not app.state.get("failed_model_routes")


def test_developer_contract_failure_is_signed_and_the_route_is_not_asked_again(
    initialized_orchestrator, fake_adapters
):
    app = _routed_app(initialized_orchestrator, "developer_senior")
    app.config["developer_contract_retries_per_route"] = 0
    app.state.update(state="IMPLEMENTING", active_task_id="T1")
    fake_adapters["codex"].return_value = "no file blocks here"
    fake_adapters["agy"].return_value = FILE_REPLY

    for _ in range(2):
        assert app.call_role_model_routes("developer_senior", "p") == FILE_REPLY

    failure = app.state["task_contract_failures"]["T1"]["codex/auto"]
    assert failure["count"] == 1
    assert failure["error"].endswith("Developer response omitted required file blocks")
    assert failure["signature"] == developer_error_signature(failure["error"])
    assert fake_adapters["codex"].call_count == 1
    assert fake_adapters["agy"].call_count == 2
