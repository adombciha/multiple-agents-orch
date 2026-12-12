# Multi-Agent Orchestrator

[English](README.md) | [繁體中文](README_zh-TW.md) | [日本語](README_ja.md) | [简体中文](README_zh-CN.md) | [Русский](README_ru.md)

A Python multi-agent development workflow with a deterministic state machine for planning, implementation, QA, code review, and final reporting.

## Requirements and installation

Run these commands from a shell. Git is required for the default Git worktree workflow; Python 3 is required. The project uses `requests` and `litellm`; tests also use `pytest`.

```bash
git clone https://github.com/adombciha/multiple-agents-orch.git
cd multiple-agents-orch
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python orchestrator.py --help
```

The final command verifies that the CLI loads. It does not contact an AI backend or create a worktree. There is no `--version` option.

To run an AI workflow, install and authenticate each selected CLI backend (`codex` or `agy`), or run an Ollama service for an `ollama` role. Set `use_worktree` to `false` only if Git worktree isolation is unavailable or unwanted.

## Workflow and files

`start` stores the request and resets the state to `PLANNING`. It refuses to replace an active or undelivered run. The normal state flow is:

```text
PLANNING → DEVELOPING_PLAN → REVIEWING_PLAN → IMPLEMENTING
→ TESTING → REVIEWING_CODE → WAITING_FOR_DELIVERY → COMPLETED
```

The PM analyzes requirements and staffs optional specialists. Their findings are passed to the Architect for plan review. RD implements the tasks, QA runs the configured test command and reports results, Reviewer evaluates the requirements, plan, tests, specialist findings, and Git diff, and Assistant creates `CHANGELOG.md` when complete. In delivery mode, completion prepares a Git preview but does not merge it; confirm the preview with `deliver --confirm <token>`. Research mode finishes without a Git delivery step.

`init` creates the run directory: `.ai-company-<folder>-<branch>/` in a Git repository (for example `.ai-company-myapp-main/` for folder `myapp` on branch `main`; characters outside `A-Za-z0-9._-` become `-`), or `.ai-company/` outside Git. Switching branches selects a different directory. `init` prints the exact paths (`Created config: …`), and `ls -d .ai-company*` lists them. It contains `config.json`, `state.json`, `status.json`, `request.md`, `requirements.json`, the generated human-readable `requirements.md`, `implementation_plan.md`, `action_items.json`, agent outputs, `test_results.txt`, `qa_report.md`, `reviewer_output.json`, `reviewer_output.md`, `specialist_reviews.md`, `human_report.md`, and `final_report.md`. `status.json` is an atomic status snapshot; `pause_request.json` records a pending step-boundary pause, while `delivery_preview.md` stores the last displayed Git preview. Machine-to-machine artifacts use JSON where possible; human-facing output uses Markdown.

## Configuration

Run `python3 orchestrator.py init` before editing `.ai-company-*/config.json`. Missing keys use the defaults in `orchestrator/core/config.py`.

| Key                                                                     | Purpose and default behavior                                                                                                                  |
| ----------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------- |
| `ollama_url`, `ollama_model`                                            | Ollama endpoint and default model (`auto`, `gemma4:latest`).                                                                                  |
| `test_command`, `max_revisions`                                         | QA command and automatic plan/code revision limit; defaults are `python3 -m pytest -q` and `2`.                                               |
| `max_plan_escalations`                                                  | After code revisions are exhausted, how many times the Manager may re-plan before pausing for the owner; default `1`.                         |
| `backends`                                                              | Backend assigned to roles.                                                                                                                    |
| `model_tiers`, `role_models`, `role_model_backends`, `role_model_tiers` | Model lists and per-role model/backend routing.                                                                                               |
| `use_ponytail`, `use_worktree`                                          | Minimalist prompting and Git-worktree isolation; both default to `false` and `true` respectively.                                             |
| `require_delivery_confirmation`, `gui_port`                             | Require explicit delivery confirmation (default `true`) and set the local GUI port (default `8765`).                                          |
| `backend_escalation_path`, `staffing_limits`                            | Backend escalation and RD/QA staffing limits.                                                                                                 |
| `telemetry_enabled`, `llm_usage_log`                                    | LiteLLM token metadata logging and JSONL path; defaults to `llm_usage.jsonl` in the workflow directory and does not store prompts or outputs. |

