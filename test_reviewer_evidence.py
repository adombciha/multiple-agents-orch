"""Keep approval evidence and owner-only decisions out of code repair loops."""

import json
from unittest.mock import Mock

import pytest

from orchestrator.core.state import AgentOrchestrator
from orchestrator.main import apply_approve, apply_review_decision
from orchestrator.roles.reviewer import (
    REVIEW_SCHEMA,
    is_code_review,
    unquote_git_path,
)
from test_workflow_e2e import git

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
    monkeypatch.setattr("orchestrator.roles.reviewer.scoring.record_event", Mock())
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
    monkeypatch.setattr("orchestrator.roles.reviewer.scoring.record_event", Mock())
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
    from orchestrator.roles.reviewer import scoring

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


def test_invalid_review_cannot_generate_repairs_or_allow_delivery(review_app):
    app = review_app
    app.call_agent.return_value = '{"status":"REJECTED","feedback":["Get approval"]}'
    app.step_reviewing_code()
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
