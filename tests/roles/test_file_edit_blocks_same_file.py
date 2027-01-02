"""Several FILE_EDIT blocks for one file must validate and write the same way."""

from __future__ import annotations

from unittest.mock import Mock

from tests.workflow.test_orchestrator import approve_test_implementation

ORIGINAL = "def a():\n    return 1\n\n\ndef b():\n    return 2\n"
EDITED = "def a():\n    return 2\n\n\ndef b():\n    return 3\n"


def _block(old: str, new: str, filepath: str = "app.py") -> str:
    return (
        f"[FILE_EDIT_START: {filepath}]\n[OLD]\n{old}\n[NEW]\n{new}\n"
        f"[FILE_EDIT_END: {filepath}]\n"
    )


FIRST = _block("def a():\n    return 1", "def a():\n    return 2")
BOTH = FIRST + _block("    return 2", "    return 3")


def _run(app, output: str) -> tuple[list[str], list[str]]:
    """Dry-run validate, then write for real; return the errors and written files."""
    developer = app.developer
    errors: list[str] = []
    developer.parse_and_write_files(
        output, ["app.py"], dry_run=True, validation_errors=errors
    )
    return errors, developer.parse_and_write_files(output, ["app.py"])


def _app_file(app, content: str = ORIGINAL):
    app.config["use_worktree"] = False
    path = app.workspace / "app.py"
    path.write_text(content, encoding="utf-8")
    return path


def test_edit_whose_new_text_repeats_a_later_old_still_applies_both(
    initialized_orchestrator,
):
    path = _app_file(initialized_orchestrator)

    errors, written = _run(initialized_orchestrator, BOTH)

    assert errors == []
    assert written == ["app.py"]
    assert path.read_text(encoding="utf-8") == EDITED


def test_overlapping_edits_for_one_file_are_rejected_during_validation(
    initialized_orchestrator,
):
    path = _app_file(initialized_orchestrator)
    output = _block("def a():\n    return 1", "def a():\n    return 10") + _block(
        "    return 1\n\n\ndef b():", "    return 1\n\n\ndef bb():"
    )
    errors: list[str] = []

    initialized_orchestrator.developer.parse_and_write_files(
        output, ["app.py"], dry_run=True, validation_errors=errors
    )

    assert any("overlap" in error for error in errors)
    assert path.read_text(encoding="utf-8") == ORIGINAL


