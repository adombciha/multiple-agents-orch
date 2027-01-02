"""A section-scoped task must neither be asked for, nor accept, a whole file (#204)."""

from unittest.mock import Mock

import pytest

from tests.workflow.test_orchestrator import approve_test_implementation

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


def _setup_section_task(app):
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


def test_mixed_section_and_file_start_reply_is_rejected_without_partial_write(
    readme_app, monkeypatch
):
    app = readme_app
    _setup_section_task(app)
    mixed_reply = f"{SECTION_BLOCK}\n\n{FILE_START_REWRITE}"
    monkeypatch.setattr(app, "call_agent", Mock(return_value=mixed_reply))

    approve_test_implementation(app)
    app.step_implementing()

    assert (app.workspace / "README.md").read_text(encoding="utf-8") == README
    assert app.state["tasks"][0]["status"] != "completed"
    assert "section" in app.state["tasks"][0]["last_error"]


def test_ollama_section_task_bare_markdown_reply_is_not_written(
    readme_app, monkeypatch
):
    app = readme_app
    _setup_section_task(app)
    monkeypatch.setattr(app, "call_agent", Mock(return_value=BARE_REWRITE))

    approve_test_implementation(app)
    app.step_implementing()

    assert (app.workspace / "README.md").read_text(encoding="utf-8") == README
    assert app.state["tasks"][0]["status"] != "completed"
    assert "section" in app.state["tasks"][0]["last_error"]


def test_step_implementing_ollama_route_sends_no_file_start_hint_and_retries_to_success(
    readme_app, monkeypatch
):
    from orchestrator.backends import ollama_client

    app = readme_app
    _setup_section_task(app)
    app.state["state"] = "IMPLEMENTING"
    app.config["role_model_routes"] = {"developer_junior": [["ollama", "m"]]}
    app.config["ollama_router_enabled"] = False
    monkeypatch.setattr(ollama_client, "ollama_auto_candidates", lambda *a, **kw: ["m"])

    prompts = []
    replies = iter([FILE_START_REWRITE, SECTION_BLOCK])

    def fake_ollama(prompt, system_prompt=None, **kw):
        prompts.append(prompt)
        return next(replies)

    monkeypatch.setattr(app, "call_ollama", fake_ollama)

    approve_test_implementation(app)
    app.step_implementing()

    assert len(prompts) == 2
    assert "[SECTION_EDIT_START:" in prompts[0]
    assert "[FILE_START:" not in prompts[0]
    assert "complete file contents" not in prompts[0]
    assert "section-scoped" in prompts[1]
    assert "complete file contents" not in prompts[1]
    assert "CRITICAL: You do not have access to terminal tools." not in prompts[1]
    assert app.state["tasks"][0]["status"] == "completed"
    written = (app.workspace / "README.md").read_text(encoding="utf-8")
    assert "keep A" in written
    assert "new B" in written
    assert "CLOBBERED" not in written


@pytest.mark.parametrize("role", ["developer_middle", "developer_senior"])
@pytest.mark.parametrize(
    "marker",
    [
        "[SECTION_EDIT_START: README.md]\n[HEADING]\n## B\n[CONTENT]\n...\n"
        "[SECTION_EDIT_END: README.md]",
        "[FILE_EDIT_START: a.py]\n[OLD]\nx\n[NEW]\ny\n[FILE_EDIT_END: a.py]",
    ],
)
def test_fallback_preserves_edit_contract_for_other_developer_roles(
    initialized_orchestrator, role, marker
):
    sent = fallback_prompt(initialized_orchestrator, f"Task\n{marker}", role=role)

    assert "[FILE_START:" not in sent
    assert "complete file contents" not in sent


def test_fallback_does_not_duplicate_file_start_or_add_hint_on_auto_route(
    initialized_orchestrator, monkeypatch
):
    from orchestrator.backends import ollama_client

    app = initialized_orchestrator
    existing = "Task\n[FILE_START: a.py]\nx = 1\n[FILE_END: a.py]"
    sent_existing = fallback_prompt(app, existing)
    assert sent_existing == existing

    app.config["ollama_router_enabled"] = False
    monkeypatch.setattr(ollama_client, "ollama_auto_candidates", lambda *a, **kw: ["m"])
    calls = []
    app.call_ollama = lambda prompt, system_prompt=None, **kw: (
        calls.append(prompt) or "ok"
    )
    edit_prompt = (
        "Task\n[FILE_EDIT_START: a.py]\n[OLD]\nx\n[NEW]\ny\n[FILE_EDIT_END: a.py]"
    )
    app.call_agent_ollama_fallback("developer_junior", edit_prompt, model=None)

    assert len(calls) == 1
    assert calls[0] == edit_prompt
    assert "[FILE_START:" not in calls[0]
    assert "complete file contents" not in calls[0]


