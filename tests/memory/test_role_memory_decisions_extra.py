"""Edge cases of owner decisions (role memory step 8) that the main test file leaves open."""

import sqlite3
import time
from unittest.mock import Mock

import pytest

from orchestrator.memory import brain, memory_inject, role_memory
from orchestrator.roles.base_agent import PONYTAIL_PROMPT
from tests.memory.test_role_memory_decisions import RUN, cli, plan_pause, remember, rows


@pytest.fixture
def app(initialized_orchestrator, monkeypatch):
    monkeypatch.setattr(
        initialized_orchestrator, "cleanup_worktree", Mock(return_value=True)
    )
    initialized_orchestrator.state.update(run_id=RUN, run_attempt=1)
    return initialized_orchestrator


# "[ROLE_MEMORY]\n決定：\n- " + text + "\n[/ROLE_MEMORY]" is 35 characters plus the text.
_BLOCK_OVERHEAD = len(memory_inject.render_block(["x"], [], [])) - 1


def routed_system_prompt(app, monkeypatch, role, backend, system_prompt="sys"):
    app.config["role_model_routes"][role] = [[backend, "m"]]
    routed = Mock(return_value="ok")
    monkeypatch.setattr(app, "call_role_model_routes", routed)
    app.call_agent(role, "p", system_prompt)
    routed.assert_called_once()
    return routed.call_args.args[2]


@pytest.mark.parametrize("backend", ["ollama", "agy", "gpt", "codex"])
def test_every_backend_gets_the_exact_decision_block(app, monkeypatch, backend):
    assert remember(app, monkeypatch, "all", "Be terse") == 0
    assert remember(app, monkeypatch, "reviewer", "Cite file:line") == 0

    prompt = routed_system_prompt(app, monkeypatch, "reviewer", backend)

    assert prompt == (
        "sys\n\n[ROLE_MEMORY]\n決定：\n- Be terse\n- Cite file:line\n[/ROLE_MEMORY]"
    )


def test_family_decision_stays_inside_its_family(app, monkeypatch):
    assert remember(app, monkeypatch, "developer", "Write small diffs") == 0

    for role in ("developer_junior", "developer_middle", "developer_senior"):
        assert "Write small diffs" in routed_system_prompt(
            app, monkeypatch, role, "codex"
        )
    for role in ("qa_senior", "reviewer", "manager"):
        assert "Write small diffs" not in routed_system_prompt(
            app, monkeypatch, role, "codex"
        )


def test_none_system_prompt_gets_just_the_block(app, monkeypatch):
    assert remember(app, monkeypatch, "qa", "Run the tests") == 0

    prompt = routed_system_prompt(app, monkeypatch, "qa_junior", "codex", None)

    assert prompt == "[ROLE_MEMORY]\n決定：\n- Run the tests\n[/ROLE_MEMORY]"


def test_no_decisions_leaves_the_prompt_untouched(app, monkeypatch):
    assert routed_system_prompt(app, monkeypatch, "reviewer", "codex") == "sys"
    assert routed_system_prompt(app, monkeypatch, "qa_junior", "codex", None) is None


def test_ponytail_comes_before_the_decision_block(app, monkeypatch):
    assert remember(app, monkeypatch, "reviewer", "Cite file:line") == 0
    app.config["use_ponytail"] = True

    prompt = routed_system_prompt(app, monkeypatch, "reviewer", "codex")

    assert prompt.startswith("sys" + PONYTAIL_PROMPT)
    assert prompt.endswith("- Cite file:line\n[/ROLE_MEMORY]")


def test_brain_read_failure_lets_the_call_go_ahead_without_memory(
    app, monkeypatch, capsys
):
    assert remember(app, monkeypatch, "reviewer", "Cite file:line") == 0
    monkeypatch.setattr(
        brain, "_connect", Mock(side_effect=sqlite3.OperationalError("disk I/O error"))
    )
    capsys.readouterr()

    prompt = routed_system_prompt(app, monkeypatch, "reviewer", "codex")

    assert prompt == "sys"
    assert "disk I/O error" in capsys.readouterr().out


def test_forgotten_decision_is_no_longer_injected(app, monkeypatch):
    assert remember(app, monkeypatch, "reviewer", "Cite file:line") == 0
    mem_id = rows(app)[0][0]

    assert cli(app, monkeypatch, "brain", "forget", str(mem_id)) == 0

    assert routed_system_prompt(app, monkeypatch, "reviewer", "codex") == "sys"


def test_forget_unknown_id_fails(app, monkeypatch):
    assert cli(app, monkeypatch, "brain", "forget", "42") == 1


def test_budget_boundary_is_inclusive(app, monkeypatch):
    app.config["role_model_routes"]["developer_senior"] = [["ollama", "m"]]
    limit = memory_inject.MEMORY_CHAR_BUDGET["ollama"]

    assert (
        remember(app, monkeypatch, "developer", "a" * (limit - _BLOCK_OVERHEAD + 1))
        == 1
    )
    assert remember(app, monkeypatch, "developer", "a" * (limit - _BLOCK_OVERHEAD)) == 0
    assert len(rows(app)) == 1


def test_budget_counts_existing_family_and_all_decisions(app, monkeypatch):
    app.config["role_model_routes"]["developer_senior"] = [["ollama", "m"]]
    assert remember(app, monkeypatch, "all", "b" * 900) == 0
    assert remember(app, monkeypatch, "developer", "c" * 900) == 0

    assert remember(app, monkeypatch, "developer", "d" * 300) == 1
    assert remember(app, monkeypatch, "qa", "d" * 300) == 0
    assert [row[1] for row in rows(app)] == ["all", "developer", "qa"]


