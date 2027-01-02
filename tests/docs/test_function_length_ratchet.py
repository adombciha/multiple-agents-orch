"""Ratchet: functions in orchestrator/ may shrink, never grow past their baseline.

Regenerate the baseline after intentionally shrinking functions:
    python3 -m tests.docs.test_function_length_ratchet --update
"""

import ast
import json
import sys

from tests.helpers.paths import REPO_ROOT

ROOT = REPO_ROOT
BASELINE = ROOT / "function_length_baseline.json"
MAX_LINES = 50


def function_lengths() -> dict[str, int]:
    lengths: dict[str, int] = {}

    def visit(node, path: str, prefix: str) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                name = f"{prefix}{child.name}"
                key = f"{path}::{name}"
                size = child.end_lineno - child.lineno + 1
                lengths[key] = max(lengths.get(key, 0), size)
                visit(child, path, f"{name}.")
            elif isinstance(child, ast.ClassDef):
                visit(child, path, f"{prefix}{child.name}.")
            else:
                visit(child, path, prefix)

    for file in sorted((ROOT / "orchestrator").rglob("*.py")):
        path = file.relative_to(ROOT).as_posix()
        visit(ast.parse(file.read_text(encoding="utf-8")), path, "")
    return lengths


def oversized() -> dict[str, int]:
    return {key: size for key, size in function_lengths().items() if size > MAX_LINES}


def test_functions_do_not_grow_past_baseline():
    baseline = json.loads(BASELINE.read_text(encoding="utf-8"))
    current = oversized()
    assert set(baseline) & set(
        current
    ), f"Ratchet scanned no baseline functions under {ROOT / 'orchestrator'}"

    grown = {
        key: f"{baseline[key]} -> {size}"
        for key, size in current.items()
        if key in baseline and size > baseline[key]
    }
    new = {key: size for key, size in current.items() if key not in baseline}
    shrunk = [key for key, size in baseline.items() if current.get(key, 0) < size]
    if shrunk:
        print(
            "Functions shrank; lower their baseline with "
            "`python3 -m tests.docs.test_function_length_ratchet --update`: "
            f"{shrunk}"
        )

    assert not grown, f"Functions grew past their baseline (split them): {grown}"
    assert not new, f"New functions over {MAX_LINES} lines (split them): {new}"


if __name__ == "__main__" and "--update" in sys.argv:
    BASELINE.write_text(
        json.dumps(oversized(), indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    print(f"Wrote {BASELINE.name}")
