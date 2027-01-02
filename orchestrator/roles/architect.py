from __future__ import annotations

import json
from typing import Any, cast

from orchestrator.core.status import OwnerPauseKind
from orchestrator.core.types import PlanReviewResponse
from orchestrator.memory import role_memory
from orchestrator.roles.base_agent import BaseAgent

ARCHITECT_REVIEW_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "status": {"type": "string", "enum": ["APPROVED", "REJECTED"]},
        "feedback": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["status", "feedback"],
    "additionalProperties": False,
}


def is_architect_review(response: str) -> bool:
    try:
        data = json.loads(response.strip())
        return data.get("status") in {"APPROVED", "REJECTED"} and isinstance(
            data.get("feedback"), list
        )
    except (AttributeError, json.JSONDecodeError):
        return False


def render_architect_review(data: PlanReviewResponse) -> str:
    feedback = (
        "\n".join(f"- {item}" for item in data["feedback"]) or "- No issues found."
    )
    return f"PLAN_STATUS: {data['status']}\n\n{feedback}\n"


def _rejection_detail(review: str) -> str:
    """Architect feedback lines without the boilerplate PLAN_STATUS header."""
    lines = [
        line.strip()
        for line in str(review or "").splitlines()
        if line.strip() and not line.strip().startswith("PLAN_STATUS:")
    ]
    return "\n".join(lines)


class ArchitectAgent(BaseAgent):

    def _handle_plan_approval(self, plan: str, criteria: Any) -> None:
        from orchestrator.core.log import log_success

        log_success("Implementation plan APPROVED by Architect!")
        if criteria or self.orchestrator.state.get("plan_requires_owner_approval"):
            reason = (
                "Owner approval of the acceptance criteria is required before implementation."
                if criteria
                else "The original request requires owner approval before implementation."
            )
            self.orchestrator.pause_for_human_review(
                "Architect",
                f"Architect approved the plan. {reason}\n\n{plan}",
                "IMPLEMENTING",
                "IMPLEMENTING",
                decision_kind=OwnerPauseKind.APPROVE_PLAN,
            )
            return
        self.orchestrator.record_implementation_approval("request_and_architect")
        self.orchestrator.state["state"] = "IMPLEMENTING"
        self.orchestrator.save_state()

    def step_reviewing_plan(self) -> None:
        from orchestrator.core.log import log_header, log_info

        log_header("3. REVIEWING PLAN (Architect)")
        with open(self.orchestrator.requirements_path, "r", encoding="utf-8") as f:
            requirements = f.read()
        with open(self.orchestrator.plan_path, "r", encoding="utf-8") as f:
            plan = f.read()
        specialist_notes = self.orchestrator.consult_specialists(requirements, plan)

        prompt = f"""Review the implementation plan against the requirements.\n\nRequirements:\n{requirements}\n\nImplementation Plan:\n{plan}\n\nSpecialist Reviews:\n{specialist_notes or "None selected for this project."}\n\nCheck for architectural issues, requirement gaps, scope violations, and safety. Return the verdict and concise feedback using the supplied JSON schema."""
        criteria = self.orchestrator.state.get("acceptance_criteria")
        if criteria:
            prompt += (
                "\nCheck that every owner requirement has a measurable acceptance criterion, "
                "mapped to the relevant implementation tasks. Pytest checks need exact node IDs, "
                "and manual checks need an environment, steps, and observable pass conditions."
            )

        review_json = self.call_agent(
            "architect",
            prompt,
            "You are a Senior Software Architect. Return only JSON with status (APPROVED or REJECTED) and a feedback string array.",
            response_validator=is_architect_review,
            response_schema=ARCHITECT_REVIEW_SCHEMA,
        )
        review_data: PlanReviewResponse = json.loads(review_json)
        review = render_architect_review(review_data)
        self.orchestrator.save_verdict(
            "architect",
            self.orchestrator.plan_review_json_path,
            cast(dict[str, Any], review_data),
        )
        with open(self.orchestrator.plan_review_path, "w", encoding="utf-8") as f:
            f.write(review)
        log_info(f"Architect response saved. Preview:\n{review[:200]}...")
        if review_data["status"] == "APPROVED":
            self._handle_plan_approval(plan, criteria)
        else:
            self._handle_plan_rejection(review)

    def _handle_plan_rejection(self, review: str) -> None:
        from orchestrator.core.log import log_warning

        role_memory.record_event(
            self.orchestrator,
            "manager",
            "plan_rejected",
            detail=_rejection_detail(review),
        )
        log_warning("Implementation plan REJECTED by Architect.")
        self.orchestrator.request_revision(
            source="Architect",
            feedback=review,
            resume_state="DEVELOPING_PLAN",
            pass_state="IMPLEMENTING",
            counter_key="plan_revisions",
            escalate_backend=True,
            pause_only_at_budget=True,
            log_label="plan",
        )
