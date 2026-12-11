"""Edge cases of the FILE_START final newline (#130), seen by the caller."""

from __future__ import annotations

SKIP = "Skipping unchanged file response"


def _block(path: str, content: str, newline: str = "\n") -> str:
    return newline.join([f"[FILE_START: {path}]", content, f"[FILE_END: {path}]"])


def _setup(app, name: str, content: bytes | None):
    app.config["use_worktree"] = False
    path = app.workspace / name
    if content is not None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    return path


def test_rewrite_with_same_content_leaves_file_bytes_identical(
    initialized_orchestrator,
):
    app = initialized_orchestrator
    original = b"A = 1\nB = 2\n"
    path = _setup(app, "app.py", original)

    written = app.developer.parse_and_write_files(
        _block("app.py", "A = 1\nB = 2"), ["app.py"]
    )

    assert written == ["app.py"]
    assert path.read_bytes() == original


def test_written_markdown_is_then_rejected_as_unchanged(initialized_orchestrator):
    app = initialized_orchestrator
    path = _setup(app, "README.md", b"# T\n\nold\n")
    response = _block("README.md", "# T\n\nnew")

    assert app.developer.parse_and_write_files(response, ["README.md"]) == ["README.md"]
    errors: list[str] = []
    again = app.developer.parse_and_write_files(
        response, ["README.md"], validation_errors=errors
    )

    assert again == []
    assert any(SKIP in error for error in errors)
    assert path.read_bytes() == b"# T\n\nnew\n"


def test_crlf_reply_with_trailing_blank_lines_ends_with_one_crlf(
    initialized_orchestrator,
):
    app = initialized_orchestrator
    path = _setup(app, "new.py", None)

    app.developer.parse_and_write_files(
        _block("new.py", "x = 1\r\ny = 2\r\n\r\n\r\n", newline="\r\n"), ["new.py"]
    )

    assert path.read_bytes() == b"x = 1\r\ny = 2\r\n"


def test_crlf_reply_to_all_crlf_target_has_no_doubled_carriage_return(
    initialized_orchestrator,
):
    app = initialized_orchestrator
    path = _setup(app, "app.py", b"A = 1\r\n")

    app.developer.parse_and_write_files(
        _block("app.py", "A = 2\r\nB = 3", newline="\r\n"), ["app.py"]
    )

    assert path.read_bytes() == b"A = 2\r\nB = 3\r\n"


def test_fenced_content_ends_with_one_newline(initialized_orchestrator):
    app = initialized_orchestrator
    path = _setup(app, "app.py", b"A = 1\n")

    app.developer.parse_and_write_files(
        _block("app.py", "```python\nA = 2\n\n```\n"), ["app.py"]
    )

    assert path.read_bytes() == b"A = 2\n"


def test_every_file_of_a_multi_file_response_ends_with_one_newline(
    initialized_orchestrator,
):
    app = initialized_orchestrator
    py_path = _setup(app, "app.py", b"A = 1\n")
    nested = _setup(app, "pkg/new.py", None)
    response = "\n".join([_block("app.py", "A = 2"), _block("pkg/new.py", "B = 1")])

    written = app.developer.parse_and_write_files(response, ["app.py", "pkg/new.py"])

    assert written == ["app.py", "pkg/new.py"]
    assert py_path.read_bytes() == b"A = 2\n"
    assert nested.read_bytes() == b"B = 1\n"


def test_file_edit_on_file_without_final_newline_is_left_as_is(
    initialized_orchestrator,
):
    app = initialized_orchestrator
    path = _setup(app, "app.py", b"A = 1\nB = 2")
    response = (
        "[FILE_EDIT_START: app.py]\n[OLD]\nB = 2\n[NEW]\nB = 3\n[FILE_EDIT_END: app.py]"
    )

    written = app.developer.parse_and_write_files(response, ["app.py"])

    assert written == ["app.py"]
    assert path.read_bytes() == b"A = 1\nB = 3"
