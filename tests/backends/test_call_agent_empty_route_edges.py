"""Edge and error contracts for empty-route call_agent dispatch (issue #84)."""

import time
from unittest.mock import Mock

import pytest

from orchestrator.core import backends, model_calls
from orchestrator.core.backends import InputContextExceeded
from orchestrator.core.errors import ImplementationApprovalError, LocalReviewRefused
from orchestrator.core.local_resources import LocalResourceBusy


def _forbidden(label: str) -> Mock:
    return Mock(side_effect=AssertionError(f"unexpected {label} call"))


def test_missing_role_route_key_uses_only_configured_backend_and_raises(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    app.config["ollama_router_enabled"] = False
    app.config["role_model_routes"].pop("manager", None)
    app.config["backends"]["manager"] = "codex"
    call_codex = Mock(side_effect=RuntimeError("codex offline"))
    call_agy = _forbidden("agy")
    call_ollama = _forbidden("ollama")
    monkeypatch.setattr(app, "call_codex", call_codex)
    monkeypatch.setattr(app, "call_agy", call_agy)
    monkeypatch.setattr(app, "call_agent_ollama_fallback", call_ollama)

    assert app.call_role_model_routes("manager", "prompt") is None
    with pytest.raises(RuntimeError, match="codex offline"):
        app.call_agent("manager", "prompt")

    call_codex.assert_called_once()
    call_agy.assert_not_called()
    call_ollama.assert_not_called()


@pytest.mark.parametrize(
    "role, backend",
    [
        ("manager", "codex"),
        ("manager", "agy"),
        ("reviewer", "codex"),
        ("architect", "agy"),
    ],
)
def test_empty_routes_backend_in_quota_cooldown_raises_without_fallback(
    initialized_orchestrator, monkeypatch, role, backend
):
    app = initialized_orchestrator
    app.config["ollama_router_enabled"] = False
    app.config["role_model_routes"][role] = []
    app.config["backends"][role] = backend
    app.state["quota_exhausted_backends"] = {backend: time.time() + 300}
    monkeypatch.setattr(app, "get_active_model_for_role", Mock(return_value="agy-m"))
    call_codex = _forbidden("codex")
    call_agy = _forbidden("agy")
    call_ollama = _forbidden("ollama")
    monkeypatch.setattr(app, "call_codex", call_codex)
    monkeypatch.setattr(app, "call_agy", call_agy)
    monkeypatch.setattr(app, "call_agent_ollama_fallback", call_ollama)

    with pytest.raises(RuntimeError, match=f"{backend} quota cooldown") as exc_info:
        app.call_agent(role, "prompt")

    assert not isinstance(exc_info.value, LocalReviewRefused)
    call_codex.assert_not_called()
    call_agy.assert_not_called()
    call_ollama.assert_not_called()


def test_empty_routes_agy_quota_error_records_cooldown_and_skips_ollama(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    app.config["ollama_router_enabled"] = False
    app.config["role_model_routes"]["manager"] = []
    app.config["backends"]["manager"] = "agy"
    monkeypatch.setattr(app, "get_active_model_for_role", Mock(return_value="agy-m"))
    call_agy = Mock(side_effect=RuntimeError("429 Too Many Requests"))
    call_ollama = _forbidden("ollama")
    monkeypatch.setattr(app, "call_agy", call_agy)
    monkeypatch.setattr(app, "call_agent_ollama_fallback", call_ollama)

    with pytest.raises(RuntimeError, match="429 Too Many Requests"):
        app.call_agent("manager", "prompt")

    call_agy.assert_called_once()
    call_ollama.assert_not_called()
    assert backends.backend_available(app, "agy") is False


def test_empty_routes_forwards_arguments_and_validates_response(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    app.config["ollama_router_enabled"] = False
    app.config["role_model_routes"]["manager"] = []
    app.config["backends"]["manager"] = "agy"
    monkeypatch.setattr(app, "get_active_model_for_role", Mock(return_value="agy-m"))
    schema = {"type": "object"}
    validator = Mock(return_value=False)
    fake_agy = Mock(return_value="not valid json")
    monkeypatch.setitem(model_calls.ADAPTERS, "agy", fake_agy)
    monkeypatch.setitem(model_calls.ADAPTERS, "codex", _forbidden("codex"))
    monkeypatch.setitem(model_calls.ADAPTERS, "ollama", _forbidden("ollama"))

    with pytest.raises(RuntimeError, match="Strict JSON contract failed for manager"):
        app.call_agent(
            "manager",
            "prompt",
            "sys",
            image_paths=["img.png"],
            response_validator=validator,
            response_schema=schema,
        )

    fake_agy.assert_called_once_with(
        app,
        role="manager",
        model="agy-m",
        prompt="prompt",
        system_prompt="sys",
        image_paths=["img.png"],
        response_schema=schema,
    )
    validator.assert_called_once_with("not valid json")


@pytest.mark.parametrize(
    "error",
    [
        LocalResourceBusy("gpu busy"),
        ImplementationApprovalError("approval required"),
    ],
)
def test_empty_routes_propagates_non_fallback_errors_directly(
    initialized_orchestrator, monkeypatch, error
):
    app = initialized_orchestrator
    app.config["ollama_router_enabled"] = False
    app.config["role_model_routes"]["manager"] = []
    app.config["backends"]["manager"] = "codex"
    call_codex = Mock(side_effect=error)
    call_agy = _forbidden("agy")
    call_ollama = _forbidden("ollama")
    monkeypatch.setattr(app, "call_codex", call_codex)
    monkeypatch.setattr(app, "call_agy", call_agy)
    monkeypatch.setattr(app, "call_agent_ollama_fallback", call_ollama)

    with pytest.raises(type(error), match=str(error)):
        app.call_agent("manager", "prompt")

    call_codex.assert_called_once()
    call_agy.assert_not_called()
    call_ollama.assert_not_called()
    assert not app.state.get("failed_model_routes")
    assert not app.state.get("quota_exhausted_backends")


def test_empty_routes_token_limit_error_does_not_retry_fallback_model(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    app.config["ollama_router_enabled"] = False
    app.config["role_model_routes"]["manager"] = []
    app.config["backends"]["manager"] = "codex"
    app.config["role_model_tiers"]["manager"] = ["gpt-primary", "gpt-secondary"]
    call_codex = Mock(side_effect=RuntimeError("context length exceeded"))
    call_agy = _forbidden("agy")
    call_ollama = _forbidden("ollama")
    monkeypatch.setattr(app, "call_codex", call_codex)
    monkeypatch.setattr(app, "call_agy", call_agy)
    monkeypatch.setattr(app, "call_agent_ollama_fallback", call_ollama)

    with pytest.raises(RuntimeError, match="context length exceeded"):
        app.call_agent("manager", "prompt")

    call_codex.assert_called_once()
    call_agy.assert_not_called()
    call_ollama.assert_not_called()


def test_empty_routes_input_context_exceeded_is_preserved(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    app.config["ollama_router_enabled"] = False
    app.config["role_model_routes"]["manager"] = []
    app.config["backends"]["manager"] = "codex"
    monkeypatch.setattr(
        app, "call_codex", Mock(side_effect=InputContextExceeded("too many tokens"))
    )
    monkeypatch.setattr(app, "call_agy", _forbidden("agy"))
    monkeypatch.setattr(app, "call_agent_ollama_fallback", _forbidden("ollama"))

    with pytest.raises(InputContextExceeded, match="too many tokens"):
        app.call_agent("manager", "prompt")


def test_empty_routes_ollama_without_candidates_raises_without_calling_adapter(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    app.config["ollama_router_enabled"] = False
    app.config["role_model_routes"]["manager"] = []
    app.config["backends"]["manager"] = "ollama"
    monkeypatch.setattr(backends, "ollama_auto_candidates", Mock(return_value=[]))
    forbidden_ollama = _forbidden("ollama")
    monkeypatch.setitem(model_calls.ADAPTERS, "ollama", forbidden_ollama)
    monkeypatch.setitem(model_calls.ADAPTERS, "codex", _forbidden("codex"))
    monkeypatch.setitem(model_calls.ADAPTERS, "agy", _forbidden("agy"))

    with pytest.raises(
        RuntimeError, match="No installed Ollama chat-capable models were discovered"
    ):
        app.call_agent("manager", "prompt")

    forbidden_ollama.assert_not_called()


@pytest.mark.parametrize(
    "role, schema",
    [
        ("qa", None),
        ("qa_unit", None),
        ("qa_unit", {"type": "object"}),
    ],
)
def test_qa_local_only_overrides_explicit_routes_argument(
    initialized_orchestrator, monkeypatch, role, schema
):
    app = initialized_orchestrator
    app.config["qa_local_only"] = True
    app.config["ollama_router_enabled"] = False
    monkeypatch.setattr(
        backends, "ollama_auto_candidates", Mock(return_value=["gemma4:latest"])
    )
    fake_ollama = Mock(return_value="local-ok")
    fake_codex = _forbidden("codex")
    fake_agy = _forbidden("agy")
    monkeypatch.setitem(model_calls.ADAPTERS, "ollama", fake_ollama)
    monkeypatch.setitem(model_calls.ADAPTERS, "codex", fake_codex)
    monkeypatch.setitem(model_calls.ADAPTERS, "agy", fake_agy)

    result = model_calls.call_role_model_routes(
        app,
        role,
        "prompt",
        response_schema=schema,
        routes=[["codex", "auto"], ["agy", "agy-m"]],
    )

    assert result == "local-ok"
    fake_ollama.assert_called_once()
    assert fake_ollama.call_args.kwargs["model"] == "gemma4:latest"
    fake_codex.assert_not_called()
    fake_agy.assert_not_called()


def test_structured_qa_with_empty_routes_uses_configured_backend_routes(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    app.config["qa_local_only"] = False
    app.config["ollama_router_enabled"] = False
    app.config["role_model_routes"]["qa_unit"] = []
    app.config["backends"]["qa_unit"] = "agy"
    app.explicit_backends.add("qa_unit")
    monkeypatch.setattr(app, "get_active_model_for_role", Mock(return_value="agy-qa"))
    fake_agy = Mock(return_value='{"ok": true}')
    fake_codex = _forbidden("codex")
    fake_ollama = _forbidden("ollama")
    monkeypatch.setitem(model_calls.ADAPTERS, "agy", fake_agy)
    monkeypatch.setitem(model_calls.ADAPTERS, "codex", fake_codex)
    monkeypatch.setitem(model_calls.ADAPTERS, "ollama", fake_ollama)

    assert app.call_role_model_routes("qa_unit", "prompt") is None
    fake_agy.assert_not_called()

    result = app.call_role_model_routes(
        "qa_unit", "prompt", response_schema={"type": "object"}
    )

    assert result == '{"ok": true}'
    fake_agy.assert_called_once()
    assert fake_agy.call_args.kwargs["model"] == "agy-qa"
    fake_codex.assert_not_called()
    fake_ollama.assert_not_called()


def test_configured_backend_routes_model_selection_and_validation(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    active_model = Mock(return_value="agy-selected")
    monkeypatch.setattr(app, "get_active_model_for_role", active_model)

    assert model_calls.configured_backend_routes(app, "manager", "codex") == [
        ["codex", "auto"]
    ]
    assert model_calls.configured_backend_routes(app, "manager", "ollama") == [
        ["ollama", "auto"]
    ]
    active_model.assert_not_called()

    assert model_calls.configured_backend_routes(app, "manager", "agy") == [
        ["agy", "agy-selected"]
    ]
    active_model.assert_called_once_with("manager", "agy")

    with pytest.raises(ValueError, match=r"^Unsupported backend: unknown$"):
        model_calls.configured_backend_routes(app, "manager", "unknown")


def test_empty_routes_task_backend_override_selects_only_override_backend(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    app.config["ollama_router_enabled"] = False
    app.config["role_model_routes"] = {}
    app.config["backends"]["developer_senior"] = "codex"
    app.state.update(
        state="IMPLEMENTING",
        active_task_id="T1",
        task_backend_overrides={"T1": "agy"},
    )
    monkeypatch.setattr(app, "prepare_implementation", Mock())
    monkeypatch.setattr(app, "get_active_model_for_role", Mock(return_value="agy-dev"))
    call_agy = Mock(side_effect=RuntimeError("agy dev down"))
    call_codex = _forbidden("codex")
    call_ollama = _forbidden("ollama")
    monkeypatch.setattr(app, "call_agy", call_agy)
    monkeypatch.setattr(app, "call_codex", call_codex)
    monkeypatch.setattr(app, "call_agent_ollama_fallback", call_ollama)

    with pytest.raises(RuntimeError, match="agy dev down"):
        app.call_agent("developer_senior", "implement")

    call_agy.assert_called_once()
    call_codex.assert_not_called()
    call_ollama.assert_not_called()
