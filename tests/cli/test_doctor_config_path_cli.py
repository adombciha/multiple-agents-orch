"""`doctor` hints must lead to a config file that really exists (#195)."""

import json
import re
from unittest.mock import Mock

import pytest

import orchestrator
from orchestrator.core import doctor
from tests.cli.test_doctor import (
    ALL_DEFAULT_OLLAMA_MODELS,
    run_doctor_cli,
    tags_response,
)
from tests.helpers.ai_company import write_ai_company


@pytest.mark.parametrize(
    "branch, directory",
    [
        ("main", ".ai-company-my-app-main"),
        ("feat/login", ".ai-company-my-app-feat-login"),
        ("", ".ai-company-my-app-HEAD"),  # detached HEAD
        (None, ".ai-company"),  # not a Git workspace
    ],
    ids=["branch", "slash-branch", "detached-head", "no-git"],
)
def test_every_cli_hint_names_the_existing_config(
    tmp_path, monkeypatch, capsys, branch, directory
):
    def fake_git(cmd, *args, **kwargs):
        if branch is not None and cmd[1] == "rev-parse":
            return Mock(returncode=0, stdout="true\n", stderr="")
        if branch is not None and cmd[1] == "branch":
            return Mock(returncode=0, stdout=f"{branch}\n", stderr="")
        return Mock(returncode=1, stdout="", stderr="")

    monkeypatch.setattr(orchestrator.subprocess, "run", Mock(side_effect=fake_git))
    # A folder name that needs sanitizing in the Git directory name.
    workspace = tmp_path / "my app"
    workspace.mkdir()
    write_ai_company(workspace)
    (workspace / ".ai-company").rename(workspace / directory)

    monkeypatch.setattr(
        doctor.shutil,
        "which",
        lambda name: None if name == "agy" else f"/usr/bin/{name}",
    )
    installed = [m for m in ALL_DEFAULT_OLLAMA_MODELS if m != "d3:4b"]
    monkeypatch.setattr(
        doctor.requests, "get", lambda url, **kwargs: tags_response(installed)
    )

    code, out = run_doctor_cli(workspace, monkeypatch, capsys)

    assert code == 1
    # One missing-CLI hint and one uninstalled-model hint, each with a path
    # that works from the directory the user ran `doctor` in.
    named = re.findall(r"(?:routes in|remove it from) (.+)\.$", out, re.MULTILINE)
    assert named == [f"{directory}/config.json"] * 2
    for path in named:
        assert json.loads((workspace / path).read_text(encoding="utf-8"))
