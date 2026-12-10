"""Developer penalties go to the backend that delivered the code, not the configured one."""

from __future__ import annotations

import json
from unittest.mock import Mock

import pytest

from orchestrator.core import backends
from orchestrator.main import new_run_state

ROLE = "developer_senior"


def _vendor_first_app(app, monkeypatch):
    app.config["role_model_routes"][ROLE] = [["codex", "auto"], ["ollama", "auto"]]
    assert app.get_backend(ROLE) == "codex"
    monkeypatch.setattr(app, "get_active_model_for_role", Mock(return_value="offline"))
    app.request_path.write_text("Only modify app.py.", encoding="utf-8")
    app.requirements_path.write_text("Implement app.py.", encoding="utf-8")
    app.plan_path.write_text("Implement app.py.", encoding="utf-8")
    app.state.update(
        last_developer_role=ROLE,
        tasks=[
            {
                "id": "T1",
                "status": "completed",
                "target_files": ["app.py"],
                "rd_level": "senior",
                "qa_level": "senior",
            }
        ],
    )
    return app


def _deliver(app, backend, role=ROLE):
    app._call_with_usage(role, backend, "m", "p", None, lambda: "ok")


def _fail(app, monkeypatch):
    """A real `call_agent` whose every route fails."""
    failure = Mock(side_effect=RuntimeError("every route failed"))
    monkeypatch.setattr(app, "call_role_model_routes", failure)
    with pytest.raises(RuntimeError, match="every route failed"):
        app.call_agent(ROLE, "p")


def _codex_failures(app):
    return sum(
        score.get("failures", 0)
        for key, score in app.config.get("vendor_scores", {}).items()
        if key.startswith("codex/")
    )


def _reject_in_review(app, monkeypatch):
    app.test_results_path.write_text("Exit code: 0\n1 passed", encoding="utf-8")
    app.qa_report_path.write_text("QA_STATUS: PASSED\nAll passed.", encoding="utf-8")
    app.state["state"] = "REVIEWING_CODE"
    monkeypatch.setattr(app, "consult_specialists", Mock(return_value=""))
    rejection = {
        "status": "REJECTED",
        "feedback": ["app.py: fix return value."],
        "process_feedback": [],
    }
    monkeypatch.setattr(app, "call_agent", Mock(return_value=json.dumps(rejection)))
    app.step_reviewing_code()


def test_reviewer_rejection_penalizes_ollama_staff_that_delivered_not_configured_codex(
    initialized_orchestrator, monkeypatch
):
    app = _vendor_first_app(initialized_orchestrator, monkeypatch)
    _deliver(app, "ollama")
    before = app.config["worker_weights"]["rd"]["senior"]

    _reject_in_review(app, monkeypatch)

    assert app.config["worker_weights"]["rd"]["senior"] < before
    assert _codex_failures(app) == 0


def test_qa_failure_penalizes_ollama_staff_that_delivered_not_configured_codex(
    initialized_orchestrator, monkeypatch
):
    app = _vendor_first_app(initialized_orchestrator, monkeypatch)
    _deliver(app, "ollama")
    app.state["state"] = "TESTING"
    monkeypatch.setattr(
        app,
        "allocate_workers",
        Mock(return_value=([("qa-1", "senior")], {"T1": "qa-1"})),
    )
    monkeypatch.setattr(app, "run_command", Mock(return_value=(1, "AssertionError")))
    monkeypatch.setattr(
        app,
        "call_agent",
        Mock(return_value="QA_STATUS: FAILED\napp.py: assertion failed."),
    )
    monkeypatch.setattr("orchestrator.roles.qa.brain.remember", Mock())
    before = app.config["worker_weights"]["rd"]["senior"]

    app.step_testing()

    assert app.config["worker_weights"]["rd"]["senior"] < before
    assert _codex_failures(app) == 0


