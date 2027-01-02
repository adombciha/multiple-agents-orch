"""Research PLANNING: schema-shaped Manager replies still work after the stricter validators."""

import json
from unittest.mock import Mock

import pytest

from orchestrator.backends import model_calls, vendor_quota
from orchestrator.core.state import AgentOrchestrator
from orchestrator.roles import manager
from tests.helpers.ai_company import write_ai_company

REQUIREMENTS = json.dumps(
    {
        "project_overview": "Market study",
        "functional_requirements": ["Analyze market trends"],
        "technical_specifications": [],
        "scope_boundaries": ["Research only"],
    }
)


@pytest.fixture
def planning(tmp_path, monkeypatch):
    write_ai_company(
        tmp_path,
        state_overrides={
            "state": "PLANNING",
            "workflow_mode": "research",
            "research_roles": ["sales", "ra"],
        },
    )
    monkeypatch.setattr("orchestrator.core.state.subprocess.run", Mock())
    app = AgentOrchestrator(tmp_path)
    app.state.update(workflow_mode="research", research_roles=["sales", "ra"])
    app.save_state()
    app.request_path.write_text("Research market trends", encoding="utf-8")
    app.setup_worktree = Mock()
    calls = []

    def install(*manager_replies):
        replies = list(manager_replies)

        def call_agent(role, prompt, *args, **kwargs):
            calls.append((role, kwargs.get("response_validator")))
            return replies.pop(0) if role == "manager" else "sales notes"

        monkeypatch.setattr(app, "call_agent", call_agent)

    return app, calls, install


def roles(calls):
    return [role for role, _ in calls]


def test_valid_tracks_move_to_researching_with_reply_specialists(planning):
    app, calls, install = planning
    install(
        '{"use_sales": false}',
        REQUIREMENTS,
        '{"tracks": [{"role": "ra", "focus": "regulation"}, {"role": "sales", "focus": "pricing"}]}',
    )

    app.step_planning()

    assert app.state["state"] == "RESEARCHING"
    assert app.state["specialists"] == [
        {"role": "ra", "reason": "regulation"},
        {"role": "sales", "reason": "pricing"},
    ]
    assert roles(calls) == ["manager", "manager", "manager"]


def test_use_sales_true_consults_sales_once(planning):
    app, calls, install = planning
    install('{"use_sales": true}', REQUIREMENTS, '{"tracks": []}')

    app.step_planning()

    assert roles(calls) == ["manager", "sales", "manager", "manager"]
    assert app.state["state"] == "RESEARCHING"


def test_empty_tracks_fall_back_to_research_roles(planning):
    app, _, install = planning
    install('{"use_sales": false}', REQUIREMENTS, '{"tracks": []}')

    app.step_planning()

    assert app.state["state"] == "RESEARCHING"
    assert [s["role"] for s in app.state["specialists"]] == ["sales", "ra"]


def test_whitespace_padded_replies_are_accepted(planning):
    app, _, install = planning
    install(
        '\n  {"use_sales": false}\n',
        REQUIREMENTS + "\n",
        ' {"tracks": [{"role": "ra", "focus": "laws"}]}\n',
    )

    app.step_planning()

    assert app.state["specialists"] == [{"role": "ra", "reason": "laws"}]


def test_backend_receives_schema_specific_validators(planning):
    app, calls, install = planning
    install('{"use_sales": false}', REQUIREMENTS, '{"tracks": []}')

    app.step_planning()

    sales_validator, _, tracks_validator = [v for _, v in calls]
    assert not sales_validator('{"use_sales": "false"}')
    assert not tracks_validator('[{"role": "ra", "focus": "m"}]')


def test_tracks_contract_failure_after_sales_consultation_does_not_advance(
    planning, monkeypatch
):
    app, _, _ = planning
    app.config["ollama_router_enabled"] = False
    app.config["role_model_routes"]["manager"] = [["codex", "auto"]]
    app.config["role_model_routes"]["sales"] = [["codex", "auto"]]
    app.config_path.write_text(json.dumps(app.config), encoding="utf-8")
    monkeypatch.setattr(vendor_quota, "backend_available", Mock(return_value=True))
    replies = [
        '{"use_sales": true}',
        REQUIREMENTS,
        '{"tracks": [{"role": "pm", "focus": "x"}]}',
    ]

    def fake_codex(*args, **kwargs):
        return replies.pop(0) if kwargs["role"] == "manager" else "sales notes"

    monkeypatch.setitem(model_calls.ADAPTERS, "codex", fake_codex)

    app.run_to_end()

    assert app.state["state"] == "WAITING_FOR_OWNER"
    assert app.state["resume_state"] == "PLANNING"
    assert "contract" in app.state["human_review_details"]
    assert not app.state.get("specialists")


@pytest.mark.parametrize("reply", ['{"use_sales": 1}', '{"use_sales": 0}', '"true"'])
def test_sales_validator_rejects_non_boolean_lookalikes(reply):
    assert not manager.is_sales_selection_response(reply)


@pytest.mark.parametrize(
    "reply",
    [
        '{"tracks": null}',
        '{"tracks": [{"role": "ra", "focus": null}]}',
        '{"tracks": [null]}',
        '{"tracks": [{"role": "RA", "focus": "x"}]}',
    ],
)
def test_tracks_validator_rejects_more_wrong_shapes(reply):
    assert not manager.is_research_tracks_response(reply)


def test_tracks_validator_accepts_three_tracks():
    tracks = [{"role": "ra", "focus": f"q{i}"} for i in range(3)]
    assert manager.is_research_tracks_response(json.dumps({"tracks": tracks}))


@pytest.mark.parametrize("reply", ["null", "", "[]", None])
def test_requirements_validator_rejects_empty_and_non_strings(reply):
    assert not manager.is_requirements_json_response(reply)


def test_requirements_validator_still_accepts_complete_object():
    assert manager.is_requirements_json_response(REQUIREMENTS)
