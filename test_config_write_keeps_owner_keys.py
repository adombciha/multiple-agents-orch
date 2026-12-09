"""config.json writes add only the changed keys to the owner's file as it is on disk."""

import json
import sys

from orchestrator import AgentOrchestrator
from orchestrator import main as orchestrator_main
from orchestrator.core import scoring

SHORTCUT = {"backends": {"developer": "codex"}}


def _project(tmp_path, config):
    ai_dir = tmp_path / ".ai-company"
    ai_dir.mkdir()
    (ai_dir / "config.json").write_text(json.dumps(config), encoding="utf-8")
    (ai_dir / "state.json").write_text(
        json.dumps({"state": "PLANNING"}), encoding="utf-8"
    )
    return _load(tmp_path)


def _load(tmp_path):
    app = AgentOrchestrator(tmp_path)
    app.load_config_and_state()
    return app


def _on_disk(app):
    return json.loads(app.config_path.read_text(encoding="utf-8"))


def _run(tmp_path, monkeypatch, *argv):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", ["orchestrator.py", *argv])
    assert not orchestrator_main.main()


def test_scoring_event_keeps_developer_backend_shortcut(tmp_path, no_git):
    app = _project(tmp_path, SHORTCUT)

    scoring.record_event(app, "rd", "junior", "codex", "gpt-x", 1.0)

    assert _load(tmp_path).get_backend("developer_junior") == "codex"
    assert _on_disk(app)["backends"] == SHORTCUT["backends"]
    assert "codex/gpt-x" in _on_disk(app)["vendor_scores"]


def test_staff_event_keeps_owner_edit_made_during_run(tmp_path, no_git):
    app = _project(tmp_path, SHORTCUT)
    app.config_path.write_text(
        json.dumps({"backends": {"developer": "codex", "reviewer": "agy"}}),
        encoding="utf-8",
    )

    updated = scoring.record_event(app, "rd", "junior", "ollama", None, 1.0)

    assert _on_disk(app)["backends"]["reviewer"] == "agy"
    assert _on_disk(app)["worker_weights"] == {"rd": {"junior": updated}}


def test_set_ollama_url_keeps_developer_backend_shortcut(tmp_path, no_git, monkeypatch):
    app = _project(tmp_path, SHORTCUT)

    _run(tmp_path, monkeypatch, "set-ollama-url", "http://x:1")

    assert _on_disk(app) == {**SHORTCUT, "ollama_url": "http://x:1"}
    assert _load(tmp_path).get_backend("developer_junior") == "codex"


def test_set_backend_to_default_value_is_written_explicitly(
    tmp_path, no_git, monkeypatch
):
    app = _project(tmp_path, {"backends": {"qa": "agy"}})

    _run(tmp_path, monkeypatch, "set-backend", "qa", "ollama")

    roles = ("qa_senior", "qa_middle", "qa_junior")
    assert _on_disk(app)["backends"] == {"qa": "agy", **dict.fromkeys(roles, "ollama")}
    reloaded = _load(tmp_path)
    assert [reloaded.get_backend(role) for role in roles] == ["ollama"] * 3


def test_weight_review_save_adds_only_changed_keys(tmp_path, no_git):
    app = _project(tmp_path, SHORTCUT)
    staged = json.loads(json.dumps(app.config))
    staged["worker_weights"]["rd"]["junior"] = 1.2
    staged["last_worker_weight_review"] = {"run_id": "r1", "adjustments": []}

    scoring._save_config(app, staged)

    assert _on_disk(app) == {
        **SHORTCUT,
        "worker_weights": {"rd": {"junior": 1.2}},
        "last_worker_weight_review": {"run_id": "r1", "adjustments": []},
    }
    assert app.config == staged