def test_penalty_falls_back_to_configured_backend_without_a_recorded_delivery(
    initialized_orchestrator, monkeypatch
):
    app = _vendor_first_app(initialized_orchestrator, monkeypatch)
    before = app.config["worker_weights"]["rd"]["senior"]

    _reject_in_review(app, monkeypatch)

    assert app.config["vendor_scores"]["codex/offline"]["failures"] >= 1
    assert app.config["worker_weights"]["rd"]["senior"] == before


def test_failed_call_clears_an_older_delivery_for_the_role(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    _deliver(app, "ollama")
    _deliver(app, "ollama", role="developer_junior")

    _fail(app, monkeypatch)

    assert app.delivered_backend(ROLE, "default") == "default"
    assert app.delivered_backend("developer_junior", "default") == "ollama"


def test_escalation_after_all_routes_fail_blames_configured_backend(
    initialized_orchestrator, monkeypatch
):
    app = _vendor_first_app(initialized_orchestrator, monkeypatch)
    _deliver(app, "ollama")
    _fail(app, monkeypatch)
    before = app.config["worker_weights"]["rd"]["senior"]

    app.escalate_developer_backend()

    assert app.config["vendor_scores"]["codex/offline"]["failures"] == 1
    assert app.config["worker_weights"]["rd"]["senior"] == before


def _fail_in_qa(app, monkeypatch, assignments=None):
    app.state["state"] = "TESTING"
    monkeypatch.setattr(
        app,
        "allocate_workers",
        Mock(return_value=([("qa-1", "senior")], assignments or {"T1": "qa-1"})),
    )
    monkeypatch.setattr(app, "run_command", Mock(return_value=(1, "AssertionError")))
    monkeypatch.setattr(
        app,
        "call_agent",
        Mock(return_value="QA_STATUS: FAILED\napp.py: assertion failed."),
    )
    monkeypatch.setattr("orchestrator.roles.qa.brain.remember", Mock())
    app.step_testing()


def test_reviewer_rejection_penalizes_vendor_that_delivered_for_ollama_configured_staff(
    initialized_orchestrator, monkeypatch
):
    app = _vendor_first_app(initialized_orchestrator, monkeypatch)
    app.config["role_model_routes"]["developer_junior"] = [
        ["ollama", "auto"],
        ["codex", "auto"],
    ]
    assert app.get_backend("developer_junior") == "ollama"
    app.state["last_developer_role"] = "developer_junior"
    app.state["tasks"][0]["rd_level"] = "junior"
    _deliver(app, "codex", role="developer_junior")
    before = app.config["worker_weights"]["rd"]["junior"]

    _reject_in_review(app, monkeypatch)

    assert app.config["vendor_scores"]["codex/offline"]["failures"] == 2
    assert app.config["worker_weights"]["rd"]["junior"] == before
    persisted_config = json.loads(app.config_path.read_text(encoding="utf-8"))
    assert persisted_config["vendor_scores"]["codex/offline"]["failures"] == 2
    persisted_state = json.loads(app.state_path.read_text(encoding="utf-8"))
    assert "_delivered_backends" not in persisted_state


def test_qa_failure_penalizes_vendor_that_delivered_for_ollama_configured_staff(
    initialized_orchestrator, monkeypatch
):
    app = _vendor_first_app(initialized_orchestrator, monkeypatch)
    app.config["role_model_routes"]["developer_junior"] = [
        ["ollama", "auto"],
        ["codex", "auto"],
    ]
    assert app.get_backend("developer_junior") == "ollama"
    app.state["last_developer_role"] = "developer_junior"
    app.state["tasks"][0]["rd_level"] = "junior"
    _deliver(app, "codex", role="developer_junior")
    before = app.config["worker_weights"]["rd"]["junior"]

    _fail_in_qa(app, monkeypatch)

    assert app.config["vendor_scores"]["codex/offline"]["failures"] == 2
    assert app.config["worker_weights"]["rd"]["junior"] == before
    persisted_config = json.loads(app.config_path.read_text(encoding="utf-8"))
    assert persisted_config["vendor_scores"]["codex/offline"]["failures"] == 2
    persisted_state = json.loads(app.state_path.read_text(encoding="utf-8"))
    assert "_delivered_backends" not in persisted_state


def test_qa_failure_penalizes_each_completed_rd_level_by_its_own_delivered_backend(
    initialized_orchestrator, monkeypatch
):
    app = _vendor_first_app(initialized_orchestrator, monkeypatch)
    app.config["role_model_routes"]["developer_junior"] = [
        ["ollama", "auto"],
        ["codex", "auto"],
    ]
    assert app.get_backend("developer_junior") == "ollama"
    assert app.get_backend("developer_senior") == "codex"
    app.state["last_developer_role"] = "developer_senior"
    app.state["tasks"] = [
        {
            "id": "T1",
            "status": "completed",
            "target_files": ["app.py"],
            "rd_level": "junior",
            "qa_level": "senior",
        },
        {
            "id": "T2",
            "status": "completed",
            "target_files": ["helper.py"],
            "rd_level": "senior",
            "qa_level": "senior",
        },
    ]
    _deliver(app, "codex", role="developer_junior")
    _deliver(app, "ollama", role="developer_senior")
    junior_before = app.config["worker_weights"]["rd"]["junior"]
    senior_before = app.config["worker_weights"]["rd"]["senior"]

    _fail_in_qa(app, monkeypatch, assignments={"T1": "qa-1", "T2": "qa-1"})

    assert app.config["worker_weights"]["rd"]["senior"] < senior_before
    assert app.config["worker_weights"]["rd"]["junior"] == junior_before
    assert app.config["vendor_scores"]["codex/offline"]["failures"] == 1


def test_cross_vendor_delivery_penalizes_delivering_vendor_not_configured_vendor(
    initialized_orchestrator, monkeypatch
):
    app = _vendor_first_app(initialized_orchestrator, monkeypatch)
    app.config["role_model_routes"][ROLE] = [["codex", "auto"], ["agy", "auto"]]
    assert app.get_backend(ROLE) == "codex"
    _deliver(app, "agy")
    before = app.config["worker_weights"]["rd"]["senior"]

    _reject_in_review(app, monkeypatch)

    assert app.config["vendor_scores"]["agy/offline"]["failures"] == 2
    assert _codex_failures(app) == 0
    assert app.config["worker_weights"]["rd"]["senior"] == before


def test_end_to_end_implementing_fallback_to_qa_failure_penalizes_delivering_ollama(
    implementation_app, monkeypatch
):
    app = implementation_app
    monkeypatch.setattr("orchestrator.roles.developer.brain.inject_prompt", Mock())
    app.config["ollama_router_enabled"] = False
    app.config["role_model_routes"][ROLE] = [["codex", "auto"], ["ollama", "auto"]]
    assert app.get_backend(ROLE) == "codex"
    monkeypatch.setattr(
        backends, "ollama_auto_candidates", Mock(return_value=["qwen3:8b"])
    )
    app.record_implementation_approval("approve")
    app.state["tasks"][0]["rd_level"] = "senior"
    monkeypatch.setattr(
        app,
        "allocate_workers",
        Mock(return_value=([("rd-senior-1", "senior")], {"T1": "rd-senior-1"})),
    )
    monkeypatch.setattr(
        backends,
        "call_codex",
        Mock(side_effect=RuntimeError("429 Too Many Requests")),
    )
    monkeypatch.setattr(
        backends,
        "call_ollama",
        Mock(return_value="[FILE_START: app.py]\nVALUE = 1\n[FILE_END: app.py]"),
    )

    app.step_implementing()

    assert app.state["state"] == "TESTING"
    after_impl = app.config["worker_weights"]["rd"]["senior"]
    assert after_impl > 1.0
    assert _codex_failures(app) == 0

    lookup = Mock(side_effect=AssertionError("vendor lookup must not run for ollama"))
    monkeypatch.setattr(app, "get_active_model_for_role", lookup)
    _fail_in_qa(app, monkeypatch)

    lookup.assert_not_called()
    assert app.config["worker_weights"]["rd"]["senior"] < after_impl
    assert _codex_failures(app) == 0
    persisted_state = json.loads(app.state_path.read_text(encoding="utf-8"))
    assert "_delivered_backends" not in persisted_state


def test_real_call_agent_all_routes_failing_clears_stale_delivery_and_blames_configured_backend(
    initialized_orchestrator, monkeypatch
):
    app = _vendor_first_app(initialized_orchestrator, monkeypatch)
    app.config["ollama_router_enabled"] = False
    monkeypatch.setattr(
        backends, "ollama_auto_candidates", Mock(return_value=["qwen3:8b"])
    )
    monkeypatch.setattr(
        backends,
        "call_codex",
        Mock(
            side_effect=[
                RuntimeError("transient error"),
                RuntimeError("codex down"),
            ]
        ),
    )
    monkeypatch.setattr(
        backends,
        "call_ollama",
        Mock(side_effect=["ok", RuntimeError("ollama down")]),
    )

    assert app.call_agent(ROLE, "first prompt") == "ok"
    assert app.delivered_backend(ROLE, "codex") == "ollama"

    with pytest.raises(RuntimeError, match="All configured routes failed"):
        app.call_agent(ROLE, "second prompt")

    assert app.delivered_backend(ROLE, "codex") == "codex"
    before = app.config["worker_weights"]["rd"]["senior"]

    app.escalate_developer_backend()

    assert app.config["vendor_scores"]["codex/offline"]["failures"] == 1
    assert app.config["worker_weights"]["rd"]["senior"] == before


def test_promoted_developer_escalation_penalizes_effective_roles_delivered_backend(
    initialized_orchestrator, monkeypatch
):
    app = _vendor_first_app(initialized_orchestrator, monkeypatch)
    app.state["active_task_id"] = "T1"
    app.state["last_developer_role"] = "developer_junior"
    app.state["task_developer_promotions"] = {
        "T1": {"developer_junior": "developer_senior"}
    }
    _deliver(app, "ollama", role="developer_senior")
    lookup = Mock(side_effect=AssertionError("vendor lookup must not run for ollama"))
    monkeypatch.setattr(app, "get_active_model_for_role", lookup)
    junior_before = app.config["worker_weights"]["rd"]["junior"]
    senior_before = app.config["worker_weights"]["rd"]["senior"]

    app.escalate_developer_backend()

    lookup.assert_not_called()
    assert app.config["worker_weights"]["rd"]["senior"] < senior_before
    assert app.config["worker_weights"]["rd"]["junior"] == junior_before
    assert _codex_failures(app) == 0


def test_qa_failure_without_recorded_delivery_falls_back_to_configured_backend(
    initialized_orchestrator, monkeypatch
):
    app = _vendor_first_app(initialized_orchestrator, monkeypatch)
    before = app.config["worker_weights"]["rd"]["senior"]

    _fail_in_qa(app, monkeypatch)

    assert app.config["vendor_scores"]["codex/offline"]["failures"] == 2
    assert app.config["worker_weights"]["rd"]["senior"] == before


def test_a_new_run_on_the_same_orchestrator_does_not_inherit_the_last_runs_delivery(
    initialized_orchestrator, monkeypatch
):
    """The GUI starts every task on one orchestrator with a fresh run state."""
    app = _vendor_first_app(initialized_orchestrator, monkeypatch)
    _deliver(app, "ollama")
    app.state = new_run_state()
    app.state["last_developer_role"] = ROLE
    before = app.config["worker_weights"]["rd"]["senior"]

    app.escalate_developer_backend()  # e.g. the Architect rejects the new run's plan

    assert app.config["worker_weights"]["rd"]["senior"] == before
    assert _codex_failures(app) == 1
