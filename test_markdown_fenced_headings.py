"""Lines inside fenced code blocks are not Markdown headings."""

from unittest.mock import Mock

import pytest

from test_orchestrator import approve_test_implementation


@pytest.mark.parametrize(
    ("fence", "comment"), [("```", "# install deps"), ("~~~", "## not a heading")]
)
def test_section_edit_skips_comment_lines_inside_code_fences(
    initialized_orchestrator, fence, comment
):
    readme = initialized_orchestrator.workspace / "README.md"
    readme.write_text(
        f"# Project\n\n## Install\n\nRun:\n\n{fence}bash\n{comment}\n"
        f"pip install -r req.txt\n{fence}\n\n## Usage\n\nKeep\n",
        encoding="utf-8",
    )
    output = (
        "[SECTION_EDIT_START: README.md]\n[HEADING]\n## Install\n[CONTENT]\n"
        f"Run:\n\n{fence}bash\npip install .\n{fence}\n"
        "[SECTION_EDIT_END: README.md]"
    )

    written = initialized_orchestrator.parse_and_write_files(
        output, ["README.md"], allowed_heading="## Install"
    )

    assert written == ["README.md"]
    assert readme.read_text(encoding="utf-8") == (
        f"# Project\n\n## Install\n\nRun:\n\n{fence}bash\npip install .\n{fence}\n\n"
        "## Usage\n\nKeep\n"
    )


@pytest.mark.parametrize(
    "output",
    [
        "[FILE_START: README.md]\n# Project\n\n## Install\n\n```bash\nmake all\n```\n"
        "[FILE_END: README.md]",
        "[FILE_EDIT_START: README.md]\n[OLD]\n# old comment\nmake\n[NEW]\nmake all\n"
        "[FILE_EDIT_END: README.md]",
    ],
    ids=["full_rewrite", "file_edit"],
)
def test_markdown_change_may_drop_code_comment(initialized_orchestrator, output):
    readme = initialized_orchestrator.workspace / "README.md"
    readme.write_text(
        "# Project\n\n## Install\n\n```bash\n# old comment\nmake\n```\n",
        encoding="utf-8",
    )

    written = initialized_orchestrator.parse_and_write_files(output, ["README.md"])

    assert written == ["README.md"]
    content = readme.read_text(encoding="utf-8")
    assert "make all" in content
    assert "# old comment" not in content


@pytest.mark.parametrize(
    "block",
    [
        "```bash\n# install deps\n```",
        "````\n```\n# still inside\n````",
        "```\n```python\n# still inside\n```",
        "~~~\n```\n# still inside\n~~~",
        "    ```",
        "```make``` runs it",
    ],
    ids=[
        "plain",
        "longer_fence",
        "info_string",
        "other_char",
        "indented_not_fence",
        "inline_code",
    ],
)
def test_markdown_headings_ignore_fenced_lines(initialized_orchestrator, block):
    workspace = initialized_orchestrator.workspace
    (workspace / "README.md").write_text(
        f"# Project\n\n## Install\n\n{block}\n\n## Usage\n", encoding="utf-8"
    )

    assert initialized_orchestrator.developer._markdown_headings(
        workspace, "README.md"
    ) == ["# Project", "## Install", "## Usage"]


def test_implementing_section_excerpt_keeps_whole_code_block(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    app.requirements_path.write_text("requirements", encoding="utf-8")
    app.plan_path.write_text("plan", encoding="utf-8")
    app.state["tasks"] = [
        {
            "id": "T-1",
            "description": "update README",
            "target_files": ["README.md"],
            "section_heading": "## Install",
            "output_contract": {"format": "markdown_section_replacements"},
            "status": "pending",
            "rd_level": "junior",
            "qa_level": "junior",
        }
    ]
    app.state["staffing"] = {"rd": {"junior": 1}, "qa": {"junior": 1}}
    section = "## Install\n\n```bash\n# install deps\nmake\n```\n\n"
    (app.workspace / "README.md").write_text(
        f"# Project\n\n{section}## Usage\n\nKeep\n", encoding="utf-8"
    )
    call_agent = Mock(
        return_value="[SECTION_EDIT_START: README.md]\n[HEADING]\n## Install\n"
        "[CONTENT]\nUpdated\n[SECTION_EDIT_END: README.md]"
    )
    monkeypatch.setattr(app, "call_agent", call_agent)

    approve_test_implementation(app)
    app.step_implementing()

    prompt = call_agent.call_args.args[1]
    assert f"[CURRENT_FILE: README.md]\n{section}\n[END_CURRENT_FILE:" in prompt
