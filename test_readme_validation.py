from pathlib import Path

from verify_alignment import READMES, check_readmes


def write_readmes(root, body):
    for name in READMES:
        (root / name).write_text(body, encoding="utf-8")


def test_translations_allow_extra_paragraphs_and_preserve_examples(tmp_path):
    body = "# Title\n\n[English](README.md)\n\n```bash\npython3 orchestrator.py status\n```\n"
    write_readmes(tmp_path, body)
    (tmp_path / "README_ja.md").write_text(
        body + "\n追加の説明。\n\n", encoding="utf-8"
    )
    assert check_readmes(tmp_path) == []
    (tmp_path / "README_ja.md").write_text(
        body.replace("status", "reset"), encoding="utf-8"
    )
    assert any(
        "missing/changed bash example" in error for error in check_readmes(tmp_path)
    )


def test_readme_validation_rejects_broken_fences_and_local_links(tmp_path):
    write_readmes(tmp_path, "# Title\n\n[missing](absent.md)\n\n```bash\nrun\n")
    errors = check_readmes(tmp_path)
    assert any("Unclosed code fence" in error for error in errors)
    assert any("missing local link" in error for error in errors)


def test_readme_validation_requires_same_cli_table_commands(tmp_path):
    base = (
        "# Title\n\nRun python3 orchestrator.py continue.\n\n"
        "| Command | Syntax |\n| --- | --- |\n"
        "| `init` | `python3 orchestrator.py init` |\n"
    )
    full = base + "| `continue` | `python3 orchestrator.py continue` |\n"
    write_readmes(tmp_path, base)
    (tmp_path / "README.md").write_text(full, encoding="utf-8")
    assert "README_ja.md: CLI reference table missing command: continue" in (
        check_readmes(tmp_path)
    )

    (tmp_path / "README_ja.md").write_text(
        full + "| `deliver` | `python3 orchestrator.py deliver` |\n", encoding="utf-8"
    )
    assert "README_ja.md: CLI reference table has extra command: deliver" in (
        check_readmes(tmp_path)
    )

    write_readmes(tmp_path, full)
    assert check_readmes(tmp_path) == []

    (tmp_path / "README.md").write_text(
        full + "| `reject` | Reject this workflow result. |\n", encoding="utf-8"
    )
    assert not any("reject" in error for error in check_readmes(tmp_path))


def test_repository_readmes_pass_alignment():
    assert check_readmes(Path(__file__).resolve().parent) == []
