"""Edge and error cases for lenient model CLI output decoding and strict prompt encoding (#206)."""

from __future__ import annotations

import io
import json
import subprocess
import sys
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from orchestrator.backends import backends, ollama_client


def _fake_popen(monkeypatch, script: str):
    real_popen = subprocess.Popen
    monkeypatch.setattr(
        backends.subprocess,
        "Popen",
        lambda cmd, **kwargs: real_popen([sys.executable, "-c", script], **kwargs),
    )


@pytest.mark.parametrize(
    ("backend", "model", "script", "expected_fragment"),
    [
        (
            "codex",
            "gpt-6-luna",
            "import sys; sys.stdout.buffer.write(b'ok \\xff done\\n'); "
            "sys.stderr.buffer.write(b'warn \\xfe\\n')",
            "ok \ufffd done",
        ),
        (
            "agy",
            "test-model",
            "import sys; "
            "sys.stdout.buffer.write(b'noise \\xff\\n'); "
            'sys.stdout.buffer.write(b\'{"event":"result","result":'
            '{"status":"SUCCESS","response":"reply \\xff ok"}}\\n\'); '
            "sys.stderr.buffer.write(b'warn \\xfe\\n')",
            "reply \ufffd ok",
        ),
    ],
)
def test_route_loop_keeps_cloud_route_and_skips_local_fallback_on_non_utf8_output(
    initialized_orchestrator, monkeypatch, backend, model, script, expected_fragment
):
    app = initialized_orchestrator
    app.config["ollama_router_enabled"] = False
    app.config["role_model_routes"]["manager"] = [
        [backend, model],
        ["ollama", "fallback:7b"],
    ]
    monkeypatch.setattr(
        ollama_client, "ollama_auto_candidates", lambda *args, **kwargs: ["fallback:7b"]
    )
    fallback = Mock(side_effect=AssertionError("local fallback must not run"))
    monkeypatch.setattr(app, "call_agent_ollama_fallback", fallback)
    _fake_popen(monkeypatch, script)

    reply = app.call_role_model_routes("manager", "Task")

    assert expected_fragment in reply
    assert app.state.get("failed_model_routes", []) == []
    fallback.assert_not_called()


def test_call_agy_nonzero_exit_reports_runtime_error_with_replaced_stderr(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    _fake_popen(
        monkeypatch,
        "import sys; sys.stdout.buffer.write(b'partial \\xfe\\n'); "
        "sys.stderr.buffer.write(b'fatal \\xff error\\n'); sys.exit(2)",
    )

    with pytest.raises(RuntimeError, match="fatal \ufffd error"):
        backends.call_agy(app, "Task", role="manager", model="test-model")

    assert list((app.ai_dir / "agy-policy").iterdir()) == []


def test_call_codex_nonzero_exit_reports_runtime_error_with_replaced_stderr(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    _fake_popen(
        monkeypatch,
        "import sys; sys.stderr.buffer.write(b'fatal \\xfe error\\n'); sys.exit(2)",
    )

    with pytest.raises(RuntimeError, match="fatal \ufffd error"):
        backends.call_codex(app, "Task", role="manager", model="gpt-6-luna")

    assert not (app.ai_dir / "temp_codex_prompt.txt").exists()


def test_agy_stream_detects_result_after_leading_non_utf8_bytes_during_timeout_poll(
    tmp_path,
):
    child = (
        "import sys, time; out = sys.stdout.buffer; err = sys.stderr.buffer; "
        "out.write(b'log \\xff prefix\\n'); "
        "out.write(b'incomplete \\xe4\\xb8\\n'); "
        'out.write(b\'{"event":"result","result":'
        '{"status":"SUCCESS","response":"r"}}\\n\'); '
        "out.flush(); "
        "err.write(b'stderr \\xfe\\n'); err.flush(); "
        "time.sleep(60)"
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
    assert "\ufffd" in result.stdout
    assert "stderr \ufffd" in result.stderr


def test_run_model_cli_timeout_with_partial_non_utf8_output_raises_timeout(tmp_path):
    child = (
        "import sys, time; "
        "sys.stdout.buffer.write(b'partial \\xff\\n'); sys.stdout.buffer.flush(); "
        "sys.stderr.buffer.write(b'err \\xfe\\n'); sys.stderr.buffer.flush(); "
        "time.sleep(60)"
    )
    started = time.monotonic()

    with pytest.raises(subprocess.TimeoutExpired):
        backends.run_model_cli(
            [sys.executable, "-c", child],
            cwd=tmp_path,
            timeout=1.5,
            input="hi",
        )

    assert time.monotonic() - started < 5


def test_call_agy_rejects_unencodable_prompt_before_cli_reads_and_cleans_policy(
    initialized_orchestrator, tmp_path, monkeypatch
):
    app = initialized_orchestrator
    marker = tmp_path / "agy-read-stdin"
    _fake_popen(
        monkeypatch,
        f"import sys; data = sys.stdin.read(); open({str(marker)!r}, 'w').write(data)",
    )

    with pytest.raises(UnicodeEncodeError):
        backends.call_agy(
            app,
            "bad\udc80prompt",
            role="manager",
            model="test-model",
        )

    time.sleep(0.5)
    assert not marker.exists()
    assert list((app.ai_dir / "agy-policy").iterdir()) == []


def test_call_codex_rejects_unencodable_prompt_without_launching_cli(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    popen = Mock(side_effect=AssertionError("Popen must not run on bad prompt"))
    monkeypatch.setattr(backends.subprocess, "Popen", popen)

    with pytest.raises(UnicodeEncodeError):
        backends.call_codex(
            app,
            "bad\udc80prompt",
            role="manager",
            model="gpt-6-luna",
        )

    popen.assert_not_called()


def test_feed_stdin_encodes_strictly_even_when_pipe_errors_is_replace():
    buf = io.BytesIO()
    closed = []
    stdin = SimpleNamespace(
        encoding="ascii",
        errors="replace",
        buffer=buf,
        close=lambda: closed.append(True),
    )
    process = SimpleNamespace(stdin=stdin)
    stopped = []

    with pytest.raises(UnicodeEncodeError):
        backends._feed_stdin(
            process,
            json.dumps({"text": "café"}, ensure_ascii=False),
            lambda: stopped.append(True),
        )

    assert stopped == [True]
    assert buf.getvalue() == b""
    assert closed == []
