from __future__ import annotations

import json
import sys
import types
import uuid
from unittest.mock import Mock

import pytest

from orchestrator.backends import telemetry


def _usage_line(model: str, run_id: str | None) -> bytes:
    return json.dumps(
        {
            "run_id": run_id,
            "model": model,
            "success": True,
            "input_tokens": 3,
            "output_tokens": 2,
            "total_tokens": 5,
        }
    ).encode()


def test_usage_summary_counts_only_current_run_calls(initialized_orchestrator):
    current_run = uuid.uuid4().hex
    other_run = uuid.uuid4().hex
    initialized_orchestrator.state["run_id"] = current_run

    lines = [
        _usage_line("old-model", other_run),
        _usage_line("old-model", other_run),
        _usage_line("old-model", other_run),
        _usage_line("m1", current_run),
        _usage_line("m1", current_run),
        _usage_line("orphan", None),
    ]
    (initialized_orchestrator.ai_dir / "llm_usage.jsonl").write_bytes(
        b"\n".join(lines) + b"\n"
    )

    summary = telemetry.summary_markdown(initialized_orchestrator)
    assert "- Calls: 2" in summary
    assert "| `m1` | 2 | 0 | 6 | 4 | 10 |" in summary
    assert "old-model" not in summary
    assert "orphan" not in summary


def test_usage_summary_is_empty_when_current_run_has_no_calls(
    initialized_orchestrator,
):
    initialized_orchestrator.state["run_id"] = uuid.uuid4().hex
    other_run = uuid.uuid4().hex
    (initialized_orchestrator.ai_dir / "llm_usage.jsonl").write_bytes(
        _usage_line("old-model", other_run) + b"\n"
    )

    assert telemetry.summary_markdown(initialized_orchestrator) == ""


def test_usage_summary_with_absolute_log_path_excludes_earlier_runs(
    initialized_orchestrator, tmp_path, monkeypatch
):
    initialized_orchestrator.config["llm_usage_log"] = str(
        tmp_path / "shared" / "usage.jsonl"
    )
    fake = types.ModuleType("litellm")
    fake.token_counter = Mock(return_value=3)
    monkeypatch.setitem(sys.modules, "litellm", fake)

    initialized_orchestrator.state["run_id"] = uuid.uuid4().hex
    telemetry.record_call(
        initialized_orchestrator,
        role="manager",
        backend="codex",
        model="first-run-model",
        prompt="p",
        system_prompt=None,
        output="o",
        elapsed_seconds=0.1,
    )

    initialized_orchestrator.state["run_id"] = uuid.uuid4().hex
    for _ in range(2):
        telemetry.record_call(
            initialized_orchestrator,
            role="manager",
            backend="codex",
            model="second-run-model",
            prompt="p",
            system_prompt=None,
            output="o",
            elapsed_seconds=0.1,
        )

    summary = telemetry.summary_markdown(initialized_orchestrator)
    assert "- Calls: 2" in summary
    assert "`second-run-model`" in summary
    assert "first-run-model" not in summary


@pytest.mark.parametrize("state_run_id", [None, "legacy-hash"])
def test_usage_summary_without_valid_run_id_keeps_every_record(
    initialized_orchestrator, state_run_id
):
    if state_run_id is None:
        initialized_orchestrator.state.pop("run_id", None)
    else:
        initialized_orchestrator.state["run_id"] = state_run_id

    lines = [
        _usage_line("m1", uuid.uuid4().hex),
        _usage_line("m2", uuid.uuid4().hex),
    ]
    (initialized_orchestrator.ai_dir / "llm_usage.jsonl").write_bytes(
        b"\n".join(lines) + b"\n"
    )

    summary = telemetry.summary_markdown(initialized_orchestrator)
    assert "- Calls: 2" in summary
    assert "`m1`" in summary
    assert "`m2`" in summary


def test_usage_summary_still_reports_unreadable_lines_with_run_filter(
    initialized_orchestrator,
):
    current_run = uuid.uuid4().hex
    initialized_orchestrator.state["run_id"] = current_run
    (initialized_orchestrator.ai_dir / "llm_usage.jsonl").write_bytes(
        _usage_line("m1", current_run) + b'\n{"model": "m1", "succ'
    )

    summary = telemetry.summary_markdown(initialized_orchestrator)
    assert "- Calls: 1" in summary
    assert "Skipped 1 unreadable usage log line" in summary
