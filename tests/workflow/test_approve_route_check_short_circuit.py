import json
import sys
import time
from unittest.mock import Mock

import pytest

import orchestrator.cli.main as orchestrator_main
from orchestrator.backends import (
    model_router,
    ollama_client,
    ollama_endpoint,
    vendor_quota,
)
from orchestrator.cli import gui_service
from orchestrator.cli.main import AgentOrchestrator
from orchestrator.cli.owner_actions import apply_approve, apply_continue


def _pause(app, monkeypatch, source="Developer", **extra):
    app.state.update(
        state="WAITING_FOR_OWNER",
        human_review_source=source,
        resume_state="IMPLEMENTING",
        pass_state="IMPLEMENTING",
        active_task_id="T-1",
        tasks=[{"id": "T-1", "rd_level": "junior", "revisions": 2}],
        **extra,
    )
    app.save_state()
    monkeypatch.setattr(vendor_quota, "backend_available", Mock(return_value=True))
    monkeypatch.setattr(AgentOrchestrator, "record_implementation_approval", Mock())


def _assert_approves_without_lookup(app, monkeypatch):
    lookups = [Mock(side_effect=AssertionError("must not be called")) for _ in "ab"]
    monkeypatch.setattr(ollama_client, "discover_ollama_chat_models", lookups[0])
    monkeypatch.setattr(model_router, "route_ollama_model_with_router", lookups[1])

    assert apply_approve(app) is True

    assert app.state["state"] == "IMPLEMENTING"
    assert app.state["tasks"][0]["revisions"] == 0
    assert [lookup.call_count for lookup in lookups] == [0, 0]


@pytest.mark.parametrize("source", ["Developer", "Orchestrator"])
def test_approve_without_contract_failures_skips_ollama_discovery_and_router(
    initialized_orchestrator, monkeypatch, source
):
    app = initialized_orchestrator
    _pause(app, monkeypatch, source)

    _assert_approves_without_lookup(app, monkeypatch)


@pytest.mark.parametrize(
    "failures",
    [{"T-1": {}}, {"T-9": {"agy/m": {"error": "bad output"}}}],
    ids=["empty-entry", "other-task"],
)
def test_approve_with_empty_contract_failure_entry_skips_discovery(
    initialized_orchestrator, monkeypatch, failures
):
    app = initialized_orchestrator
    _pause(app, monkeypatch, task_contract_failures=failures)

    _assert_approves_without_lookup(app, monkeypatch)


