"""config.json writes add only the changed keys to the owner's file as it is on disk."""

import json
import sys
import uuid
from copy import deepcopy
from unittest.mock import Mock

import pytest

from orchestrator import AgentOrchestrator
from orchestrator.backends import telemetry
from orchestrator.cli import main as orchestrator_main
from orchestrator.staff import scoring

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


def test_weights_set_writes_default_value_explicitly_and_keeps_shortcut(
    tmp_path, no_git, monkeypatch
):
    app = _project(tmp_path, SHORTCUT)

    _run(tmp_path, monkeypatch, "weights", "set", "rd", "junior", "1.0")

    assert _on_disk(app) == {**SHORTCUT, "worker_weights": {"rd": {"junior": 1.0}}}
    reloaded = _load(tmp_path)
    assert reloaded.get_backend("developer_junior") == "codex"
    assert scoring.get_weight(reloaded.config, "rd", "junior") == 1.0


def test_set_backend_single_role_to_default_keeps_shortcut(
    tmp_path, no_git, monkeypatch
):
    app = _project(tmp_path, SHORTCUT)

    _run(tmp_path, monkeypatch, "set-backend", "reviewer", "codex")

    assert _on_disk(app) == {
        "backends": {"developer": "codex", "reviewer": "codex"},
        "role_model_routes": {"reviewer": [["codex", "auto"]]},
    }
    reloaded = _load(tmp_path)
    assert reloaded.get_backend("developer_junior") == "codex"
    assert reloaded.get_backend("reviewer") == "codex"


def test_set_ollama_url_default_value_is_written_explicitly(
    tmp_path, no_git, monkeypatch
):
    app = _project(tmp_path, SHORTCUT)

    _run(tmp_path, monkeypatch, "set-ollama-url", "auto")

    assert _on_disk(app) == {**SHORTCUT, "ollama_url": "auto"}
    assert _load(tmp_path).get_backend("developer_junior") == "codex"


def test_missing_config_file_starts_from_empty_dict_for_scoring_and_cli(
    tmp_path, no_git, monkeypatch
):
    ai_dir = tmp_path / ".ai-company"
    ai_dir.mkdir()
    (ai_dir / "state.json").write_text(
        json.dumps({"state": "PLANNING"}), encoding="utf-8"
    )
    app = _load(tmp_path)
    assert not app.config_path.exists()

    updated = scoring.record_event(app, "rd", "junior", "ollama", None, 1.0)
    assert _on_disk(app) == {"worker_weights": {"rd": {"junior": updated}}}

    app.config_path.unlink()
    _run(tmp_path, monkeypatch, "weights", "set", "qa", "senior", "1.8")
    assert _on_disk(app) == {"worker_weights": {"qa": {"senior": 1.8}}}


def test_clamped_weight_no_change_event_keeps_minimal_disk_config(tmp_path, no_git):
    initial = {
        **SHORTCUT,
        "worker_weights": {"rd": {"junior": scoring.WEIGHT_MAX}},
    }
    app = _project(tmp_path, initial)

    updated = scoring.record_event(app, "rd", "junior", "ollama", None, 1.0)

    assert updated == scoring.WEIGHT_MAX
    assert _on_disk(app) == initial
    assert _load(tmp_path).get_backend("developer_junior") == "codex"


def test_corrupt_disk_config_propagates_on_scoring_and_leaves_memory_unchanged(
    tmp_path, no_git
):
    app = _project(tmp_path, SHORTCUT)
    before = deepcopy(app.config)
    app.config_path.write_text("{corrupt json", encoding="utf-8")

    with pytest.raises(json.JSONDecodeError):
        scoring.record_event(app, "rd", "junior", "ollama", None, 1.0)

    assert app.config == before
    assert app.config_path.read_text(encoding="utf-8") == "{corrupt json"


def _prepare_weight_review(app, monkeypatch, target_weight: float = 1.2):
    app.state["run_id"] = uuid.uuid4().hex
    monkeypatch.setattr(telemetry, "_token_count", lambda *args: (None, "offline"))
    telemetry.record_call(
        app,
        role="developer_junior",
        backend="ollama",
        model="offline-model",
        prompt="p",
        system_prompt=None,
        output="o",
        elapsed_seconds=0.01,
        error=None,
    )
    adjustment = {
        "role": "rd",
        "level": "junior",
        "weight": target_weight,
        "reason": "Completed the recorded call.",
        "evidence_ids": ["call:1"],
    }
    monkeypatch.setattr(
        app.manager,
        "call_manager",
        Mock(return_value=json.dumps({"adjustments": [adjustment]})),
    )


def test_manager_weight_review_keeps_shortcut_and_mid_run_owner_edit(
    tmp_path, no_git, monkeypatch
):
    app = _project(tmp_path, SHORTCUT)
    _prepare_weight_review(app, monkeypatch, target_weight=1.2)
    app.config_path.write_text(
        json.dumps(
            {
                "backends": {"developer": "codex", "reviewer": "agy"},
                "worker_weights": {"qa": {"senior": 2.0}},
            }
        ),
        encoding="utf-8",
    )

    app.manager._review_worker_weights("summary")

    disk = _on_disk(app)
    assert set(disk) == {"backends", "worker_weights", "last_worker_weight_review"}
    assert disk["backends"] == {"developer": "codex", "reviewer": "agy"}
    assert disk["worker_weights"] == {"qa": {"senior": 2.0}, "rd": {"junior": 1.2}}
    reloaded = _load(tmp_path)
    assert reloaded.get_backend("developer_junior") == "codex"
    assert reloaded.get_backend("reviewer") == "agy"


def test_manager_weight_review_corrupt_disk_config_commits_nothing(
    tmp_path, no_git, monkeypatch
):
    app = _project(tmp_path, SHORTCUT)
    _prepare_weight_review(app, monkeypatch, target_weight=1.2)
    before = deepcopy(app.config)
    app.config_path.write_text("{bad", encoding="utf-8")

    app.manager._review_worker_weights("summary")

    assert app.config == before
    assert app.config_path.read_text(encoding="utf-8") == "{bad"
    assert not app.final_report_path.exists()


def test_save_config_rejects_nan_leaving_memory_and_disk_unchanged(tmp_path, no_git):
    app = _project(tmp_path, SHORTCUT)
    before = deepcopy(app.config)
    raw_before = app.config_path.read_bytes()
    staged = deepcopy(app.config)
    staged["worker_weights"]["rd"]["junior"] = float("nan")

    with pytest.raises(ValueError):
        scoring._save_config(app, staged)

    assert app.config == before
    assert app.config_path.read_bytes() == raw_before


def test_staff_event_preserves_mid_run_sibling_weight_and_non_ascii_keys(
    tmp_path, no_git
):
    app = _project(tmp_path, SHORTCUT)
    app.config_path.write_text(
        json.dumps(
            {
                **SHORTCUT,
                "worker_weights": {"qa": {"senior": 2.2}},
                "owner_note": "中文設定",
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    updated = scoring.record_event(app, "rd", "junior", "ollama", None, 1.0)

    raw = app.config_path.read_text(encoding="utf-8")
    assert "中文設定" in raw
    assert json.loads(raw) == {
        **SHORTCUT,
        "worker_weights": {"qa": {"senior": 2.2}, "rd": {"junior": updated}},
        "owner_note": "中文設定",
    }
