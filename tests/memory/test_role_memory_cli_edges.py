"""Edge cases of `brain list` / `brain show` (role memory step 7) as the owner sees them."""

from unittest.mock import Mock

import pytest

from orchestrator.memory import brain, role_memory
from tests.memory.test_role_memory_cli import RUN, add_memory, run_cli


@pytest.fixture
def app(initialized_orchestrator, monkeypatch):
    monkeypatch.setattr(
        initialized_orchestrator, "cleanup_worktree", Mock(return_value=True)
    )
    initialized_orchestrator.state.update(run_id=RUN, run_attempt=1)
    return initialized_orchestrator


def test_brain_list_line_shows_counts_and_collapsed_content(app, monkeypatch, capsys):
    mid = add_memory(
        app,
        "qa",
        "lesson",
        "active",
        "  do\tthis\n\nfirst  ",
        injected_attempts=2,
        helped=1,
        not_helped=3,
    )

    code, out = run_cli(app, monkeypatch, capsys, "brain", "list")

    assert code == 0
    assert (
        f"#{mid} qa lesson active injected=2 helped=1 not_helped=3 do this first"
        in out.splitlines()
    )


def test_brain_list_kind_filter(app, monkeypatch, capsys):
    lesson = add_memory(app, "qa", "lesson", "active", "a lesson")
    decision = add_memory(app, "qa", "decision", "active", "a decision")

    code, out = run_cli(app, monkeypatch, capsys, "brain", "list", "--kind", "decision")

    assert code == 0
    assert f"#{decision} " in out and f"#{lesson} " not in out


def test_brain_list_role_all_matches_only_the_all_family(app, monkeypatch, capsys):
    shared = add_memory(app, "all", "lesson", "active", "shared")
    qa = add_memory(app, "qa", "lesson", "active", "qa only")

    code, out = run_cli(app, monkeypatch, capsys, "brain", "list", "--role", "all")

    assert code == 0
    assert f"#{shared} " in out and f"#{qa} " not in out


def test_brain_list_combines_filters(app, monkeypatch, capsys):
    hit = add_memory(app, "qa", "lesson", "trial", "hit")
    add_memory(app, "qa", "lesson", "active", "wrong status")
    add_memory(app, "developer", "lesson", "trial", "wrong family")
    add_memory(app, "qa", "decision", "trial", "wrong kind")

    code, out = run_cli(
        app,
        monkeypatch,
        capsys,
        "brain",
        "list",
        "--role",
        "qa",
        "--kind",
        "lesson",
        "--status",
        "trial",
    )

    assert code == 0
    assert out.strip().splitlines() == [
        f"#{hit} qa lesson trial injected=0 helped=0 not_helped=0 hit"
    ]


def test_brain_list_retired_filter_with_role_still_hides_nothing_else(
    app, monkeypatch, capsys
):
    gone_qa = add_memory(app, "qa", "lesson", "retired", "gone qa")
    gone_dev = add_memory(app, "developer", "lesson", "retired", "gone dev")

    code, out = run_cli(
        app, monkeypatch, capsys, "brain", "list", "--all", "--role", "qa"
    )

    assert code == 0
    assert f"#{gone_qa} " in out and f"#{gone_dev} " not in out


def test_brain_list_empty_and_only_retired_say_no_role_memories(
    app, monkeypatch, capsys
):
    code, out = run_cli(app, monkeypatch, capsys, "brain", "list")
    assert code == 0
    assert "No role memories." in out

    add_memory(app, "qa", "lesson", "retired", "gone")
    code, out = run_cli(app, monkeypatch, capsys, "brain", "list")
    assert code == 0
    assert "No role memories." in out
    assert "gone" not in out


def test_brain_list_role_value_is_not_spliced_into_sql(app, monkeypatch, capsys):
    mid = add_memory(app, "qa", "lesson", "active", "keep me")

    code, out = run_cli(
        app, monkeypatch, capsys, "brain", "list", "--role", "x' OR '1'='1"
    )

    assert code == 0
    assert f"#{mid} " not in out
    assert "No role memories." in out
    assert brain.read(app, "SELECT id FROM role_memories", ()) == [(mid,)]


