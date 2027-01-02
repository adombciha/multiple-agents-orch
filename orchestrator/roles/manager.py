from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any, cast

from orchestrator.core import changelog as changelog_md
from orchestrator.core.errors import DeliveryRepairQueued, ResponseContractError
from orchestrator.delivery import verification
from orchestrator.roles import weight_review
from orchestrator.roles.base_agent import (
    BaseAgent,
    extract_json_response,
    missing_request_files,
)

JSON_RULES = "Output only one valid JSON object. Do not use Markdown fences, comments, explanation, headings, or prose. The first character must be { and the last character must be }."
REQUIREMENT_HEADINGS = (
    "Project Overview & Context",
    "Specific Functional Requirements",
    "Technical Specifications & Stack constraints",
    "Scope boundaries",
)
REQUIREMENTS_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "project_overview": {"type": "string"},
        "functional_requirements": {"type": "array", "items": {"type": "string"}},
        "technical_specifications": {"type": "array", "items": {"type": "string"}},
        "scope_boundaries": {"type": "array", "items": {"type": "string"}},
    },
    "required": [
        "project_overview",
        "functional_requirements",
        "technical_specifications",
        "scope_boundaries",
    ],
    "additionalProperties": False,
}
SALES_SELECTION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"use_sales": {"type": "boolean"}},
    "required": ["use_sales"],
    "additionalProperties": False,
}
RESEARCH_TRACKS_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "tracks": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "role": {"type": "string", "enum": ["sales", "ra"]},
                    "focus": {"type": "string"},
                },
                "required": ["role", "focus"],
                "additionalProperties": False,
            },
            "maxItems": 3,
        }
    },
    "required": ["tracks"],
    "additionalProperties": False,
}


