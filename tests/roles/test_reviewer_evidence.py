"""Keep approval evidence and owner-only decisions out of code repair loops."""

import json
from unittest.mock import Mock

import pytest

from orchestrator.backends import model_calls, vendor_quota
from orchestrator.cli.owner_actions import apply_approve, apply_review_decision
from orchestrator.core.errors import ResponseContractError
from orchestrator.core.state import AgentOrchestrator
from orchestrator.roles.reviewer import (
    REVIEW_AUTHORIZATION_GUIDANCE,
    REVIEW_SCHEMA,
    is_code_review,
    unquote_git_path,
)
from tests.workflow.test_workflow_e2e import git

REQUEST = (
    "Only modify app.py. Run full offline regression using isolated temporary fixtures. "
    "Do not run real model performance tests."
)
APPROVED = {"status": "APPROVED", "feedback": [], "process_feedback": []}


@pytest.fixture
def review_app(initialized_orchestrator, monkeypatch):
    app = initialized_orchestrator
    app.request_path.write_text(REQUEST)
    app.requirements_path.write_text("Implement app.py with offline tests.")
    app.plan_path.write_text("Implement app.py after owner approval.")
    app.test_results_path.write_text("Exit code: 0\n749 passed")
    app.qa_report_path.write_text("QA_STATUS: PASSED\nOffline regression passed.")
    app.state.update(
        state="REVIEWING_CODE",
        tasks=[{"id": "T1", "target_files": ["app.py"], "status": "completed"}],
    )
    monkeypatch.setattr(app, "consult_specialists", Mock(return_value=""))
    monkeypatch.setattr(app, "call_agent", Mock(return_value=json.dumps(APPROVED)))
    monkeypatch.setattr(app, "escalate_developer_backend", Mock())
    monkeypatch.setattr(app, "get_active_model_for_role", Mock(return_value="offline"))
    monkeypatch.setattr("orchestrator.staff.scoring.record_event", Mock())
    monkeypatch.setattr(
        "requests.sessions.Session.request",
        Mock(side_effect=AssertionError("Unexpected network")),
    )
    return app


@pytest.mark.parametrize("changed", [None, "request", "plan"])
def test_review_and_specialists_receive_actual_approval_and_original_request(
    review_app, changed
):
    app = review_app
    app.record_implementation_approval("approve")
    record = dict(app.state["implementation_approval"])
    if changed:
        path = app.request_path if changed == "request" else app.plan_path
        path.write_text(path.read_text() + " Updated scope.")
    # A persisted machine context must not replace the authoritative request.
    app.agent_context_path.write_text(json.dumps({"request": "Stale request"}))

    app.step_reviewing_code()

    evidence = app.implementation_approval_evidence()
    assert evidence["matches_current_request_and_plan"] is (changed is None)
    assert evidence["record"] == record
    prompt = app.call_agent.call_args.args[1]
    context = app.consult_specialists.call_args.kwargs["context"]
    # Specialists get the requirements and plan as parameters, not inside context.
    assert app.consult_specialists.call_args.args[:2] == (
        app.requirements_path.read_text(),
        app.plan_path.read_text(),
    )
    assert app.requirements_path.read_text() not in context
    assert app.plan_path.read_text() not in context
    assert app.requirements_path.read_text() in prompt
    assert app.plan_path.read_text() in prompt
    for text in (prompt, context):
        assert app.request_path.read_text() in text
        assert json.dumps(evidence, ensure_ascii=False) in text
        assert "not that approval preceded the first edit" in text
        assert "not proof of an unauthorized edit" in text
        assert "isolated temporary test fixtures" in text
        assert "only offline validation was requested" in text
        assert "not additional owner requirements or approval evidence" in text
    assert "749 passed" in prompt
    assert app.call_agent.call_args.args[4] is is_code_review
    assert app.call_agent.call_args.args[5] == REVIEW_SCHEMA
    assert "process_feedback" in prompt
    assert app.state["state"] == "WAITING_FOR_DELIVERY"
    assert app.state["delivery"]["delivered"] is False


@pytest.fixture
def specialist_app(initialized_orchestrator, monkeypatch):
    app = initialized_orchestrator
    app.request_path.write_text(REQUEST)
    app.requirements_path.write_text("REQS_MARK derive offline tests.")
    app.plan_path.write_text("PLAN_MARK edit app.py.")
    app.test_results_path.write_text("Exit code: 0\n749 passed")
    app.qa_report_path.write_text("QA_STATUS: PASSED")
    app.state.update(
        state="REVIEWING_CODE",
        tasks=[{"id": "T1", "target_files": ["app.py"], "status": "completed"}],
        specialists=[
            {"role": "uiux", "reason": "UI"},
            {"role": "security", "reason": "sec"},
        ],
    )
    calls = []

    def fake_call_agent(role, prompt, *args, **kwargs):
        calls.append((role, prompt))
        return json.dumps(APPROVED) if role == "reviewer" else "ok"

    monkeypatch.setattr(app, "call_agent", fake_call_agent)
    monkeypatch.setattr(app, "escalate_developer_backend", Mock())
    monkeypatch.setattr(app, "get_active_model_for_role", Mock(return_value="offline"))
    monkeypatch.setattr("orchestrator.staff.scoring.record_event", Mock())
    monkeypatch.setattr(
        "requests.sessions.Session.request",
        Mock(side_effect=AssertionError("Unexpected network")),
    )
    return app, calls


