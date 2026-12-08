"""Edge cases for the CHANGELOG entry sanitizer (issue #81)."""

from __future__ import annotations

from unittest.mock import Mock

import pytest


def _generate(app, monkeypatch, reply: str) -> str:
    monkeypatch.setattr(app, "call_agent", Mock(return_value=reply))
    return app.assistant.generate_changelog("summary", "diff")


@pytest.mark.parametrize(
    "reply",
    ["| model | calls |\n|---|---|\n| m | 1 |", "  | a | b |\n- after table"],
)
def test_table_only_reply_yields_no_entry(initialized_orchestrator, monkeypatch, reply):
    assert _generate(initialized_orchestrator, monkeypatch, reply) == ""


@pytest.mark.parametrize("marker", ["#", "##"])
def test_second_top_level_section_is_cut_after_plain_bullets(
    initialized_orchestrator, monkeypatch, marker
):
    reply = f"\n- Fixed foo.\n\n{marker} Delivery Report\n- noise"
    result = _generate(initialized_orchestrator, monkeypatch, reply)
    assert result == "- Fixed foo."


def test_resolved_paths_are_relativized_when_workspace_is_a_symlink(
    initialized_orchestrator, monkeypatch, tmp_path
):
    app = initialized_orchestrator
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    try:
        link.symlink_to(real, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks are not available")
    monkeypatch.setattr(app, "workspace", link)
    reply = f"- Changed {real.resolve()}/a.py and {link}/b.py"
    assert _generate(app, monkeypatch, reply) == "- Changed a.py and b.py"


def test_warns_only_when_the_reply_was_altered(
    initialized_orchestrator, monkeypatch, capsys
):
    app = initialized_orchestrator
    capsys.readouterr()
    _generate(app, monkeypatch, "## Fix\n- Done.  \n")
    assert "CHANGELOG reply" not in capsys.readouterr().out
    _generate(app, monkeypatch, "- Done.\n| a |")
    assert "CHANGELOG reply" in capsys.readouterr().out


def test_leading_headings_do_not_drop_the_entry(initialized_orchestrator, monkeypatch):
    reply = "# Changelog\n\n## [Unreleased]\n### Fixed\n- foo\n\n## Delivery Report\n- noise"
    result = _generate(initialized_orchestrator, monkeypatch, reply)
    assert result == "# Changelog\n\n## [Unreleased]\n### Fixed\n- foo"


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        ("```\n# x\n| y |\n```", "```\n# x\n| y |\n```"),
        ("- Fixed.\n```\n" + "line\n" * 60, "- Fixed.\n```\n" + "line\n" * 38 + "```"),
    ],
)
def test_fenced_code_is_kept_whole_and_closed(
    initialized_orchestrator, monkeypatch, reply, expected
):
    assert _generate(initialized_orchestrator, monkeypatch, reply) == expected
