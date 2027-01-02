"""A failing `tmux kill-session` must not fail the best-effort quota probe (#121)."""

from __future__ import annotations

import subprocess

import pytest

from orchestrator.backends import backends, vendor_quota

AGY_EXHAUSTED_PANE = "Model AI Credits\n\nRemaining AI Credits: 0\n"


@pytest.fixture
def fake_tmux(monkeypatch):
    """Offline tmux: records every argv and raises whatever `errors` maps it to."""
    calls: list[list[str]] = []
    errors: dict[str, Exception] = {}

    def run(argv, **kwargs):
        calls.append(argv)
        if argv[1] in errors:
            raise errors[argv[1]]
        return subprocess.CompletedProcess(argv, 0, stdout="")

    monkeypatch.setattr(vendor_quota.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(backends.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(backends.subprocess, "run", run)
    return calls, errors


def test_probe_returns_pane_when_kill_session_times_out(fake_tmux, monkeypatch, capsys):
    calls, errors = fake_tmux
    errors["kill-session"] = subprocess.TimeoutExpired("tmux", 5)
    monkeypatch.setattr(vendor_quota, "_tmux_wait_stable", lambda *a, **k: "pane text")

    assert vendor_quota._probe_vendor_quota_pane("codex", "/status") == "pane text"

    assert calls[-1][1] == "kill-session"
    output = "".join(capsys.readouterr())
    assert "Could not kill tmux session quota_check_" in output


def test_probe_returns_none_when_new_session_and_kill_session_both_fail(fake_tmux):
    calls, errors = fake_tmux
    errors["new-session"] = subprocess.CalledProcessError(1, "tmux")
    errors["kill-session"] = OSError("tmux gone")

    assert vendor_quota._probe_vendor_quota_pane("codex", "/status") is None
    assert calls[-1][1] == "kill-session"


@pytest.mark.parametrize(
    "backend, pane, expected",
    [("codex", "unrecognized screen", None), ("agy", AGY_EXHAUSTED_PANE, False)],
)
def test_check_vendor_quota_survives_cleanup_failure(
    initialized_orchestrator, fake_tmux, monkeypatch, backend, pane, expected
):
    calls, errors = fake_tmux
    errors["kill-session"] = subprocess.TimeoutExpired("tmux", 5)
    monkeypatch.setattr(vendor_quota, "_tmux_wait_stable", lambda *a, **k: pane)
    initialized_orchestrator.config["vendor_quota_check_enabled"] = True

    assert (
        vendor_quota.check_vendor_quota(initialized_orchestrator, backend) is expected
    )
    assert calls[-1][1] == "kill-session"
