import ast
import inspect
import time
from unittest.mock import Mock

import pytest

from orchestrator.backends import model_calls
from orchestrator.backends.ollama_client import InputContextExceeded
from orchestrator.core.errors import DeveloperCallLimitReached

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


def _routed_app(app, role="manager", routes=ROUTES):
    app.config["ollama_router_enabled"] = False
    app.config["role_model_routes"][role] = [list(route) for route in routes]
    return app


def test_quota_error_on_first_route_moves_to_next_and_starts_cooldown(
    initialized_orchestrator, fake_adapters
):
    app = _routed_app(initialized_orchestrator)
    fake_adapters["codex"].side_effect = RuntimeError("You exceeded your current quota")
    fake_adapters["agy"].side_effect = None
    fake_adapters["agy"].return_value = "done"

    assert app.call_role_model_routes("manager", "p", "s") == "done"

    fake_adapters["agy"].assert_called_once()
    kwargs = fake_adapters["agy"].call_args.kwargs
    assert kwargs["role"] == "manager"
    assert kwargs["model"] == "agy-m"
    assert kwargs["prompt"] == "p"
    assert kwargs["system_prompt"] == "s"
    assert app.state["quota_exhausted_backends"]["codex"] > time.time()
    assert "codex/auto" not in app.state.get("failed_model_routes", [])


def test_route_in_quota_cooldown_is_skipped(initialized_orchestrator, fake_adapters):
    app = _routed_app(initialized_orchestrator)
    app.state["quota_exhausted_backends"] = {"codex": time.time() + 300}
    fake_adapters["agy"].side_effect = None
    fake_adapters["agy"].return_value = "done"

    assert app.call_role_model_routes("manager", "p", "s") == "done"
    fake_adapters["codex"].assert_not_called()


def test_developer_call_budget_reached_stops_before_any_adapter(
    initialized_orchestrator, fake_adapters
):
    app = _routed_app(initialized_orchestrator, role="developer_senior")
    app.state.update(
        state="IMPLEMENTING", active_task_id="T1", task_developer_calls={"T1": 6}
    )
    app.config["max_developer_calls_per_task"] = 6

    with pytest.raises(DeveloperCallLimitReached, match="T1 reached its request limit"):
        app.call_role_model_routes("developer_senior", "p", "s")

    for fake in fake_adapters.values():
        fake.assert_not_called()


def test_unknown_backend_route_reports_unsupported_backend(
    initialized_orchestrator, fake_adapters
):
    app = _routed_app(initialized_orchestrator, routes=[["nosuch", "x"]])

    with pytest.raises(
        RuntimeError, match="nosuch/x: Unsupported backend in route: nosuch"
    ):
        app.call_role_model_routes("manager", "p", "s")


