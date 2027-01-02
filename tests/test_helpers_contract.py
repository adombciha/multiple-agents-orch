"""Edge cases for the shared test helpers and the root-test migration (#80)."""

from __future__ import annotations

import json
import re

import pytest

from orchestrator import DEFAULT_CONFIG
from tests.helpers.ai_company import QA_REQUEST, write_ai_company
from tests.helpers.paths import REPO_ROOT

# Built from parts so this file does not match its own scan.
OLD_IMPORT = re.compile(r"^\s*from con" + r"ftest import", re.MULTILINE)
OLD_ROOT = re.compile(r"Path\(__fi" + r"le__\)")


def _read(workspace, name):
    path = workspace / ".ai-company" / name
    return json.loads(path.read_text(encoding="utf-8"))


def test_repo_root_is_absolute_and_holds_tests_conftest():
    assert REPO_ROOT.is_absolute()
    assert (REPO_ROOT / "tests" / "conftest.py").is_file()
    assert not (REPO_ROOT / "conftest.py").exists()
    assert (REPO_ROOT / "tests").is_dir()


def test_qa_request_text_is_unchanged():
    assert QA_REQUEST == "Only modify app.py. Do not run real model performance tests."


def test_write_ai_company_returns_what_it_wrote(tmp_path):
    config, state = write_ai_company(
        tmp_path,
        config_overrides={"max_revisions": 3},
        state_overrides={"state": "TESTING", "code_revisions": 2},
    )

    assert config == _read(tmp_path, "config.json")
    assert state == _read(tmp_path, "state.json")
    assert state["state"] == "TESTING"
    assert state["code_revisions"] == 2
    assert state["plan_revisions"] == 0


def test_write_ai_company_merges_nested_overrides_without_dropping_siblings(tmp_path):
    nested = next(
        key
        for key, value in DEFAULT_CONFIG.items()
        if isinstance(value, dict) and len(value) >= 2
    )
    first, *others = list(DEFAULT_CONFIG[nested])
    config, _ = write_ai_company(
        tmp_path, config_overrides={nested: {first: "sentinel-value"}}
    )

    assert config[nested][first] == "sentinel-value"
    for key in others:
        assert config[nested][key] == DEFAULT_CONFIG[nested][key]


def test_write_ai_company_does_not_mutate_default_config(tmp_path):
    nested = next(k for k, v in DEFAULT_CONFIG.items() if isinstance(v, dict))
    before = json.dumps(DEFAULT_CONFIG, sort_keys=True)

    write_ai_company(
        tmp_path,
        config_overrides={"max_revisions": 99, nested: {"added-key": 1}},
    )

    assert json.dumps(DEFAULT_CONFIG, sort_keys=True) == before


def test_write_ai_company_refuses_an_existing_ai_dir(tmp_path):
    write_ai_company(tmp_path)

    with pytest.raises(FileExistsError):
        write_ai_company(tmp_path)


def test_initialized_orchestrator_fixture_still_works_under_tests_dir(
    initialized_orchestrator,
):
    app = initialized_orchestrator

    assert app.state["state"] == "PLANNING"
    assert app.config["ollama_url"] == "http://localhost:11434"


def test_no_root_test_file_imports_conftest_or_locates_root_by_path_file():
    assert sorted(REPO_ROOT.glob("test_*.py")) == []
    offenders = []
    for path in sorted((REPO_ROOT / "tests").rglob("test_*.py")):
        if path.name == "test_helpers_contract.py":
            continue
        text = path.read_text(encoding="utf-8")
        if OLD_IMPORT.search(text):
            offenders.append(f"{path.relative_to(REPO_ROOT)}: imports from conftest")
        if OLD_ROOT.search(text):
            offenders.append(f"{path.relative_to(REPO_ROOT)}: uses the old root lookup")

    assert offenders == []
