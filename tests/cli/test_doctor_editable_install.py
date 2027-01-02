"""Offline tests for editable-install detection in `doctor` (refs #187)."""

import copy
from pathlib import Path
from unittest.mock import Mock

import pytest
import requests

import orchestrator
from orchestrator.core import doctor
from orchestrator.core.config import DEFAULT_CONFIG
from tests.cli.test_doctor import _mock_healthy, run_doctor_cli
from tests.helpers.ai_company import write_ai_company


def make_pth(venv_root: Path, name: str, text: str | bytes) -> Path:
    site_packages = venv_root / "lib" / "python3.15" / "site-packages"
    site_packages.mkdir(parents=True, exist_ok=True)
    pth = site_packages / name
    if isinstance(text, bytes):
        pth.write_bytes(text)
    else:
        pth.write_text(text, encoding="utf-8")
    return pth


@pytest.fixture
def project_setup(tmp_path, monkeypatch):
    ws = tmp_path / "proj"
    (ws / "src").mkdir(parents=True)
    config = copy.deepcopy(DEFAULT_CONFIG)
    config["ollama_url"] = "http://localhost:11434"
    monkeypatch.delenv("VIRTUAL_ENV", raising=False)
    return ws, config


def test_editable_src_install_in_workspace_venv_is_reported(project_setup):
    ws, config = project_setup
    make_pth(ws / ".venv", "__editable__.pkg-0.1.0.pth", f"{ws / 'src'}\n")

    findings = doctor.editable_install_findings(config, ws, "CFG")

    assert len(findings) == 1
    assert "__editable__.pkg-0.1.0.pth" in findings[0]
    assert "PYTHONPATH=$PWD/src" in findings[0]
    assert "CFG" in findings[0]
    assert "in .venv " in findings[0]


def test_pythonpath_in_test_command_silences_the_hint(project_setup):
    ws, config = project_setup
    make_pth(ws / ".venv", "__editable__.pkg-0.1.0.pth", f"{ws / 'src'}\n")
    config["test_command"] = "PYTHONPATH=$PWD/src python3 -m pytest -q"

    assert doctor.editable_install_findings(config, ws, "CFG") == []


def test_pth_lines_that_do_not_point_into_the_checkout_are_ignored(
    tmp_path, project_setup
):
    ws, config = project_setup
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    pth = make_pth(
        ws / ".venv",
        "mixed.pth",
        "\n".join(
            [
                "# x",
                "import _virtualenv",
                "",
                str(outside),
                str(ws / "missing"),
                "extra",
            ]
        )
        + "\n",
    )
    (pth.parent / "extra").mkdir()

    assert doctor.editable_install_findings(config, ws, "CFG") == []


def test_no_worktree_means_no_editable_hint(project_setup, monkeypatch):
    ws, config = project_setup
    make_pth(ws / ".venv", "__editable__.pkg-0.1.0.pth", f"{ws / 'src'}\n")
    no_worktree = copy.deepcopy(config)
    no_worktree["use_worktree"] = False

    assert doctor.editable_install_findings(no_worktree, ws, "CFG") == []

    _mock_healthy(monkeypatch)
    monkeypatch.chdir(ws)
    assert doctor.check(config, "CFG") == []


def test_active_virtual_env_outside_the_workspace_is_checked(
    tmp_path, project_setup, monkeypatch
):
    ws, config = project_setup
    external_venv = tmp_path / "env"
    make_pth(external_venv, "__editable__.pkg-0.1.0.pth", f"{ws / 'src'}\n")
    monkeypatch.setenv("VIRTUAL_ENV", str(external_venv))

    findings = doctor.editable_install_findings(config, ws, "CFG")

    assert len(findings) == 1
    assert "__editable__.pkg-0.1.0.pth" in findings[0]
    assert "PYTHONPATH=$PWD/src" in findings[0]
    assert str(external_venv.resolve()) in findings[0]


def test_workspace_root_editable_suggests_pwd(project_setup):
    ws, config = project_setup
    make_pth(ws / ".venv", "__editable__.pkg-0.1.0.pth", f"{ws}\n")

    findings = doctor.editable_install_findings(config, ws, "CFG")

    assert len(findings) == 1
    assert "PYTHONPATH=$PWD`" in findings[0]
    assert "$PWD/." not in findings[0]