def _json_object(response: str) -> dict[str, Any] | None:
    try:
        data = json.loads(response.strip())
    except (AttributeError, TypeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def is_requirements_json_response(response: str) -> bool:
    data = _json_object(response)
    return data is not None and all(
        key in data for key in REQUIREMENTS_SCHEMA["required"]
    )


def is_sales_selection_response(response: str) -> bool:
    data = _json_object(response)
    return data is not None and isinstance(data.get("use_sales"), bool)


def is_research_tracks_response(response: str) -> bool:
    data = _json_object(response)
    tracks = data.get("tracks") if data is not None else None
    return (
        isinstance(tracks, list)
        and len(tracks) <= 3
        and all(
            isinstance(item, dict)
            and item.get("role") in ("sales", "ra")
            and isinstance(item.get("focus"), str)
            for item in tracks
        )
    )


def render_requirements(data: Mapping[str, Any]) -> str:
    def render(value: Any) -> str:
        if isinstance(value, list):
            return "\n".join(f"- {item}" for item in value)
        return str(value)

    return (
        "# Requirements\n\n"
        f"## {REQUIREMENT_HEADINGS[0]}\n{render(data['project_overview'])}\n\n"
        f"## {REQUIREMENT_HEADINGS[1]}\n{render(data['functional_requirements'])}\n\n"
        f"## {REQUIREMENT_HEADINGS[2]}\n{render(data['technical_specifications'])}\n\n"
        f"## {REQUIREMENT_HEADINGS[3]}\n{render(data['scope_boundaries'])}\n"
    )


def final_report_prompt(
    request: str,
    requirements: str,
    diff_stat: str,
    qa_report: str,
    review: str,
    test_run: str,
    git_status: str | None = None,
) -> str:
    status_block = f"\n\nGit Status:\n{git_status}" if git_status is not None else ""
    return (
        "Write the final report for the run described below. "
        "State only outcomes the evidence supports.\n"
        f"Original Request:\n{request}\n\n"
        f"Requirements:\n{requirements}\n\n"
        f"Git Diff Stat:\n{diff_stat}"
        f"{status_block}\n\n"
        f"QA Report:\n{qa_report}\n\n"
        f"Code Review:\n{review}\n\n"
        "Authoritative test and verdict record. Do not contradict it. "
        "The program appends this block itself, so do not repeat it:\n"
        f"{test_run}\n\n"
        "Write in the same language as the original request. Use exactly these Markdown sections:\n"
        "## Outcome\n"
        "## Changes Delivered\n"
        "## Verification\n"
        "## Scope and Follow-ups\n"
        "Be specific: name changed files, cite the QA report and code review above as test evidence, and distinguish completed work from follow-ups."
    )


def _require_report(text: str) -> bool:
    if not text.strip():
        raise ResponseContractError("The Manager returned an empty final report.")
    return True


class ManagerAgent(BaseAgent):

    def _write_summary(
        self,
        request: str,
        requirements: str,
        diff_stat: str,
        qa_report: str,
        review: str,
        git_status: str | None = None,
    ) -> tuple[str, str]:
        """(model report + recorded test run + usage table, usage table)."""
        from orchestrator.backends.telemetry import summary_markdown

        test_run = verification.render_recorded_evidence(self.orchestrator)
        prompt = final_report_prompt(
            request,
            requirements,
            diff_stat,
            qa_report,
            review,
            test_run,
            git_status=git_status,
        )
        report = self.call_manager(
            prompt,
            "You are a Project Manager. Write a beautiful project final report.",
            _require_report,
        )
        usage = summary_markdown(self.orchestrator)
        parts = (report.strip(), test_run, usage.strip())
        return "\n\n".join(part for part in parts if part) + "\n", usage

    def step_planning(self) -> None:
        from orchestrator.core.log import log_header, log_success

        log_header("1. PLANNING (Ollama Manager)")

        if not self.orchestrator.request_path.exists():
            raise RuntimeError(
                f"No request file found at {self.orchestrator.request_path}. Use 'reset', then 'start' with a request."
            )

        if self.orchestrator.state.get("workflow_mode") != "research":
            self.orchestrator.setup_worktree()

        with open(self.orchestrator.request_path, "r", encoding="utf-8") as f:
            request = f.read()

        sales_selection = self.call_manager(
            f"""Decide whether this request needs a Sales specialist before requirements are written:\n\n{request}\n\nRespond only with {{"use_sales": true}} when business scope, users, value, or acceptance criteria are unclear; otherwise respond with {{"use_sales": false}}.""",
            f"You are a Project Manager. {JSON_RULES}",
            is_sales_selection_response,
            SALES_SELECTION_SCHEMA,
        )
        try:
            use_sales = bool(
                json.loads(extract_json_response(sales_selection)).get("use_sales")
            )
        except (json.JSONDecodeError, AttributeError):
            use_sales = False
        sales_notes = ""
        if use_sales:
            sales_notes = self.call_agent(
                "sales",
                f"""Clarify the business scope for this request:\n\n{request}\n\nList users, desired outcome, scope boundaries, and acceptance criteria.""",
                "You are the project's Sales specialist.",
            )

        system_prompt = (
            "You are the Project Manager of an AI software company. "
            "Convert the request into a structured requirements object. "
            "The original request below is authoritative: preserve its requested deliverables and file paths. "
            "Saved workflow status, human reports and earlier execution errors are diagnostics, not new requirements. "
            "Do not replace the requested implementation with investigation of a previous workflow failure. "
            "Use only the supplied original request and advisory notes; do not inspect the environment, "
            "run commands, use workspace tools or ask for interactive confirmation in this requirements stage. "
            "Output only one valid JSON object matching this schema:\n"
            f"{json.dumps(REQUIREMENTS_SCHEMA)}\n"
            "Do not output Markdown, code fences, explanations, progress messages, or prose."
        )
        requirements_prompt = f"Original request (authoritative):\n{request}\n\nSales Notes (advisory only):\n{sales_notes or 'No sales consultation required.'}"
        requirements_json = self.call_manager(
            requirements_prompt,
            system_prompt,
            response_validator=is_requirements_json_response,
            response_schema=REQUIREMENTS_SCHEMA,
        )
        requirements_data = json.loads(requirements_json.strip())
        missing = missing_request_files(
            request, json.dumps(requirements_data, ensure_ascii=False)
        )
        if missing:
            self.orchestrator.pause_for_human_review(
                "Requirements",
                f"Generated requirements omitted explicit deliverables: {', '.join(missing)}. "
                "The original request is preserved. Retry PLANNING to regenerate requirements; "
                "do not approve an implementation plan based on this response.\n\n"
                + requirements_json[:2000],
                "PLANNING",
                "PLANNING",
            )
            return
        self.orchestrator.requirements_json_path.write_text(
            json.dumps(requirements_data, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
        requirements = render_requirements(requirements_data)

        # Save requirements
        with open(self.orchestrator.requirements_path, "w", encoding="utf-8") as f:
            f.write(requirements)

        log_success(
            f"Requirements generated and saved to {self.orchestrator.requirements_path}"
        )
        if self.orchestrator.state.get("workflow_mode") == "research":
            tracks = self.call_manager(
                f"""Split this research request into 1-3 independent Sales or RA research tracks.\n\n{request}\n\nRespond only with JSON: {{\"tracks\":[{{\"role\":\"sales\" or \"ra\",\"focus\":\"specific research question\"}}]}}.""",
                f"You are a research program manager. {JSON_RULES}",
                is_research_tracks_response,
                RESEARCH_TRACKS_SCHEMA,
            )
            try:
                selected = json.loads(extract_json_response(tracks)).get("tracks", [])
                self.orchestrator.state["specialists"] = [
                    {"role": item["role"], "reason": item["focus"]}
                    for item in selected
                    if item.get("role") in {"sales", "ra"}
                ][:3]
            except (json.JSONDecodeError, KeyError, TypeError):
                self.orchestrator.state["specialists"] = []
            if not self.orchestrator.state["specialists"]:
                self.orchestrator.state["specialists"] = [
                    {"role": role, "reason": "Research-only workflow"}
                    for role in self.orchestrator.state["research_roles"]
                ]
            self.orchestrator.state["state"] = "RESEARCHING"
        else:
            self.orchestrator.state["state"] = "DEVELOPING_PLAN"
        self.orchestrator.save_state()

    def _inspect_delivery_state(self) -> tuple[str, str, str]:
        """Task diff since the shared baseline plus untracked files; raises when Git evidence fails."""
        from orchestrator.delivery import delivery

        orch = self.orchestrator
        if not orch.has_git:
            return "No git repository.", "No git repository.", ""
        evidence = delivery.collect_diff_evidence(
            orch,
            include_stat=True,
            include_diff=True,
            include_status=True,
            include_untracked_diffs=True,
        )
        return (
            evidence["diff_stat"],
            "\n".join([evidence["diff"], *evidence["untracked_diffs"]]),
            evidence["status"],
        )

    def _delivery_evidence(self) -> tuple[str, str]:
        qa_report = (
            self.orchestrator.qa_report_path.read_text(encoding="utf-8")
            if self.orchestrator.qa_report_path.exists()
            else "No QA report available."
        )
        review = (
            self.orchestrator.reviewer_output_path.read_text(encoding="utf-8")
            if self.orchestrator.reviewer_output_path.exists()
            else "No code review available."
        )
        return qa_report, review

    def delivers_unconfirmed(self) -> bool:
        """Whether delivery needs no owner confirmation: nothing to merge and the
        owner switched confirmation off. Worktree runs still need confirmation
        until #217 part 2."""
        from orchestrator.delivery import acceptance

        orch = self.orchestrator
        worktree = orch.ai_dir / "worktree"
        return not (
            orch.config.get("require_delivery_confirmation", True)
            or acceptance.plan_rows(orch.state)
            or (orch.has_git and orch.config.get("use_worktree", True))
            or worktree.exists()
            or worktree.is_symlink()
        )

    def prepare_delivery(self) -> bool:
        """Write missing delivery artifacts; True when nothing is left to confirm."""
        if (
            not self.orchestrator.state.get("delivery_artifacts_prepared", False)
            or self.delivers_unconfirmed()
        ):
            self.orchestrator.step_waiting_for_delivery()
        state = self.orchestrator.state
        return (
            state.get("workflow_mode") == "research"
            or state.get("state") == "COMPLETED"
        )

    def _auto_confirms_snapshot(self) -> bool:
        """Whether automatic delivery is enabled and no acceptance criteria block it (#86, #78)."""
        from orchestrator.delivery import acceptance

        orch = self.orchestrator
        return not orch.config.get(
            "require_delivery_confirmation", True
        ) and not acceptance.plan_rows(orch.state)

    def _mark_delivered(self, preview: dict[str, Any]) -> None:
        from orchestrator.delivery import delivery

        delivery.mark_delivered(self.orchestrator, preview)

    def _write_changelog_artifact(
        self, wt_path: Path, summary: str, diff_patch: str, *, include_marker: bool
    ) -> None:
        from orchestrator.core.log import log_info

        if self.orchestrator.state.get("changelog_written", False):
            return
        log_info("Asking Assistant to generate CHANGELOG.md...")
        changelog = self.orchestrator.assistant.generate_changelog(
            summary, diff_patch
        ).strip()
        delivery_workspace = (
            wt_path
            if self.orchestrator.config.get("use_worktree", True)
            and wt_path.exists()
            and self.orchestrator.has_git
            else self.orchestrator.workspace
        )
        run_id = self.orchestrator.state.get("run_id")
        marker = (
            f"<!-- ai-company-run: {run_id} -->" if include_marker and run_id else None
        )
        changelog_md.write_entry(delivery_workspace / "CHANGELOG.md", changelog, marker)
        self.orchestrator.state["changelog_written"] = True
        self.orchestrator.save_state()

    def _prepare_delivery_artifacts(
        self,
        wt_path: Path,
        diff_stat: str,
        diff_patch: str,
        git_status: str,
        *,
        include_marker: bool = False,
    ) -> bool:
        """Generate final report, meeting memory, CHANGELOG and weight review once."""
        from orchestrator.core.log import log_success

        if self.orchestrator.state.get("delivery_artifacts_prepared", False):
            return False
        request = self.orchestrator.request_path.read_text(encoding="utf-8")
        requirements = self.orchestrator.requirements_path.read_text(encoding="utf-8")
        qa_report, review = self._delivery_evidence()
        summary, usage = self._write_summary(
            request, requirements, diff_stat, qa_report, review, git_status
        )
        self.orchestrator.final_report_path.write_text(summary, encoding="utf-8")
        log_success(
            f"Final project report generated at {self.orchestrator.final_report_path}"
        )
        meeting_memory = self.orchestrator.assistant.generate_meeting_memory(
            request,
            summary,
            self.orchestrator.state.get("tasks", []),
            qa_report,
            review,
            diff_stat,
        )
        self.orchestrator.meeting_memory_path.write_text(
            meeting_memory, encoding="utf-8"
        )
        log_success(f"Meeting memory saved at {self.orchestrator.meeting_memory_path}")
        self._write_changelog_artifact(
            wt_path, summary, diff_patch, include_marker=include_marker
        )
        self._review_worker_weights(usage)
        self.orchestrator.state["delivery_artifacts_prepared"] = True
        self.orchestrator.save_state()
        return True

    def _ready_delivery_preview(
        self, operation: str
    ) -> tuple[bool, dict[str, Any] | None]:
        from orchestrator.core.log import log_info, log_warning

        create_preview = self.orchestrator.create_delivery_preview
        preview = self.orchestrator.state.get("delivery_preview")
        if self._auto_confirms_snapshot() and not (
            isinstance(preview, dict)
            and self.orchestrator.state.get("delivery_confirmed", False)
        ):
            preview = create_preview(operation)
            preview = self.orchestrator.present_delivery_preview(preview)
            self.orchestrator.confirm_delivery(preview, operation)
            return True, preview
        if self._auto_confirms_snapshot():
            return True, preview if isinstance(preview, dict) else None
        if not self.orchestrator.state.get("delivery_preview_presented", False):
            create_preview(operation)
            log_info("Prepared the persistent delivery snapshot.")
            log_warning(
                "Review the complete Git impact with 'python3 orchestrator.py deliver' or the GUI before confirming delivery."
            )
            return False, None
        if not isinstance(preview, dict):
            log_warning(
                "The saved Git impact is unavailable. Review it with 'python3 orchestrator.py deliver' or the GUI before confirming."
            )
            return False, None
        if not self.orchestrator.state.get("delivery_confirmed", False):
            log_warning(
                "Waiting for explicit delivery confirmation of the presented Git snapshot."
            )
            return False, None
        return True, preview

    def step_waiting_for_delivery(
        self, *, include_changelog_marker: bool = False
    ) -> None:
        from orchestrator.core.log import log_header, log_info, log_success, log_warning

        log_header("WAITING FOR DELIVERY CONFIRMATION (Manager)")
        self._restore_weight_review_report()

        if self.orchestrator.state.get("workflow_mode") == "research":
            self.orchestrator.state["state"] = "COMPLETED"
            self.orchestrator.save_state()
            return

        operation = self.orchestrator.delivery_operation()
        wt_path = self.orchestrator.ai_dir / "worktree"
        diff_stat, diff_patch, git_status = self._inspect_delivery_state()
        artifacts_prepared_now = self._prepare_delivery_artifacts(
            wt_path,
            diff_stat,
            diff_patch,
            git_status,
            include_marker=include_changelog_marker,
        )

        if artifacts_prepared_now and isinstance(
            self.orchestrator.state.get("delivery_preview"), dict
        ):
            for key in (
                "presented_delivery_snapshot",
                "delivery_preview",
                "delivery_preview_presented",
                "delivery_confirmed",
            ):
                cast(dict[str, Any], self.orchestrator.state).pop(key, None)
            self.orchestrator.save_state()

        if self.delivers_unconfirmed():
            self._mark_delivered({})
            log_success("Final artifacts delivered; no Git merge was needed.")
            return

        ready, preview = self._ready_delivery_preview(operation)
        if not ready:
            return
        try:
            self.orchestrator.validate_delivery_preview(preview, operation)
        except DeliveryRepairQueued:
            raise
        except RuntimeError as error:
            log_warning(f"Delivery snapshot is no longer valid: {error}")
            self.orchestrator.create_delivery_preview(operation)
            log_warning(
                "The Git impact changed. Review the refreshed snapshot with 'python3 orchestrator.py deliver' or the GUI before confirming again."
            )
            return

        log_info(
            "Confirmed delivery snapshot is valid; attempting the scheduled Git merge."
        )
        if not self.orchestrator.cleanup_worktree(merge=operation == "merge"):
            self._handle_delivery_failure()
            return

        self._mark_delivered(preview or {})
        log_success("Final artifacts delivered and merged successfully.")

    def _handle_delivery_failure(self) -> None:
        from orchestrator.delivery import delivery

        delivery.handle_merge_failure(self.orchestrator)

    def step_completed(self) -> None:
        from orchestrator.core.log import log_header, log_success

        log_header("7. COMPLETED (Manager)")
        self._restore_weight_review_report()

        if self.orchestrator.state.get("workflow_mode") == "research":
            log_success("Research-only workflow finished.")
            return

        delivery_record = self.orchestrator.state.setdefault(
            "delivery", {"delivered": False, "report_done": False}
        )
        if delivery_record.get("delivered"):
            log_success("Project already delivered; no further work is needed.")
            return
        self.orchestrator.state["state"] = "WAITING_FOR_DELIVERY"
        self.orchestrator.save_state()
        self.step_waiting_for_delivery(include_changelog_marker=True)

    def _write_weight_review_report(self, audit: dict[str, Any]) -> None:
        weight_review.write_weight_review_report(self.orchestrator, audit)

    def _restore_weight_review_report(self) -> bool:
        return weight_review.restore_weight_review_report(self)

    def _review_worker_weights(self, telemetry: str) -> None:
        """Apply one evidence-backed local-staff reliability review per run."""
        weight_review.review_worker_weights(self, JSON_RULES)
