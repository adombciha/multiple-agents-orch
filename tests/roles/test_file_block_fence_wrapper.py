"""A FILE_START fence is stripped only when it wraps the whole file (#207)."""

from __future__ import annotations


def _write(app, path: str, body: str, errors: list[str] | None = None) -> list[str]:
    app.config["use_worktree"] = False
    return app.parse_and_write_files(
        f"[FILE_START: {path}]\n{body}\n[FILE_END: {path}]",
        [path],
        validation_errors=errors,
    )


def _assert_written(app, path: str, body: str, expected: str) -> None:
    assert _write(app, path, body) == [path]
    assert (app.workspace / path).read_bytes() == expected.encode("utf-8")


def test_markdown_starting_with_code_block_and_ending_in_text_is_written_verbatim(
    initialized_orchestrator,
):
    body = "```bash\nrun\n```\n\nSome text"

    _assert_written(initialized_orchestrator, "guide.md", body, body + "\n")


def test_markdown_whose_first_and_last_blocks_are_separate_code_blocks_is_written_verbatim(
    initialized_orchestrator,
):
    body = "```bash\na\n```\n\ntext\n\n```bash\nb\n```"

    _assert_written(initialized_orchestrator, "guide.md", body, body + "\n")


def test_first_line_indentation_is_kept(initialized_orchestrator):
    body = "    indented code\n\ntext"

    _assert_written(initialized_orchestrator, "notes.md", body, body + "\n")


def test_markdown_wrapped_in_markdown_fence_with_inner_code_blocks_is_unwrapped(
    initialized_orchestrator,
):
    body = "```markdown\n# T\n\n```bash\nx\n```\n```"

    _assert_written(
        initialized_orchestrator, "guide.md", body, "# T\n\n```bash\nx\n```\n"
    )


def test_markdown_wrapped_in_bare_fence_is_unwrapped(initialized_orchestrator):
    body = "```\n# T\n\nbody\n```"

    _assert_written(initialized_orchestrator, "guide.md", body, "# T\n\nbody\n")


def test_surrounding_blank_lines_and_trailing_whitespace_are_still_trimmed(
    initialized_orchestrator,
):
    body = "\n\n# T\n\nbody  \n\n"

    _assert_written(initialized_orchestrator, "guide.md", body, "# T\n\nbody\n")


def test_unchanged_markdown_with_indented_first_line_is_still_detected(
    initialized_orchestrator,
):
    target = initialized_orchestrator.workspace / "notes.md"
    target.write_bytes(b"    code\n\ntext\n")
    errors: list[str] = []

    written = _write(initialized_orchestrator, "notes.md", "    code\n\ntext", errors)

    assert written == []
    assert any("Skipping unchanged file response" in error for error in errors)
    assert target.read_bytes() == b"    code\n\ntext\n"
