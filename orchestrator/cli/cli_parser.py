"""CLI argument parser definitions for orchestrator subcommands."""

from __future__ import annotations

import argparse
from typing import Any

from orchestrator.core.status import STAGE_LABELS
from orchestrator.memory import memory_report

_BRAIN_SUBCOMMANDS: dict[
    str, tuple[str, list[tuple[tuple[str, ...], dict[str, Any]]]]
] = {
    "search": ("Search company memory", [(("query",), {})]),
    "prune": (
        "Prune old memories",
        [
            (
                ("--keep",),
                {
                    "type": int,
                    "default": 200,
                    "help": "Number of most recent memories to keep (default: 200)",
                },
            )
        ],
    ),
    "report": (
        "Show role memory metrics and baseline progress",
        [
            (
                ("--runs",),
                {
                    "type": int,
                    "default": memory_report.DEFAULT_RUNS,
                    "help": "Number of most recent attempts to show (default: 20)",
                },
            )
        ],
    ),
    "list": (
        "List role memories (retired ones only with --all or --status)",
        [
            (("--role",), {"help": "Only this role family (e.g. qa, developer, all)"}),
            (("--kind",), {"choices": ("decision", "lesson", "expertise")}),
            (
                ("--status",),
                {"choices": ("pending_approval", "trial", "active", "retired")},
            ),
            (("--all",), {"action": "store_true", "help": "Include retired"}),
            (
                ("--enforceable",),
                {
                    "action": "store_true",
                    "help": "Only promoted lessons with a trigger key (upgrade candidates)",
                },
            ),
        ],
    ),
    "show": (
        "Show one role memory: source events, injections and retirement reason",
        [(("id",), {"type": int})],
    ),
    "remember": (
        "Save an owner decision (injected into every backend of that role family)",
        [
            (("text",), {}),
            (("--role",), {"help": "Role family (e.g. qa, developer, or all)"}),
            (("--kind",), {"choices": ("decision", "expertise"), "default": None}),
            (
                ("--replace",),
                {"type": int, "help": "Replace the text of this memory id"},
            ),
        ],
    ),
    "forget": (
        "Delete an owner decision or retire a learned memory",
        [(("id",), {"type": int})],
    ),
    "approve": (
        "Approve a learned QA/Reviewer/Architect memory so it starts its trial",
        [(("id",), {"type": int})],
    ),
    "restore": (
        "Put a retired learned memory back on trial with its counts reset",
        [(("id",), {"type": int})],
    ),
    "enforce": (
        "Start a request to add a test or lint rule for an active lesson",
        [(("id",), {"type": int})],
    ),
}
_LOCKED_BRAIN_SUBCOMMANDS = frozenset(
    {"prune", "remember", "forget", "approve", "restore", "enforce"}
)


