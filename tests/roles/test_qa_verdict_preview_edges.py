"""Edge, error, and caller-level tests for QA verdict preview recording (#199)."""

from __future__ import annotations

from unittest.mock import Mock

import pytest

from orchestrator.backends.local_resources import LocalResourceBusy
from orchestrator.cli import main
from orchestrator.core.state import AgentOrchestrator
from tests.delivery.test_delivery_preview_baseline import _project, _task_commit
from tests.roles.test_qa_json_contract import configure_routes, result


def _setup_git_qa_project(tmp_path, monkeypatch, files=None):
    app, worktree = _project(tmp_path, monkeypatch, files or {"a.py": b"A = 1\n"})
    _task_commit(worktree)
    app.request_path.write_text(
        "Only modify a.py. Do not run real model performance tests.",
        encoding="utf-8",
    )
    app.requirements_path.write_text(app.request_path.read_text(encoding="utf-8"))
    app.plan_path.write_text("Implement a.py and offline tests.", encoding="utf-8")
    app.config["ollama_url"] = "http://localhost:11434"
    app.state.update(
        state="TESTING",
        run_id="run-qa-preview",
        tasks=[
            {
                "id": "T1",
                "status": "completed",
                "target_files": ["a.py"],
                "rd_level": "senior",
                "qa_level": "senior",
            }
        ],
    )
    monkeypatch.setattr(
        app,
        "allocate_workers",
        Mock(return_value=([("qa-1", "senior")], {"T1": "qa-1"})),
    )
    monkeypatch.setattr(app, "run_command", Mock(return_value=(0, "1 passed in 0.01s")))
    monkeypatch.setattr(app, "escalate_developer_backend", Mock())
    monkeypatch.setattr(
        app, "get_active_model_for_role", Mock(return_value="offline-model")
    )
    monkeypatch.setattr("orchestrator.roles.qa.scoring.record_event", Mock())
    return app


def _setup_fallback_codex_to_ollama(app, monkeypatch, responses):
    post = configure_routes(app, monkeypatch, responses)
    app.config["role_model_routes"]["qa_senior"] = [
        ["codex", "auto"],
        ["ollama", "auto"],
    ]
    monkeypatch.setattr(
        "orchestrator.backends.backends.call_codex",
        Mock(side_effect=RuntimeError("codex crashed")),
    )
    return post


def test_missing_qa_verdicts_preview_returns_none(qa_app):
    qa_app.state.pop("qa_verdicts", None)
    fields = qa_app._preview_state_fields()
    assert "qa_verdicts" in fields
    assert fields["qa_verdicts"] is None


def test_full_delivery_preview_includes_qa_verdicts_and_invalidates_stale_confirmation(
    tmp_path, monkeypatch
):
    app = _setup_git_qa_project(tmp_path, monkeypatch)
    _setup_fallback_codex_to_ollama(app, monkeypatch, [result()])

    app.step_testing()

    expected = [
        {
            "worker": "qa-1",
            "level": "senior",
            "status": "PASSED",
            "backend": "ollama",
            "model": "first:v1",
            "configured_route": "codex/auto",
            "route_index": 1,
            "attempts": 2,
            "fallback": True,
        }
    ]
    assert app.state["state"] == "REVIEWING_CODE"
    assert "review_verdicts" not in app.state
    preview = app._build_delivery_preview("merge")
    assert preview["qa_verdicts"] == expected

    # Reload in a fresh orchestrator process and verify preview still carries qa_verdicts.
    resumed = AgentOrchestrator(app.workspace)
    resumed.load_config_and_state()
    resumed.base_branch = "master"
    resumed.has_git = True
    assert resumed._build_delivery_preview("merge")["qa_verdicts"] == expected

    # Simulate an already-confirmed preview created before qa_verdicts existed.
    app.create_delivery_preview("merge")
    app.state["delivery_preview_presented"] = True
    app.state["delivery_confirmed"] = True
    app.state["delivery_preview"].pop("qa_verdicts", None)

    refreshed = app.get_delivery_preview()

    assert refreshed["qa_verdicts"] == expected
    assert app.state["delivery_confirmed"] is False


