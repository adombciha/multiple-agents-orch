"""Edge-case and caller-visible tests for FILE_START fence unwrapping (#207)."""

from __future__ import annotations

import pytest


def _write(
    app,
    path: str,
    body: str,
    *,
    dry_run: bool = False,
    errors: list[str] | None = None,
) -> list[str]:
    app.config["use_worktree"] = False
    return app.parse_and_write_files(
        f"[FILE_START: {path}]\n{body}\n[FILE_END: {path}]",
        [path],
        dry_run=dry_run,
        validation_errors=errors,
    )


def _assert_written(app, path: str, body: str, expected: str) -> None:
    errors: list[str] = []
    assert _write(app, path, body, errors=errors) == [path]
    assert errors == []
    assert (app.workspace / path).read_bytes() == expected.encode("utf-8")


@pytest.mark.parametrize("tag", ["md", "markdown"])
def test_markdown_fence_with_md_tag_and_trailing_prose_is_written_verbatim(
    initialized_orchestrator, tag
):
    body = f"```{tag}\n# Example\n```\n\nMore text"

    _assert_written(initialized_orchestrator, "guide.md", body, body + "\n")


@pytest.mark.parametrize("tag", ["md", "MD", " Markdown "])
def test_markdown_wrapped_in_md_tag_case_insensitive_with_inner_code_blocks_is_unwrapped(
    initialized_orchestrator, tag
):
    body = f"```{tag}\n# T\n\n```bash\nx\n```\n```"

    _assert_written(
        initialized_orchestrator, "guide.md", body, "# T\n\n```bash\nx\n```\n"
    )


def test_markdown_wrapped_in_four_backtick_bare_fence_with_inner_three_backtick_block_is_unwrapped(
    initialized_orchestrator,
):
    body = "````\n# T\n\n```bash\nrun\n```\n````"

    _assert_written(
        initialized_orchestrator, "guide.md", body, "# T\n\n```bash\nrun\n```\n"
    )


def test_markdown_with_two_separate_bare_code_blocks_is_written_verbatim(
    initialized_orchestrator,
):
    body = "```\na\n```\n\ntext\n\n```\nb\n```"

    _assert_written(initialized_orchestrator, "guide.md", body, body + "\n")


def test_markdown_with_fewer_closing_backticks_than_opening_is_written_verbatim(
    initialized_orchestrator,
):
    body = "````bash\nrun\n```"

    _assert_written(initialized_orchestrator, "guide.md", body, body + "\n")


def test_uppercase_md_suffix_preserves_leading_code_block(initialized_orchestrator):
    body = "```bash\nrun\n```\n\nSome text"

    _assert_written(initialized_orchestrator, "docs/GUIDE.MD", body, body + "\n")


def test_tilde_fence_wrapper_in_markdown_is_written_verbatim(initialized_orchestrator):
    body = "~~~markdown\n# Title\n~~~"

    _assert_written(initialized_orchestrator, "guide.md", body, body + "\n")


def test_wrapped_markdown_preserves_first_line_indentation_and_drops_inner_blank_lines(
    initialized_orchestrator,
):
    body = "```markdown\n\n    indented code\n\ntext\n```"

    _assert_written(
        initialized_orchestrator, "guide.md", body, "    indented code\n\ntext\n"
    )


def test_leading_blank_lines_with_spaces_and_tabs_keep_tab_indented_first_line(
    initialized_orchestrator,
):
    body = "  \t \n\n\tindented\n\ntext  \n"

    _assert_written(initialized_orchestrator, "notes.md", body, "\tindented\n\ntext\n")


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("  key: value\n  other: 1", "  key: value\n  other: 1\n"),
        ("```yaml\n  key: value\n```", "  key: value\n"),
        ("```yaml\nkey: value", "key: value\n"),
    ],
    ids=["indented_plain", "fenced_indented", "opening_only_fence"],
)
def test_non_markdown_files_keep_opening_only_strip_and_first_line_indentation(
    initialized_orchestrator, body, expected
):
    _assert_written(initialized_orchestrator, "config.yaml", body, expected)


def test_crlf_wrapped_markdown_is_unwrapped_cleanly(initialized_orchestrator):
    body = "```markdown\r\n# T\r\n\r\n```bash\r\nx\r\n```\r\n```"

    _assert_written(
        initialized_orchestrator, "guide.md", body, "# T\n\n```bash\nx\n```\n"
    )


def test_unchanged_markdown_starting_with_code_block_is_rejected_and_updates_preserve_block(
    initialized_orchestrator,
):
    app = initialized_orchestrator
    original = "```bash\nrun\n```\n\nOld text\n"
    target = app.workspace / "guide.md"
    target.write_bytes(original.encode("utf-8"))

    for dry_run in (True, False):
        errors: list[str] = []
        written = _write(
            app,
            "guide.md",
            "```bash\nrun\n```\n\nOld text",
            dry_run=dry_run,
            errors=errors,
        )
        assert written == []
        assert any("Skipping unchanged file response" in err for err in errors)
        assert target.read_bytes() == original.encode("utf-8")

    updated = "```bash\nrun\n```\n\nNew text"
    _assert_written(app, "guide.md", updated, updated + "\n")


def test_changing_only_first_line_indentation_in_markdown_is_not_treated_as_unchanged(
    initialized_orchestrator,
):
    app = initialized_orchestrator
    target = app.workspace / "notes.md"
    target.write_bytes(b"    code\n\ntext\n")

    _assert_written(app, "notes.md", "  code\n\ntext", "  code\n\ntext\n")


def test_whitespace_only_file_block_is_rejected_as_empty(initialized_orchestrator):
    app = initialized_orchestrator
    errors: list[str] = []

    written = _write(app, "notes.md", "   \n\t\n  ", errors=errors)

    assert written == []
    assert errors == ["Skipping empty file content: notes.md"]
    assert not (app.workspace / "notes.md").exists()