@pytest.mark.parametrize(
    "criteria", [[], [{"id": "AC1", "status": "pending", "note": "CRIT_MARK"}]]
)
def test_review_specialists_receive_requirements_and_plan_once(
    specialist_app, monkeypatch, criteria
):
    app, calls = specialist_app
    monkeypatch.setattr(
        "orchestrator.roles.reviewer.acceptance_rows", lambda _app: criteria
    )
    requirements = app.requirements_path.read_text()
    plan = app.plan_path.read_text()

    app.step_reviewing_code()

    prompts = dict(calls)
    assert {"uiux", "security", "reviewer"} <= set(prompts)
    for role in ("uiux", "security"):
        prompt = prompts[role]
        assert prompt.count("REQS_MARK") == 1
        assert prompt.count("PLAN_MARK") == 1
        assert REQUEST in prompt
        for phrase in (
            "Owner Approval Evidence",
            "Owner Acceptance of Existing Changes",
            "not proof of an unauthorized edit",
            "No git repository, changes are directly in workspace.",
        ):
            assert phrase in prompt
        assert ("CRIT_MARK" in prompt) is bool(criteria)
        assert ("Recorded Per-Requirement Acceptance Evidence" in prompt) is bool(
            criteria
        )
    reviewer_prompt = prompts["reviewer"]
    assert (
        f"Derived Requirements:\n{requirements}\n\nImplementation Plan:\n{plan}"
        "\n\nUse the program-validated"
    ) in reviewer_prompt
    assert ("CRIT_MARK" in reviewer_prompt) is bool(criteria)
    assert app.state["state"] == "WAITING_FOR_DELIVERY"


def test_plan_review_specialist_prompt_has_requirements_and_plan_once(specialist_app):
    app, calls = specialist_app
    app.state["specialists"] = [{"role": "security", "reason": "sec"}]

    app.consult_specialists("REQS_MARK r", "PLAN_MARK p")

    ((role, prompt),) = calls
    assert role == "security"
    assert prompt.count("REQS_MARK") == 1
    assert prompt.count("PLAN_MARK") == 1
    assert "Additional Context:\nNone" in prompt


def test_review_does_not_invent_approval_for_a_legacy_run(review_app):
    app = review_app
    app.step_reviewing_code()
    assert '"record": {}' in app.call_agent.call_args.args[1]
    assert (
        '"matches_current_request_and_plan": false' in app.call_agent.call_args.args[1]
    )
    assert "implementation_approval" not in app.state


@pytest.mark.parametrize("matching_approval", [False, True])
@pytest.mark.parametrize("code_findings", [[], ["app.py: replace the unsafe call."]])
def test_process_blocker_pauses_without_rd_tasks_penalties_or_revision_cost(
    review_app, matching_approval, code_findings
):
    app = review_app
    if matching_approval:
        app.record_implementation_approval("approve")
    app.state["code_revisions"] = app.config["max_revisions"]
    app.state["plan_escalations"] = app.config["max_plan_escalations"]
    state_before = json.loads(json.dumps(app.state))
    blocker = "Owner must resolve the missing historical first-edit approval record."
    app.call_agent.return_value = json.dumps(
        {"status": "REJECTED", "feedback": code_findings, "process_feedback": [blocker]}
    )

    app.step_reviewing_code()

    app.load_config_and_state()
    assert app.state["state"] == "WAITING_FOR_OWNER"
    assert app.state["human_review_source"] == "Orchestrator"
    assert app.state["resume_state"] == app.state["pass_state"] == "REVIEWING_CODE"
    assert blocker in app.state["human_review_details"]
    for finding in code_findings:
        assert finding in app.reviewer_output_path.read_text()
    assert app.state["tasks"] == state_before["tasks"]
    assert app.state["code_revisions"] == state_before["code_revisions"]
    assert app.state["plan_escalations"] == state_before["plan_escalations"]
    assert app.state.get("implementation_approval") == state_before.get(
        "implementation_approval"
    )
    app.escalate_developer_backend.assert_not_called()
    from orchestrator.staff import scoring

    scoring.record_event.assert_not_called()
    saved = json.loads(app.reviewer_output_json_path.read_text())
    assert saved["process_feedback"] == [blocker]
    assert (
        "Process blockers (owner decision required)"
        in app.human_report_path.read_text()
    )


