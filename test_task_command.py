"""`task`: one routed, text-only model call that leaves workflow state alone (#222)."""

from __future__ import annotations

import hashlib
import json
import sys
from unittest.mock import Mock

import pytest

from conftest import write_ai_company
from orchestrator.core.backends import InputContextExceeded
from orchestrator.core.cloud_routing import ModelDiscoveryError
from orchestrator.core.local_resources import LocalResourceBusy
from orchestrator.core.state import ModelCallCancelled
from orchestrator.main import main

BACKENDS = "orchestrator.core.backends."
OLLAMA = [["ollama", "auto"]]
CODEX_THEN_OLLAMA = [["codex", "auto"], ["ollama", "auto"]]


def _forbidden(name):
    return Mock(side_effect=AssertionError(f"Unexpected {name} call"))


def _setup(tmp_path, monkeypatch, no_git, routes=None, role="assistant", **backends):
    """An initialized project, mocked backends, and the paths `task` needs."""
    monkeypatch.chdir(tmp_path)
    overrides = {"ollama_router_enabled": True}
    if routes is not None:
        overrides["role_model_routes"] = {role: routes}
    write_ai_company(tmp_path, config_overrides=overrides)
    mocks = {
        "call_codex": backends.get("codex", _forbidden("codex")),
        "call_agy": backends.get("agy", _forbidden("agy")),
        "call_ollama": backends.get("ollama", _forbidden("ollama")),
        "ollama_auto_candidates": backends.get(
            "candidates", Mock(return_value=["gemma4:e2b"])
        ),
        "route_ollama_model_with_router": Mock(return_value=None),
        "backend_available": Mock(return_value=True),
    }
    for name, mock in mocks.items():
        monkeypatch.setattr(BACKENDS + name, mock)
    prompt = tmp_path / "prompt.txt"
    prompt.write_text("Say hi.", encoding="utf-8")
    workspace = tmp_path / "ws"
    workspace.mkdir()
    return mocks, prompt, workspace


def _run(monkeypatch, capsys, role, prompt, workspace, *extra):
    argv = ["orchestrator.py", "task", "--role", role]
    argv += ["--prompt-file", str(prompt), "--workspace", str(workspace), *extra]
    monkeypatch.setattr(sys, "argv", argv)
    code = main()
    captured = capsys.readouterr()
    return (code or 0), captured.out, captured.err


def _json(out):
    lines = out.splitlines()
    assert len(lines) == 1, out
    return json.loads(lines[0])


