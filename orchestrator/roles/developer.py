from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from orchestrator.core.errors import (
    DeveloperCallLimitReached,
    ImplementationApprovalError,
    ResponseContractError,
)
from orchestrator.memory import role_memory
from orchestrator.roles import file_blocks, task_planning
from orchestrator.roles.base_agent import BaseAgent
from orchestrator.roles.qa import qa_excerpt, qa_test_excerpt
from orchestrator.staff import scoring

if TYPE_CHECKING:
    from orchestrator.core.state import AgentOrchestrator

_MISSING_PLAN_ERROR = (
    "Requirements or plan missing, so IMPLEMENTING cannot run. "
    "Use 'reject' to re-plan the same request, or 'reset' to start over."
)


# Per-task records each file-scoped subtask copies from the task it was split from.
_SPLIT_INHERITED_STATE_KEYS = (
    "task_developer_promotions",
    "task_failed_model_routes",
    "task_first_routes",
)


def _revision_feedback(orchestrator: AgentOrchestrator, task_description: str) -> str:
    """Prior QA, test and review evidence for a revision prompt."""
    feedback = ""
    if orchestrator.qa_report_path.exists():
        with open(orchestrator.qa_report_path, "r", encoding="utf-8") as f:
            feedback += f"\n--- QA Feedback (full record: {orchestrator.qa_report_path}) ---\n{qa_excerpt(f.read(), 2400)}\n"
    path = orchestrator.test_results_path
    if path.exists():
        # newline="" keeps "\r\n" so the output still matches the task description.
        with open(path, "r", encoding="utf-8", newline="") as f:
            text = f.read()
        output = text.partition("\nOutput:\n")[2]
        if output and qa_test_excerpt(output) in task_description:
            command_line = text.split("\n", 1)[0]
            body = f"{command_line}\nThe test output is already included in the task description above."
        else:
            body = qa_test_excerpt(text.replace("\r\n", "\n").replace("\r", "\n"))
        feedback += f"\n--- Test Results (full record: {path}) ---\n{body}\n"
    if orchestrator.reviewer_output_path.exists():
        with open(orchestrator.reviewer_output_path, "r", encoding="utf-8") as f:
            feedback += f"\n--- Code Review Feedback (full record: {orchestrator.reviewer_output_path}) ---\n{qa_excerpt(f.read(), 2400)}\n"
    return feedback


