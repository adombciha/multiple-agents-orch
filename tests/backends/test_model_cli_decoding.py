"""A non-UTF-8 byte in model CLI output must not fail the route (issue #206)."""

import subprocess
import sys
import time

from orchestrator.backends import backends

BAD = [
    sys.executable,
    "-c",
    "import sys; sys.stdout.buffer.write(b'ok \\xff done\\n'); "
    "sys.stderr.buffer.write(b'warn \\xfe\\n')",
]


def test_run_model_cli_replaces_non_utf8_output_bytes(tmp_path):
    result = backends.run_model_cli(BAD, cwd=tmp_path, timeout=8, input="hi")

    assert result.returncode == 0
    assert "ok � done" in result.stdout
    assert "warn �" in result.stderr


def test_agy_stream_replaces_non_utf8_bytes_after_exit_grace(tmp_path):
    child = (
        "import sys, time; out = sys.stdout.buffer; "
        'out.write(b\'{"event":"result","result":'
        '{"status":"SUCCESS","response":"r"}}\\n\'); '
        "out.flush(); out.write(b'\\xff\\n'); out.flush(); time.sleep(60)"
    )
    started = time.monotonic()

    result = backends.run_agy_stream(
        [sys.executable, "-c", child],
        cwd=tmp_path,
        timeout=8,
        input="hi",
        exit_grace=0.5,
    )

    assert time.monotonic() - started < 5
    assert result.returncode == 0
    assert '"response":"r"' in result.stdout
    assert "�" in result.stdout


def test_call_codex_returns_reply_with_non_utf8_bytes(
    initialized_orchestrator, monkeypatch
):
    real = subprocess.Popen
    monkeypatch.setattr(
        backends.subprocess, "Popen", lambda cmd, **kwargs: real(BAD, **kwargs)
    )

    reply = backends.call_codex(
        initialized_orchestrator, "Task", role="manager", model="gpt-6-luna"
    )

    assert "ok � done" in reply
