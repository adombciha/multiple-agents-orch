"""The review JSON and delivery preview name who gave each verdict (#199).

These use the real `call_agent`: a mocked one never records a source.
"""

from __future__ import annotations

import json
from unittest.mock import Mock

import pytest

from orchestrator.cli.owner_actions import apply_review_decision
from orchestrator.cli.run_lifecycle import clear_run_state
from orchestrator.core.state import AgentOrchestrator
from orchestrator.roles.reviewer import REVIEW_SCHEMA, is_code_review
from tests.delivery.test_delivery_preview_baseline import _project

APPROVED = {"status": "APPROVED", "feedback": [], "process_feedback": []}
FALLBACK = {
    "backend": "agy",
    "model": "agy-x",
    "configured_route": "codex/auto",
    "route_index": 1,
    "attempts": 2,
    "fallback": True,
}


def _review_app(tmp_path, monkeypatch, state="REVIEWING_CODE", role="reviewer"):
    app, worktree = _project(tmp_path, monkeypatch, {"a.py": b"A = 1\n"})
    (worktree / "a.py").write_bytes(b"A = 2\n")
    app.request_path.write_text("Change a.py.", encoding="utf-8")
    app.requirements_path.write_text("Change a.py.", encoding="utf-8")
    app.plan_path.write_text("Change a.py.", encoding="utf-8")
    app.test_results_path.write_text("Exit code: 0\n1 passed", encoding="utf-8")
    app.qa_report_path.write_text("QA_STATUS: PASSED", encoding="utf-8")
    app.state.update(
        state=state,
        run_id="run-1",
        tasks=[{"id": "T1", "target_files": ["a.py"], "status": "completed"}],
    )
    app.config["ollama_router_enabled"] = False
    app.config["role_model_routes"][role] = [["codex", "auto"], ["agy", "agy-x"]]
    monkeypatch.setattr(app, "consult_specialists", Mock(return_value=""))
    monkeypatch.setattr(
        "orchestrator.backends.vendor_quota.backend_available", Mock(return_value=True)
    )
    monkeypatch.setattr(
        "orchestrator.backends.ollama_client.ollama_auto_candidates",
        Mock(return_value=["gemma4:e2b"]),
    )
    monkeypatch.setattr(
        "orchestrator.backends.backends.call_agy",
        Mock(side_effect=AssertionError("Unexpected agy call")),
    )
    return app


def _backends(monkeypatch, verdict=None, codex=None):
    """Codex fails unless given; agy answers `verdict`, or fails without one."""
    codex = codex or Mock(side_effect=RuntimeError("codex crashed"))
    agy = (
        Mock(return_value=json.dumps(verdict))
        if verdict
        else Mock(side_effect=RuntimeError("agy crashed"))
    )
    monkeypatch.setattr("orchestrator.backends.backends.call_codex", codex)
    monkeypatch.setattr("orchestrator.backends.backends.call_agy", agy)
    monkeypatch.setattr(
        "orchestrator.backends.ollama_client.call_ollama",
        Mock(side_effect=AssertionError("Unexpected ollama call")),
    )
    return codex, agy


def _saved(path):
    return json.loads(path.read_text(encoding="utf-8"))


def test_reviewer_fallback_is_named_in_review_json_and_preview(tmp_path, monkeypatch):
    app = _review_app(tmp_path, monkeypatch)
    _backends(monkeypatch, APPROVED)
    warning = Mock()
    monkeypatch.setattr("orchestrator.core.log.log_warning", warning)

    app.step_reviewing_code()

    assert app.state["state"] == "WAITING_FOR_DELIVERY"
    assert _saved(app.reviewer_output_json_path)["reviewed_by"] == FALLBACK
    preview = app._build_delivery_preview("merge")
    assert preview["review_verdicts"]["reviewer"] == {"status": "APPROVED", **FALLBACK}
    assert any(
        "agy/agy-x" in call.args[0] and "codex/auto" in call.args[0]
        for call in warning.call_args_list
    )


