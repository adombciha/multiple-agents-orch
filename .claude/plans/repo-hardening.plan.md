# Plan: Repo hardening (dogfooded through the orchestrator)

**Source**: dev-team session, 2026-11-29
**Complexity**: Medium overall (4 orch runs, each Small–Medium)

## Summary

Four separate orchestrator runs, in order. Each run is a separate
`orchestrator.py start` request, so each delivery can be reviewed and rolled
back on its own. Run B (broad-except audit) is the main goal. Run A is a
cheap warm-up whose `BLE` lint output becomes Run B's work list. Runs C and D
then stop large functions from growing and clean up leftovers.

Dropped: the "17s slow test". Measured in isolation it took 9.7s, then 2.9s
under a profiler; `litellm` imports in 1.7s. The variance points at WSL I/O,
not a mocked-out timeout, so there is no concrete fix to request.

## Patterns to Mirror

| Category   | Source                                                                                           | Pattern                                                                            |
| ---------- | ------------------------------------------------------------------------------------------------ | ---------------------------------------------------------------------------------- |
| Tests      | `test_orchestrator.py` (`initialized_orchestrator`, `no_git`, `restore_default_config` fixtures) | pytest fixtures + `monkeypatch`; test files at repo root                           |
| Errors     | `orchestrator/core/delivery.py:269`                                                              | `log_error(...)` then return a failure value; no silent pass                       |
| Formatting | `scripts/format_staged.py`                                                                       | pyink for `.py` (no import sorting, so ruff `I` does not conflict)                 |
| CLI        | `orchestrator/main.py:689` `_run_cli`                                                            | argparse subparsers, `if/elif args.command == ...` chain (to be replaced in Run C) |

## Orchestrator runs

| Run | Request file                                     | Commit type           | Depends on                 |
| --- | ------------------------------------------------ | --------------------- | -------------------------- |
| A   | `.claude/plans/orch-requests/A-lint-baseline.md` | `chore:` / `ci:`      | —                          |
| B   | `.claude/plans/orch-requests/B-broad-except.md`  | `fix:`                | A (ruff config with `BLE`) |
| C   | `.claude/plans/orch-requests/C-cli-dispatch.md`  | `refactor:`           | A                          |
| D   | `.claude/plans/orch-requests/D-cleanup.md`       | `refactor:` / `test:` | A                          |

Start each run only after the previous one has been delivered:

```bash
python3 orchestrator.py start "$(cat .claude/plans/orch-requests/A-lint-baseline.md)"
python3 orchestrator.py run
```

## Validation (every run)

```bash
.venv/bin/python -m pytest -q -p no:cacheprovider   # 1385+ passed, 0 failed
ruff check .                                          # clean under the pyproject config
python3 verify_alignment.py
```

## Risks

| Risk                                                                                                | Likelihood                                     | Mitigation                                                                                             |
| --------------------------------------------------------------------------------------------------- | ---------------------------------------------- | ------------------------------------------------------------------------------------------------------ |
| `ruff --fix` deletes fixture imports (42 F401 hits on `test_orchestrator` imports) and breaks tests | High if order is wrong                         | Run A requires the `conftest.py` move and a green suite **before** `--fix`                             |
| Run B changes error behaviour on a state-transition path                                            | Medium                                         | Each changed site needs a test proving the failure is observable (state or log)                        |
| The `_run_cli` split changes CLI output or exit codes                                               | Medium                                         | Run C is behaviour-neutral; existing CLI tests must pass unchanged; no test edits other than additions |
| The orchestrator cannot complete a run on its own repo                                              | Medium                                         | This is the point of dogfooding: fix the orchestrator gap that blocked it, never hand-finish the run   |
| Untracked files in the main workspace block delivery (`delivery.py:269`)                            | Certain while these plan files are uncommitted | Commit `PROJECT-CONTEXT.md` and `.claude/plans/` before the first delivery                             |

## Acceptance

- [ ] Runs A–D delivered, each as its own commit
- [ ] CI runs `ruff check` and pytest; both green
- [ ] Every `except Exception` in `orchestrator/` is narrowed, re-raises, or carries a `# noqa: BLE001 — <reason>` that logs
- [ ] `_run_cli` dispatches through a table; the function-length ratchet test is in place
- [ ] No `tev1` identifiers remain in `orchestrator/`; the `ai_skills` copies are guarded by a hash test
