"""Edge cases for complete review feedback: short text, dedup, pause and escalation."""

from __future__ import annotations

import json
from unittest.mock import Mock

from orchestrator.cli import main as orchestrator_main
from orchestrator.core.state import AgentOrchestrator
from orchestrator.roles.reviewer import render_code_review
from tests.roles.test_full_review_feedback import (
    _done_task,
    _long_review_payload,
    _prepare_stage_files,
)


def _reject_with(app, monkeypatch, payload: dict) -> None:
    monkeypatch.setattr(app, "call_agent", Mock(return_value=json.dumps(payload)))
    monkeypatch.setattr(app, "escalate_developer_backend", Mock())
    app.state["state"] = "REVIEWING_CODE"
    app.step_reviewing_code()


def _fix_tasks(app) -> list[dict]:
    return [t for t in app.state["tasks"] if t["id"].startswith("FIX-REV-")]


def test_short_review_description_is_unchanged(initialized_orchestrator, monkeypatch):
    app = initialized_orchestrator
    _prepare_stage_files(app)
    app.state["tasks"] = [_done_task()]
    payload = {
        "status": "REJECTED",
        "feedback": ["Handle the empty input in src/a.py."],
        "process_feedback": [],
    }

    _reject_with(app, monkeypatch, payload)

    assert _fix_tasks(app)[0]["description"] == (
        "Fix Code Review Issues. Feedback from Reviewer:\n"
        + render_code_review(payload)
    )


def test_owner_revise_without_details_still_queues_a_task(initialized_orchestrator):
    app = initialized_orchestrator
    app.state.update(
        state="WAITING_FOR_OWNER",
        human_review_source="Reviewer",
        resume_state="IMPLEMENTING",
        pass_state="COMPLETED",
        tasks=[_done_task()],
    )

    orchestrator_main.apply_review_decision(app, "revise", True)

    task = app.state["tasks"][-1]
    assert task["description"] == "Implement human review revisions:\n"


def test_reviews_differing_only_near_the_end_each_get_a_fix_task(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    _prepare_stage_files(app)
    app.state["tasks"] = [_done_task()]
    _, first, _ = _long_review_payload()
    new_finding = "NEW-TAIL-FINDING in src/b.py: close the file handle."
    second = {**first, "feedback": [*first["feedback"], new_finding]}

    _reject_with(app, monkeypatch, first)
    _reject_with(app, monkeypatch, second)

    tasks = _fix_tasks(app)
    assert len(tasks) == 2
    assert new_finding in tasks[-1]["description"]

    _reject_with(app, monkeypatch, second)

    assert len(_fix_tasks(app)) == 2
    assert app.state["state"] == "IMPLEMENTING"


def test_exhausted_review_replans_with_every_finding(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    _prepare_stage_files(app)
    app.state["tasks"] = [_done_task()]
    app.config.update(max_revisions=0, max_plan_escalations=1)
    items, payload, _ = _long_review_payload()

    _reject_with(app, monkeypatch, payload)

    assert app.state["state"] == "DEVELOPING_PLAN"
    requirements = app.requirements_path.read_text(encoding="utf-8")
    for item in items:
        assert item in requirements


def test_paused_review_then_owner_revise_persists_every_finding(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    _prepare_stage_files(app)
    app.state["tasks"] = [_done_task()]
    app.config.update(max_revisions=0, max_plan_escalations=0)
    items, payload, _ = _long_review_payload()
    _reject_with(app, monkeypatch, payload)
    assert app.state["state"] == "WAITING_FOR_OWNER"

    orchestrator_main.apply_review_decision(app, "revise", True)

    reloaded = AgentOrchestrator(app.workspace)
    reloaded.load_config_and_state()
    task = reloaded.state["tasks"][-1]
    assert task["id"].startswith("HUMAN-REVIEW-")
    for item in items:
        assert item in task["description"]
