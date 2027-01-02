"""Task plan schema, staffing normalization, and DEVELOPING_PLAN execution."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from orchestrator.core.errors import ResponseContractError
from orchestrator.core.project_files import (
    missing_target_files,
    project_file_inventory,
)
from orchestrator.core.types import TaskItem, TaskPlanResponse
from orchestrator.delivery import acceptance
from orchestrator.roles.base_agent import (
    REQUEST_FILE_PATTERN,
    declared_request_files,
    missing_request_files,
)
from orchestrator.staff import roster

if TYPE_CHECKING:
    from orchestrator.roles.developer import DeveloperAgent

# Must match orchestrator.cli.main's REFERENCE_BLOCK_START/END: auto-inlined
# reference material (e.g. a spec/plan doc the request pointed at) lives
# between these markers so it isn't mistaken below for an existing
# Markdown file the user wants edited.
_REFERENCE_BLOCK_RE = re.compile(
    r"<!-- REFERENCE-ONLY:START.*?-->.*?<!-- REFERENCE-ONLY:END -->", re.DOTALL
)


def _task_signature(task: TaskItem | Mapping[str, Any]) -> tuple[Any, ...]:
    return tuple(
        task.get(key)
        for key in (
            "id",
            "description",
            "section_heading",
            "complexity",
            "rd_level",
            "qa_level",
        )
    )


def _carry_over_task_state(
    state: Mapping[str, Any],
    tasks: list[dict[str, Any]],
    signature: Callable[[dict[str, Any]], tuple[Any, ...]],
) -> None:
    """Keep completion and per-task state only for tasks a re-plan left unchanged.
    A new task that reuses an old id must not inherit its call count or routes."""
    from orchestrator.core.state import PER_TASK_STATE_KEYS

    previous = state.get("tasks", [])
    old = {signature(t) for t in previous}
    completed = {signature(t) for t in previous if t.get("status") == "completed"}
    for task in tasks:
        if signature(task) in completed:
            task["status"] = "completed"
        if signature(task) not in old:
            for key in PER_TASK_STATE_KEYS:
                (state.get(key) or {}).pop(str(task.get("id")), None)


TASK_PLAN_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "tasks": {"type": "array", "items": {"type": "object"}},
        "staffing": {"type": "object"},
        "specialists": {"type": "array", "items": {"type": "object"}},
        "acceptance_criteria": {
            "type": "array",
            "minItems": 1,
            "maxItems": 30,
            "items": {
                "type": "object",
                "properties": {
                    "requirement": {"type": "string"},
                    "kind": {"type": "string", "enum": ["pytest", "manual"]},
                    "check": {"type": "string"},
                    "task_ids": {
                        "type": "array",
                        "minItems": 1,
                        "items": {"type": "string"},
                    },
                },
                "required": ["requirement", "kind", "check", "task_ids"],
                "additionalProperties": False,
            },
        },
        "plan_notes": {
            "type": "object",
            "properties": {
                key: {"type": "array", "minItems": 1, "items": {"type": "string"}}
                for key in (
                    "current_state",
                    "impact",
                    "expected_changes",
                    "risks",
                    "verification",
                )
            },
            "required": [
                "current_state",
                "impact",
                "expected_changes",
                "risks",
                "verification",
            ],
            "additionalProperties": False,
        },
    },
    "required": [
        "tasks",
        "staffing",
        "specialists",
        "plan_notes",
        "acceptance_criteria",
    ],
    "additionalProperties": True,
}


def _plan_staffing(value: Any) -> dict[str, dict[str, int]]:
    """Normalize the Manager's staffing to {role: {level: int}}; raise ValueError otherwise."""
    error = ValueError(
        "staffing must map each role (rd, qa) to an object of integer senior/middle/junior counts"
    )
    if not isinstance(value, dict):
        raise error
    normalized: dict[str, dict[str, int]] = {}
    for role, levels in value.items():
        if not isinstance(levels, dict):
            raise error
        try:
            normalized[role] = {level: int(count) for level, count in levels.items()}
        except (TypeError, ValueError, OverflowError):
            raise error from None
    return normalized


def is_task_plan_response(response: str, *, require_acceptance: bool = False) -> bool:
    try:
        parsed = json.loads(response.strip())
        if not isinstance(parsed, dict) or not isinstance(parsed.get("tasks"), list):
            return False
        criteria = acceptance.parse_criteria(
            parsed.get("acceptance_criteria"), parsed["tasks"]
        )
        return bool(criteria) or not require_acceptance
    except (AttributeError, KeyError, TypeError, ValueError):
        return False


