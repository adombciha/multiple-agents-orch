"""Regression tests for Markdown fence stripping in developer file blocks."""

from __future__ import annotations

import pytest


@pytest.mark.parametrize("body", ["```python", "```"])
def test_fence_only_file_block_is_rejected_instead_of_crashing(
    initialized_orchestrator, body
):
    output = f"[FILE_START: app.py]\n{body}\n[FILE_END: app.py]"
    errors: list[str] = []

    written = initialized_orchestrator.developer.parse_and_write_files(
        output, ["app.py"], dry_run=True, validation_errors=errors
    )

    assert written == []
    assert any("Skipping empty file content" in error for error in errors)
    assert not (initialized_orchestrator.workspace / "app.py").exists()


def test_empty_fenced_file_block_does_not_truncate_existing_file(
    initialized_orchestrator,
):
    target = initialized_orchestrator.workspace / "app.py"
    target.write_text("value = 1\n", encoding="utf-8")
    output = "[FILE_START: app.py]\n```python\n```\n[FILE_END: app.py]"

    assert initialized_orchestrator.parse_and_write_files(output, ["app.py"]) == []
    assert target.read_text(encoding="utf-8") == "value = 1\n"

    errors: list[str] = []
    written = initialized_orchestrator.developer.parse_and_write_files(
        output, ["app.py"], dry_run=True, validation_errors=errors
    )
    assert written == []
    assert any("Skipping empty file content" in error for error in errors)


def test_fenced_file_block_still_writes_inner_content(initialized_orchestrator):
    output = "[FILE_START: app.py]\n```python\nvalue = 2\n```\n[FILE_END: app.py]"

    assert initialized_orchestrator.parse_and_write_files(output, ["app.py"]) == [
        "app.py"
    ]
    assert (initialized_orchestrator.workspace / "app.py").read_text(
        encoding="utf-8"
    ) == "value = 2\n"