def test_approve_with_contract_failures_still_checks_routes(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    failures = {"T-1": {"ollama/gemma4:latest": {"error": "bad output"}}}
    _pause(app, monkeypatch, task_contract_failures=failures)
    discover = Mock(return_value=["gemma4:latest"])
    monkeypatch.setattr(ollama_client, "discover_ollama_chat_models", discover)
    monkeypatch.setattr(
        model_router, "route_ollama_model_with_router", Mock(return_value=None)
    )

    assert apply_approve(app) is False

    assert app.state["state"] == "WAITING_FOR_OWNER"
    discover.assert_called_once()


def _forbid_ollama_lookups(monkeypatch, *, include_resolve=False):
    targets = [
        (ollama_client, "discover_ollama_chat_models"),
        (model_router, "route_ollama_model_with_router"),
    ]
    if include_resolve:
        targets.append((ollama_endpoint, "resolve"))
    lookups = []
    for module, attr in targets:
        mock = Mock(side_effect=AssertionError("must not be called"))
        monkeypatch.setattr(module, attr, mock)
        lookups.append(mock)
    return lookups


def _wait_gui_worker(service):
    with service.worker_lock:
        worker = service.worker
    if worker is not None:
        worker.join(timeout=5)
        assert not worker.is_alive()


def _prepare_real_pause(app, *, source="Developer", **extra):
    app.config["ollama_url"] = "auto"
    app.config_path.write_text(json.dumps(app.config), encoding="utf-8")
    app.request_path.write_text("Fix app.py", encoding="utf-8")
    app.plan_path.write_text("Implement T-1 in app.py", encoding="utf-8")
    app.state.update(
        state="WAITING_FOR_OWNER",
        human_review_source=source,
        resume_state="IMPLEMENTING",
        pass_state="IMPLEMENTING",
        active_task_id="T-1",
        tasks=[
            {
                "id": "T-1",
                "rd_level": "junior",
                "revisions": 2,
                "target_files": ["app.py"],
            }
        ],
        task_developer_calls={"T-1": 4},
        task_error_signatures={"T-1": {"sig": 1}},
        task_failed_model_routes={"T-1": ["ollama/gemma4:latest"]},
        **extra,
    )
    app.save_state()


@pytest.mark.parametrize(
    ("argv", "expect_run"),
    [
        (["approve"], False),
        (["approve", "--run"], True),
        (["continue"], True),
    ],
    ids=["cli-approve", "cli-approve-run", "cli-continue"],
)
def test_cli_approve_and_continue_without_contract_failures_skip_ollama_and_http(
    initialized_orchestrator, monkeypatch, argv, expect_run
):
    app = initialized_orchestrator
    _prepare_real_pause(app)

    lookups = _forbid_ollama_lookups(monkeypatch, include_resolve=True)
    run_to_end = Mock()
    monkeypatch.setattr(AgentOrchestrator, "run_to_end", run_to_end)
    monkeypatch.chdir(app.workspace)
    monkeypatch.setattr(sys, "argv", ["orchestrator.py", *argv])

    assert (orchestrator_main.main() or 0) == 0

    saved = json.loads(app.state_path.read_text(encoding="utf-8"))
    assert saved["state"] == "IMPLEMENTING"
    assert saved["tasks"][0]["revisions"] == 0
    assert saved["task_developer_calls"]["T-1"] == 0
    assert "T-1" not in saved["task_error_signatures"]
    assert "T-1" not in saved["task_failed_model_routes"]
    assert saved["implementation_approval"]["decision"] == "approve"
    assert all(lookup.call_count == 0 for lookup in lookups)
    if expect_run:
        run_to_end.assert_called_once()
    else:
        run_to_end.assert_not_called()


@pytest.mark.parametrize("action", ["approve", "continue"])
def test_gui_approve_and_continue_without_contract_failures_skip_discovery(
    initialized_orchestrator, monkeypatch, action
):
    app = initialized_orchestrator
    _prepare_real_pause(app)
    lookups = _forbid_ollama_lookups(monkeypatch, include_resolve=True)
    run_to_end = Mock()
    monkeypatch.setattr(AgentOrchestrator, "run_to_end", run_to_end)

    service = gui_service.GuiService(app.workspace)
    getattr(service, "approve" if action == "approve" else "continue_task")()
    _wait_gui_worker(service)

    assert service.worker_status == {"phase": "idle", "error": ""}
    saved = json.loads(app.state_path.read_text(encoding="utf-8"))
    assert saved["state"] == "IMPLEMENTING"
    assert saved["tasks"][0]["revisions"] == 0
    assert all(lookup.call_count == 0 for lookup in lookups)
    run_to_end.assert_called_once()


def test_gui_approve_surfaces_error_when_all_ollama_routes_failed_contract(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    _prepare_real_pause(
        app,
        task_contract_failures={
            "T-1": {"ollama/gemma4:latest": {"error": "bad output"}}
        },
    )
    discover = Mock(return_value=["gemma4:latest"])
    monkeypatch.setattr(ollama_client, "discover_ollama_chat_models", discover)
    monkeypatch.setattr(
        model_router, "route_ollama_model_with_router", Mock(return_value=None)
    )
    run_to_end = Mock()
    monkeypatch.setattr(AgentOrchestrator, "run_to_end", run_to_end)

    service = gui_service.GuiService(app.workspace)
    service.approve()
    _wait_gui_worker(service)

    assert service.worker_status["phase"] == "failed"
    assert (
        "Developer route contract failures must be cleared before retry."
        in service.worker_status["error"]
    )
    saved = json.loads(app.state_path.read_text(encoding="utf-8"))
    assert saved["state"] == "WAITING_FOR_OWNER"
    discover.assert_called_once()
    run_to_end.assert_not_called()


def test_approve_with_partial_ollama_contract_failure_checks_routes_and_resumes(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    failures = {"T-1": {"ollama/qwen3:8b": {"error": "bad output"}}}
    _pause(app, monkeypatch, task_contract_failures=failures)
    discover = Mock(return_value=["gemma4:latest", "qwen3:8b"])
    router = Mock(return_value=["gemma4:latest", "qwen3:8b"])
    monkeypatch.setattr(ollama_client, "discover_ollama_chat_models", discover)
    monkeypatch.setattr(model_router, "route_ollama_model_with_router", router)

    assert apply_approve(app) is True

    assert app.state["state"] == "IMPLEMENTING"
    assert app.state["tasks"][0]["revisions"] == 0
    assert "T-1" in app.state["task_contract_failures"]
    discover.assert_called_once()
    router.assert_not_called()


@pytest.mark.parametrize(
    "caller",
    [apply_approve, apply_continue],
    ids=["apply_approve", "apply_continue"],
)
def test_clear_route_failures_skips_discovery_even_when_failures_exist(
    initialized_orchestrator, monkeypatch, caller
):
    app = initialized_orchestrator
    failures = {"T-1": {"ollama/gemma4:latest": {"error": "bad output"}}}
    _pause(app, monkeypatch, task_contract_failures=failures)
    lookups = _forbid_ollama_lookups(monkeypatch)

    assert caller(app, clear_route_failures=True) is True

    assert app.state["state"] == "IMPLEMENTING"
    assert "T-1" not in app.state["task_contract_failures"]
    assert all(lookup.call_count == 0 for lookup in lookups)


@pytest.mark.parametrize(
    ("exhausted", "expected_approved"),
    [
        (["ollama"], False),
        (["agy", "ollama"], True),
    ],
    ids=["ollama-unavailable", "all-backends-unavailable"],
)
def test_approve_respects_unavailable_backends_when_contract_failures_exist(
    initialized_orchestrator, monkeypatch, exhausted, expected_approved
):
    app = initialized_orchestrator
    app.config["role_model_routes"]["developer_junior"] = [
        ["agy", "model-a"],
        ["ollama", "auto"],
    ]
    app.state.update(
        state="WAITING_FOR_OWNER",
        human_review_source="Developer",
        resume_state="IMPLEMENTING",
        pass_state="IMPLEMENTING",
        active_task_id="T-1",
        tasks=[{"id": "T-1", "rd_level": "junior", "revisions": 2}],
        task_contract_failures={"T-1": {"agy/model-a": {"error": "bad output"}}},
        quota_exhausted_backends={backend: time.time() + 300 for backend in exhausted},
    )
    app.save_state()
    lookups = _forbid_ollama_lookups(monkeypatch)
    monkeypatch.setattr(AgentOrchestrator, "record_implementation_approval", Mock())

    assert apply_approve(app) is expected_approved

    expected_state = "IMPLEMENTING" if expected_approved else "WAITING_FOR_OWNER"
    assert app.state["state"] == expected_state
    assert all(lookup.call_count == 0 for lookup in lookups)