def _add_brain_parsers(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> None:
    brain_parser = subparsers.add_parser(
        "brain", help="Inspect or prune the internal company memory"
    )
    brain_sub = brain_parser.add_subparsers(dest="brain_command")
    for name, (help_text, arguments) in _BRAIN_SUBCOMMANDS.items():
        sub = brain_sub.add_parser(name, help=help_text)
        for flags, options in arguments:
            sub.add_argument(*flags, **options)


_LOCKED_STAFF_SUBCOMMANDS = frozenset({"promote", "revert"})


def _add_staffing_parsers(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> None:
    subparsers.add_parser(
        "doctor",
        help="Check backend CLIs and configured Ollama models without calling a model",
    )
    subparsers.add_parser(
        "roster", help="Show today's available RD/QA roles (staff and vendors)"
    )
    subparsers.add_parser("vendors", help="Show the paid-vendor scorecard")
    staff_parser = subparsers.add_parser(
        "staff", help="Promote an ollama model to a developer level, or undo it"
    )
    staff_sub = staff_parser.add_subparsers(dest="staff_command")
    staff_sub.add_parser("report", help="List the recorded staff promotions")
    promote = staff_sub.add_parser(
        "promote", help="Route a developer level to a named ollama model"
    )
    promote.add_argument("role", choices=["developer_middle", "developer_senior"])
    promote.add_argument("--model", required=True, help="Installed ollama model")
    revert = staff_sub.add_parser("revert", help="Restore the config of a promotion")
    revert.add_argument("id", type=int)
    revert.add_argument(
        "--force",
        action="store_true",
        help="Revert even if the role's settings changed since the promotion",
    )


def _add_review_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> None:
    review_parser = subparsers.add_parser("review", help="Decide a paused human review")
    review_parser.add_argument(
        "decision",
        choices=[
            "pass",
            "revise",
            "reject",
            "preview-plan",
            "preview-existing",
            "accept-existing",
        ],
    )
    review_parser.add_argument(
        "--reason", help="Owner feedback for revising acceptance criteria in the plan"
    )
    review_parser.add_argument(
        "--snapshot", default="", help="Snapshot ID shown by review preview-existing"
    )
    review_parser.add_argument(
        "--run", action="store_true", help="Continue the workflow after the decision"
    )
    review_parser.add_argument(
        "--reset-revisions",
        action="store_true",
        help="With 'revise': clear the code/plan revision counter first, giving the "
        "auto-revise loop a fresh budget instead of immediately re-pausing if it "
        "was paused for hitting max_revisions. Keeps the current worktree and "
        "tasks -- unlike 'reset', nothing already implemented is discarded.",
    )
    review_parser.add_argument(
        "--remember",
        action="store_true",
        help="With revise --reason: also save the reason as a manager-family owner decision",
    )


def _add_task_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> None:
    task_parser = subparsers.add_parser(
        "task",
        help="Run one routed model call and print the reply (writes no state; "
        "files change only under --target)",
        description="Run one model call through the role's configured routes. The "
        "config is read from the project in the current directory; --workspace is "
        "the directory the cloud CLIs see, and files there change only for the "
        "--target files. Exit "
        "status: 0 success, 3 no model ran (the caller may use its own model), "
        "1 any other failure.",
    )
    task_parser.add_argument("--role", required=True, help="Role whose routes to use")
    task_parser.add_argument(
        "--prompt-file", required=True, help="UTF-8 file holding the prompt"
    )
    task_parser.add_argument(
        "--workspace", required=True, help="Directory the cloud CLIs run in"
    )
    task_parser.add_argument(
        "--target",
        action="append",
        default=None,
        help="Relative file the reply may write; repeatable. Without it the task is "
        "text only",
    )
    task_parser.add_argument(
        "--json", action="store_true", help="Print one JSON line instead of the reply"
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Multi-Agent Orchestrator CLI")
    subparsers = parser.add_subparsers(dest="command", help="Sub-commands")

    subparsers.add_parser(
        "init", help="Initialize the .ai-company folder and configuration"
    )

    start_parser = subparsers.add_parser("start", help="Start a new multi-agent task")
    start_parser.add_argument(
        "prompt", type=str, help="The development task prompt or request"
    )
    start_parser.add_argument(
        "--image",
        action="append",
        default=[],
        help="Screenshot or mockup path for UI/UX visual review; repeat for multiple images",
    )
    start_parser.add_argument(
        "--research",
        action="store_true",
        help="Run Sales and RA research only; skip code delivery roles",
    )

    subparsers.add_parser("step", help="Run the next step in the state machine")
    subparsers.add_parser("run", help="Run the agent loop to completion")
    pause_parser = subparsers.add_parser(
        "pause",
        help="Pause after the current step; use --cancel to cancel a pending pause",
    )
    pause_parser.add_argument("--cancel", action="store_true")
    pause_parser.add_argument(
        "--cancel-model",
        action="store_true",
        help="Cancel the current CLI model call and pause",
    )
    pause_parser.add_argument(
        "--source", choices=("cli", "gui"), default="cli", help=argparse.SUPPRESS
    )
    deliver_parser = subparsers.add_parser(
        "deliver", help="Preview or confirm delivery of a completed workflow"
    )
    delivery_action = deliver_parser.add_mutually_exclusive_group()
    delivery_action.add_argument(
        "--confirm", help="Previously displayed delivery token"
    )
    delivery_action.add_argument(
        "--verify",
        nargs=2,
        metavar=("CRITERION", "STATUS"),
        help="Record a manual acceptance result (passed or failed)",
    )
    delivery_action.add_argument(
        "--revise",
        action="append",
        metavar="CRITERION",
        help="Request revisions for a criterion; repeat to select multiple criteria",
    )
    deliver_parser.add_argument(
        "--snapshot", help="Displayed snapshot ID for verification or revisions"
    )
    deliver_parser.add_argument(
        "--reason",
        help="Observed evidence, revision instructions, or reason to accept pending criteria",
    )
    gui_parser = subparsers.add_parser("gui", help="Open the local workflow dashboard")
    gui_parser.add_argument("--port", type=int, help="HTTP port (defaults to config)")
    continue_parser = subparsers.add_parser(
        "continue",
        help="Auto-resume from wherever the project is: picks approve or revise "
        "for a paused review (auto-clearing the revision counter if needed) and "
        "keeps running. Use when you don't want to think about which command "
        "applies to the current pause.",
    )
    continue_parser.add_argument(
        "--clear-route-failures",
        action="store_true",
        help="Clear cached temporary and contract route failures for the active task before continuing.",
    )
    subparsers.add_parser(
        "status", help="Get current orchestrator status and logs info"
    )
    approve_parser = subparsers.add_parser(
        "approve", help="Approve a workflow paused for owner review"
    )
    approve_parser.add_argument(
        "--run", action="store_true", help="Continue the workflow after approval"
    )
    approve_parser.add_argument(
        "--clear-route-failures",
        action="store_true",
        help="Clear cached temporary and contract route failures for the active task before approval.",
    )
    _add_review_parser(subparsers)

    reject_parser = subparsers.add_parser(
        "reject",
        help="Send the whole project back to PLANNING, keeping the original "
        "request prompt so it gets re-planned from the same ask. Unlike "
        "'reset', nothing has to be re-typed.",
    )
    reject_parser.add_argument(
        "--run", action="store_true", help="Continue the workflow after rejecting"
    )

    reset_parser = subparsers.add_parser(
        "reset",
        help="Full restart: clears the saved request prompt too, so 'start' "
        "must be run again before 'run'. Use 'reject' instead to keep the "
        "same prompt and just re-plan.",
    )
    reset_parser.add_argument(
        "--state",
        choices=sorted(STAGE_LABELS),
        default="PLANNING",
        help="Reset state to a known workflow state (default: PLANNING)",
    )

    backend_parser = subparsers.add_parser(
        "set-backend", help="Set the agent backend for a role"
    )
    backend_parser.add_argument(
        "role",
        choices=[
            "manager",
            "architect",
            "developer",
            "reviewer",
            "qa",
            "assistant",
            "ra",
            "security",
            "sales",
            "sre",
            "devops",
            "uiux",
            "uiux_visual_review",
            "fae",
            "integration",
        ],
        help="The agent role",
    )
    backend_parser.add_argument(
        "backend",
        choices=["ollama", "codex", "agy"],
        help="The backend to use",
    )

    ollama_url_parser = subparsers.add_parser(
        "set-ollama-url", help="Set the Ollama API URL"
    )
    ollama_url_parser.add_argument(
        "url", help="auto, or an explicit Ollama API base URL"
    )

    weights_parser = subparsers.add_parser(
        "weights", help="Show or adjust internal staff trust weights"
    )
    weights_sub = weights_parser.add_subparsers(dest="weights_command")
    weights_set_parser = weights_sub.add_parser(
        "set", help="Manually override a staff weight"
    )
    weights_set_parser.add_argument("role", choices=["rd", "qa"])
    weights_set_parser.add_argument("level", choices=["senior", "middle", "junior"])
    weights_set_parser.add_argument("value", type=float)

    for add_parsers in (_add_staffing_parsers, _add_brain_parsers, _add_task_parser):
        add_parsers(subparsers)

    return parser
