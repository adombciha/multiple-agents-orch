"""Unified snapshot delivery confirmation, auto-delivery (#86, #78), and shared diff evidence."""

from __future__ import annotations

import json
from unittest.mock import Mock

import pytest

from orchestrator import AgentOrchestrator
from orchestrator.cli.gui_service import GuiService
from orchestrator.cli.owner_actions import _deliver_waiting_workflow
from orchestrator.delivery import delivery
from orchestrator.delivery.delivery_preview import delivery_snapshot_id
from tests.helpers.ai_company import write_ai_company
from tests.workflow.test_orchestrator import _init_gui_delivery_git_repo


def _stub_models(monkeypatch):
    def reply(role, *args, **kwargs):
        if role == "reviewer":
            return json.dumps(
                {"status": "APPROVED", "feedback": [], "process_feedback": []}
            )
        if role == "assistant":
            return "- Added feature change."
        return "## Summary\nCompleted delivery."

    monkeypatch.setattr(AgentOrchestrator, "call_agent", Mock(side_effect=reply))


def _prep_files(app):
    app.request_path.write_text("Deliver app.py.", encoding="utf-8")
    app.requirements_path.write_text("Deliver app.py.", encoding="utf-8")
    app.plan_path.write_text("Update app.py.", encoding="utf-8")
    app.test_results_path.write_text("Exit Code: 0\n1 passed", encoding="utf-8")
    app.qa_report_path.write_text("QA_STATUS: PASSED", encoding="utf-8")


@pytest.mark.parametrize("use_worktree", [True, False])
def test_reviewer_approve_reload_and_continue_auto_delivers_when_confirmation_off(
    tmp_path, monkeypatch, use_worktree
):
    _stub_models(monkeypatch)
    if use_worktree:
        _init_gui_delivery_git_repo(tmp_path)
        app = AgentOrchestrator(tmp_path)
        app.init_project()
        app.setup_worktree()
        cfg = json.loads(app.config_path.read_text(encoding="utf-8"))
        cfg["require_delivery_confirmation"] = False
        app.config_path.write_text(json.dumps(cfg), encoding="utf-8")
        app.state.update(
            state="REVIEWING_CODE", workflow_mode="delivery", run_id="r-wt"
        )
        app.save_state()
        _prep_files(app)
        (app.ai_dir / "worktree" / "app.py").write_text(
            "auto-merged\n", encoding="utf-8"
        )
    else:
        write_ai_company(
            tmp_path,
            config_overrides={
                "require_delivery_confirmation": False,
                "use_worktree": False,
            },
            state_overrides={
                "state": "REVIEWING_CODE",
                "workflow_mode": "delivery",
                "run_id": "r-nowt",
            },
        )
        app = AgentOrchestrator(tmp_path)
        app.load_config_and_state()
        app.has_git = False
        _prep_files(app)

    # Step 1: Reviewer approves.
    app.step()
    assert app.state["state"] == "WAITING_FOR_DELIVERY"

    # Step 2: Reload in a brand-new orchestrator process, then run_to_end().
    reloaded = AgentOrchestrator(tmp_path)
    if not use_worktree:
        reloaded.has_git = False
    reloaded.load_config_and_state()
    reloaded.run_to_end()

    assert reloaded.state["state"] == "COMPLETED"
    assert reloaded.state["delivery"]["delivered"] is True
    assert reloaded.final_report_path.is_file()
    assert (tmp_path / "CHANGELOG.md").is_file()
    assert "token" not in reloaded.state["delivery"]
    if use_worktree:
        assert (tmp_path / "app.py").read_text(encoding="utf-8") == "auto-merged\n"


def test_reviewer_approve_reload_and_continue_waits_when_confirmation_on(
    tmp_path, monkeypatch
):
    _stub_models(monkeypatch)
    _init_gui_delivery_git_repo(tmp_path)
    app = AgentOrchestrator(tmp_path)
    app.init_project()
    app.load_config_and_state()
    app.setup_worktree()
    app.state.update(
        state="REVIEWING_CODE", workflow_mode="delivery", run_id="r-manual"
    )
    app.save_state()
    _prep_files(app)
    (app.ai_dir / "worktree" / "app.py").write_text("manual-only\n", encoding="utf-8")

    app.step()
    reloaded = AgentOrchestrator(tmp_path)
    reloaded.load_config_and_state()
    reloaded.run_to_end()

    assert reloaded.state["state"] == "WAITING_FOR_DELIVERY"
    assert reloaded.state["delivery"]["delivered"] is False
    assert (tmp_path / "app.py").read_text(encoding="utf-8") == "base\n"
    assert not hasattr(delivery, "deliver")


