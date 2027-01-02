"""config.json writes must be atomic: a failed write keeps the old file (#65)."""

import json
import os
import sys
from pathlib import Path

import pytest

from orchestrator import DEFAULT_CONFIG, AgentOrchestrator
from orchestrator.cli import main as orchestrator_main


def _fail_replace_onto(monkeypatch, target: Path, exc_factory=None):
    real_replace = os.replace

    def replace(src, dst, *args, **kwargs):
        if Path(dst) == target:
            if exc_factory is not None:
                raise exc_factory(src, dst)
            raise OSError(28, "No space left on device", str(src), None, str(dst))
        return real_replace(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "replace", replace)


@pytest.mark.parametrize(
    "argv",
    [
        ["set-backend", "reviewer", "agy"],
        ["set-ollama-url", "http://example:1"],
        ["weights", "set", "rd", "senior", "1.2"],
    ],
)
def test_config_commands_keep_config_intact_when_write_fails(
    initialized_orchestrator, monkeypatch, capsys, argv
):
    app = initialized_orchestrator
    monkeypatch.chdir(app.workspace)
    # Create the run lock file up front so it does not count as a leftover.
    with app.execution_lock():
        pass
    before = app.config_path.read_bytes()
    names = sorted(p.name for p in app.config_path.parent.iterdir())
    _fail_replace_onto(monkeypatch, app.config_path)
    monkeypatch.setattr(sys, "argv", ["orchestrator.py", *argv])

    assert orchestrator_main.main() == 1

    assert app.config_path.read_bytes() == before
    assert json.loads(before)
    assert sorted(p.name for p in app.config_path.parent.iterdir()) == names
    captured = capsys.readouterr()
    output = captured.out + captured.err
    assert "config.json" in output
    assert "Traceback" not in output


def test_config_commands_write_indented_json(initialized_orchestrator, monkeypatch):
    app = initialized_orchestrator
    monkeypatch.chdir(app.workspace)
    monkeypatch.setattr(
        sys, "argv", ["orchestrator.py", "set-backend", "reviewer", "agy"]
    )

    orchestrator_main.main()

    text = app.config_path.read_text(encoding="utf-8")
    assert text == json.dumps(json.loads(text), indent=2)
    assert json.loads(text)["backends"]["reviewer"] == "agy"


def test_init_project_writes_config_atomically(tmp_path, no_git, monkeypatch):
    app = AgentOrchestrator(tmp_path)
    _fail_replace_onto(monkeypatch, app.config_path)

    with pytest.raises((OSError, RuntimeError)):
        app.init_project()

    assert not app.config_path.exists()


@pytest.mark.parametrize(
    "argv",
    [
        ["set-backend", "reviewer", "agy"],
        ["set-ollama-url", "http://example:1"],
        ["weights", "set", "rd", "senior", "1.2"],
    ],
)
def test_config_commands_keep_config_intact_when_fsync_fails(
    initialized_orchestrator, monkeypatch, capsys, argv
):
    app = initialized_orchestrator
    monkeypatch.chdir(app.workspace)
    with app.execution_lock():
        pass
    before = app.config_path.read_bytes()
    names = sorted(p.name for p in app.config_path.parent.iterdir())
    real_replace = os.replace
    replaced_config = []

    def spy_replace(src, dst, *args, **kwargs):
        if Path(dst) == app.config_path:
            replaced_config.append(Path(dst))
        return real_replace(src, dst, *args, **kwargs)

    def failing_fsync(fd):
        raise OSError(5, "Input/output error")

    monkeypatch.setattr(os, "replace", spy_replace)
    monkeypatch.setattr(os, "fsync", failing_fsync)
    monkeypatch.setattr(sys, "argv", ["orchestrator.py", *argv])

    assert orchestrator_main.main() == 1

    assert replaced_config == []
    assert app.config_path.read_bytes() == before
    assert sorted(p.name for p in app.config_path.parent.iterdir()) == names
    captured = capsys.readouterr()
    output = captured.out + captured.err
    assert "config.json" in output
    assert "Traceback" not in output


