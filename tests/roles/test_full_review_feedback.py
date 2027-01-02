"""Review feedback past 2000 characters must not be truncated in repair or re-plan paths."""

from __future__ import annotations

import json
from unittest.mock import Mock

from orchestrator.cli import main as orchestrator_main
from orchestrator.roles.reviewer import render_code_review


def _done_task() -> dict:
    return {
        "id": "T-1",
        "description": "Implement src/a.py and src/b.py",
        "target_files": ["src/a.py", "src/b.py"],
        "status": "completed",
        "rd_level": "senior",
        "qa_level": "senior",
    }


def _long_feedback_items() -> list[str]:
    detail = (
        "validate input boundaries and keep error handling consistent across callers "
        * 3
    ).strip()
    items: list[str] = []
    for index in range(1, 16):
        if index == 12:
            items.append(f"Finding {index:02d} MIDDLE-FINDING in src/b.py: {detail}.")
        elif index == 15:
            items.append(f"Finding {index:02d} LAST-FINDING in src/a.py: {detail}.")
        else:
            items.append(f"Finding {index:02d} in src/a.py: {detail}.")
    return items


def _long_review_payload() -> tuple[list[str], dict, str]:
    items = _long_feedback_items()
    payload = {
        "status": "REJECTED",
        "feedback": items,
        "process_feedback": [],
    }
    rendered = render_code_review(payload)
    assert len(rendered) > 2000
    assert rendered.index("MIDDLE-FINDING") > 2000
    assert "LAST-FINDING" in rendered
    return items, payload, rendered


def _prepare_stage_files(app) -> None:
    app.requirements_path.write_text("requirements", encoding="utf-8")
    app.plan_path.write_text("plan", encoding="utf-8")
    app.test_results_path.write_text("tests", encoding="utf-8")


def test_reviewer_fix_task_keeps_every_finding(initialized_orchestrator, monkeypatch):
    app = initialized_orchestrator
    _prepare_stage_files(app)
    items, payload, _ = _long_review_payload()
    app.state["tasks"] = [_done_task()]
    monkeypatch.setattr(app, "call_agent", Mock(return_value=json.dumps(payload)))
    monkeypatch.setattr(app, "escalate_developer_backend", Mock())

    app.step_reviewing_code()

    fix_task = app.state["tasks"][-1]
    assert fix_task["id"].startswith("FIX-REV-")
    for item in items:
        assert item in fix_task["description"]
    assert "src/b.py" in fix_task["target_files"]
    for path in fix_task["target_files"]:
        assert path in fix_task["description"]


def test_owner_revise_task_keeps_the_full_review(initialized_orchestrator):
    app = initialized_orchestrator
    _, _, long_text = _long_review_payload()
    app.state.update(
        {
            "state": "WAITING_FOR_OWNER",
            "human_review_source": "Reviewer",
            "human_review_details": long_text,
            "resume_state": "IMPLEMENTING",
            "pass_state": "COMPLETED",
            "tasks": [_done_task()],
        }
    )

    orchestrator_main.apply_review_decision(app, "revise", True)

    revise_task = app.state["tasks"][-1]
    assert revise_task["id"].startswith("HUMAN-REVIEW-")
    assert long_text in revise_task["description"]
    assert "src/b.py" in revise_task["target_files"]
    for path in revise_task["target_files"]:
        assert path in revise_task["description"]


def test_replan_requirements_keep_the_full_feedback(initialized_orchestrator):
    app = initialized_orchestrator
    _, _, long_text = _long_review_payload()
    original = "# Original Requirements\n\nKeep behavior intact.\n"
    app.requirements_path.write_text(original, encoding="utf-8")
    app.config["max_plan_escalations"] = 1

    escalated = app.escalate_to_replan_or_pause(
        "Reviewer", long_text, "IMPLEMENTING", "IMPLEMENTING"
    )

    assert escalated is True
    assert app.state["state"] == "DEVELOPING_PLAN"
    updated = app.requirements_path.read_text(encoding="utf-8")
    assert updated.startswith(original)
    assert long_text in updated
