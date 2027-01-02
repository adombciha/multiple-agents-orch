# Workflow State Machine

```mermaid
stateDiagram-v2
    [*] --> PLANNING
    PLANNING --> DEVELOPING_PLAN
    PLANNING --> RESEARCHING: research mode
    RESEARCHING --> COMPLETED: research report ready
    DEVELOPING_PLAN --> REVIEWING_PLAN

    REVIEWING_PLAN --> IMPLEMENTING: approved; no owner gate
    REVIEWING_PLAN --> WAITING_FOR_OWNER: approved; owner approval required
    REVIEWING_PLAN --> DEVELOPING_PLAN: rejected; retries remain
    REVIEWING_PLAN --> WAITING_FOR_OWNER: rejected; retries exhausted

    IMPLEMENTING --> TESTING
    IMPLEMENTING --> DEVELOPING_PLAN: Developer stuck; re-plan budget remains
    IMPLEMENTING --> WAITING_FOR_OWNER: Developer stuck; re-plans exhausted
    TESTING --> REVIEWING_CODE: QA_STATUS: PASSED
    TESTING --> IMPLEMENTING: QA_STATUS: FAILED
    TESTING --> DEVELOPING_PLAN: QA failed at max_revisions; re-plan budget remains
    TESTING --> WAITING_FOR_OWNER: QA failed; retries and re-plans exhausted
    REVIEWING_CODE --> WAITING_FOR_DELIVERY: approved; prepare artifacts
    WAITING_FOR_DELIVERY --> COMPLETED: preview confirmed and delivery succeeded
    WAITING_FOR_DELIVERY --> IMPLEMENTING: merge failed; preserve worktree and repair
    REVIEWING_CODE --> IMPLEMENTING: revise
    REVIEWING_CODE --> DEVELOPING_PLAN: rejected at max_revisions; re-plan budget remains
    REVIEWING_CODE --> WAITING_FOR_OWNER: rejected; retries and re-plans exhausted

    WAITING_FOR_OWNER --> IMPLEMENTING: owner approves implementation / code repair
    WAITING_FOR_OWNER --> PLANNING: retry incomplete requirements
    WAITING_FOR_OWNER --> REVIEWING_CODE: retry review / accept displayed existing changes
    WAITING_FOR_OWNER --> WAITING_FOR_DELIVERY: resume delivery preparation
    WAITING_FOR_OWNER --> DEVELOPING_PLAN: plan revised
    WAITING_FOR_OWNER --> IMPLEMENTING: code revised
    WAITING_FOR_OWNER --> FAILED: rejected
    TESTING --> WAITING_FOR_OWNER: invalid QA response after one correction
    WAITING_FOR_OWNER --> TESTING: retry QA_RESPONSE
```

Rules:

