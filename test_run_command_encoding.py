import json
import shlex
import subprocess
import sys
import threading
from unittest.mock import Mock

import pytest

from orchestrator import AgentOrchestrator
from orchestrator.core import state as state_module
from orchestrator.roles.reviewer import ReviewerAgent

BAD_BYTES_CMD = [
    sys.executable,
    "-c",
    "import sys; sys.stdout.buffer.write(b'caf\\xe9 ok\\n')",
]


def test_run_command_keeps_output_with_non_utf8_bytes(tmp_path):
    app = AgentOrchestrator(tmp_path)

    code, output = app.run_command(BAD_BYTES_CMD, cwd=tmp_path)

    assert code == 0
    assert "caf� ok" in output


def test_run_command_with_progress_keeps_output_with_non_utf8_bytes(tmp_path):
    app = AgentOrchestrator(tmp_path)

    code, output = app.run_command(
        BAD_BYTES_CMD, cwd=tmp_path, progress_path=tmp_path / "progress.txt"
    )

    assert code == 0
    assert "caf� ok" in output


def test_git_diff_of_non_utf8_file_is_readable_for_review(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args):
        subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)

    git("init", "-q", "-b", "master")
    git("config", "user.email", "t@example.com")
    git("config", "user.name", "t")
    (repo / "legacy.txt").write_bytes("café\n".encode("latin-1"))
    git("add", "legacy.txt")
    git("commit", "-q", "-m", "init")
    (repo / "legacy.txt").write_bytes("café au lait\n".encode("latin-1"))
    app = AgentOrchestrator(repo)

    output = app._checked_git_output(["diff", "HEAD"], repo)

    assert "+caf� au lait" in output


def _git(repo, *args):
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


def _init_git_project_with_worktree(tmp_path, monkeypatch, initial_files):
    _git(tmp_path, "init", "-q", "-b", "master")
    _git(tmp_path, "config", "user.email", "offline@example.com")
    _git(tmp_path, "config", "user.name", "Offline Test")
    (tmp_path / ".gitignore").write_text(
        ".ai-company*\nbrain.db*\n__pycache__/\n", encoding="utf-8"
    )
    for relative, content in initial_files.items():
        target = tmp_path / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-q", "-m", "shared baseline")

    app = AgentOrchestrator(tmp_path)
    app.init_project()
    worktree = app.ai_dir / "worktree"
    _git(tmp_path, "worktree", "add", "-q", "-b", "ai-feature-branch", str(worktree))
    monkeypatch.setattr(
        "requests.sessions.Session.request",
        Mock(side_effect=AssertionError("Unexpected network call")),
    )
    return app, worktree


def test_run_command_preserves_exit_code_stderr_and_capture_false_with_non_utf8(
    tmp_path,
):
    app = AgentOrchestrator(tmp_path)
    cmd = [
        sys.executable,
        "-c",
        (
            "import sys; "
            "sys.stdout.buffer.write(b'out:\\xa4\\xa4\\n'); "
            "sys.stderr.buffer.write(b'err:\\xe9!\\n'); "
            "sys.exit(3)"
        ),
    ]

    code, output = app.run_command(cmd, cwd=tmp_path)

    assert code == 3
    assert output == "stdout:\nout:\ufffd\ufffd\n\nstderr:\nerr:\ufffd!\n"

    no_capture_code, no_capture_output = app.run_command(
        [sys.executable, "-c", "import sys; sys.exit(4)"],
        cwd=tmp_path,
        capture=False,
    )
    assert (no_capture_code, no_capture_output) == (4, "")


