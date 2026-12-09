import json
from unittest.mock import Mock

import pytest

_BASE_TASK = {
    "id": "T-1",
    "description": "implement",
    "target_files": ["app.py"],
    "status": "pending",
    "complexity": "routine",
    "assignee_level": "junior",
}


def _setup_plan(initialized_orchestrator, monkeypatch, payload):
    initialized_orchestrator.requirements_path.write_text(
        "requirements", encoding="utf-8"
    )
    (initialized_orchestrator.workspace / "app.py").touch()
    monkeypatch.setattr(
        initialized_orchestrator, "call_agent", Mock(return_value="plan")
    )
    monkeypatch.setattr(
        initialized_orchestrator,
        "call_manager",
        Mock(return_value=json.dumps(payload)),
    )


@pytest.mark.parametrize(
    "bad_staffing",
    [
        None,
        {"rd": 2, "qa": 1},
        [],
        {"rd": {"senior": "two"}, "qa": {"senior": 1}},
    ],
)
def test_developing_plan_pauses_instead_of_crashing_on_malformed_staffing(
    initialized_orchestrator, monkeypatch, bad_staffing
):
    _setup_plan(
        initialized_orchestrator,
        monkeypatch,
        {"tasks": [dict(_BASE_TASK)], "staffing": bad_staffing},
    )

    initialized_orchestrator.step_developing_plan()

    assert initialized_orchestrator.state["state"] == "WAITING_FOR_OWNER"
    assert initialized_orchestrator.state["human_review_source"] == "Manager"
    assert (
        "staffing"
        in initialized_orchestrator.state["human_review_details"].splitlines()[0]
    )


def test_developing_plan_accepts_numeric_string_staffing_counts(
    initialized_orchestrator, monkeypatch
):
    _setup_plan(
        initialized_orchestrator,
        monkeypatch,
        {
            "tasks": [dict(_BASE_TASK)],
            "staffing": {
                "rd": {"senior": "1", "junior": "2"},
                "qa": {"senior": "1", "junior": "1"},
            },
        },
    )

    initialized_orchestrator.step_developing_plan()

    assert initialized_orchestrator.state["state"] == "REVIEWING_PLAN"
    assert initialized_orchestrator.state["staffing"] == {
        "rd": {"senior": 1, "junior": 2},
        "qa": {"senior": 1, "junior": 1},
    }


def test_developing_plan_keeps_previous_staffing_when_plan_omits_it(
    initialized_orchestrator, monkeypatch
):
    previous_staffing = {"rd": {"junior": 1}, "qa": {"junior": 1}}
    initialized_orchestrator.state["staffing"] = previous_staffing
    _setup_plan(
        initialized_orchestrator,
        monkeypatch,
        {"tasks": [dict(_BASE_TASK)]},
    )

    initialized_orchestrator.step_developing_plan()

    assert initialized_orchestrator.state["state"] == "REVIEWING_PLAN"
    assert initialized_orchestrator.state["staffing"] == previous_staffing