def test_doctor_cli_reports_editable_install_in_git_workspace(
    project_setup, monkeypatch, capsys
):
    ws, _ = project_setup

    def fake_git(cmd, *args, **kwargs):
        if cmd[1] == "rev-parse":
            return Mock(returncode=0, stdout="true\n", stderr="")
        if cmd[1] == "branch":
            return Mock(returncode=0, stdout="main\n", stderr="")
        return Mock(returncode=1, stdout="", stderr="")

    monkeypatch.setattr(orchestrator.subprocess, "run", Mock(side_effect=fake_git))
    write_ai_company(ws)
    (ws / ".ai-company").rename(ws / ".ai-company-proj-main")
    _mock_healthy(monkeypatch)
    make_pth(ws / ".venv", "__editable__.pkg-0.1.0.pth", f"{ws / 'src'}\n")

    code, out = run_doctor_cli(ws, monkeypatch, capsys)

    assert code == 1
    assert "PYTHONPATH=$PWD/src" in out
    assert ".ai-company-proj-main/config.json" in out


def test_doctor_cli_without_git_ignores_editable_install(
    project_setup, no_git, monkeypatch, capsys
):
    ws, _ = project_setup
    write_ai_company(ws)
    _mock_healthy(monkeypatch)
    make_pth(ws / ".venv", "__editable__.pkg-0.1.0.pth", f"{ws / 'src'}\n")

    code, out = run_doctor_cli(ws, monkeypatch, capsys)

    assert code == 0
    assert "No problems found" in out


def test_edge_cases_unreadable_non_utf8_symlink_and_duplicate_venvs(
    tmp_path, project_setup, monkeypatch
):
    ws, config = project_setup
    # Unreadable .pth (a directory triggers IsADirectoryError / OSError).
    site_packages = ws / ".venv" / "lib" / "python3.15" / "site-packages"
    (site_packages / "unreadable.pth").mkdir(parents=True)
    # Non-UTF-8 bytes in a comment line before a valid editable path.
    make_pth(
        ws / ".venv",
        "__editable__.pkg-0.1.0.pth",
        b"# \xff\xfe\n" + f"{ws / 'src'}\n".encode("utf-8"),
    )
    # Symlinked venv pointing to .venv should be deduplicated by resolve().
    (ws / "venv").symlink_to(ws / ".venv")
    # A separate external venv listing the same .pth should still report once.
    external_venv = tmp_path / "other-env"
    make_pth(external_venv, "__editable__.pkg-0.1.0.pth", f"{ws / 'src'}\n")
    monkeypatch.setenv("VIRTUAL_ENV", str(external_venv))

    findings = doctor.editable_install_findings(config, ws, "CFG")

    assert len(findings) == 1
    assert "__editable__.pkg-0.1.0.pth" in findings[0]
    assert "PYTHONPATH=$PWD/src" in findings[0]


def test_check_returns_editable_findings_on_every_return_path(
    project_setup, monkeypatch
):
    ws, config = project_setup
    make_pth(ws / ".venv", "__editable__.pkg-0.1.0.pth", f"{ws / 'src'}\n")
    monkeypatch.setattr(doctor.shutil, "which", lambda name: f"/usr/bin/{name}")

    # Early return when no Ollama models are pinned.
    no_models = copy.deepcopy(config)
    no_models["ollama_router_enabled"] = False
    no_models["model_tiers"]["ollama"] = []
    no_models["role_model_tiers"] = {}
    no_models["role_models"] = {role: "auto" for role in no_models["role_models"]}
    no_models["role_model_routes"] = {
        role: [["codex", "auto"]] for role in no_models["role_model_routes"]
    }
    findings_no_models = doctor.check(no_models, "CFG", workspace=ws)
    assert len(findings_no_models) == 1
    assert "PYTHONPATH=$PWD/src" in findings_no_models[0]

    # Unreachable Ollama still returns editable finding before the Ollama finding.
    def fail_get(url, **kwargs):
        raise requests.ConnectionError("refused")

    monkeypatch.setattr(doctor.requests, "get", fail_get)
    findings_unreachable = doctor.check(config, "CFG", workspace=ws)
    assert len(findings_unreachable) == 2
    assert "PYTHONPATH=$PWD/src" in findings_unreachable[0]
    assert "Cannot reach Ollama" in findings_unreachable[1]
