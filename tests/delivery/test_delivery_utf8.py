"""Offline regression test for non-UTF-8 git output in delivery._git (#73)."""

from __future__ import annotations

import subprocess

from orchestrator.delivery import delivery


def test_delivery_git_replaces_non_utf8_bytes_instead_of_raising(tmp_path):
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"], cwd=tmp_path, check=True
    )
    subprocess.run(["git", "config", "user.name", "Test"], cwd=tmp_path, check=True)
    binary_like = tmp_path / "latin1.txt"
    binary_like.write_bytes(b"header\n")
    subprocess.run(["git", "add", "latin1.txt"], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=tmp_path, check=True)

    # Non-UTF-8 byte in a text diff (no NUL byte, so git treats it as text).
    binary_like.write_bytes(b"header\ncaf\xff\n")

    diff = delivery._git(tmp_path, "diff")
    assert "latin1.txt" in diff
    assert "\ufffd" in diff
