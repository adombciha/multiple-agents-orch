"""Edge, error, and caller-level tests for review verdict source recording (#199)."""

from __future__ import annotations

import json
from unittest.mock import Mock

import pytest

from orchestrator.cli.owner_actions import apply_review_decision
from orchestrator.roles.architect import render_architect_review
from orchestrator.roles.reviewer import (
    REVIEW_SCHEMA,
    ReviewerAgent,
    is_code_review,
    render_code_review,
)
from tests.roles.test_review_verdict_source import (
    APPROVED,
    FALLBACK,
    _backends,
    _review_app,
    _saved,
)


def test_role_without_routes_uses_configured_backend_and_warns_on_fallback(
    tmp_path, monkeypatch
):
    app = _review_app(tmp_path, monkeypatch)
    app.config["role_model_routes"]["reviewer"] = [
        ["codex", "auto"],
        ["agy", "auto:gemini-neon-medium"],
    ]
    app.config.setdefault("role_backends", {})["reviewer"] = "codex"
    _backends(
        monkeypatch,
        APPROVED,
        codex=Mock(side_effect=RuntimeError("usage limit reached")),
    )
    warning = Mock()
    monkeypatch.setattr("orchestrator.core.log.log_warning", warning)

    app.step_reviewing_code()

    expected = {
        "backend": "agy",
        "model": "auto:gemini-neon-medium",
        "configured_route": "codex/auto",
        "route_index": 1,
        "attempts": 2,
        "fallback": True,
    }
    assert _saved(app.reviewer_output_json_path)["reviewed_by"] == expected
    assert app._build_delivery_preview("merge")["review_verdicts"]["reviewer"] == {
        "status": "APPROVED",
        **expected,
    }
    assert any(
        "agy/auto:gemini-neon-medium" in call.args[0] and "codex/auto" in call.args[0]
        for call in warning.call_args_list
    )

    no_routes_dir = tmp_path / "no_routes"
    no_routes_dir.mkdir()
    no_routes_app = _review_app(no_routes_dir, monkeypatch)
    no_routes_app.config["role_model_routes"].pop("reviewer", None)
    no_routes_app.config.setdefault("backends", {})["reviewer"] = "codex"
    no_routes_app.config.setdefault("role_backends", {})["reviewer"] = "codex"
    codex_ok = Mock(return_value=json.dumps(APPROVED))
    _, agy_unused = _backends(monkeypatch, APPROVED, codex=codex_ok)

    no_routes_app.step_reviewing_code()

    codex_ok.assert_called_once()
    agy_unused.assert_not_called()
    assert (
        _saved(no_routes_app.reviewer_output_json_path)["reviewed_by"][
            "configured_route"
        ]
        == "codex"
    )


def test_first_route_success_emits_no_mismatch_warning_or_fallback_flag(
    tmp_path, monkeypatch
):
    app = _review_app(tmp_path, monkeypatch)

    def codex(orchestrator, *args, **kwargs):
        orchestrator._resolved_cloud_model = "gpt-5"
        return json.dumps(APPROVED)

    _backends(monkeypatch, codex=codex)
    warning = Mock()
    monkeypatch.setattr("orchestrator.core.log.log_warning", warning)

    app.step_reviewing_code()

    reviewed_by = _saved(app.reviewer_output_json_path)["reviewed_by"]
    preview_verdict = app._build_delivery_preview("merge")["review_verdicts"][
        "reviewer"
    ]
    assert reviewed_by == {
        "backend": "codex",
        "model": "gpt-5",
        "configured_route": "codex/auto",
        "route_index": 0,
        "attempts": 1,
        "fallback": False,
    }
    assert reviewed_by["fallback"] is False
    assert preview_verdict["fallback"] is False
    warning.assert_not_called()


def test_router_reorder_keeps_configured_route_and_marks_fallback_metadata(
    tmp_path, monkeypatch
):
    app = _review_app(tmp_path, monkeypatch)
    app.config["ollama_router_enabled"] = True
    codex, agy = _backends(monkeypatch, APPROVED)
    monkeypatch.setattr(
        "orchestrator.backends.model_router.route_ollama_model_with_router",
        Mock(
            side_effect=lambda _orch, _role, candidates, *_a, **_kw: (
                ["agy", "codex"] if "codex" in candidates else list(candidates)
            )
        ),
    )

    app.step_reviewing_code()

    codex.assert_not_called()
    agy.assert_called_once()
    reviewed_by = _saved(app.reviewer_output_json_path)["reviewed_by"]
    expected = {
        "backend": "agy",
        "model": "agy-x",
        "configured_route": "codex/auto",
        "route_index": 0,
        "attempts": 1,
        "fallback": True,
    }
    assert reviewed_by == expected
    assert app._build_delivery_preview("merge")["review_verdicts"]["reviewer"] == {
        "status": "APPROVED",
        **expected,
    }


