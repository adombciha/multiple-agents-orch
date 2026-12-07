import argparse
from pathlib import Path

from orchestrator.main import _build_parser
from verify_alignment import CLI_TABLE_ROW

ROOT = Path(__file__).resolve().parent
SUBCOMMANDS_WITHOUT_TABLE_ROW = frozenset(
    {"set-ollama-url", "weights", "roster", "vendors", "brain"}
)


def _readme_cli_rows() -> dict[str, str]:
    rows: dict[str, str] = {}
    for line in (ROOT / "README.md").read_text(encoding="utf-8").splitlines():
        match = CLI_TABLE_ROW.match(line)
        if match:
            rows[match.group(1)] = line
    return rows


def _subparsers() -> dict[str, argparse.ArgumentParser]:
    parser = _build_parser()
    assert parser._subparsers is not None
    return parser._subparsers._group_actions[0].choices


def test_readme_cli_table_lists_every_parser_option():
    rows = _readme_cli_rows()
    subparsers = _subparsers()

    assert set(rows) | SUBCOMMANDS_WITHOUT_TABLE_ROW == set(subparsers)
    assert set(rows).isdisjoint(SUBCOMMANDS_WITHOUT_TABLE_ROW)

    missing: list[tuple[str, str]] = []
    for name, subparser in subparsers.items():
        if name in SUBCOMMANDS_WITHOUT_TABLE_ROW:
            continue
        row = rows[name]
        for action in subparser._actions:
            if action.help is argparse.SUPPRESS:
                continue
            for option in action.option_strings:
                if option in {"-h", "--help"}:
                    continue
                if option not in row:
                    missing.append((name, option))

    assert missing == []


def test_readme_cli_table_lists_every_choice():
    rows = _readme_cli_rows()
    subparsers = _subparsers()

    expected_targets = {
        "review": "decision",
        "set-backend": "role",
    }
    missing: list[tuple[str, str, str]] = []
    for command, dest in expected_targets.items():
        row = rows[command]
        action = next(act for act in subparsers[command]._actions if act.dest == dest)
        assert action.choices is not None
        for choice in action.choices:
            if f"`{choice}`" not in row:
                missing.append((command, dest, str(choice)))

    assert missing == []


def test_workflow_fsm_doc_does_not_name_retired_tev1_router():
    fsm_doc = (ROOT / "docs" / "workflow-fsm.md").read_text(encoding="utf-8")
    assert "Tev1" not in fsm_doc
