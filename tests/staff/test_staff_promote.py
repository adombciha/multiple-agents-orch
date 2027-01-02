"""`staff promote`, `staff revert` and `staff report` (staff promotion step 2)."""

import json
import sys
import time

import pytest

from orchestrator.backends import ollama_client
from orchestrator.cli import main as orchestrator_main
from orchestrator.memory import brain
from orchestrator.staff import scoring, staff

MODEL = "granite4.2:8b"
SENIOR = "developer_senior"
MIDDLE = "developer_middle"


@pytest.fixture
def app(initialized_orchestrator, monkeypatch):
    mock_ollama(monkeypatch, installed={MODEL}, chat={MODEL: {}})
    return initialized_orchestrator


def mock_ollama(monkeypatch, *, installed, chat):
    monkeypatch.setattr(
        ollama_client, "discover_installed_ollama_models", lambda *a, **k: installed
    )
    monkeypatch.setattr(
        ollama_client, "discover_ollama_chat_models", lambda *a, **k: chat
    )


def run_cli(app, monkeypatch, capsys, *argv):
    app.save_state()
    monkeypatch.chdir(app.workspace)
    monkeypatch.setattr(sys, "argv", ["orchestrator.py", *argv])
    code = orchestrator_main.main() or 0
    return code, capsys.readouterr().out


@pytest.fixture
def cli(app, monkeypatch, capsys):
    def run(*argv):
        return run_cli(app, monkeypatch, capsys, *argv)

    return run


def read_config(app):
    return json.loads(app.config_path.read_text(encoding="utf-8"))


def rows(app):
    return brain.read(app, "SELECT * FROM staff_promotions ORDER BY id")


def promote(cli, role=SENIOR):
    code, out = cli("staff", "promote", role, "--model", MODEL)
    assert code == 0, out
    return out


def test_promote_rewrites_all_routing_keys_for_the_role(app, cli):
    original_routes = read_config(app)["role_model_routes"][SENIOR]
    agy_route = next(route for route in original_routes if route[0] == "agy")

    out = promote(cli)

    config = read_config(app)
    assert config["backends"][SENIOR] == "ollama"
    assert config["role_model_backends"][SENIOR] == "ollama"
    assert config["role_model_tiers"][SENIOR] == [MODEL]
    assert config["role_model_routes"][SENIOR][0] == ["ollama", MODEL]
    assert agy_route in config["role_model_routes"][SENIOR]
    assert SENIOR in config["fixed_route_order"]
    app.load_config_and_state()
    assert app.get_backend(SENIOR) == "ollama"
    promotion_id = rows(app)[0][0]
    assert f"#{promotion_id}" in out
    assert f"staff revert {promotion_id}" in out


def test_promote_records_before_and_from_role(app, cli):
    expected_before = staff.snapshot(app.config_path, SENIOR)

    promote(cli)

    [row] = rows(app)
    _, ai_dir, role, model, from_role, before, after, applied_at, reverted_at = row
    assert (ai_dir, role, model) == (str(app.ai_dir), SENIOR, MODEL)
    assert from_role == MIDDLE
    assert json.loads(before) == expected_before
    assert json.loads(after) == staff.snapshot(app.config_path, SENIOR)
    assert applied_at > 0
    assert reverted_at is None


def test_promote_then_revert_restores_parsed_json(app, cli):
    original = {"backends": {"developer": "agy"}, "ollama_url": "http://localhost:1"}
    app.config_path.write_text(json.dumps(original), encoding="utf-8")

    promote(cli)
    code, out = cli("staff", "revert", str(rows(app)[0][0]))

    assert code == 0, out
    assert read_config(app) == original
    app.load_config_and_state()
    assert app.get_backend(SENIOR) == "agy"


def test_reverting_one_promotion_keeps_the_other(app, cli):
    promote(cli, SENIOR)
    promote(cli, MIDDLE)
    middle = staff.snapshot(app.config_path, MIDDLE)

    code, out = cli("staff", "revert", str(rows(app)[0][0]))

    assert code == 0, out
    assert staff.snapshot(app.config_path, MIDDLE) == middle
    assert read_config(app)["fixed_route_order"] == [MIDDLE]


def test_promote_db_write_failure_leaves_config_unchanged(app, cli, monkeypatch):
    before = app.config_path.read_bytes()
    monkeypatch.setattr(brain, "write", lambda *a, **k: None)

    code, _ = cli("staff", "promote", SENIOR, "--model", MODEL)

    assert code == 1
    assert app.config_path.read_bytes() == before


def test_promote_config_write_failure_deletes_the_row(app, cli, monkeypatch):
    before = app.config_path.read_bytes()

    def fail(*args):
        raise OSError("disk full")

    monkeypatch.setattr(scoring, "restore_config_keys", fail)

    code, out = cli("staff", "promote", SENIOR, "--model", MODEL)

    assert code == 1
    assert "disk full" in out
    assert rows(app) == []
    assert app.config_path.read_bytes() == before


def test_promote_rejects_uninstalled_model(app, cli, monkeypatch):
    mock_ollama(monkeypatch, installed={"other:1b"}, chat={})
    before = app.config_path.read_bytes()

    code, out = cli("staff", "promote", SENIOR, "--model", MODEL)

    assert code == 1
    assert "Cannot reach Ollama" not in out
    assert app.config_path.read_bytes() == before


