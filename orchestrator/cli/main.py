from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from orchestrator.cli import brain_cli, staff_cli, task_cli
from orchestrator.cli.cli_parser import (
    _LOCKED_BRAIN_SUBCOMMANDS,
    _LOCKED_STAFF_SUBCOMMANDS,
    _build_parser,
)
from orchestrator.cli.owner_actions import (
    _deliver_waiting_workflow,
    apply_approve,
    apply_continue,
    apply_review_decision,
    run_workflow,
    set_pause_request,
)
from orchestrator.cli.run_lifecycle import (
    clear_run_state,
    configure_ollama,
    start_request,
)
from orchestrator.core import doctor
from orchestrator.core.config import DEFAULT_AGY_SELECTOR
from orchestrator.core.log import (
    Colors,
    log_error,
    log_header,
    log_info,
    log_success,
)
from orchestrator.core.state import AgentOrchestrator
from orchestrator.core.status import (
    next_actions,
    read_snapshot,
    router_status_line,
)
from orchestrator.delivery import acceptance, delivery
from orchestrator.memory import memory_inject
from orchestrator.staff import scoring


def _cmd_init(orchestrator: AgentOrchestrator, args: argparse.Namespace) -> int | None:
    try:
        orchestrator.init_project()
    except (RuntimeError, OSError) as error:
        log_error(str(error))
        return 1
    orchestrator.load_config_and_state()
    configure_ollama(orchestrator)
    return None


def _cmd_start(orchestrator: AgentOrchestrator, args: argparse.Namespace) -> int | None:
    started = start_request(
        orchestrator, args.prompt, image_args=args.image, research=args.research
    )
    return None if started else 1


def _cmd_step(orchestrator: AgentOrchestrator, args: argparse.Namespace) -> None:
    orchestrator.step()


def _cmd_run(orchestrator: AgentOrchestrator, args: argparse.Namespace) -> None:
    run_workflow(orchestrator)


def _cmd_pause(orchestrator: AgentOrchestrator, args: argparse.Namespace) -> None:
    if args.cancel_model:
        if args.cancel:
            raise ValueError("--cancel and --cancel-model cannot be combined")
        orchestrator.request_pause(cancel_model=True)
    else:
        set_pause_request(orchestrator, args.cancel, args.source)


def _cmd_deliver(orchestrator: AgentOrchestrator, args: argparse.Namespace) -> int:
    try:
        orchestrator.load_config_and_state()
        if args.verify or args.revise:
            if orchestrator.state.get("state") != "WAITING_FOR_DELIVERY":
                raise acceptance.AcceptanceError(
                    "Workflow is not waiting for delivery."
                )
            if args.verify:
                acceptance.record_manual(
                    orchestrator,
                    args.snapshot or "",
                    args.verify[0],
                    args.verify[1],
                    args.reason or "",
                )
                log_success(
                    "Manual result recorded. Run deliver to review a new snapshot."
                )
            else:
                acceptance.revise(
                    orchestrator,
                    args.snapshot or "",
                    args.revise,
                    args.reason or "",
                )
                log_success(
                    "Acceptance revisions queued. Run continue to start implementation."
                )
            return 0
        if args.snapshot is not None or (
            args.reason is not None and args.confirm is None
        ):
            raise acceptance.AcceptanceError(
                "Use --snapshot with --verify or --revise, and --reason with an acceptance action."
            )
        if orchestrator.state.get(
            "state"
        ) == "WAITING_FOR_DELIVERY" or delivery.is_undelivered_completed(
            orchestrator, orchestrator.state
        ):
            if orchestrator.state.get("state") == "COMPLETED":
                orchestrator.state["state"] = "WAITING_FOR_DELIVERY"
                orchestrator.save_state()
            return _deliver_waiting_workflow(
                orchestrator, args.confirm, args.reason or ""
            )
        if args.reason is not None:
            raise acceptance.AcceptanceError(
                "Acceptance confirmation requires a current delivery preview."
            )
        log_error("No undelivered completed workflow is available.")
        return 1
    except (
        FileNotFoundError,
        json.JSONDecodeError,
        acceptance.AcceptanceError,
    ) as error:
        log_error(f"Project is not ready for delivery: {error}")
        return 1


