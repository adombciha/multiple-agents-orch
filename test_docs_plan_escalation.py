import re
from pathlib import Path

from orchestrator.core.config import DEFAULT_CONFIG

REPO_ROOT = Path(__file__).resolve().parent


def test_readme_documents_max_plan_escalations():
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    assert "max_plan_escalations" in readme

    lines = readme.splitlines()
    qa_failed_rows = [
        line for line in lines if line.startswith("| QA") and "`FAILED`" in line
    ]
    reviewer_rejected_rows = [
        line for line in lines if line.startswith("| Reviewer") and "`REJECTED`" in line
    ]

    assert qa_failed_rows, "Expected QA FAILED row in README.md"
    assert reviewer_rejected_rows, "Expected Reviewer REJECTED row in README.md"
    assert all("DEVELOPING_PLAN" in line for line in qa_failed_rows)
    assert all("DEVELOPING_PLAN" in line for line in reviewer_rejected_rows)


def test_workflow_fsm_shows_replan_transitions():
    fsm_doc = (REPO_ROOT / "docs" / "workflow-fsm.md").read_text(encoding="utf-8")
    sources = set(
        re.findall(
            r"^\s*(IMPLEMENTING|TESTING|REVIEWING_CODE) --> DEVELOPING_PLAN",
            fsm_doc,
            flags=re.MULTILINE,
        )
    )
    assert sources == {"IMPLEMENTING", "TESTING", "REVIEWING_CODE"}


def test_documented_default_matches_config():
    assert DEFAULT_CONFIG["max_plan_escalations"] == 1

    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    config_rows = [
        line
        for line in readme.splitlines()
        if line.startswith("| `max_plan_escalations`")
    ]
    assert config_rows, "Expected max_plan_escalations row in README.md"
    assert any("default `1`" in line for line in config_rows)
