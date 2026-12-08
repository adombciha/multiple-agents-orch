"""Several FILE_EDIT blocks for one file must validate and write the same way."""

from __future__ import annotations

from unittest.mock import Mock

from test_orchestrator import approve_test_implementation

ORIGINAL = "def a():\n    return 1\n\n\ndef b():\n    return 2\n"
EDITED = "def a():\n    return 2\n\n\ndef b():\n    return 3\n"


def _block(old: str, new: str) -> str:
    return (
        f"[FILE_EDIT_START: app.py]\n[OLD]\n{old}\n[NEW]\n{new}\n"
        "[FILE_EDIT_END: app.py]\n"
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
