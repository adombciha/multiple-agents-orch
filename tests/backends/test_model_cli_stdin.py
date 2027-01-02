import hashlib
import subprocess
import sys
import threading
import time

import pytest

from orchestrator.backends import backends
from orchestrator.core.errors import ModelCallCancelled

PROMPT = "x" * 300_000
SLOW_READER = "import sys,time; time.sleep(1.5); print(len(sys.stdin.read()))"
SLOW_AGY = (
    "import sys,time,json; time.sleep(1.5); n=len(sys.stdin.read());"
    "print(json.dumps({'event':'result','result':{'status':'SUCCESS','response':str(n)}}))"
)
SLOW_EXIT = "import sys,time; time.sleep(1.5); sys.stderr.write('boom'); sys.exit(3)"


def run(runner, code, tmp_path, **kwargs):
    started = time.monotonic()
    result = runner([sys.executable, "-c", code], cwd=tmp_path, timeout=8, **kwargs)
    return result, time.monotonic() - started


def test_large_prompt_reaches_a_cli_that_reads_stdin_late(tmp_path):
    result, elapsed = run(backends.run_model_cli, SLOW_READER, tmp_path, input=PROMPT)

    assert elapsed < 6
    assert result.returncode == 0
    assert result.stdout.strip() == "300000"


def test_large_prompt_reaches_a_slow_agy_stream(tmp_path):
    result, elapsed = run(backends.run_agy_stream, SLOW_AGY, tmp_path, input=PROMPT)

    assert elapsed < 6
    assert result.returncode == 0
    assert '"response": "300000"' in result.stdout


def test_cli_that_exits_without_reading_reports_its_exit_code_and_stderr(tmp_path):
    result, elapsed = run(backends.run_model_cli, SLOW_EXIT, tmp_path, input=PROMPT)

    assert elapsed < 6
    assert result.returncode == 3
    assert "boom" in result.stderr


@pytest.mark.parametrize("prompt", [None, ""])
def test_empty_input_still_closes_stdin(tmp_path, prompt):
    result, _ = run(
        backends.run_model_cli,
        "import sys; print(repr(sys.stdin.read()))",
        tmp_path,
        input=prompt,
    )

    assert result.returncode == 0
    assert result.stdout.strip() == "''"


def test_large_utf8_prompt_preserves_exact_bytes_and_newlines(tmp_path):
    prompt = "START\r\n" + ("繁體中文測試🚀\nline\r\n" * 12_000) + "END"
    expected = prompt.encode("utf-8")
    code = (
        "import hashlib,sys,time; time.sleep(1.2); "
        "data=sys.stdin.buffer.read(); "
        "print(len(data), hashlib.sha256(data).hexdigest())"
    )
    result, elapsed = run(backends.run_model_cli, code, tmp_path, input=prompt)

    assert elapsed < 6
    assert result.returncode == 0
    assert result.stdout.strip() == (
        f"{len(expected)} {hashlib.sha256(expected).hexdigest()}"
    )


def test_stdin_file_handle_is_read_without_interference(tmp_path):
    content = "from file\n" * 10_000
    expected = content.encode("utf-8")
    prompt_file = tmp_path / "prompt.txt"
    prompt_file.write_text(content, encoding="utf-8")
    code = (
        "import hashlib,sys; data=sys.stdin.buffer.read(); "
        "print(len(data), hashlib.sha256(data).hexdigest())"
    )
    with prompt_file.open("r", encoding="utf-8") as handle:
        result, _ = run(backends.run_model_cli, code, tmp_path, stdin=handle)

    assert result.returncode == 0
    assert result.stdout.strip() == (
        f"{len(expected)} {hashlib.sha256(expected).hexdigest()}"
    )


def test_timeout_while_writer_blocked_on_full_pipe_raises_and_cleans_up(tmp_path):
    started = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        backends.run_model_cli(
            [sys.executable, "-c", "import time; time.sleep(60)"],
            cwd=tmp_path,
            input=PROMPT,
            timeout=1.5,
        )

    assert time.monotonic() - started < 5


def test_cancellation_while_writer_blocked_on_full_pipe_stops_promptly(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    ready = threading.Event()
    original_check = app.check_model_cancellation

    def observe():
        if getattr(app, "_active_model_call", False):
            ready.set()
        original_check()

    monkeypatch.setattr(app, "check_model_cancellation", observe)

    def trigger_cancel():
        if ready.wait(5):
            app.request_pause(cancel_model=True)

    canceller = threading.Thread(target=trigger_cancel, daemon=True)
    canceller.start()
    started = time.monotonic()
    with pytest.raises(ModelCallCancelled):
        backends.run_model_cli(
            [sys.executable, "-c", "import time; time.sleep(60)"],
            cwd=app.workspace,
            input=PROMPT,
            timeout=10,
            orchestrator=app,
        )
    elapsed = time.monotonic() - started
    canceller.join(2)

    assert elapsed < 5
    assert not app._active_model_call


def test_stream_result_early_exit_works_when_cli_never_reads_large_stdin(tmp_path):
    code = (
        "import json,time; "
        "print(json.dumps({'event':'result','result':{'status':'SUCCESS','response':'early'}}), flush=True); "
        "time.sleep(60)"
    )
    result, elapsed = run(
        backends.run_agy_stream, code, tmp_path, input=PROMPT, exit_grace=0.5
    )

    assert elapsed < 5
    assert result.returncode == 0
    assert '"response": "early"' in result.stdout


def test_unencodable_prompt_raises_and_never_runs_the_cli_on_a_partial_prompt(tmp_path):
    marker = tmp_path / "cli-read-stdin"
    reader = (
        f"import sys; data = sys.stdin.read(); open({str(marker)!r}, 'w').write(data)"
    )

    with pytest.raises(UnicodeEncodeError):
        backends.run_model_cli(
            [sys.executable, "-c", reader],
            cwd=tmp_path,
            timeout=8,
            input="abc\udc80def",
        )

    time.sleep(0.5)  # a CLI left running would see EOF and write the marker by now
    assert not marker.exists()
