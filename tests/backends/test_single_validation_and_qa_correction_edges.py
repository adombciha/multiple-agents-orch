"""Additional edge and error cases for single validation and QA correction (refs #84)."""

import json
from unittest.mock import Mock

import pytest

from orchestrator.backends import backends, model_calls, ollama_client, vendor_quota
from orchestrator.backends.local_resources import LocalResourceBusy
from orchestrator.core.errors import ResponseContractError
from orchestrator.roles import reviewer as reviewer_mod
from orchestrator.roles.manager import SALES_SELECTION_SCHEMA, _require_report
from orchestrator.roles.qa_report import QA_RESPONSE_SCHEMA

UNGROUNDED_FAILURE_JSON = json.dumps(
    {
        "status": "FAILED",
        "summary": "Files exist so initial approval must have been violated.",
        "findings": [],
        "dependency_install_needed": None,
        "test_command_suggestion": None,
    }
)
PASSED_JSON = json.dumps(
    {
        "status": "PASSED",
        "summary": "The requested offline tests passed.",
        "findings": [],
        "dependency_install_needed": None,
        "test_command_suggestion": None,
    }
)


def _configure_routes(app, monkeypatch, role, routes, available=None):
    app.config["ollama_router_enabled"] = False
    app.config["role_model_routes"][role] = [list(route) for route in routes]
    if available is None:
        monkeypatch.setattr(vendor_quota, "backend_available", Mock(return_value=True))
    else:
        monkeypatch.setattr(vendor_quota, "backend_available", available)


def _two_senior_workers(app, monkeypatch):
    app.state["tasks"].append(
        {
            "id": "T2",
            "status": "completed",
            "target_files": ["app.py"],
            "rd_level": "senior",
            "qa_level": "senior",
        }
    )
    monkeypatch.setattr(
        app,
        "allocate_workers",
        Mock(
            return_value=(
                [("qa-1", "senior"), ("qa-2", "senior")],
                {"T1": "qa-1", "T2": "qa-2"},
            )
        ),
    )


