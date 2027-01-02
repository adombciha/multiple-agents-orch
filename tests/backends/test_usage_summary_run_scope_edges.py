from __future__ import annotations

import json
import uuid

import pytest

from orchestrator.backends import telemetry


@pytest.mark.parametrize("bad", [123, ["x"], {"a": 1}, True, ""])
def test_usage_summary_excludes_records_with_non_string_run_id(
    initialized_orchestrator, bad
):
    current = uuid.uuid4().hex
    initialized_orchestrator.state["run_id"] = current
    rows = [
        {"run_id": bad, "model": "bad-model", "success": True, "total_tokens": 5},
        {"model": "no-run-id", "success": True, "total_tokens": 5},
        {"run_id": current, "model": "mine", "success": False, "total_tokens": 1},
    ]
    (initialized_orchestrator.ai_dir / "llm_usage.jsonl").write_text(
        "\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8"
    )

    summary = telemetry.summary_markdown(initialized_orchestrator)
    assert "- Calls: 1" in summary
    assert "`mine`" in summary
    assert "bad-model" not in summary
    assert "no-run-id" not in summary


def test_usage_summary_foreign_runs_plus_torn_line_is_empty(
    initialized_orchestrator,
):
    initialized_orchestrator.state["run_id"] = uuid.uuid4().hex
    other = uuid.uuid4().hex
    (initialized_orchestrator.ai_dir / "llm_usage.jsonl").write_text(
        json.dumps({"run_id": other, "model": "old", "success": True}) + "\n{torn\n",
        encoding="utf-8",
    )
    assert telemetry.summary_markdown(initialized_orchestrator) == ""
