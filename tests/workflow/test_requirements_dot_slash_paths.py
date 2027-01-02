import json
from unittest.mock import Mock

from orchestrator.roles.base_agent import missing_request_files


def test_dot_slash_request_and_requirements_match():
    assert (
        missing_request_files(
            "Only modify ./app.py to fix the bug.", "Fix the bug in ./app.py"
        )
        == []
    )


def test_dot_slash_bullet_scope_matches_echoed_requirements():
    request = "Add a flag.\n## Files\n- ./src/app.py\n- ./README.md\n"
    requirements = json.dumps(
        {
            "functional_requirements": [
                "Update ./src/app.py",
                "Document it in ./README.md",
            ]
        }
    )
    assert missing_request_files(request, requirements) == []


def test_plain_request_matches_dot_slash_requirements():
    assert missing_request_files("Only modify app.py.", "Edit ./app.py") == []


def test_dot_slash_still_reports_truly_missing_file():
    assert missing_request_files(
        "Only modify ./app.py and ./cli.py.", "Edit ./app.py"
    ) == ["cli.py"]


def test_planning_accepts_dot_slash_requirements(initialized_orchestrator, monkeypatch):
    app = initialized_orchestrator
    request = """## Context
Test the existing workflow, not its implementation.
## Scope
Only add:
- ./live_answer.py
- ./test_live_answer.py
Do not modify orchestrator.py.
## Goal
Implement integer addition and pytest coverage.
"""
    requirements = json.dumps(
        {
            "project_overview": "Implement ./live_answer.py and ./test_live_answer.py",
            "functional_requirements": [
                "Add integer addition in ./live_answer.py",
                "Add pytest tests in ./test_live_answer.py",
            ],
            "technical_specifications": ["Python and pytest"],
            "scope_boundaries": ["No unrelated edits"],
        }
    )
    app.request_path.write_text(request, encoding="utf-8")
    monkeypatch.setattr(
        app,
        "call_manager",
        Mock(side_effect=['{"use_sales": false}', requirements]),
    )
    app.step_planning()
    assert app.state["state"] == "DEVELOPING_PLAN"