def test_non_git_confirm_without_merge_preview_includes_qa_verdicts(
    qa_app, monkeypatch
):
    app = qa_app
    app.has_git = False
    app.state["acceptance_criteria"] = [
        {
            "id": "AC-01",
            "requirement": "Feature works",
            "kind": "manual",
            "check": "Run manually and observe OK",
            "task_ids": ["T1"],
        }
    ]
    app.record_implementation_approval("approve")
    _setup_fallback_codex_to_ollama(app, monkeypatch, [result()])

    app.step_testing()

    preview = app._build_delivery_preview("confirm_without_merge")
    assert preview["scheduled_operation"] == "confirm_without_merge"
    assert preview["qa_verdicts"] == [
        {
            "worker": "qa-1",
            "level": "senior",
            "status": "PASSED",
            "backend": "ollama",
            "model": "first:v1",
            "configured_route": "codex/auto",
            "route_index": 1,
            "attempts": 2,
            "fallback": True,
        }
    ]


def test_failed_qa_verdict_is_recorded_and_preserved_after_owner_override(
    qa_app, monkeypatch
):
    app = qa_app
    app.state["code_revisions"] = app.config.get("max_revisions", 2)
    app.config["max_plan_escalations"] = 0
    monkeypatch.setattr(
        app, "run_command", Mock(return_value=(1, "FAILED test_app.py - boom"))
    )
    monkeypatch.setattr(main.scoring, "record_worker_event", Mock())
    _setup_fallback_codex_to_ollama(
        app,
        monkeypatch,
        [result(status="FAILED", summary="Raw test command exited with code 1.")],
    )

    app.step_testing()

    expected = [
        {
            "worker": "qa-1",
            "level": "senior",
            "status": "FAILED",
            "backend": "ollama",
            "model": "first:v1",
            "configured_route": "codex/auto",
            "route_index": 1,
            "attempts": 2,
            "fallback": True,
        }
    ]
    assert app.state["state"] == "WAITING_FOR_OWNER"
    assert app.state["human_review_source"] == "QA"
    assert app.state["qa_verdicts"] == expected

    main.apply_review_decision(app, "pass")

    assert app.state["state"] == "REVIEWING_CODE"
    resumed = AgentOrchestrator(app.workspace)
    resumed.load_config_and_state()
    assert resumed.state["qa_verdicts"] == expected
    assert resumed._preview_state_fields()["qa_verdicts"] == expected


def test_multiple_qa_workers_sharing_level_keep_distinct_verdicts_and_sources(
    qa_app, monkeypatch
):
    app = qa_app
    app.state["tasks"] = [
        {
            "id": "T1",
            "status": "completed",
            "target_files": ["app.py"],
            "rd_level": "senior",
            "qa_level": "senior",
        },
        {
            "id": "T2",
            "status": "completed",
            "target_files": ["app.py"],
            "rd_level": "senior",
            "qa_level": "senior",
        },
    ]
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
    configure_routes(app, monkeypatch, [result(), "{}", "{}", "{}", "{}"])
    app.config["role_model_routes"]["qa_senior"] = [
        ["codex", "auto"],
        ["ollama", "auto"],
    ]
    monkeypatch.setattr(
        "orchestrator.backends.backends.call_codex",
        Mock(side_effect=RuntimeError("codex crashed")),
    )

    app.step_testing()

    assert app.state["state"] == "WAITING_FOR_OWNER"
    assert app.state["human_review_source"] == "QA_RESPONSE"
    assert app.state["qa_verdicts"] == [
        {
            "worker": "qa-1",
            "level": "senior",
            "status": "PASSED",
            "backend": "ollama",
            "model": "first:v1",
            "configured_route": "codex/auto",
            "route_index": 1,
            "attempts": 2,
            "fallback": True,
        },
        {
            "worker": "qa-2",
            "level": "senior",
            "status": None,
        },
    ]
    resumed = AgentOrchestrator(app.workspace)
    resumed.load_config_and_state()
    assert resumed._preview_state_fields()["qa_verdicts"] == app.state["qa_verdicts"]


