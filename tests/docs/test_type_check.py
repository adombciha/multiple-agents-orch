"""Strict mypy ratchet for every module listed in type_check_baseline.json (#81).

The baseline lists every module under orchestrator/ that must pass `mypy --strict`.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from tests.helpers.paths import REPO_ROOT

BASELINE = REPO_ROOT / "type_check_baseline.json"


def _orchestrator_modules() -> list[str]:
    return sorted(
        path.relative_to(REPO_ROOT).as_posix()
        for path in (REPO_ROOT / "orchestrator").rglob("*.py")
    )


def _run_mypy(
    targets: list[str], *, strict: bool = True, cache_dir: Path | None = None
) -> subprocess.CompletedProcess[str]:
    cmd = [sys.executable, "-m", "mypy"]
    if strict:
        cmd.append("--strict")
    if cache_dir is not None:
        cmd.extend(["--cache-dir", str(cache_dir)])
    cmd.extend(targets)
    return subprocess.run(
        cmd,
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )


def test_type_check_baseline_covers_every_orchestrator_module() -> None:
    baseline = json.loads(BASELINE.read_text(encoding="utf-8"))
    modules = baseline.get("strict_modules")
    assert (
        isinstance(modules, list) and modules
    ), "type_check_baseline.json must list strict_modules"
    assert modules == sorted(set(modules)), "strict_modules must be sorted and unique"
    expected = _orchestrator_modules()
    assert modules == expected, (
        f"strict_modules out of sync with orchestrator/: "
        f"missing={sorted(set(expected) - set(modules))}, "
        f"extra={sorted(set(modules) - set(expected))}"
    )


def test_strict_mypy_passes_for_baseline_modules(tmp_path: Path) -> None:
    baseline = json.loads(BASELINE.read_text(encoding="utf-8"))
    modules = baseline["strict_modules"]
    result = _run_mypy(modules, strict=True, cache_dir=tmp_path / "mypy-cache")
    assert (
        result.returncode == 0
    ), f"mypy --strict failed:\n{result.stdout}\n{result.stderr}"


def test_strict_mypy_rejects_an_intentional_type_error(tmp_path: Path) -> None:
    bad_file = tmp_path / "bad_typed_module.py"
    bad_file.write_text("def add(x: int) -> str:\n    return x + 1\n", encoding="utf-8")
    result = _run_mypy([str(bad_file)], strict=True, cache_dir=tmp_path / "mypy-cache")
    assert result.returncode != 0
    assert "Incompatible return value type" in result.stdout