def test_expertise_skips_the_budget_and_is_not_injected(app, monkeypatch):
    app.config["role_model_routes"]["developer_senior"] = [["ollama", "m"]]
    text = "e" * 2100

    code = cli(
        app,
        monkeypatch,
        "brain",
        "remember",
        "--role",
        "developer",
        "--kind",
        "expertise",
        text,
    )

    assert code == 0
    assert brain.read(
        app, "SELECT family, kind, source, status FROM role_memories"
    ) == [("developer", "expertise", "owner", "active")]
    assert text not in routed_system_prompt(
        app, monkeypatch, "developer_senior", "codex"
    )


def test_replace_of_expertise_skips_the_budget(app, monkeypatch):
    app.config["role_model_routes"]["developer_senior"] = [["ollama", "m"]]
    cli(
        app,
        monkeypatch,
        "brain",
        "remember",
        "--role",
        "developer",
        "--kind",
        "expertise",
        "x",
    )
    mem_id = str(rows(app)[0][0])

    assert (
        cli(app, monkeypatch, "brain", "remember", "--replace", mem_id, "f" * 2100) == 0
    )
    assert rows(app)[0][2] == "f" * 2100


def test_replace_cannot_combine_with_kind(app, monkeypatch):
    remember(app, monkeypatch, "qa", "old")
    mem_id = str(rows(app)[0][0])

    code = cli(
        app,
        monkeypatch,
        "brain",
        "remember",
        "--replace",
        mem_id,
        "--kind",
        "decision",
        "new",
    )

    assert code == 1
    assert rows(app)[0][2] == "old"


def test_role_must_be_a_family_not_a_leveled_role(app, monkeypatch):
    assert remember(app, monkeypatch, "developer_senior", "x") == 1
    assert remember(app, monkeypatch, "assistant", "x") == 1
    assert rows(app) == []


def test_route_family_outside_the_defaults_is_accepted(app, monkeypatch):
    app.config["role_model_routes"]["uiux"] = [["codex", "m"]]

    assert remember(app, monkeypatch, "uiux", "Use the design tokens") == 0
    assert "Use the design tokens" in routed_system_prompt(
        app, monkeypatch, "uiux", "codex"
    )


def test_text_is_stripped_before_saving(app, monkeypatch):
    assert remember(app, monkeypatch, "qa", "  keep it  ") == 0
    assert rows(app)[0][2] == "keep it"


def test_failed_write_is_reported_as_failure(app, monkeypatch, capsys):
    monkeypatch.setattr(brain, "write", Mock(return_value=None))

    assert remember(app, monkeypatch, "qa", "keep it") == 1
    assert "Could not save" in capsys.readouterr().out


def _fts_ids(app, term):
    return [
        row[0]
        for row in brain.read(
            app,
            "SELECT rowid FROM role_memories_fts WHERE role_memories_fts MATCH ?",
            (f'"{term}"',),
        )
    ]


def test_fts_index_follows_remember_replace_and_forget(app, monkeypatch):
    if not brain.trigram_available(app):
        pytest.skip("SQLite without the trigram tokenizer")
    assert remember(app, monkeypatch, "qa", "alpha decision") == 0
    mem_id = rows(app)[0][0]
    assert _fts_ids(app, "alpha") == [mem_id]

    cli(
        app,
        monkeypatch,
        "brain",
        "remember",
        "--replace",
        str(mem_id),
        "omega decision",
    )
    assert _fts_ids(app, "alpha") == []
    assert _fts_ids(app, "omega") == [mem_id]

    assert cli(app, monkeypatch, "brain", "forget", str(mem_id)) == 0
    assert _fts_ids(app, "omega") == []


def test_review_revise_without_remember_saves_nothing(app, monkeypatch):
    plan_pause(app)

    assert cli(app, monkeypatch, "review", "revise", "--reason", "Smaller plan") == 0

    assert rows(app) == []


def test_review_remember_write_failure_returns_1_after_applying(
    app, monkeypatch, capsys
):
    plan_pause(app)
    monkeypatch.setattr(memory_inject, "write_owner_memory", Mock(return_value=None))

    code = cli(
        app, monkeypatch, "review", "revise", "--reason", "Smaller", "--remember"
    )

    assert code == 1
    assert app.state["state"] == "DEVELOPING_PLAN"
    out = capsys.readouterr().out
    assert "not saved" in out and "brain remember --role manager" in out


def test_review_remember_decision_reaches_the_manager(app, monkeypatch):
    plan_pause(app)
    cli(
        app,
        monkeypatch,
        "review",
        "revise",
        "--reason",
        "Keep plans small",
        "--remember",
    )

    assert "Keep plans small" in routed_system_prompt(
        app, monkeypatch, "manager", "codex"
    )


def test_record_outcome_ignores_non_decision_memories(app, monkeypatch):
    now = time.time()
    brain.write(
        app,
        "INSERT INTO role_memories (family, kind, content, status, source, created_at,"
        " updated_at) VALUES ('qa', 'lesson', 'a lesson', 'active', 'learned', ?, ?)",
        (now, now),
    )
    assert remember(app, monkeypatch, "qa", "one") == 0
    decision_id = [row[0] for row in rows(app) if row[2] == "one"]

    role_memory.record_outcome(app, app.state, "reset")

    stored = brain.read(app, "SELECT decision_ids FROM attempts")
    assert stored == [(str(decision_id),)]
