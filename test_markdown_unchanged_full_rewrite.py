"""A FILE_START that returns an existing Markdown file as is must be unchanged."""

from __future__ import annotations

SKIP = "Skipping unchanged file response"


def _setup_file(app, content: bytes):
    app.config["use_worktree"] = False
    path = app.workspace / "README.md"
    path.write_bytes(content)
    return path


def _file_start(content: str) -> str:
    return f"[FILE_START: README.md]\n{content}\n[FILE_END: README.md]"


def _parse(app, response: str, dry_run: bool = False):
    errors: list[str] = []
    written = app.developer.parse_and_write_files(
        response, ["README.md"], dry_run=dry_run, validation_errors=errors
    )
    return written, errors


def test_unchanged_markdown_file_start_is_rejected_and_file_untouched(
    initialized_orchestrator,
):
    original = b"# Title\n\n## A\n\nbody\n"
    path = _setup_file(initialized_orchestrator, original)

    written, errors = _parse(
        initialized_orchestrator, _file_start("# Title\n\n## A\n\nbody")
    )

    assert written == []
    assert any(SKIP in error for error in errors)
    assert path.read_bytes() == original


def test_unchanged_markdown_dry_run_reports_validation_error(initialized_orchestrator):
    original = b"# Title\n\n## A\n\nbody\n"
    path = _setup_file(initialized_orchestrator, original)

    written, errors = _parse(
        initialized_orchestrator,
        _file_start("# Title\n\n## A\n\nbody"),
        dry_run=True,
    )

    assert written == []
    assert errors
    assert path.read_bytes() == original


def test_unchanged_crlf_markdown_is_rejected(initialized_orchestrator):
    original = b"# Title\r\n\r\nbody\r\n"
    path = _setup_file(initialized_orchestrator, original)

    written, errors = _parse(initialized_orchestrator, _file_start("# Title\n\nbody"))

    assert written == []
    assert any(SKIP in error for error in errors)
    assert path.read_bytes() == original


def test_unchanged_bare_markdown_fallback_is_rejected(initialized_orchestrator):
    original = b"# Title\n\nbody\n"
    path = _setup_file(initialized_orchestrator, original)

    written, _ = _parse(initialized_orchestrator, "# Title\n\nbody\n")

    assert written == []
    assert path.read_bytes() == original


def test_changed_markdown_file_start_still_written(initialized_orchestrator):
    path = _setup_file(initialized_orchestrator, b"# Title\n\nold\n")

    written, errors = _parse(initialized_orchestrator, _file_start("# Title\n\nnew"))

    assert written == ["README.md"]
    assert errors == []
    assert path.read_bytes() == b"# Title\n\nnew\n"