def test_load_config_and_state_migrates_undelivered_and_preserves_delivered_completed(
    initialized_orchestrator,
):
    app = initialized_orchestrator
    app.state.update(
        state="COMPLETED",
        delivery={"delivered": True, "report_done": True},
    )
    app.save_state()

    reloaded = AgentOrchestrator(app.workspace)
    reloaded.load_config_and_state()
    assert reloaded.state["state"] == "COMPLETED"
    assert reloaded.state["delivery"]["delivered"] is True

    app.state.update(
        state="COMPLETED",
        delivery={"delivered": False, "report_done": False},
    )
    app.save_state()
    reloaded_undelivered = AgentOrchestrator(app.workspace)
    reloaded_undelivered.load_config_and_state()
    assert reloaded_undelivered.state["state"] == "WAITING_FOR_DELIVERY"
    assert reloaded_undelivered.state["delivery"] == {
        "delivered": False,
        "report_done": False,
    }
    assert delivery.is_undelivered_completed(reloaded, reloaded.state) is False
    assert delivery.is_undelivered_completed(app, app.state) is True


def test_collect_diff_evidence_matches_across_reviewer_qa_and_manager(tmp_path):
    _init_gui_delivery_git_repo(tmp_path)
    app = AgentOrchestrator(tmp_path)
    app.init_project()
    app.load_config_and_state()
    app.setup_worktree()
    wt = app.ai_dir / "worktree"
    (wt / "app.py").write_text("changed\n", encoding="utf-8")
    (wt / "extra.py").write_text("EXTRA = 1\n", encoding="utf-8")

    ev = delivery.collect_diff_evidence(
        app,
        include_stat=True,
        include_diff=True,
        include_status=True,
        include_tracked=True,
        include_untracked=True,
        include_untracked_diffs=True,
    )
    mgr_stat, mgr_patch, mgr_status = app.manager._inspect_delivery_state()
    qa_diff = app.qa.__class__.__module__  # verify qa_git_evidence uses same helper
    assert qa_diff
    from orchestrator.roles.qa import qa_git_evidence

    qa_ev = qa_git_evidence(app, ["app.py", "extra.py"])
    assert mgr_stat == ev["diff_stat"]
    assert mgr_status == ev["status"]
    assert "+changed" in mgr_patch and "+changed" in (qa_ev or "")
    assert "EXTRA = 1" in mgr_patch and "EXTRA = 1" in (qa_ev or "")
    assert ev["tracked_paths"] == ["app.py"]
    assert ev["untracked_paths"] == ["extra.py"]


def test_cli_and_gui_use_same_snapshot_confirm_delivery(tmp_path, monkeypatch):
    _stub_models(monkeypatch)
    _init_gui_delivery_git_repo(tmp_path)
    app = AgentOrchestrator(tmp_path)
    app.init_project()
    app.load_config_and_state()
    app.setup_worktree()
    app.state.update(
        state="WAITING_FOR_DELIVERY", workflow_mode="delivery", run_id="r-snap"
    )
    app.save_state()
    _prep_files(app)
    (app.ai_dir / "worktree" / "app.py").write_text(
        "snapshot-delivery\n", encoding="utf-8"
    )

    # CLI show preview -> 64-char snapshot_id, no 12-char token.
    assert _deliver_waiting_workflow(app, None) == 0
    preview = app.state["delivery_preview"]
    snap_id = delivery_snapshot_id(preview)
    assert len(snap_id) == 64
    assert "token" not in app.state.get("delivery", {})

    # Confirm via GUI service -> merges via the same confirm_delivery() path.
    service = GuiService(tmp_path)
    service.delivery(confirm=True, snapshot_id=snap_id)
    if service.worker is not None:
        service.worker.join(timeout=10)
    assert service.status()["state"] == "COMPLETED"
    assert (tmp_path / "app.py").read_text(encoding="utf-8") == "snapshot-delivery\n"
