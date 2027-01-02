"""Planning roles cannot read files, so the program lists them and checks targets."""

import json
from pathlib import Path
from unittest.mock import Mock

from orchestrator.cli.owner_actions import apply_continue
from orchestrator.core import project_files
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


def test_inventory_skips_ignored_dirs_and_hidden_files(tmp_path):
    _write(tmp_path, "app.py", "def run():\n    pass\n")
    skipped = [
        "__pycache__/c.py",
        "node_modules/pkg/index.js",
        "venv/lib.py",
        "env/lib.py",
        "build/out.py",
        "dist/pkg.py",
        "site-packages/dep.py",
        ".git/config",
        ".venv/bin.py",
        ".ai-company-123/state.json",
        ".ai-company-archive/old.py",
        ".env",
        "pkg/.secret.py",
    ]
    for relative in skipped:
        _write(tmp_path, relative, "class DeveloperAgent:\n    pass\n")

    inventory = project_file_inventory(tmp_path, REQUEST)

    assert "- app.py" in inventory
    for relative in skipped:
        assert relative not in inventory


def test_inventory_skips_oversized_and_unreadable_py_files(tmp_path, monkeypatch):
    _write(tmp_path, "good.py", "class DeveloperAgent:\n    pass\n")
    _write(
        tmp_path,
        "huge.py",
        "class DeveloperAgent:\n    pass\n"
        + ("#" * (project_files.MAX_SCAN_BYTES + 1)),
    )
    _write(tmp_path, "unreadable.py", "class DeveloperAgent:\n    pass\n")
    (tmp_path / "broken.py").symlink_to(tmp_path / "does_not_exist.py")

    original_read_text = Path.read_text

    def fail_unreadable(self, *args, **kwargs):
        if self.name == "unreadable.py":
            raise PermissionError("denied")
        return original_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", fail_unreadable)

    inventory = project_file_inventory(tmp_path, REQUEST)
    defs_section, files_section = inventory.split("Project files:")

    assert "- good.py: DeveloperAgent" in defs_section
    assert "huge.py" not in defs_section
    assert "unreadable.py" not in defs_section
    assert "broken.py" not in defs_section
    assert "- good.py" in files_section
    assert "- huge.py" in files_section
    assert "- unreadable.py" in files_section


def test_inventory_definitions_match_async_deduplicate_and_ignore_non_py(tmp_path):
    _write(
        tmp_path,
        "svc.py",
        (
            "async def fetch_records():\n    pass\n"
            "class A:\n    def parse_item(self):\n        pass\n"
            "class B:\n    def parse_item(self):\n        pass\n"
            "def Manager():\n    pass\n"
            "def a_b():\n    pass\n"
        ),
    )
    _write(tmp_path, "notes.txt", "class DeveloperAgent:\n    pass\n")
    request = (
        "Update Manager to call a_b, fetch_records, parse_item, and DeveloperAgent."
    )

    inventory = project_file_inventory(tmp_path, request)
    defs_section, files_section = inventory.split("Project files:")

    assert "- svc.py: fetch_records, parse_item\n" in defs_section
    assert "Manager" not in defs_section
    assert "a_b" not in defs_section
    assert "notes.txt" not in defs_section
    assert "- notes.txt" in files_section


def test_inventory_truncation_count_and_scan_cap(tmp_path, monkeypatch):
    monkeypatch.setattr(project_files, "MAX_LISTED_FILES", 3)
    monkeypatch.setattr(project_files, "MAX_SCANNED_FILES", 5)

    for index in range(3):
        _write(tmp_path, f"f{index}.py")
    assert "(list truncated:" not in project_file_inventory(tmp_path, "Update")

    for index in range(3, 7):
        _write(tmp_path, f"f{index}.py")
    inventory = project_file_inventory(tmp_path, "Update")

    assert "- f2.py" in inventory
    assert "- f3.py" not in inventory
    assert "(list truncated: 2 more files not shown)" in inventory


def test_missing_target_files_per_task_new_files_and_non_string_entries(tmp_path):
    ws = tmp_path / "ws"
    wt = tmp_path / "worktree"
    ws.mkdir()
    _write(wt, "in_wt.py")
    tasks = [
        {"target_files": ["a.py", "b.py"], "new_files": [None, 123, "a.py"]},
        {"target_files": ["a.py", "in_wt.py", "asked.py"]},
    ]

    missing = missing_target_files(tasks, [ws, wt], {"./asked.py"})

    assert missing == ["b.py", "a.py"]


