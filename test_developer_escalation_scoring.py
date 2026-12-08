"""Independent regression tests for developer escalation scoring and callers."""

from __future__ import annotations

import json
from unittest.mock import Mock

import requests.adapters

from conftest import write_ai_company
from orchestrator import AgentOrchestrator
from orchestrator.core import backends, ollama_endpoint
from orchestrator.roles.developer import DeveloperAgent


def _spy_offline_http(monkeypatch):
    calls: list[tuple[str, str]] = []
    original_request = ollama_endpoint.request

    def blocked_send(self, request, *args, **kwargs):
        calls.append((request.method, request.url))
        raise requests.ConnectionError(f"Tests are offline; blocked {request.url}")

    endpoint_calls: list[str] = []

    def spy_endpoint_request(orchestrator, send, url: str, **kwargs):
        endpoint_calls.append(url)
        return original_request(orchestrator, send, url, **kwargs)

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", blocked_send)
    monkeypatch.setattr(ollama_endpoint, "request", spy_endpoint_request)
    return calls, endpoint_calls


def test_ollama_escalation_makes_zero_http_or_router_calls_unmocked(
    initialized_orchestrator, monkeypatch
):
    """Leave lookup/discovery unmocked to verify zero Ollama requests hit transport."""
    app = initialized_orchestrator
    app.state["last_developer_role"] = "developer_junior"
    http_calls, endpoint_calls = _spy_offline_http(monkeypatch)
    router = Mock(side_effect=AssertionError("router must not be called"))
    monkeypatch.setattr(backends, "route_ollama_model_with_router", router)
    before = app.config["worker_weights"]["rd"]["junior"]

    app.escalate_developer_backend()

    assert http_calls == []
    assert endpoint_calls == []
    router.assert_not_called()
    assert backends._router_cooldowns == {}
    assert app.config["worker_weights"]["rd"]["junior"] < before
    assert app.state["developer_promotions"]["developer_junior"] == "developer_middle"


def test_promoted_role_is_passed_as_effective_role_to_vendor_lookup(
    initialized_orchestrator, monkeypatch
):
    """After promotion from ollama junior to vendor middle, lookup uses effective_role."""
    app = initialized_orchestrator
    app.state["active_task_id"] = "T-1"
    app.state["last_developer_role"] = "developer_junior"
    app.state["task_developer_promotions"] = {
        "T-1": {"developer_junior": "developer_middle"}
    }
    assert app.get_backend("developer_junior") == "ollama"
    assert app.get_backend("developer_middle") == "codex"
    lookup = Mock(return_value="auto")
    monkeypatch.setattr(app, "get_active_model_for_role", lookup)
    junior_before = app.config["worker_weights"]["rd"]["junior"]

    app.escalate_developer_backend()

    lookup.assert_called_once_with("developer_middle", "codex")
    assert app.config["vendor_scores"]["codex/auto"]["failures"] == 1
    assert app.config["worker_weights"]["rd"]["junior"] == junior_before
    assert (
        app.state["task_developer_promotions"]["T-1"]["developer_junior"]
        == "developer_senior"
    )


def test_promoted_ollama_middle_and_senior_tiers_skip_lookup(
    tmp_path, no_git, monkeypatch
):
    """Middle and top-tier senior Ollama roles skip lookup and penalize effective level."""
    write_ai_company(
        tmp_path,
        config_overrides={
            "backends": {
                "developer_junior": "ollama",
                "developer_middle": "ollama",
                "developer_senior": "ollama",
            }
        },
    )
    app = AgentOrchestrator(tmp_path)
    app.load_config_and_state()
    app.state["last_developer_role"] = "developer_junior"
    app.state["developer_promotions"] = {"developer_junior": "developer_middle"}
    http_calls, endpoint_calls = _spy_offline_http(monkeypatch)
    lookup = Mock(side_effect=AssertionError("no lookup for staff"))
    monkeypatch.setattr(app, "get_active_model_for_role", lookup)

    junior_before = app.config["worker_weights"]["rd"]["junior"]
    middle_before = app.config["worker_weights"]["rd"]["middle"]
    senior_before = app.config["worker_weights"]["rd"]["senior"]

    app.escalate_developer_backend()

    assert app.config["worker_weights"]["rd"]["junior"] == junior_before
    assert app.config["worker_weights"]["rd"]["middle"] < middle_before
    assert app.state["developer_promotions"]["developer_junior"] == "developer_senior"

    middle_after = app.config["worker_weights"]["rd"]["middle"]
    app.escalate_developer_backend()

    assert http_calls == []
    assert endpoint_calls == []
    lookup.assert_not_called()
    assert app.config["worker_weights"]["rd"]["middle"] == middle_after
    assert app.config["worker_weights"]["rd"]["senior"] < senior_before
    assert app.state["developer_promotions"]["developer_junior"] == "developer_senior"


def test_other_task_override_does_not_force_lookup_for_ollama_task(
    initialized_orchestrator, monkeypatch
):
    """Backend override on an unrelated task keeps the active Ollama task lookup-free."""
    app = initialized_orchestrator
    app.state["active_task_id"] = "T-1"
    app.state["task_backend_overrides"] = {"T-2": "codex"}
    app.state["last_developer_role"] = "developer_junior"
    http_calls, endpoint_calls = _spy_offline_http(monkeypatch)
    lookup = Mock(side_effect=AssertionError("no lookup for staff"))
    monkeypatch.setattr(app, "get_active_model_for_role", lookup)

    app.escalate_developer_backend()

    assert http_calls == []
    assert endpoint_calls == []
    lookup.assert_not_called()
    assert app.config.get("vendor_scores", {}) == {}
    assert (
        app.state["task_developer_promotions"]["T-1"]["developer_junior"]
        == "developer_middle"
    )


