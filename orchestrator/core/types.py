"""TypedDict schemas for workflow state, configuration, and model JSON responses (#81)."""

from __future__ import annotations

from typing import Any, Literal, TypedDict


class DeliverySource(TypedDict, total=False):
    backend: str
    model: str | None
    configured_route: str
    route_index: int
    attempts: int
    fallback: bool


class DeliveryRecord(TypedDict, total=False):
    delivered: bool
    report_done: bool
    delivered_at: str
    legacy: bool
    acceptance: dict[str, Any]


class TaskItem(TypedDict, total=False):
    id: str
    description: str
    target_files: list[str]
    new_files: list[str]
    status: str
    complexity: str
    rd_level: str
    qa_level: str
    assignee_level: str
    section_heading: str
    output_contract: dict[str, Any]
    revisions: int
    last_error: str
    reverted_direct_writes: list[list[str]]
    context_promotions: list[dict[str, str]]


class QAFinding(TypedDict):
    kind: Literal["code", "process", "environment"]
    file: str
    requirement: str
    evidence: str
    fix: str


class QAResponse(TypedDict):
    status: Literal["PASSED", "FAILED"]
    summary: str
    findings: list[QAFinding]
    dependency_install_needed: str | None
    test_command_suggestion: str | None


class CodeReviewResponse(TypedDict):
    status: Literal["APPROVED", "REJECTED"]
    feedback: list[str]
    process_feedback: list[str]


class PlanReviewResponse(TypedDict):
    status: Literal["APPROVED", "REJECTED"]
    feedback: list[str]


class WeightAdjustmentItem(TypedDict):
    role: Literal["rd", "qa"]
    level: Literal["senior", "middle", "junior"]
    weight: float
    reason: str
    evidence_ids: list[str]


class WeightAdjustmentResponse(TypedDict):
    adjustments: list[WeightAdjustmentItem]


class TaskPlanResponse(TypedDict, total=False):
    tasks: list[TaskItem]
    staffing: dict[str, dict[str, int]]
    specialists: list[dict[str, Any]]
    acceptance_criteria: list[dict[str, Any]]
    plan_notes: dict[str, list[str]]


class VendorScore(TypedDict, total=False):
    jobs: int
    failures: int
    rating: float
    score: float


class RunState(TypedDict, total=False):
    state: str
    stage: str
    plan_revisions: int
    code_revisions: int
    plan_escalations: int
    model_tier_indices: dict[str, int]
    tasks: list[dict[str, Any]]
    specialists: list[dict[str, Any]]
    staffing: dict[str, dict[str, int]]
    worker_assignments: dict[str, dict[str, str]]
    active_task_id: str | None
    last_developer_role: str
    last_developer_error: str
    last_qa_level: str
    developer_promotions: dict[str, str]
    task_developer_promotions: dict[str, dict[str, str]]
    task_backend_overrides: dict[str, str]
    quota_exhausted_backends: dict[str, float]
    failed_model_routes: list[str]
    qa_failed_model_routes: list[str]
    task_failed_model_routes: dict[str, list[str]]
    task_contract_failures: dict[str, dict[str, Any]]
    task_developer_calls: dict[str, int]
    task_error_signatures: dict[str, dict[str, int]]
    task_first_routes: dict[str, list[Any]]
    task_last_routes: dict[str, dict[str, Any]]
    task_deliveries: dict[str, list[Any]]
    delivered_backends: dict[str, list[Any]]
    review_verdicts: dict[str, dict[str, Any]]
    qa_verdicts: list[dict[str, Any]]
    qa_dissenting_levels: list[str]
    reviewed_files: dict[str, Any]
    context_reassignments: list[dict[str, Any]]
    visual_image_paths: list[str]
    workflow_mode: str
    research_roles: list[str]
    ollama_reachable: bool
    ollama_router_timeouts: dict[str, Any]
    run_id: str
    run_attempt: int
    human_review_source: str
    human_review_details: str
    human_review_kind: str
    resume_state: str
    pass_state: str
    pending_plan_feedback: str
    plan_requires_owner_approval: bool
    implementation_approval: dict[str, Any]
    implementation_approval_history: list[dict[str, Any]]
    owner_acceptance_pending: bool
    owner_acceptance_preview: dict[str, Any]
    existing_changes_acceptance: dict[str, Any]
    acceptance_criteria: list[dict[str, Any]]
    acceptance_verification: dict[str, Any]
    acceptance_delivery: dict[str, Any]
    acceptance_history: list[dict[str, Any]]
    delivery: DeliveryRecord
    delivery_artifacts_prepared: bool
    delivery_preview: dict[str, Any]
    delivery_preview_presented: bool
    delivery_confirmed: bool
    presented_delivery_snapshot: dict[str, Any]
    changelog_written: bool
    test_command_suggestion: str
    test_run: dict[str, Any]
    worktree_conflict_files: list[str]
    worktree_failure_stage: str
    worktree_merge_error: str
    memory_retro_attempt: int


class OrchestratorConfig(TypedDict, total=False):
    ollama_url: str
    ollama_model: str
    ollama_keep_alive: int | float | str
    ollama_timeout: int | float
    ollama_resource_dir: str
    ollama_resource_wait_seconds: int | float
    ollama_num_predict: int
    ollama_num_ctx: int
    ollama_think: str | bool | None
    ollama_router_model: str
    ollama_router_enabled: bool
    router_backend: str
    gemini_router_model: str
    fixed_route_order: list[str]
    ollama_router_min_confidence: float
    ollama_router_timeout: int | float
    ollama_inspect_timeout: int | float
    telemetry_enabled: bool
    llm_usage_log: str
    max_visual_image_bytes: int
    test_command: str
    max_revisions: int
    max_plan_escalations: int
    max_developer_calls_per_task: int
    developer_contract_retries_per_route: int
    developer_retry_response_chars: int
    max_ollama_routes_per_call: int
    qa_local_only: bool
    ollama_router_max_criterion_chars: int
    ollama_router_max_payload_chars: int
    backends: dict[str, str]
    use_ponytail: bool
    use_worktree: bool
    require_delivery_confirmation: bool
    gui_port: int
    backend_escalation_path: list[str]
    vendor_quota_check_enabled: bool
    vendor_quota_check_threshold_pct: int | float
    model_tiers: dict[str, list[str]]
    role_models: dict[str, str]
    role_model_backends: dict[str, str]
    role_model_tiers: dict[str, list[str]]
    role_model_routes: dict[str, list[list[str]]]
    reasoning_effort: dict[str, str]
    staffing_limits: dict[str, dict[str, int]]
    worker_weights: dict[str, dict[str, float]]
    qa_vote_threshold: float
    weight_adjustment_max_delta: float
    vendor_scores: dict[str, dict[str, Any]]
    vendor_hire_min_jobs: int
    staff_promotion_min_tasks: int
    staff_promotion_min_first_pass: float
    staff_promotion_max_handoff: float
    brain_db: str
    last_worker_weight_review: dict[str, Any]
    role_memory_enabled: bool
    role_memory_baseline_override: bool