@pytest.mark.parametrize("decision", ["approve", "pass"])
def test_process_decision_retries_review_instead_of_implementation_or_delivery(
    review_app, decision
):
    app = review_app
    app.call_agent.return_value = json.dumps(
        {
            "status": "REJECTED",
            "feedback": [],
            "process_feedback": ["Clarify approval."],
        }
    )
    app.step_reviewing_code()
    if decision == "approve":
        assert apply_approve(app)
    else:
        apply_review_decision(app, "pass")
    assert app.state["state"] == "REVIEWING_CODE"
    assert "implementation_approval" not in app.state
    assert len(app.state["tasks"]) == 1

    app.call_agent.return_value = json.dumps(APPROVED)
    app.step_reviewing_code()
    assert app.state["state"] == "WAITING_FOR_DELIVERY"
    assert not app.state["delivery"]["delivered"]


def test_matching_approval_does_not_bypass_actual_out_of_scope_code_rejection(
    review_app,
):
    app = review_app
    app.record_implementation_approval("approve")
    finding = "outside.py: remove this change; the owner only authorized app.py."
    app.call_agent.return_value = json.dumps(
        {"status": "REJECTED", "feedback": [finding], "process_feedback": []}
    )
    app.step_reviewing_code()
    assert app.state["state"] == "IMPLEMENTING"
    assert app.state["code_revisions"] == 1
    assert finding in app.state["tasks"][-1]["description"]
    app.escalate_developer_backend.assert_called_once()


@pytest.mark.parametrize(
    "response,valid",
    [
        (APPROVED, True),
        (
            {
                "status": "REJECTED",
                "feedback": ["app.py defect"],
                "process_feedback": [],
            },
            True,
        ),
        (
            {
                "status": "REJECTED",
                "feedback": [],
                "process_feedback": ["Owner decision"],
            },
            True,
        ),
        ({"status": "APPROVED", "feedback": []}, False),
        ({**APPROVED, "process_feedback": ["Missing approval"]}, False),
        ({**APPROVED, "status": "REJECTED"}, False),
        ({**APPROVED, "feedback": [None]}, False),
        ({**APPROVED, "process_feedback": {}}, False),
        ({**APPROVED, "process_feedback": [" "]}, False),
        ({**APPROVED, "status": []}, False),
        ({**APPROVED, "extra": True}, False),
        ([], False),
    ],
)
def test_review_contract_separates_code_and_process_findings(response, valid):
    assert is_code_review(json.dumps(response)) is valid


def test_invalid_review_cannot_generate_repairs_or_allow_delivery(
    review_app, monkeypatch
):
    app = review_app
    monkeypatch.delattr(app, "call_agent")
    app.config["ollama_router_enabled"] = False
    app.config["role_model_routes"]["reviewer"] = [["codex", "auto"]]
    app.config_path.write_text(json.dumps(app.config), encoding="utf-8")
    app.save_state()
    monkeypatch.setattr(vendor_quota, "backend_available", Mock(return_value=True))
    monkeypatch.setitem(
        model_calls.ADAPTERS,
        "codex",
        Mock(return_value='{"status":"REJECTED","feedback":["Get approval"]}'),
    )
    with pytest.raises(
        ResponseContractError, match="Strict JSON contract failed for reviewer"
    ):
        app.step_reviewing_code()
    app.run_to_end()
    assert app.state["state"] == "WAITING_FOR_OWNER"
    assert app.state["resume_state"] == app.state["pass_state"] == "REVIEWING_CODE"
    assert len(app.state["tasks"]) == 1
    app.escalate_developer_backend.assert_not_called()


@pytest.mark.parametrize("changed", [False, True])
def test_review_receives_explicit_acceptance_bound_to_actual_contents(
    review_app, changed
):
    app = review_app
    (app.workspace / "app.py").write_text("VALUE = 1\n")
    app.call_agent.return_value = json.dumps(
        {
            "status": "REJECTED",
            "feedback": [],
            "process_feedback": ["Resolve first-edit approval timing."],
        }
    )
    app.step_reviewing_code()
    preview = app.present_existing_changes()
    apply_review_decision(app, "accept-existing", snapshot_id=preview["id"])
    record = dict(app.state["existing_changes_acceptance"])
    if changed:
        (app.workspace / "app.py").write_text("VALUE = 2\n")
    app.call_agent.return_value = json.dumps(APPROVED)

    app.step_reviewing_code()

    evidence = app.existing_changes_acceptance_evidence()
    assert evidence["matches_current_changes"] is (not changed)
    assert evidence["record"] == record
    for text in (
        app.call_agent.call_args.args[1],
        app.consult_specialists.call_args.kwargs["context"],
    ):
        assert json.dumps(evidence, ensure_ascii=False) in text
        assert "Do not request the same historical proof again" in text
        assert "does not establish prior approval" in text
        assert "A mismatched acceptance must not be used" in text
    assert app.state["state"] == "WAITING_FOR_DELIVERY"
    assert not app.state["delivery"]["delivered"]


