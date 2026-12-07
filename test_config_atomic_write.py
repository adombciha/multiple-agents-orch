"""config.json writes must be atomic: a failed write keeps the old file (#65)."""

import json
import os
import sys
from pathlib import Path

import pytest

from orchestrator import AgentOrchestrator
from orchestrator import main as orchestrator_main


def _fail_replace_onto(monkeypatch, target: Path):
    real_replace = os.replace

    def replace(src, dst, *args, **kwargs):
        if Path(dst) == target:
            raise OSError(28, "No space left on device")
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
