from __future__ import annotations

import json

from orchestrator.core import role_memory
from orchestrator.roles.base_agent import BaseAgent

ARCHITECT_REVIEW_SCHEMA = {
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


def render_architect_review(data: dict) -> str:
    feedback = (
        "\n".join(f"- {item}" for item in data["feedback"]) or "- No issues found."
    )
    return f"PLAN_STATUS: {data['status']}\n\n{feedback}\n"


class ArchitectAgent(BaseAgent):

    def step_reviewing_plan(self):
        from orchestrator.core.state import (
            log_header,
            log_info,
            log_success,
        )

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
        review_data = json.loads(review_json)
        review = render_architect_review(review_data)
        self.orchestrator.reviewer_output_json_path.write_text(
            json.dumps(review_data, indent=2, ensure_ascii=False), encoding="utf-8"
        )

        with open(self.orchestrator.reviewer_output_path, "w", encoding="utf-8") as f:
            f.write(review)
        log_info(f"Architect response saved. Preview:\n{review[:200]}...")

        is_approved = review_data["status"] == "APPROVED"

        if is_approved:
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
                    decision_kind="approve_plan",
                )
                return
            self.orchestrator.record_implementation_approval("request_and_architect")
            self.orchestrator.state["state"] = "IMPLEMENTING"
            self.orchestrator.save_state()
        else:
            self._handle_plan_rejection(review)

    def _handle_plan_rejection(self, review):
        from orchestrator.core.state import log_info, log_warning

        role_memory.record_event(self.orchestrator, "manager", "plan_rejected")
        log_warning("Implementation plan REJECTED by Architect.")
        self.orchestrator.escalate_developer_backend()
        max_rev = self.orchestrator.config.get("max_revisions", 2)
        if self.orchestrator.state["plan_revisions"] < max_rev:
            self.orchestrator.state["plan_revisions"] += 1
            self.orchestrator.state["state"] = "DEVELOPING_PLAN"
            self.orchestrator.save_state()
            log_info(
                f"Revising plan (Revision {self.orchestrator.state['plan_revisions']}/{max_rev})..."
            )
        else:
            log_warning("Reached max plan revisions. Pausing for human review.")
            self.orchestrator.pause_for_human_review(
                "Architect",
                review,
                "DEVELOPING_PLAN",
                "IMPLEMENTING",
                decision_kind="revise",
            )