With `ollama_url: "auto"` (the default), Ollama first probes loopback, then reads and probes the current Windows/WSL default gateway. The detected address stays in memory; connection failures clear it and the model caches so later calls detect again. Interrupted inference requests are not replayed automatically. Explicit URLs keep their configured destination.

```bash
python3 orchestrator.py set-ollama-url auto
```

## Automatic model selection

Codex roles default to `auto`, which lets the installed Codex CLI select its recommended model. AGY roles default to `auto:gemini-neon-medium`; the orchestrator reads `agy models` and selects the latest Gemini Neon Medium version it lists, caching the list for 5 minutes. For each call, the D3 router may rank the family's low, medium and high versions and pick another effort; if the router gives no ranking, the selector's own effort is used, or the nearest lower listed effort when it is missing (the nearest higher one if no lower effort is listed). Other AGY families can use selectors such as `auto:gemini-neon-low`, `auto:gemini-hydrogen-medium`, `auto:claude-sonnet-medium`, or `auto:claude-opus-medium`.

Any AGY model ID listed by `agy models` can also be pinned explicitly, including Gemini Neon, Gemini Hydrogen, Claude Sonnet, and Claude Opus. An explicit ID stays pinned. Claude models are available through AGY; the separate Claude Code backend and Grok backend are removed.

```bash
agy models
```

### Dynamic model routing

For local Ollama execution, the orchestrator uses `d3:4b` exclusively as a fast decision router via the Ollama `/v1/systemone` endpoint (never as a task executor via `/api/chat`).

- **Endpoint model discovery**: Installed models are discovered dynamically from the configured Ollama endpoint (`/api/tags`) without pulling or deleting models.
- **Privacy and compact state**: Candidate models are selected based on a compact role and task summary along with candidate descriptions—the full task prompt is never transmitted to the router.
- **Validation and safe fallback**: The orchestrator validates the choice, confidence, and probability for every installed candidate, then tries local models in descending probability order. Low confidence is logged but does not discard a valid ranking. If the endpoint or router is unavailable, or the response is invalid, it uses the static local model order.
- **Runtime cloud selection**: D3 also ranks the configured backends for each task, except for roles listed in `fixed_route_order`. Codex `auto` candidates and supported reasoning levels come from `codex debug models`; AGY `auto:*` candidates come from `agy models`. Only a compact task summary goes to the local router. Explicit model IDs remain pinned; discovery or scoring failures keep the existing route order and auto behavior.

On load, legacy config entries using Grok or Claude Code are migrated to the current role defaults. Unsupported models are not downloaded automatically; Ollama still uses locally installed model tags.

`set-backend` supports `ollama`, `codex`, and `agy`. RA output is a model review, not verified legal research; PM still selects specialists based on task needs.

## Automatic and human review

Automatic review and owner review use different result names and transitions.

| Producer  | Result        | Effect                                                                                                                                                                                                                |
| --------- | ------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| QA        | `PASSED`      | Continue from `TESTING` to `REVIEWING_CODE`.                                                                                                                                                                          |
| QA        | `FAILED`      | Create a QA fix task and return to `IMPLEMENTING`; at `max_revisions`, return to `DEVELOPING_PLAN` for a Manager re-plan (up to `max_plan_escalations`, default `1`); after that, pause in `WAITING_FOR_OWNER`.       |
| Reviewer  | `APPROVED`    | Continue to completion.                                                                                                                                                                                               |
| Reviewer  | `REJECTED`    | Create a reviewer fix task and return to `IMPLEMENTING`; at `max_revisions`, return to `DEVELOPING_PLAN` for a Manager re-plan (up to `max_plan_escalations`, default `1`); after that, pause in `WAITING_FOR_OWNER`. |
| Architect | plan revision | Revise the plan until `max_revisions`, then pause in `WAITING_FOR_OWNER` for an explicit owner decision.                                                                                                              |

`max_revisions` defaults to `2`, but the active `.ai-company-*/config.json` controls it. QA and Reviewer failures increment `code_revisions`. When QA or Reviewer exhausts `max_revisions`, or when Developer repeats the same error 3 times or exhausts its per-task call limit, the workflow resets `code_revisions` and `plan_revisions` to `0` and returns to `DEVELOPING_PLAN` for a Manager re-plan (up to `max_plan_escalations` times, default `1`); owner review is created only after those re-plans are used up. An AI backend failure, non-zero test-command exit status, or other command error is an execution failure. It is not the same as the owner's explicit `reject` decision.