def test_mixed_contract_and_transport_errors_raise_plain_runtime_error(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    _configure_routes(app, monkeypatch, "manager", [["codex", "m1"], ["agy", "m2"]])
    codex = Mock(return_value="   ")
    agy = Mock(side_effect=RuntimeError("agy unreachable"))
    monkeypatch.setitem(model_calls.ADAPTERS, "codex", codex)
    monkeypatch.setitem(model_calls.ADAPTERS, "agy", agy)

    with pytest.raises(RuntimeError, match="agy unreachable") as raised:
        model_calls.call_role_model_routes(
            app, "manager", "Write report", response_validator=_require_report
        )

    assert not isinstance(raised.value, ResponseContractError)
    assert codex.call_count == 1
    assert agy.call_count == 1
    failed = app.state.get("failed_model_routes", [])
    assert "codex/m1" not in failed
    assert "agy/m2" in failed


def test_contract_failure_with_unavailable_second_route_raises_plain_runtime_error(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    app.state["quota_exhausted_backends"] = {"agy": 9_999_999_999}
    _configure_routes(
        app,
        monkeypatch,
        "manager",
        [["codex", "m1"], ["agy", "m2"]],
        available=lambda _app, backend: backend == "codex",
    )
    codex = Mock(return_value="   ")
    agy = Mock(return_value="should not run")
    monkeypatch.setitem(model_calls.ADAPTERS, "codex", codex)
    monkeypatch.setitem(model_calls.ADAPTERS, "agy", agy)

    with pytest.raises(RuntimeError, match="quota cooldown") as raised:
        model_calls.call_role_model_routes(
            app, "manager", "Write report", response_validator=_require_report
        )

    assert not isinstance(raised.value, ResponseContractError)
    assert codex.call_count == 1
    agy.assert_not_called()


def test_contract_failure_with_context_exceeded_raises_plain_runtime_error(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    _configure_routes(app, monkeypatch, "manager", [["codex", "m1"], ["agy", "m2"]])
    codex = Mock(return_value="   ")
    agy = Mock(side_effect=ollama_client.InputContextExceeded("prompt too long"))
    monkeypatch.setitem(model_calls.ADAPTERS, "codex", codex)
    monkeypatch.setitem(model_calls.ADAPTERS, "agy", agy)

    with pytest.raises(RuntimeError, match="prompt too long") as raised:
        model_calls.call_role_model_routes(
            app, "manager", "Write report", response_validator=_require_report
        )

    assert not isinstance(raised.value, ResponseContractError)
    assert not isinstance(raised.value, ollama_client.InputContextExceeded)


def test_call_manager_without_schema_validates_once_per_route_across_fallback(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    _configure_routes(app, monkeypatch, "manager", [["codex", "m1"], ["agy", "m2"]])
    monkeypatch.setitem(model_calls.ADAPTERS, "codex", Mock(return_value="bad"))
    monkeypatch.setitem(model_calls.ADAPTERS, "agy", Mock(return_value="good"))
    validator = Mock(side_effect=[False, True])

    result = app.call_manager("p", "s", validator)

    assert result == "good"
    assert validator.call_count == 2


def test_call_manager_without_schema_raises_response_contract_error_when_all_routes_fail(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    _configure_routes(app, monkeypatch, "manager", [["codex", "m1"], ["agy", "m2"]])
    monkeypatch.setitem(model_calls.ADAPTERS, "codex", Mock(return_value="bad1"))
    monkeypatch.setitem(model_calls.ADAPTERS, "agy", Mock(return_value="bad2"))
    validator = Mock(return_value=False)

    with pytest.raises(
        ResponseContractError,
        match="All configured routes failed for manager.*output contract",
    ):
        app.call_manager("p", "s", validator)

    assert validator.call_count == 2


def test_strict_json_contract_stops_before_fallback_for_manager(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    _configure_routes(app, monkeypatch, "manager", [["codex", "m1"], ["agy", "m2"]])
    codex = Mock(return_value='{"use_sales": false}')
    agy = Mock(return_value='{"use_sales": true}')
    monkeypatch.setitem(model_calls.ADAPTERS, "codex", codex)
    monkeypatch.setitem(model_calls.ADAPTERS, "agy", agy)
    validator = Mock(return_value=False)

    with pytest.raises(
        ResponseContractError, match="Strict JSON contract failed for manager"
    ) as raised:
        app.call_manager("p", "s", validator, SALES_SELECTION_SCHEMA)

    assert isinstance(raised.value.__cause__, ResponseContractError)
    assert codex.call_count == 1
    agy.assert_not_called()
    assert validator.call_count == 1


def test_strict_json_contract_stops_before_fallback_for_reviewer(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    app.request_path.write_text("Only modify app.py.", encoding="utf-8")
    app.requirements_path.write_text("Implement app.py.", encoding="utf-8")
    app.plan_path.write_text("Implement app.py.", encoding="utf-8")
    app.test_results_path.write_text("Exit code: 0\n1 passed", encoding="utf-8")
    app.qa_report_path.write_text("QA_STATUS: PASSED\nOK", encoding="utf-8")
    app.state.update(
        state="REVIEWING_CODE",
        tasks=[{"id": "T1", "target_files": ["app.py"], "status": "completed"}],
    )
    _configure_routes(
        app, monkeypatch, "reviewer", [["codex", "auto"], ["agy", "agy-m"]]
    )
    monkeypatch.setattr(app, "consult_specialists", Mock(return_value=""))
    invalid_review = json.dumps(
        {"status": "APPROVED", "feedback": [], "process_feedback": ["needs owner"]}
    )
    codex = Mock(return_value=invalid_review)
    agy = Mock(
        return_value=json.dumps(
            {"status": "APPROVED", "feedback": [], "process_feedback": []}
        )
    )
    monkeypatch.setitem(model_calls.ADAPTERS, "codex", codex)
    monkeypatch.setitem(model_calls.ADAPTERS, "agy", agy)
    spy = Mock(wraps=reviewer_mod.is_code_review)
    monkeypatch.setattr(reviewer_mod, "is_code_review", spy)

    with pytest.raises(
        ResponseContractError, match="Strict JSON contract failed for reviewer"
    ):
        app.step_reviewing_code()

    assert spy.call_count == 1
    assert codex.call_count == 1
    agy.assert_not_called()


def test_qa_correction_transport_failure_marks_route_failed_and_uses_fallback_source(
    qa_app, monkeypatch
):
    _configure_routes(
        qa_app, monkeypatch, "qa_senior", [["codex", "auto"], ["agy", "agy-m"]]
    )
    codex_calls = 0

    def fake_codex(orchestrator, *args, **kwargs):
        nonlocal codex_calls
        codex_calls += 1
        if codex_calls == 1:
            orchestrator._resolved_cloud_model = "gpt-5"
            return UNGROUNDED_FAILURE_JSON
        raise RuntimeError("codex down")

    def fake_agy(orchestrator, *args, **kwargs):
        orchestrator._resolved_cloud_model = "agy-m"
        return PASSED_JSON

    monkeypatch.setattr(backends, "call_codex", fake_codex)
    monkeypatch.setattr(backends, "call_agy", fake_agy)

    qa_app.step_testing()

    assert codex_calls == 2
    assert qa_app.state["state"] == "REVIEWING_CODE"
    assert "codex/auto" in qa_app.state.get("qa_failed_model_routes", [])
    assert qa_app.qa.qa_sources["qa-1"] == {
        "backend": "agy",
        "model": "agy-m",
        "configured_route": "codex/auto",
        "route_index": 1,
        "attempts": 3,
        "fallback": True,
    }
    report = qa_app.qa_report_path.read_text(encoding="utf-8")
    assert "Answered by: agy/agy-m (configured route: codex/auto)" in report
    assert "gpt-5" not in report


def test_qa_correction_busy_stops_before_fallback_and_leaves_route_unmarked(
    qa_app, monkeypatch
):
    _configure_routes(
        qa_app, monkeypatch, "qa_senior", [["codex", "auto"], ["agy", "agy-m"]]
    )
    codex = Mock(
        side_effect=[UNGROUNDED_FAILURE_JSON, LocalResourceBusy("local gpu busy")]
    )
    agy = Mock(return_value=PASSED_JSON)
    monkeypatch.setitem(model_calls.ADAPTERS, "codex", codex)
    monkeypatch.setitem(model_calls.ADAPTERS, "agy", agy)

    qa_app.step_testing()

    assert codex.call_count == 2
    agy.assert_not_called()
    assert qa_app.state["state"] == "WAITING_FOR_OWNER"
    assert qa_app.state["human_review_source"] == "QA_RESPONSE"
    assert qa_app._last_delivery is None
    assert "qa-1" not in qa_app.qa.qa_sources
    assert "codex/auto" not in qa_app.state.get("qa_failed_model_routes", [])


def test_qa_all_routes_contract_exhausted_raises_response_contract_error(
    qa_app, monkeypatch
):
    _configure_routes(
        qa_app, monkeypatch, "qa_senior", [["codex", "m1"], ["agy", "m2"]]
    )
    codex = Mock(return_value=UNGROUNDED_FAILURE_JSON)
    agy = Mock(return_value=UNGROUNDED_FAILURE_JSON)
    monkeypatch.setitem(model_calls.ADAPTERS, "codex", codex)
    monkeypatch.setitem(model_calls.ADAPTERS, "agy", agy)

    def reject(_value):
        raise ResponseContractError("ungrounded qa")

    with pytest.raises(
        ResponseContractError, match="All configured routes failed for qa_senior"
    ):
        model_calls.call_role_model_routes(
            qa_app,
            "qa_senior",
            "Review evidence",
            "Return JSON",
            response_validator=reject,
            response_schema=QA_RESPONSE_SCHEMA,
        )

    assert codex.call_count == 2
    assert agy.call_count == 2
    assert not qa_app.state.get("qa_failed_model_routes")


def test_qa_contract_failure_on_first_route_does_not_skip_it_for_second_worker(
    qa_app, monkeypatch
):
    _two_senior_workers(qa_app, monkeypatch)
    _configure_routes(
        qa_app, monkeypatch, "qa_senior", [["codex", "auto"], ["agy", "agy-m"]]
    )
    codex = Mock(
        side_effect=[UNGROUNDED_FAILURE_JSON, UNGROUNDED_FAILURE_JSON, PASSED_JSON]
    )
    agy = Mock(return_value=PASSED_JSON)
    monkeypatch.setitem(model_calls.ADAPTERS, "codex", codex)
    monkeypatch.setitem(model_calls.ADAPTERS, "agy", agy)

    qa_app.step_testing()

    assert codex.call_count == 3
    assert agy.call_count == 1
    assert qa_app.state["state"] == "REVIEWING_CODE"
    assert "codex/auto" not in qa_app.state.get("qa_failed_model_routes", [])


def test_qa_step_testing_rejects_malformed_json_from_stubbed_call_agent_without_retry(
    qa_app, monkeypatch
):
    call_agent = Mock(return_value="{broken")
    monkeypatch.setattr(qa_app, "call_agent", call_agent)

    qa_app.step_testing()

    assert call_agent.call_count == 1
    assert qa_app.state["state"] == "WAITING_FOR_OWNER"
    assert qa_app.state["human_review_source"] == "QA_RESPONSE"
    report = qa_app.qa_report_path.read_text(encoding="utf-8")
    assert "Invalid QA JSON; no verdict accepted." in report


def test_qa_exhausted_correction_via_contract_clears_last_delivery_and_source(
    qa_app, monkeypatch
):
    _configure_routes(qa_app, monkeypatch, "qa_senior", [["codex", "auto"]])

    def fake_codex(orchestrator, *args, **kwargs):
        orchestrator._resolved_cloud_model = "gpt-5"
        return UNGROUNDED_FAILURE_JSON

    monkeypatch.setattr(backends, "call_codex", fake_codex)

    qa_app.step_testing()

    assert qa_app._last_delivery is None
    assert "qa-1" not in qa_app.qa.qa_sources
    assert qa_app.state["qa_verdicts"] == [
        {"worker": "qa-1", "level": "senior", "status": None}
    ]
    report = qa_app.qa_report_path.read_text(encoding="utf-8")
    assert "gpt-5" not in report
    assert "Answered by" not in report
    assert qa_app.state["human_review_source"] == "QA_RESPONSE"


def test_agy_contract_error_propagates_as_strict_json_contract_error(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    _configure_routes(app, monkeypatch, "manager", [["agy", "agy-m"], ["codex", "m2"]])
    agy = Mock(return_value='{"use_sales": "not-a-bool"}')
    codex = Mock(return_value='{"use_sales": false}')
    monkeypatch.setitem(model_calls.ADAPTERS, "agy", agy)
    monkeypatch.setitem(model_calls.ADAPTERS, "codex", codex)

    with pytest.raises(
        ResponseContractError, match="Strict JSON contract failed for manager"
    ) as raised:
        app.call_manager(
            "p",
            "s",
            lambda r: json.loads(r).get("use_sales") in (True, False),
            SALES_SELECTION_SCHEMA,
        )

    assert agy.call_count == 1
    codex.assert_not_called()
    assert "Diagnostic saved to " in str(raised.value)
    assert list((app.ai_dir / "diagnostics").glob("agy-contract-*.json"))
