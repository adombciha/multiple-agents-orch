from __future__ import annotations

import ast
import difflib
import json
import re
from pathlib import Path

from orchestrator.core import acceptance, role_memory, roster, scoring
from orchestrator.core.project_files import (
    missing_target_files,
    project_file_inventory,
    with_final_newline,
    write_text_keeping_crlf,
)
from orchestrator.roles.base_agent import (
    REQUEST_FILE_PATTERN,
    BaseAgent,
    declared_request_files,
    missing_request_files,
)
from orchestrator.roles.qa import qa_excerpt, qa_test_excerpt

# Must match orchestrator.main's REFERENCE_BLOCK_START/END: auto-inlined
# reference material (e.g. a spec/plan doc the request pointed at) lives
# between these markers so it isn't mistaken below for an existing
# Markdown file the user wants edited.
_REFERENCE_BLOCK_RE = re.compile(
    r"<!-- REFERENCE-ONLY:START.*?-->.*?<!-- REFERENCE-ONLY:END -->", re.DOTALL
)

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
_MD_HEADING_RE = re.compile(r"^(#{1,6})\s+\S")
# A backtick fence's info string has no backtick: ```x``` is inline code.
_MD_FENCE_RE = re.compile(r"^ {0,3}(`{3,}(?=[^`]*$)|~{3,})")


def _trim_blank_edges(text: str) -> str:
    """Drop leading blank lines and trailing whitespace, keeping the first
    line's indentation."""
    return re.sub(r"\A(?:[ \t]*\r?\n)+", "", text).rstrip()


def _markdown_fence_wraps_whole(lines: list[str]) -> bool:
    """Whether the fence opening on the first line wraps the whole Markdown
    file, rather than being the file's own first code block."""
    ticks = len(lines[0]) - len(lines[0].lstrip("`"))
    closing = re.compile(rf"^ {{0,3}}`{{{ticks},}}[ \t]*$")
    if not closing.match(lines[-1]):
        return False
    # Models wrap whole Markdown files this way, inner code blocks included.
    if lines[0][ticks:].strip().lower() in {"markdown", "md"}:
        return True
    first_close = next(i for i in range(1, len(lines)) if closing.match(lines[i]))
    return first_close == len(lines) - 1


def _unwrap_file_block(filepath: str, content: str) -> str:
    """Return a FILE_START body without the code fence a model put around it."""
    content = _trim_blank_edges(content)
    lines = content.splitlines()
    if not lines or not lines[0].startswith("```"):
        return content
    is_markdown = Path(filepath).suffix.lower() == ".md"
    if is_markdown and len(lines) > 1 and not _markdown_fence_wraps_whole(lines):
        return content
    inner = lines[1:]
    if inner and inner[-1].startswith("```"):
        inner = inner[:-1]
    return _trim_blank_edges("\n".join(inner))


def _bare_markdown_match(
    text: str, allowed_files: list[str] | None
) -> list[tuple[str, str]]:
    """A marker-less Markdown reply is the whole file when the task has one target."""
    if not allowed_files or len(allowed_files) != 1:
        return []
    filepath = str(Path(allowed_files[0]))
    candidate = text.strip()
    if Path(filepath).suffix.lower() != ".md" or not candidate.startswith("#"):
        return []
    if candidate.startswith("```") and candidate.endswith("```"):
        candidate = "\n".join(candidate.splitlines()[1:-1]).strip()
    return [(filepath, candidate)]


def _markdown_heading_indices(lines: list[str]) -> list[int]:
    """Indices of heading lines, skipping fenced code blocks: a `# comment`
    in a shell example is not a section boundary."""
    indices = []
    fence = ""
    for index, line in enumerate(lines):
        line = line.rstrip("\r\n")
        marker = _MD_FENCE_RE.match(line)
        if fence:
            closing = marker and marker.group(1).startswith(fence)
            if closing and line.strip() == marker.group(1):
                fence = ""
        elif marker:
            fence = marker.group(1)
        elif _MD_HEADING_RE.match(line):
            indices.append(index)
    return indices