- The shared model router only calls models and selects fallbacks.
- Cloud-configured Architect and Reviewer roles keep cloud routes ahead of local Ollama routes even if the router ranks Ollama first. When all cloud routes fail or are in quota cooldown, they fall back to a configured Ollama route and record `{backend, model, route_index, attempts, fallback}` in state, status snapshots, reports, and the GUI warning banner. Strict JSON contract failures still stop without falling back.
- AGY structured stages pass the response schema to native `--json-schema`; an empty final response is a contract failure even if the CLI reports SUCCESS. When a `plan` or structured-JSON AGY call exits 0 with `SUCCESS` and an empty final response after a sandbox-denied tool (`permission check failed` or `user denied permission`), it retries at most once on the same route and resolved model with an explicit no-tool notice (never switching backends, and never retrying `accept-edits` Developer calls or non-denial empties). Strict JSON contract failures still stop without an automatic paid fallback. File-block stages do not receive a JSON schema.
- All roles exclude the Argon and Carbon (including `gemini-pro-orchestrator`) (AGY), Fable (Claude), and Astra (Codex) model families, plus any `xhigh` effort variant before cloud scoring and at CLI launch. Cached choices, explicit models, aliases, and capacity fallbacks obey the same rule. Developer senior/middle Codex routes allow live-catalog Luna and Sol models with runtime model/effort scoring; junior remains local by default, and other Developer Codex roles remain Luna-only. An unavailable router uses an allowed live-catalog candidate; an empty allowed catalog stops that route rather than using an implicit CLI default. For Codex `auto`, when two or more `low`/`medium`/`high` efforts are supported, the router's effort ranking takes precedence over `config.json`'s `reasoning_effort` (which serves only as fallback when the router gives no ranking, before `default_reasoning_level` and the first supported level); a single supported effort is used directly, zero supported efforts omit `model_reasoning_effort`, and explicit Codex model IDs pass `reasoning_effort` directly.
- Only IMPLEMENTING requires file-marker blocks.
- Manager tasks must modify project files; planning and inspection are not implementation tasks.
- For a request restricted to explicit files, related non-Markdown files may share one implementation task. Coverage validation uses the union of target files without rewriting task IDs or descriptions, so revision feedback requesting a combined task stays consistent with the plan. Missing files, out-of-scope targets, and invalid tasks still fail validation; Markdown heading and whole-file rules remain unchanged.
- Code review compares task changes against the shared Git merge base and lists later target-branch changes separately. Target-only additions are not task deletions. Git evidence failures pause review, and worktree test results do not establish integration with later target commits; delivery checks remain required.
- A rejected plan never enters IMPLEMENTING automatically.
- Owner-requested Architect/Manager revisions retain feedback independently of retry counters until the replacement plan is saved successfully.
- Invalid QA output is not a defect vote. One correction is allowed; exhaustion pauses at TESTING with source QA_RESPONSE, without creating a fix task or penalizing Developer. Non-zero test exit codes still block passing.
- Explicit Python/Markdown deliverables in the original request are checked before requirements are saved and before planning calls a model. Missing files pause with source Requirements; continue retries PLANNING. Reference-only material and explicitly forbidden files are not deliverables. This is a filename coverage check, not a semantic equivalence proof.
- By default (`require_delivery_confirmation: true`) Reviewer approval does not merge changes. A persistent delivery snapshot must be explicitly confirmed with `deliver --confirm <snapshot_id>`; a changed snapshot requires a new confirmation.
- With `require_delivery_confirmation: false` and no acceptance criteria, Reviewer approval still passes through `WAITING_FOR_DELIVERY` and uses the unified delivery snapshot path (completing directly without a Git worktree, or automatically creating, presenting, confirming, and validating the snapshot before merging a worktree). Runs with acceptance criteria always stop at `WAITING_FOR_DELIVERY` for explicit owner verification and confirmation. `run` and `continue` never bypass a required confirmation. Research workflows complete without a Git delivery step.
- State snapshots are written atomically; CLI writers are serialized by the shared run lock, while `pause` is recorded separately and consumed at a step boundary.
- Developer implementation is limited to six model requests per task by default, including corrective retries. Contract-failed routes are skipped for that task (and excluded when slicing dynamic Ollama routes so untried local models can be selected on retry); `approve` and `continue` reset the request budget after a Developer pause but preserve those failures unless `--clear-route-failures` is supplied. They refuse the retry only when every usable route (every cloud route plus every installed Ollama candidate when `max_ollama_routes_per_call > 0`, refreshed with `force_refresh=True`) has already failed its contract, without asking the router again. `approve` and `continue` also clear routes that failed temporarily earlier in the run (a QA retry clears only QA routes), so a resumed step calls the models again; the all-routes-failed error names routes skipped for that reason.
- Three repeated task-level Developer error signatures trigger the existing bounded Manager re-plan path. Dynamic Ollama fallback is capped at two models per call by default.
- `max_plan_escalations` (default 1) gives the Manager bounded re-plans after QA/Reviewer revisions or Developer stuck-task limits are exhausted; the counter `plan_escalations` is not reset by escalation; escalation resets `code_revisions` and `plan_revisions`, so the re-plan gets the full Architect revision budget; owner review starts only after the escalations are used up. A re-planned task whose content changed (even if it reuses an id) starts with fresh per-task call counts and route failures.
- Ollama router ranking requests bound criteria and payload length; context-related HTTP 400 responses retry once with candidate names only. Other HTTP failures open a process-local circuit breaker and fall back to static order.
- For Ollama-first specialists and Developers whose inputs exceed the target budget inside `ollama_num_ctx` (capped by cached model `context_length`), the orchestrator splits oversized multi-file tasks before inference and compacts only non-target context (REFERENCE-ONLY blocks, approval `file_baseline`, and role-prioritized diffs) without truncating `task_description` or `[CURRENT_FILE: ...]`. If an input still cannot fit a local route, preflight skips that Ollama route before calling inference (leaving the full uncompressed prompt for cloud fallback or role promotion) and appends `## Context Reassignments (recorded by the orchestrator)` to the final report when any reassignment or promotion occurred. Small inputs and cloud-first roles are unchanged.

## Shared owner decisions

GUI, CLI, status snapshots and human reports use the shared decision policy in `orchestrator/core/status.py`. New pauses save an explicit decision kind; legacy report parsing is limited to saved runs without that field. All owner commands validate their stage before side effects, and GUI/CLI continuation shares `apply_continue`. See [the decision and validation matrix](workflow-decisions.md) for operation prerequisites, destinations and regression coverage.