In `WAITING_FOR_OWNER`, use `approve` or `review`:

| Decision | Meaning                              | Next behavior                                                                                                                              |
| -------- | ------------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------ |
| `pass`   | Accept the saved passing path.       | Resume at the recorded `pass_state`, then optionally continue with `--run`.                                                                |
| `revise` | Request another implementation pass. | Increment `code_revisions`, add `HUMAN-REVIEW-N`, and move to `IMPLEMENTING`; it is not blocked by the previous automatic retry threshold. |
| `reject` | Reject this workflow result.         | Move to `FAILED`; normal execution stops.                                                                                                  |

`approve` is the shortcut for the paused passing path. Successful `review` output is identifiable as:

```text
Human review '<decision>' recorded; workflow moved to <STATE>.
```

Use `python3 orchestrator.py status` to see the persisted state snapshot, lock owner, pause request, and next actions. `--run` continues the loop only when the selected decision leaves a runnable workflow; it does not deliver or merge changes.

## Reliable operation and recovery

Use `python3 orchestrator.py pause` for a step-boundary pause. Preview delivery with `python3 orchestrator.py deliver` before confirming its snapshot. The top-level `python3 orchestrator.py reject` returns to planning and cleans the worktree; it differs from `review reject`, which ends the run. Both require an explicit decision.

QA responses must start with `QA_STATUS: PASSED` or `QA_STATUS: FAILED`; a failed verdict must include failure evidence and a required fix. An invalid response gets one correction, then pauses as `QA_RESPONSE` and retries `TESTING` on continue. It creates no defect task or Developer penalty. A non-zero test exit code still blocks passing.

The GUI shows actions for the current state: revise a rejected review, explicitly accept its saved passing path, retry a failed task, or stop after the current step. Clearing failed routes is a separate confirmed retry that may spend more tokens. Accepted actions can be preparing in the background; check the displayed error and status before retrying. Delivery requires a Git preview followed by a second confirmation; ordinary continue never merges.

An Architect/Manager revision retains its feedback across restarts until a new plan is saved. Retry budgets and review feedback are tracked separately. If reloading `config.json` or the state fails between steps (for example the config was broken mid-run), `run` pauses in `WAITING_FOR_OWNER` and writes the error to `human_report.md`; fix it and use `continue`.

```bash
python3 orchestrator.py gui
python3 orchestrator.py status
python3 orchestrator.py continue --clear-route-failures
```

See [GUI operations](docs/chairman-gui.md) and [workflow states](docs/workflow-fsm.md). Run `python3 verify_alignment.py` to check shared executable examples, code fences, local/shared links and the command list of the CLI reference table. It does not prove translation accuracy or remote URL availability. Offline CI covers temporary Git worktrees and actual delivery on Python 3.12/3.13; real model compatibility needs a separate smoke test.

## CLI reference

Run `python3 orchestrator.py --help` for the current command list. Every command below is run from the repository root; commands other than `init`, `start`, and `--help` require an initialized `.ai-company-*/` directory (the run directory described above).

