"""`task --target`: the reply may write only the listed files, all or nothing (#222)."""

from __future__ import annotations

import os
from unittest.mock import Mock

import pytest

from orchestrator.core.runlock import RunLock
from tests.cli.test_task_command import (
    OLLAMA,
    _digests,
    _json,
    _run,
    _setup,
)

OLD_TEXT = "# Title\n\nold line\n"
NEW_README = "[FILE_START: README.md]\n# Title\n\nnew line\n[FILE_END: README.md]"


def _block(path, body):
    return f"[FILE_START: {path}]\n{body}\n[FILE_END: {path}]"


def _edit(path, old, new):
    return (
        f"[FILE_EDIT_START: {path}]\n[OLD]\n{old}\n[NEW]\n{new}\n"
        f"[FILE_EDIT_END: {path}]"
    )


def _file_setup(tmp_path, monkeypatch, no_git, reply, role="developer_junior"):
    mocks, prompt, ws = _setup(
        tmp_path,
        monkeypatch,
        no_git,
        OLLAMA,
        role=role,
        ollama=Mock(return_value=reply),
    )
    (ws / "README.md").write_text(OLD_TEXT, encoding="utf-8")
    return mocks, prompt, ws


def _task(monkeypatch, capsys, role, prompt, ws, *targets, workspace=None):
    extra = ["--json"]
    for target in targets:
        extra += ["--target", target]
    return _run(monkeypatch, capsys, role, prompt, workspace or ws, *extra)


def test_task_writes_only_the_target_files_and_lists_them(
    tmp_path, monkeypatch, capsys, no_git
):
    _, prompt, ws = _file_setup(tmp_path, monkeypatch, no_git, NEW_README)
    before = _digests(tmp_path)

    code, out, _ = _task(
        monkeypatch, capsys, "developer_junior", prompt, ws, "./README.md"
    )

    result = _json(out)
    assert code == 0, out
    assert result["files_changed"] == ["README.md"]
    assert (ws / "README.md").read_text(encoding="utf-8") == "# Title\n\nnew line\n"
    after = _digests(tmp_path)
    changed = {name for name in after if after[name] != before.get(name)}
    assert changed == {"ws/README.md"}


def test_task_applies_a_file_edit_block_to_a_target(
    tmp_path, monkeypatch, capsys, no_git
):
    reply = _edit("README.md", "old line", "new line")
    _, prompt, ws = _file_setup(tmp_path, monkeypatch, no_git, reply)

    code, out, _ = _task(
        monkeypatch, capsys, "developer_junior", prompt, ws, "README.md"
    )

    assert code == 0, out
    assert _json(out)["files_changed"] == ["README.md"]
    assert (ws / "README.md").read_text(encoding="utf-8") == "# Title\n\nnew line\n"


def test_task_assistant_role_can_write_targets(tmp_path, monkeypatch, capsys, no_git):
    reply = _block("notes.md", "# Notes\n\nhello")
    _, prompt, ws = _file_setup(tmp_path, monkeypatch, no_git, reply, role="assistant")

    code, out, _ = _task(monkeypatch, capsys, "assistant", prompt, ws, "notes.md")

    assert code == 0, out
    assert _json(out)["files_changed"] == ["notes.md"]
    assert (ws / "notes.md").is_file()


def test_task_rejects_a_reply_with_a_file_outside_the_targets_and_writes_nothing(
    tmp_path, monkeypatch, capsys, no_git
):
    reply = NEW_README + "\n" + _block("evil.py", "x = 1")
    _, prompt, ws = _file_setup(tmp_path, monkeypatch, no_git, reply)
    before = _digests(tmp_path)

    code, out, _ = _task(
        monkeypatch, capsys, "developer_junior", prompt, ws, "README.md"
    )

    result = _json(out)
    assert code == 1 and result["status"] == "failed"
    assert result["files_changed"] == []
    assert _digests(tmp_path) == before
    assert not (ws / "evil.py").exists()


def test_task_rejects_a_partly_invalid_reply_and_writes_nothing(
    tmp_path, monkeypatch, capsys, no_git
):
    reply = NEW_README + "\n" + _block("a.py", "def (:")
    _, prompt, ws = _file_setup(tmp_path, monkeypatch, no_git, reply)
    before = _digests(tmp_path)

    code, out, _ = _task(
        monkeypatch, capsys, "developer_junior", prompt, ws, "README.md", "a.py"
    )

    assert code == 1
    assert _json(out)["files_changed"] == []
    assert _digests(tmp_path) == before


