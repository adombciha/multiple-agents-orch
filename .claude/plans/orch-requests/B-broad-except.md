Audit and fix broad exception handling in `orchestrator/`, so that unattended runs never fail silently.

Scope: every `except Exception` (and bare `except:`) under `orchestrator/`. Run `ruff check orchestrator --select BLE001` for the current list. At the time of writing, the sites include `orchestrator/core/state.py` (lines near 107, 123, 428, 476, 690, 745, 1322, 1364, 1375, 1675, 1904, 1974, 2546, 2588, 3090, 3099, 3237, 3247), `orchestrator/core/backends.py` (near 273, 351, 577, 1152, 1239), `orchestrator/core/status.py:607`, `orchestrator/core/delivery.py:217`, `orchestrator/core/telemetry.py:18`, `orchestrator/gui.py:192`, `orchestrator/roles/manager.py:889` and `orchestrator/main.py:682`. Line numbers may have shifted; trust the ruff output.

For each site, choose exactly one fix:

- **Narrow**: catch only the specific exception types that can actually occur there (for example `OSError`, `json.JSONDecodeError`, `subprocess.TimeoutExpired`).
- **Surface**: keep the broad catch only where a crash would be worse, for example an optional telemetry or GUI refresh path. Log with `log_error`/`log_warning` including the exception text, and add `# noqa: BLE001 - <one-line reason>`.
- **Propagate**: if the handler hides a failure in a state transition or a backend call result, re-raise it, or record the failure in state so that `status` shows it.

Silently discarding the exception (`pass`, `continue`, or returning a default value without logging) is not acceptable anywhere.

Then remove the `BLE001` per-file ignores for `orchestrator/` files from `pyproject.toml` (the entries marked `# TODO: removed by broad-except audit`).

Acceptance:

- `ruff check .` exits 0 with no `BLE001` ignores remaining for `orchestrator/`.
- Every site changed to Narrow or Propagate in `state.py` or `backends.py` has a new test that injects the failure and asserts it is observable (a logged message via `capsys`, a state field, or a raised exception).
- The full test suite passes.
- The final report lists every site with its chosen fix and a one-line reason.
