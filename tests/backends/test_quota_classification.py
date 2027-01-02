import json
from unittest.mock import Mock

import pytest

from orchestrator import AgentOrchestrator
from orchestrator.backends import (
    backends,
    model_router,
    ollama_client,
    telemetry,
    vendor_quota,
)
from orchestrator.core.errors import (
    DeveloperContractRetryExhausted,
    ModelCallCancelled,
    ResponseContractError,
)
from orchestrator.roles.base_agent import is_strict_json_response
from orchestrator.roles.manager import SALES_SELECTION_SCHEMA
from tests.helpers.ai_company import write_ai_company

_DIAGNOSTIC = ".ai-company/diagnostics/agy-contract-"


@pytest.mark.parametrize(
    "error",
    [
        ResponseContractError(
            "agy CLI output contract failed: SUCCESS with an empty final response "
            f"Diagnostic saved to /tmp/pytest-of-u/pytest-7/t0/{_DIAGNOSTIC}a429bcde.json"
        ),
        ResponseContractError(
            "agy CLI output contract failed: SUCCESS with an empty final response "
            f"Diagnostic saved to /tmp/pytest-of-u/pytest-429/t0/{_DIAGNOSTIC}x.json"
        ),
        ResponseContractError(
            "Developer response failed the contract. "
            f"Diagnostic saved to /home/u/quota-tool/{_DIAGNOSTIC}x.json"
        ),
        ResponseContractError("model output mentioned rate limit handling"),
        DeveloperContractRetryExhausted("model output mentioned quota 429"),
    ],
)
def test_contract_error_with_quota_like_path_is_contract(error):
    assert telemetry._error_category(error) == "contract"
    assert vendor_quota.quota_exhausted(error) is False


# Messages naming a .json file hit the existing "json" -> contract text heuristic.
@pytest.mark.parametrize(
    "message, category",
    [
        ("agy CLI failed with code 1: see /tmp/run-4290/agy.log", "RuntimeError"),
        ("request a429bcde failed", "RuntimeError"),
        ("wrote /tmp/pytest-429/out.json", "contract"),
        ("used 1429 tokens", "RuntimeError"),
        ("saved 429.json", "contract"),
    ],
)
def test_number_429_inside_path_or_id_is_not_quota(message, category):
    error = RuntimeError(message)
    assert vendor_quota.quota_exhausted(error) is False
    assert telemetry._error_category(error) == category


@pytest.mark.parametrize(
    "message",
    [
        "429 quota exceeded",
        "HTTP 429 Too Many Requests",
        "unexpected status 429",
        "Error code: 429 - RESOURCE_EXHAUSTED",
        '{"code": 429, "status": "RESOURCE_EXHAUSTED"}',
        "server returned 429.",
        "403 personal-team-blocked:spending-limit",
        "insufficient credit",
    ],
)
def test_real_quota_errors_stay_quota(message):
    error = RuntimeError(message)
    assert vendor_quota.quota_exhausted(error) is True
    assert telemetry._error_category(error) == "quota"


@pytest.mark.parametrize(
    "error",
    [
        ResponseContractError("Request timed out during contract check"),
        ResponseContractError("Operation was cancelled before JSON arrived"),
        ResponseContractError("HTTP 429 Too Many Requests"),
        DeveloperContractRetryExhausted("timed out waiting for valid file block"),
    ],
)
def test_contract_error_precedes_all_text_heuristics(error):
    assert vendor_quota.quota_exhausted(error) is False
    assert telemetry._error_category(error) == "contract"


@pytest.mark.parametrize(
    "error, expected_category",
    [
        (None, None),
        (RuntimeError(""), "RuntimeError"),
        (ValueError("failed reading /tmp/429/out.log"), "ValueError"),
        (
            RuntimeError("request timed out reading /tmp/429/out.log"),
            "timeout",
        ),
        (
            ModelCallCancelled("Owner cancelled the current model call."),
            "cancelled",
        ),
    ],
)
def test_non_quota_error_categories_and_none(error, expected_category):
    if error is not None:
        assert vendor_quota.quota_exhausted(error) is False
    assert telemetry._error_category(error) == expected_category


@pytest.mark.parametrize(
    "message",
    [
        "429",
        "HTTP/1.1 429",
        "status=429",
        "status:429",
        "[429] upstream busy",
        "error (429): retry later",
        "server returned 429. Please retry",
        "RATE_LIMIT exceeded",
        "Too Many Requests",
        "insufficient funds",
        "USAGE LIMIT reached",
        "Token Budget exceeded",
        "personal-team-blocked",
    ],
)
def test_standalone_429_and_quota_markers_across_delimiters_and_cases(message):
    error = RuntimeError(message)
    assert vendor_quota.quota_exhausted(error) is True
    assert telemetry._error_category(error) == "quota"


@pytest.mark.parametrize(
    "message, category",
    [
        (r"C:\users\dev\pytest-429\agy.log", "RuntimeError"),
        (r"C:\429\out.log", "RuntimeError"),
        ("/var/log/429/error.log", "RuntimeError"),
        ("https://example.com/errors/429", "RuntimeError"),
        ("version 1.429 released", "RuntimeError"),
        ("error 429.0 occurred", "RuntimeError"),
        ("worker_429 failed", "RuntimeError"),
        ("429_retry failed", "RuntimeError"),
        ("exit-429", "RuntimeError"),
        ("port 42900 refused", "RuntimeError"),
        ("0429", "RuntimeError"),
        ("see 429.txt for details", "RuntimeError"),
    ],
)
def test_embedded_429_in_windows_paths_urls_versions_and_ids_is_not_quota(
    message, category
):
    error = RuntimeError(message)
    assert vendor_quota.quota_exhausted(error) is False
    assert telemetry._error_category(error) == category


