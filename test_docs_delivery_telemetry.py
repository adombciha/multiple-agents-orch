import json
from pathlib import Path
from types import SimpleNamespace

from orchestrator.core import telemetry

REPO_ROOT = Path(__file__).resolve().parent


def test_workflow_fsm_documents_delivery_confirmation_opt_out():
    fsm_doc = (REPO_ROOT / "docs" / "workflow-fsm.md").read_text(encoding="utf-8")
    assert "require_delivery_confirmation: false" in fsm_doc
    assert "acceptance criteria" in fsm_doc
    assert "`run` and `continue` never bypass delivery confirmation" not in fsm_doc


def test_chairman_gui_documents_delivery_confirmation_opt_out():
    gui_doc = (REPO_ROOT / "docs" / "chairman-gui.md").read_text(encoding="utf-8")
    assert "require_delivery_confirmation" in gui_doc


def test_telemetry_doc_lists_every_record_field(tmp_path, monkeypatch):
    monkeypatch.setattr(
        telemetry, "_token_count", lambda model, messages: (10, "exact")
    )
    orchestrator = SimpleNamespace(
        ai_dir=tmp_path,
        config={"telemetry_enabled": True, "llm_usage_log": "llm_usage.jsonl"},
        state={},
    )
    telemetry.record_call(
        orchestrator,
        role="developer_junior",
        backend="ollama",
        model="gemma4:latest",
        prompt="hello",
        system_prompt="system",
        output="world",
        elapsed_seconds=0.5,
    )
    log_path = tmp_path / "llm_usage.jsonl"
    record = json.loads(log_path.read_text(encoding="utf-8").splitlines()[0])

    telemetry_doc = (REPO_ROOT / "docs" / "litellm-telemetry.md").read_text(
        encoding="utf-8"
    )
    for key in record:
        assert f"`{key}`" in telemetry_doc, f"Missing telemetry field `{key}` in doc"


def test_telemetry_doc_lists_error_categories():
    telemetry_doc = (REPO_ROOT / "docs" / "litellm-telemetry.md").read_text(
        encoding="utf-8"
    )
    assert "`discovery`" in telemetry_doc
    assert "`cancelled`" in telemetry_doc
    assert "Grok" not in telemetry_doc


def test_hindsight_doc_has_no_personal_home_path():
    hindsight_doc = (REPO_ROOT / "docs" / "hindsight-local-priority.md").read_text(
        encoding="utf-8"
    )
    assert "/home/" not in hindsight_doc
