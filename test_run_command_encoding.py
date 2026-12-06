import subprocess
import sys

from orchestrator import AgentOrchestrator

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
