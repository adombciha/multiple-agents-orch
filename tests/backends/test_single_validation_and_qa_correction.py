"""Verify single validation and single QA correction inside core/model_calls (refs #84)."""

import json
from unittest.mock import Mock

import pytest

from orchestrator.backends import backends, model_calls, vendor_quota
from orchestrator.core.errors import ResponseContractError
from orchestrator.roles import reviewer as reviewer_mod
from orchestrator.roles.manager import SALES_SELECTION_SCHEMA, _require_report
from orchestrator.roles.task_planning import TASK_PLAN_SCHEMA, is_task_plan_response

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
APPROVED_JSON = json.dumps(
    {"status": "APPROVED", "feedback": [], "process_feedback": []}
)


def _configure_codex(app, monkeypatch, role, routes=None):
    app.config["ollama_router_enabled"] = False
    app.config["role_model_routes"][role] = routes or [["codex", "auto"]]
    monkeypatch.setattr(vendor_quota, "backend_available", Mock(return_value=True))


def test_call_manager_validates_response_only_once(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    _configure_codex(app, monkeypatch, "manager")
    monkeypatch.setitem(
        model_calls.ADAPTERS, "codex", Mock(return_value='{"use_sales": false}')
    )
    validator = Mock(return_value=True)

    result = app.call_manager("p", "s", validator, SALES_SELECTION_SCHEMA)

    assert result == '{"use_sales": false}'
    assert validator.call_count == 1


def test_reviewer_validates_code_review_only_once(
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
    _configure_codex(app, monkeypatch, "reviewer")
    monkeypatch.setattr(app, "consult_specialists", Mock(return_value=""))
    monkeypatch.setitem(model_calls.ADAPTERS, "codex", Mock(return_value=APPROVED_JSON))
    spy = Mock(wraps=reviewer_mod.is_code_review)
    monkeypatch.setattr(reviewer_mod, "is_code_review", spy)

    app.step_reviewing_code()

    assert spy.call_count == 1
    assert app.state["state"] == "WAITING_FOR_DELIVERY"


def test_qa_step_testing_does_not_run_second_correction_loop_outside_model_calls(
    qa_app, monkeypatch
):
    call_agent = Mock(return_value="QA_STATUS: FAILED\nungrounded claim")
    monkeypatch.setattr(qa_app, "call_agent", call_agent)

    qa_app.step_testing()

    assert call_agent.call_count == 1


def test_qa_correction_runs_once_per_route_inside_model_calls_with_single_call_agent(
    qa_app, monkeypatch
):
    _configure_codex(
        qa_app, monkeypatch, "qa_senior", [["codex", "auto"], ["agy", "agy-m"]]
    )
    call_agent_spy = Mock(wraps=qa_app.call_agent)
    monkeypatch.setattr(qa_app, "call_agent", call_agent_spy)
    codex_adapter = Mock(side_effect=[UNGROUNDED_FAILURE_JSON, UNGROUNDED_FAILURE_JSON])
    agy_adapter = Mock(return_value=PASSED_JSON)
    monkeypatch.setitem(model_calls.ADAPTERS, "codex", codex_adapter)
    monkeypatch.setitem(model_calls.ADAPTERS, "agy", agy_adapter)

    qa_app.step_testing()

    assert call_agent_spy.call_count == 1
    assert codex_adapter.call_count == 2
    assert (
        "QA CORRECTION (one attempt on this route):"
        in codex_adapter.call_args_list[1].kwargs["prompt"]
    )
    assert agy_adapter.call_count == 1
    assert qa_app.state["state"] == "REVIEWING_CODE"


def test_strict_json_contract_failure_raises_response_contract_error_and_pauses_developing_plan(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    app.requirements_path.write_text("Add an answer.", encoding="utf-8")
    _configure_codex(app, monkeypatch, "manager")
    missing_criteria = json.dumps(
        {
            "tasks": [
                {"id": "T1", "description": "Add answer", "target_files": ["answer.py"]}
            ]
        }
    )
    monkeypatch.setitem(
        model_calls.ADAPTERS, "codex", Mock(return_value=missing_criteria)
    )

    with pytest.raises(
        ResponseContractError, match="Strict JSON contract failed for manager"
    ):
        model_calls.call_role_model_routes(
            app,
            "manager",
            "Build a task plan",
            "Return JSON only",
            response_validator=lambda r: is_task_plan_response(
                r, require_acceptance=True
            ),
            response_schema=TASK_PLAN_SCHEMA,
        )

    app.step_developing_plan()

    assert app.state["state"] == "WAITING_FOR_OWNER"
    assert app.state["human_review_source"] == "Manager"
    assert app.state["resume_state"] == "DEVELOPING_PLAN"
    assert not app.plan_path.exists()


def test_all_contract_failures_without_schema_raises_response_contract_error(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    _configure_codex(app, monkeypatch, "manager", [["codex", "m1"], ["agy", "m2"]])
    codex_adapter = Mock(return_value="   ")
    agy_adapter = Mock(return_value="   ")
    monkeypatch.setitem(model_calls.ADAPTERS, "codex", codex_adapter)
    monkeypatch.setitem(model_calls.ADAPTERS, "agy", agy_adapter)

    with pytest.raises(
        ResponseContractError,
        match="All configured routes failed for manager.*empty final report",
    ):
        model_calls.call_role_model_routes(
            app, "manager", "Write report", response_validator=_require_report
        )

    assert codex_adapter.call_count == 1
    assert agy_adapter.call_count == 1


def test_qa_exhausted_correction_clears_last_delivery_on_orchestrator(
    qa_app, monkeypatch
):
    _configure_codex(qa_app, monkeypatch, "qa_senior")
    calls = 0

    def fake_codex(orchestrator, *args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            orchestrator._resolved_cloud_model = "gpt-5"
            return UNGROUNDED_FAILURE_JSON
        raise RuntimeError("codex down")

    monkeypatch.setattr(backends, "call_codex", fake_codex)

    qa_app.step_testing()

    assert qa_app._last_delivery is None
    assert "qa-1" not in qa_app.qa.qa_sources
    assert qa_app.state["qa_verdicts"] == [
        {"worker": "qa-1", "level": "senior", "status": None}
    ]
    assert qa_app.state["human_review_source"] == "QA_RESPONSE"