def test_file_level_task_accepts_bare_markdown_and_ignores_non_single_md(readme_app):
    written = readme_app.parse_and_write_files(
        BARE_REWRITE, ["README.md"], allowed_heading=None
    )
    assert written == ["README.md"]
    assert (readme_app.workspace / "README.md").read_text(
        encoding="utf-8"
    ) == BARE_REWRITE

    (readme_app.workspace / "README.md").write_text(README, encoding="utf-8")
    (readme_app.workspace / "CHANGELOG.md").write_text("# Log\n", encoding="utf-8")
    assert (
        readme_app.parse_and_write_files(
            BARE_REWRITE, ["README.md", "CHANGELOG.md"], allowed_heading=None
        )
        == []
    )
    assert (readme_app.workspace / "README.md").read_text(encoding="utf-8") == README

    notes = readme_app.workspace / "notes.txt"
    notes.write_text("original\n", encoding="utf-8")
    assert (
        readme_app.parse_and_write_files(
            "# heading\nnew\n", ["notes.txt"], allowed_heading=None
        )
        == []
    )
    assert notes.read_text(encoding="utf-8") == "original\n"


def test_step_implementing_multi_file_edit_ollama_prompt_has_no_file_start_hint(
    initialized_orchestrator, monkeypatch
):
    from orchestrator.backends import ollama_client

    app = initialized_orchestrator
    app.config["use_worktree"] = False
    app.config["backends"]["developer_junior"] = "ollama"
    app.config["role_model_routes"] = {"developer_junior": [["ollama", "m"]]}
    app.config["ollama_router_enabled"] = False
    monkeypatch.setattr(ollama_client, "ollama_auto_candidates", lambda *a, **kw: ["m"])

    (app.workspace / "a.py").write_text("x = 1\n", encoding="utf-8")
    (app.workspace / "b.py").write_text("y = 1\n", encoding="utf-8")
    app.requirements_path.write_text("requirements", encoding="utf-8")
    app.plan_path.write_text("plan", encoding="utf-8")
    app.state["tasks"] = [
        {
            "id": "T-1",
            "description": "update a and b",
            "target_files": ["a.py", "b.py"],
            "output_contract": {"format": "file_blocks"},
            "status": "pending",
            "rd_level": "junior",
            "qa_level": "junior",
        }
    ]
    app.state["staffing"] = {"rd": {"junior": 1}, "qa": {"junior": 1}}

    prompts = []
    valid_edits = (
        "[FILE_EDIT_START: a.py]\n[OLD]\nx = 1\n[NEW]\nx = 2\n[FILE_EDIT_END: a.py]\n"
        "[FILE_EDIT_START: b.py]\n[OLD]\ny = 1\n[NEW]\ny = 2\n[FILE_EDIT_END: b.py]"
    )

    def fake_ollama(prompt, system_prompt=None, **kw):
        prompts.append(prompt)
        return valid_edits

    monkeypatch.setattr(app, "call_ollama", fake_ollama)

    approve_test_implementation(app)
    app.step_implementing()

    assert len(prompts) == 1
    assert "[FILE_EDIT_START:" in prompts[0]
    assert "[FILE_START:" not in prompts[0]
    assert "complete file contents" not in prompts[0]
    assert app.state["tasks"][0]["status"] == "completed"
    assert (app.workspace / "a.py").read_text(encoding="utf-8") == "x = 2\n"
    assert (app.workspace / "b.py").read_text(encoding="utf-8") == "y = 2\n"


@pytest.mark.parametrize("dry_run", [False, True])
def test_code_task_with_empty_section_heading_accepts_file_start(
    initialized_orchestrator, dry_run
):
    # A planner may emit "section_heading": "" for a code task; that is no section.
    app = initialized_orchestrator
    app.config["use_worktree"] = False
    errors = []

    written = app.parse_and_write_files(
        "[FILE_START: tool.py]\nprint('hi')\n[FILE_END: tool.py]",
        ["tool.py"],
        dry_run=dry_run,
        allowed_heading="",
        validation_errors=errors,
    )

    assert written == ["tool.py"], errors