def test_accepted_content_changing_during_review_cannot_reach_delivery(review_app):
    app = review_app
    path = app.workspace / "app.py"
    path.write_text("VALUE = 1\n")
    app.call_agent.return_value = json.dumps(
        {
            "status": "REJECTED",
            "feedback": [],
            "process_feedback": ["Resolve approval timing."],
        }
    )
    app.step_reviewing_code()
    preview = app.present_existing_changes()
    apply_review_decision(app, "accept-existing", snapshot_id=preview["id"])

    def review(*args, **kwargs):
        path.write_text("VALUE = 2\n")
        return json.dumps(APPROVED)

    app.call_agent.side_effect = review
    app.step_reviewing_code()
    assert app.state["state"] == "WAITING_FOR_OWNER"
    assert "changed during review" in app.state["human_review_details"]
    assert app.state["resume_state"] == "REVIEWING_CODE"
    assert len(app.state["tasks"]) == 1


def mixed_review(app):
    data = {
        "status": "REJECTED",
        "feedback": ["app.py: replace the unsafe call."],
        "process_feedback": ["Owner must resolve first-edit approval timing."],
    }
    app.call_agent.return_value = json.dumps(data)
    app.step_reviewing_code()
    return data


@pytest.mark.parametrize("legacy", [False, True])
def test_accepted_mixed_review_queues_only_code_once_after_restart(review_app, legacy):
    app = review_app
    (app.workspace / "app.py").write_text("VALUE = 1\n")
    app.record_implementation_approval("pass")
    prior = dict(app.state["implementation_approval"])
    data = mixed_review(app)
    if legacy:
        from orchestrator.roles.reviewer import render_code_review

        app.state["human_review_details"] = (
            "Reviewer requires an owner decision. Resolve the process blockers, then retry code review; no code repair task was created.\n\n"
            + render_code_review(data)
        )
        app.save_state()
    preview = app.present_existing_changes()
    app.load_config_and_state()
    apply_review_decision(app, "accept-existing", snapshot_id=preview["id"])
    app.load_config_and_state()
    app.call_agent.reset_mock()
    app.step_reviewing_code()
    app.call_agent.assert_not_called()
    assert app.state["state"] == "IMPLEMENTING"
    assert app.state["code_revisions"] == 1
    repair = app.state["tasks"][-1]
    assert repair["status"] == "pending"
    assert repair["target_files"] == ["app.py"]
    assert data["feedback"][0] in repair["description"]
    assert data["process_feedback"][0] not in repair["description"]
    assert app.state["implementation_approval"] == prior
    assert not app.state.get("delivery_confirmed")
    # Replaying the accepted review must not spend another revision or duplicate RD work.
    app.state["state"] = "REVIEWING_CODE"
    app.step_reviewing_code()
    assert app.state["code_revisions"] == 1
    assert len(app.state["tasks"]) == 2
    app.call_agent.assert_not_called()


@pytest.mark.parametrize("changed", ["content", "review"])
def test_stale_accepted_mixed_review_requires_fresh_review(review_app, changed):
    app = review_app
    path = app.workspace / "app.py"
    path.write_text("VALUE = 1\n")
    mixed_review(app)
    preview = app.present_existing_changes()
    apply_review_decision(app, "accept-existing", snapshot_id=preview["id"])
    if changed == "content":
        path.write_text("VALUE = 2\n")
    else:
        app.reviewer_output_json_path.write_text(
            json.dumps(
                {
                    "status": "REJECTED",
                    "feedback": ["app.py: different finding"],
                    "process_feedback": ["Different blocker"],
                }
            )
        )
    app.call_agent.reset_mock()
    app.call_agent.return_value = json.dumps(APPROVED)
    app.step_reviewing_code()
    app.call_agent.assert_called_once()
    assert len(app.state["tasks"]) == 1
    assert app.state["state"] == "WAITING_FOR_DELIVERY"


def test_generic_approve_does_not_release_mixed_review_to_rd(review_app):
    app = review_app
    mixed_review(app)
    apply_approve(app)
    app.call_agent.reset_mock()
    app.step_reviewing_code()
    app.call_agent.assert_called_once()
    assert app.state["state"] == "WAITING_FOR_OWNER"
    assert len(app.state["tasks"]) == 1
    assert app.state["code_revisions"] == 0


def test_accepted_mixed_review_keeps_revision_limits(review_app):
    app = review_app
    mixed_review(app)
    preview = app.present_existing_changes()
    apply_review_decision(app, "accept-existing", snapshot_id=preview["id"])
    app.state["code_revisions"] = app.config["max_revisions"]
    app.state["plan_escalations"] = app.config["max_plan_escalations"]
    app.call_agent.reset_mock()
    app.step_reviewing_code()
    app.call_agent.assert_not_called()
    assert app.state["state"] == "WAITING_FOR_OWNER"
    assert app.state["human_review_source"] == "Reviewer"
    assert "unsafe call" in app.state["human_review_details"]
    assert "approval timing" not in app.state["human_review_details"]
    assert len(app.state["tasks"]) == 1