def test_default_adapters_call_instance_methods_with_the_same_arguments(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    codex, agy, ollama = Mock(), Mock(), Mock()
    monkeypatch.setattr(app, "call_codex", codex)
    monkeypatch.setattr(app, "call_agy", agy)
    monkeypatch.setattr(app, "call_agent_ollama_fallback", ollama)
    schema = {"type": "object"}
    common = {"role": "r", "model": "m", "prompt": "p", "system_prompt": "s"}

    model_calls.dispatch(
        app, "codex", image_paths=["a.png"], response_schema=schema, **common
    )
    codex.assert_called_once_with("p", "s", role="r", model="m")

    model_calls.dispatch(app, "agy", response_schema=None, **common)
    agy.assert_called_once_with("p", "s", role="r", model="m")
    agy.reset_mock()
    model_calls.dispatch(app, "agy", response_schema=schema, **common)
    agy.assert_called_once_with("p", "s", role="r", model="m", response_schema=schema)
    agy.reset_mock()
    model_calls.dispatch(app, "agy", response_schema={}, **common)
    agy.assert_called_once_with("p", "s", role="r", model="m", response_schema={})

    model_calls.dispatch(app, "ollama", image_paths=[], **common)
    ollama.assert_called_once_with("r", "p", "s", model="m")
    ollama.reset_mock()
    model_calls.dispatch(
        app, "ollama", image_paths=["a.png"], response_schema=schema, **common
    )
    ollama.assert_called_once_with(
        "r", "p", "s", model="m", image_paths=["a.png"], response_schema=schema
    )


def test_dispatch_raises_value_error_and_supports_defaults_and_custom_adapter(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    with pytest.raises(ValueError, match=r"^Unsupported backend in route: nosuch$"):
        model_calls.dispatch(app, "nosuch", role="r", model="m", prompt="p")

    custom = Mock(return_value="custom-out")
    monkeypatch.setitem(model_calls.ADAPTERS, "custom", custom)
    result = model_calls.dispatch(app, "custom", role="r", model="m", prompt="p")

    assert result == "custom-out"
    custom.assert_called_once_with(
        app,
        role="r",
        model="m",
        prompt="p",
        system_prompt=None,
        image_paths=None,
        response_schema=None,
    )


def test_default_adapters_edge_cases_and_return_values(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    codex = Mock(return_value="codex-res")
    agy = Mock(return_value="agy-res")
    ollama = Mock(return_value="ollama-res")
    monkeypatch.setattr(app, "call_codex", codex)
    monkeypatch.setattr(app, "call_agy", agy)
    monkeypatch.setattr(app, "call_agent_ollama_fallback", ollama)
    common = {"role": "r", "model": "m", "prompt": "p", "system_prompt": "s"}

    assert model_calls.dispatch(app, "codex", **common) == "codex-res"

    assert (
        model_calls.dispatch(
            app, "agy", image_paths=["a.png"], response_schema=None, **common
        )
        == "agy-res"
    )
    agy.assert_called_once_with("p", "s", role="r", model="m")

    assert (
        model_calls.dispatch(
            app, "ollama", image_paths=None, response_schema={}, **common
        )
        == "ollama-res"
    )
    ollama.assert_called_once_with("r", "p", "s", model="m", response_schema={})


def test_unknown_backend_falls_back_to_next_route(
    initialized_orchestrator, fake_adapters
):
    app = _routed_app(
        initialized_orchestrator, routes=[["nosuch", "x"], ["agy", "agy-m"]]
    )
    fake_adapters["agy"].side_effect = None
    fake_adapters["agy"].return_value = "fallback-ok"

    assert app.call_role_model_routes("manager", "p", "s") == "fallback-ok"
    fake_adapters["agy"].assert_called_once()


def test_call_role_model_routes_forwards_images_and_schema_to_adapter(
    initialized_orchestrator, fake_adapters
):
    app = _routed_app(initialized_orchestrator, routes=[["agy", "agy-m"]])
    fake_adapters["agy"].side_effect = None
    fake_adapters["agy"].return_value = '{"ok": true}'
    schema = {"type": "object"}

    result = app.call_role_model_routes(
        "manager", "p", "s", image_paths=["img.png"], response_schema=schema
    )

    assert result == '{"ok": true}'
    fake_adapters["agy"].assert_called_once_with(
        app,
        role="manager",
        model="agy-m",
        prompt="p",
        system_prompt="s",
        image_paths=["img.png"],
        response_schema=schema,
    )


@pytest.mark.parametrize(
    ("inference_attempts", "expected_calls"),
    [
        (0, 3),  # No inference executed: first reservation refunded, second counted.
        (1, 4),  # Inference attempted: first reservation kept, second counted.
    ],
)
def test_no_inference_error_developer_call_refund_behavior(
    initialized_orchestrator, fake_adapters, inference_attempts, expected_calls
):
    app = _routed_app(initialized_orchestrator, role="developer_senior")
    app.state.update(
        state="IMPLEMENTING", active_task_id="T1", task_developer_calls={"T1": 2}
    )
    app.config["max_developer_calls_per_task"] = 6
    error = InputContextExceeded("context too long")
    if inference_attempts:
        error.inference_attempts = inference_attempts
    fake_adapters["codex"].side_effect = error
    fake_adapters["agy"].side_effect = None
    fake_adapters["agy"].return_value = "[FILE_START: a.py]\npass\n[FILE_END]"

    result = app.call_role_model_routes("developer_senior", "p", "s")

    assert result == "[FILE_START: a.py]\npass\n[FILE_END]"
    assert app.state["task_developer_calls"]["T1"] == expected_calls


def test_model_calls_does_not_import_state():
    tree = ast.parse(inspect.getsource(model_calls))
    imported_modules = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported_modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                imported_modules.add(node.module)
            imported_modules.update(alias.name for alias in node.names)
    assert "orchestrator.core.state" not in imported_modules
    assert "state" not in imported_modules