def test_docs_only_plan_allows_nonexistent_requested_markdown(
    initialized_orchestrator, monkeypatch
):
    request = "Only allow modifying docs/guide.md."
    initialized_orchestrator.requirements_path.write_text(request, encoding="utf-8")
    initialized_orchestrator.request_path.write_text(request, encoding="utf-8")
    plan = {
        "tasks": [
            {
                "id": "T-1",
                "description": "write guide",
                "target_files": ["docs/guide.md"],
            }
        ],
        "staffing": {"rd": {"junior": 1}, "qa": {"junior": 1}},
        "acceptance_criteria": [
            {
                "requirement": "guide written",
                "kind": "manual",
                "check": "inspect docs/guide.md",
                "task_ids": ["T-1"],
            }
        ],
    }
    monkeypatch.setattr(
        initialized_orchestrator, "call_manager", Mock(return_value=json.dumps(plan))
    )

    initialized_orchestrator.step_developing_plan()

    assert initialized_orchestrator.state["state"] == "REVIEWING_PLAN"
    assert initialized_orchestrator.plan_path.exists()


def test_request_named_new_code_file_is_allowed_without_new_files(
    initialized_orchestrator, monkeypatch
):
    request = "Create src/brand_new.py to implement the helper."
    initialized_orchestrator.requirements_path.write_text(request, encoding="utf-8")
    initialized_orchestrator.request_path.write_text(request, encoding="utf-8")
    plan = {
        "tasks": [
            {
                "id": "T-1",
                "description": "create helper",
                "target_files": ["src/brand_new.py"],
            }
        ],
        "staffing": {"rd": {"junior": 1}, "qa": {"junior": 1}},
        "acceptance_criteria": [
            {
                "requirement": "helper exists",
                "kind": "manual",
                "check": "inspect src/brand_new.py",
                "task_ids": ["T-1"],
            }
        ],
    }
    monkeypatch.setattr(
        initialized_orchestrator, "call_manager", Mock(return_value=json.dumps(plan))
    )

    initialized_orchestrator.step_developing_plan()

    assert initialized_orchestrator.state["state"] == "REVIEWING_PLAN"


def test_earlier_validation_error_wins_over_missing_target_files(
    initialized_orchestrator, monkeypatch
):
    initialized_orchestrator.requirements_path.write_text(REQUEST, encoding="utf-8")
    initialized_orchestrator.request_path.write_text(REQUEST, encoding="utf-8")
    plan = {
        "tasks": [
            {"id": "T-1", "description": "fix", "target_files": ["ghost.py"]},
        ],
        "staffing": {"rd": {"junior": 1}, "qa": {"junior": 1}},
        "acceptance_criteria": [
            {
                "requirement": "fixed",
                "kind": "manual",
                "check": "inspect",
                "task_ids": ["NO-SUCH-TASK"],
            }
        ],
    }
    monkeypatch.setattr(
        initialized_orchestrator, "call_manager", Mock(return_value=json.dumps(plan))
    )

    initialized_orchestrator.step_developing_plan()

    state = initialized_orchestrator.state
    assert state["state"] == "WAITING_FOR_OWNER"
    assert "Target files do not exist" not in state["human_review_details"]


def test_rejected_missing_target_pauses_in_developing_plan_and_continue_resumes(
    initialized_orchestrator, monkeypatch
):
    _plan(initialized_orchestrator, monkeypatch, target="agents/developer.py")

    state = initialized_orchestrator.state
    assert state["state"] == "WAITING_FOR_OWNER"
    assert state["human_review_source"] == "Manager"
    assert state["resume_state"] == "DEVELOPING_PLAN"
    assert state["pass_state"] == "DEVELOPING_PLAN"
    assert "Invalid implementation plan:" in state["human_review_details"]
    assert not initialized_orchestrator.action_items_path.exists()
    assert state["tasks"] == []

    assert apply_continue(initialized_orchestrator) is True
    assert initialized_orchestrator.state["state"] == "DEVELOPING_PLAN"


def test_planning_prompt_includes_new_files_instruction_and_inventory_order(
    initialized_orchestrator, monkeypatch
):
    _write(initialized_orchestrator.workspace, "app.py")

    manager, _ = _plan(initialized_orchestrator, monkeypatch, target="app.py")

    prompt = manager.call_args.args[0]
    assert "Optionally 'new_files'" in prompt
    assert prompt.index("Project files (authoritative") < prompt.index(
        "Existing Markdown heading inventory:"
    )
