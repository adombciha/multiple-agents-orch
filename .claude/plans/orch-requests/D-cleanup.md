Small cleanups. Behaviour must not change.

1. **Rename leftover `tev1` identifiers.** The Ollama router model was switched from `tev1:4b` to `d3:4b`; the config key is already the neutral `ollama_router_model`. Rename the code identifiers to router-neutral names: `route_ollama_model_with_tev1` becomes `route_ollama_model_with_router`, `_tev1_cooldowns` becomes `_router_cooldowns`, `_tev1_routing_cache` becomes `_router_routing_cache`, and so on for every `tev1` identifier under `orchestrator/` (about 16 occurrences in `orchestrator/core/backends.py` and `orchestrator/core/state.py`). Update the tests that reference them. Rename `docs/testing/tev1-routing-test-plan.md` to `docs/testing/router-routing-test-plan.md` and fix any links to it. Do not change config keys or the model name strings.
2. **Guard the duplicated skill scripts.** `ai_skills/{codex,gemini}/{test-generator,test-proposal-generator}/scripts/generate_test_report.py` are 4 byte-identical copies, and `ai_skills/{codex,gemini}/test-generator/scripts/extract_markdown_test_spec.py` are 2. Keep the copies, because each skill bundle is distributed on its own. Add `test_ai_skills_copies_identical.py`, which asserts that each group is byte-identical and names the differing file on failure.
3. **Bind loop variables in closures** that ruff B023 flags: `valid_file_response` in `orchestrator/roles/developer.py` (about line 1563, uses `target_files`, `task`, `allow_markdown_heading_changes`), `valid_report` in `orchestrator/roles/qa.py` (about line 449, uses `worker_id`, `level`), and the closure in `scripts/summarize_llm_usage.py:42` (uses `number`). Bind them through keyword default arguments, so the closures stay correct if they are ever run on another thread.

Acceptance:

- `grep -rn tev1 orchestrator` returns nothing.
- `ruff check . --select B023` reports nothing.
- The new identical-copies test passes, and fails if one copy is edited.
- The full test suite passes and `ruff check .` exits 0.
