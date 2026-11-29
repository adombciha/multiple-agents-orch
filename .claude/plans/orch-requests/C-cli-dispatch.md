Behaviour-neutral refactor: replace the `if/elif args.command == ...` chain in `_run_cli` (`orchestrator/main.py`, about 670 lines) with a dispatch table, and add a function-length ratchet test so large functions stop growing.

1. For each subcommand branch in `_run_cli`, extract a module-level function `_cmd_<name>(orchestrator, args) -> int` in `orchestrator/main.py`, moving the branch body unchanged. Build `COMMAND_HANDLERS = {"start": _cmd_start, ...}` and make `_run_cli` look the handler up and call it. Argparse parser construction may stay where it is. Keep every printed message, log call and exit code byte-identical.
2. Add `test_function_length_ratchet.py`. It walks `orchestrator/**/*.py` with `ast`, measures each function's length (`end_lineno - lineno + 1`), and compares the results with a committed baseline file `function_length_baseline.json`, which maps `"path::qualname"` to the current length for every function over 50 lines. The test fails if (a) a baseline function grew, or (b) a function not in the baseline is over 50 lines. A function that shrank or disappeared passes; print a hint to lower or remove its baseline entry. Generate the baseline after step 1, so `_run_cli` is no longer in it.

Constraints:

- Do not change any existing test file, except to add tests.
- Behaviour must not change: same CLI output, same exit codes, same state transitions.

Acceptance:

- The full test suite passes, including the new ratchet test.
- `_run_cli` is under 80 lines.
- `ruff check .` exits 0.