| Command       | Syntax                                                                                                                                                                       | Required arguments                                                                               | Optional arguments / defaults                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  | Output, prerequisites, and example                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           |
| ------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Help          | `python3 orchestrator.py --help`                                                                                                                                             | None                                                                                             | `-h`, `--help`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 | Prints commands and exits. `python3 orchestrator.py --help`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  |
| `init`        | `python3 orchestrator.py init`                                                                                                                                               | None                                                                                             | None                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           | Creates `.ai-company-*/config.json` and state files. `python3 orchestrator.py init`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| `start`       | `python3 orchestrator.py start <prompt> [--image PATH] [--research]`                                                                                                         | `prompt`: development request                                                                    | `--image PATH`: screenshot or mockup path for UI/UX visual review, repeatable; `--research`: run Sales and RA research only, skipping code delivery roles and completing without Git delivery                                                                                                                                                                                                                                                                                                                                                                                                                                  | Initializes and saves the request; refuses to overwrite an active or undelivered run. It does not run agents. `python3 orchestrator.py start "Add a command and tests"`                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| `step`        | `python3 orchestrator.py step`                                                                                                                                               | None                                                                                             | None                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           | Runs one state-machine step; selected AI CLIs, Ollama, and Git worktree support may be needed. `python3 orchestrator.py step`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                |
| `run`         | `python3 orchestrator.py run`                                                                                                                                                | None                                                                                             | None                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           | Runs until the next decision point or completion preview; never bypasses delivery confirmation. If the final step of a run that just reached `COMPLETED` fails, it prints `Could not finish the completed run: ...` and exits 1; fix the cause and run it again (`continue` does not accept a completed run). `python3 orchestrator.py run`                                                                                                                                                                                                                                                                                                  |
| `continue`    | `python3 orchestrator.py continue [--clear-route-failures]`                                                                                                                  | None                                                                                             | `--clear-route-failures`: clear cached temporary and contract route failures for the active task before continuing (may consume additional tokens)                                                                                                                                                                                                                                                                                                                                                                                                                                                                             | Auto-resumes using the existing approve/revise decision. Refuses `COMPLETED` and `FAILED` runs (`Workflow cannot be continued from its terminal state.`) and a run waiting for delivery, where `deliver` shows the preview instead. `python3 orchestrator.py continue`                                                                                                                                                                                                                                                                                                                                                                       |
| `pause`       | `python3 orchestrator.py pause [--cancel] [--cancel-model]`                                                                                                                  | None                                                                                             | `--cancel`: cancel a pending pause request; `--cancel-model`: cancel the current CLI model call and pause (cannot be combined with `--cancel`)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 | Requests a pause after the current workflow step; does not interrupt an active model call unless `--cancel-model` is given. `python3 orchestrator.py pause`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  |
| `deliver`     | `python3 orchestrator.py deliver [--confirm TOKEN] [--verify CRITERION STATUS] [--revise CRITERION] [--snapshot ID] [--reason TEXT]`                                         | None                                                                                             | `--confirm TOKEN`: confirm a previously displayed preview; `--verify CRITERION STATUS`: record a manual acceptance result (`passed` or `failed`) for a criterion; `--revise CRITERION`: request revisions for a criterion, repeatable; `--snapshot ID`: displayed snapshot ID for verification or revisions; `--reason TEXT`: observed evidence, revision instructions, or reason to accept pending criteria. `--confirm`, `--verify`, and `--revise` are mutually exclusive                                                                                                                                                   | Without a token, displays and saves the current Git preview. With the displayed token, rechecks freshness and merges; changed content requires a new preview and confirmation. `python3 orchestrator.py deliver --confirm 0123456789ab`                                                                                                                                                                                                                                                                                                                                                                                                      |
| `gui`         | `python3 orchestrator.py gui [--port PORT]`                                                                                                                                  | None                                                                                             | `--port`: defaults to `gui_port`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               | Starts a dashboard that only accepts same-origin requests (`Host`/`Origin` check plus a CSRF cookie and header on `POST`), bound only to `127.0.0.1`. `python3 orchestrator.py gui`                                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| `status`      | `python3 orchestrator.py status`                                                                                                                                             | None                                                                                             | None                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           | Reads the status snapshot without reloading worker state; prints lock owner, pause status, and next actions. `python3 orchestrator.py status`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                |
| `approve`     | `python3 orchestrator.py approve [--run] [--clear-route-failures]`                                                                                                           | None                                                                                             | `--run`: continue after approval; default off. `--clear-route-failures`: clear cached temporary and contract route failures for the active task before approval (may consume additional tokens)                                                                                                                                                                                                                                                                                                                                                                                                                                | Only valid in `WAITING_FOR_OWNER`; resumes at recorded state. `python3 orchestrator.py approve --run`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| `review`      | `python3 orchestrator.py review {pass,revise,reject,preview-plan,preview-existing,accept-existing} [--reason TEXT] [--snapshot ID] [--run] [--reset-revisions] [--remember]` | `decision`: `pass`, `revise`, `reject`, `preview-plan`, `preview-existing`, or `accept-existing` | `--reason TEXT`: plan feedback for `revise` (rejected for other decisions). `--snapshot ID`: snapshot ID shown by `preview-existing` for `accept-existing`. `--run`: continue after `pass`, `revise`, or `accept-existing`; default off. `--reset-revisions`: with `revise` on non-Architect/Manager pauses, clear the code revision counter first so the auto-revise loop gets a fresh `max_revisions` budget instead of immediately re-pausing; keeps the current worktree and tasks, unlike `reset`. `--remember`: with `revise --reason`, also save the reason as a `manager` owner decision (see Internal company memory) | Only valid in `WAITING_FOR_OWNER`. `preview-plan` prints the proposed acceptance criteria while waiting for plan approval; `preview-existing` shows existing changes and a snapshot ID; `accept-existing --snapshot ID` accepts them. When the pause comes from Architect or Manager, `revise` revokes implementation approval, routes feedback back to plan revision, and resets the plan revision count to 0 instead of revising code. Note this `reject` decision marks the run `FAILED` (terminal) -- it's a different action from the top-level `reject` command below. `python3 orchestrator.py review revise --run --reset-revisions` |
| `reject`      | `python3 orchestrator.py reject [--run]`                                                                                                                                     | None                                                                                             | `--run`: continue after rejecting; default off                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 | Sends the whole project back to `PLANNING` but **keeps the saved request prompt**, so it gets re-planned from the same ask -- nothing has to be re-typed. A dirty worktree or unmerged branch is backed up to `.ai-company-archive/` first and then removed, the same as `reset`. Works from any state, not just `WAITING_FOR_OWNER`. `python3 orchestrator.py reject --run`                                                                                                                                                                                                                                                                 |
| `reset`       | `python3 orchestrator.py reset [--state STATE]`                                                                                                                              | None                                                                                             | `--state STATE`; default `PLANNING`, must be a known workflow state (for example `PLANNING`, `IMPLEMENTING`); other values are rejected before anything is reset                                                                                                                                                                                                                                                                                                                                                                                                                                                               | Full restart: clears revision/runtime routing data, removes the worktree without merging it, stores the selected state, **and deletes the saved request prompt** -- `start` must be run again before `run`. Use `reject` instead to keep the same prompt. `python3 orchestrator.py reset --state DEVELOPING_PLAN`                                                                                                                                                                                                                                                                                                                            |
| `set-backend` | `python3 orchestrator.py set-backend <role> <backend>`                                                                                                                       | `role`, `backend`                                                                                | None                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           | Updates `backends` in config and sets the role's `role_model_routes` to the chosen backend only (existing routes on that backend keep their pinned model), so D3 and fallback routes cannot send the call to another backend. Roles: `manager`, `architect`, `developer`, `reviewer`, `qa`, `assistant`, `ra`, `security`, `sales`, `sre`, `devops`, `uiux`, `uiux_visual_review`, `fae`, `integration`. Backends: `ollama`, `codex`, `agy`. `developer` and `qa` update their senior/middle/junior routes. `python3 orchestrator.py set-backend reviewer agy`                                                                               |