def test_architect_rejection_escalates_ollama_staff_without_lookup(
    initialized_orchestrator, monkeypatch
):
    """Real Architect rejection path promotes and scores Ollama RD with 0 lookups."""
    app = initialized_orchestrator
    app.requirements_path.write_text("Implement app.py.", encoding="utf-8")
    app.plan_path.write_text("Plan for app.py.", encoding="utf-8")
    app.state.update(state="REVIEWING_PLAN", last_developer_role="developer_junior")
    http_calls, endpoint_calls = _spy_offline_http(monkeypatch)
    lookup = Mock(side_effect=AssertionError("no lookup for staff"))
    monkeypatch.setattr(app, "get_active_model_for_role", lookup)
    monkeypatch.setattr(app, "consult_specialists", Mock(return_value=""))
    monkeypatch.setattr(
        app,
        "call_agent",
        Mock(return_value=json.dumps({"status": "REJECTED", "feedback": ["Gap"]})),
    )
    before = app.config["worker_weights"]["rd"]["junior"]

    app.step_reviewing_plan()

    assert http_calls == []
    assert endpoint_calls == []
    lookup.assert_not_called()
    assert app.config["worker_weights"]["rd"]["junior"] < before
    assert app.state["developer_promotions"]["developer_junior"] == "developer_middle"


def test_qa_failure_escalates_ollama_staff_without_lookup(
    initialized_orchestrator, monkeypatch
):
    """Real QA failure path promotes and scores Ollama RD with 0 lookups."""
    app = initialized_orchestrator
    app.request_path.write_text("Only modify app.py.", encoding="utf-8")
    app.requirements_path.write_text("Implement app.py.", encoding="utf-8")
    app.plan_path.write_text("Implement app.py.", encoding="utf-8")
    app.state.update(
        state="TESTING",
        last_developer_role="developer_junior",
        tasks=[
            {
                "id": "T1",
                "status": "completed",
                "target_files": ["app.py"],
                "rd_level": "junior",
                "qa_level": "senior",
            }
        ],
    )
    http_calls, endpoint_calls = _spy_offline_http(monkeypatch)
    lookup = Mock(side_effect=AssertionError("no lookup for staff"))
    monkeypatch.setattr(app, "get_active_model_for_role", lookup)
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
    before = app.config["worker_weights"]["rd"]["junior"]

    app.step_testing()

    assert http_calls == []
    assert endpoint_calls == []
    lookup.assert_not_called()
    assert app.config["worker_weights"]["rd"]["junior"] < before
    assert app.state["developer_promotions"]["developer_junior"] == "developer_middle"


def test_reviewer_rejection_escalates_ollama_staff_without_lookup(
    initialized_orchestrator, monkeypatch
):
    """Real Reviewer rejection path promotes and scores Ollama RD with 0 lookups."""
    app = initialized_orchestrator
    app.request_path.write_text("Only modify app.py.", encoding="utf-8")
    app.requirements_path.write_text("Implement app.py.", encoding="utf-8")
    app.plan_path.write_text("Implement app.py.", encoding="utf-8")
    app.test_results_path.write_text("Exit code: 0\n1 passed", encoding="utf-8")
    app.qa_report_path.write_text("QA_STATUS: PASSED\nAll passed.", encoding="utf-8")
    app.state.update(
        state="REVIEWING_CODE",
        last_developer_role="developer_junior",
        tasks=[{"id": "T1", "target_files": ["app.py"], "status": "completed"}],
    )
    http_calls, endpoint_calls = _spy_offline_http(monkeypatch)
    lookup = Mock(side_effect=AssertionError("no lookup for staff"))
    monkeypatch.setattr(app, "get_active_model_for_role", lookup)
    monkeypatch.setattr(app, "consult_specialists", Mock(return_value=""))
    monkeypatch.setattr(
        app,
        "call_agent",
        Mock(
            return_value=json.dumps(
                {
                    "status": "REJECTED",
                    "feedback": ["app.py: fix return value."],
                    "process_feedback": [],
                }
            )
        ),
    )
    before = app.config["worker_weights"]["rd"]["junior"]

    app.step_reviewing_code()

    assert http_calls == []
    assert endpoint_calls == []
    lookup.assert_not_called()
    assert app.config["worker_weights"]["rd"]["junior"] < before
    assert app.state["developer_promotions"]["developer_junior"] == "developer_middle"


def test_developer_retry_escalates_ollama_staff_without_lookup(
    initialized_orchestrator, monkeypatch
):
    """Real Developer retry path promotes and scores Ollama RD with 0 lookups."""
    app = initialized_orchestrator
    task = {"id": "T1", "description": "Implement app.py", "revisions": 0}
    app.state.update(
        state="IMPLEMENTING",
        last_developer_role="developer_junior",
        tasks=[task],
    )
    http_calls, endpoint_calls = _spy_offline_http(monkeypatch)
    lookup = Mock(side_effect=AssertionError("no lookup for staff"))
    monkeypatch.setattr(app, "get_active_model_for_role", lookup)
    monkeypatch.setattr("orchestrator.roles.developer.brain.remember", Mock())
    before = app.config["worker_weights"]["rd"]["junior"]

    DeveloperAgent(app).retry_task_or_pause(task, "SyntaxError in app.py")

    assert http_calls == []
    assert endpoint_calls == []
    lookup.assert_not_called()
    assert app.config["worker_weights"]["rd"]["junior"] < before
    assert app.state["developer_promotions"]["developer_junior"] == "developer_middle"