def test_architect_and_reviewer_coexist_and_failed_reviewer_keeps_architect(
    tmp_path, monkeypatch
):
    app = _review_app(tmp_path, monkeypatch, "REVIEWING_PLAN", "architect")
    app.config["role_model_routes"]["reviewer"] = [
        ["codex", "auto"],
        ["agy", "agy-x"],
    ]

    def codex_plan(orchestrator, *args, **kwargs):
        orchestrator._resolved_cloud_model = "gpt-plan"
        return json.dumps({"status": "APPROVED", "feedback": []})

    _backends(monkeypatch, codex=codex_plan)
    app.step_reviewing_plan()

    app.state["state"] = "REVIEWING_CODE"
    _backends(monkeypatch, APPROVED)
    app.step_reviewing_code()

    preview = app._build_delivery_preview("merge")
    assert preview["review_verdicts"] == {
        "architect": {
            "status": "APPROVED",
            "backend": "codex",
            "model": "gpt-plan",
            "configured_route": "codex/auto",
            "route_index": 0,
            "attempts": 1,
            "fallback": False,
        },
        "reviewer": {"status": "APPROVED", **FALLBACK},
    }

    _backends(monkeypatch)
    with pytest.raises(RuntimeError, match="All configured routes failed"):
        app.call_agent(
            "reviewer",
            "Review again.",
            response_validator=is_code_review,
            response_schema=REVIEW_SCHEMA,
        )

    assert "reviewer" not in app.state["review_verdicts"]
    assert app.state["review_verdicts"]["architect"]["model"] == "gpt-plan"