def test_task_restores_targets_when_the_real_write_fails_halfway(
    tmp_path, monkeypatch, capsys, no_git
):
    # The dry run locates OLD in the file as it was, so it passes; the real write
    # of the full block runs first, so the edit's OLD is then gone from the file.
    reply = (
        _block("README.md", "# Title\n\nbrand new")
        + "\n"
        + _edit("README.md", "old line", "other")
    )
    _, prompt, ws = _file_setup(tmp_path, monkeypatch, no_git, reply)
    before = _digests(tmp_path)

    code, out, _ = _task(
        monkeypatch, capsys, "developer_junior", prompt, ws, "README.md"
    )

    assert code == 1, out
    assert _json(out)["files_changed"] == []
    assert (ws / "README.md").read_bytes() == OLD_TEXT.encode()
    assert _digests(tmp_path) == before


def test_task_restores_targets_when_a_write_raises(
    tmp_path, monkeypatch, capsys, no_git
):
    from orchestrator.roles import file_blocks

    real = file_blocks.write_text_keeping_crlf
    calls = []

    def flaky(path, text):
        calls.append(path)
        if len(calls) == 2:
            raise OSError("disk full")
        real(path, text)

    monkeypatch.setattr(file_blocks, "write_text_keeping_crlf", flaky)
    reply = NEW_README + "\n" + _block("new.md", "# N\n\nx")
    _, prompt, ws = _file_setup(tmp_path, monkeypatch, no_git, reply)
    before = _digests(tmp_path)

    code, out, _ = _task(
        monkeypatch, capsys, "developer_junior", prompt, ws, "README.md", "new.md"
    )

    result = _json(out)
    assert code == 1
    assert "disk full" in result["reason"]
    assert result["files_changed"] == []
    assert not (ws / "new.md").exists()
    assert _digests(tmp_path) == before


def _symlink_file(tmp_path, ws):
    (ws / "other.md").write_text("# O\n", encoding="utf-8")
    os.symlink(ws / "other.md", ws / "link.md")
    return "link.md", ws


def _symlink_dir(tmp_path, ws):
    outside = tmp_path / "outside"
    outside.mkdir()
    os.symlink(outside, ws / "out")
    return "out/a.md", ws


def _directory(tmp_path, ws):
    (ws / "sub").mkdir()
    return "sub", ws


@pytest.mark.parametrize(
    "arrange",
    [
        lambda tmp_path, ws: ("../x.md", ws),
        lambda tmp_path, ws: (str(tmp_path / "abs.md"), ws),
        _symlink_file,
        _symlink_dir,
        _directory,
        lambda tmp_path, ws: (".ai-company/state.json", tmp_path),
        # Another run's folder and the archive are orchestrator data too (PR #226 review).
        lambda tmp_path, ws: (".ai-company-archive/x.json", tmp_path),
        lambda tmp_path, ws: (".ai-company-wt-main/state.json", tmp_path),
    ],
    ids=[
        "dotdot",
        "absolute",
        "symlink-file",
        "symlink-dir",
        "directory",
        "ai-dir",
        "archive-dir",
        "other-run-dir",
    ],
)
def test_task_rejects_unsafe_targets_before_any_model_call(
    tmp_path, monkeypatch, capsys, no_git, arrange
):
    mocks, prompt, ws = _file_setup(tmp_path, monkeypatch, no_git, "unused")
    try:
        target, workspace = arrange(tmp_path, ws)
    except (AttributeError, NotImplementedError, OSError):
        pytest.skip("symlinks are unavailable")
    before = _digests(tmp_path)

    code, out, _ = _task(
        monkeypatch, capsys, "developer_junior", prompt, ws, target, workspace=workspace
    )

    assert code == 1
    assert _json(out)["status"] == "failed"
    for name in ("call_codex", "call_agy", "call_ollama"):
        mocks[name].assert_not_called()
    assert _digests(tmp_path) == before


def test_task_file_mode_refuses_when_a_workflow_holds_the_lock_on_the_project(
    tmp_path, monkeypatch, capsys, no_git
):
    mocks, prompt, ws = _file_setup(tmp_path, monkeypatch, no_git, NEW_README)
    (tmp_path / "README.md").write_text(OLD_TEXT, encoding="utf-8")

    with RunLock(tmp_path / ".ai-company", "run"):
        before = _digests(tmp_path)
        code, out, _ = _task(
            monkeypatch,
            capsys,
            "developer_junior",
            prompt,
            ws,
            "README.md",
            workspace=tmp_path,
        )
        after = _digests(tmp_path)

    assert code == 1
    assert "lock" in _json(out)["reason"]
    mocks["call_ollama"].assert_not_called()
    assert after == before


