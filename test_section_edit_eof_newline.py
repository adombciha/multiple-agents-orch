import shutil

import pytest

from test_run_command_encoding import _git, _init_git_project_with_worktree

EDIT_B = (
    "[SECTION_EDIT_START: README.md]\n[HEADING]\n## B\n[CONTENT]\n"
    "new text\n[SECTION_EDIT_END: README.md]"
)


def test_section_edit_of_last_section_ends_file_with_one_newline(
    initialized_orchestrator,
):
    readme = initialized_orchestrator.workspace / "README.md"
    readme.write_text("# A\n\nx\n\n## B\n\ny\n", encoding="utf-8")

    written = initialized_orchestrator.parse_and_write_files(
        EDIT_B, ["README.md"], allowed_heading="## B"
    )

    assert written == ["README.md"]
    assert readme.read_text(encoding="utf-8") == "# A\n\nx\n\n## B\n\nnew text\n"


def test_section_edit_of_middle_section_keeps_blank_line_before_next_heading(
    initialized_orchestrator,
):
    readme = initialized_orchestrator.workspace / "README.md"
    readme.write_text("# A\n\n## B\n\ny\n\n## C\n\nz\n", encoding="utf-8")

    initialized_orchestrator.parse_and_write_files(
        EDIT_B.replace("new text", "new"), ["README.md"], allowed_heading="## B"
    )

    assert readme.read_text(encoding="utf-8") == "# A\n\n## B\n\nnew\n\n## C\n\nz\n"


def test_last_section_edit_passes_delivery_diff_check(tmp_path, monkeypatch):
    if shutil.which("git") is None:
        pytest.skip("git not installed")
    app, worktree = _init_git_project_with_worktree(
        tmp_path, monkeypatch, {"README.md": b"# A\n\nx\n\n## B\n\ny\n"}
    )
    app.base_branch = "master"
    app.has_git = True

    app.parse_and_write_files(EDIT_B, ["README.md"], allowed_heading="## B")
    _git(worktree, "commit", "-qam", "task")
    app.state["state"] = "WAITING_FOR_DELIVERY"
    app._build_delivery_preview("merge")

    task_ids = [task.get("id", "") for task in app.state.get("tasks", [])]
    assert not [i for i in task_ids if i.startswith("FIX-DELIVERY-")]
