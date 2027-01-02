"""Edge-case, error-path, and caller tests for preserving the LLM usage log."""

from __future__ import annotations

import argparse
import json
import threading
import uuid
from pathlib import Path
from unittest.mock import Mock

import pytest

from orchestrator import AgentOrchestrator
from orchestrator.backends import telemetry
from orchestrator.cli import gui_service, main
from tests.helpers.ai_company import write_ai_company


def _seed_artifacts(
    app: AgentOrchestrator,
    *,
    state: dict | None = None,
    usage_bytes: bytes | None = b'{"run_id":"prev"}\n',
    usage_rel: str = "llm_usage.jsonl",
) -> Path:
    app.ai_dir.mkdir(parents=True, exist_ok=True)
    app.state_path.write_text(
        json.dumps(state if state is not None else {"state": "FAILED"}),
        encoding="utf-8",
    )
    app.request_path.write_text("old request", encoding="utf-8")
    (app.ai_dir / "run.log").write_text("old log", encoding="utf-8")
    usage_path = app.ai_dir / usage_rel
    if usage_bytes is not None:
        usage_path.parent.mkdir(parents=True, exist_ok=True)
        usage_path.write_bytes(usage_bytes)
    return usage_path


def test_init_project_after_delivered_run_keeps_nested_log_without_preloaded_config(
    tmp_path, no_git
):
    """Simulate `_cmd_init` after a delivered run: `init_project` runs before `load_config_and_state`."""
    write_ai_company(
        tmp_path,
        config_overrides={"llm_usage_log": "metrics/usage.jsonl"},
        state_overrides={"state": "COMPLETED", "delivery": {"delivered": True}},
    )
    app = AgentOrchestrator(tmp_path)
    log_bytes = b'{"run_id":"r1","model":"m1"}\n'
    usage_path = _seed_artifacts(
        app,
        state={"state": "COMPLETED", "delivery": {"delivered": True}},
        usage_bytes=log_bytes,
        usage_rel="metrics/usage.jsonl",
    )
    (app.ai_dir / "metrics" / "stale.txt").write_text("stale", encoding="utf-8")

    app.init_project()

    assert usage_path.read_bytes() == log_bytes
    assert not (app.ai_dir / "metrics" / "stale.txt").exists()
    assert not app.request_path.exists()
    assert not (app.ai_dir / "run.log").exists()
    assert json.loads(app.state_path.read_text(encoding="utf-8"))["state"] == "PLANNING"


