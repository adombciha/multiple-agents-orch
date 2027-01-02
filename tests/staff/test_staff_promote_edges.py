"""Edge cases of `staff promote/revert/report` the step-2 tests leave open."""

import json
import sys
import time
from argparse import Namespace

import pytest

from orchestrator.backends import ollama_client
from orchestrator.cli import main as orchestrator_main
from orchestrator.cli import staff_cli
from orchestrator.core.runlock import RunLock
from orchestrator.memory import brain
from orchestrator.staff import scoring, staff

MODEL = "granite4.2:8b"
SENIOR = "developer_senior"
MIDDLE = "developer_middle"


@pytest.fixture
def discovery_calls(monkeypatch):
    calls = []

    def installed(*args, **kwargs):
        calls.append(("installed", kwargs))
        return {MODEL}

    def chat(*args, **kwargs):
        calls.append(("chat", kwargs))
        return {MODEL: {}}

    monkeypatch.setattr(ollama_client, "discover_installed_ollama_models", installed)
    monkeypatch.setattr(ollama_client, "discover_ollama_chat_models", chat)
    return calls


@pytest.fixture
def app(initialized_orchestrator, discovery_calls):
    return initialized_orchestrator


@pytest.fixture
def cli(app, monkeypatch, capsys):
    def run(*argv, save=True):
        if save:  # save_state takes the run lock itself
            app.save_state()
        monkeypatch.chdir(app.workspace)
        monkeypatch.setattr(sys, "argv", ["orchestrator.py", *argv])
        code = orchestrator_main.main() or 0
        return code, capsys.readouterr().out

    return run


def read_config(app):
    return json.loads(app.config_path.read_text(encoding="utf-8"))


def write_config(app, config):
    app.config_path.write_text(json.dumps(config), encoding="utf-8")


def rows(app):
    return brain.read(app, "SELECT * FROM staff_promotions ORDER BY id")


def promote(cli, role=SENIOR):
    code, out = cli("staff", "promote", role, "--model", MODEL)
    assert code == 0, out
    return out


def test_promote_checks_ollama_freshly_for_the_named_model(app, cli, discovery_calls):
    promote(cli)

    kinds = [kind for kind, _ in discovery_calls]
    assert kinds == ["installed", "chat"]
    assert all(kwargs.get("force_refresh") is True for _, kwargs in discovery_calls)
    assert list(discovery_calls[1][1].get("only")) == [MODEL]


@pytest.mark.parametrize(
    ("installed", "chat"),
    [(set(), {}), ({"other:1b"}, {}), ({MODEL}, {"other:1b": {}})],
    ids=["unreachable", "not-installed", "cannot-chat"],
)
def test_failed_ollama_check_records_nothing(app, cli, monkeypatch, installed, chat):
    monkeypatch.setattr(
        ollama_client, "discover_installed_ollama_models", lambda *a, **k: installed
    )
    monkeypatch.setattr(
        ollama_client, "discover_ollama_chat_models", lambda *a, **k: chat
    )
    before = app.config_path.read_bytes()

    code, out = cli("staff", "promote", SENIOR, "--model", MODEL)

    assert code == 1
    assert MODEL in out or "Cannot reach Ollama" in out
    assert rows(app) == []
    assert app.config_path.read_bytes() == before


def test_promote_drops_old_ollama_routes_and_keeps_cloud_routes_in_order(app, cli):
    config = read_config(app)
    config["role_model_routes"][SENIOR] = [
        ["codex", "auto"],
        ["ollama", "old:3b"],
        ["agy", "auto:gemini-neon-medium"],
    ]
    write_config(app, config)

    promote(cli)

    assert read_config(app)["role_model_routes"][SENIOR] == [
        ["ollama", MODEL],
        ["codex", "auto"],
        ["agy", "auto:gemini-neon-medium"],
    ]


def test_promote_touches_only_the_promoted_role(app, cli):
    original = read_config(app)

    promote(cli, MIDDLE)

    config = read_config(app)
    for key in scoring.ROUTING_KEYS:
        for role, value in original.get(key, {}).items():
            if role != MIDDLE:
                assert config[key][role] == value, (key, role)
    other = {k: v for k, v in original.items() if k not in staff.CONFIG_KEYS}
    assert {k: config[k] for k in other} == other
    assert config["fixed_route_order"] == [*original["fixed_route_order"], MIDDLE]
    assert rows(app)[0][4] == "developer_junior"


def test_revert_keeps_a_role_that_was_already_in_fixed_route_order(app, cli):
    config = read_config(app)
    config["fixed_route_order"] = ["reviewer", SENIOR]
    write_config(app, config)

    promote(cli)
    assert read_config(app)["fixed_route_order"] == ["reviewer", SENIOR]
    code, out = cli("staff", "revert", str(rows(app)[0][0]))

    assert code == 0, out
    assert read_config(app) == config


def test_revert_keeps_an_existing_empty_fixed_route_order(app, cli):
    config = read_config(app)
    config["fixed_route_order"] = []
    write_config(app, config)

    promote(cli)
    code, out = cli("staff", "revert", str(rows(app)[0][0]))

    assert code == 0, out
    assert read_config(app)["fixed_route_order"] == []


def test_revert_keeps_owner_edits_to_other_roles(app, cli):
    promote(cli)
    config = read_config(app)
    config["backends"]["reviewer"] = "agy"
    config["role_model_tiers"]["reviewer"] = ["edited"]
    write_config(app, config)

    code, out = cli("staff", "revert", str(rows(app)[0][0]))

    assert code == 0, out
    reverted = read_config(app)
    assert reverted["backends"]["reviewer"] == "agy"
    assert reverted["role_model_tiers"]["reviewer"] == ["edited"]
    assert reverted["backends"][SENIOR] != "ollama"


