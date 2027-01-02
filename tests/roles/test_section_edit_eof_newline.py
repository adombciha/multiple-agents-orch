import shutil
from unittest.mock import Mock

import pytest

from tests.backends.test_run_command_encoding import (
    _git,
    _init_git_project_with_worktree,
)
from tests.workflow.test_orchestrator import approve_test_implementation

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


@pytest.mark.parametrize(
    ("initial_bytes", "edit_block", "expected"),
    [
        (
            b"# A\n\n## B\n\ny",
            EDIT_B,
            "# A\n\n## B\n\nnew text\n",
        ),
        (
            b"# A\n\n## B\n",
            EDIT_B,
            "# A\n\n## B\n\nnew text\n",
        ),
        (
            b"## B\n\ny\n",
            EDIT_B,
            "## B\n\nnew text\n",
        ),
        (
            b"# A\n\n## B\n\ny\n",
            "[SECTION_EDIT_START: README.md]\n[HEADING]\n## B\n[CONTENT]\n"
            "new text\n\n\n[SECTION_EDIT_END: README.md]",
            "# A\n\n## B\n\nnew text\n",
        ),
        (
            b"# A\n\n## B\n\ny\n\n",
            EDIT_B,
            "# A\n\n## B\n\nnew text\n",
        ),
        (
            b"# A\r\n\r\n## B\r\n\r\ny\r\n",
            EDIT_B,
            "# A\n\n## B\n\nnew text\n",
        ),
        (
            b"# A\n\n## B\n\ny\n",
            "[SECTION_EDIT_START: README.md]\n[HEADING]\n\n[CONTENT]\n"
            "new text\n[SECTION_EDIT_END: README.md]",
            "# A\n\n## B\n\nnew text\n",
        ),
    ],
    ids=[
        "no_trailing_newline",
        "empty_last_section",
        "single_section_file",
        "trailing_blank_lines_in_content",
        "existing_trailing_blank_line_in_file",
        "crlf_line_endings",
        "gpt_empty_heading_fallback",
    ],
)
def test_last_section_edge_cases_end_with_single_newline(
    initialized_orchestrator, initial_bytes, edit_block, expected
):
    readme = initialized_orchestrator.workspace / "README.md"
    readme.write_bytes(initial_bytes)

    written = initialized_orchestrator.parse_and_write_files(
        edit_block, ["README.md"], allowed_heading="## B"
    )

    assert written == ["README.md"]
    assert readme.read_text(encoding="utf-8") == expected


def test_nested_subheading_section_edits_at_eof_and_before_next_section(
    initialized_orchestrator,
):
    readme = initialized_orchestrator.workspace / "README.md"
    readme.write_text(
        "# A\n\n## B\n\nintro\n\n### Sub\n\nold sub\n\n## C\n\nz\n",
        encoding="utf-8",
    )

    written = initialized_orchestrator.parse_and_write_files(
        "[SECTION_EDIT_START: README.md]\n[HEADING]\n### Sub\n[CONTENT]\n"
        "new sub\n[SECTION_EDIT_END: README.md]",
        ["README.md"],
        allowed_heading="### Sub",
    )
    assert written == ["README.md"]
    assert (
        readme.read_text(encoding="utf-8")
        == "# A\n\n## B\n\nintro\n\n### Sub\n\nnew sub\n\n## C\n\nz\n"
    )

    readme.write_text("# A\n\n## B\n\nintro\n\n### Sub\n\nold sub\n", encoding="utf-8")
    written = initialized_orchestrator.parse_and_write_files(
        "[SECTION_EDIT_START: README.md]\n[HEADING]\n### Sub\n[CONTENT]\n"
        "new sub\n[SECTION_EDIT_END: README.md]",
        ["README.md"],
        allowed_heading="### Sub",
    )
    assert written == ["README.md"]
    assert (
        readme.read_text(encoding="utf-8")
        == "# A\n\n## B\n\nintro\n\n### Sub\n\nnew sub\n"
    )

    written = initialized_orchestrator.parse_and_write_files(
        "[SECTION_EDIT_START: README.md]\n[HEADING]\n## B\n[CONTENT]\n"
        "new intro\n\n### Sub\n\nupdated sub\n[SECTION_EDIT_END: README.md]",
        ["README.md"],
        allowed_heading="## B",
    )
    assert written == ["README.md"]
    assert (
        readme.read_text(encoding="utf-8")
        == "# A\n\n## B\n\nnew intro\n\n### Sub\n\nupdated sub\n"
    )


def test_last_section_unchanged_with_trailing_blank_line_is_rejected(
    initialized_orchestrator,
):
    readme = initialized_orchestrator.workspace / "README.md"
    original = "# A\n\n## B\n\ny\n\n"
    readme.write_text(original, encoding="utf-8")
    errors: list[str] = []

    written = initialized_orchestrator.parse_and_write_files(
        "[SECTION_EDIT_START: README.md]\n[HEADING]\n## B\n[CONTENT]\n"
        "y\n[SECTION_EDIT_END: README.md]",
        ["README.md"],
        allowed_heading="## B",
        validation_errors=errors,
    )

    assert written == []
    assert any("unchanged section" in msg for msg in errors)
    assert readme.read_text(encoding="utf-8") == original


def test_step_implementing_last_section_edit_passes_delivery_diff_check(
    tmp_path, monkeypatch
):
    if shutil.which("git") is None:
        pytest.skip("git not installed")
    app, worktree = _init_git_project_with_worktree(
        tmp_path,
        monkeypatch,
        {"README.md": b"# Project\n\nIntro\n\n## License\n\nMIT\n"},
    )
    app.base_branch = "master"
    app.has_git = True
    app.requirements_path.write_text("Update license", encoding="utf-8")
    app.plan_path.write_text("Update README.md License section", encoding="utf-8")
    app.state["tasks"] = [
        {
            "id": "T-1",
            "description": "update License",
            "target_files": ["README.md"],
            "section_heading": "## License",
            "output_contract": {"format": "markdown_section_replacements"},
            "status": "pending",
            "rd_level": "junior",
            "qa_level": "junior",
        }
    ]
    app.state["staffing"] = {"rd": {"junior": 1}, "qa": {"junior": 1}}
    monkeypatch.setattr(
        app,
        "call_agent",
        Mock(
            return_value=(
                "[SECTION_EDIT_START: README.md]\n[HEADING]\n## License\n[CONTENT]\n"
                "Apache-2.0\n[SECTION_EDIT_END: README.md]"
            )
        ),
    )

    approve_test_implementation(app)
    app.step_implementing()

    assert (worktree / "README.md").read_text(
        encoding="utf-8"
    ) == "# Project\n\nIntro\n\n## License\n\nApache-2.0\n"
    _git(worktree, "commit", "-qam", "task")
    app.state["state"] = "WAITING_FOR_DELIVERY"
    preview = app._build_delivery_preview("merge")

    assert (
        preview["tracked_files"]["README.md"]
        == "# Project\n\nIntro\n\n## License\n\nApache-2.0\n"
    )
    task_ids = [task.get("id", "") for task in app.state.get("tasks", [])]
    assert not [i for i in task_ids if i.startswith("FIX-DELIVERY-")]
