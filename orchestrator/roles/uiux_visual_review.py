from pathlib import Path

from orchestrator.roles.base_agent import BaseAgent


class UIUXVisualReviewAgent(BaseAgent):
    role = "uiux_visual_review"
    system_prompt = "You are a UI/UX visual reviewer. Review supplied screenshot or mockup descriptions for visual hierarchy, accessibility, and state clarity."

    def review(self, requirements: str, plan: str, context: str = "") -> str:
        image_paths = [
            str(p) for p in self.orchestrator.state.get("visual_image_paths", [])
        ]
        missing = [p for p in image_paths if not Path(p).is_file()]
        if missing:
            raise RuntimeError(
                f"Owner-supplied visual inputs are missing: {', '.join(missing)}"
            )
        return self.call_agent(
            self.role,
            f"Review the available UI/UX visual context.\n\nRequirements:\n{requirements}\n\nPlan:\n{plan}\n\nVisual Context:\n{context or 'No screenshot supplied.'}\n\nReturn visual usability and accessibility acceptance criteria.",
            self.system_prompt,
            image_paths=image_paths,
        )
