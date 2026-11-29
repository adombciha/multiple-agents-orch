Establish a lint and test-fixture baseline for this repository. Behaviour must not change.

Steps, in this exact order:

1. Create `conftest.py` at the repo root. Move the pytest fixtures `restore_default_config`, `no_git` and `initialized_orchestrator` (defined in `test_orchestrator.py` around lines 83-110) into it, unchanged. Remove those three names from every `from test_orchestrator import ...` line (14 test files). Keep any non-fixture helper imports, such as `_prepare_gui_delivery_service`. Run the full test suite; it must be green before continuing. Reason: ruff F401 currently marks those fixture imports as unused, so running `ruff --fix` first would delete them and break the tests.
2. Add `pyproject.toml` containing only a `[tool.ruff]` section: `target-version = "py312"`, and `[tool.ruff.lint] select = ["F", "I", "BLE"]`. Add per-file ignores of `BLE001` for `test_*.py` and `scripts/*.py`. Do not add packaging metadata.
3. Run `ruff check . --fix` (safe fixes only), then fix the remaining `F` findings by hand (unused variables, redefinitions). Do not fix `BLE001` in `orchestrator/`; list each remaining `BLE001` location in the final report, because the next task handles them. To keep CI green until then, add `BLE001` to `[tool.ruff.lint] extend-per-file-ignores` for exactly the files under `orchestrator/` that still have hits, with the comment `# TODO: removed by broad-except audit`.
4. In `.github/workflows/tests.yml`, add a step `python -m pip install ruff==0.16.1` and a step `ruff check .` before pytest.
5. In `requirements.txt`, pin `requests` and `pytest` to compatible ranges matching the versions currently installed in `.venv` (for example `pytest>=X.Y,<X+1`). Keep the existing `litellm` constraint.

Acceptance:

- `python3 -m pytest -q -p no:cacheprovider` passes with the same test count as before (1385 tests).
- `ruff check .` exits 0.
- No file under `orchestrator/` changes except import ordering or unused-import removal.
- `scripts/format_staged.py` (pyink) leaves the result unchanged; ruff `I` and pyink must not fight.
