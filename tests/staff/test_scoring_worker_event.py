"""Extra checks for scoring.record_worker_event beyond the coder's tests."""

from __future__ import annotations

from unittest.mock import Mock

from orchestrator.cli.owner_actions import apply_review_decision
from orchestrator.staff import scoring


def test_worker_event_returns_the_updated_staff_weight(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    monkeypatch.setattr(
        app, "get_active_model_for_role", Mock(side_effect=AssertionError)
    )

    result = scoring.record_worker_event(
        app, "rd", "junior", "ollama", "developer_junior", 1.0
    )

    assert result == app.config["worker_weights"]["rd"]["junior"]


def test_worker_event_goes_through_module_record_event(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    monkeypatch.setattr(app, "get_active_model_for_role", Mock(return_value="m1"))
    record = Mock(return_value=0.5)
    monkeypatch.setattr(scoring, "record_event", record)

    result = scoring.record_worker_event(app, "qa", "senior", "agy", "qa_senior", -0.5)

    assert result == 0.5
    record.assert_called_once_with(app, "qa", "senior", "agy", "m1", -0.5)


def test_qa_override_vendor_backend_still_records_model(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    app.state.update(
        state="WAITING_FOR_OWNER",
        human_review_source="QA",
        pass_state="REVIEWING_CODE",
        qa_dissenting_levels=["senior"],
    )
    monkeypatch.setattr(app, "get_backend", Mock(return_value="codex"))
    lookup = Mock(return_value="auto")
    monkeypatch.setattr(app, "get_active_model_for_role", lookup)

    apply_review_decision(app, "pass")

    lookup.assert_called_once_with("qa_senior", "codex")
    assert "codex/auto" in app.config["vendor_scores"]
