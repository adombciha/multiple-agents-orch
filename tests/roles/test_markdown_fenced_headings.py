"""Lines inside fenced code blocks are not Markdown headings."""

from unittest.mock import Mock

import pytest

from tests.workflow.test_orchestrator import approve_test_implementation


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


def test_unclosed_fence_extends_to_eof_for_headings_and_section_edit(
    initialized_orchestrator,
):
    workspace = initialized_orchestrator.workspace
    readme = workspace / "README.md"
    readme.write_text(
        "# Project\n\n## Install\n\n```bash\n# comment\n## Not A Heading\npip install x\n",
        encoding="utf-8",
    )

    assert initialized_orchestrator.developer._markdown_headings(
        workspace, "README.md"
    ) == ["# Project", "## Install"]

    output = (
        "[SECTION_EDIT_START: README.md]\n[HEADING]\n## Install\n[CONTENT]\n"
        "Run `pip install .`\n[SECTION_EDIT_END: README.md]"
    )
    written = initialized_orchestrator.parse_and_write_files(
        output, ["README.md"], allowed_heading="## Install"
    )

    assert written == ["README.md"]
    assert readme.read_text(encoding="utf-8") == (
        "# Project\n\n## Install\n\nRun `pip install .`\n"
    )


@pytest.mark.parametrize(
    "block",
    [
        "   ```bash\n# comment\n  ````   ",
        "~~~\n## inside\n~~~~  ",
        "```bash\n    ```\n## still inside\n```",
        "~~~\n~~~python\n## still inside\n~~~",
    ],
    ids=[
        "indented_and_longer_backtick_close",
        "longer_tilde_close_with_trailing_spaces",
        "four_space_close_ignored",
        "tilde_info_string_does_not_close",
    ],
)
def test_fence_closing_and_indentation_edge_cases(initialized_orchestrator, block):
    workspace = initialized_orchestrator.workspace
    (workspace / "README.md").write_text(
        f"# Project\n\n## Install\n\n{block}\n\n## Usage\n", encoding="utf-8"
    )

    assert initialized_orchestrator.developer._markdown_headings(
        workspace, "README.md"
    ) == ["# Project", "## Install", "## Usage"]


@pytest.mark.parametrize(
    "output",
    [
        "[FILE_START: README.md]\n# Project\n\n## Install\n\n```bash\nmake\n```\n"
        "[FILE_END: README.md]",
        "[FILE_EDIT_START: README.md]\n[OLD]\n## Usage\n\nKeep\n[NEW]\nKeep\n"
        "[FILE_EDIT_END: README.md]",
    ],
    ids=["full_rewrite", "file_edit"],
)
def test_real_heading_after_closed_fence_is_still_protected(
    initialized_orchestrator, output
):
    readme = initialized_orchestrator.workspace / "README.md"
    original = "# Project\n\n## Install\n\n```bash\n# comment\nmake\n````  \n\n## Usage\n\nKeep\n"
    readme.write_text(original, encoding="utf-8")
    errors: list[str] = []

    written = initialized_orchestrator.developer.parse_and_write_files(
        output, ["README.md"], validation_errors=errors
    )

    assert written == []
    assert any("removes existing headings" in err for err in errors)
    assert readme.read_text(encoding="utf-8") == original


def test_section_edit_ignores_duplicate_heading_inside_code_fence(
    initialized_orchestrator,
):
    readme = initialized_orchestrator.workspace / "README.md"
    readme.write_text(
        "# Project\n\n## Install\n\nExample:\n\n```markdown\n## Install\n```\n\n"
        "## Usage\n\nKeep\n",
        encoding="utf-8",
    )
    output = (
        "[SECTION_EDIT_START: README.md]\n[HEADING]\n## Install\n[CONTENT]\n"
        "Updated install steps.\n[SECTION_EDIT_END: README.md]"
    )

    written = initialized_orchestrator.parse_and_write_files(
        output, ["README.md"], allowed_heading="## Install"
    )

    assert written == ["README.md"]
    assert readme.read_text(encoding="utf-8") == (
        "# Project\n\n## Install\n\nUpdated install steps.\n\n## Usage\n\nKeep\n"
    )


def test_section_edit_rejects_heading_only_inside_code_fence(initialized_orchestrator):
    readme = initialized_orchestrator.workspace / "README.md"
    original = "# Project\n\n## Install\n\n```markdown\n## Fake\n```\n"
    readme.write_text(original, encoding="utf-8")
    output = (
        "[SECTION_EDIT_START: README.md]\n[HEADING]\n## Fake\n[CONTENT]\n"
        "Should not write\n[SECTION_EDIT_END: README.md]"
    )
    errors: list[str] = []

    written = initialized_orchestrator.developer.parse_and_write_files(
        output, ["README.md"], allowed_heading="## Fake", validation_errors=errors
    )

    assert written == []
    assert any("missing or ambiguous" in err for err in errors)
    assert readme.read_text(encoding="utf-8") == original


def test_section_edit_with_crlf_and_nested_subheading_skips_fenced_headings(
    initialized_orchestrator,
):
    readme = initialized_orchestrator.workspace / "README.md"
    readme.write_bytes(
        b"# Project\r\n\r\n## Install\r\n\r\n### Linux\r\n\r\n```bash\r\n"
        b"# top\r\n## mid\r\n### sub\r\napt install x\r\n```\r\n\r\n"
        b"## Usage\r\n\r\nKeep\r\n"
    )
    output = (
        "[SECTION_EDIT_START: README.md]\n[HEADING]\n### Linux\n[CONTENT]\n"
        "Run `apt install y`.\n[SECTION_EDIT_END: README.md]"
    )

    written = initialized_orchestrator.parse_and_write_files(
        output, ["README.md"], allowed_heading="### Linux"
    )

    assert written == ["README.md"]
    updated = readme.read_text(encoding="utf-8")
    assert "apt install x" not in updated
    assert "# top" not in updated
    assert "Run `apt install y`." in updated
    assert "## Usage\n\nKeep\n" in updated


def test_developing_plan_heading_inventory_excludes_fenced_lines(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    app.requirements_path.write_text("只允許修改 README.md", encoding="utf-8")
    app.request_path.write_text("只允許修改 README.md", encoding="utf-8")
    (app.workspace / "README.md").write_text(
        "# Project\n\n## Install\n\n```bash\n# install deps\n## not a heading\n```\n\n"
        "## Usage\n\nKeep\n",
        encoding="utf-8",
    )
    manager = Mock(
        return_value='{"tasks": [{"id": "DOC-1", "description": "update Install", '
        '"target_files": ["README.md"], "section_heading": "## Install", '
        '"rd_level": "junior", "qa_level": "junior"}], '
        '"staffing": {"rd": {"junior": 1}, "qa": {"junior": 1}}}'
    )
    monkeypatch.setattr(app, "call_manager", manager)

    app.step_developing_plan()

    prompt = manager.call_args.args[0]
    assert '["# Project", "## Install", "## Usage"]' in prompt
    assert "# install deps" not in prompt
    assert "## not a heading" not in prompt
