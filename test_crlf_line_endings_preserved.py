"""Editing an all-CRLF file must not rewrite its line endings to LF."""

from __future__ import annotations


def _write(app, name: str, output: str, **kwargs) -> list[str]:
    return app.developer.parse_and_write_files(output, [name], **kwargs)


def _file(app, name: str, content: bytes | None = None):
    app.config["use_worktree"] = False
    path = app.workspace / name
    if content is not None:
        path.write_bytes(content)
    return path


def _edit(old: str, new: str) -> str:
    return (
        f"[FILE_EDIT_START: app.py]\n[OLD]\n{old}\n[NEW]\n{new}\n"
        "[FILE_EDIT_END: app.py]\n"
    )


def _start(content: str, newline: str = "\n") -> str:
    return newline.join(["[FILE_START: app.py]", content, "[FILE_END: app.py]"])


CRLF_APP = b"def a():\r\n    return 1\r\n\r\n\r\ndef b():\r\n    return 2\r\n"


def test_file_edit_keeps_crlf_line_endings(initialized_orchestrator):
    app = initialized_orchestrator
    path = _file(app, "app.py", CRLF_APP)

    written = _write(app, "app.py", _edit("    return 1", "    return 10"))

    assert written == ["app.py"]
    assert path.read_bytes() == CRLF_APP.replace(b"return 1", b"return 10")


def test_two_file_edits_on_crlf_file_keep_crlf(initialized_orchestrator):
    app = initialized_orchestrator
    path = _file(app, "app.py", CRLF_APP)
    output = _edit("    return 1", "    return 10") + _edit(
        "    return 2", "    return 20"
    )

    _write(app, "app.py", output)

    expected = CRLF_APP.replace(b"return 1", b"return 10")
    assert path.read_bytes() == expected.replace(b"return 2", b"return 20")


def test_section_edit_keeps_crlf_line_endings(initialized_orchestrator):
    app = initialized_orchestrator
    before = b"# T\r\n\r\n## A\r\n\r\nold\r\n\r\n## B\r\n\r\nkeep\r\n"
    path = _file(app, "README.md", before)
    output = (
        "[SECTION_EDIT_START: README.md]\n[HEADING]\n## A\n[CONTENT]\nnew\n"
        "[SECTION_EDIT_END: README.md]\n"
    )

    _write(app, "README.md", output, allowed_heading="## A")

    assert path.read_bytes() == before.replace(b"old", b"new")


def test_file_start_rewrite_of_crlf_file_keeps_crlf(initialized_orchestrator):
    app = initialized_orchestrator
    path = _file(app, "app.py", CRLF_APP)

    _write(app, "app.py", _start("def a():\n    return 5"))
    assert path.read_bytes() == b"def a():\r\n    return 5\r\n"

    _write(app, "app.py", _start("def a():\r\n    return 6", newline="\r\n"))
    assert path.read_bytes() == b"def a():\r\n    return 6\r\n"


def test_lf_and_new_files_stay_lf(initialized_orchestrator):
    app = initialized_orchestrator
    path = _file(app, "app.py", CRLF_APP.replace(b"\r\n", b"\n"))
    _write(app, "app.py", _edit("    return 1", "    return 10"))
    assert b"\r" not in path.read_bytes()

    path.unlink()
    _write(app, "app.py", _start("def a():\n    return 5"))
    assert b"\r" not in path.read_bytes()

    path.write_bytes(b"def a():\r\n    return 1\n")
    _write(app, "app.py", _edit("    return 1", "    return 10"))
    assert path.read_bytes() == b"def a():\n    return 10\n"