def test_step_implementing_applies_every_edit_block_for_the_same_file(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    path = _app_file(app)
    app.requirements_path.write_text("requirements", encoding="utf-8")
    app.plan_path.write_text("plan", encoding="utf-8")
    app.state["tasks"] = [
        {
            "id": "T1",
            "description": "update both functions",
            "target_files": ["app.py"],
            "output_contract": {"format": "file_edits"},
            "status": "pending",
            "rd_level": "senior",
            "qa_level": "senior",
        }
    ]
    app.state["staffing"] = {"rd": {"senior": 1}, "qa": {"senior": 1}}
    monkeypatch.setattr(app, "call_agent", Mock(return_value=BOTH))

    approve_test_implementation(app)
    app.step_implementing()

    assert app.state["tasks"][0]["status"] == "completed"
    assert path.read_text(encoding="utf-8") == EDITED


def test_identical_repeated_edit_block_is_applied_once(initialized_orchestrator):
    path = _app_file(initialized_orchestrator, "x = 1\n")

    errors, written = _run(initialized_orchestrator, _block("x = 1", "x = 1 + 1") * 2)

    assert errors == []
    assert written == ["app.py"]
    assert path.read_text(encoding="utf-8") == "x = 1 + 1\n"


def test_adjacent_non_overlapping_edits_are_both_applied_in_either_order(
    initialized_orchestrator,
):
    content = 'value = "alpha_beta"\n'
    first = _block("alpha", "ALPHA")
    second = _block("_beta", "_BETA")

    for output in (first + second, second + first):
        path = _app_file(initialized_orchestrator, content)
        errors, written = _run(initialized_orchestrator, output)

        assert errors == []
        assert written == ["app.py"]
        assert path.read_text(encoding="utf-8") == 'value = "ALPHA_BETA"\n'


def test_same_old_with_different_new_is_rejected_as_overlapping(
    initialized_orchestrator,
):
    path = _app_file(initialized_orchestrator, "x = 1\n")
    output = _block("x = 1", "x = 2") + _block("x = 1", "x = 3")
    errors: list[str] = []

    initialized_orchestrator.developer.parse_and_write_files(
        output, ["app.py"], dry_run=True, validation_errors=errors
    )

    assert any("overlap" in error for error in errors)
    assert path.read_text(encoding="utf-8") == "x = 1\n"


def test_contained_edit_span_is_rejected_as_overlapping(initialized_orchestrator):
    path = _app_file(initialized_orchestrator)
    output = _block("def a():\n    return 1", "def a():\n    return 10") + _block(
        "return 1", "return 99"
    )
    errors: list[str] = []

    initialized_orchestrator.developer.parse_and_write_files(
        output, ["app.py"], dry_run=True, validation_errors=errors
    )

    assert any("overlap" in error for error in errors)
    assert path.read_text(encoding="utf-8") == ORIGINAL


def test_later_block_targeting_earlier_new_text_fails_against_original_in_dry_and_real_runs(
    initialized_orchestrator,
):
    content = "def f():\n    return 1\n"
    path = _app_file(initialized_orchestrator, content)
    output = _block("return 1", "return 2") + _block("return 2", "return 3")

    dry_errors: list[str] = []
    initialized_orchestrator.developer.parse_and_write_files(
        output, ["app.py"], dry_run=True, validation_errors=dry_errors
    )
    assert any("matched 0 times" in error for error in dry_errors)
    assert any("return 1" in error for error in dry_errors)
    assert path.read_text(encoding="utf-8") == content

    real_errors: list[str] = []
    initialized_orchestrator.developer.parse_and_write_files(
        output, ["app.py"], dry_run=False, validation_errors=real_errors
    )
    assert any("matched 0 times" in error for error in real_errors)
    assert path.read_text(encoding="utf-8") == "def f():\n    return 2\n"


def test_out_of_order_edits_with_length_changes_preserve_offsets(
    initialized_orchestrator,
):
    content = "FIRST = 1\nSECOND = 2\nTHIRD = 3\n"
    path = _app_file(initialized_orchestrator, content)
    output = (
        _block("THIRD = 3", "THIRD = 300000\nEXTRA = 4")
        + _block("FIRST = 1", "FIRST = 10")
        + _block("SECOND = 2", "SECOND = 200")
    )

    errors, written = _run(initialized_orchestrator, output)

    assert errors == []
    assert written == ["app.py"]
    assert path.read_text(encoding="utf-8") == (
        "FIRST = 10\nSECOND = 200\nTHIRD = 300000\nEXTRA = 4\n"
    )


def test_interleaved_edit_blocks_for_different_files_are_independent(
    initialized_orchestrator,
):
    app = initialized_orchestrator
    app.config["use_worktree"] = False
    path_a = app.workspace / "a.py"
    path_b = app.workspace / "b.py"
    path_a.write_text(ORIGINAL, encoding="utf-8")
    path_b.write_text("x = 1\ny = 2\n", encoding="utf-8")

    output = (
        _block("def a():\n    return 1", "def a():\n    return 2", "a.py")
        + _block("x = 1", "x = 10", "b.py")
        + _block("    return 2", "    return 3", "a.py")
        + _block("y = 2", "y = 20", "b.py")
    )

    errors: list[str] = []
    app.developer.parse_and_write_files(
        output, ["a.py", "b.py"], dry_run=True, validation_errors=errors
    )
    written = app.developer.parse_and_write_files(output, ["a.py", "b.py"])

    assert errors == []
    assert written == ["a.py", "b.py"]
    assert path_a.read_text(encoding="utf-8") == EDITED
    assert path_b.read_text(encoding="utf-8") == "x = 10\ny = 20\n"


def test_markdown_heading_removal_in_second_edit_block_is_rejected(
    initialized_orchestrator,
):
    app = initialized_orchestrator
    app.config["use_worktree"] = False
    doc = app.workspace / "notes.md"
    original_md = "# Title\n\n## Alpha\nold alpha\n\n## Beta\nold beta\n"
    doc.write_text(original_md, encoding="utf-8")

    output = _block("old alpha", "new alpha", "notes.md") + _block(
        "## Beta\nold beta", "new beta", "notes.md"
    )
    errors: list[str] = []
    app.developer.parse_and_write_files(
        output, ["notes.md"], dry_run=True, validation_errors=errors
    )

    assert any("removes existing headings" in error for error in errors)
    assert doc.read_text(encoding="utf-8") == original_md


def test_cumulative_syntax_error_in_later_edit_block_is_rejected(
    initialized_orchestrator,
):
    path = _app_file(initialized_orchestrator)
    output = _block("def a():\n    return 1", "def a():\n    return 2") + _block(
        "    return 2", "    return ("
    )
    errors: list[str] = []

    initialized_orchestrator.developer.parse_and_write_files(
        output, ["app.py"], dry_run=True, validation_errors=errors
    )

    assert any("does not parse" in error for error in errors)
    assert path.read_text(encoding="utf-8") == ORIGINAL


def test_empty_old_block_alongside_valid_edit_is_rejected(initialized_orchestrator):
    path = _app_file(initialized_orchestrator)
    output = FIRST + _block("", "x = 99")
    errors: list[str] = []

    initialized_orchestrator.developer.parse_and_write_files(
        output, ["app.py"], dry_run=True, validation_errors=errors
    )

    assert any("matched 0 times" in error for error in errors)
    assert path.read_text(encoding="utf-8") == ORIGINAL


def test_crlf_file_applies_multiple_edit_blocks_cleanly(initialized_orchestrator):
    app = initialized_orchestrator
    app.config["use_worktree"] = False
    path = app.workspace / "app.py"
    path.write_bytes(ORIGINAL.replace("\n", "\r\n").encode("utf-8"))

    errors, written = _run(app, BOTH)

    assert errors == []
    assert written == ["app.py"]
    assert path.read_text(encoding="utf-8") == EDITED


def test_step_implementing_rejects_overlapping_edits_without_completing_task(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    path = _app_file(app)
    app.requirements_path.write_text("requirements", encoding="utf-8")
    app.plan_path.write_text("plan", encoding="utf-8")
    app.state["tasks"] = [
        {
            "id": "T1",
            "description": "update both functions",
            "target_files": ["app.py"],
            "output_contract": {"format": "file_edits"},
            "status": "pending",
            "rd_level": "senior",
            "qa_level": "senior",
        }
    ]
    app.state["staffing"] = {"rd": {"senior": 1}, "qa": {"senior": 1}}
    overlapping = _block("def a():\n    return 1", "def a():\n    return 10") + _block(
        "    return 1\n\n\ndef b():", "    return 1\n\n\ndef bb():"
    )
    monkeypatch.setattr(app, "call_agent", Mock(return_value=overlapping))

    approve_test_implementation(app)
    app.step_implementing()

    assert app.state["tasks"][0]["status"] == "pending"
    assert "overlap" in app.state["tasks"][0].get("last_error", "")
    assert path.read_text(encoding="utf-8") == ORIGINAL