def test_set_backend_write_filenotfound_not_misreported_as_uninitialized(
    initialized_orchestrator, monkeypatch, capsys
):
    app = initialized_orchestrator
    monkeypatch.chdir(app.workspace)
    before = app.config_path.read_bytes()
    _fail_replace_onto(
        monkeypatch,
        app.config_path,
        lambda _src, dst: FileNotFoundError(2, "No such file or directory", str(dst)),
    )
    monkeypatch.setattr(
        sys, "argv", ["orchestrator.py", "set-backend", "reviewer", "agy"]
    )

    assert orchestrator_main.main() == 1

    assert app.config_path.read_bytes() == before
    captured = capsys.readouterr()
    output = captured.out + captured.err
    assert "Project not initialized" not in output
    assert "config.json" in output
    assert "Traceback" not in output


def test_set_backend_multi_role_keeps_all_roles_intact_on_failure(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    monkeypatch.chdir(app.workspace)
    before = app.config_path.read_bytes()
    _fail_replace_onto(monkeypatch, app.config_path)
    monkeypatch.setattr(
        sys, "argv", ["orchestrator.py", "set-backend", "developer", "agy"]
    )

    assert orchestrator_main.main() == 1
    assert app.config_path.read_bytes() == before


def test_config_commands_preserve_keys_and_indented_json(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    monkeypatch.chdir(app.workspace)

    monkeypatch.setattr(
        sys, "argv", ["orchestrator.py", "set-backend", "developer", "agy"]
    )
    assert (orchestrator_main.main() or 0) == 0

    monkeypatch.setattr(
        sys, "argv", ["orchestrator.py", "set-ollama-url", "http://example:1/"]
    )
    assert (orchestrator_main.main() or 0) == 0

    monkeypatch.setattr(
        sys, "argv", ["orchestrator.py", "weights", "set", "rd", "senior", "1.2"]
    )
    assert (orchestrator_main.main() or 0) == 0

    text = app.config_path.read_text(encoding="utf-8")
    parsed = json.loads(text)
    assert text == json.dumps(parsed, indent=2)
    assert parsed["backends"]["developer_senior"] == "agy"
    assert parsed["backends"]["developer_middle"] == "agy"
    assert parsed["backends"]["developer_junior"] == "agy"
    assert parsed["ollama_url"] == "http://example:1"
    assert parsed["worker_weights"]["rd"]["senior"] == 1.2


def test_init_project_fsync_failure_and_existing_config_preservation(
    tmp_path, no_git, monkeypatch
):
    app = AgentOrchestrator(tmp_path)

    def failing_fsync(fd):
        raise OSError(5, "Input/output error")

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", failing_fsync)
        with pytest.raises(OSError):
            app.init_project()

    assert not app.config_path.exists()
    assert not list(app.ai_dir.glob("tmp*"))

    app.init_project()
    text = app.config_path.read_text(encoding="utf-8")
    assert text == json.dumps(DEFAULT_CONFIG, indent=2)
    assert not list(app.ai_dir.glob("tmp*"))

    custom = b'{"custom": true}\n'
    app.config_path.write_bytes(custom)
    _fail_replace_onto(monkeypatch, app.config_path)
    app.init_project()
    assert app.config_path.read_bytes() == custom


@pytest.mark.parametrize(
    "argv",
    [
        ["init"],
        ["start", "Build a feature"],
        ["set-ollama-url", "http://example:1"],
    ],
)
def test_cli_init_start_and_uninitialized_set_ollama_url_exit_1_when_config_write_fails(
    tmp_path, no_git, monkeypatch, capsys, argv
):
    monkeypatch.chdir(tmp_path)
    config_path = tmp_path / ".ai-company" / "config.json"
    _fail_replace_onto(monkeypatch, config_path)
    monkeypatch.setattr(sys, "argv", ["orchestrator.py", *argv])

    assert orchestrator_main.main() == 1

    assert not config_path.exists()
    assert not list((tmp_path / ".ai-company").glob("tmp*"))
    captured = capsys.readouterr()
    output = captured.out + captured.err
    assert "No space left on device" in output
    assert "Traceback" not in output