def test_reviewer_sees_untracked_files_with_quoted_names(tmp_path, monkeypatch):
    git(tmp_path, "init", "-b", "master")
    git(tmp_path, "config", "user.name", "Offline Test")
    git(tmp_path, "config", "user.email", "offline@example.com")
    (tmp_path / ".gitignore").write_text(".ai-company*\nbrain.db*\n")
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-m", "shared baseline")
    app = AgentOrchestrator(tmp_path)
    app.init_project()
    worktree = app.ai_dir / "worktree"
    git(tmp_path, "worktree", "add", "-b", "ai-feature-branch", str(worktree))
    files = {
        "test answer.py": "SPACED = 1",
        "說明.md": "UNICODE_DOC",
        "plain.py": "PLAIN = 1",
    }
    for name, content in files.items():
        (worktree / name).write_text(content + "\n", encoding="utf-8")
    app.requirements_path.write_text("Add the three files")
    app.plan_path.write_text("Implement the requested files")
    app.test_results_path.write_text("Tests passed in feature worktree")
    monkeypatch.setattr(app, "consult_specialists", Mock(return_value=""))
    call = Mock(return_value=json.dumps(APPROVED))
    monkeypatch.setattr(app, "call_agent", call)
    monkeypatch.setattr(
        "requests.sessions.Session.request",
        Mock(side_effect=AssertionError("Unexpected network")),
    )

    app.step_reviewing_code()

    untracked = call.call_args.args[1].split("Untracked File Diffs:\n", 1)[1]
    for content in files.values():
        assert content in untracked


def test_reviewer_pauses_when_untracked_diff_is_unreadable(review_app, monkeypatch):
    app = review_app
    app.has_git = True

    def command(args, **kwargs):
        if args[1] == "merge-base":
            return 0, "baseline"
        if args[1] == "status":
            return 0, "stdout:\n?? new.py\nstderr:\n"
        if "--no-index" in args:
            return 1, "stdout:\n\nstderr:\nerror: Could not access 'new.py'\n"
        return 0, "diff"

    monkeypatch.setattr(app, "run_command", command)

    app.step_reviewing_code()

    app.call_agent.assert_not_called()
    assert app.state["state"] == "WAITING_FOR_OWNER"
    assert app.state["resume_state"] == "REVIEWING_CODE"
    assert "Git review evidence failed" in app.state["human_review_details"]
    assert "new.py" in app.state["human_review_details"]


@pytest.mark.parametrize(
    "quoted,path",
    [
        ("plain.py", "plain.py"),
        ('"test answer.py"', "test answer.py"),
        ('"\\350\\252\\252\\346\\230\\216.md"', "說明.md"),
        ('"q\\"uote.py"', 'q"uote.py'),
        ('"tab\\tx.py"', "tab\tx.py"),
        ('"說 明.md"', "說 明.md"),
    ],
)
def test_unquote_git_path(quoted, path):
    assert unquote_git_path(quoted) == path


@pytest.mark.parametrize(
    "quoted,path",
    [
        ("", ""),
        ('"', '"'),
        ('""', ""),
        ('"unclosed', '"unclosed'),
        ('unclosed"', 'unclosed"'),
        ('"back\\\\slash.py"', "back\\slash.py"),
        ('"a\\ab\\bf\\fn\\nr\\rt\\tv\\v"', "a\ab\bf\fn\nr\rt\tv\v"),
        (
            '"sub dir/\\350\\252\\252\\"\\346\\230\\216\\t\\346\\252\\224.py"',
            'sub dir/說"明\t檔.py',
        ),
    ],
)
def test_unquote_git_path_edge_cases(quoted, path):
    assert unquote_git_path(quoted) == path


@pytest.mark.parametrize("quote_path", ["true", "false"])
def test_reviewer_sees_quotes_tabs_nested_empty_and_raw_quotepath(
    tmp_path, monkeypatch, quote_path
):
    git(tmp_path, "init", "-b", "master")
    git(tmp_path, "config", "user.name", "Offline Test")
    git(tmp_path, "config", "user.email", "offline@example.com")
    git(tmp_path, "config", "core.quotePath", quote_path)
    (tmp_path / ".gitignore").write_text(".ai-company*\nbrain.db*\n")
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-m", "shared baseline")

    app = AgentOrchestrator(tmp_path)
    app.init_project()
    worktree = app.ai_dir / "worktree"
    git(tmp_path, "worktree", "add", "-b", "ai-feature-branch", str(worktree))

    files = {
        'q"uote.py': "QUOTED_NAME = 1\n",
        "tab\tx.py": "TABBED_NAME = 1\n",
        "back\\slash.py": "BACKSLASH_NAME = 1\n",
        'sub dir/說"明\t檔.py': "NESTED_SPECIAL = 1\n",
        "-dash.py": "DASH_PREFIX = 1\n",
        "empty spaced.md": "",
    }
    for name, content in files.items():
        path = worktree / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    expected_status = git(worktree, "status", "--short", "--untracked-files=all")
    app.requirements_path.write_text("Add untracked files with special names")
    app.plan_path.write_text("Implement requested files")
    app.test_results_path.write_text("Tests passed in feature worktree")
    specialists = Mock(return_value="")
    monkeypatch.setattr(app, "consult_specialists", specialists)
    call = Mock(return_value=json.dumps(APPROVED))
    monkeypatch.setattr(app, "call_agent", call)
    monkeypatch.setattr(
        "requests.sessions.Session.request",
        Mock(side_effect=AssertionError("Unexpected network")),
    )

    app.step_reviewing_code()

    assert app.state["state"] == "WAITING_FOR_DELIVERY"
    prompt = call.call_args.args[1]
    specialist_ctx = specialists.call_args.kwargs["context"]
    assert f"Git Status (includes untracked files):\n{expected_status}" in prompt
    for text in (prompt, specialist_ctx):
        untracked = text.split("Untracked File Diffs:\n", 1)[1]
        assert "QUOTED_NAME = 1" in untracked
        assert "TABBED_NAME = 1" in untracked
        assert "BACKSLASH_NAME = 1" in untracked
        assert "NESTED_SPECIAL = 1" in untracked
        assert "DASH_PREFIX = 1" in untracked
        assert "empty spaced.md" in untracked