def test_task_file_mode_runs_under_the_lock_when_the_workspace_is_separate(
    tmp_path, monkeypatch, capsys, no_git
):
    project = tmp_path / "project"
    project.mkdir()
    separate = tmp_path / "separate"
    separate.mkdir()
    (separate / "README.md").write_text(OLD_TEXT, encoding="utf-8")
    _, prompt, _ = _file_setup(project, monkeypatch, no_git, NEW_README)
    prompt = project / "prompt.txt"

    with RunLock(project / ".ai-company", "run"):
        code, out, _ = _task(
            monkeypatch,
            capsys,
            "developer_junior",
            prompt,
            separate,
            "README.md",
            workspace=separate,
        )

    assert code == 0, out
    assert (separate / "README.md").read_text(encoding="utf-8") != OLD_TEXT


def test_task_file_mode_without_routes_exits_3_and_writes_nothing(
    tmp_path, monkeypatch, capsys, no_git
):
    mocks, prompt, ws = _setup(
        tmp_path, monkeypatch, no_git, [], role="developer_junior"
    )
    before = _digests(tmp_path)

    code, out, _ = _task(monkeypatch, capsys, "developer_junior", prompt, ws, "a.md")

    assert code == 3
    assert _json(out)["files_changed"] == []
    mocks["call_ollama"].assert_not_called()
    assert _digests(tmp_path) == before


def test_task_file_mode_exits_1_when_every_route_returns_invalid_blocks(
    tmp_path, monkeypatch, capsys, no_git
):
    _, prompt, ws = _file_setup(tmp_path, monkeypatch, no_git, "just prose, no blocks")
    before = _digests(tmp_path)

    code, out, _ = _task(
        monkeypatch, capsys, "developer_junior", prompt, ws, "README.md"
    )

    result = _json(out)
    assert code == 1 and result["status"] == "failed"
    assert result["files_changed"] == []
    assert _digests(tmp_path) == before


def test_task_file_mode_prompt_names_the_targets_and_block_formats(
    tmp_path, monkeypatch, capsys, no_git
):
    seen = []

    def fake_ollama(orch, prompt, *a, **k):
        seen.append(prompt)
        return NEW_README

    _, prompt, ws = _setup(
        tmp_path,
        monkeypatch,
        no_git,
        OLLAMA,
        role="developer_junior",
        ollama=Mock(side_effect=fake_ollama),
    )
    (ws / "README.md").write_text(OLD_TEXT, encoding="utf-8")

    code, out, _ = _task(
        monkeypatch, capsys, "developer_junior", prompt, ws, "README.md"
    )

    assert code == 0, out
    assert "[FILE_START:" in seen[0] and "[FILE_EDIT_START:" in seen[0]
    assert "README.md" in seen[0]
    assert "CRITICAL: You do not have access" not in seen[0]


def test_task_developer_file_task_runs_agy_in_plan_mode(
    tmp_path, monkeypatch, capsys, no_git
):
    seen = []

    def fake_agy(orch, *a, **k):
        seen.append(orch.state.get("state"))
        return NEW_README

    _, prompt, ws = _setup(
        tmp_path,
        monkeypatch,
        no_git,
        [["agy", "auto"]],
        role="developer_junior",
        agy=Mock(side_effect=fake_agy),
    )
    (ws / "README.md").write_text(OLD_TEXT, encoding="utf-8")

    code, out, _ = _task(
        monkeypatch, capsys, "developer_junior", prompt, ws, "README.md"
    )

    assert code == 0, out
    assert seen and seen[0] != "IMPLEMENTING"


@pytest.mark.parametrize("role", ["architect", "reviewer"])
def test_task_file_mode_still_refuses_review_roles(
    tmp_path, monkeypatch, capsys, no_git, role
):
    mocks, prompt, ws = _file_setup(
        tmp_path, monkeypatch, no_git, NEW_README, role=role
    )
    before = _digests(tmp_path)

    code, out, _ = _task(monkeypatch, capsys, role, prompt, ws, "README.md")

    result = _json(out)
    assert code == 1 and result["status"] == "failed"
    assert result["files_changed"] == []
    assert "continue" not in result["reason"]
    assert "set-backend" not in result["reason"]
    for name in ("call_codex", "call_agy", "call_ollama"):
        mocks[name].assert_not_called()
    assert _digests(tmp_path) == before