def test_qa_verdict_records_the_kept_model_after_earlier_rejections(
    qa_app, monkeypatch
):
    app = qa_app
    configure_routes(app, monkeypatch, ["not JSON", "{}", result()])

    app.step_testing()

    assert app.state["qa_verdicts"] == [
        {
            "worker": "qa-1",
            "level": "senior",
            "status": "PASSED",
            "backend": "ollama",
            "model": "second:v1",
            "configured_route": "ollama/auto",
            "route_index": 1,
            "attempts": 3,
            "fallback": True,
        }
    ]


def test_correction_exhaustion_drops_first_attempt_source(qa_app, monkeypatch):
    from orchestrator.backends import backends, vendor_quota

    app = qa_app
    app.config["ollama_router_enabled"] = False
    app.config["role_model_routes"]["qa_senior"] = [["codex", "auto"]]
    monkeypatch.setattr(vendor_quota, "backend_available", Mock(return_value=True))
    calls = {"count": 0}

    def fake_codex(orchestrator, *_args, **_kwargs):
        calls["count"] += 1
        if calls["count"] == 1:
            orchestrator._resolved_cloud_model = "first:v1"
            return result(status="FAILED", summary="Ungrounded failure.")
        raise RuntimeError("All configured routes failed")

    monkeypatch.setattr(backends, "call_codex", fake_codex)

    app.step_testing()

    assert calls["count"] == 2
    assert app.state["qa_verdicts"] == [
        {"worker": "qa-1", "level": "senior", "status": None}
    ]


@pytest.mark.parametrize("failure_mode", ["busy", "missing_command"])
def test_qa_verdicts_cleared_on_disk_after_early_pause(
    qa_app, monkeypatch, failure_mode
):
    app = qa_app
    app.state["qa_verdicts"] = [
        {"worker": "old", "level": "senior", "status": "PASSED"}
    ]
    app.save_state()
    if failure_mode == "busy":
        monkeypatch.setattr(
            app, "call_agent", Mock(side_effect=LocalResourceBusy("busy"))
        )
    else:
        monkeypatch.setattr(
            app, "run_command", Mock(return_value=(127, "pytest: command not found"))
        )

    app.step_testing()

    assert app.state["state"] == "WAITING_FOR_OWNER"
    resumed = AgentOrchestrator(app.workspace)
    resumed.load_config_and_state()
    assert "qa_verdicts" not in resumed.state
    assert resumed._preview_state_fields()["qa_verdicts"] is None


@pytest.mark.parametrize("reason", ["reset", "reject"])
def test_clear_run_state_drops_qa_verdicts(qa_app, monkeypatch, reason):
    app = qa_app
    app.state["qa_verdicts"] = [
        {
            "worker": "qa-1",
            "level": "senior",
            "status": "PASSED",
            "backend": "ollama",
            "model": "first:v1",
            "configured_route": "codex/auto",
        }
    ]
    monkeypatch.setattr(app, "cleanup_worktree", Mock(return_value=True))

    main.clear_run_state(app, "PLANNING", reason=reason)

    assert "qa_verdicts" not in app.state


def test_stale_last_delivery_from_another_role_does_not_leak_into_qa_verdicts(
    qa_app, monkeypatch
):
    app = qa_app
    app._last_delivery = ("qa_middle", "codex", "stale-model")
    monkeypatch.setattr(app, "call_agent", Mock(return_value=result()))

    app.step_testing()

    assert app.state["qa_verdicts"] == [
        {"worker": "qa-1", "level": "senior", "status": "PASSED"}
    ]


def test_qa_verdicts_never_written_to_review_verdicts(qa_app, monkeypatch):
    app = qa_app
    _setup_fallback_codex_to_ollama(app, monkeypatch, [result()])

    app.step_testing()

    assert app.state.get("review_verdicts") is None
