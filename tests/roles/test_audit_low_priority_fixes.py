"""Offline regression tests for #77 low-priority audit fixes."""

from __future__ import annotations

import json
import time
from unittest.mock import Mock

from orchestrator.cli import main as orchestrator_main
from orchestrator.memory import brain, role_memory
from orchestrator.roles.assistant import AssistantAgent


def test_assistant_changelog_notes_truncation_and_lists_all_changed_files(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    captured: list[str] = []

    def fake_call(role, prompt, *_args, **_kwargs):
        captured.append(prompt)
        return "- Updated both files."

    monkeypatch.setattr(app, "call_agent", fake_call)
    assistant = AssistantAgent(app)

    # Short diff: prompt format unchanged, no truncation note.
    short_diff = "diff --git a/a.py b/a.py\n+x = 1\n"
    assistant.generate_changelog("Short change", short_diff)
    assert captured[-1].endswith(f"Diff:\n{short_diff}")

    # Long diff (>5000 chars): notes truncation with total length and lists tail file.
    long_body = "+" + ("x" * 5200) + "\n"
    long_diff = (
        f"diff --git a/early.py b/early.py\n{long_body}"
        "diff --git a/tail_only.py b/tail_only.py\n+y = 2\n"
    )
    assistant.generate_changelog("Large change", long_diff)
    prompt = captured[-1]
    assert "truncated" in prompt.lower()
    assert str(len(long_diff)) in prompt
    assert "early.py" in prompt
    assert "tail_only.py" in prompt


def test_clear_run_state_preserves_active_quota_cooldowns_and_drops_expired(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    monkeypatch.setattr(app, "cleanup_worktree", Mock(return_value=True))
    future = time.time() + 1800
    past = time.time() - 60
    app.state["quota_exhausted_backends"] = {
        "codex": future,
        "agy": past,
        "legacy": True,
    }

    orchestrator_main.clear_run_state(app, "PLANNING", reason="reset")

    assert app.state["quota_exhausted_backends"] == {"codex": future}


def test_telemetry_records_hidden_ollama_retry_attempts(initialized_orchestrator):
    app = initialized_orchestrator

    def fake_ollama():
        # Simulate two underlying HTTP attempts (e.g., think retry or num_predict retry).
        app._ollama_chat_attempts = 2
        return "ok"

    result = app._call_with_usage(
        "developer_junior", "ollama", "gemma4:latest", "p", "s", fake_ollama
    )
    assert result == "ok"
    records = [
        json.loads(line)
        for line in (app.ai_dir / "llm_usage.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
    ]
    assert records[-1]["attempts"] == 2


def test_unused_trial_memory_expires_after_many_attempts(initialized_orchestrator):
    app = initialized_orchestrator
    app.state.update(run_id="run-cap", run_attempt=1)
    # Create one old never-injected trial memory at timestamp 10.
    mid = brain.write(
        app,
        "INSERT INTO role_memories (family, kind, content, status, source,"
        " created_at, updated_at) VALUES ('developer', 'expertise', 'old unused',"
        " 'trial', 'retro', 10.0, 10.0)",
    )
    for idx in range(1, role_memory.UNUSED_TRIAL_EXPIRY_ATTEMPTS + 1):
        brain.write(
            app,
            "INSERT INTO attempts (ai_dir, run_id, attempt, outcome, recorded_at)"
            " VALUES (?,?,?,?,?)",
            (str(app.ai_dir), "run-cap", idx, "completed", 100.0 + idx),
        )

    role_memory.prune_memory_history(app)

    row = brain.read(
        app, "SELECT status, retired_reason FROM role_memories WHERE id = ?", (mid,)
    )[0]
    assert row == ("retired", "expired")