def test_task_file_mode_allows_markdown_heading_changes(
    tmp_path, monkeypatch, capsys, no_git
):
    reply = _block("README.md", "# Renamed Title\n\nupdated body")
    _, prompt, ws = _file_setup(tmp_path, monkeypatch, no_git, reply)
    (ws / "README.md").write_text(
        "# Old Title\n\n## Removed Section\n\nold body\n", encoding="utf-8"
    )

    code, out, _ = _task(
        monkeypatch, capsys, "developer_junior", prompt, ws, "README.md"
    )

    assert code == 0, out
    assert _json(out)["files_changed"] == ["README.md"]
    assert (ws / "README.md").read_text(
        encoding="utf-8"
    ) == "# Renamed Title\n\nupdated body\n"


def test_task_file_mode_preserves_crlf_line_endings(
    tmp_path, monkeypatch, capsys, no_git
):
    reply = _edit("README.md", "old line", "new line")
    _, prompt, ws = _file_setup(tmp_path, monkeypatch, no_git, reply)
    (ws / "README.md").write_bytes(b"# Title\r\n\r\nold line\r\n")

    code, out, _ = _task(
        monkeypatch, capsys, "developer_junior", prompt, ws, "README.md"
    )

    assert code == 0, out
    assert (ws / "README.md").read_bytes() == b"# Title\r\n\r\nnew line\r\n"


def test_task_file_mode_deduplicates_and_normalizes_targets(
    tmp_path, monkeypatch, capsys, no_git
):
    seen = []

    def fake_ollama(orch, prompt, *a, **k):
        seen.append(prompt)
        return NEW_README

    _, prompt, ws = _setup(
        tmp_path,
        monkeypatch,
        no_git,
        OLLAMA,
        role="developer_junior",
        ollama=Mock(side_effect=fake_ollama),
    )
    (ws / "README.md").write_text(OLD_TEXT, encoding="utf-8")

    code, out, _ = _task(
        monkeypatch,
        capsys,
        "developer_junior",
        prompt,
        ws,
        "./README.md",
        "README.md",
        "./README.md",
    )

    assert code == 0, out
    assert _json(out)["files_changed"] == ["README.md"]
    assert "README.md, README.md" not in seen[0]
    assert "./README.md" not in seen[0]


def test_task_file_mode_falls_back_to_next_route_after_invalid_blocks(
    tmp_path, monkeypatch, capsys, no_git
):
    bad_reply = NEW_README + "\n" + _block("evil.py", "x = 1")
    _, prompt, ws = _setup(
        tmp_path,
        monkeypatch,
        no_git,
        [["codex", "auto"], ["ollama", "auto"]],
        role="developer_junior",
        codex=Mock(return_value=bad_reply),
        ollama=Mock(return_value=NEW_README),
    )
    (ws / "README.md").write_text(OLD_TEXT, encoding="utf-8")

    code, out, _ = _task(
        monkeypatch, capsys, "developer_junior", prompt, ws, "README.md"
    )

    result = _json(out)
    assert code == 0, out
    assert result["backend"] == "ollama"
    assert result["files_changed"] == ["README.md"]
    assert (ws / "README.md").read_text(encoding="utf-8") == "# Title\n\nnew line\n"
    assert not (ws / "evil.py").exists()


def test_task_file_mode_rechecks_lock_after_model_call_and_writes_nothing(
    tmp_path, monkeypatch, capsys, no_git
):
    held = []

    def fake_ollama(orch, *a, **k):
        lock = RunLock(tmp_path / ".ai-company", "run")
        lock.acquire()
        held.append(lock)
        return NEW_README

    _, prompt, ws = _setup(
        tmp_path,
        monkeypatch,
        no_git,
        OLLAMA,
        role="developer_junior",
        ollama=Mock(side_effect=fake_ollama),
    )
    (tmp_path / "README.md").write_text(OLD_TEXT, encoding="utf-8")
    before = (tmp_path / "README.md").read_bytes()

    try:
        code, out, _ = _task(
            monkeypatch,
            capsys,
            "developer_junior",
            prompt,
            ws,
            "README.md",
            workspace=tmp_path,
        )
    finally:
        for lock in held:
            lock.release()

    result = _json(out)
    assert code == 1
    assert "lock" in result["reason"]
    assert result["files_changed"] == []
    assert (tmp_path / "README.md").read_bytes() == before