def test_brain_list_rejects_unknown_kind(app, monkeypatch, capsys):
    with pytest.raises(SystemExit) as raised:
        run_cli(app, monkeypatch, capsys, "brain", "list", "--kind", "rumor")

    assert raised.value.code != 0


def test_brain_show_without_injections_or_reason_and_missing_seq(
    app, monkeypatch, capsys
):
    mid = add_memory(
        app, "qa", "lesson", "active", "full content kept", source_events="[424242]"
    )

    code, out = run_cli(app, monkeypatch, capsys, "brain", "show", str(mid))

    assert code == 0
    assert "full content kept" in out
    assert "seq 424242: missing" in out
    assert "Injections: none" in out
    retired_line = next(line for line in out.splitlines() if "etired" in line)
    assert retired_line.rstrip().endswith("-")


def test_brain_show_prints_whole_content_untruncated(app, monkeypatch, capsys):
    content = "start " + "y" * 200 + " ENDMARK"
    mid = add_memory(app, "qa", "lesson", "active", content)

    code, out = run_cli(app, monkeypatch, capsys, "brain", "show", str(mid))

    assert code == 0
    assert "ENDMARK" in out


def test_brain_show_non_list_json_source_events_printed_raw(app, monkeypatch, capsys):
    raw = '{"seq": 1}'
    mid = add_memory(app, "qa", "lesson", "active", "x", source_events=raw)

    code, out = run_cli(app, monkeypatch, capsys, "brain", "show", str(mid))

    assert code == 0
    assert raw in out


def test_brain_show_without_trigger_key_follows_family_after_first_seq(
    app, monkeypatch, capsys
):
    before = role_memory.record_event(app, "qa", "test_failed", key="before-key")
    first = role_memory.record_event(app, "qa", "test_failed", key="first-key")
    same_family = role_memory.record_event(app, "qa", "qa_rejected", key="later-qa")
    other_family = role_memory.record_event(app, "developer", "dev_error", key="dev-k")
    app.state.update(run_id="run-other")
    other_run = role_memory.record_event(app, "qa", "test_failed", key="other-run")
    app.state.update(run_id=RUN)
    mid = add_memory(app, "qa", "lesson", "active", "no trigger key")
    brain.write(
        app,
        "INSERT INTO memory_injections (ai_dir, run_id, attempt, memory_id, first_seq)"
        " VALUES (?, ?, ?, ?, ?)",
        (str(app.ai_dir), RUN, 1, mid, first),
    )

    code, out = run_cli(app, monkeypatch, capsys, "brain", "show", str(mid))

    assert code == 0
    assert f"{RUN}#1 injected after seq {first}" in out
    assert f"seq {same_family} qa_rejected later-qa" in out
    for seq in (before, first, other_family, other_run):
        assert f"seq {seq} " not in out
    assert "dev-k" not in out and "other-run" not in out


def test_brain_show_with_trigger_key_ignores_other_keys(app, monkeypatch, capsys):
    first = role_memory.record_event(app, "qa", "test_failed", key="K")
    other_key = role_memory.record_event(app, "qa", "test_failed", key="OTHER")
    same_key = role_memory.record_event(app, "developer", "dev_error", key="K")
    mid = add_memory(
        app, "qa", "lesson", "active", "keyed", trigger_key="K", source_events="[]"
    )
    brain.write(
        app,
        "INSERT INTO memory_injections (ai_dir, run_id, attempt, memory_id, first_seq)"
        " VALUES (?, ?, ?, ?, ?)",
        (str(app.ai_dir), RUN, 1, mid, first),
    )

    code, out = run_cli(app, monkeypatch, capsys, "brain", "show", str(mid))

    assert code == 0
    assert f"seq {same_key} dev_error K" in out
    assert f"seq {other_key} " not in out


def test_brain_show_rejects_non_integer_id(app, monkeypatch, capsys):
    with pytest.raises(SystemExit) as raised:
        run_cli(app, monkeypatch, capsys, "brain", "show", "abc")

    assert raised.value.code != 0