def test_refused_revert_shows_both_values_and_keeps_the_row_active(app, cli):
    promote(cli)
    promotion_id = rows(app)[0][0]
    assert cli("set-backend", "developer", "agy")[0] == 0

    code, out = cli("staff", "revert", str(promotion_id))

    assert code == 1
    backends_line = next(line for line in out.splitlines() if "backends" in line)
    assert "agy" in backends_line and "ollama" in backends_line
    assert rows(app)[0][-1] is None


def test_role_can_be_promoted_again_after_revert(app, cli):
    promote(cli)
    assert cli("staff", "revert", str(rows(app)[0][0]))[0] == 0

    promote(cli)

    first, second = rows(app)
    assert first[-1] is not None and second[-1] is None
    assert read_config(app)["role_model_tiers"][SENIOR] == [MODEL]


def test_promote_treats_row_id_zero_as_success(app, cli, monkeypatch):
    real_write = brain.write

    def write(orchestrator, sql, params=()):
        result = real_write(orchestrator, sql, params)
        return 0 if result is not None and sql.startswith("INSERT") else result

    monkeypatch.setattr(brain, "write", write)

    out = promote(cli)

    assert "#0" in out
    assert read_config(app)["role_model_tiers"][SENIOR] == [MODEL]


def test_promote_with_corrupt_config_records_nothing(app, capsys):
    app.config_path.write_text("{not json", encoding="utf-8")
    args = Namespace(role=SENIOR, model=MODEL)

    assert staff_cli.promote(app, args) == 1

    assert rows(app) == []
    assert app.config_path.read_text(encoding="utf-8") == "{not json"


def test_revert_with_corrupt_config_keeps_the_row_active(app, cli):
    promote(cli)
    promotion_id = rows(app)[0][0]
    app.config_path.write_text("{not json", encoding="utf-8")

    for force in (False, True):
        assert staff_cli.revert(app, Namespace(id=promotion_id, force=force)) == 1

    assert rows(app)[0][-1] is None
    assert app.config_path.read_text(encoding="utf-8") == "{not json"


def test_report_lists_newest_first_including_other_dirs(app, cli):
    promote(cli)
    snapshot = json.dumps(staff.snapshot(app.config_path, SENIOR))
    other = brain.write(
        app,
        "INSERT INTO staff_promotions (ai_dir, role, model, from_role,"
        " config_before, config_after, applied_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            "/other",
            MIDDLE,
            "other:1b",
            "developer_junior",
            snapshot,
            snapshot,
            time.time(),
        ),
    )

    code, out = cli("staff", "report")

    assert code == 0
    assert out.index(f"#{other} ") < out.index(f"#{rows(app)[0][0]} ")
    assert "/other" in out and "other:1b" in out


@pytest.mark.parametrize(
    "argv",
    [("staff", "promote", SENIOR, "--model", MODEL), ("staff", "revert", "1")],
    ids=["promote", "revert"],
)
def test_promote_and_revert_wait_for_no_other_command(app, cli, argv):
    before = app.config_path.read_bytes()

    with RunLock(app.ai_dir, "run"):
        code, out = cli(*argv, save=False)

    assert code == 1
    assert "Another command is running" in out
    assert rows(app) == []
    assert app.config_path.read_bytes() == before


def test_report_does_not_take_the_run_lock(app, cli):
    with RunLock(app.ai_dir, "run"):
        code, out = cli("staff", "report", save=False)

    assert code == 0, out
    assert "No staff promotions recorded." in out


@pytest.mark.parametrize(
    "argv",
    [
        ("staff", "report"),
        ("staff", "promote", SENIOR, "--model", MODEL),
        ("staff", "revert", "1"),
        ("staff",),
    ],
    ids=["report", "promote", "revert", "bare"],
)
def test_staff_outside_a_project_exits_1(
    tmp_path, monkeypatch, capsys, discovery_calls, argv
):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", ["orchestrator.py", *argv])

    assert orchestrator_main.main() == 1

    assert "Project not initialized" in capsys.readouterr().out
    assert discovery_calls == []
    assert not (tmp_path / "brain.db").exists()


def test_restore_config_keys_propagates_corrupt_json(tmp_path):
    path = tmp_path / "config.json"
    path.write_text("{not json", encoding="utf-8")
    values = dict.fromkeys(scoring.ROUTING_KEYS, {"absent": True})

    with pytest.raises(ValueError):
        scoring.restore_config_keys(
            path, SENIOR, {**values, "fixed_route_order": False, "present_keys": []}
        )

    assert path.read_text(encoding="utf-8") == "{not json"


def test_restore_config_keys_removes_only_the_role(tmp_path):
    path = tmp_path / "config.json"
    data = {
        "backends": {SENIOR: "ollama", "reviewer": "agy"},
        "role_model_tiers": {SENIOR: [MODEL]},
        "fixed_route_order": [SENIOR, "reviewer"],
        "ollama_url": "http://x",
    }
    path.write_text(json.dumps(data), encoding="utf-8")
    values = dict.fromkeys(scoring.ROUTING_KEYS, {"absent": True})

    scoring.restore_config_keys(
        path,
        SENIOR,
        {**values, "fixed_route_order": False, "present_keys": ["backends"]},
    )

    assert json.loads(path.read_text(encoding="utf-8")) == {
        "backends": {"reviewer": "agy"},
        "fixed_route_order": ["reviewer"],
        "ollama_url": "http://x",
    }