def test_architect_fallback_is_named_in_plan_review_json(tmp_path, monkeypatch):
    app = _review_app(tmp_path, monkeypatch, "REVIEWING_PLAN", "architect")
    _backends(monkeypatch, {"status": "APPROVED", "feedback": []})

    app.step_reviewing_plan()

    assert _saved(app.plan_review_json_path)["reviewed_by"] == FALLBACK
    assert app.state["review_verdicts"]["architect"] == {
        "status": "APPROVED",
        **FALLBACK,
    }


@pytest.mark.parametrize("route_model", ["auto", None])
def test_first_route_verdict_names_the_resolved_cloud_model(
    tmp_path, monkeypatch, route_model
):
    app = _review_app(tmp_path, monkeypatch)
    app.config["role_model_routes"]["reviewer"][0] = ["codex", route_model]

    def codex(orchestrator, *args, **kwargs):
        orchestrator._resolved_cloud_model = "gpt-x"
        return json.dumps(APPROVED)

    _backends(monkeypatch, codex=codex)

    app.step_reviewing_code()

    assert _saved(app.reviewer_output_json_path)["reviewed_by"] == {
        "backend": "codex",
        "model": "gpt-x",
        "configured_route": f"codex/{route_model}",
        "route_index": 0,
        "attempts": 1,
        "fallback": False,
    }


def test_verdict_source_survives_resume(tmp_path, monkeypatch):
    app = _review_app(tmp_path, monkeypatch)
    _backends(monkeypatch, APPROVED)
    app.step_reviewing_code()

    resumed = AgentOrchestrator(app.workspace)
    resumed.load_config_and_state()
    resumed.base_branch = "master"
    resumed.has_git = True

    preview = resumed._build_delivery_preview("merge")
    assert preview["review_verdicts"]["reviewer"] == {"status": "APPROVED", **FALLBACK}


def test_failed_review_call_drops_the_previous_verdict(tmp_path, monkeypatch):
    app = _review_app(tmp_path, monkeypatch)
    _backends(monkeypatch, APPROVED)
    app.step_reviewing_code()
    assert "reviewer" in app.state["review_verdicts"]
    _backends(monkeypatch)

    with pytest.raises(RuntimeError, match="All configured routes failed"):
        app.call_agent(
            "reviewer",
            "Review again.",
            response_validator=is_code_review,
            response_schema=REVIEW_SCHEMA,
        )

    assert "reviewer" not in app.state.get("review_verdicts", {})


def test_accepted_mixed_review_is_still_read_back_with_reviewed_by(
    tmp_path, monkeypatch
):
    app = _review_app(tmp_path, monkeypatch)
    _backends(
        monkeypatch,
        {
            "status": "REJECTED",
            "feedback": ["a.py: fix the value."],
            "process_feedback": ["Owner must resolve approval timing."],
        },
    )
    app.step_reviewing_code()
    preview = app.present_existing_changes()
    apply_review_decision(app, "accept-existing", snapshot_id=preview["id"])
    codex, agy = _backends(monkeypatch)

    app.step_reviewing_code()

    codex.assert_not_called()
    agy.assert_not_called()
    assert app.state["state"] == "IMPLEMENTING"
    assert "a.py: fix the value." in app.state["tasks"][-1]["description"]


def test_reset_drops_review_verdicts(tmp_path, monkeypatch):
    app = _review_app(tmp_path, monkeypatch)
    _backends(monkeypatch, APPROVED)
    app.step_reviewing_code()
    assert "review_verdicts" in app.state
    # The task worktree is deliberately dirty; its removal is not under test.
    monkeypatch.setattr(app, "cleanup_worktree", Mock(return_value=True))

    clear_run_state(app, "PLANNING", reason="reset")

    assert "review_verdicts" not in app.state


def test_unknown_source_is_not_invented(tmp_path, monkeypatch):
    app = _review_app(tmp_path, monkeypatch)
    monkeypatch.setattr(app, "call_agent", Mock(return_value=json.dumps(APPROVED)))

    app.step_reviewing_code()

    assert _saved(app.reviewer_output_json_path) == APPROVED
    assert app.state["review_verdicts"] == {"reviewer": {"status": "APPROVED"}}