@pytest.mark.parametrize(
    "status_stdout,failing_path,failure_result",
    [
        (
            '?? "missing \\"file\\".py"\n',
            'missing "file".py',
            (1, "stdout:\n\nstderr:\nerror: Could not access\n"),
        ),
        (
            '?? "\\350\\252\\252\\346\\230\\216.md"\n',
            "說明.md",
            (1, "stdout:\n   \n\t\nstderr:\n"),
        ),
        (
            "?? bad.py\n",
            "bad.py",
            (128, "stdout:\npartial output\nstderr:\nfatal: bad object\n"),
        ),
        (
            '?? ok.py\n?? "second bad.py"\n',
            "second bad.py",
            (128, "stdout:\n\nstderr:\nfatal: permission denied\n"),
        ),
    ],
)
def test_reviewer_pauses_on_untracked_diff_error_variants_and_recovers(
    review_app, monkeypatch, status_stdout, failing_path, failure_result
):
    app = review_app
    app.has_git = True
    no_index_paths = []
    fail_mode = True

    def command(args, **kwargs):
        if args[1] == "merge-base":
            return 0, "baseline"
        if args[1] == "status":
            return 0, f"stdout:\n{status_stdout}stderr:\n"
        if "--no-index" in args:
            target = args[-1]
            no_index_paths.append(target)
            if fail_mode and target == failing_path:
                return failure_result
            return 1, f"diff --git a/{target} b/{target}\n+OK = 1\n"
        return 0, "diff"

    monkeypatch.setattr(app, "run_command", command)

    app.step_reviewing_code()

    assert failing_path in no_index_paths
    app.consult_specialists.assert_not_called()
    app.call_agent.assert_not_called()
    assert app.state["state"] == "WAITING_FOR_OWNER"
    assert app.state["resume_state"] == app.state["pass_state"] == "REVIEWING_CODE"
    assert "Git review evidence failed" in app.state["human_review_details"]
    assert failing_path in app.state["human_review_details"]

    # After the owner resolves the git read failure and retries, review completes.
    fail_mode = False
    assert apply_approve(app)
    app.step_reviewing_code()
    app.call_agent.assert_called_once()
    assert app.state["state"] == "WAITING_FOR_DELIVERY"


def test_reviewer_skips_no_index_when_status_has_only_tracked_entries(
    review_app, monkeypatch
):
    app = review_app
    app.has_git = True
    commands = []

    def command(args, **kwargs):
        commands.append(args)
        if args[1] == "merge-base":
            return 0, "baseline"
        if args[1] == "status":
            return (
                0,
                "stdout:\nM  app.py\n M modified.py\nA  added.py\nR  old.py -> new.py\nstderr:\n",
            )
        return 0, "diff"

    monkeypatch.setattr(app, "run_command", command)

    app.step_reviewing_code()

    assert not any("--no-index" in args for args in commands)
    assert "Untracked File Diffs:\nNone" in app.call_agent.call_args.args[1]
    assert app.state["state"] == "WAITING_FOR_DELIVERY"


