from __future__ import annotations

from types import SimpleNamespace

import pytest

from orchestrator.core import delivery
from orchestrator.core.changelog import write_entry
from test_changelog_line_placement import _prepare_manager

BASE_CHANGELOG = (
    "# Changelog\n\n"
    "## [Unreleased]\n\n"
    "### Fixed\n\n"
    "- Older fix\n\n"
    "## [0.1.0]\n\n"
    "- First release\n"
)


def _stand_in(tmp_path, run_id: str | None = "R1", **extra):
    state = {} if run_id is None else {"run_id": run_id}
    return SimpleNamespace(state=state, agent_workspace=lambda: tmp_path, **extra)


def test_changelog_entry_returns_only_this_runs_line(tmp_path):
    path = tmp_path / "CHANGELOG.md"
    path.write_text(BASE_CHANGELOG, encoding="utf-8")
    write_entry(path, "Fixed the login timeout.", "<!-- ai-company-run: R1 -->")

    entry = delivery._changelog_entry(_stand_in(tmp_path, "R1"))

    assert entry == "- Fixed the login timeout."
    assert "Older fix" not in entry
    assert "0.1.0" not in entry


def test_changelog_entry_ignores_other_runs_lines(tmp_path):
    path = tmp_path / "CHANGELOG.md"
    path.write_text(BASE_CHANGELOG, encoding="utf-8")
    write_entry(path, "Fixed the cache key.", "<!-- ai-company-run: R0 -->")
    write_entry(path, "Fixed the login timeout.", "<!-- ai-company-run: R1 -->")

    assert (
        delivery._changelog_entry(_stand_in(tmp_path, "R1"))
        == "- Fixed the login timeout."
    )
    assert (
        delivery._changelog_entry(_stand_in(tmp_path, "R0")) == "- Fixed the cache key."
    )


def test_changelog_entry_empty_without_marker_or_run_id(tmp_path):
    assert delivery._changelog_entry(_stand_in(tmp_path, None)) == ""
    assert delivery._changelog_entry(_stand_in(tmp_path, "")) == ""
    assert delivery._changelog_entry(_stand_in(tmp_path, "R1")) == ""

    path = tmp_path / "CHANGELOG.md"
    path.write_text(BASE_CHANGELOG, encoding="utf-8")
    assert delivery._changelog_entry(_stand_in(tmp_path, "R1")) == ""


def test_changelog_entry_legacy_marker_line_keeps_following_text(tmp_path):
    marker = "<!-- ai-company-run: R1 -->"
    path = tmp_path / "CHANGELOG.md"
    path.write_text(f"# Changelog\n\n{marker}\nexisting entry\n", encoding="utf-8")

    entry = delivery._changelog_entry(_stand_in(tmp_path, "R1"))

    assert "existing entry" in entry


def test_changelog_entry_handles_crlf_and_duplicate_marker(tmp_path):
    marker = "<!-- ai-company-run: R1 -->"
    path = tmp_path / "CHANGELOG.md"
    path.write_bytes(
        (
            "## [Unreleased]\r\n\r\n"
            f"- First match {marker}\r\n"
            f"- Second match {marker}\r\n"
        ).encode("utf-8")
    )

    assert delivery._changelog_entry(_stand_in(tmp_path, "R1")) == "- First match"


def test_delivery_preview_shows_single_changelog_line(tmp_path):
    path = tmp_path / "CHANGELOG.md"
    path.write_text(BASE_CHANGELOG, encoding="utf-8")
    write_entry(path, "Fixed the login timeout.", "<!-- ai-company-run: R1 -->")

    orch = _stand_in(tmp_path, "R1", has_git=False, config={})
    payload = delivery.delivery_preview(orch)

    assert payload["changelog_entry"] == "- Fixed the login timeout."


@pytest.mark.parametrize(
    "existing",
    [
        BASE_CHANGELOG,
        # an earlier run's marked line right below the new one
        "## [Unreleased]\n\n### Fixed\n\n- Older fix <!-- ai-company-run: run-0 -->\n",
        # no Unreleased section: the new line is appended at the end of the file
        "# Changelog\n\n- Older fix\n",
    ],
)
def test_completed_run_preview_shows_owner_only_this_runs_line(
    initialized_orchestrator, monkeypatch, capsys, existing
):
    app = initialized_orchestrator
    _prepare_manager(app, monkeypatch, "- Fixed the login timeout.", existing)

    app.manager.step_completed()

    saved = app.delivery_preview_path.read_text(encoding="utf-8")
    section = saved.split("CHANGELOG entry:\n")[1].split("\n\nPlanned operation:")[0]
    assert section == "- Fixed the login timeout."
    assert saved in capsys.readouterr().out
