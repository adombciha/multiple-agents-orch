"""A section-scoped task must neither be asked for, nor accept, a whole file (#204)."""

from unittest.mock import Mock

import pytest

from test_orchestrator import approve_test_implementation

README = "# P\n\n## A\n\nkeep A\n\n## B\n\nold B\n"
BARE_REWRITE = "# P\n\n## A\n\nCLOBBERED\n\n## B\n\nnew B\n"
FILE_START_REWRITE = f"[FILE_START: README.md]\n{BARE_REWRITE}[FILE_END: README.md]"
SECTION_BLOCK = (
    "[SECTION_EDIT_START: README.md]\n[HEADING]\n## B\n[CONTENT]\nnew B\n"
    "[SECTION_EDIT_END: README.md]"
)


def fallback_prompt(app, prompt, role="developer_junior"):
    calls = []
    app.call_ollama = lambda prompt, system_prompt=None, **kw: (
        calls.append(prompt) or "ok"
    )
    app.call_agent_ollama_fallback(role, prompt, model="m")
    return calls[0]


@pytest.mark.parametrize(
    "marker",
    [
        "[SECTION_EDIT_START: README.md]\n[HEADING]\n## B\n[CONTENT]\n...\n"
        "[SECTION_EDIT_END: README.md]",
        "[FILE_EDIT_START: a.py]\n[OLD]\nx\n[NEW]\ny\n[FILE_EDIT_END: a.py]",
    ],
)
def test_fallback_does_not_add_full_file_instruction_to_edit_prompts(
    initialized_orchestrator, marker
):
    sent = fallback_prompt(initialized_orchestrator, f"Task\n{marker}")

    assert "[FILE_START:" not in sent
    assert "complete file contents" not in sent


def test_fallback_still_adds_file_block_instruction_when_prompt_has_no_format(
    initialized_orchestrator,
):
    developer = fallback_prompt(initialized_orchestrator, "Task")
    qa = fallback_prompt(initialized_orchestrator, "Task", role="qa_junior")

    assert "[FILE_START: path/to/file.ext]" in developer
    assert qa == "Task"


@pytest.fixture
def readme_app(initialized_orchestrator):
    app = initialized_orchestrator
    app.config["use_worktree"] = False
    (app.workspace / "README.md").write_text(README, encoding="utf-8")
    return app


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("output", [FILE_START_REWRITE, BARE_REWRITE])
def test_section_task_rejects_whole_file_rewrite(readme_app, output, dry_run):
    target = readme_app.workspace / "README.md"
    before = target.read_bytes()
    errors = []

    written = readme_app.parse_and_write_files(
        output,
        ["README.md"],
        dry_run=dry_run,
        allowed_heading="## B",
        validation_errors=errors,
    )

    assert written == []
    assert target.read_bytes() == before
    assert any("section" in error for error in errors)


def test_file_level_task_still_accepts_file_start(readme_app):
    written = readme_app.parse_and_write_files(
        FILE_START_REWRITE, ["README.md"], allowed_heading=None
    )

    assert written == ["README.md"]
    assert (readme_app.workspace / "README.md").read_text() == BARE_REWRITE


def test_section_task_section_block_still_written(readme_app):
    written = readme_app.parse_and_write_files(
        SECTION_BLOCK, ["README.md"], allowed_heading="## B"
    )

    text = (readme_app.workspace / "README.md").read_text()
    assert written == ["README.md"]
    assert "keep A" in text and "new B" in text


def test_ollama_section_task_file_start_reply_is_not_written(readme_app, monkeypatch):
    app = readme_app
    app.config["backends"]["developer_junior"] = "ollama"
    app.requirements_path.write_text("requirements", encoding="utf-8")
    app.plan_path.write_text("plan", encoding="utf-8")
    app.state["tasks"] = [
        {
            "id": "T-1",
            "description": "update README",
            "target_files": ["README.md"],
            "section_heading": "## B",
            "output_contract": {"format": "markdown_section_replacements"},
            "status": "pending",
            "rd_level": "junior",
            "qa_level": "junior",
        }
    ]
    app.state["staffing"] = {"rd": {"junior": 1}, "qa": {"junior": 1}}
    call_agent = Mock(return_value=FILE_START_REWRITE)
    monkeypatch.setattr(app, "call_agent", call_agent)

    approve_test_implementation(app)
    app.step_implementing()

    call_agent.assert_called()
    assert (app.workspace / "README.md").read_text(encoding="utf-8") == README
    assert app.state["tasks"][0]["status"] != "completed"
    assert "section-scoped" in app.state["tasks"][0]["last_error"]
