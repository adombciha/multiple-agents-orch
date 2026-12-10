from unittest.mock import Mock

import pytest

from orchestrator.roles.base_agent import missing_request_files


@pytest.mark.parametrize(
    "requirements",
    [
        "Fix the bug (./app.py).",
        "Fix the bug in `./app.py`.",
        'Fix the bug in "./app.py", then stop.',
        "修改./app.py。不要修改其他檔案。",
    ],
)
def test_wrapped_dot_slash_mentions_cover_the_requested_file(requirements):
    assert missing_request_files("Only modify ./app.py.", requirements) == []


@pytest.mark.parametrize(
    ("request_text", "requirements", "missing"),
    [
        ("Only modify ./src/app.py.", "Edit ./app.py", ["src/app.py"]),
        ("Only modify ./app.py.", "Edit ./src/app.py", ["app.py"]),
        ("Only modify ./app.py.", "Edit ../app.py", ["app.py"]),
        ("Only modify ./app.py.", "Edit ./app.pyc", ["app.py"]),
    ],
)
def test_dot_slash_normalization_does_not_match_a_different_file(
    request_text, requirements, missing
):
    assert missing_request_files(request_text, requirements) == missing


@pytest.mark.parametrize(
    ("saved_requirements", "paused"),
    [("Fix the bug in ./app.py", False), ("Fix the bug in ./cli.py", True)],
)
def test_developing_plan_checks_saved_dot_slash_requirements(
    initialized_orchestrator, monkeypatch, saved_requirements, paused
):
    app = initialized_orchestrator
    app.request_path.write_text("Only modify ./app.py.", encoding="utf-8")
    app.requirements_path.write_text(saved_requirements, encoding="utf-8")
    manager = Mock(side_effect=RuntimeError("planning model reached"))
    monkeypatch.setattr(app, "call_manager", manager)
    if paused:
        app.step_developing_plan()
        manager.assert_not_called()
        assert app.state["state"] == "WAITING_FOR_OWNER"
        assert "app.py" in app.state["human_review_details"]
    else:
        with pytest.raises(RuntimeError, match="planning model reached"):
            app.step_developing_plan()
        manager.assert_called_once()
