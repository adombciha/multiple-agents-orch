"""Independent edge, error, and worktree diff tests for CRLF preservation."""

from __future__ import annotations

import shutil
import subprocess
from unittest.mock import Mock

import pytest

from tests.backends.test_run_command_encoding import _init_git_project_with_worktree
from tests.workflow.test_orchestrator import approve_test_implementation


def _setup_file(app, name: str, content: bytes):
    app.config["use_worktree"] = False
    path = app.workspace / name
    path.write_bytes(content)
    return path


def _file_edit(filepath: str, old: str, new: str) -> str:
    return (
        f"[FILE_EDIT_START: {filepath}]\n[OLD]\n{old}\n[NEW]\n{new}\n"
        f"[FILE_EDIT_END: {filepath}]\n"
    )


def _file_start(filepath: str, content: str, newline: str = "\n") -> str:
    return newline.join(
        [f"[FILE_START: {filepath}]", content, f"[FILE_END: {filepath}]"]
    )


def _section_edit(
    filepath: str, heading: str, content: str, newline: str = "\n"
) -> str:
    return newline.join(
        [
            f"[SECTION_EDIT_START: {filepath}]",
            "[HEADING]",
            heading,
            "[CONTENT]",
            content,
            f"[SECTION_EDIT_END: {filepath}]",
        ]
    )


def test_file_edit_preserves_utf8_bom_and_crlf(initialized_orchestrator):
    app = initialized_orchestrator
    original = b"\xef\xbb\xbfalpha = 1\r\nbeta = 2\r\n"
    path = _setup_file(app, "notes.txt", original)

    written = app.developer.parse_and_write_files(
        _file_edit("notes.txt", "alpha = 1", "alpha = 10"),
        ["notes.txt"],
    )

    assert written == ["notes.txt"]
    assert path.read_bytes() == b"\xef\xbb\xbfalpha = 10\r\nbeta = 2\r\n"


def test_section_edit_preserves_utf8_bom_and_crlf(initialized_orchestrator):
    app = initialized_orchestrator
    original = b"\xef\xbb\xbf# Title\r\n\r\n## A\r\n\r\nold\r\n"
    path = _setup_file(app, "README.md", original)

    written = app.developer.parse_and_write_files(
        _section_edit("README.md", "## A", "new"),
        ["README.md"],
        allowed_heading="## A",
    )

    assert written == ["README.md"]
    assert path.read_bytes() == b"\xef\xbb\xbf# Title\r\n\r\n## A\r\n\r\nnew\r\n"


def test_file_edit_crlf_without_trailing_newline_keeps_crlf(
    initialized_orchestrator,
):
    app = initialized_orchestrator
    path = _setup_file(app, "app.py", b"def a():\r\n    return 1")

    written = app.developer.parse_and_write_files(
        _file_edit("app.py", "    return 1", "    return 10"),
        ["app.py"],
    )

    assert written == ["app.py"]
    assert path.read_bytes() == b"def a():\r\n    return 10"


def test_section_edit_last_section_with_crlf_content_keeps_crlf(
    initialized_orchestrator,
):
    app = initialized_orchestrator
    original = b"# T\r\n\r\n## A\r\n\r\nkeep\r\n\r\n## B\r\n\r\nold\r\n"
    path = _setup_file(app, "README.md", original)
    output = _section_edit("README.md", "## B", "line 1\r\nline 2", newline="\r\n")

    written = app.developer.parse_and_write_files(
        output, ["README.md"], allowed_heading="## B"
    )

    assert written == ["README.md"]
    assert path.read_bytes() == (
        b"# T\r\n\r\n## A\r\n\r\nkeep\r\n\r\n## B\r\n\r\nline 1\r\nline 2\r\n"
    )


def test_out_of_order_edits_and_file_start_plus_edit_keep_crlf(
    initialized_orchestrator,
):
    app = initialized_orchestrator
    path = _setup_file(
        app,
        "app.py",
        b"FIRST = 1\r\nSECOND = 2\r\nTHIRD = 3\r\n",
    )
    out_of_order = _file_edit("app.py", "THIRD = 3", "THIRD = 30") + _file_edit(
        "app.py", "FIRST = 1", "FIRST = 10"
    )

    written = app.developer.parse_and_write_files(out_of_order, ["app.py"])
    assert written == ["app.py"]
    assert path.read_bytes() == b"FIRST = 10\r\nSECOND = 2\r\nTHIRD = 30\r\n"

    combined = (
        _file_start("app.py", "A = 1\nB = 2")
        + "\n"
        + _file_edit("app.py", "B = 2", "B = 20")
    )
    written = app.developer.parse_and_write_files(combined, ["app.py"])
    assert written == ["app.py"]
    assert path.read_bytes() == b"A = 1\r\nB = 20\r\n"