def _digests(root):
    return {
        str(path.relative_to(root)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def test_task_prints_one_json_line_with_the_route_that_answered(
    tmp_path, monkeypatch, capsys, no_git
):
    mocks, prompt, ws = _setup(
        tmp_path,
        monkeypatch,
        no_git,
        CODEX_THEN_OLLAMA,
        codex=Mock(side_effect=RuntimeError("codex down")),
        ollama=Mock(return_value="reply"),
    )

    code, out, err = _run(monkeypatch, capsys, "assistant", prompt, ws, "--json")

    assert code == 0
    assert _json(out) == {
        "status": "ok",
        "backend": "ollama",
        "model": "gemma4:e2b",
        "result": "reply",
        "files_changed": [],
        "reason": None,
    }
    assert "codex/auto failed" in err


def test_task_plain_mode_prints_only_the_reply(tmp_path, monkeypatch, capsys, no_git):
    _, prompt, ws = _setup(
        tmp_path, monkeypatch, no_git, OLLAMA, ollama=Mock(return_value="reply")
    )

    code, out, _ = _run(monkeypatch, capsys, "assistant", prompt, ws)

    assert (code, out) == (0, "reply\n")


def test_task_without_routes_calls_no_backend_and_exits_3(
    tmp_path, monkeypatch, capsys, no_git
):
    mocks, prompt, ws = _setup(tmp_path, monkeypatch, no_git, [])

    code, out, _ = _run(monkeypatch, capsys, "assistant", prompt, ws, "--json")

    result = _json(out)
    assert code == 3
    assert result["status"] == "failed"
    assert result["backend"] is None and result["model"] is None
    assert "assistant" in result["reason"] and "route" in result["reason"]
    for name in ("call_codex", "call_agy", "call_ollama"):
        mocks[name].assert_not_called()


@pytest.mark.parametrize(
    "ollama_error, candidates",
    [
        (None, []),
        (InputContextExceeded("too big"), ["gemma4:e2b"]),
        (LocalResourceBusy("busy"), ["gemma4:e2b"]),
        (ModelDiscoveryError("ollama", "unavailable", "x"), ["gemma4:e2b"]),
    ],
)
def test_task_exits_3_when_no_model_ran(
    tmp_path, monkeypatch, capsys, no_git, ollama_error, candidates
):
    ollama = Mock(side_effect=ollama_error or AssertionError("Unexpected ollama call"))
    _, prompt, ws = _setup(
        tmp_path,
        monkeypatch,
        no_git,
        OLLAMA,
        ollama=ollama,
        candidates=Mock(return_value=candidates),
    )

    code, out, _ = _run(monkeypatch, capsys, "assistant", prompt, ws, "--json")

    result = _json(out)
    assert code == 3
    assert result["status"] == "failed"
    assert result["reason"]


def test_task_exits_1_when_a_model_ran_and_failed(
    tmp_path, monkeypatch, capsys, no_git
):
    _, prompt, ws = _setup(
        tmp_path,
        monkeypatch,
        no_git,
        OLLAMA,
        ollama=Mock(side_effect=RuntimeError("boom")),
    )
    code, out, _ = _run(monkeypatch, capsys, "assistant", prompt, ws, "--json")
    assert code == 1
    assert "boom" in _json(out)["reason"]


def test_task_exits_1_when_codex_ran_before_a_local_refusal(
    tmp_path, monkeypatch, capsys, no_git
):
    _, prompt, ws = _setup(
        tmp_path,
        monkeypatch,
        no_git,
        CODEX_THEN_OLLAMA,
        codex=Mock(side_effect=RuntimeError("codex crashed")),
        ollama=Mock(side_effect=InputContextExceeded("too big")),
    )
    code, out, _ = _run(monkeypatch, capsys, "assistant", prompt, ws, "--json")
    assert code == 1
    assert _json(out)["status"] == "failed"


def _quota_then_ollama():
    return {
        "codex": Mock(side_effect=RuntimeError("quota exceeded")),
        "ollama": Mock(return_value="reply"),
    }


@pytest.mark.parametrize(
    "routes, backends",
    [
        (OLLAMA, {"ollama": Mock(return_value="reply")}),
        (CODEX_THEN_OLLAMA, _quota_then_ollama()),
        (OLLAMA, {"ollama": Mock(side_effect=RuntimeError("boom"))}),
    ],
    ids=["success", "codex-quota", "route-failure"],
)
def test_task_leaves_every_project_and_workspace_file_untouched(
    tmp_path, monkeypatch, capsys, no_git, routes, backends
):
    _, prompt, ws = _setup(tmp_path, monkeypatch, no_git, routes, **backends)
    (ws / "keep.txt").write_text("x", encoding="utf-8")
    before = _digests(tmp_path)

    _run(monkeypatch, capsys, "assistant", prompt, ws, "--json")

    assert _digests(tmp_path) == before
    state = json.loads((tmp_path / ".ai-company" / "state.json").read_text("utf-8"))
    assert "failed_model_routes" not in state
    assert "quota_exhausted_backends" not in state


def test_task_runs_cloud_clis_in_the_given_workspace(
    tmp_path, monkeypatch, capsys, no_git
):
    seen = []
    codex = Mock(
        side_effect=lambda orch, *a, **k: seen.append(orch.agent_workspace()) or "ok"
    )
    _, prompt, ws = _setup(
        tmp_path, monkeypatch, no_git, [["codex", "auto"]], codex=codex
    )
    (tmp_path / ".ai-company" / "worktree").mkdir()

    code, _, _ = _run(monkeypatch, capsys, "assistant", prompt, ws, "--json")

    assert code == 0
    assert seen == [ws.resolve()]


@pytest.mark.parametrize(
    "role", ["developer_junior", "developer_senior", "architect", "reviewer"]
)
def test_task_rejects_developer_and_review_roles(
    tmp_path, monkeypatch, capsys, no_git, role
):
    mocks, prompt, ws = _setup(tmp_path, monkeypatch, no_git, OLLAMA, role=role)

    code, out, _ = _run(monkeypatch, capsys, role, prompt, ws, "--json")

    result = _json(out)
    assert code == 1 and result["status"] == "failed"
    assert "continue" not in result["reason"]
    assert "set-backend" not in result["reason"]
    for name in ("call_codex", "call_agy", "call_ollama"):
        mocks[name].assert_not_called()


def _no_config(tmp_path, prompt, ws):
    (tmp_path / ".ai-company" / "config.json").unlink()
    return "assistant", prompt, ws


def _missing_prompt(tmp_path, prompt, ws):
    return "assistant", tmp_path / "missing.txt", ws


def _blank_prompt(tmp_path, prompt, ws):
    prompt.write_text("  \n\t", encoding="utf-8")
    return "assistant", prompt, ws


def _workspace_is_a_file(tmp_path, prompt, ws):
    return "assistant", prompt, prompt


def _unknown_role(tmp_path, prompt, ws):
    return "nosuchrole", prompt, ws


@pytest.mark.parametrize(
    "arrange",
    [_no_config, _missing_prompt, _blank_prompt, _workspace_is_a_file, _unknown_role],
)
def test_task_input_errors_exit_1(tmp_path, monkeypatch, capsys, no_git, arrange):
    mocks, prompt, ws = _setup(tmp_path, monkeypatch, no_git, OLLAMA)
    role, prompt, ws = arrange(tmp_path, prompt, ws)

    code, out, _ = _run(monkeypatch, capsys, role, prompt, ws, "--json")

    assert code == 1
    assert _json(out)["status"] == "failed"
    mocks["call_ollama"].assert_not_called()


def test_task_reports_a_cancelled_model_call(tmp_path, monkeypatch, capsys, no_git):
    _, prompt, ws = _setup(
        tmp_path,
        monkeypatch,
        no_git,
        OLLAMA,
        ollama=Mock(side_effect=ModelCallCancelled("x")),
    )

    code, out, _ = _run(monkeypatch, capsys, "assistant", prompt, ws, "--json")

    assert code == 1
    assert _json(out)["status"] == "failed"
