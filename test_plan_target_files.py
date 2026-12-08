"""Planning roles cannot read files, so the program lists them and checks targets."""

import json
from unittest.mock import Mock

from orchestrator.core.project_files import missing_target_files, project_file_inventory

REQUEST = "Fix DeveloperAgent.parse_and_write_files"


def _write(root, relative, content=""):
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _plan(app, monkeypatch, target="agents/developer.py", **task_fields):
    """Run DEVELOPING_PLAN once with a one-task plan; return the two model mocks."""
    app.requirements_path.write_text(REQUEST, encoding="utf-8")
    app.request_path.write_text(REQUEST, encoding="utf-8")
    task = {"id": "T-1", "description": "fix", "target_files": [target], **task_fields}
    plan = {
        "tasks": [task],
        "staffing": {"rd": {"junior": 1}, "qa": {"junior": 1}},
        "acceptance_criteria": [
            {
                "requirement": "fixed",
                "kind": "manual",
                "check": "inspect",
                "task_ids": ["T-1"],
            }
        ],
    }
    manager = Mock(return_value=json.dumps(plan))
    agent = Mock()
    monkeypatch.setattr(app, "call_manager", manager)
    monkeypatch.setattr(app, "call_agent", agent)
    app.step_developing_plan()
    return manager, agent


def test_planning_prompt_names_file_that_defines_requested_symbol(
    initialized_orchestrator, monkeypatch
):
    root = initialized_orchestrator.workspace
    for index in range(450):
        _write(root, f"pkg/f{index:03}.py")
    # Sorts after the 400 listed files, so only the definitions section names it.
    _write(
        root,
        "zzz/roles/developer.py",
        "class DeveloperAgent:\n    def parse_and_write_files(self):\n        pass\n",
    )
    _write(root, ".hidden/x.py", "class DeveloperAgent:\n    pass\n")

    manager, _ = _plan(initialized_orchestrator, monkeypatch, target="pkg/f000.py")

    prompt = manager.call_args.args[0]
    assert "- zzz/roles/developer.py: DeveloperAgent, parse_and_write_files\n" in prompt
    assert "- pkg/f000.py" in prompt
    assert "(list truncated: " in prompt
    assert ".hidden/x.py" not in prompt


def test_plan_with_missing_target_pauses_without_model_call(
    initialized_orchestrator, monkeypatch
):
    manager, agent = _plan(initialized_orchestrator, monkeypatch)

    state = initialized_orchestrator.state
    assert state["state"] == "WAITING_FOR_OWNER"
    assert "agents/developer.py" in state["human_review_details"]
    assert not initialized_orchestrator.plan_path.exists()
    assert manager.call_count == 1
    agent.assert_not_called()


def test_plan_accepts_missing_target_declared_in_new_files(
    initialized_orchestrator, monkeypatch
):
    _plan(initialized_orchestrator, monkeypatch, new_files=["agents/developer.py"])

    assert initialized_orchestrator.state["state"] == "REVIEWING_PLAN"


def test_replan_accepts_target_created_by_existing_task(
    initialized_orchestrator, monkeypatch
):
    initialized_orchestrator.state["tasks"] = [
        {
            "id": "T-0",
            "description": "create",
            "target_files": ["new.py"],
            "status": "completed",
        }
    ]

    _plan(initialized_orchestrator, monkeypatch, target="new.py")

    assert initialized_orchestrator.state["state"] == "REVIEWING_PLAN"


def test_plan_accepts_target_existing_only_in_worktree(
    initialized_orchestrator, monkeypatch
):
    _write(initialized_orchestrator.ai_dir, "worktree/made.py")

    _plan(initialized_orchestrator, monkeypatch, target="made.py")

    assert initialized_orchestrator.state["state"] == "REVIEWING_PLAN"


def test_missing_target_files_helper(tmp_path):
    _write(tmp_path, "here.py")
    tasks = [
        {"target_files": ["here.py", "gone.py", "./asked.py"]},
        {"target_files": ["made.py"], "new_files": ["./made.py"]},
        {"target_files": ["gone.py", "other.py"], "new_files": "other.py"},
    ]

    missing = missing_target_files(tasks, [tmp_path], {"asked.py"})

    assert missing == ["gone.py", "other.py"]


def test_inventory_lists_reference_doc_only_when_request_names_it(tmp_path):
    _write(tmp_path, "docs/spec.md")
    block = (
        "<!-- REFERENCE-ONLY:START (context) -->\n"
        "## docs/spec.md\n\n<!-- REFERENCE-ONLY:END -->\n"
    )

    assert "docs/spec.md" not in project_file_inventory(tmp_path, "Build it.\n" + block)
    named = "Target files: docs/spec.md\n" + block
    assert "- docs/spec.md" in project_file_inventory(tmp_path, named)


def test_inventory_handles_empty_and_undecodable_files(tmp_path):
    assert project_file_inventory(tmp_path, REQUEST) == "(no project files found)"

    (tmp_path / "latin.py").write_bytes(b"# \xe9\nclass DeveloperAgent:\n    pass\n")

    assert "- latin.py: DeveloperAgent" in project_file_inventory(tmp_path, REQUEST)