def _cmd_gui(orchestrator: AgentOrchestrator, args: argparse.Namespace) -> int | None:
    port = args.port
    if port is None and orchestrator.config_path.exists():
        try:
            config = json.loads(orchestrator.config_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            log_error(f"Cannot read GUI configuration: {error}")
            return 1
        port = config.get("gui_port", 8765)
    from orchestrator.cli.gui import serve

    try:
        serve(orchestrator.workspace, 8765 if port is None else port)
    except ValueError as error:
        log_error(str(error))
        return 1
    return None


def _print_status_tasks(tasks: list[dict[str, Any]]) -> None:
    if not tasks:
        print(f"\n{'No tasks parsed yet.'}")
        return
    print(f"\n{'Action Items'} ({len(tasks)} total):")
    for t in tasks:
        status_color = (
            Colors.GREEN if t.get("status") == "completed" else Colors.WARNING
        )
        print(
            f" - [{status_color}{t.get('status')}{Colors.ENDC}] {t.get('id')}: {t.get('description', '')}"
        )


def _cmd_status(
    orchestrator: AgentOrchestrator, args: argparse.Namespace
) -> int | None:
    try:
        from orchestrator.core.runlock import RunLock

        snapshot = read_snapshot(orchestrator.status_path)
        if orchestrator._completed_run_needs_preservation(snapshot):
            snapshot = dict(snapshot)
            snapshot["state"] = "WAITING_FOR_DELIVERY"
        log_header("ORCHESTRATOR STATUS")
        print(
            f"{'Current State:':<20}{Colors.BOLD}{snapshot.get('state', 'unknown')}{Colors.ENDC}"
        )
        print(
            f"{'Plan Revisions:':<20}{snapshot.get('plan_revisions', 0)}/{snapshot.get('max_revisions', 0)}"
        )
        print(
            f"{'Code Revisions:':<20}{snapshot.get('code_revisions', 0)}/{snapshot.get('max_revisions', 0)}"
        )
        _print_status_tasks(snapshot.get("tasks", []))
        holder = RunLock.read_holder(orchestrator.ai_dir)
        print(
            f"\nRunning command: {holder.get('command')} (PID {holder.get('pid')})"
            if holder
            else "\nRunning command: none"
        )
        pause_pending = orchestrator.pause_request_path.exists()
        print(f"Pause request: {'pending' if pause_pending else 'none'}")
        router_off = router_status_line(snapshot)
        if router_off:
            print(router_off)
        print("Next actions:")
        for action in next_actions(
            snapshot, busy=bool(holder), pause_requested=pause_pending
        ):
            print(f" - {action['command']}: {action['description']}")
        if acceptance.awaiting_plan_review(snapshot) and acceptance.plan_rows(snapshot):
            print(" - review preview-plan: Show the proposed acceptance criteria")
        delivery_preview = snapshot.get("delivery", {}).get("preview")
        if delivery_preview:
            print(f"\n{delivery_preview}")
    except (FileNotFoundError, json.JSONDecodeError):
        log_error("No valid status snapshot. Run 'python3 orchestrator.py init' first.")
        return 1
    return None


def _cmd_approve(
    orchestrator: AgentOrchestrator, args: argparse.Namespace
) -> int | None:
    try:
        orchestrator.load_config_and_state()
        if orchestrator.state.get("state") != "WAITING_FOR_OWNER":
            log_error(f"Cannot approve from state: {orchestrator.state.get('state')}")
            return 1
        if not apply_approve(orchestrator, args.clear_route_failures):
            return 1
        if args.run:
            run_workflow(orchestrator)
    except FileNotFoundError:
        log_error(
            "Project not initialized. Please run 'python3 orchestrator.py init' first."
        )
        return 1
    return None


def _preview_plan_criteria(orchestrator: AgentOrchestrator, reason: str | None) -> int:
    if reason is not None or not acceptance.awaiting_plan_review(orchestrator.state):
        raise acceptance.AcceptanceError(
            "The workflow is not waiting for acceptance criteria approval."
        )
    criteria = acceptance.plan_rows(orchestrator.state)
    if criteria:
        print(json.dumps(criteria, ensure_ascii=False, indent=2))
    else:
        log_info("This plan has no per-requirement acceptance criteria.")
    return 0


def _cmd_review(
    orchestrator: AgentOrchestrator, args: argparse.Namespace
) -> int | None:
    try:
        orchestrator.load_config_and_state()
        if orchestrator.state.get("state") != "WAITING_FOR_OWNER":
            log_error(f"Cannot review from state: {orchestrator.state.get('state')}")
            return 1
        if args.decision == "preview-plan":
            return _preview_plan_criteria(orchestrator, args.reason)
        if args.remember:
            overflow = memory_inject.decision_overflow(
                orchestrator, "manager", args.reason.strip()
            )
            if overflow:
                log_error(overflow)
                return 1
        apply_review_decision(
            orchestrator,
            args.decision,
            args.reset_revisions,
            args.snapshot,
            **({"plan_feedback": args.reason} if args.reason is not None else {}),
        )
        if args.remember and not memory_inject.write_owner_memory(
            orchestrator, "manager", "decision", args.reason.strip()
        ):
            log_error(
                "The review decision was applied, but the owner decision was not saved; "
                "run brain remember --role manager … again."
            )
            return 1
        if args.run and args.decision not in {"reject", "preview-existing"}:
            run_workflow(orchestrator)
    except FileNotFoundError:
        log_error(
            "Project not initialized. Please run 'python3 orchestrator.py init' first."
        )
        return 1
    return None


def _cmd_continue(
    orchestrator: AgentOrchestrator, args: argparse.Namespace
) -> int | None:
    try:
        orchestrator.load_config_and_state()
        if not apply_continue(orchestrator, args.clear_route_failures):
            return 1
        run_workflow(orchestrator)
    except FileNotFoundError:
        log_error(
            "Project not initialized. Please run 'python3 orchestrator.py init' first."
        )
        return 1
    return None


def _cmd_reject(
    orchestrator: AgentOrchestrator, args: argparse.Namespace
) -> int | None:
    try:
        orchestrator.load_config_and_state()
        clear_run_state(
            orchestrator, "PLANNING", discard_worktree=True, reason="reject"
        )
        orchestrator.save_state()
        log_success(
            "Project sent back to PLANNING; the original request prompt was kept."
        )
        if args.run:
            run_workflow(orchestrator)
    except FileNotFoundError:
        log_error(
            "Project not initialized. Please run 'python3 orchestrator.py init' first."
        )
        return 1
    return None


def _cmd_reset(orchestrator: AgentOrchestrator, args: argparse.Namespace) -> int | None:
    try:
        orchestrator.load_config_and_state()
        clear_run_state(orchestrator, args.state, discard_worktree=True, reason="reset")
        if orchestrator.request_path.exists():
            orchestrator.request_path.unlink()
        orchestrator.save_state()
        log_success(
            f"State reset to {args.state}; the request prompt was cleared -- "
            "run 'start' again before 'run'."
        )
    except FileNotFoundError:
        log_error(
            "Project not initialized. Please run 'python3 orchestrator.py init' first."
        )
        return 1
    return None


def _save_config_file(
    orchestrator: AgentOrchestrator, changes: Mapping[str, Any]
) -> None:
    try:
        scoring.write_config_changes(orchestrator.config_path, changes)
    except OSError as error:
        raise RuntimeError(
            f"Cannot write {orchestrator.config_path}: {error}; the previous config was kept."
        ) from error


def _routes_for_backend(
    config: Mapping[str, Any], role: str, backend: str
) -> list[list[str]]:
    """Keep the role's existing routes on `backend` (owner model pins); else a default route."""
    kept = [
        list(route)
        for route in config.get("role_model_routes", {}).get(role, [])
        if route[0] == backend
    ]
    return kept or [[backend, DEFAULT_AGY_SELECTOR if backend == "agy" else "auto"]]


def _cmd_set_backend(
    orchestrator: AgentOrchestrator, args: argparse.Namespace
) -> int | None:
    try:
        orchestrator.load_config_and_state()
        roles = (
            ["developer_senior", "developer_middle", "developer_junior"]
            if args.role == "developer"
            else ["qa_senior", "qa_middle", "qa_junior"]
            if args.role == "qa"
            else [args.role]
        )
        routes = {
            role: _routes_for_backend(orchestrator.config, role, args.backend)
            for role in roles
        }
        for role in roles:
            orchestrator.config["backends"][role] = args.backend
        orchestrator.config.setdefault("role_model_routes", {}).update(routes)
        _save_config_file(
            orchestrator,
            {
                "backends": dict.fromkeys(roles, args.backend),
                "role_model_routes": routes,
            },
        )
        log_success(
            f"Successfully configured '{args.role}' backend to '{args.backend}'"
        )
    except FileNotFoundError:
        log_error(
            "Project not initialized. Please run 'python3 orchestrator.py init' first."
        )
        return 1
    return None


def _cmd_set_ollama_url(
    orchestrator: AgentOrchestrator, args: argparse.Namespace
) -> int | None:
    try:
        orchestrator.init_project()
    except OSError as error:
        log_error(str(error))
        return 1
    orchestrator.load_config_and_state()
    orchestrator.config["ollama_url"] = args.url.rstrip("/")
    _save_config_file(orchestrator, {"ollama_url": orchestrator.config["ollama_url"]})
    log_success(f"Ollama API URL set to {orchestrator.config['ollama_url']}")
    return None


def _cmd_weights(
    orchestrator: AgentOrchestrator, args: argparse.Namespace
) -> int | None:
    try:
        orchestrator.load_config_and_state()
    except FileNotFoundError:
        log_error(
            "Project not initialized. Please run 'python3 orchestrator.py init' first."
        )
        return 1
    if args.weights_command == "set":
        if not (scoring.WEIGHT_MIN <= args.value <= scoring.WEIGHT_MAX):
            log_error(
                f"Weight must be between {scoring.WEIGHT_MIN} and {scoring.WEIGHT_MAX}."
            )
            return 1
        orchestrator.config.setdefault("worker_weights", {}).setdefault(args.role, {})[
            args.level
        ] = args.value
        _save_config_file(
            orchestrator, {"worker_weights": {args.role: {args.level: args.value}}}
        )
        log_success(f"Set {args.role}/{args.level} trust weight to {args.value}")
    else:
        log_header("INTERNAL STAFF TRUST WEIGHTS")
        for role, levels in orchestrator.config.get("worker_weights", {}).items():
            for level, weight in levels.items():
                print(f" - {role}/{level}: {weight}")
    return None


def _cmd_roster(
    orchestrator: AgentOrchestrator, args: argparse.Namespace
) -> int | None:
    try:
        orchestrator.load_config_and_state()
    except FileNotFoundError:
        log_error(
            "Project not initialized. Please run 'python3 orchestrator.py init' first."
        )
        return 1
    from orchestrator.staff import roster

    data = roster.snapshot(orchestrator)
    log_header("TODAY'S ROSTER")
    for role, info in data["available_roles"].items():
        status_color = Colors.GREEN if info["status"] == "available" else Colors.FAIL
        score = info.get("weight", info.get("rating"))
        print(
            f" - {role} ({info['type']}, backend={info['backend']}): {status_color}{info['status']}{Colors.ENDC} score={score}"
        )
    if data["unavailable_backends"]:
        print(f"\nUnavailable backends: {', '.join(data['unavailable_backends'])}")
    return None


def _cmd_vendors(
    orchestrator: AgentOrchestrator, args: argparse.Namespace
) -> int | None:
    try:
        orchestrator.load_config_and_state()
    except FileNotFoundError:
        log_error(
            "Project not initialized. Please run 'python3 orchestrator.py init' first."
        )
        return 1
    log_header("VENDOR SCORECARD")
    vendor_scores = orchestrator.config.get("vendor_scores", {})
    if not vendor_scores:
        print("No vendor activity recorded yet.")
    for key, info in vendor_scores.items():
        print(
            f" - {key}: rating={info.get('rating')} jobs={info.get('jobs')} failures={info.get('failures')}"
        )
    return None


def _cmd_brain(orchestrator: AgentOrchestrator, args: argparse.Namespace) -> int | None:
    # Before the load below, which can rewrite state.json: a refusal changes nothing.
    if args.brain_command == "enforce":
        return brain_cli.enforce(orchestrator, args)
    try:
        orchestrator.load_config_and_state()
    except FileNotFoundError:
        log_error(
            "Project not initialized. Please run 'python3 orchestrator.py init' first."
        )
        return 1
    handler = brain_cli.HANDLERS.get(args.brain_command)
    if handler is None:
        log_error(
            "Specify a brain subcommand: search, prune, report, list, show, remember, forget, approve, restore or enforce."
        )
        return 1
    return handler(orchestrator, args)


def _cmd_doctor(orchestrator: AgentOrchestrator, args: argparse.Namespace) -> int:
    if not orchestrator.config_path.exists():
        log_error(
            "Project not initialized. Please run 'python3 orchestrator.py init' first."
        )
        return 1
    try:
        config = doctor.load_config(orchestrator.config_path)
    except (OSError, json.JSONDecodeError, ValueError) as error:
        log_error(f"Cannot read config.json: {error}")
        return 1
    findings = doctor.check(
        config,
        orchestrator.config_path.relative_to(orchestrator.workspace),
        workspace=orchestrator.workspace if orchestrator.has_git else None,
    )
    if not findings:
        log_success("No problems found.")
        return 0
    log_header("DOCTOR FINDINGS")
    for finding in findings:
        print(f" - {finding}")
    return 1


def _cmd_staff(orchestrator: AgentOrchestrator, args: argparse.Namespace) -> int | None:
    try:
        orchestrator.load_config_and_state()
    except FileNotFoundError:
        log_error(
            "Project not initialized. Please run 'python3 orchestrator.py init' first."
        )
        return 1
    handler = staff_cli.HANDLERS.get(args.staff_command)
    if handler is None:
        log_error("Specify a staff subcommand: report, promote or revert.")
        return 1
    return handler(orchestrator, args)


COMMAND_HANDLERS: dict[
    str, Callable[[AgentOrchestrator, argparse.Namespace], int | None]
] = {
    "init": _cmd_init,
    "start": _cmd_start,
    "step": _cmd_step,
    "run": _cmd_run,
    "pause": _cmd_pause,
    "deliver": _cmd_deliver,
    "gui": _cmd_gui,
    "status": _cmd_status,
    "approve": _cmd_approve,
    "review": _cmd_review,
    "continue": _cmd_continue,
    "reject": _cmd_reject,
    "reset": _cmd_reset,
    "set-backend": _cmd_set_backend,
    "set-ollama-url": _cmd_set_ollama_url,
    "weights": _cmd_weights,
    "roster": _cmd_roster,
    "vendors": _cmd_vendors,
    "brain": _cmd_brain,
    "staff": _cmd_staff,
    "doctor": _cmd_doctor,
    "task": task_cli.run_task,
}


def _run_cli(orchestrator: AgentOrchestrator | None = None) -> int | None:
    parser = _build_parser()
    args = parser.parse_args()
    if getattr(args, "remember", False) and args.reason is None:
        parser.error("--remember requires --reason")

    workspace = Path(os.getcwd())
    orchestrator = orchestrator or AgentOrchestrator(workspace)

    handler = COMMAND_HANDLERS.get(args.command)
    if handler is None:
        parser.print_help()
        return None
    return handler(orchestrator, args)


_LOCKED_COMMANDS = {
    "init",
    "start",
    "step",
    "run",
    "continue",
    "approve",
    "review",
    "reject",
    "reset",
    "deliver",
    "set-backend",
    "set-ollama-url",
}


def main() -> int | None:
    from orchestrator.core.runlock import RunLockBusy

    command = sys.argv[1] if len(sys.argv) > 1 else None
    locked = (
        command in _LOCKED_COMMANDS
        or (command == "weights" and len(sys.argv) > 2 and sys.argv[2] == "set")
        or (
            command == "brain"
            and len(sys.argv) > 2
            and sys.argv[2] in _LOCKED_BRAIN_SUBCOMMANDS
        )
        or (
            command == "staff"
            and len(sys.argv) > 2
            and sys.argv[2] in _LOCKED_STAFF_SUBCOMMANDS
        )
    )
    if not locked:
        return _run_cli()

    orchestrator = AgentOrchestrator(Path(os.getcwd()))
    try:
        with orchestrator.execution_lock():
            return _run_cli(orchestrator)
    except RuntimeError as error:
        if isinstance(error.__cause__, RunLockBusy):
            holder = error.__cause__.holder_info
            pid = holder.get("pid", "?")
            started = holder.get("started_at", "unknown time")
            active_command = holder.get("command", "unknown command")
            log_error(
                f"Another command is running: {active_command} (PID {pid}, started {started})."
            )
        else:
            log_error(str(error))
        return 1


if __name__ == "__main__":
    raise SystemExit(main() or 0)
