"""Edge cases for failures on the QA correction call (#173)."""

import json
from unittest.mock import Mock

import pytest

from orchestrator.backends import model_calls, vendor_quota
from orchestrator.backends.local_resources import LocalResourceBusy
from orchestrator.roles.qa_report import QA_RESPONSE_SCHEMA

UNGROUNDED_FAILURE = json.dumps(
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
        "summary": "unused",
        "findings": [],
        "dependency_install_needed": None,
        "test_command_suggestion": None,
    }
)


def _route_codex(app, monkeypatch, side_effect):
    app.config["ollama_router_enabled"] = False
    app.config["role_model_routes"]["qa_senior"] = [["codex", "auto"]]
    monkeypatch.setattr(vendor_quota, "backend_available", Mock(return_value=True))
    adapter = Mock(side_effect=side_effect)
    monkeypatch.setitem(model_calls.ADAPTERS, "codex", adapter)
    return adapter


def _two_workers(app, monkeypatch):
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


def test_busy_correction_stops_the_round_without_writing_a_report(qa_app, monkeypatch):
    app = qa_app
    _two_workers(app, monkeypatch)
    app.state["qa_dissenting_levels"] = ["senior"]
    existed = app.qa_report_path.exists()
    before = app.qa_report_path.read_text(encoding="utf-8") if existed else None
    call = _route_codex(
        app, monkeypatch, [UNGROUNDED_FAILURE, LocalResourceBusy("busy"), PASSED_JSON]
    )

    app.step_testing()

    assert call.call_count == 2
    assert app.state["state"] == "WAITING_FOR_OWNER"
    assert app.state["human_review_source"] == "QA_RESPONSE"
    assert app.state["qa_dissenting_levels"] == ["senior"]
    assert app.qa_report_path.exists() == existed
    if existed:
        assert app.qa_report_path.read_text(encoding="utf-8") == before


def test_correction_call_keeps_schema_and_validator(qa_app, monkeypatch):
    app = qa_app
    call = _route_codex(app, monkeypatch, [UNGROUNDED_FAILURE, UNGROUNDED_FAILURE])

    app.step_testing()

    first, second = call.call_args_list
    assert second.kwargs["role"] == "qa_senior"
    assert "QA CORRECTION" in second.kwargs["prompt"]
    assert (
        second.kwargs["response_schema"]
        == first.kwargs["response_schema"]
        == QA_RESPONSE_SCHEMA
    )
    assert app.state["human_review_source"] == "QA_RESPONSE"


def test_exhausted_correction_for_only_worker_pauses_without_code_revision(
    qa_app, monkeypatch
):
    app = qa_app
    tasks = list(app.state["tasks"])
    call = _route_codex(
        app, monkeypatch, [UNGROUNDED_FAILURE, RuntimeError("all QA routes failed")]
    )

    app.step_testing()

    assert call.call_count == 2
    assert app.state["state"] == "WAITING_FOR_OWNER"
    assert app.state["human_review_source"] == "QA_RESPONSE"
    assert app.state["resume_state"] == app.state["pass_state"] == "TESTING"
    details = app.state["human_review_details"]
    assert "QA routes exhausted" in details
    assert "all QA routes failed" in details
    assert app.state["tasks"] == tasks
    assert app.state.get("code_revisions", 0) == 0
    app.escalate_developer_backend.assert_not_called()


def test_exhausted_first_call_keeps_its_original_message(qa_app, monkeypatch):
    app = qa_app
    call = Mock(side_effect=[RuntimeError("all QA routes failed")])
    monkeypatch.setattr(app, "call_agent", call)

    app.step_testing()

    assert call.call_count == 1
    report = app.qa_report_path.read_text(encoding="utf-8")
    assert "QA routes exhausted without a valid structured response" in report
    assert "QA correction routes exhausted" not in report
    assert app.state["human_review_source"] == "QA_RESPONSE"


def test_unexpected_error_on_correction_still_propagates(qa_app, monkeypatch):
    app = qa_app
    call = Mock(side_effect=ValueError("bug"))
    monkeypatch.setattr(app, "call_agent", call)

    with pytest.raises(ValueError, match="bug"):
        app.step_testing()