def _empty_agy_result():
    return Mock(
        returncode=0,
        stdout=json.dumps(
            {
                "event": "result",
                "result": {"status": "SUCCESS", "response": ""},
            }
        )
        + "\n",
        stderr="",
    )


def test_agy_contract_failure_under_429_and_quota_path_does_not_disable_backend(
    tmp_path, no_git, monkeypatch
):
    from orchestrator.backends import cloud_routing

    workspace = tmp_path / "pytest-429" / "quota-tool"
    workspace.mkdir(parents=True)
    write_ai_company(workspace)
    app = AgentOrchestrator(workspace)
    app.load_config_and_state()
    monkeypatch.setattr(model_router, "_router_cooldowns", {})
    monkeypatch.setattr(cloud_routing, "_catalog_failures", {})

    app.config["ollama_router_enabled"] = False
    app.config["role_model_routes"]["manager"] = [
        ["agy", "test-model"],
        ["codex", "unused-model"],
    ]
    monkeypatch.setattr(
        backends, "run_agy_stream", Mock(return_value=_empty_agy_result())
    )
    fallback = Mock()
    monkeypatch.setattr(app, "call_codex", fallback)

    with pytest.raises(RuntimeError, match="Strict JSON contract failed"):
        app.call_role_model_routes(
            "manager",
            "Task",
            response_validator=is_strict_json_response,
            response_schema=SALES_SELECTION_SCHEMA,
        )

    fallback.assert_not_called()
    assert app.state["quota_exhausted_backends"] == {}
    assert vendor_quota.backend_available(app, "agy") is True
    records = [
        json.loads(line)
        for line in (app.ai_dir / "llm_usage.jsonl").read_text().splitlines()
    ]
    assert records[-1]["success"] is False
    assert records[-1]["error_category"] == "contract"


def test_non_schema_agy_empty_response_records_contract_without_disabling_backend(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    app.config["ollama_router_enabled"] = False
    app.config["role_model_routes"]["reviewer"] = [
        ["agy", "test-model"],
        ["codex", "gpt-5.6-sol"],
    ]
    monkeypatch.setattr(
        backends, "run_agy_stream", Mock(return_value=_empty_agy_result())
    )
    monkeypatch.setattr(app, "call_codex", Mock(return_value="APPROVED"))

    result = app.call_role_model_routes("reviewer", "Review prompt")

    assert result == "APPROVED"
    assert app.state["quota_exhausted_backends"] == {}
    assert app.state.get("failed_model_routes", []) == []
    assert vendor_quota.backend_available(app, "agy") is True
    records = [
        json.loads(line)
        for line in (app.ai_dir / "llm_usage.jsonl").read_text().splitlines()
    ]
    assert records[-1]["backend"] == "agy"
    assert records[-1]["success"] is False
    assert records[-1]["error_category"] == "contract"


def test_codex_429_path_failure_does_not_disable_backend_or_trigger_quota_fallback(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    app.config["ollama_router_enabled"] = False
    app.config["role_model_routes"]["manager"] = [
        ["codex", "gpt-5.6-sol"],
        ["ollama", "auto"],
    ]
    app.config["backends"]["manager"] = "codex"
    app.config["role_model_backends"]["manager"] = "codex"
    app.config["role_model_tiers"]["manager"] = ["gpt-5.6-sol"]
    monkeypatch.setattr(
        ollama_client, "ollama_auto_candidates", Mock(return_value=["gemma4:latest"])
    )

    monkeypatch.setattr(
        backends,
        "run_model_cli",
        Mock(
            return_value=Mock(
                returncode=1,
                stdout="",
                stderr="error: inspect /tmp/run-4290/codex.log",
            )
        ),
    )
    agy = Mock(return_value="unexpected agy")
    ollama_fallback = Mock(return_value="ollama fallback")
    monkeypatch.setattr(app, "call_agy", agy)
    monkeypatch.setattr(app, "call_agent_ollama_fallback", ollama_fallback)

    result = app.call_agent("manager", "Review prompt")

    assert result == "ollama fallback"
    agy.assert_not_called()
    ollama_fallback.assert_called_once()
    assert app.state["quota_exhausted_backends"] == {}
    assert vendor_quota.backend_available(app, "codex") is True
    records = [
        json.loads(line)
        for line in (app.ai_dir / "llm_usage.jsonl").read_text().splitlines()
    ]
    assert records[-1]["backend"] == "codex"
    assert records[-1]["success"] is False
    assert records[-1]["error_category"] == "RuntimeError"


def test_token_fallback_ignores_contract_error_with_quota_text(
    initialized_orchestrator,
):
    app = initialized_orchestrator
    app.config["role_model_tiers"]["developer_senior"] = ["model-a", "model-b"]
    error = ResponseContractError("HTTP 429 quota exceeded")
    assert backends.token_fallback_model(app, "developer_senior", error) is None


def test_agy_quota_fallback_does_not_disable_agy_on_contract_error(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    app.config["ollama_router_enabled"] = False
    app.config["role_model_routes"]["qa"] = [["agy", "agy-m"], ["ollama", "auto"]]
    monkeypatch.setattr(
        ollama_client, "ollama_auto_candidates", Mock(return_value=["gemma4:latest"])
    )
    monkeypatch.setattr(
        app,
        "call_agy",
        Mock(
            side_effect=ResponseContractError(
                "agy CLI output contract failed: /tmp/pytest-429/agy-contract-a429bcde.json"
            )
        ),
    )
    monkeypatch.setattr(
        app, "call_agent_ollama_fallback", Mock(return_value="ollama ok")
    )

    assert app.call_agent("qa", "prompt") == "ollama ok"
    assert app.state["quota_exhausted_backends"] == {}
    assert vendor_quota.backend_available(app, "agy") is True