def test_run_command_with_progress_streams_non_utf8_stdout_and_stderr(
    tmp_path, monkeypatch
):
    app = AgentOrchestrator(tmp_path)
    live = tmp_path / "live.txt"
    release = tmp_path / "release"
    notice = threading.Event()
    result = []
    monkeypatch.setattr(state_module, "log_info", lambda _message: notice.set())
    script = (
        "import pathlib, sys, time; "
        "sys.stdout.buffer.write(b'live:\\xa4\\xa4\\n'); sys.stdout.buffer.flush(); "
        "sys.stderr.buffer.write(b'warn:\\xe9\\n'); sys.stderr.buffer.flush(); "
        f"release = pathlib.Path({str(release)!r}); "
        "exec('while not release.exists(): time.sleep(0.02)'); "
        "sys.stdout.buffer.write(b'done:\\xff\\n'); sys.stdout.buffer.flush(); "
        "sys.exit(2)"
    )
    worker = threading.Thread(
        target=lambda: result.append(
            app.run_command(
                [sys.executable, "-u", "-c", script],
                cwd=tmp_path,
                timeout=8,
                progress_path=live,
            )
        )
    )
    worker.start()
    try:
        assert notice.wait(5)
        assert worker.is_alive()
        live_text = live.read_text(encoding="utf-8")
        assert "live:\ufffd\ufffd" in live_text
        assert "warn:\ufffd" in live_text
        assert app._test_progress is not None
        assert "warn:\ufffd" in app._test_progress["output_tail"]
    finally:
        release.touch()
        worker.join(10)

    assert not worker.is_alive()
    code, output = result[0]
    assert code == 2
    assert output == "stdout:\nlive:\ufffd\ufffd\ndone:\ufffd\n\nstderr:\nwarn:\ufffd\n"
    assert app._test_progress is None


def test_run_command_with_progress_timeout_preserves_partial_non_utf8_output(
    tmp_path,
):
    app = AgentOrchestrator(tmp_path)
    script = (
        "import sys, time; "
        "sys.stdout.buffer.write(b'partial:\\xe9\\n'); sys.stdout.buffer.flush(); "
        "sys.stderr.buffer.write(b'errpart:\\xa4\\xa4\\n'); sys.stderr.buffer.flush(); "
        "time.sleep(60)"
    )

    code, output = app.run_command(
        [sys.executable, "-u", "-c", script],
        cwd=tmp_path,
        timeout=0.3,
        progress_path=tmp_path / "live.txt",
    )

    assert code == -1
    assert "Timeout expired" in output
    assert "partial:\ufffd" in output
    assert "errpart:\ufffd\ufffd" in output
    assert app._test_progress is None


def test_checked_git_output_preserves_non_utf8_error_context_on_failure(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "master")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "t")
    (repo / "legacy.txt").write_bytes("café\n".encode("latin-1"))
    _git(repo, "add", "legacy.txt")
    _git(repo, "commit", "-q", "-m", "init")
    (repo / "legacy.txt").write_bytes("café   \n".encode("latin-1"))
    app = AgentOrchestrator(repo)

    with pytest.raises(RuntimeError) as exc_info:
        app._checked_git_output(["diff", "--check", "HEAD"], repo)

    message = str(exc_info.value)
    assert "Git delivery check failed for diff --check HEAD" in message
    assert "caf\ufffd" in message
    assert "codec can't decode" not in message


def test_reviewer_untracked_diffs_reads_big5_file(tmp_path):
    _git(tmp_path, "init", "-q", "-b", "master")
    _git(tmp_path, "config", "user.email", "t@example.com")
    _git(tmp_path, "config", "user.name", "t")
    (tmp_path / ".gitignore").write_text(".ai-company*\n", encoding="utf-8")
    _git(tmp_path, "add", ".gitignore")
    _git(tmp_path, "commit", "-q", "-m", "init")
    (tmp_path / "big5.txt").write_bytes("中文\n".encode("big5"))
    app = AgentOrchestrator(tmp_path)

    diffs = ReviewerAgent(app)._untracked_diffs("?? big5.txt\n")

    assert len(diffs) == 1
    assert "+++ b/big5.txt" in diffs[0]
    assert "\ufffd" in diffs[0]