Each subcommand also supports `--help`, for example `python3 orchestrator.py review --help`. Invalid role/backend/decision values are rejected by argparse. `status`, `approve`, `review`, `reset`, `set-backend`, `weights`, `roster`, `vendors`, and `brain` report that initialization is required when `.ai-company-*/` is absent; `approve` and `review` also reject states other than `WAITING_FOR_OWNER`. The state refusals, a missing `.ai-company-*/` (or invalid status snapshot) for `status`, `approve`, `review`, `continue`, `reject`, `reset`, `set-backend`, `weights`, `roster`, `vendors` or `brain`, an invalid `start --image`, an out-of-range `weights set` value, and bare `brain` without a subcommand exit with status 1. When a command that takes the execution lock is blocked by another command (`Another command is running: ...`) or fails with a runtime error (for example `continue` is refused), it prints the reason without a traceback and exits with status 1. `python3 -m orchestrator.main` returns the same exit status as `orchestrator.py`.

### Common CLI sequences

Minimal local setup and a task:

```bash
python3 orchestrator.py init
python3 orchestrator.py start "Add contact search and tests"
python3 orchestrator.py step
python3 orchestrator.py status
```

Run the normal automated workflow (requires the configured backends and, by default, Git):

```bash
python3 orchestrator.py run
```

Set a supported backend or select an AGY model before running the workflow:

```bash
python3 orchestrator.py init
python3 orchestrator.py set-backend reviewer agy
# Edit .ai-company-*/config.json to pin role_model_routes.ra[0][1] if needed.
agy models
```

Resolve a paused review:

```bash
python3 orchestrator.py review pass --run
python3 orchestrator.py review revise --run
python3 orchestrator.py review reject
```

## Automatic weighting and role-play staffing

The system manages internal staff (Ollama) and paid vendors (Codex, Agy) like a small company, adjusting trust weights and voting influence based on performance.

### Staff vs. vendors

- **Internal staff**: `developer_senior/middle/junior` and `qa_senior/middle/junior` roles routed to the `ollama` backend are treated as free, long-term staff with an accumulating trust weight (`worker_weights`).
- **Paid vendors**: `codex` and `agy` CLI backends do not count toward internal performance; each `backend/model` pairing is tracked on a **vendor scorecard** (`vendor_scores`).

### Trust weights and scoring events

- Each role (`rd`/`qa`) x level (`senior`/`middle`/`junior`) has a trust weight between `0.2` and `3.0`, defaulting to the values in `worker_weights`.
- Task completions, QA pass/fail, and Reviewer approve/reject events trigger an EWMA (exponentially weighted moving average) update that nudges the weight over time; vendors update their own scorecard instead, so the two never interfere with each other.

### QA weighted voting

- QA no longer requires unanimous agreement. Each level's vote is weighted by its trust weight; the run passes once the weighted ratio reaches `qa_vote_threshold` (default `0.6`). A non-zero test-command exit code still fails the run outright, regardless of the vote.
- If a weighted majority overrides a minority FAILED vote, that dissent is recorded in the QA report and surfaced to the Reviewer as a second check. If a human later overrides a QA failure, the level(s) that voted FAILED get penalized as a false positive.

### Manager performance review

- At the end of each run, the Manager proposes small (±`weight_adjustment_max_delta`, default `0.3`) weight adjustments based on that run's telemetry, clamped to the legal range and written back to config automatically. Vendor scorecards are informational only and are not touched by this review.

### Daily roster

- Before staffing a task, the Manager reads today's roster: which internal staff roles are online (is Ollama reachable?), which vendors are available, and each one's current weight or rating.
- If the assigned level is offline, the task is automatically reassigned to the nearest available level, preferring higher weight/rating when otherwise equally suited.

### Vendor firefighting

- When internal staff keeps struggling on a task (running low on revisions, trust weight has dropped too far, or Ollama is unreachable), the system automatically hands the task to the best-rated available vendor from `backend_escalation_path` that the Developer role's `role_model_routes` contains. A role with only Ollama routes keeps the task. This is a deterministic decision, not a separate model call.

### Internal company memory (brain)

- Owner decisions (`brain remember`, `review revise --reason … --remember`) are put into a `[ROLE_MEMORY]` block in the system prompt of every backend for that role family (codex, agy, ollama and gpt vendors included). A decision is checked against the character budget of the tightest backend the family routes to (2000 for ollama, 6000 for codex and agy) when it is written, so an oversized decision is rejected instead of being cut. Set `role_memory_enabled` to `false` in the config to stop the injection.
- The legacy `memories` table (`brain search`, `brain prune`) is no longer injected into any prompt.
- Each recorded attempt rewrites `memory_report.md` in `.ai-company-*/` (metrics and baseline progress, computed from `brain.db` without a model call). The GUI shows it under reports, and it is kept when a new run starts.
- `brain-training.db`, next to `brain.db`, stores the model calls of a run: role, actual backend, the model that answered, ok/failed, and the system prompt, prompt and output text (each distinct text once). Only the 20 most recent runs are kept. It is never delivered and is left out of approval baselines, but it can contain file contents and secrets: add `brain.db*` and `brain-training.db*` to your project's `.gitignore` so a manual `git add -A` does not commit them.
- Learned memories in `role_memories` come only from gated retrospectives: a repeated Developer failure or a negative event queues one, and the next attempt asks the single `memory_retro_<family>` route for at most 3 items. Code checks every item (lessons only for Developer and at most one per trigger key, at most 300 characters, no prompt markers, must share a word with the trigger events, no near-duplicates) before writing it as a trial memory; QA, Reviewer and Architect memories wait for `brain approve`. The event log (`memory_events`) is written only by fixed code hooks.
- After the baseline (20 recorded attempts, or `role_memory_baseline_override`), the `[ROLE_MEMORY]` block also carries learned memories: up to 3 active or trial Developer lessons (at most one trial) whose trigger files overlap the task or whose trigger key already failed in this attempt, and one active or trial expertise item matching the task or request. When the budget is short, learned memories are left out first (expertise, then trial, then active lessons) and the report lists them. Each injected learned memory is judged once per attempt from the events after its first injection: it becomes active after at least 3 injections with 2 more helped than not helped, and is retired when not helped leads by 2 or after 6 injections still on trial. `brain restore <id>` puts a retired memory back on trial.

