"""Caller-visible behavior of fenced and fence-only developer file blocks."""

from __future__ import annotations

from unittest.mock import Mock

import pytest

from orchestrator.backends import vendor_quota
from tests.workflow.test_orchestrator import approve_test_implementation


@pytest.mark.parametrize("body", ["```python\nvalue = 2", "```\r\nvalue = 2\r\n```"])
def test_fenced_variants_write_only_the_inner_content(initialized_orchestrator, body):
    output = f"[FILE_START: app.py]\n{body}\n[FILE_END: app.py]"

    assert initialized_orchestrator.parse_and_write_files(output, ["app.py"]) == [
        "app.py"
    ]
    target = initialized_orchestrator.workspace / "app.py"
    assert target.read_text(encoding="utf-8") == "value = 2\n"


def test_inner_fences_are_kept_when_content_does_not_start_with_one(
    initialized_orchestrator,
):
    body = "# Usage\n\n```bash\nrun\n```"
    output = f"[FILE_START: guide.md]\n{body}\n[FILE_END: guide.md]"

    assert initialized_orchestrator.parse_and_write_files(output, ["guide.md"]) == [
        "guide.md"
    ]
    target = initialized_orchestrator.workspace / "guide.md"
    assert target.read_text(encoding="utf-8") == body + "\n"


@pytest.mark.parametrize("body", ["```", "```markdown\r\n\r\n```"])
def test_fence_only_block_keeps_existing_markdown_and_names_the_file(
    initialized_orchestrator, body
):
    target = initialized_orchestrator.workspace / "notes.md"
    target.write_text("plain notes\n", encoding="utf-8")
    output = f"[FILE_START: notes.md]\n{body}\n[FILE_END: notes.md]"
    errors: list[str] = []

    written = initialized_orchestrator.parse_and_write_files(
        output, ["notes.md"], validation_errors=errors
    )

    assert written == []
    assert errors == ["Skipping empty file content: notes.md"]
    assert target.read_text(encoding="utf-8") == "plain notes\n"


def test_fence_only_block_does_not_discard_a_valid_sibling_block(
    initialized_orchestrator,
):
    output = (
        "[FILE_START: empty.py]\n```python\n[FILE_END: empty.py]\n"
        "[FILE_START: app.py]\nvalue = 2\n[FILE_END: app.py]"
    )
    errors: list[str] = []

    written = initialized_orchestrator.parse_and_write_files(
        output, ["empty.py", "app.py"], validation_errors=errors
    )

    assert written == ["app.py"]
    assert errors == ["Skipping empty file content: empty.py"]
    assert not (initialized_orchestrator.workspace / "empty.py").exists()


@pytest.mark.parametrize("body", ["```python", "```python\n```"])
def test_implementing_step_does_not_complete_a_task_from_a_fence_only_reply(
    initialized_orchestrator, monkeypatch, body
):
    app = initialized_orchestrator
    app.config["use_worktree"] = False
    app.config["max_developer_calls_per_task"] = 1
    app.config["role_model_routes"]["developer_senior"] = [["agy", "model-a"]]
    app.requirements_path.write_text("requirements", encoding="utf-8")
    app.plan_path.write_text("plan", encoding="utf-8")
    app.state.update(
        state="IMPLEMENTING",
        tasks=[
            {
                "id": "T-FENCE",
                "description": "Update app.py",
                "target_files": ["app.py"],
                "status": "pending",
                "rd_level": "senior",
                "qa_level": "senior",
            }
        ],
        staffing={"rd": {"senior": 1}, "qa": {"senior": 1}},
    )
    target = app.workspace / "app.py"
    target.write_text("value = 1\n", encoding="utf-8")
    call = Mock(return_value=f"[FILE_START: app.py]\n{body}\n[FILE_END: app.py]")
    monkeypatch.setattr(app, "call_agy", call)
    monkeypatch.setattr(vendor_quota, "backend_available", Mock(return_value=True))

    approve_test_implementation(app)
    app.step_implementing()

    call.assert_called_once()
    assert target.read_text(encoding="utf-8") == "value = 1\n"
    assert app.state["tasks"][0]["status"] != "completed"