def _build_planning_input(
    developer: DeveloperAgent, request_text: str, requirements: str
) -> str:
    planning_input = (
        "Original request (authoritative):\n"
        + _REFERENCE_BLOCK_RE.sub("", request_text)
        + "\n\nDerived requirements:\n"
        + requirements
    )
    pending_feedback = developer.orchestrator.state.get("pending_plan_feedback")
    if pending_feedback:
        planning_input += f"\n\nPrevious plan review feedback:\n{pending_feedback}"
    elif (
        developer.orchestrator.state["plan_revisions"] > 0
        and developer.orchestrator.plan_review_path.exists()
    ):
        feedback = developer.orchestrator.plan_review_path.read_text(encoding="utf-8")
        planning_input += f"\n\nPrevious plan review feedback:\n{feedback}"
    return planning_input


def step_developing_plan(developer: DeveloperAgent) -> None:
    from orchestrator.core.log import log_header, log_info, log_success, log_warning

    log_header("2. DEVELOPING PLAN (Developer)")
    with open(developer.orchestrator.requirements_path, "r", encoding="utf-8") as f:
        requirements = f.read()

    request_text = (
        developer.orchestrator.request_path.read_text(encoding="utf-8")
        if developer.orchestrator.request_path.exists()
        else requirements
    )
    missing = missing_request_files(request_text, requirements)
    if missing:
        developer.orchestrator.pause_for_human_review(
            "Requirements",
            f"Saved requirements omitted explicit deliverables: {', '.join(missing)}. "
            "No planning model was called. Retry PLANNING from the preserved original request.",
            "PLANNING",
            "PLANNING",
        )
        return
    planning_input = _build_planning_input(developer, request_text, requirements)

    log_info("Creating structured action items from requirements...")
    capacity = developer.orchestrator.config.get("staffing_limits", {})
    capabilities = {
        "backends": developer.orchestrator.config.get("backends", {}),
        "model_tiers": developer.orchestrator.config.get("model_tiers", {}),
        "role_models": developer.orchestrator.config.get("role_models", {}),
    }
    roster_data = roster.snapshot(developer.orchestrator)
    workload = {
        "requirements_characters": len(planning_input),
        "plan_revisions": developer.orchestrator.state.get("plan_revisions", 0),
        "code_revisions": developer.orchestrator.state.get("code_revisions", 0),
        "roster": roster_data,
    }
    request_text_for_file_detection = _REFERENCE_BLOCK_RE.sub("", request_text)
    target_file_requirements = "\n".join(
        line
        for line in requirements.splitlines()
        if re.search(
            r"預計影響|影響檔案|目標檔案|"
            r"target files|affected files|files to (?:modify|change)",
            line,
            re.IGNORECASE,
        )
    )
    requested_files = []
    for name in re.findall(
        REQUEST_FILE_PATTERN,
        f"{request_text_for_file_detection}\n{target_file_requirements}",
        re.IGNORECASE,
    ):
        path = Path(name)
        target = (developer.orchestrator.workspace / path).resolve()
        if (
            not path.is_absolute()
            and developer.orchestrator.workspace in target.parents
        ):
            requested_files.append(str(path))
    explicit_files = declared_request_files(request_text)
    requested_files = explicit_files or list(dict.fromkeys(requested_files))
    requested_markdown = [
        name for name in requested_files if Path(name).suffix.lower() == ".md"
    ]
    markdown_headings = {}
    for name in requested_markdown:
        markdown_headings[name] = developer._markdown_headings(
            developer.orchestrator.workspace, name
        )
    docs_only = (
        bool(explicit_files)
        or bool(requested_files)
        and any(
            marker in requirements.lower()
            for marker in (
                "only allow modifying",
                "only allowed to modify",
                "only allow adding",
                "only allowed to add",
                "only modify these",
                "只允許修改",
                "僅允許修改",
                "只允許新增",
                "僅允許新增",
            )
        )
    )
    language_rewrite = any(
        marker in f"{request_text}\n{requirements}".lower()
        for marker in (
            "swap",
            "role-swap",
            "exchange",
            "translation",
            "multilingual",
            "localization",
            "互換",
            "交換",
            "語言角色",
            "語系角色",
            "多國語系",
            "整份翻譯",
            "翻譯成",
        )
    )
    whole_file_docs = bool(requested_markdown) and (
        language_rewrite
        or (
            docs_only
            and (
                any(
                    marker in request_text.lower()
                    for marker in (
                        "one task per file",
                        "one task for each",
                        "do not split",
                        "禁止再依 markdown heading 拆分",
                        "每個語系一個 task",
                    )
                )
                or any(
                    not (developer.orchestrator.workspace / name).is_file()
                    for name in requested_markdown
                )
            )
        )
    )
    markdown_task_rule = (
        "For this documentation-only request, create exactly one whole-file task per requested Markdown file. Do not split by heading and do not include section_heading."
        if whole_file_docs
        else "For existing Markdown files, create one task per independent heading-bounded section, set target_files to exactly one file, and add section_heading copied exactly from the heading inventory below."
    )
    file_coverage_rule = (
        f"Cover every requested file and no files outside this list: {json.dumps(requested_files, ensure_ascii=False)}. Related non-Markdown files may share one implementation task; preserve a combined task when revision feedback requests it. Markdown files must follow the heading or whole-file rules above."
        if docs_only or whole_file_docs
        else ""
    )
    existing_tasks = developer.orchestrator.state.get("tasks", [])
    existing_tasks_rule = ""
    if existing_tasks:
        existing_tasks_summary = [
            {
                "id": t.get("id"),
                "description": t.get("description"),
                "target_files": t.get("target_files"),
                "status": t.get("status"),
            }
            for t in existing_tasks
        ]
        existing_tasks_rule = f"\n\nThis is a plan revision, not a fresh start -- these tasks already exist from the current plan (some may already be 'completed'):\n{json.dumps(existing_tasks_summary, ensure_ascii=False)}\n\nFor every existing task whose status is 'completed' and whose files are not implicated by the feedback above, copy its 'id' and 'description' byte-for-byte unchanged into the new plan so it is recognized as already done and is not re-implemented or re-tested. Only add new tasks, or change the id/description of tasks that must actually change to address the feedback. Do not regenerate the whole plan from scratch."
    parse_prompt = f"""Read these project requirements:\n\n{planning_input}\n\nCreate a JSON object with:\n- 'tasks': a flat array of coding tasks. Each has 'id', 'description', non-empty 'target_files' (relative paths), 'status': 'pending', 'complexity' ('routine', 'moderate', or 'complex'), plus independent 'rd_level' and 'qa_level' fields ('junior', 'middle', or 'senior'). Optionally 'new_files': the subset of target_files the task creates; every other target file must already exist in the project files listed below. Include only tasks that modify one or more project files. Never emit planning, inventory, inspection, research, or verification-only tasks. {markdown_task_rule} {file_coverage_rule} Assign isolated repetitive implementation to junior RD, ordinary known-pattern features to middle RD, and architecture, cross-module, security, migration, ambiguity, or design work to senior RD. Set QA level independently based on the testing risk. The Workload below includes today's 'roster': only assign rd_level/qa_level values whose role has status 'available'; if the intended level is 'offline', pick the nearest available level instead. Prefer a level with a higher 'weight' (staff) or 'rating' (vendor) when otherwise equally suited to the task.\n- 'staffing': an allocation based on task count/scope, available capacity, capabilities, and workload below. Include only workers required by the rd_level and qa_level assignments.\n- 'specialists': only include relevant roles: 'sales' for business scope, 'security' for auth/secrets/payment/PII, 'ra' for compliance, 'sre' for monitoring, 'devops' for CI/CD/deployment/containers/rollback, 'uiux' for UI/user flows/accessibility, 'uiux_visual_review' when screenshots/mockups need review, 'fae' for customer environments/hardware/SDK validation, and 'integration' for APIs/protocols/third-party systems. Each item has 'role' and a short 'reason'.\n\nProject files (authoritative; use these exact relative paths):\n{project_file_inventory(developer.orchestrator.workspace, request_text)}\n\nExisting Markdown heading inventory:\n{json.dumps(markdown_headings, ensure_ascii=False)}\n\nAvailable capacity:\n{json.dumps(capacity)}\n\nCapabilities:\n{json.dumps(capabilities)}\n\nWorkload:\n{json.dumps(workload)}{existing_tasks_rule}\n\nThe staffing object must contain rd and qa, each with integer senior, middle, and junior counts. Respond ONLY with valid JSON."""

    parse_prompt += (
        "\nAlso return plan_notes with non-empty string arrays: current_state, impact, "
        "expected_changes, risks, verification. Preserve the original request's constraints "
        "and every revision feedback item in these notes and the implementation tasks. "
        "Distinguish verified observations from inspection still needed; never claim to have "
        "inspected code or run tests without evidence. Describe inspection as a prerequisite "
        "within an implementation task, not a separate read-only task. Include concrete "
        "targeted and full regression commands using the existing project environment, "
        "required failure/recovery cases, and verification limitations. Do not invent test results."
        "\nReturn acceptance_criteria with one item for each owner requirement. Each item contains "
        "requirement (a measurable outcome from the original request), kind ('pytest' or 'manual'), "
        "check, and task_ids (a non-empty list of matching implementation task IDs). Every task "
        "must be covered. Use 'pytest' only with an exact relative pytest node ID "
        "(including the parameter ID when applicable) that the configured QA command can report. "
        "The check is a node ID, not a command. For 'manual', specify the environment, steps, "
        "and observable pass condition for the owner. Keep each requirement and check under "
        "500 characters. Use manual checks for Markdown-only plans, where QA reviews the "
        "documents without running pytest. The system assigns criterion IDs. The default QA "
        "command uses verbose output when a pytest criterion is approved."
        f"\nConfigured QA command: {developer.orchestrator.config.get('test_command', 'git diff --stat')}"
    )
    try:
        parsed_items_raw = developer.call_manager(
            parse_prompt,
            "You are a Project Manager. Output exactly one valid JSON object, with no Markdown fences, comments, explanation, headings, or prose. The first character must be { and the last character must be }.",
            lambda response: is_task_plan_response(response, require_acceptance=True),
            TASK_PLAN_SCHEMA,
        )
    except ResponseContractError as error:
        developer.orchestrator.pause_for_human_review(
            "Manager", str(error), "DEVELOPING_PLAN", "DEVELOPING_PLAN"
        )
        return

    # Clean potential markdown wrapping
    clean_json = parsed_items_raw.strip()

    try:
        parsed = json.loads(clean_json)
        plan_obj: TaskPlanResponse | None = (
            cast(TaskPlanResponse, parsed) if isinstance(parsed, dict) else None
        )
        tasks = parsed if isinstance(parsed, list) else parsed["tasks"]
        raw_criteria = (
            plan_obj.get("acceptance_criteria") if plan_obj is not None else None
        )
        if not isinstance(tasks, list):
            raise ValueError("tasks must be a JSON array")
        if not tasks:
            raise ValueError("Manager returned no file-change tasks")
        for task in tasks:
            if not isinstance(task, dict):
                raise ValueError("each task must be an object")
        if docs_only or whole_file_docs:
            files = requested_files
            allowed = set(files)
            markdown_allowed = set(requested_markdown)
            for task in tasks:
                targets = task.get("target_files")
                if (
                    not isinstance(targets, list)
                    or not targets
                    or not all(
                        isinstance(path, str) and path in allowed for path in targets
                    )
                ):
                    raise ValueError(
                        "Task targets must stay within the requested files"
                    )
                if any(path in markdown_allowed for path in targets) and (
                    len(targets) != 1
                    or (
                        not whole_file_docs
                        and task.get("section_heading")
                        not in markdown_headings[targets[0]]
                    )
                ):
                    raise ValueError(
                        "Markdown tasks require one file and a valid heading unless whole-file mode applies"
                    )
            if whole_file_docs:
                by_file: dict[str, dict[str, Any]] = {}
                code_tasks = []
                for task in tasks:
                    targets = task.get("target_files")
                    if targets[0] in markdown_allowed:
                        if raw_criteria is not None and targets[0] in by_file:
                            raise ValueError(
                                f"Use one task for {targets[0]} so acceptance criteria have a clear task mapping."
                            )
                        task.pop("section_heading", None)
                        by_file.setdefault(targets[0], task)
                    else:
                        code_tasks.append(task)
                tasks = list(by_file.values()) + code_tasks
            covered = {path for task in tasks for path in task["target_files"]}
            if covered != allowed:
                raise ValueError("Manager tasks must cover every requested file")
        if isinstance(parsed, dict):
            developer.orchestrator.state["staffing"] = _plan_staffing(
                parsed.get("staffing", developer.orchestrator.state.get("staffing", {}))
            )
            specialists = parsed.get("specialists", [])
            developer.orchestrator.state["specialists"] = [
                item
                for item in specialists
                if isinstance(item, dict)
                and item.get("role")
                in {
                    "sales",
                    "security",
                    "ra",
                    "sre",
                    "devops",
                    "uiux",
                    "uiux_visual_review",
                    "fae",
                    "integration",
                }
            ]
            developer.orchestrator.ensure_visual_review_specialist()
        for task in tasks:
            if (
                not isinstance(task, dict)
                or not task.get("id")
                or not task.get("description")
            ):
                raise ValueError("each task requires id and description")
            task["status"] = "pending"
            target_files = task.get("target_files", [])
            if (
                not isinstance(target_files, list)
                or not target_files
                or not all(
                    isinstance(path, str)
                    and path
                    and not Path(path).is_absolute()
                    and developer.orchestrator.workspace
                    in (developer.orchestrator.workspace / path).resolve().parents
                    for path in target_files
                )
            ):
                raise ValueError("each task requires non-empty relative target_files")
            description_lower = str(task.get("description", "")).lower()
            navigation_only = (
                whole_file_docs
                and any(
                    marker in description_lower
                    for marker in (
                        "language navigation",
                        "language-switcher",
                        "navigation",
                        "語言導覽",
                        "語系導覽",
                        "導覽",
                        "导航",
                    )
                )
                and any(
                    marker in description_lower
                    for marker in (
                        "leave body",
                        "body content",
                        "otherwise unchanged",
                        "preserve",
                        "保留",
                        "不變",
                        "保持",
                    )
                )
            )
            if navigation_only:
                task["output_contract"] = {
                    "format": "file_edits",
                    "response_must_start_with": "[FILE_EDIT_START:",
                    "allow_prose": False,
                }
            elif task.get("section_heading"):
                task["output_contract"] = {
                    "format": "markdown_section_replacements",
                    "response_must_start_with": "[SECTION_EDIT_START:",
                    "allow_prose": False,
                }
            else:
                task["output_contract"] = {
                    "format": "file_blocks",
                    "response_must_start_with": "[FILE_START:",
                    "allow_prose": False,
                }
            sole_markdown_target = (
                len(target_files) == 1
                and Path(target_files[0]).suffix.lower() == ".md"
                and task["output_contract"]["format"] == "file_blocks"
            )
            if (
                whole_file_docs
                and any(Path(path).suffix.lower() == ".md" for path in target_files)
                and (
                    language_rewrite
                    and any(
                        Path(path).name in {"README.md", "README_en.md"}
                        for path in target_files
                    )
                    or any(
                        marker in str(task.get("description", "")).lower()
                        for marker in (
                            "swap",
                            "interchange",
                            "full body",
                            "full content",
                            "互換",
                            "交換",
                            "完整內容",
                            "整份",
                        )
                    )
                )
            ) or sole_markdown_target:
                task["output_contract"]["allow_markdown_heading_changes"] = True
            if task.get("complexity") not in {"routine", "moderate", "complex"}:
                task["complexity"] = "complex"
            legacy_level = task.get("assignee_level", "senior")
            for role in ("rd", "qa"):
                level_key = f"{role}_level"
                if task.get(level_key) not in {"junior", "middle", "senior"}:
                    task[level_key] = (
                        legacy_level
                        if legacy_level in {"junior", "middle", "senior"}
                        else "senior"
                    )
        criteria = acceptance.parse_criteria(raw_criteria, tasks)
        bases = [
            developer.orchestrator.workspace,
            developer.orchestrator.ai_dir / "worktree",
        ]
        kept = [p for t in existing_tasks for p in t.get("target_files") or []]
        if absent := missing_target_files(tasks, bases, {*requested_files, *kept}):
            raise ValueError(
                f"Target files do not exist and are not listed in new_files: {', '.join(absent)}"
            )
        roster.reassign_unavailable_levels(
            tasks,
            roster_data,
            "rd_level",
            "developer",
            developer.orchestrator.state.get("staffing", {}),
        )
        roster.reassign_unavailable_levels(
            tasks,
            roster_data,
            "qa_level",
            "qa",
            developer.orchestrator.state.get("staffing", {}),
        )
        target_files = list(
            dict.fromkeys(path for task in tasks for path in task["target_files"])
        )
        plan = "# Implementation Plan\n\n## Target Files\n" + "".join(
            f"- `{path}`\n" for path in target_files
        )
        plan += (
            "\n## Original Scope and Acceptance Criteria\n"
            + _REFERENCE_BLOCK_RE.sub("", request_text).strip()
            + "\n"
        )
        notes = parsed.get("plan_notes", {}) if isinstance(parsed, dict) else {}
        if not isinstance(notes, dict):
            raise ValueError("plan_notes must be an object")
        for key, title in (
            ("current_state", "Current State and Inspection"),
            ("impact", "Impact"),
            ("expected_changes", "Expected Behavior Changes"),
            ("risks", "Risks"),
            ("verification", "Acceptance Checks"),
        ):
            items = notes.get(key)
            if items is None:
                continue
            if (
                not isinstance(items, list)
                or not items
                or not all(isinstance(item, str) and item.strip() for item in items)
            ):
                raise ValueError(f"plan_notes.{key} requires non-empty strings")
            plan += f"\n## {title}\n" + "".join(f"- {item}\n" for item in items)
        if criteria:
            plan += "\n## Per-Requirement Acceptance\n"
            for item in criteria:
                task_ids = ", ".join(item["task_ids"])
                plan += (
                    f"\n### {item['id']}\n"
                    f"- Requirement: {item['requirement']}\n"
                    f"- Tasks: {task_ids}\n"
                    f"- Check ({item['kind']}): {item['check']}\n"
                )
        requires_owner_approval = bool(criteria) or bool(
            re.search(
                r"(?:經|等|待)[^\n。]{0,40}(?:owner|我|人工|使用者)[^\n。]{0,20}(?:核准|批准|同意)|(?:owner|user|human) approval|wait for (?:my|owner) approval",
                request_text,
                re.IGNORECASE,
            )
        )
        plan += "\n## Approval Gate\n" + (
            "- After Architect approval, wait for explicit owner approval before IMPLEMENTING.\n"
            if requires_owner_approval
            else "- Architect must approve the plan before IMPLEMENTING.\n"
        )
        plan += "\n## Implementation Steps\n" + "".join(
            f"- {task['description']}\n" for task in tasks
        )
        markdown_only = all(
            Path(path).suffix.lower() == ".md"
            for task in tasks
            for path in task["target_files"]
        )
        verification = (
            "- Check Markdown structure, links, and code fences in the changed documentation.\n"
            if markdown_only
            else "- Run the configured test command.\n"
        )
        plan += f"\n## Verification\n{verification}- Run `git diff --check`.\n"
        developer.orchestrator.plan_path.write_text(plan, encoding="utf-8")
        log_success(
            f"Implementation plan generated and saved to {developer.orchestrator.plan_path}"
        )
        developer.orchestrator.allocate_workers("rd", tasks)
        developer.orchestrator.allocate_workers("qa", tasks)
        # Retain completed work and counters only for unchanged tasks.
        _carry_over_task_state(developer.orchestrator.state, tasks, _task_signature)
        developer.orchestrator.state["tasks"] = tasks
        if criteria:
            developer.orchestrator.state["acceptance_criteria"] = criteria
        else:
            developer.orchestrator.state.pop("acceptance_criteria", None)
        developer.orchestrator.state["plan_requires_owner_approval"] = (
            requires_owner_approval
        )
        developer.orchestrator.state.pop("pending_plan_feedback", None)
        developer.orchestrator.save_state()
        developer.orchestrator.write_agent_context()
        with open(developer.orchestrator.action_items_path, "w", encoding="utf-8") as f:
            json.dump(tasks, f, indent=2)
        log_success(
            f"Saved {len(tasks)} tasks to {developer.orchestrator.action_items_path}"
        )
    except (json.JSONDecodeError, KeyError, TypeError, ValueError) as e:
        log_warning(f"Could not create file-change tasks. Error: {e}")
        developer.orchestrator.pause_for_human_review(
            "Manager",
            f"Invalid implementation plan: {e}\n\n{parsed_items_raw}",
            "DEVELOPING_PLAN",
            "DEVELOPING_PLAN",
        )
        return

    developer.orchestrator.state["state"] = "REVIEWING_PLAN"
    developer.orchestrator.save_state()