### New CLI commands

| Command                                                                 | Description                                                                                                                                              |
| ----------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `weights`                                                               | Show current internal staff trust weights                                                                                                                |
| `weights set <role> <level> <value>`                                    | Manually override a weight                                                                                                                               |
| `roster`                                                                | Show today's available RD/QA roles (staff and vendors)                                                                                                   |
| `vendors`                                                               | Show the paid-vendor scorecard                                                                                                                           |
| `brain search <query>`                                                  | Search the internal company memory                                                                                                                       |
| `brain prune [--keep N]`                                                | Prune old memories, keeping only the most recent N                                                                                                       |
| `brain report [--runs N]`                                               | Show role-memory metrics and baseline progress for the last N attempts                                                                                   |
| `brain list [--role R] [--kind K] [--status S] [--all] [--enforceable]` | List role memories, one per line; retired ones are hidden unless `--all` or `--status` is given; `--enforceable`: only active lessons with a trigger key |
| `brain show <id>`                                                       | Show one role memory with its source events, injections and retirement reason                                                                            |
| `brain remember [--role R] [--kind K] [--replace ID] <text>`            | Save an owner decision (`--role` is a family or `all`; `--kind` is `decision` or `expertise`); `--replace ID` rewrites one                               |
| `brain forget <id>`                                                     | Delete an owner decision, or retire a learned memory with reason `owner`                                                                                 |
| `brain approve <id>`                                                    | Approve a learned QA/Reviewer/Architect memory so it starts its trial                                                                                    |
| `brain restore <id>`                                                    | Put a retired learned memory back on trial with its counts reset                                                                                         |
| `brain enforce <id>`                                                    | Start a normal request to add a test or lint rule for an active lesson with a trigger key; prints the request and exits 1 when a run is in progress      |

### New configuration keys

`worker_weights`, `qa_vote_threshold`, `weight_adjustment_max_delta`, `vendor_scores`, `vendor_hire_min_jobs`, `brain_db`, `fixed_route_order` (see the defaults in `orchestrator/core/config.py`). `fixed_route_order` lists roles whose backend order the router never reorders: their `role_model_routes` are tried in the configured order. The router still picks among Ollama models, which `role_model_tiers` decides.

## Tests and verification

From the repository root, install test dependencies and run the available checks:

```bash
python3 -m pip install requests pytest
python3 -m pytest -q
python3 -m pytest -q test_orchestrator.py
python3 -m pytest -q test_orchestrator.py::test_initialized_orchestrator_fixture_loads_temp_config_and_state
python3 verify_alignment.py
git diff --check
```

The tests use mocks, fixtures, and temporary directories, so they require no external AI credential. A successful pytest run ends with a passing summary and exit code `0`; `verify_alignment.py` checks translation-file structure. `git diff --check` is the available basic whitespace/patch check.

Real workflow execution still needs the selected backend CLI and login, an accessible Ollama server for `ollama` roles, and Git worktree support when `use_worktree` is true. Test commands can be changed with `test_command` in `.ai-company-*/config.json` when the target project needs a different command.

## Scope and limitations

- Specialist selection is dynamic; no CLI command forces RA or Sales for a task.
- AGY auto selectors require `agy models` to succeed; explicit model IDs stay pinned.
- `set-backend` supports only its documented roles and backend values.
- `reset --state` accepts only known workflow states; an unknown value exits with an error and changes nothing.
- AI workflow commands can modify the target project's Git worktree and can incur provider usage or charges.

## Future Direction

This project aims to evolve from a deterministic multi-agent orchestration framework into an AI organization simulator capable of dynamically forming engineering teams, allocating responsibilities, and governing autonomous collaboration.