def _carry_over_task_state(state: dict, tasks: list[dict], signature) -> None:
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


def _markdown_section_end(lines: list[str], heading_index: int, level: int) -> int:
    for index in _markdown_heading_indices(lines):
        if index > heading_index:
            if len(_MD_HEADING_RE.match(lines[index]).group(1)) <= level:
                return index
    return len(lines)


def _parse_error(filepath: str, content: str) -> str | None:
    """Reject generated content that does not even parse, so a malformed
    response is retried instead of written to disk. The [FILE_START:] marker
    protocol is built from square brackets, which pushes models into emitting
    Markdown-escaped `\\[` / `\\]` inside the payload -- fine as Markdown,
    a SyntaxError as Python -- and a single such write breaks pytest
    collection for the whole suite, hiding every other result behind it."""
    suffix = Path(filepath).suffix.lower()
    try:
        if suffix == ".py":
            ast.parse(content)
        elif suffix == ".json":
            json.loads(content)
    except SyntaxError as error:
        lines = content.splitlines()
        start = max((error.lineno or 1) - 3, 0)
        end = min((error.lineno or 1) + 2, len(lines))
        excerpt = " | ".join(
            f"{index + 1}: {lines[index]}" for index in range(start, end)
        )
        return f"{error}; generated lines: {excerpt[:500]}"
    except ValueError as error:
        return str(error)
    return None


def _splice_edits(original: str, spans: list[tuple[int, int, str]]) -> str:
    """Apply non-overlapping (start, end, new) spans located in `original`."""
    updated = original
    for start, end, new in sorted(spans, key=lambda span: span[0], reverse=True):
        updated = updated[:start] + new + updated[end:]
    return updated


def _splice_section(lines: list[str], start: int, end: int, content: str) -> str:
    """Replace lines[start:end] with a section body; add no blank line at end of file."""
    tail = "".join(lines[end:])
    return "".join(lines[:start]) + f"\n{content}\n" + (f"\n{tail}" if tail else "")


def _current_file_excerpt(filepath: str, original: str, old: str) -> str:
    source_lines = original.splitlines()
    old_lines = old.splitlines()
    if not source_lines:
        return ""

    normalized_source = [line.strip() for line in source_lines]
    normalized_old = [line.strip() for line in old_lines]
    match = max(
        difflib.SequenceMatcher(
            None, normalized_old, normalized_source
        ).get_matching_blocks(),
        key=lambda block: block.size,
    )
    if match.size:
        focus = match.b + match.size - 1
    else:
        anchors = sorted(
            (line for line in normalized_old if line), key=len, reverse=True
        )
        close = (
            difflib.get_close_matches(anchors[0], normalized_source, n=1, cutoff=0.5)
            if anchors
            else []
        )
        focus = normalized_source.index(close[0]) if close else 0

    start = max(0, focus - 5)
    end = min(len(source_lines), start + 12)
    if end - start < 12:
        start = max(0, end - 12)
    excerpt = "\n".join(
        f"{index + 1}: {source_lines[index][:140]}" for index in range(start, end)
    )
    return (f"Current {filepath} excerpt (lines {start + 1}-{end}):\n{excerpt}")[:1000]