def test_cmd_start_preserves_usage_log_and_isolates_new_run_telemetry(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    old_run_id = uuid.uuid4().hex
    app.state.update({"state": "FAILED", "run_id": old_run_id})
    app.save_state()
    app.request_path.write_text("first task", encoding="utf-8")
    (app.ai_dir / "run.log").write_text("first run log", encoding="utf-8")

    monkeypatch.setattr(telemetry, "_token_count", lambda model, messages: (5, "exact"))
    telemetry.record_call(
        app,
        role="developer_senior",
        backend="ollama",
        model="old-run-model",
        prompt="p1",
        system_prompt=None,
        output="o1",
        elapsed_seconds=0.2,
    )
    log_path = app.ai_dir / "llm_usage.jsonl"
    first_line = log_path.read_bytes()

    from orchestrator.cli import run_lifecycle

    monkeypatch.setattr(run_lifecycle, "configure_ollama", Mock())
    args = argparse.Namespace(prompt="second task", image=[], research=False)
    result = main._cmd_start(app, args)

    assert result is None
    assert not (app.ai_dir / "run.log").exists()
    assert app.request_path.read_text(encoding="utf-8") == "second task"
    assert app.state["run_id"] != old_run_id
    assert log_path.read_bytes() == first_line

    telemetry.record_call(
        app,
        role="developer_senior",
        backend="ollama",
        model="new-run-model",
        prompt="p2",
        system_prompt=None,
        output="o2",
        elapsed_seconds=0.3,
    )
    lines = log_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    summary = telemetry.summary_markdown(app)
    assert "- Calls: 1" in summary
    assert "`new-run-model`" in summary
    assert "old-run-model" not in summary


def test_gui_new_task_preserves_usage_log_across_runs(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    old_run_id = uuid.uuid4().hex
    log_bytes = (
        json.dumps({"run_id": old_run_id, "model": "prev-model"}).encode("utf-8")
        + b"\n"
    )
    log_path = _seed_artifacts(
        app,
        state={"state": "FAILED", "run_id": old_run_id},
        usage_bytes=log_bytes,
    )

    service = gui_service.GuiService.__new__(gui_service.GuiService)
    service.workspace = app.workspace
    service.orchestrator = app
    service.operation_lock = threading.Lock()
    service.worker_lock = threading.Lock()
    service.worker = None
    service._lock_owner = app
    service._state = Mock(return_value={"state": "FAILED"})
    service.status = Mock(return_value={"state": "PLANNING"})

    def run_prepare_inline(prepare=None):
        with app.execution_lock():
            if prepare:
                prepare()
        return True

    service._start_worker = Mock(side_effect=run_prepare_inline)
    monkeypatch.setattr(
        gui_service, "inline_referenced_markdown", lambda prompt, ws: prompt
    )

    result = service._new_task("second gui task")

    assert result["state"] == "PLANNING"
    assert log_path.read_bytes() == log_bytes
    assert not (app.ai_dir / "run.log").exists()
    assert app.request_path.read_text(encoding="utf-8") == "second gui task"
    assert app.state["run_id"] != old_run_id


def test_clear_run_artifacts_keeps_usage_log_when_telemetry_disabled(
    initialized_orchestrator,
):
    app = initialized_orchestrator
    config = json.loads(app.config_path.read_text(encoding="utf-8"))
    config["telemetry_enabled"] = False
    app.config_path.write_text(json.dumps(config), encoding="utf-8")
    app.config["telemetry_enabled"] = False

    log_bytes = b'{"run_id":"kept-even-when-disabled"}\n'
    log_path = _seed_artifacts(app, usage_bytes=log_bytes)

    app.clear_run_artifacts()

    assert log_path.read_bytes() == log_bytes
    assert not (app.ai_dir / "run.log").exists()


def test_clear_run_artifacts_preserves_non_utf8_bytes_in_usage_log(
    initialized_orchestrator,
):
    app = initialized_orchestrator
    raw = b'{"run_id":"a"}\n\xff\xfe\x80\n{"run_id":"b"}\n'
    log_path = _seed_artifacts(app, usage_bytes=raw)

    app.clear_run_artifacts()

    assert log_path.read_bytes() == raw


def test_clear_run_artifacts_unlinks_usage_log_symlink_without_touching_target(
    initialized_orchestrator, tmp_path
):
    app = initialized_orchestrator
    outside = tmp_path / "outside.jsonl"
    outside.write_bytes(b"external-records\n")
    _seed_artifacts(app, usage_bytes=None)
    link = app.ai_dir / "llm_usage.jsonl"
    try:
        link.symlink_to(outside)
    except OSError as exc:
        pytest.skip(f"Symlinks unavailable: {exc}")

    app.clear_run_artifacts()

    assert not link.exists()
    assert not link.is_symlink()
    assert outside.read_bytes() == b"external-records\n"


def test_clear_run_artifacts_does_not_preserve_usage_log_through_symlinked_subdir(
    initialized_orchestrator, tmp_path
):
    app = initialized_orchestrator
    external_dir = tmp_path / "external_metrics"
    external_dir.mkdir()
    external_log = external_dir / "usage.jsonl"
    external_log.write_bytes(b"external-sub-records\n")

    config = json.loads(app.config_path.read_text(encoding="utf-8"))
    config["llm_usage_log"] = "metrics/usage.jsonl"
    app.config_path.write_text(json.dumps(config), encoding="utf-8")
    _seed_artifacts(app, usage_bytes=None)
    metrics_link = app.ai_dir / "metrics"
    try:
        metrics_link.symlink_to(external_dir, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"Symlinks unavailable: {exc}")

    app.clear_run_artifacts()

    assert not metrics_link.exists()
    assert not metrics_link.is_symlink()
    assert external_log.read_bytes() == b"external-sub-records\n"


@pytest.mark.parametrize("location", ["relative_escape", "external_absolute"])
def test_clear_run_artifacts_leaves_external_usage_log_untouched(
    initialized_orchestrator, tmp_path, location
):
    app = initialized_orchestrator
    outside = tmp_path / "shared" / "usage.jsonl"
    outside.parent.mkdir(parents=True)
    outside.write_bytes(b"shared-records\n")

    configured = (
        "../shared/usage.jsonl" if location == "relative_escape" else str(outside)
    )
    config = json.loads(app.config_path.read_text(encoding="utf-8"))
    config["llm_usage_log"] = configured
    app.config_path.write_text(json.dumps(config), encoding="utf-8")
    _seed_artifacts(app, usage_bytes=None)

    app.clear_run_artifacts()

    assert outside.read_bytes() == b"shared-records\n"
    assert not (app.ai_dir / "shared").exists()


@pytest.mark.parametrize(
    "disk_config_bytes",
    [
        b"{",
        b"[]",
        json.dumps({"llm_usage_log": ""}).encode("utf-8"),
        json.dumps({"llm_usage_log": 123}).encode("utf-8"),
    ],
)
def test_clear_run_artifacts_falls_back_to_memory_config_when_disk_config_is_invalid(
    initialized_orchestrator, disk_config_bytes
):
    app = initialized_orchestrator
    app.config["llm_usage_log"] = "custom.jsonl"
    app.config_path.write_bytes(disk_config_bytes)
    log_bytes = b'{"run_id":"fallback"}\n'
    log_path = _seed_artifacts(app, usage_bytes=log_bytes, usage_rel="custom.jsonl")

    app.clear_run_artifacts()

    assert log_path.read_bytes() == log_bytes
    assert app.config_path.read_bytes() == disk_config_bytes
    assert not (app.ai_dir / "run.log").exists()


@pytest.mark.parametrize(
    ("state_text", "make_worktree"),
    [
        (json.dumps({"state": "WAITING_FOR_DELIVERY"}), False),
        (
            json.dumps({"state": "COMPLETED", "delivery": {"delivered": False}}),
            False,
        ),
        ("{corrupt", False),
        (json.dumps({"state": "FAILED"}), True),
    ],
)
def test_clear_run_artifacts_preserves_usage_log_and_artifacts_when_refused(
    initialized_orchestrator, state_text, make_worktree
):
    app = initialized_orchestrator
    log_bytes = b'{"run_id":"must-stay"}\n'
    log_path = _seed_artifacts(app, usage_bytes=log_bytes)
    app.state_path.write_text(state_text, encoding="utf-8")
    if make_worktree:
        (app.ai_dir / "worktree").mkdir()

    with pytest.raises(RuntimeError):
        app.clear_run_artifacts()

    assert log_path.read_bytes() == log_bytes
    assert app.request_path.read_text(encoding="utf-8") == "old request"
    assert (app.ai_dir / "run.log").read_text(encoding="utf-8") == "old log"
    assert app.state_path.read_text(encoding="utf-8") == state_text


def test_clear_run_artifacts_propagates_usage_log_read_oserror_before_deleting(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    log_bytes = b'{"run_id":"locked"}\n'
    log_path = _seed_artifacts(app, usage_bytes=log_bytes)

    cleanup_spy = Mock(return_value=True)
    monkeypatch.setattr(app, "cleanup_worktree", cleanup_spy)

    original_read_bytes = Path.read_bytes

    def fail_on_usage(self: Path) -> bytes:
        if self == log_path:
            raise PermissionError("usage log unreadable")
        return original_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", fail_on_usage)

    with pytest.raises(OSError, match="usage log unreadable"):
        app.clear_run_artifacts()

    cleanup_spy.assert_not_called()
    assert app.request_path.read_text(encoding="utf-8") == "old request"
    assert (app.ai_dir / "run.log").read_text(encoding="utf-8") == "old log"
    assert app.state_path.exists()
    assert original_read_bytes(log_path) == log_bytes
