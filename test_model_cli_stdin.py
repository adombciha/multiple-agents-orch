import sys
import time

import pytest

from orchestrator.core import backends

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
