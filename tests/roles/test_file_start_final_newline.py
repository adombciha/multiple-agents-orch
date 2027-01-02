"""A FILE_START full rewrite leaves the file ending with exactly one line break."""

from __future__ import annotations

import pytest

from orchestrator.core.project_files import with_final_newline


def _block(path: str, content: str) -> str:
    return f"[FILE_START: {path}]\n{content}\n[FILE_END: {path}]"


@pytest.mark.parametrize(
    "name, before, response, after",
    [
        ("app.py", b"A = 1\n", _block("app.py", "A = 2"), b"A = 2\n"),
        (
            "README.md",
            b"# T\n\nbody\n",
            _block("README.md", "# T\n\nbody 2"),
            b"# T\n\nbody 2\n",
        ),
        ("app.py", b"A = 1\n", _block("app.py", "A = 2\n\n\n\n"), b"A = 2\n"),
        (
            "app.py",
            b"A = 1\r\nB = 2\r\n",
            _block("app.py", "A = 1\nB = 20"),
            b"A = 1\r\nB = 20\r\n",
        ),
        (
            "new.py",
            None,
            "[FILE_START: new.py]\r\nx = 1\r\ny = 2\r\n[FILE_END: new.py]",
            b"x = 1\r\ny = 2\r\n",
        ),
        ("README.md", b"# T\n\nold\n", "# T\n\nnew", b"# T\n\nnew\n"),
    ],
    ids=["python", "markdown", "blank-lines", "crlf-target", "crlf-new", "bare-md"],
)
def test_file_start_write_ends_with_one_line_break(
    initialized_orchestrator, name, before, response, after
):
    app = initialized_orchestrator
    app.config["use_worktree"] = False
    path = app.workspace / name
    if before is not None:
        path.write_bytes(before)

    written = app.developer.parse_and_write_files(response, [name])

    assert written == [name]
    assert path.read_bytes() == after


def test_dry_run_still_writes_nothing(initialized_orchestrator):
    app = initialized_orchestrator
    app.config["use_worktree"] = False
    path = app.workspace / "app.py"
    path.write_bytes(b"A = 1\n")

    app.developer.parse_and_write_files(
        _block("app.py", "A = 2"), ["app.py"], dry_run=True
    )

    assert path.read_bytes() == b"A = 1\n"


def test_with_final_newline_helper():
    assert with_final_newline("a") == "a\n"
    assert with_final_newline("a\r\nb") == "a\r\nb\r\n"