class DeveloperAgent(BaseAgent):

    def _markdown_headings(self, base_dir: Path, filepath: str) -> list[str]:
        return file_blocks.markdown_headings(base_dir, filepath)

    def _section_heading_for_file(
        self,
        base_dir: Path,
        filepath: str,
        requested_heading: str | None,
        reference_headings: list[str] | None = None,
    ) -> str | None:
        return file_blocks.section_heading_for_file(
            base_dir, filepath, requested_heading, reference_headings
        )

    @staticmethod
    def _file_scoped_contract(
        base_dir: Path, filepath: str, heading: str | None
    ) -> dict[str, Any]:
        return file_blocks.file_scoped_contract(base_dir, filepath, heading)

    def _reference_headings_for_fix_task(
        self,
        tasks: Sequence[Mapping[str, Any]],
        task: Mapping[str, Any],
        base_dir: Path,
    ) -> list[str]:
        return file_blocks.reference_headings_for_fix_task(tasks, task, base_dir)

    def step_developing_plan(self) -> None:
        return task_planning.step_developing_plan(self)

    def parse_and_write_files(
        self,
        text: str,
        allowed_files: list[str] | None = None,
        dry_run: bool = False,
        allowed_heading: str | None = None,
        allow_markdown_heading_changes: bool = False,
        validation_errors: list[str] | None = None,
    ) -> list[str]:
        return file_blocks.parse_and_write_files(
            self.orchestrator,
            text,
            allowed_files=allowed_files,
            dry_run=dry_run,
            allowed_heading=allowed_heading,
            allow_markdown_heading_changes=allow_markdown_heading_changes,
            validation_errors=validation_errors,
        )

    def retry_task_or_pause(self, task: dict[str, Any], error: str) -> None:
        from orchestrator.core.errors import developer_error_signature
        from orchestrator.core.log import log_info, log_warning

        task_id = str(task.get("id", ""))
        signatures = self.orchestrator.state.setdefault(
            "task_error_signatures", {}
        ).setdefault(task_id, {})
        signature = developer_error_signature(error)
        signatures[signature] = int(signatures.get(signature, 0)) + 1
        role_memory.record_task_error(self.orchestrator, task, error)
        if signatures[signature] >= 3:
            feedback = (
                f"Task {task_id} repeated the same Developer failure "
                f"{signatures[signature]} times. Failure details: {error[:1200]}"
            )
            log_warning(
                f"Repeated Developer failure signature for {task_id}; requesting plan reconsideration."
            )
            self.orchestrator.escalate_to_replan_or_pause(
                "Developer", feedback, "IMPLEMENTING", "IMPLEMENTING"
            )
            return

        self.orchestrator.escalate_developer_backend()
        self.orchestrator.maybe_hire_vendor(task)
        max_revisions = self.orchestrator.config.get("max_revisions", 2)
        revisions = int(task.get("revisions", 0))
        if revisions < max_revisions:
            task["revisions"] = revisions + 1
            task["last_error"] = error
            self.orchestrator.state["state"] = "IMPLEMENTING"
            self.orchestrator.state["last_developer_error"] = error
            self.orchestrator.save_state()
            self.orchestrator.action_items_path.write_text(
                json.dumps(self.orchestrator.state["tasks"], indent=2), encoding="utf-8"
            )
            log_info(
                f"Revising task {task['id']} (Revision {task['revisions']}/{max_revisions})..."
            )
            return
        self.orchestrator.pause_for_human_review(
            "Developer", error, "IMPLEMENTING", "IMPLEMENTING"
        )

    def _call_developer_guarded(
        self,
        task: dict[str, Any],
        role: str,
        prompt: str,
        system_prompt: str,
        validator: Callable[[str], bool] | None,
    ) -> str:
        """One Developer call; files it changed itself instead of returning blocks are reverted."""
        from orchestrator.core.log import log_warning
        from orchestrator.delivery import verification

        self.orchestrator.prepare_implementation()
        before = verification.direct_write_snapshot(self.orchestrator)
        reverted = []
        try:
            output = self.call_agent(
                role, prompt, system_prompt, response_validator=validator
            )
        finally:
            reverted = verification.revert_direct_writes(self.orchestrator, before)
            if reverted:
                task.setdefault("reverted_direct_writes", []).append(reverted)
                log_warning(
                    f"Task {task['id']}: reverted files the Developer changed "
                    f"directly: {', '.join(reverted)}"
                )
        if reverted:
            raise verification.DirectWriteRejected(
                f"Task {task['id']}: the Developer changed files directly instead of "
                f"returning the required blocks; the orchestrator reverted them: "
                f"{', '.join(reverted)}. Return only the required blocks and do not "
                "edit files."
            )
        return output

    def _handle_route_failure(self, task: dict[str, Any], error: RuntimeError) -> None:
        """Every route failed; an input that fit none of them costs no retry."""
        from orchestrator.backends import backends, ollama_client
        from orchestrator.core.log import log_warning

        if not isinstance(error, ollama_client.InputContextExceeded):
            self.retry_task_or_pause(task, str(error))
            return
        # No model ran, so none of retry_task_or_pause's bookkeeping applies:
        # no score, vendor hire, error lesson, signature, revision or last_error.
        state = self.orchestrator.state
        role = state.get("last_developer_role", "developer_senior")
        current = backends._effective_developer_role(self.orchestrator, role)
        promoted = backends.NEXT_DEVELOPER_ROLE.get(current)
        if promoted is None:
            self.orchestrator.pause_for_human_review(
                "Developer",
                f"Task {task['id']} does not fit the context of any {current} "
                f"route; no model ran. {error} Shorten or split the task, raise "
                f"ollama_num_ctx within hardware limits, or give {current} a "
                "route with a larger context, then continue.",
                "IMPLEMENTING",
                "IMPLEMENTING",
            )
            return
        promotions = state.setdefault("task_developer_promotions", {})
        promotions.setdefault(task["id"], {})[role] = promoted
        task.setdefault("context_promotions", []).append(
            {"from": current, "to": promoted, "reason": str(error)[:1200]}
        )
        log_warning(
            f"Task {task['id']}: input does not fit any {current} route "
            f"({str(error)[:300]}); promoted to {promoted} without a score or "
            "revision cost."
        )
        state["state"] = "IMPLEMENTING"
        self.orchestrator.save_state()
        self.orchestrator.action_items_path.write_text(
            json.dumps(state["tasks"], indent=2), encoding="utf-8"
        )

    def _record_task_completed(
        self, task: dict[str, Any], effective_role: str, backend: str
    ) -> None:
        """Mark the task done, log it for role memory, and score a first-pass success."""
        task["status"] = "completed"
        role_memory.record_task_completed(self.orchestrator, task)
        if int(task.get("revisions", 0)) == 0:
            effective_level = effective_role.rsplit("_", 1)[-1]
            scoring.record_worker_event(
                self.orchestrator,
                "rd",
                effective_level,
                self.orchestrator.delivered_backend(effective_role, backend),
                effective_role,
                1.0,
            )

    def step_implementing(self) -> None:
        from orchestrator.backends.cloud_routing import ModelDiscoveryError
        from orchestrator.core.log import log_header, log_info, log_success, log_warning

        log_header("4. IMPLEMENTING CODE (Developer)")
        if (
            not self.orchestrator.requirements_path.exists()
            or not self.orchestrator.plan_path.exists()
        ):
            raise RuntimeError(_MISSING_PLAN_ERROR)

        tasks = self.orchestrator.state.get("tasks", [])
        for task in tasks:
            if task.get("status") != "pending" or not str(
                task.get("id", "")
            ).startswith("FIX-"):
                continue
            section_base = self.orchestrator.workspace
            worktree = self.orchestrator.ai_dir / "worktree"
            if self.orchestrator.config.get("use_worktree", True) and worktree.exists():
                section_base = worktree
            reference_headings = self._reference_headings_for_fix_task(
                tasks, task, section_base
            )
            for filepath in task.get("target_files", []):
                if len(task.get("target_files", [])) != 1:
                    break
                heading = self._section_heading_for_file(
                    section_base,
                    filepath,
                    task.get("section_heading"),
                    reference_headings,
                )
                if heading:
                    task["section_heading"] = heading
                    log_info(
                        f"Scoped {task['id']} to damaged section {task['section_heading']}."
                    )
                task["output_contract"] = self._file_scoped_contract(
                    section_base, filepath, heading
                )
                break
        for task in list(tasks):
            if task.get("status") != "pending":
                continue
            is_fix = str(task.get("id", "")).startswith("FIX-")
            target_files = task.get("target_files") or (
                list(
                    dict.fromkeys(
                        path
                        for existing_task in tasks
                        for path in existing_task.get("target_files", [])
                    )
                )
                if is_fix
                else []
            )
            if len(target_files) <= 1:
                continue
            section_base = self.orchestrator.workspace
            worktree = self.orchestrator.ai_dir / "worktree"
            if self.orchestrator.config.get("use_worktree", True) and worktree.exists():
                section_base = worktree
            existing_targets = all(
                (section_base / path).is_file() for path in target_files
            )
            has_existing_target = any(
                (section_base / path).is_file() for path in target_files
            )
            if (
                not is_fix
                and not (has_existing_target and not existing_targets)
                and sum(
                    (section_base / path).stat().st_size
                    for path in target_files
                    if (section_base / path).is_file()
                )
                <= 40_000
            ):
                continue
            task_index = tasks.index(task)
            task_id = task["id"]
            reference_headings = self._reference_headings_for_fix_task(
                tasks, task, section_base
            )
            split_tasks = []
            for index, path in enumerate(target_files, 1):
                heading = self._section_heading_for_file(
                    section_base,
                    path,
                    task.get("section_heading"),
                    reference_headings,
                )
                split_task = {
                    **task,
                    "id": f"{task_id}-{index}",
                    "target_files": [path],
                    "output_contract": self._file_scoped_contract(
                        section_base, path, heading
                    ),
                }
                if heading:
                    split_task["section_heading"] = heading
                split_tasks.append(split_task)
            tasks[task_index : task_index + 1] = split_tasks
            for state_key in _SPLIT_INHERITED_STATE_KEYS:
                task_state = cast(dict[str, Any], self.orchestrator.state).setdefault(
                    state_key, {}
                )
                inherited = task_state.pop(task_id, None)
                if inherited is not None:
                    for split_task in split_tasks:
                        task_state[split_task["id"]] = inherited.copy()
            if self.orchestrator.state.get("active_task_id") == task_id:
                self.orchestrator.state.pop("active_task_id")
            log_info(
                f"Split multi-file task {task_id} into {len(split_tasks)} file-scoped tasks."
            )
            self.orchestrator.save_state()
            with open(self.orchestrator.action_items_path, "w", encoding="utf-8") as f:
                json.dump(tasks, f, indent=2)
        pending_tasks = [t for t in tasks if t["status"] == "pending"]

        if not pending_tasks:
            log_success("All tasks are already marked completed.")
            self.orchestrator.state.pop("active_task_id", None)
            self.orchestrator.state["state"] = "TESTING"
            self.orchestrator.save_state()
            return

        log_info(
            f"Found {len(pending_tasks)} pending tasks out of {len(tasks)} total tasks."
        )

        developer_logs = []
        _, rd_assignments = self.orchestrator.allocate_workers("rd", tasks)
        for task in pending_tasks:
            self.orchestrator.state["active_task_id"] = task["id"]
            task_description = task.get("implementation_scope") or task["description"]
            log_info(f"Implementing Task {task['id']}: {task_description}")
            description = task_description.lstrip().lower()
            if not task.get("target_files") and description.startswith(
                (
                    "inventory ",
                    "inspect ",
                    "review ",
                    "verify ",
                    "validate ",
                    "盤點",
                    "檢查",
                    "審查",
                    "驗證",
                )
            ):
                log_info(
                    f"Task {task['id']} is read-only; no developer response required."
                )
                task["status"] = "completed"
                self.orchestrator.state.pop("active_task_id", None)
                self.orchestrator.save_state()
                with open(
                    self.orchestrator.action_items_path, "w", encoding="utf-8"
                ) as f:
                    json.dump(tasks, f, indent=2)
                continue
            worker_id = rd_assignments[task["id"]]
            _, level, agent_number = worker_id.rsplit("-", 2)
            agent_role = f"developer_{level}"
            task_promotions = self.orchestrator.state.setdefault(
                "task_developer_promotions", {}
            ).setdefault(task["id"], {})
            effective_role = task_promotions.get(agent_role, agent_role)
            backend = self.orchestrator.get_backend(effective_role)

            target_files = task.get("target_files", [])
            if not target_files and str(task.get("id", "")).startswith(
                ("FIX-", "HUMAN-REVIEW-")
            ):
                target_files = list(
                    dict.fromkeys(
                        path
                        for existing_task in tasks
                        for path in existing_task.get("target_files", [])
                    )
                )
                task["target_files"] = target_files
                task["output_contract"] = {
                    "format": "file_blocks",
                    "response_must_start_with": "[FILE_START:",
                    "allow_prose": False,
                }
            machine_contract = {
                "stage": "IMPLEMENTING",
                "allowed_actions": ["modify_files"],
                "target_files": target_files,
                "output_contract": task.get("output_contract", {}),
            }
            base_dir = self.orchestrator.workspace
            worktree = self.orchestrator.ai_dir / "worktree"
            if self.orchestrator.config.get("use_worktree", True) and worktree.exists():
                base_dir = worktree
            if task.get("section_heading"):
                # A scoped repair is always section-based, even if an older
                # persisted task still carries the file-level contract.
                task["output_contract"] = {
                    "format": "markdown_section_replacements",
                    "response_must_start_with": "[SECTION_EDIT_START:",
                    "allow_prose": False,
                }
            use_section_blocks = (
                bool(task.get("section_heading"))
                and bool(target_files)
                and all(
                    Path(filepath).suffix.lower() == ".md"
                    and (base_dir / filepath).is_file()
                    and task["section_heading"]
                    in self._markdown_headings(base_dir, filepath)
                    for filepath in target_files
                )
            )
            if task.get("section_heading") and not use_section_blocks:
                task.pop("section_heading", None)
                task["output_contract"] = {
                    "format": "file_blocks",
                    "response_must_start_with": "[FILE_START:",
                    "allow_prose": False,
                }
                machine_contract["output_contract"] = task["output_contract"]
            if use_section_blocks:
                machine_contract["output_contract"] = {
                    "format": "markdown_section_replacements",
                    "response_must_start_with": "[SECTION_EDIT_START:",
                    "allow_prose": False,
                }
                if task.get("section_heading"):
                    machine_contract["section_heading"] = task["section_heading"]
            if (
                not use_section_blocks
                and len(target_files) > 1
                and task.get("output_contract", {}).get("format") == "file_blocks"
                and all((base_dir / filepath).is_file() for filepath in target_files)
            ):
                task["output_contract"] = {
                    "format": "file_edits",
                    "response_must_start_with": "[FILE_EDIT_START:",
                    "allow_prose": False,
                }
                machine_contract["output_contract"] = task["output_contract"]
            use_file_edits = (
                task.get("output_contract", {}).get("format") == "file_edits"
            )
            current_files = []
            for filepath in target_files:
                target_path = (base_dir / filepath).resolve()
                if base_dir in target_path.parents and target_path.is_file():
                    current_content = target_path.read_text(encoding="utf-8")
                    section_heading = task.get("section_heading")
                    if section_heading:
                        lines = current_content.splitlines(keepends=True)
                        indices = [
                            i
                            for i in file_blocks._markdown_heading_indices(lines)
                            if lines[i].rstrip("\r\n") == section_heading
                        ]
                        heading_match = re.match(r"^(#{1,6})\s+\S", section_heading)
                        if len(indices) == 1 and heading_match:
                            start = indices[0]
                            section_level = len(heading_match.group(1))
                            end = file_blocks._markdown_section_end(
                                lines, start, section_level
                            )
                            current_content = "".join(lines[start:end])
                    current_files.append(
                        f"[CURRENT_FILE: {filepath}]\n"
                        f"{current_content}\n"
                        f"[END_CURRENT_FILE: {filepath}]"
                    )
            if (
                (base_dir / "README.md").is_file()
                and any(
                    Path(filepath).name.startswith("README_")
                    and Path(filepath).suffix.lower() == ".md"
                    for filepath in target_files
                )
                and "README.md" not in target_files
            ):
                current_files.append(
                    "[READ_ONLY_REFERENCE: README.md]\n"
                    + (base_dir / "README.md").read_text(encoding="utf-8")
                    + "\n[END_READ_ONLY_REFERENCE: README.md]"
                )

            allow_markdown_heading_changes = bool(
                task.get("output_contract", {}).get("allow_markdown_heading_changes")
            )
            heading_rule = (
                "Preserve all unrelated content; this explicit full-file rewrite may replace existing Markdown headings when required by the task."
                if allow_markdown_heading_changes
                else "Preserve all unrelated content and existing Markdown headings."
            )
            prompt = (
                "Implement this single task in the workspace root.\n"
                f"Task ID: {task['id']}\n"
                f"Exclusive writable files: {json.dumps(target_files)}\n"
                f"Description: {task_description}\n"
                f"Machine contract: {json.dumps(machine_contract)}\n"
                "The description may describe a larger parent task. Implement only the portion belonging to target_files. "
                "Do not emit blocks for other files mentioned in the description or review feedback.\n"
                f"Modify only target_files. {heading_rule} "
                "Any READ_ONLY_REFERENCE content is for factual comparison only and must never be modified.\n"
            )
            prompt += (
                "\nOriginal request (authoritative over derived task/review instructions):\n"
                + (
                    self.orchestrator.request_path.read_text(encoding="utf-8")
                    if self.orchestrator.request_path.exists()
                    else "Not available"
                )
                + "\nCurrent owner approval evidence: "
                + json.dumps(
                    self.orchestrator.implementation_approval_evidence(),
                    ensure_ascii=False,
                )
                + "\nA matching owner decision applies to this request and plan; do not repeat a stale approval demand from task prose. "
                "A missing record is unknown, not proof of a violation. Never encode approval history, pending acceptance, or delivery status into product source; those belong in workflow reports. "
                "Restrictions on the delivered tool's runtime side effects must not be generalized to isolated test fixtures without explicit original-request support.\n"
            )
            if current_files:
                prompt += (
                    "\nCurrent target file contents:\n"
                    + "\n\n".join(current_files)
                    + "\n"
                )

            if backend in ["ollama", "agy", "codex"]:
                if use_section_blocks:
                    filepath = target_files[0]
                    required_heading = task["section_heading"]
                    prompt += (
                        "Return only heading-bounded section replacement blocks for the declared target file. "
                        + f"Use exactly this heading: {required_heading}\n"
                        + f"[SECTION_EDIT_START: {filepath}]\n"
                        f"[HEADING]\n{required_heading}\n[CONTENT]\n"
                        f"[SECTION_EDIT_END: {filepath}]\n"
                        "Insert the complete replacement section content between [CONTENT] and [SECTION_EDIT_END:]. "
                        "Your response MUST begin with [SECTION_EDIT_START:. CONTENT must not repeat HEADING or be empty. "
                        "Preserve existing nested headings unless the task explicitly updates them. Do not return the complete file, "
                        "other files, analysis, Markdown fences, or explanations."
                    )
                elif use_file_edits:
                    prompt += (
                        "Return exact file edit blocks for every declared target file. "
                        "Put the complete existing text to replace in [OLD] and the complete replacement text in [NEW]. "
                        "[OLD] must be copied verbatim from the current file contents above and must appear there exactly once; "
                        "Put [OLD] and [NEW] on their own lines exactly once per block; never copy these markers into either payload. "
                        "If the requested text is not present verbatim, choose a smaller exact span from CURRENT_FILE. "
                        "include at least one block per target file, repeat the block for independent changes, "
                        "and leave every other part of each file untouched. "
                        "Do not return the complete file, other files, analysis, Markdown fences, or explanations.\n"
                        + "\n".join(
                            f"[FILE_EDIT_START: {filepath}]\n[OLD]\n<exact existing text>\n[NEW]\n<replacement text>\n[FILE_EDIT_END: {filepath}]"
                            for filepath in target_files
                        )
                    )
                else:
                    prompt += (
                        "Please write the code for any files that need to be created or modified. "
                        "You MUST wrap the code for each file exactly inside the following file-marker blocks:\n"
                        + "\n".join(
                            f"[FILE_START: {filepath}]\n<complete file content>\n[FILE_END: {filepath}]"
                            for filepath in target_files
                        )
                        + "\n\n"
                        "Insert the complete file content between the two markers. "
                        "Make sure the path is relative to the project root. "
                        "Your response MUST begin with [FILE_START: and contain only file-marker blocks. "
                        "Do not output analysis, a plan, Markdown fences, or explanations."
                    )
            if task.get("last_error"):
                prompt += (
                    "\n\nPrevious attempt for this task was rejected because: "
                    f"{str(task['last_error'])[:1200]}"
                )

            if self.orchestrator.state["code_revisions"] > 0:
                feedback = _revision_feedback(self.orchestrator, task_description)
                if feedback:
                    prompt += f"\n\nNote: The previous implementation had issues. Feedback:\n{feedback}\nSections marked TRUNCATED are excerpts, not complete evidence. Use the current task and file contents to verify the failure before editing. Please fix these issues."

            system_prompt = f"You are a {level.title()} AI Developer"
            system_prompt += (
                f" (RD {agent_number}). Write and edit code to fulfill the task."
            )
            if backend in ["ollama", "agy", "codex"]:
                if use_section_blocks:
                    system_prompt += " Respond only with [SECTION_EDIT_START: path], [HEADING], [CONTENT], and [SECTION_EDIT_END: path] blocks; never provide prose."
                elif use_file_edits:
                    system_prompt += " Respond only with [FILE_EDIT_START: path], [OLD], [NEW], and [FILE_EDIT_END: path] blocks; never provide prose."
                else:
                    system_prompt += " Respond only with [FILE_START: path] and [FILE_END: path] blocks; never provide prose."
            self.orchestrator.state["last_developer_role"] = agent_role

            def valid_file_response(
                response: str,
                target_files: list[str] = target_files,
                task: dict[str, Any] = task,
                allow_markdown_heading_changes: bool = allow_markdown_heading_changes,
            ) -> bool:
                validation_errors: list[str] = []
                valid_files = self.parse_and_write_files(
                    response,
                    target_files,
                    dry_run=True,
                    allowed_heading=task.get("section_heading"),
                    allow_markdown_heading_changes=allow_markdown_heading_changes,
                    validation_errors=validation_errors,
                )
                missing = set(target_files) - set(valid_files)
                if missing:
                    validation_errors.append(
                        f"Missing valid edits for: {', '.join(sorted(missing))}"
                    )
                if validation_errors:
                    raise ResponseContractError(
                        "; ".join(dict.fromkeys(validation_errors))[:1200]
                    )
                return True

            try:
                dev_output = self._call_developer_guarded(
                    task,
                    effective_role,
                    prompt,
                    system_prompt,
                    valid_file_response
                    if backend in ["ollama", "agy", "codex"]
                    else None,
                )
            except ImplementationApprovalError as error:
                self.orchestrator.pause_for_human_review(
                    "Orchestrator", str(error), "IMPLEMENTING", "IMPLEMENTING"
                )
                return
            except ModelDiscoveryError as error:
                self.orchestrator.pause_for_human_review(
                    "Orchestrator",
                    f"Model discovery is temporarily unavailable: {error}. "
                    "Continue after the provider cooldown to retry this task.",
                    "IMPLEMENTING",
                    "IMPLEMENTING",
                )
                return
            except DeveloperCallLimitReached as error:
                self.orchestrator.escalate_to_replan_or_pause(
                    "Developer", str(error), "IMPLEMENTING", "IMPLEMENTING"
                )
                return
            except RuntimeError as error:
                self._handle_route_failure(task, error)
                return

            if backend in ["ollama", "agy", "codex"]:
                try:
                    valid_file_response(dev_output)
                except ResponseContractError as error:
                    self.retry_task_or_pause(
                        task,
                        f"Task {task['id']} omitted or invalidated target files: {error}",
                    )
                    return
                try:
                    written = self.parse_and_write_files(
                        dev_output,
                        task.get("target_files"),
                        allowed_heading=task.get("section_heading"),
                        allow_markdown_heading_changes=allow_markdown_heading_changes,
                    )
                except ImplementationApprovalError as error:
                    self.orchestrator.pause_for_human_review(
                        "Orchestrator", str(error), "IMPLEMENTING", "IMPLEMENTING"
                    )
                    return
                if set(written) == set(target_files):
                    log_success(
                        f"Successfully processed files written by Developer: {', '.join(written)}"
                    )
                else:
                    log_warning(
                        "Developer response did not update every declared target file."
                    )
                    self.retry_task_or_pause(
                        task, f"Task {task['id']} produced incomplete file changes."
                    )
                    return
            developer_logs.append(
                f"--- Task {task['id']} implementation output ---\n{dev_output}\n"
            )
            self._record_task_completed(task, effective_role, backend)
            self.orchestrator.state.pop("active_task_id", None)
            self.orchestrator.save_state()

            with open(self.orchestrator.action_items_path, "w", encoding="utf-8") as f:
                json.dump(tasks, f, indent=2)

        with open(self.orchestrator.developer_output_path, "w", encoding="utf-8") as f:
            f.write("\n".join(developer_logs))

        log_success("All pending tasks processed.")
        self.orchestrator.state.pop("active_task_id", None)
        self.orchestrator.state["state"] = "TESTING"
        self.orchestrator.save_state()
