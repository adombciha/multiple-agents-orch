"""Caller, retry, and edge-case tests for unchanged Markdown full-file rewrites."""

from __future__ import annotations

from unittest.mock import Mock

import pytest

from orchestrator.backends import vendor_quota
from tests.workflow.test_orchestrator import approve_test_implementation

SKIP = "Skipping unchanged file response"


def _setup_file(app, relpath: str, content: bytes):
    app.config["use_worktree"] = False
    path = app.workspace / relpath
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


def _file_start(filepath: str, content: str, newline: str = "\n") -> str:
    return newline.join(
        [f"[FILE_START: {filepath}]", content, f"[FILE_END: {filepath}]"]
    )


def _parse(app, response: str, allowed_files: list[str], dry_run: bool = False):
    errors: list[str] = []
    written = app.developer.parse_and_write_files(
        response,
        allowed_files,
        dry_run=dry_run,
        validation_errors=errors,
    )
    return written, errors


def test_step_implementing_retries_unchanged_markdown_with_error_and_succeeds(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    app.config["use_worktree"] = False
    app.config["developer_contract_retries_per_route"] = 1
    app.config["max_developer_calls_per_task"] = 3
    app.config["role_model_routes"]["developer_senior"] = [["agy", "model-a"]]
    app.requirements_path.write_text("Update README body", encoding="utf-8")
    app.plan_path.write_text("Update README", encoding="utf-8")
    app.state.update(
        state="IMPLEMENTING",
        tasks=[
            {
                "id": "T-MD-RETRY",
                "description": "Update README.md",
                "target_files": ["README.md"],
                "output_contract": {"format": "file_blocks"},
                "status": "pending",
                "rd_level": "senior",
                "qa_level": "senior",
            }
        ],
        staffing={"rd": {"senior": 1}, "qa": {"senior": 1}},
    )
    readme = _setup_file(app, "README.md", b"# Title\n\nold body\n")
    unchanged_reply = (
        "[FILE_START: README.md]\n# Title\n\nold body\n[FILE_END: README.md]"
    )
    updated_reply = (
        "[FILE_START: README.md]\n# Title\n\nnew body\n[FILE_END: README.md]"
    )
    call = Mock(side_effect=[unchanged_reply, updated_reply])
    monkeypatch.setattr(app, "call_agy", call)
    monkeypatch.setattr(vendor_quota, "backend_available", Mock(return_value=True))

    approve_test_implementation(app)
    app.step_implementing()

    assert call.call_count == 2
    retry_prompt = call.call_args_list[1].args[0]
    assert f"{SKIP}: README.md" in retry_prompt
    assert app.state["tasks"][0]["status"] == "completed"
    assert readme.read_bytes() == b"# Title\n\nnew body\n"


def test_step_implementing_does_not_complete_or_truncate_when_markdown_stays_unchanged(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    app.config["use_worktree"] = False
    app.config["developer_contract_retries_per_route"] = 1
    app.config["max_developer_calls_per_task"] = 2
    app.config["role_model_routes"]["developer_senior"] = [["agy", "model-a"]]
    app.requirements_path.write_text("Update README body", encoding="utf-8")
    app.plan_path.write_text("Update README", encoding="utf-8")
    app.state.update(
        state="IMPLEMENTING",
        tasks=[
            {
                "id": "T-MD-STUCK",
                "description": "Update README.md",
                "target_files": ["README.md"],
                "output_contract": {"format": "file_blocks"},
                "status": "pending",
                "rd_level": "senior",
                "qa_level": "senior",
            }
        ],
        staffing={"rd": {"senior": 1}, "qa": {"senior": 1}},
    )
    original = b"# Title\n\nbody\n"
    readme = _setup_file(app, "README.md", original)
    unchanged_reply = "[FILE_START: README.md]\n# Title\n\nbody\n[FILE_END: README.md]"
    call = Mock(return_value=unchanged_reply)
    monkeypatch.setattr(app, "call_agy", call)
    monkeypatch.setattr(vendor_quota, "backend_available", Mock(return_value=True))

    approve_test_implementation(app)
    app.step_implementing()

    assert call.call_count == 2
    assert app.state["tasks"][0]["status"] != "completed"
    assert readme.read_bytes() == original


@pytest.mark.parametrize(
    "original",
    [
        b"# Title\n\nbody\n",
        b"\n\n# Title\n\nbody\n\n",
        b"# Title\n\nbody",
    ],
    ids=["trailing_newline", "leading_and_trailing_blank_lines", "no_trailing_newline"],
)
def test_unchanged_markdown_with_surrounding_whitespace_variants_is_rejected(
    initialized_orchestrator, original
):
    app = initialized_orchestrator
    path = _setup_file(app, "README.md", original)
    response = "[FILE_START: README.md]\n# Title\n\nbody\n\n[FILE_END: README.md]"

    written, errors = _parse(app, response, ["README.md"])

    assert written == []
    assert any(SKIP in error for error in errors)
    assert path.read_bytes() == original


def test_unchanged_fenced_markdown_inside_file_start_is_rejected(
    initialized_orchestrator,
):
    app = initialized_orchestrator
    original = b"# Title\n\nbody\n"
    path = _setup_file(app, "README.md", original)
    response = _file_start("README.md", "```markdown\n# Title\n\nbody\n```")

    written, errors = _parse(app, response, ["README.md"])

    assert written == []
    assert any(SKIP in error for error in errors)
    assert path.read_bytes() == original


def test_unchanged_uppercase_nested_markdown_rejected_and_new_markdown_written(
    initialized_orchestrator,
):
    app = initialized_orchestrator
    original = b"# Guide\n\ncontent\n"
    existing = _setup_file(app, "docs/GUIDE.MD", original)

    written, errors = _parse(
        app,
        _file_start("docs/GUIDE.MD", "# Guide\n\ncontent\n"),
        ["docs/GUIDE.MD"],
    )

    assert written == []
    assert any(SKIP in error for error in errors)
    assert existing.read_bytes() == original

    new_written, new_errors = _parse(
        app,
        _file_start("docs/NEW.md", "# New\n\nhello"),
        ["docs/NEW.md"],
    )

    assert new_written == ["docs/NEW.md"]
    assert new_errors == []
    assert (app.workspace / "docs/NEW.md").read_bytes() == b"# New\n\nhello\n"


def test_unchanged_markdown_in_mixed_multi_file_response_keeps_md_untouched(
    initialized_orchestrator,
):
    app = initialized_orchestrator
    original_md = b"# Title\n\nbody\n"
    readme = _setup_file(app, "README.md", original_md)
    py_path = _setup_file(app, "app.py", b"x = 1\n")
    response = (
        _file_start("README.md", "# Title\n\nbody\n")
        + "\n"
        + _file_start("app.py", "x = 2")
    )

    dry_written, dry_errors = _parse(
        app, response, ["README.md", "app.py"], dry_run=True
    )
    assert dry_written == ["app.py"]
    assert any(f"{SKIP}: README.md" in error for error in dry_errors)
    assert readme.read_bytes() == original_md
    assert py_path.read_bytes() == b"x = 1\n"

    written, errors = _parse(app, response, ["README.md", "app.py"])
    assert written == ["app.py"]
    assert any(f"{SKIP}: README.md" in error for error in errors)
    assert readme.read_bytes() == original_md
    assert py_path.read_bytes() == b"x = 2\n"


def test_unchanged_non_markdown_file_start_is_not_rejected_as_unchanged(
    initialized_orchestrator,
):
    app = initialized_orchestrator
    _setup_file(app, "app.py", b"x = 1\n")

    written, errors = _parse(app, _file_start("app.py", "x = 1"), ["app.py"])

    assert written == ["app.py"]
    assert errors == []


def test_unchanged_crlf_markdown_with_crlf_response_is_rejected(
    initialized_orchestrator,
):
    app = initialized_orchestrator
    original = b"# Title\r\n\r\nbody\r\n"
    path = _setup_file(app, "README.md", original)
    response = _file_start("README.md", "# Title\r\n\r\nbody\r\n", newline="\r\n")

    written, errors = _parse(app, response, ["README.md"])

    assert written == []
    assert any(SKIP in error for error in errors)
    assert path.read_bytes() == original