def test_review_specialists_with_git_diff_and_acceptance_receive_requirements_and_plan_once(
    tmp_path, monkeypatch
):
    git(tmp_path, "init", "-b", "master")
    git(tmp_path, "config", "user.name", "Offline Test")
    git(tmp_path, "config", "user.email", "offline@example.com")
    (tmp_path / ".gitignore").write_text(".ai-company*\nbrain.db*\n")
    (tmp_path / "app.py").write_text("VALUE = 0\n")
    (tmp_path / "guard.py").write_text("POLICY = 'old'\n")
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-m", "shared baseline")
    baseline = git(tmp_path, "rev-parse", "HEAD")

    app = AgentOrchestrator(tmp_path)
    app.init_project()
    worktree = app.ai_dir / "worktree"
    git(tmp_path, "worktree", "add", "-b", "ai-feature-branch", str(worktree))

    # Advance target branch so target drift is populated separately from task edits.
    (tmp_path / "guard.py").write_text("POLICY = 'target_drift_marker'\n")
    git(tmp_path, "add", "guard.py")
    git(tmp_path, "commit", "-m", "later target commit")

    # Task changes: one tracked modification and one untracked file.
    (worktree / "app.py").write_text("VALUE = 42  # TASK_DIFF_MARK\n")
    (worktree / "helper.py").write_text("HELPER = 'UNTRACKED_MARK'\n")

    shot = tmp_path / "mock.png"
    shot.write_bytes(b"PNGDATA")

    requirements = "REQS_MARK keep {scope} exact.\n"
    plan = "PLAN_MARK edit app.py for {value}.\n"
    criteria = [{"id": "AC1", "status": "pending", "note": "CRIT_MARK {check}"}]
    app.request_path.write_text(REQUEST, encoding="utf-8")
    app.requirements_path.write_text(requirements, encoding="utf-8")
    app.plan_path.write_text(plan, encoding="utf-8")
    app.test_results_path.write_text("Exit code: 0\n10 passed", encoding="utf-8")
    app.qa_report_path.write_text("QA_STATUS: PASSED", encoding="utf-8")

    code_review_roles = (
        "security",
        "ra",
        "sre",
        "devops",
        "uiux",
        "uiux_visual_review",
        "fae",
        "integration",
    )
    app.state.update(
        state="REVIEWING_CODE",
        tasks=[{"id": "T1", "target_files": ["app.py"], "status": "completed"}],
        visual_image_paths=[str(shot)],
        specialists=[
            {"role": role, "reason": f"Check {role}"} for role in code_review_roles
        ]
        + [{"role": "sales", "reason": "Must be skipped in code review"}],
    )
    app.record_implementation_approval("approve")

    calls = []

    def fake_call_agent(
        role, prompt, system_prompt=None, image_paths=None, *args, **kwargs
    ):
        calls.append((role, prompt, image_paths))
        if role == "reviewer":
            return json.dumps(current_verdict["data"])
        return f"notes from {role}"

    current_verdict = {
        "data": {
            "status": "REJECTED",
            "feedback": [],
            "process_feedback": ["Resolve approval timing."],
        }
    }
    monkeypatch.setattr(app, "call_agent", fake_call_agent)
    monkeypatch.setattr(app, "escalate_developer_backend", Mock())
    monkeypatch.setattr(app, "get_active_model_for_role", Mock(return_value="offline"))
    monkeypatch.setattr("orchestrator.staff.scoring.record_event", Mock())
    monkeypatch.setattr(
        "orchestrator.roles.reviewer.acceptance_rows", lambda _app: criteria
    )
    monkeypatch.setattr(
        "requests.sessions.Session.request",
        Mock(side_effect=AssertionError("Unexpected network")),
    )

    # First pass records an owner acceptance bound to the actual workspace snapshot.
    app.step_reviewing_code()
    preview = app.present_existing_changes()
    apply_review_decision(app, "accept-existing", snapshot_id=preview["id"])
    approval_json = json.dumps(
        app.implementation_approval_evidence(), ensure_ascii=False
    )
    acceptance_json = json.dumps(
        app.existing_changes_acceptance_evidence(), ensure_ascii=False
    )

    calls.clear()
    current_verdict["data"] = APPROVED
    app.step_reviewing_code()

    called_roles = [role for role, _, _ in calls]
    assert set(code_review_roles) | {"reviewer"} == set(called_roles)
    assert "sales" not in called_roles

    by_role = {role: (prompt, image_paths) for role, prompt, image_paths in calls}
    for role in code_review_roles:
        prompt, image_paths = by_role[role]
        assert prompt.count("REQS_MARK") == 1, role
        assert prompt.count("PLAN_MARK") == 1, role
        assert "{scope}" in prompt, role
        assert "{value}" in prompt, role
        assert "Derived Requirements:" not in prompt, role
        assert "Implementation Plan:" not in prompt, role
        for expected in (
            REQUEST,
            approval_json,
            acceptance_json,
            "CRIT_MARK {check}",
            "Recorded Per-Requirement Acceptance Evidence",
            f"Shared Git baseline: {baseline}",
            "TASK_DIFF_MARK",
            "UNTRACKED_MARK",
            "guard.py",
        ):
            assert expected in prompt, f"{role} missing {expected!r}"
        assert (
            prompt.index("Owner Acceptance of Existing Changes:")
            < prompt.index("Use the program-validated")
            < prompt.index("Recorded Per-Requirement Acceptance Evidence:")
            < prompt.index(f"Shared Git baseline: {baseline}")
        ), role
        if role == "uiux_visual_review":
            assert image_paths == [str(shot)]
            assert f"[IMAGE: {shot}]" in prompt

    reviewer_prompt, _ = by_role["reviewer"]
    assert (
        f"Derived Requirements:\n{requirements}\n\nImplementation Plan:\n{plan}"
        "\n\nUse the program-validated"
    ) in reviewer_prompt
    assert approval_json in reviewer_prompt
    assert acceptance_json in reviewer_prompt
    assert "CRIT_MARK {check}" in reviewer_prompt
    assert f"Shared Git baseline: {baseline}" in reviewer_prompt
    assert "TASK_DIFF_MARK" in reviewer_prompt
    assert "UNTRACKED_MARK" in reviewer_prompt
    assert "guard.py" in reviewer_prompt
    for role in code_review_roles:
        assert f"notes from {role}" in reviewer_prompt
    saved_notes = app.specialist_review_path.read_text(encoding="utf-8")
    for role in code_review_roles:
        assert f"notes from {role}" in saved_notes
    assert app.state["state"] == "WAITING_FOR_DELIVERY"


