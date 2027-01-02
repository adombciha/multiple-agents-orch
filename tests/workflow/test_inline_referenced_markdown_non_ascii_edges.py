import pytest

from orchestrator.cli.run_lifecycle import (
    REFERENCE_BLOCK_START,
    inline_referenced_markdown,
)
from orchestrator.roles.base_agent import declared_request_files


def _write_doc(workspace, rel_path, content):
    path = workspace / rel_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def test_non_ascii_reference_does_not_become_a_declared_target(tmp_path):
    _write_doc(
        tmp_path, "docs/中文/指南/操作說明.md", "Target files: docs/中文/別的.md"
    )

    result = inline_referenced_markdown(
        "Only modify README.md, following docs/中文/指南/操作說明.md", tmp_path
    )

    assert "## docs/中文/指南/操作說明.md" in result
    assert declared_request_files(result) == ["README.md"]


def test_mixed_and_repeated_references_with_cjk_punctuation(tmp_path):
    _write_doc(tmp_path, "docs/spec.md", "SPEC-BODY")
    _write_doc(tmp_path, "docs/zh-TW/操作.md", "USAGE-BODY")
    _write_doc(tmp_path, "docs/zh-TW/設定.md", "CONFIG-BODY")

    result = inline_referenced_markdown(
        "看docs/zh-TW/操作.md，再看docs/zh-TW/設定.md的內容docs/spec.md。"
        "最後回到docs/zh-TW/操作.md。",
        tmp_path,
    )

    prefix = result.split(REFERENCE_BLOCK_START)[0]
    assert ".md" not in prefix
    assert prefix.count("'操作' (see reference material below)，") == 1
    assert "'設定' (see reference material below)的內容" in prefix
    for body in ("SPEC-BODY", "USAGE-BODY", "CONFIG-BODY"):
        assert result.count(body) == 1


@pytest.mark.parametrize("reference", ["../外部/秘密.md", "docs/中文/../../../秘密.md"])
def test_non_ascii_reference_escaping_workspace_is_not_inlined(tmp_path, reference):
    workspace = tmp_path / "workspace"
    (workspace / "docs" / "中文").mkdir(parents=True)
    _write_doc(tmp_path, "外部/秘密.md", "SECRET")
    _write_doc(tmp_path, "秘密.md", "SECRET")
    assert (workspace / reference).is_file()
    prompt = f"See {reference} for details."

    assert inline_referenced_markdown(prompt, workspace) == prompt


def test_absolute_non_ascii_reference_is_not_inlined(tmp_path):
    doc = _write_doc(tmp_path, "docs/中文/說明.md", "BODY")
    prompt = f"See {doc.as_posix()} for details."

    assert inline_referenced_markdown(prompt, tmp_path) == prompt