TASK_PLAN_SCHEMA = {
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


def _plan_staffing(value) -> dict:
    """Normalize the Manager's staffing to {role: {level: int}}; raise ValueError otherwise."""
    error = ValueError(
        "staffing must map each role (rd, qa) to an object of integer senior/middle/junior counts"
    )
    if not isinstance(value, dict):
        raise error
    normalized = {}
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


def _revision_feedback(orchestrator, task_description: str) -> str:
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
        path = base_dir / filepath
        if path.suffix.lower() != ".md" or not path.is_file():
            return []
        lines = path.read_text(encoding="utf-8").splitlines()
        return [lines[index] for index in _markdown_heading_indices(lines)]

    def _section_heading_for_file(
        self,
        base_dir: Path,
        filepath: str,
        requested_heading: str | None,
        reference_headings: list[str] | None = None,
    ) -> str | None:
        headings = self._markdown_headings(base_dir, filepath)
        if not requested_heading:
            return None
        if requested_heading in headings:
            return requested_heading
        if reference_headings and requested_heading in reference_headings:
            index = reference_headings.index(requested_heading)
            if index < len(headings):
                return headings[index]
        return None

    @staticmethod
    def _file_scoped_contract(
        base_dir: Path, filepath: str, heading: str | None
    ) -> dict:
        """Pick the narrowest output contract a single-file FIX task can meet.
        Rewriting a whole existing Markdown doc means reproducing every heading
        verbatim or parse_and_write_files discards the response, so a revision
        touching several unrelated sections -- nothing to pin a single heading
        on -- fails that check on every route and burns the task's entire retry
        budget without ever writing a byte. An OLD/NEW edit leaves everything it
        does not touch alone, satisfying the same check for free."""
        if heading:
            return {
                "format": "markdown_section_replacements",
                "response_must_start_with": "[SECTION_EDIT_START:",
                "allow_prose": False,
            }
        if (base_dir / filepath).is_file():
            return {
                "format": "file_edits",
                "response_must_start_with": "[FILE_EDIT_START:",
                "allow_prose": False,
            }
        return {
            "format": "file_blocks",
            "response_must_start_with": "[FILE_START:",
            "allow_prose": False,
        }

    def _reference_headings_for_fix_task(
        self,
        tasks: list[dict],
        task: dict,
        base_dir: Path,
    ) -> list[str]:
        requested_heading = task.get("section_heading")
        if not requested_heading:
            return []
        task_root = re.sub(r"-\d+$", "", str(task.get("id", "")))
        candidates = [task]
        candidates.extend(
            candidate
            for candidate in tasks
            if candidate is not task
            and re.sub(r"-\d+$", "", str(candidate.get("id", ""))) == task_root
        )
        for candidate in candidates:
            for filepath in candidate.get("target_files", []):
                headings = self._markdown_headings(base_dir, filepath)
                if requested_heading in headings:
                    return headings
        return []

    def step_developing_plan(self):
        from orchestrator.core.state import (
            ResponseContractError,
            log_header,
            log_info,
            log_success,
            log_warning,
        )

        log_header("2. DEVELOPING PLAN (Developer)")
        with open(self.orchestrator.requirements_path, "r", encoding="utf-8") as f:
            requirements = f.read()

        request_text = (
            self.orchestrator.request_path.read_text(encoding="utf-8")
            if self.orchestrator.request_path.exists()
            else requirements
        )
        missing = missing_request_files(request_text, requirements)
        if missing:
            self.orchestrator.pause_for_human_review(
                "Requirements",
                f"Saved requirements omitted explicit deliverables: {', '.join(missing)}. "
                "No planning model was called. Retry PLANNING from the preserved original request.",
                "PLANNING",
                "PLANNING",
            )
            return
        planning_input = (
            "Original request (authoritative):\n"
            + _REFERENCE_BLOCK_RE.sub("", request_text)
            + "\n\nDerived requirements:\n"
            + requirements
        )
        pending_feedback = self.orchestrator.state.get("pending_plan_feedback")
        if pending_feedback:
            planning_input += f"\n\nPrevious plan review feedback:\n{pending_feedback}"
        elif (
            self.orchestrator.state["plan_revisions"] > 0
            and self.orchestrator.plan_review_path.exists()
        ):
            with open(self.orchestrator.plan_review_path, "r", encoding="utf-8") as f:
                feedback = f.read()
            planning_input += f"\n\nPrevious plan review feedback:\n{feedback}"

        log_info("Creating structured action items from requirements...")
        capacity = self.orchestrator.config.get("staffing_limits", {})
        capabilities = {
            "backends": self.orchestrator.config.get("backends", {}),
            "model_tiers": self.orchestrator.config.get("model_tiers", {}),
            "role_models": self.orchestrator.config.get("role_models", {}),
        }
        roster_data = roster.snapshot(self.orchestrator)
        workload = {
            "requirements_characters": len(planning_input),
            "plan_revisions": self.orchestrator.state.get("plan_revisions", 0),
            "code_revisions": self.orchestrator.state.get("code_revisions", 0),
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
            target = (self.orchestrator.workspace / path).resolve()
            if not path.is_absolute() and self.orchestrator.workspace in target.parents:
                requested_files.append(str(path))
        explicit_files = declared_request_files(request_text)
        requested_files = explicit_files or list(dict.fromkeys(requested_files))
        requested_markdown = [
            name for name in requested_files if Path(name).suffix.lower() == ".md"
        ]
        markdown_headings = {}
        for name in requested_markdown:
            markdown_headings[name] = self._markdown_headings(
                self.orchestrator.workspace, name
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
                        not (self.orchestrator.workspace / name).is_file()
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
        existing_tasks = self.orchestrator.state.get("tasks", [])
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
        parse_prompt = f"""Read these project requirements:\n\n{planning_input}\n\nCreate a JSON object with:\n- 'tasks': a flat array of coding tasks. Each has 'id', 'description', non-empty 'target_files' (relative paths), 'status': 'pending', 'complexity' ('routine', 'moderate', or 'complex'), plus independent 'rd_level' and 'qa_level' fields ('junior', 'middle', or 'senior'). Optionally 'new_files': the subset of target_files the task creates; every other target file must already exist in the project files listed below. Include only tasks that modify one or more project files. Never emit planning, inventory, inspection, research, or verification-only tasks. {markdown_task_rule} {file_coverage_rule} Assign isolated repetitive implementation to junior RD, ordinary known-pattern features to middle RD, and architecture, cross-module, security, migration, ambiguity, or design work to senior RD. Set QA level independently based on the testing risk. The Workload below includes today's 'roster': only assign rd_level/qa_level values whose role has status 'available'; if the intended level is 'offline', pick the nearest available level instead. Prefer a level with a higher 'weight' (staff) or 'rating' (vendor) when otherwise equally suited to the task.\n- 'staffing': an allocation based on task count/scope, available capacity, capabilities, and workload below. Include only workers required by the rd_level and qa_level assignments.\n- 'specialists': only include relevant roles: 'sales' for business scope, 'security' for auth/secrets/payment/PII, 'ra' for compliance, 'sre' for monitoring, 'devops' for CI/CD/deployment/containers/rollback, 'uiux' for UI/user flows/accessibility, 'uiux_visual_review' when screenshots/mockups need review, 'fae' for customer environments/hardware/SDK validation, and 'integration' for APIs/protocols/third-party systems. Each item has 'role' and a short 'reason'.\n\nProject files (authoritative; use these exact relative paths):\n{project_file_inventory(self.orchestrator.workspace, request_text)}\n\nExisting Markdown heading inventory:\n{json.dumps(markdown_headings, ensure_ascii=False)}\n\nAvailable capacity:\n{json.dumps(capacity)}\n\nCapabilities:\n{json.dumps(capabilities)}\n\nWorkload:\n{json.dumps(workload)}{existing_tasks_rule}\n\nThe staffing object must contain rd and qa, each with integer senior, middle, and junior counts. Respond ONLY with valid JSON."""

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
            f"\nConfigured QA command: {self.orchestrator.config.get('test_command', 'git diff --stat')}"
        )
        try:
            parsed_items_raw = self.call_manager(
                parse_prompt,
                "You are a Project Manager. Output exactly one valid JSON object, with no Markdown fences, comments, explanation, headings, or prose. The first character must be { and the last character must be }.",
                lambda response: is_task_plan_response(
                    response, require_acceptance=True
                ),
                TASK_PLAN_SCHEMA,
            )
        except ResponseContractError as error:
            self.orchestrator.pause_for_human_review(
                "Manager", str(error), "DEVELOPING_PLAN", "DEVELOPING_PLAN"
            )
            return

        # Clean potential markdown wrapping
        clean_json = parsed_items_raw.strip()

        try:
            parsed = json.loads(clean_json)
            tasks = parsed if isinstance(parsed, list) else parsed["tasks"]
            raw_criteria = (
                parsed.get("acceptance_criteria") if isinstance(parsed, dict) else None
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
                            isinstance(path, str) and path in allowed
                            for path in targets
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
                    by_file = {}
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
                self.orchestrator.state["staffing"] = _plan_staffing(
                    parsed.get("staffing", self.orchestrator.state.get("staffing", {}))
                )
                specialists = parsed.get("specialists", [])
                self.orchestrator.state["specialists"] = [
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
                self.orchestrator.ensure_visual_review_specialist()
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
                        and self.orchestrator.workspace
                        in (self.orchestrator.workspace / path).resolve().parents
                        for path in target_files
                    )
                ):
                    raise ValueError(
                        "each task requires non-empty relative target_files"
                    )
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
            bases = [self.orchestrator.workspace, self.orchestrator.ai_dir / "worktree"]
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
                self.orchestrator.state.get("staffing", {}),
            )
            roster.reassign_unavailable_levels(
                tasks,
                roster_data,
                "qa_level",
                "qa",
                self.orchestrator.state.get("staffing", {}),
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
            self.orchestrator.plan_path.write_text(plan, encoding="utf-8")
            log_success(
                f"Implementation plan generated and saved to {self.orchestrator.plan_path}"
            )
            self.orchestrator.allocate_workers("rd", tasks)
            self.orchestrator.allocate_workers("qa", tasks)
            # Retain completed work and counters only for unchanged tasks.
            task_signature = lambda task: tuple(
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
            _carry_over_task_state(self.orchestrator.state, tasks, task_signature)
            self.orchestrator.state["tasks"] = tasks
            if criteria:
                self.orchestrator.state["acceptance_criteria"] = criteria
            else:
                self.orchestrator.state.pop("acceptance_criteria", None)
            self.orchestrator.state["plan_requires_owner_approval"] = (
                requires_owner_approval
            )
            self.orchestrator.state.pop("pending_plan_feedback", None)
            self.orchestrator.save_state()
            self.orchestrator.write_agent_context()
            with open(self.orchestrator.action_items_path, "w", encoding="utf-8") as f:
                json.dump(tasks, f, indent=2)
            log_success(
                f"Saved {len(tasks)} tasks to {self.orchestrator.action_items_path}"
            )
        except (json.JSONDecodeError, KeyError, TypeError, ValueError) as e:
            log_warning(f"Could not create file-change tasks. Error: {e}")
            self.orchestrator.pause_for_human_review(
                "Manager",
                f"Invalid implementation plan: {e}\n\n{parsed_items_raw}",
                "DEVELOPING_PLAN",
                "DEVELOPING_PLAN",
            )
            return

        self.orchestrator.state["state"] = "REVIEWING_PLAN"
        self.orchestrator.save_state()

    def parse_and_write_files(
        self,
        text: str,
        allowed_files: list[str] | None = None,
        dry_run: bool = False,
        allowed_heading: str | None = None,
        allow_markdown_heading_changes: bool = False,
        validation_errors: list[str] | None = None,
    ) -> list[str]:
        from orchestrator.core.state import log_success, log_warning

        if not dry_run and self.orchestrator.state.get("state") == "IMPLEMENTING":
            self.orchestrator.prepare_implementation()

        def reject(message: str, retry_context: str | None = None) -> None:
            log_warning(message)
            if validation_errors is not None:
                validation_errors.append(message)
                if retry_context:
                    validation_errors.append(retry_context)

        pattern = re.compile(
            r"^[ \t]*\[FILE_START:[ \t]*([^\]\r\n]+)\][ \t]*\r?\n(.*?)"
            r"^[ \t]*\[FILE_END:[ \t]*\1\][ \t]*(?=\r?$)",
            re.DOTALL | re.MULTILINE,
        )
        matches = pattern.findall(text)
        edit_pattern = re.compile(
            r"^[ \t]*\[FILE_EDIT_START:[ \t]*([^\]\r\n]+)\][ \t]*\r?\n"
            r"[ \t]*\[OLD\][ \t]*\r?\n(.*?)"
            r"^[ \t]*\[NEW\][ \t]*\r?\n(.*?)"
            r"^[ \t]*\[FILE_EDIT_END:[ \t]*\1\][ \t]*(?=\r?$)",
            re.DOTALL | re.MULTILINE,
        )
        edits = edit_pattern.findall(text)
        section_pattern = re.compile(
            r"^[ \t]*\[SECTION_EDIT_START:[ \t]*([^\]\r\n]+)\][ \t]*\r?\n"
            r"[ \t]*\[HEADING\][ \t]*\r?\n(.*?)"
            r"^[ \t]*\[CONTENT\][ \t]*\r?\n(.*?)"
            r"^[ \t]*\[SECTION_EDIT_END:[ \t]*\1\][ \t]*(?=\r?$)",
            re.DOTALL | re.MULTILINE,
        )
        section_edits = section_pattern.findall(text)
        if not matches and not edits and not section_edits:
            matches = _bare_markdown_match(text, allowed_files)
        allowed = (
            {str(Path(path)) for path in allowed_files}
            if allowed_files is not None
            else None
        )
        if allowed is not None and any(
            str(Path(block[0].strip())) not in allowed
            for block in (*matches, *edits, *section_edits)
        ):
            reject("Rejecting response with files outside the task contract.")
            return []

        written_files = []
        for filepath_str, content in matches:
            filepath_str = filepath_str.strip()
            if allowed_heading:  # "" from a planner means no section
                reject(
                    f"Skipping full-file block for a section-scoped task: {filepath_str}; "
                    "return [SECTION_EDIT_START:] blocks"
                )
                continue
            content = _unwrap_file_block(filepath_str, content)
            if not content:
                reject(f"Skipping empty file content: {filepath_str}")
                continue
            if allowed is not None and str(Path(filepath_str)) not in allowed:
                reject(f"Skipping file not declared by task contract: {filepath_str}")
                continue

            # Determine base directory
            base_dir = self.orchestrator.workspace
            if self.orchestrator.config.get("use_worktree", True):
                wt_path = self.orchestrator.ai_dir / "worktree"
                if wt_path.exists():
                    base_dir = wt_path

            target_path = (base_dir / filepath_str).resolve()
            # Safety check: ensure it is inside base_dir
            if base_dir not in target_path.parents and target_path != base_dir:
                reject(f"Skipping file write outside target directory: {filepath_str}")
                continue
            if target_path.suffix.lower() == ".md" and target_path.exists():
                original = target_path.read_text(encoding="utf-8")
                if content.replace("\r\n", "\n") == _trim_blank_edges(original):
                    reject(f"Skipping unchanged file response: {filepath_str}")
                    continue
                lines = original.splitlines()
                headings = [lines[i] for i in _markdown_heading_indices(lines)]
                if (
                    any(heading not in content for heading in headings)
                    and not allow_markdown_heading_changes
                ):
                    reject(
                        f"Skipping Markdown rewrite that removes existing headings: {filepath_str}"
                    )
                    continue

            parse_error = _parse_error(filepath_str, content)
            if parse_error:
                reject(
                    f"Skipping file whose content does not parse: {filepath_str}: {parse_error}"
                )
                continue

            if dry_run:
                written_files.append(filepath_str)
                continue

            target_path.parent.mkdir(parents=True, exist_ok=True)
            write_text_keeping_crlf(target_path, with_final_newline(content))
            written_files.append(filepath_str)
            log_success(f"Developer wrote file: {filepath_str}")

        # Every OLD is located in the file as it was before this response, so
        # the dry run and the real write accept exactly the same edits.
        edit_originals: dict[Path, str] = {}
        edit_spans: dict[Path, list[tuple[int, int, str]]] = {}
        for filepath_str, old, new in edits:
            filepath_str = filepath_str.strip()
            old = old.strip("\n")
            new = new.strip("\n")
            if re.search(r"(?m)^\s*\[(?:OLD|NEW)\]\s*$", old + "\n" + new):
                reject(f"Skipping edit with nested OLD/NEW marker: {filepath_str}")
                continue
            if allowed is not None and str(Path(filepath_str)) not in allowed:
                reject(f"Skipping file not declared by task contract: {filepath_str}")
                continue

            base_dir = self.orchestrator.workspace
            worktree = self.orchestrator.ai_dir / "worktree"
            if self.orchestrator.config.get("use_worktree", True) and worktree.exists():
                base_dir = worktree
            target_path = (base_dir / filepath_str).resolve()
            if base_dir not in target_path.parents or not target_path.is_file():
                reject(f"Skipping edit for missing or unsafe file: {filepath_str}")
                continue

            if target_path not in edit_originals:
                edit_originals[target_path] = target_path.read_text(encoding="utf-8")
            original = edit_originals[target_path]
            old_matches = original.count(old) if old else 0
            if old_matches != 1:
                message = (
                    f"Skipping edit whose OLD text is not unique: {filepath_str} "
                    f"(matched {old_matches} times)"
                )
                reject(
                    message,
                    _current_file_excerpt(filepath_str, original, old)
                    if old_matches == 0
                    else None,
                )
                continue
            start = original.index(old)
            span = (start, start + len(old), new)
            spans = edit_spans.get(target_path, [])
            if span in spans:
                continue
            if any(begin < span[1] and start < end for begin, end, _ in spans):
                reject(
                    f"Skipping edit that overlaps another edit in the same file: {filepath_str}"
                )
                continue
            if old == new:
                reject(f"Skipping unchanged edit response: {filepath_str}")
                continue
            updated = _splice_edits(original, [*spans, span])
            lines = original.splitlines()
            headings = [lines[i] for i in _markdown_heading_indices(lines)]
            if (
                target_path.suffix.lower() == ".md"
                and not allow_markdown_heading_changes
                and any(heading not in updated for heading in headings)
            ):
                reject(
                    f"Skipping Markdown edit that removes existing headings: {filepath_str}"
                )
                continue
            parse_error = _parse_error(filepath_str, updated)
            if parse_error:
                reject(
                    f"Skipping edit whose result does not parse: {filepath_str}: {parse_error}"
                )
                continue
            edit_spans[target_path] = [*spans, span]
            if not dry_run:
                write_text_keeping_crlf(target_path, updated)
                log_success(f"Developer edited file: {filepath_str}")
            written_files.append(filepath_str)

        for filepath_str, heading, content in section_edits:
            filepath_str = filepath_str.strip()
            heading = heading.strip()
            content = content.strip("\n")
            if not content.strip():
                reject(f"Skipping empty section content: {filepath_str}: {heading}")
                continue
            if allowed is not None and str(Path(filepath_str)) not in allowed:
                reject(f"Skipping file not declared by task contract: {filepath_str}")
                continue
            if allowed_heading and heading != allowed_heading:
                if not heading:
                    heading = allowed_heading
                else:
                    reject(f"Skipping section not declared by task contract: {heading}")
                    continue
            if allowed_heading is None:
                reject(f"Skipping section block for a file-level task: {filepath_str}")
                continue

            base_dir = self.orchestrator.workspace
            worktree = self.orchestrator.ai_dir / "worktree"
            if self.orchestrator.config.get("use_worktree", True) and worktree.exists():
                base_dir = worktree
            target_path = (base_dir / filepath_str).resolve()
            if base_dir not in target_path.parents or not target_path.is_file():
                reject(
                    f"Skipping section edit for missing or unsafe file: {filepath_str}"
                )
                continue

            original = target_path.read_text(encoding="utf-8")
            lines = original.splitlines(keepends=True)
            heading_indices = _markdown_heading_indices(lines)
            indices = [i for i in heading_indices if lines[i].rstrip("\r\n") == heading]
            heading_match = re.match(r"^(#{1,6})\s+\S", heading)
            if len(indices) != 1 or not heading_match:
                reject(
                    f"Skipping edit whose heading is missing or ambiguous: {filepath_str}: {heading}"
                )
                continue
            start = indices[0] + 1
            level = len(heading_match.group(1))
            end = _markdown_section_end(lines, indices[0], level)
            original_body = "".join(lines[start:end]).strip()
            if content.strip() == original_body:
                reject(
                    f"Skipping unchanged section response: {filepath_str}: {heading}"
                )
                continue
            updated = _splice_section(lines, start, end, content)
            if updated == original:
                reject(
                    f"Skipping unchanged section response: {filepath_str}: {heading}"
                )
                continue
            headings = [lines[i].rstrip("\r\n") for i in heading_indices]
            if any(existing_heading not in updated for existing_heading in headings):
                reject(
                    f"Skipping Markdown section edit that removes existing headings: {filepath_str}"
                )
                continue
            parse_error = _parse_error(filepath_str, updated)
            if parse_error:
                reject(
                    f"Skipping section edit whose result does not parse: {filepath_str}: {parse_error}"
                )
                continue
            if not dry_run:
                write_text_keeping_crlf(target_path, updated)
                log_success(f"Developer edited section {heading} in {filepath_str}")
            written_files.append(filepath_str)
        return list(dict.fromkeys(written_files))

    def retry_task_or_pause(self, task: dict, error: str) -> None:
        from orchestrator.core.state import (
            developer_error_signature,
            log_info,
            log_warning,
        )

        task_id = task.get("id")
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

    def _call_developer_guarded(self, task, role, prompt, system_prompt, validator):
        """One Developer call; files it changed itself instead of returning blocks are reverted."""
        from orchestrator.core import verification
        from orchestrator.core.state import log_warning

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

    def _handle_route_failure(self, task: dict, error: RuntimeError) -> None:
        """Every route failed; an input that fit none of them costs no retry."""
        from orchestrator.core import backends
        from orchestrator.core.state import log_warning

        if not isinstance(error, backends.InputContextExceeded):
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
        self, task: dict, effective_role: str, backend: str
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

    def step_implementing(self):
        from orchestrator.core.cloud_routing import ModelDiscoveryError
        from orchestrator.core.state import (
            DeveloperCallLimitReached,
            ImplementationApprovalError,
            ResponseContractError,
            log_header,
            log_info,
            log_success,
            log_warning,
        )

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
                task_state = self.orchestrator.state.setdefault(state_key, {})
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
                            for i in _markdown_heading_indices(lines)
                            if lines[i].rstrip("\r\n") == section_heading
                        ]
                        heading_match = re.match(r"^(#{1,6})\s+\S", section_heading)
                        if len(indices) == 1 and heading_match:
                            start = indices[0]
                            section_level = len(heading_match.group(1))
                            end = _markdown_section_end(lines, start, section_level)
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
                response,
                target_files=target_files,
                task=task,
                allow_markdown_heading_changes=allow_markdown_heading_changes,
            ):
                validation_errors = []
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