def test_dry_run_and_rejected_edits_leave_crlf_files_untouched(
    initialized_orchestrator,
):
    app = initialized_orchestrator
    py_bytes = b"def a():\r\n    return 1\r\n\r\ndef b():\r\n    return 2\r\n"
    py_path = _setup_file(app, "app.py", py_bytes)
    md_bytes = b"# Title\r\n\r\n## A\r\n\r\nsame\r\n\r\n## B\r\n\r\nkeep\r\n"
    md_path = _setup_file(app, "README.md", md_bytes)

    errors: list[str] = []
    assert app.developer.parse_and_write_files(
        _file_edit("app.py", "    return 1", "    return 10"),
        ["app.py"],
        dry_run=True,
        validation_errors=errors,
    ) == ["app.py"]
    assert errors == []
    assert py_path.read_bytes() == py_bytes

    assert app.developer.parse_and_write_files(
        _file_start("app.py", "x = 1\ny = 2"),
        ["app.py"],
        dry_run=True,
        validation_errors=errors,
    ) == ["app.py"]
    assert errors == []
    assert py_path.read_bytes() == py_bytes

    assert app.developer.parse_and_write_files(
        _section_edit("README.md", "## A", "updated"),
        ["README.md"],
        dry_run=True,
        allowed_heading="## A",
        validation_errors=errors,
    ) == ["README.md"]
    assert errors == []
    assert md_path.read_bytes() == md_bytes

    syntax_err_errors: list[str] = []
    assert (
        app.developer.parse_and_write_files(
            _file_edit("app.py", "    return 1", "    return ("),
            ["app.py"],
            validation_errors=syntax_err_errors,
        )
        == []
    )
    assert syntax_err_errors
    assert py_path.read_bytes() == py_bytes

    unchanged_sec_errors: list[str] = []
    assert (
        app.developer.parse_and_write_files(
            _section_edit("README.md", "## A", "same"),
            ["README.md"],
            allowed_heading="## A",
            validation_errors=unchanged_sec_errors,
        )
        == []
    )
    assert unchanged_sec_errors
    assert md_path.read_bytes() == md_bytes

    heading_rm_errors: list[str] = []
    assert (
        app.developer.parse_and_write_files(
            _file_start("README.md", "# Title\n\n## A\n\nonly A"),
            ["README.md"],
            validation_errors=heading_rm_errors,
        )
        == []
    )
    assert heading_rm_errors
    assert md_path.read_bytes() == md_bytes

    partial_errors: list[str] = []
    partial_output = _file_edit("app.py", "    return 1", "    return 10") + _file_edit(
        "app.py", "    return 999", "    return 0"
    )
    written = app.developer.parse_and_write_files(
        partial_output, ["app.py"], validation_errors=partial_errors
    )
    assert written == ["app.py"]
    assert partial_errors
    assert py_path.read_bytes() == py_bytes.replace(b"return 1", b"return 10")


def test_single_line_empty_crlf_only_and_bare_markdown_edge_cases(
    initialized_orchestrator,
):
    app = initialized_orchestrator
    path = _setup_file(app, "app.py", b"x = 1")
    app.developer.parse_and_write_files(
        _file_edit("app.py", "x = 1", "x = 1\ny = 2"), ["app.py"]
    )
    assert path.read_bytes() == b"x = 1\ny = 2"

    path.write_bytes(b"")
    app.developer.parse_and_write_files(
        _file_start("app.py", "x = 1\ny = 2"), ["app.py"]
    )
    assert path.read_bytes() == b"x = 1\ny = 2\n"

    path.write_bytes(b"\r\n")
    app.developer.parse_and_write_files(
        _file_start("app.py", "x = 1\ny = 2"), ["app.py"]
    )
    assert path.read_bytes() == b"x = 1\r\ny = 2\r\n"

    md_path = _setup_file(app, "README.md", b"# Title\r\n\r\nold\r\n")
    app.developer.parse_and_write_files("# Title\n\nnew", ["README.md"])
    assert md_path.read_bytes() == b"# Title\r\n\r\nnew\r\n"


def test_step_implementing_worktree_crlf_edit_produces_minimal_git_diff(
    tmp_path, monkeypatch
):
    if shutil.which("git") is None:
        pytest.skip("git not installed")

    original = (
        b"def a():\r\n    return 1\r\n\r\ndef b():\r\n    return 2\r\n"
        b"\r\ndef c():\r\n    return 3\r\n"
    )
    app, worktree = _init_git_project_with_worktree(
        tmp_path, monkeypatch, {"app.py": original}
    )
    app.requirements_path.write_text("Update b()", encoding="utf-8")
    app.plan_path.write_text("Update b() return value", encoding="utf-8")
    app.state["tasks"] = [
        {
            "id": "T-1",
            "description": "update b",
            "target_files": ["app.py"],
            "output_contract": {"format": "file_edits"},
            "status": "pending",
            "rd_level": "senior",
            "qa_level": "senior",
        }
    ]
    app.state["staffing"] = {"rd": {"senior": 1}, "qa": {"senior": 1}}
    monkeypatch.setattr(
        app,
        "call_agent",
        Mock(return_value=_file_edit("app.py", "    return 2", "    return 20")),
    )

    approve_test_implementation(app)
    app.step_implementing()

    assert app.state["tasks"][0]["status"] == "completed"
    assert (tmp_path / "app.py").read_bytes() == original
    assert (worktree / "app.py").read_bytes() == original.replace(
        b"return 2", b"return 20"
    )
    diff_stat = subprocess.run(
        ["git", "diff", "--numstat", "app.py"],
        cwd=worktree,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    assert diff_stat == "1\t1\tapp.py"
