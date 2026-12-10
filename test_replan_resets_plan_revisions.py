import json
from unittest.mock import Mock

import pytest


def _spend_plan_revisions(app, escalations=0):
    app.config["max_revisions"] = 2
    app.config["max_plan_escalations"] = 1
    app.state.update(plan_revisions=2, code_revisions=2, plan_escalations=escalations)


@pytest.mark.parametrize(
    "source, pass_state",
    [
        ("QA", "REVIEWING_CODE"),
        ("Reviewer", "REVIEWING_CODE"),
        ("Developer", "IMPLEMENTING"),
    ],
)
def test_escalation_resets_plan_revisions(initialized_orchestrator, source, pass_state):
    app = initialized_orchestrator
    _spend_plan_revisions(app)

    assert app.escalate_to_replan_or_pause(source, "failed", "IMPLEMENTING", pass_state)

    assert app.state["state"] == "DEVELOPING_PLAN"
    assert app.state["plan_revisions"] == 0
    persisted = json.loads(app.state_path.read_text(encoding="utf-8"))
    assert persisted["plan_revisions"] == 0


def test_exhausted_escalation_keeps_plan_revisions(initialized_orchestrator):
    app = initialized_orchestrator
    _spend_plan_revisions(app, escalations=1)

    assert not app.escalate_to_replan_or_pause(
        "QA", "failed", "IMPLEMENTING", "REVIEWING_CODE"
    )

    assert app.state["plan_revisions"] == 2


def test_replanned_plan_gets_architect_revision_after_escalation(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    _spend_plan_revisions(app)
    app.escalate_to_replan_or_pause("QA", "failed", "IMPLEMENTING", "REVIEWING_CODE")
    app.requirements_path.write_text("requirements", encoding="utf-8")
    app.plan_path.write_text("plan", encoding="utf-8")
    monkeypatch.setattr(
        app,
        "call_agent",
        Mock(return_value='{"status":"REJECTED","feedback":["fix it"]}'),
    )
    monkeypatch.setattr(app, "escalate_developer_backend", Mock())
    app.state["state"] = "REVIEWING_PLAN"

    app.step_reviewing_plan()

    assert app.state["state"] == "DEVELOPING_PLAN"
    assert app.state["plan_revisions"] == 1
