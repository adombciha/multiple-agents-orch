"""A failing QA correction call is handled like a failing first QA call (#173)."""

import json
from unittest.mock import Mock

from orchestrator.backends import model_calls, vendor_quota
from orchestrator.backends.local_resources import LocalResourceBusy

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
        "summary": "The requested offline tests passed.",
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


def test_busy_resource_on_qa_correction_pauses_for_resume_and_preserves_tasks(
    qa_app, monkeypatch
):
    app = qa_app
    tasks = list(app.state["tasks"])
    call = _route_codex(
        app,
        monkeypatch,
        [
            UNGROUNDED_FAILURE,
            LocalResourceBusy("Local inference resource remained busy for 60s"),
        ],
    )

    app.step_testing()

    assert call.call_count == 2
    assert app.state["state"] == "WAITING_FOR_OWNER"
    assert app.state["human_review_source"] == "QA_RESPONSE"
    assert app.state["resume_state"] == app.state["pass_state"] == "TESTING"
    assert "Local inference resource busy" in app.state["human_review_details"]
    assert app.state["tasks"] == tasks
    assert app.state.get("code_revisions", 0) == 0
    app.escalate_developer_backend.assert_not_called()


def test_exhausted_routes_on_qa_correction_mark_only_that_worker_invalid(
    qa_app, monkeypatch
):
    app = qa_app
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
    call = _route_codex(
        app,
        monkeypatch,
        [
            UNGROUNDED_FAILURE,
            UNGROUNDED_FAILURE,
            PASSED_JSON,
        ],
    )

    app.step_testing()

    assert call.call_count == 3
    assert app.state["human_review_source"] == "QA_RESPONSE"
    assert app.state["resume_state"] == "TESTING"
    assert "qa-1" in app.state["human_review_details"]
    report = app.qa_report_path.read_text(encoding="utf-8")
    assert "## qa-2" in report
    assert "The requested offline tests passed." in report
    assert "QA routes exhausted" in report
    assert app.state.get("code_revisions", 0) == 0
