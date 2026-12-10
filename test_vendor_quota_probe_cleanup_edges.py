"""Edge cases and caller resilience for best-effort tmux quota-probe cleanup (#121)."""

from __future__ import annotations

import subprocess
from unittest.mock import Mock

import pytest

from orchestrator.core import backends, scoring
from orchestrator.roles.developer import DeveloperAgent

AGY_EXHAUSTED_PANE = "Model AI Credits\n\nRemaining AI Credits: 0\n"
CODEX_AVAILABLE_PANE = "Current week: 15% used\n"


def _session_arg(argv: list[str], flag: str) -> str:
    return argv[argv.index(flag) + 1]


def _install_fake_tmux(monkeypatch, handler):
    calls: list[list[str]] = []

    def fake_run(argv, **kwargs):
        calls.append(list(argv))
        return handler(argv, kwargs)

    monkeypatch.setattr(
        backends.shutil,
        "which",
        lambda name: f"/usr/bin/{name}" if name else None,
    )
    monkeypatch.setattr(backends.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(backends.subprocess, "run", fake_run)
    return calls


@pytest.mark.parametrize(
    ("fail_subcmd", "mid_error", "kill_error", "expected_msg"),
    [
        (
            "capture-pane",
            subprocess.CalledProcessError(1, "tmux"),
            OSError("no server running"),
            "no server running",
        ),
        (
            "send-keys",
            subprocess.TimeoutExpired("tmux", 5),
            subprocess.CalledProcessError(1, "tmux"),
            "returned non-zero exit status 1",
        ),
    ],
    ids=["capture-pane-fails", "send-keys-times-out"],
)
def test_probe_cleans_up_same_session_and_warns_when_mid_probe_and_kill_fail(
    monkeypatch, capsys, fail_subcmd, mid_error, kill_error, expected_msg
):
    def handler(argv, _kwargs):
        subcmd = argv[1]
        if subcmd == fail_subcmd:
            raise mid_error
        if subcmd == "kill-session":
            raise kill_error
        if subcmd == "capture-pane":
            return subprocess.CompletedProcess(argv, 0, stdout="ready\n")
        return subprocess.CompletedProcess(argv, 0, stdout="")

    calls = _install_fake_tmux(monkeypatch, handler)

    assert backends._probe_vendor_quota_pane("codex", "/status") is None

    created = _session_arg(calls[0], "-s")
    assert calls[0][:2] == ["tmux", "new-session"]
    assert calls[-1] == ["tmux", "kill-session", "-t", created]
    output = capsys.readouterr().out
    assert f"Could not kill tmux session {created} after the quota probe:" in output
    assert expected_msg in output


def test_probe_returns_captured_pane_via_real_wait_stable_when_kill_fails(
    monkeypatch, capsys
):
    def handler(argv, _kwargs):
        subcmd = argv[1]
        if subcmd == "capture-pane":
            return subprocess.CompletedProcess(argv, 0, stdout=CODEX_AVAILABLE_PANE)
        if subcmd == "kill-session":
            raise subprocess.TimeoutExpired(argv, 5)
        return subprocess.CompletedProcess(argv, 0, stdout="")

    calls = _install_fake_tmux(monkeypatch, handler)

    pane = backends._probe_vendor_quota_pane("codex", "/status")

    assert pane == CODEX_AVAILABLE_PANE
    created = _session_arg(calls[0], "-s")
    assert calls[-1] == ["tmux", "kill-session", "-t", created]
    output = capsys.readouterr().out
    assert f"Could not kill tmux session {created} after the quota probe:" in output


def test_tmux_kill_session_does_not_swallow_programming_errors(monkeypatch):
    def handler(argv, _kwargs):
        if argv[1] == "kill-session":
            raise TypeError("unexpected bug in caller")
        return subprocess.CompletedProcess(argv, 0, stdout="")

    _install_fake_tmux(monkeypatch, handler)
    monkeypatch.setattr(backends, "_tmux_wait_stable", lambda *a, **k: "pane text")

    with pytest.raises(TypeError, match="unexpected bug in caller"):
        backends._probe_vendor_quota_pane("codex", "/status")


def test_maybe_hire_vendor_survives_kill_session_failures_across_candidates(
    initialized_orchestrator, monkeypatch, capsys
):
    app = initialized_orchestrator
    app.config["vendor_quota_check_enabled"] = True
    app.config["role_model_routes"]["developer_junior"] = [
        ["ollama", "auto"],
        ["agy", "auto:gemini-neon-medium"],
        ["codex", "auto"],
    ]
    app.state["last_developer_role"] = "developer_junior"
    app.state["active_task_id"] = "T-1"
    task = {"id": "T-1", "revisions": app.config["max_revisions"] - 1}
    monkeypatch.setattr(
        scoring,
        "get_vendor_rating",
        lambda config, backend, model: {"agy": 2.0, "codex": 1.0}.get(backend, 0.0),
    )

    session_binary: dict[str, str] = {}

    def handler(argv, _kwargs):
        subcmd = argv[1]
        if subcmd == "new-session":
            session_binary[_session_arg(argv, "-s")] = argv[-1]
            return subprocess.CompletedProcess(argv, 0, stdout="")
        if subcmd == "capture-pane":
            binary = session_binary[_session_arg(argv, "-t")]
            pane = (
                AGY_EXHAUSTED_PANE if binary.endswith("/agy") else CODEX_AVAILABLE_PANE
            )
            return subprocess.CompletedProcess(argv, 0, stdout=pane)
        if subcmd == "kill-session":
            binary = session_binary[_session_arg(argv, "-t")]
            if binary.endswith("/agy"):
                raise subprocess.TimeoutExpired(argv, 5)
            raise OSError("tmux server died")
        return subprocess.CompletedProcess(argv, 0, stdout="")

    calls = _install_fake_tmux(monkeypatch, handler)

    hired = app.maybe_hire_vendor(task)

    assert hired == "codex"
    assert app.state["task_backend_overrides"]["T-1"] == "codex"
    assert app.state["quota_exhausted_backends"]["agy"] > 0
    kill_targets = [
        _session_arg(argv, "-t") for argv in calls if argv[1] == "kill-session"
    ]
    assert set(kill_targets) == set(session_binary)
    assert len(kill_targets) == 2
    output = capsys.readouterr().out
    for session in kill_targets:
        assert f"Could not kill tmux session {session} after the quota probe:" in output


def test_developer_retry_task_or_pause_survives_kill_session_timeout(
    initialized_orchestrator, monkeypatch, capsys
):
    app = initialized_orchestrator
    app.config["vendor_quota_check_enabled"] = True
    app.config["backends"]["developer_middle"] = "ollama"
    app.config["role_model_routes"]["developer_middle"] = [
        ["ollama", "auto"],
        ["codex", "auto"],
    ]
    max_revisions = app.config["max_revisions"]
    task = {
        "id": "T-1",
        "description": "Fix app.py",
        "revisions": max_revisions - 1,
    }
    app.state.update(
        state="IMPLEMENTING",
        last_developer_role="developer_junior",
        active_task_id="T-1",
        tasks=[task],
    )
    monkeypatch.setattr("orchestrator.roles.developer.brain.remember", Mock())

    def handler(argv, _kwargs):
        subcmd = argv[1]
        if subcmd == "capture-pane":
            return subprocess.CompletedProcess(argv, 0, stdout=CODEX_AVAILABLE_PANE)
        if subcmd == "kill-session":
            raise subprocess.TimeoutExpired(argv, 5)
        return subprocess.CompletedProcess(argv, 0, stdout="")

    calls = _install_fake_tmux(monkeypatch, handler)

    DeveloperAgent(app).retry_task_or_pause(task, "RuntimeError: test failed")

    assert task["revisions"] == max_revisions
    assert task["last_error"] == "RuntimeError: test failed"
    assert app.state["state"] == "IMPLEMENTING"
    assert app.state["last_developer_error"] == "RuntimeError: test failed"
    assert app.state["task_backend_overrides"]["T-1"] == "codex"
    created = _session_arg(calls[0], "-s")
    assert calls[-1] == ["tmux", "kill-session", "-t", created]
    output = capsys.readouterr().out
    assert f"Could not kill tmux session {created} after the quota probe:" in output