def test_reviewer_step_handles_non_utf8_tracked_and_untracked_files(
    tmp_path, monkeypatch
):
    app, worktree = _init_git_project_with_worktree(
        tmp_path, monkeypatch, {"legacy.py": "# café\n".encode("latin-1")}
    )
    (worktree / "legacy.py").write_bytes("# café au lait\n".encode("latin-1"))
    (worktree / "notes_big5.txt").write_bytes("中文測試\n".encode("big5"))

    app.request_path.write_text("Update legacy.py.", encoding="utf-8")
    app.requirements_path.write_text("Update legacy.py.", encoding="utf-8")
    app.plan_path.write_text("Update legacy.py.", encoding="utf-8")
    app.test_results_path.write_text("Exit Code: 0\npassed", encoding="utf-8")
    app.qa_report_path.write_text(
        "QA_STATUS: PASSED\nAll checks passed.", encoding="utf-8"
    )
    app.state.update(
        state="REVIEWING_CODE",
        tasks=[{"id": "T1", "target_files": ["legacy.py"], "status": "completed"}],
    )
    call = Mock(
        return_value=json.dumps(
            {"status": "APPROVED", "feedback": [], "process_feedback": []}
        )
    )
    monkeypatch.setattr(app, "consult_specialists", Mock(return_value=""))
    monkeypatch.setattr(app, "call_agent", call)
    monkeypatch.setattr(app, "get_active_model_for_role", Mock(return_value="offline"))
    monkeypatch.setattr("orchestrator.roles.reviewer.scoring.record_event", Mock())

    app.step_reviewing_code()

    assert app.state["state"] == "WAITING_FOR_DELIVERY"
    prompt = call.call_args.args[1]
    assert "+# caf\ufffd au lait" in prompt
    assert "+++ b/notes_big5.txt" in prompt
    assert "Git review evidence failed" not in prompt


@pytest.mark.parametrize(
    "exit_code,qa_status,expected_state",
    [
        (0, "PASSED", "REVIEWING_CODE"),
        (1, "FAILED", "IMPLEMENTING"),
    ],
)
def test_qa_step_handles_non_utf8_test_output_and_git_diff(
    tmp_path, monkeypatch, exit_code, qa_status, expected_state
):
    app, worktree = _init_git_project_with_worktree(
        tmp_path, monkeypatch, {"app.py": "# café\n".encode("latin-1")}
    )
    (worktree / "app.py").write_bytes("# café ok\n".encode("latin-1"))

    request = "Only modify app.py."
    app.request_path.write_text(request, encoding="utf-8")
    app.requirements_path.write_text(request, encoding="utf-8")
    app.plan_path.write_text("Update app.py.", encoding="utf-8")
    app.config["test_command"] = f"{shlex.quote(sys.executable)} -c " + shlex.quote(
        f"import sys; sys.stdout.buffer.write(b'test caf\\xe9\\n'); sys.exit({exit_code})"
    )
    app.state.update(
        state="TESTING",
        tasks=[
            {
                "id": "T1",
                "description": "Update app.py",
                "status": "completed",
                "target_files": ["app.py"],
                "rd_level": "senior",
                "qa_level": "senior",
            }
        ],
    )
    findings = (
        []
        if qa_status == "PASSED"
        else [
            {
                "kind": "code",
                "file": "app.py",
                "requirement": "Only modify app.py.",
                "evidence": "test caf\ufffd",
                "fix": "Fix app.py.",
            }
        ]
    )
    call = Mock(
        return_value=json.dumps(
            {
                "status": qa_status,
                "summary": f"Test finished with exit code {exit_code}.",
                "findings": findings,
                "dependency_install_needed": None,
                "test_command_suggestion": None,
            }
        )
    )
    monkeypatch.setattr(
        app,
        "allocate_workers",
        Mock(return_value=([("qa-1", "senior")], {"T1": "qa-1"})),
    )
    monkeypatch.setattr(app, "call_agent", call)
    monkeypatch.setattr(app, "escalate_developer_backend", Mock())
    monkeypatch.setattr(app, "get_active_model_for_role", Mock(return_value="offline"))
    monkeypatch.setattr("orchestrator.roles.qa.brain.remember", Mock())
    monkeypatch.setattr("orchestrator.roles.qa.scoring.record_event", Mock())

    app.step_testing()

    results_text = app.test_results_path.read_text(encoding="utf-8")
    assert f"Exit Code: {exit_code}" in results_text
    assert "test caf\ufffd" in results_text
    prompt = call.call_args.args[1]
    assert f"Test Exit Code: {exit_code}" in prompt
    assert "test caf\ufffd" in prompt
    assert "+# caf\ufffd ok" in prompt
    assert "Error running command" not in prompt
    assert app.state["state"] == expected_state
