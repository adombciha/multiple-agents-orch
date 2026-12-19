"""Layout tests for the tests/ package and shared helpers (#80)."""

from __future__ import annotations

import json
import os

import pytest
import requests

from tests.helpers.ai_company import write_ai_company
from tests.helpers.paths import REPO_ROOT


def test_repo_root_points_at_the_checkout():
    assert (REPO_ROOT / "function_length_baseline.json").is_file()
    assert (REPO_ROOT / "orchestrator" / "__init__.py").is_file()


def test_root_conftest_guards_apply_inside_tests_dir():
    os.fsync(-1)
    with pytest.raises(requests.ConnectionError, match="Tests are offline"):
        requests.get("http://127.0.0.1:9/")


def test_write_ai_company_creates_config_and_state(tmp_path):
    write_ai_company(tmp_path, config_overrides={"max_revisions": 7})

    config = json.loads(
        (tmp_path / ".ai-company" / "config.json").read_text(encoding="utf-8")
    )
    state = json.loads(
        (tmp_path / ".ai-company" / "state.json").read_text(encoding="utf-8")
    )

    assert config["max_revisions"] == 7
    assert config["ollama_url"] == "http://localhost:11434"
    assert state["state"] == "PLANNING"