def test_non_git_confirm_without_merge_preview_includes_review_verdicts(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    app.has_git = False
    app.request_path.write_text("Check feature.", encoding="utf-8")
    app.requirements_path.write_text("Check feature.", encoding="utf-8")
    app.plan_path.write_text("Check feature.", encoding="utf-8")
    app.test_results_path.write_text("Exit code: 0\n1 passed", encoding="utf-8")
    app.qa_report_path.write_text("QA_STATUS: PASSED", encoding="utf-8")
    app.state.update(
        state="REVIEWING_CODE",
        run_id="run-nongit",
        tasks=[{"id": "T1", "target_files": ["a.py"], "status": "completed"}],
        acceptance_criteria=[
            {
                "id": "AC-01",
                "requirement": "Feature works",
                "kind": "manual",
                "check": "Run manually and observe OK",
                "task_ids": ["T1"],
            }
        ],
    )
    app.record_implementation_approval("approve")
    app.config["ollama_router_enabled"] = False
    app.config["role_model_routes"]["reviewer"] = [
        ["codex", "auto"],
        ["agy", "agy-x"],
    ]
    monkeypatch.setattr(app, "consult_specialists", Mock(return_value=""))
    monkeypatch.setattr(
        "orchestrator.backends.vendor_quota.backend_available", Mock(return_value=True)
    )
    monkeypatch.setattr(
        "orchestrator.backends.ollama_client.ollama_auto_candidates",
        Mock(return_value=["gemma4:e2b"]),
    )
    _backends(monkeypatch, APPROVED)

    app.step_reviewing_code()

    preview = app._build_delivery_preview("confirm_without_merge")
    assert preview["scheduled_operation"] == "confirm_without_merge"
    assert preview["review_verdicts"]["reviewer"] == {"status": "APPROVED", **FALLBACK}


def test_old_state_without_review_verdicts_shows_empty_dict_and_preview_is_copied(
    tmp_path, monkeypatch
):
    app = _review_app(tmp_path, monkeypatch)
    app.state.pop("review_verdicts", None)

    empty_preview = app._build_delivery_preview("merge")
    assert empty_preview["review_verdicts"] == {}

    _backends(monkeypatch, APPROVED)
    app.step_reviewing_code()

    preview = app._build_delivery_preview("merge")
    preview["review_verdicts"]["reviewer"]["status"] = "TAMPERED"
    assert app.state["review_verdicts"]["reviewer"]["status"] == "APPROVED"


def test_owner_pass_after_rejected_review_keeps_rejected_status_and_source_in_preview(
    tmp_path, monkeypatch
):
    app = _review_app(tmp_path, monkeypatch)
    app.state["code_revisions"] = app.config.get("max_revisions", 2)
    app.config["max_plan_escalations"] = 0
    rejected = {
        "status": "REJECTED",
        "feedback": ["a.py: edge case unhandled."],
        "process_feedback": [],
    }
    _backends(monkeypatch, rejected)
    monkeypatch.setattr(app, "escalate_developer_backend", Mock())

    app.step_reviewing_code()

    assert app.state["state"] == "WAITING_FOR_OWNER"
    assert _saved(app.reviewer_output_json_path)["reviewed_by"] == FALLBACK
    assert app.state["review_verdicts"]["reviewer"] == {
        "status": "REJECTED",
        **FALLBACK,
    }
    apply_review_decision(app, "pass")
    assert app.state["state"] == "IMPLEMENTING"

    preview = app._build_delivery_preview("merge")
    assert preview["review_verdicts"]["reviewer"] == {
        "status": "REJECTED",
        **FALLBACK,
    }


def test_rendered_markdown_reviews_do_not_include_reviewed_by_metadata(
    tmp_path, monkeypatch
):
    app = _review_app(tmp_path, monkeypatch, "REVIEWING_PLAN", "architect")
    plan_verdict = {"status": "APPROVED", "feedback": []}
    _backends(monkeypatch, plan_verdict)
    app.step_reviewing_plan()

    plan_md = app.plan_review_path.read_text(encoding="utf-8")
    assert plan_md == render_architect_review(plan_verdict)
    assert "reviewed_by" not in plan_md
    assert "agy-x" not in plan_md

    app.state["state"] = "REVIEWING_CODE"
    app.config["role_model_routes"]["reviewer"] = [
        ["codex", "auto"],
        ["agy", "agy-x"],
    ]
    _backends(monkeypatch, APPROVED)
    app.step_reviewing_code()

    review_md = app.reviewer_output_path.read_text(encoding="utf-8")
    assert review_md == render_code_review(APPROVED)
    assert "reviewed_by" not in review_md
    assert "agy-x" not in review_md


def test_is_code_review_stays_strict_and_saved_review_handles_unusable_json(
    tmp_path, monkeypatch
):
    assert not is_code_review(json.dumps({**APPROVED, "reviewed_by": FALLBACK}))

    app = _review_app(tmp_path, monkeypatch)
    reviewer = ReviewerAgent(app)

    assert reviewer._saved_review() is None

    for raw in (
        "{not json",
        json.dumps(["a", "list"]),
        json.dumps("a string"),
        json.dumps(123),
        json.dumps({**APPROVED, "extra": True}),
    ):
        app.reviewer_output_json_path.write_text(raw, encoding="utf-8")
        assert reviewer._saved_review() is None

    # A list on disk during accepted-changes review must not crash; it re-runs the reviewer.
    _backends(
        monkeypatch,
        {
            "status": "REJECTED",
            "feedback": ["a.py: fix value."],
            "process_feedback": ["Owner must accept existing changes."],
        },
    )
    app.step_reviewing_code()
    preview = app.present_existing_changes()
    apply_review_decision(app, "accept-existing", snapshot_id=preview["id"])
    app.reviewer_output_json_path.write_text(json.dumps(["bad"]), encoding="utf-8")
    _backends(monkeypatch, APPROVED)

    app.step_reviewing_code()

    assert app.state["state"] == "WAITING_FOR_DELIVERY"
    # codex/auto failed in the first review call and was skipped here, so agy answered in 1 attempt.
    assert _saved(app.reviewer_output_json_path)["reviewed_by"] == {
        **FALLBACK,
        "attempts": 1,
    }


def test_stale_delivery_from_another_role_is_not_attributed_to_mocked_reviewer(
    tmp_path, monkeypatch
):
    app = _review_app(tmp_path, monkeypatch)
    app._last_delivery = ("security", "ollama", "gemma4:e2b")
    monkeypatch.setattr(app, "call_agent", Mock(return_value=json.dumps(APPROVED)))

    app.step_reviewing_code()

    assert _saved(app.reviewer_output_json_path) == APPROVED
    assert app.state["review_verdicts"] == {"reviewer": {"status": "APPROVED"}}


def test_agy_first_route_records_resolved_cloud_model(tmp_path, monkeypatch):
    app = _review_app(tmp_path, monkeypatch)
    app.config["role_model_routes"]["reviewer"] = [
        ["agy", "auto"],
        ["codex", "auto"],
    ]

    def agy(orchestrator, *args, **kwargs):
        orchestrator._resolved_cloud_model = "claude-sonnet-x"
        return json.dumps(APPROVED)

    _backends(monkeypatch)
    monkeypatch.setattr("orchestrator.backends.backends.call_agy", agy)

    app.step_reviewing_code()

    assert _saved(app.reviewer_output_json_path)["reviewed_by"] == {
        "backend": "agy",
        "model": "claude-sonnet-x",
        "configured_route": "agy/auto",
        "route_index": 0,
        "attempts": 1,
        "fallback": False,
    }


def test_delivery_preview_invalidates_confirmation_when_review_verdicts_change(
    tmp_path, monkeypatch
):
    app = _review_app(tmp_path, monkeypatch)
    _backends(monkeypatch, APPROVED)
    app.step_reviewing_code()

    app.create_delivery_preview("merge")
    app.state["delivery_preview_presented"] = True
    app.state["delivery_confirmed"] = True
    # Simulate a pre-upgrade preview stored without review_verdicts.
    app.state["delivery_preview"].pop("review_verdicts", None)

    refreshed = app.get_delivery_preview()

    assert refreshed["review_verdicts"]["reviewer"] == {
        "status": "APPROVED",
        **FALLBACK,
    }
    assert app.state["delivery_confirmed"] is False