def test_promote_reports_unreachable_ollama(app, cli, monkeypatch):
    mock_ollama(monkeypatch, installed=set(), chat={})

    code, out = cli("staff", "promote", SENIOR, "--model", MODEL)

    assert code == 1
    assert "Cannot reach Ollama" in out


def test_promote_refuses_second_active_promotion(app, cli):
    promote(cli)
    promotion_id = rows(app)[0][0]

    code, out = cli("staff", "promote", SENIOR, "--model", MODEL)

    assert code == 1
    assert f"#{promotion_id}" in out
    assert len(rows(app)) == 1


def test_promote_already_ollama_warns_and_applies(app, cli):
    config = read_config(app)
    config["backends"][SENIOR] = "ollama"
    app.config_path.write_text(json.dumps(config), encoding="utf-8")

    out = promote(cli)

    assert "already staffed by ollama" in out
    assert read_config(app)["role_model_tiers"][SENIOR] == [MODEL]


def test_revert_restores_and_sets_reverted_at(app, cli):
    original = read_config(app)
    promote(cli)

    code, out = cli("staff", "revert", str(rows(app)[0][0]))

    assert code == 0, out
    assert read_config(app) == original
    assert rows(app)[0][-1] is not None


def test_revert_refuses_after_set_backend_until_force(app, cli):
    original = staff.snapshot(app.config_path, SENIOR)
    promote(cli)
    promotion_id = str(rows(app)[0][0])
    assert cli("set-backend", "developer", "agy")[0] == 0
    changed = app.config_path.read_bytes()

    code, out = cli("staff", "revert", promotion_id)

    assert code == 1
    assert "role_model_routes" in out
    assert "--force" in out
    assert app.config_path.read_bytes() == changed

    code, out = cli("staff", "revert", promotion_id, "--force")

    assert code == 0, out
    assert staff.snapshot(app.config_path, SENIOR) == original
    # set-backend also moved the other levels; revert only restores this one.
    assert read_config(app)["backends"][MIDDLE] == "agy"


@pytest.mark.parametrize("force", [True, False])
def test_revert_rejects_unknown_reverted_or_other_branch_ids(app, cli, force):
    extra = ["--force"] if force else []
    promote(cli)
    reverted = rows(app)[0][0]
    assert cli("staff", "revert", str(reverted))[0] == 0
    snapshot = json.dumps(staff.snapshot(app.config_path, SENIOR))
    other = brain.write(
        app,
        "INSERT INTO staff_promotions (ai_dir, role, model, from_role,"
        " config_before, config_after, applied_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
        ("/other", SENIOR, MODEL, MIDDLE, snapshot, snapshot, time.time()),
    )
    before = app.config_path.read_bytes()

    for promotion_id in (999, reverted, other):
        assert cli("staff", "revert", str(promotion_id), *extra)[0] == 1

    assert app.config_path.read_bytes() == before


def test_revert_reverted_at_failure_puts_config_after_back(app, cli, monkeypatch):
    promote(cli)
    promoted = read_config(app)
    real_write = brain.write

    def write(orchestrator, sql, params=()):
        if sql.startswith("UPDATE staff_promotions"):
            return None
        return real_write(orchestrator, sql, params)

    monkeypatch.setattr(brain, "write", write)

    code, _ = cli("staff", "revert", str(rows(app)[0][0]))

    assert code == 1
    assert read_config(app) == promoted
    assert rows(app)[0][-1] is None


def test_forced_revert_failure_keeps_the_owner_edits(app, cli, monkeypatch):
    promote(cli)
    assert cli("set-backend", "developer", "agy")[0] == 0
    edited = read_config(app)
    monkeypatch.setattr(brain, "write", lambda *a, **k: None)

    code, _ = cli("staff", "revert", str(rows(app)[0][0]), "--force")

    assert code == 1
    assert read_config(app) == edited


@pytest.mark.parametrize(
    "argv",
    [
        ("staff", "report"),
        ("staff", "promote", SENIOR, "--model", MODEL),
        ("staff", "revert", "1"),
    ],
)
def test_unreadable_promotions_table_is_a_failure(app, cli, argv):
    # A renamed column survives _connect's CREATE TABLE IF NOT EXISTS.
    brain.write(app, "ALTER TABLE staff_promotions RENAME COLUMN role TO broken")
    before = app.config_path.read_bytes()

    code, out = cli(*argv)

    assert code == 1
    assert "read failed" in out
    assert app.config_path.read_bytes() == before


def test_promote_reviewer_rejected_by_argparse(cli):
    with pytest.raises(SystemExit) as error:
        cli("staff", "promote", "reviewer", "--model", MODEL)

    assert error.value.code == 2


def test_staff_report_lists_and_empty(app, cli):
    code, out = cli("staff", "report")
    assert code == 0
    assert "No staff promotions recorded." in out

    promote(cli)
    promotion_id = rows(app)[0][0]
    code, out = cli("staff", "report")

    assert code == 0
    for text in (f"#{promotion_id} ", str(app.ai_dir), SENIOR, MODEL, "active"):
        assert text in out

    assert cli("staff", "revert", str(promotion_id))[0] == 0
    assert "reverted " in cli("staff", "report")[1]


def test_staff_without_subcommand_returns_1(cli):
    code, out = cli("staff")

    assert code == 1
    assert "report, promote or revert" in out