@pytest.mark.parametrize("relation", ["child", "parent"])
def test_task_file_mode_refuses_when_lock_held_and_workspace_overlaps_project(
    tmp_path, monkeypatch, capsys, no_git, relation
):
    project = tmp_path / "project"
    project.mkdir()
    mocks, prompt, ws = _file_setup(project, monkeypatch, no_git, NEW_README)
    workspace = ws if relation == "child" else tmp_path
    (workspace / "README.md").write_text(OLD_TEXT, encoding="utf-8")

    with RunLock(project / ".ai-company", "run"):
        before = _digests(tmp_path)
        code, out, _ = _task(
            monkeypatch,
            capsys,
            "developer_junior",
            prompt,
            ws,
            "README.md",
            workspace=workspace,
        )
        after = _digests(tmp_path)

    assert code == 1
    assert "lock" in _json(out)["reason"]
    mocks["call_ollama"].assert_not_called()
    assert after == before


def test_task_restores_by_unlinking_newly_created_target_when_later_write_raises(
    tmp_path, monkeypatch, capsys, no_git
):
    from orchestrator.roles import file_blocks

    real = file_blocks.write_text_keeping_crlf
    calls = []

    def flaky(path, text):
        calls.append(path)
        if len(calls) == 2:
            raise OSError("disk full")
        real(path, text)

    monkeypatch.setattr(file_blocks, "write_text_keeping_crlf", flaky)
    reply = _block("new.md", "# N\n\nx") + "\n" + NEW_README
    _, prompt, ws = _file_setup(tmp_path, monkeypatch, no_git, reply)
    before = _digests(tmp_path)

    code, out, _ = _task(
        monkeypatch, capsys, "developer_junior", prompt, ws, "new.md", "README.md"
    )

    result = _json(out)
    assert len(calls) == 2
    assert code == 1
    assert "disk full" in result["reason"]
    assert result["files_changed"] == []
    assert not (ws / "new.md").exists()
    assert _digests(tmp_path) == before


def test_task_file_mode_creates_nested_target_and_ignores_worktree(
    tmp_path, monkeypatch, capsys, no_git
):
    reply = _block("sub/new.py", "x = 1")
    _, prompt, ws = _file_setup(tmp_path, monkeypatch, no_git, reply)
    worktree = tmp_path / ".ai-company" / "worktree"
    worktree.mkdir()

    code, out, _ = _task(
        monkeypatch, capsys, "developer_junior", prompt, ws, "sub/new.py"
    )

    assert code == 0, out
    assert _json(out)["files_changed"] == ["sub/new.py"]
    assert (ws / "sub" / "new.py").read_text(encoding="utf-8") == "x = 1\n"
    assert not (worktree / "sub" / "new.py").exists()


@pytest.mark.parametrize(
    "reply, expected_code, expected_out",
    [
        (NEW_README, 0, NEW_README + "\n"),
        ("plain text without blocks", 1, ""),
    ],
    ids=["success", "failure"],
)
def test_task_file_mode_plain_output_on_success_and_failure(
    tmp_path, monkeypatch, capsys, no_git, reply, expected_code, expected_out
):
    _, prompt, ws = _file_setup(tmp_path, monkeypatch, no_git, reply)
    before = (ws / "README.md").read_bytes()

    code, out, err = _run(
        monkeypatch, capsys, "developer_junior", prompt, ws, "--target", "README.md"
    )

    assert code == expected_code
    assert out == expected_out
    if expected_code == 0:
        assert (ws / "README.md").read_text(encoding="utf-8") == "# Title\n\nnew line\n"
    else:
        assert err.strip()
        assert (ws / "README.md").read_bytes() == before


def _broken_symlink(tmp_path, ws):
    os.symlink(ws / "missing.md", ws / "broken.md")
    return "broken.md", ws


@pytest.mark.parametrize(
    "arrange",
    [
        lambda tmp_path, ws: ("", ws),
        lambda tmp_path, ws: (".", ws),
        lambda tmp_path, ws: ("./", ws),
        _broken_symlink,
    ],
    ids=["empty", "dot", "dotslash", "broken-symlink"],
)
def test_task_rejects_empty_dot_and_broken_symlink_targets_before_model_call(
    tmp_path, monkeypatch, capsys, no_git, arrange
):
    mocks, prompt, ws = _file_setup(tmp_path, monkeypatch, no_git, "unused")
    try:
        target, workspace = arrange(tmp_path, ws)
    except (AttributeError, NotImplementedError, OSError):
        pytest.skip("symlinks are unavailable")
    before = _digests(tmp_path)

    code, out, _ = _task(
        monkeypatch, capsys, "developer_junior", prompt, ws, target, workspace=workspace
    )

    assert code == 1
    assert _json(out)["status"] == "failed"
    for name in ("call_codex", "call_agy", "call_ollama"):
        mocks[name].assert_not_called()
    assert _digests(tmp_path) == before