def test_step_reviewing_plan_specialists_keep_no_extra_context(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    app.request_path.write_text("Build feature X.", encoding="utf-8")
    app.requirements_path.write_text("REQS_MARK build X.", encoding="utf-8")
    app.plan_path.write_text("PLAN_MARK change x.py.", encoding="utf-8")
    app.state.update(
        state="REVIEWING_PLAN",
        specialists=[
            {"role": "uiux", "reason": "UI"},
            {"role": "security", "reason": "sec"},
        ],
    )
    calls = []

    def fake_call_agent(role, prompt, *args, **kwargs):
        calls.append((role, prompt))
        if role == "architect":
            return json.dumps({"status": "APPROVED", "feedback": []})
        return f"plan notes from {role}"

    monkeypatch.setattr(app, "call_agent", fake_call_agent)
    monkeypatch.setattr(
        "requests.sessions.Session.request",
        Mock(side_effect=AssertionError("Unexpected network")),
    )

    app.step_reviewing_plan()

    prompts = dict(calls)
    assert {"uiux", "security", "architect"} == set(prompts)
    for role, expected_context in (
        ("uiux", "Context:\nResearch focus: UI\n\n"),
        ("security", "Additional Context:\nNone\n\n"),
    ):
        prompt = prompts[role]
        assert prompt.count("REQS_MARK") == 1
        assert prompt.count("PLAN_MARK") == 1
        assert expected_context in prompt
        assert "Owner Approval Evidence" not in prompt
        assert "Derived Requirements:" not in prompt
    assert "plan notes from uiux" in prompts["architect"]
    assert "plan notes from security" in prompts["architect"]
    assert app.state["state"] == "IMPLEMENTING"


def test_readme_only_code_review_still_skips_specialists_and_keeps_reviewer_prompt(
    specialist_app,
):
    app, calls = specialist_app
    app.request_path.write_text("Only modify README.md.", encoding="utf-8")
    app.requirements_path.write_text(
        "REQS_MARK update README.md only.", encoding="utf-8"
    )
    app.plan_path.write_text("PLAN_MARK edit README.md.", encoding="utf-8")

    app.step_reviewing_code()

    assert [role for role, _ in calls] == ["reviewer"]
    reviewer_prompt = calls[0][1]
    assert (
        f"Derived Requirements:\n{app.requirements_path.read_text(encoding='utf-8')}\n\n"
        f"Implementation Plan:\n{app.plan_path.read_text(encoding='utf-8')}\n\n"
        "Use the program-validated"
    ) in reviewer_prompt
    assert app.state["state"] == "WAITING_FOR_DELIVERY"


@pytest.mark.parametrize(
    "criteria", [[], [{"id": "AC1", "status": "pending", "note": "CRIT_MARK"}]]
)
def test_review_context_preserves_exact_guidance_and_section_boundaries(
    specialist_app, monkeypatch, criteria
):
    app, calls = specialist_app
    monkeypatch.setattr(
        "orchestrator.roles.reviewer.acceptance_rows", lambda _app: criteria
    )
    assert REVIEW_AUTHORIZATION_GUIDANCE.startswith("Use the program-validated")
    assert REVIEW_AUTHORIZATION_GUIDANCE.endswith(
        "adding approval statements to source.\n"
    )
    assert "{" not in REVIEW_AUTHORIZATION_GUIDANCE
    assert "}" not in REVIEW_AUTHORIZATION_GUIDANCE

    app.step_reviewing_code()

    prompts = dict(calls)
    expected_guidance = REVIEW_AUTHORIZATION_GUIDANCE
    if criteria:
        expected_guidance += (
            "\nRecorded Per-Requirement Acceptance Evidence:\n"
            + json.dumps(criteria, ensure_ascii=False)
            + "\nUse the recorded results as evidence. A pending criterion alone is not a code "
            "defect. The delivery gate handles owner verification and acceptance.\n"
        )
    requirements = app.requirements_path.read_text(encoding="utf-8")
    plan = app.plan_path.read_text(encoding="utf-8")

    reviewer_prompt = prompts["reviewer"]
    assert (
        f"\n\nDerived Requirements:\n{requirements}\n\n"
        f"Implementation Plan:\n{plan}\n\n"
        f"{expected_guidance}\n\nMachine Context:\n"
    ) in reviewer_prompt
    for role in ("uiux", "security"):
        prompt = prompts[role]
        assert (
            f"\n\n{expected_guidance}\nNo git repository, changes are directly in workspace."
        ) in prompt
        assert "Derived Requirements:" not in prompt
        assert "Implementation Plan:" not in prompt
