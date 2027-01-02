import re
from pathlib import Path

from orchestrator.cli.run_lifecycle import (
    REFERENCE_BLOCK_START,
    inline_referenced_markdown,
)
from orchestrator.roles.base_agent import REQUEST_FILE_PATTERN

REFERENCE_BLOCK_RE = re.compile(
    r"<!-- REFERENCE-ONLY:START.*?-->.*?<!-- REFERENCE-ONLY:END -->",
    flags=re.DOTALL,
)


def _write_doc(workspace: Path, rel_path: str, content: str) -> Path:
    path = workspace / rel_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def test_non_ascii_directory_reference_is_inlined(tmp_path):
    _write_doc(tmp_path, "docs/zh-TW/操作說明.md", "# 操作\n內容X")

    result = inline_referenced_markdown(
        "Update README.md to match docs/zh-TW/操作說明.md", tmp_path
    )

    assert REFERENCE_BLOCK_START in result
    assert "## docs/zh-TW/操作說明.md" in result
    assert "內容X" in result


def test_non_ascii_reference_is_masked_outside_block(tmp_path):
    _write_doc(tmp_path, "docs/zh-TW/操作說明.md", "# 操作\n內容X")

    result = inline_referenced_markdown(
        "Update README.md to match docs/zh-TW/操作說明.md", tmp_path
    )

    remaining = REFERENCE_BLOCK_RE.sub("", result)
    assert "docs/zh-TW/操作說明.md" not in remaining
    assert "'操作說明' (see reference material below)" in remaining
    assert not [
        path for path in re.findall(REQUEST_FILE_PATTERN, remaining) if "zh-TW" in path
    ]


def test_non_ascii_reference_glued_to_cjk_prose(tmp_path):
    _write_doc(tmp_path, "docs/zh-TW/操作說明.md", "# 操作\n內容X")

    result = inline_referenced_markdown("依照docs/zh-TW/操作說明.md和說明", tmp_path)

    assert result.count("## docs/zh-TW/操作說明.md") == 1
    remaining = REFERENCE_BLOCK_RE.sub("", result)
    assert "docs/zh-TW/操作說明.md" not in remaining
    assert "和說明" in remaining


def test_non_ascii_target_files_line_stays_visible(tmp_path):
    _write_doc(tmp_path, "docs/zh-TW/操作說明.md", "# 操作\n內容X")

    result = inline_referenced_markdown(
        "Target files: docs/zh-TW/操作說明.md\n", tmp_path
    )

    assert REFERENCE_BLOCK_START in result
    assert "## docs/zh-TW/操作說明.md" in result
    prefix = result.split(REFERENCE_BLOCK_START)[0]
    assert "Target files: docs/zh-TW/操作說明.md" in prefix


def test_non_ascii_missing_file_is_left_alone(tmp_path):
    prompt = "Update README.md to match docs/zh-TW/不存在.md"

    assert inline_referenced_markdown(prompt, tmp_path) == prompt
