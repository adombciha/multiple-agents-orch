"""Every agy call carries its own task policy in MULTI_AGENTS_POLICY."""

import json
import os
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

from orchestrator.backends import backends
from orchestrator.core.errors import ModelCallCancelled, ResponseContractError
from orchestrator.roles.base_agent import is_strict_json_response
from orchestrator.roles.manager import SALES_SELECTION_SCHEMA
from tests.backends.test_agy_guard_hook import GUARD, payload
from tests.backends.test_agy_json_contract import agy_result, configure_routes


def test_call_agy_sends_policy_env_matching_the_task(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    configure_routes(app)
    seen = {}

    def run(_cmd, **kwargs):
        path = Path(kwargs["env"]["MULTI_AGENTS_POLICY"])
        seen["path"] = path
        seen["policy"] = json.loads(path.read_text(encoding="utf-8"))
        return agy_result('{"use_sales": false}')

    monkeypatch.setattr(backends, "run_agy_stream", run)
    result = app.call_role_model_routes(
        "manager",
        "Task",
        response_validator=is_strict_json_response,
        response_schema=SALES_SELECTION_SCHEMA,
    )
    policy = seen["policy"]
    assert policy["role"] == "manager"
    assert policy["stage"] == app.state.get("state")
    assert policy["allow_commands"] is False
    assert policy["writable_paths"] == []
    assert policy["structured_response"] is True
    assert policy["workspace"] == str(app.agent_workspace().resolve())
    assert seen["path"].parent == app.ai_dir / "agy-policy"
    assert not seen["path"].exists()
    assert json.loads(result) == {"use_sales": False}


def test_call_agy_removes_policy_file_when_agy_raises(
    initialized_orchestrator, monkeypatch
):
    seen = []

    def run(_cmd, **kwargs):
        seen.append(Path(kwargs["env"]["MULTI_AGENTS_POLICY"]))
        assert seen[0].is_file()
        raise RuntimeError("boom")

    monkeypatch.setattr(backends, "run_agy_stream", run)
    with pytest.raises(RuntimeError, match="boom"):
        backends.call_agy(
            initialized_orchestrator, "p", role="manager", model="test-model"
        )
    assert not seen[0].exists()


def test_call_agy_fails_visibly_when_policy_cannot_be_written(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    (app.ai_dir / "agy-policy").write_text("not a directory", encoding="utf-8")
    run = Mock(return_value=agy_result("text"))
    monkeypatch.setattr(backends, "run_agy_stream", run)
    with pytest.raises(OSError):
        backends.call_agy(app, "p", role="manager", model="test-model")
    run.assert_not_called()


def test_run_model_cli_passes_env_to_the_subprocess_only_when_given(
    tmp_path, monkeypatch
):
    monkeypatch.delenv("MULTI_AGENTS_POLICY", raising=False)
    code = (
        "import os;print(os.environ.get('MULTI_AGENTS_POLICY','<unset>'));"
        "print(bool(os.environ.get('PATH')))"
    )
    command = [sys.executable, "-c", code]
    given = backends.run_model_cli(
        command,
        cwd=tmp_path,
        env={"MULTI_AGENTS_POLICY": "/x/p.json"},
        timeout=30,
    )
    assert given.stdout.split() == ["/x/p.json", "True"]
    inherited = backends.run_model_cli(command, cwd=tmp_path, timeout=30)
    assert inherited.stdout.split() == ["<unset>", "True"]


@pytest.mark.parametrize(
    "output,complete",
    [
        ('{"event": "result", "result": {"status": "SUCCESS"}}\n', True),
        ('{"event": "result", "result": {"status": "SUCCESS"}}', False),
        ('{"event": "result", "result": {"status": 1}}\n', False),
        ("not json\n", False),
    ],
)
def test_stream_result_complete_matches_previous_detection(output, complete):
    assert backends._stream_result_complete(output) is complete


def test_call_agy_policy_fields_for_implementing_developer_accept_edits(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    app.state["state"] = "IMPLEMENTING"
    monkeypatch.setattr(app, "prepare_implementation", Mock())
    seen = {}

    def run(_cmd, **kwargs):
        path = Path(kwargs["env"]["MULTI_AGENTS_POLICY"])
        seen["path"] = path
        seen["policy"] = json.loads(path.read_text(encoding="utf-8"))
        return agy_result("[FILE_START: app.py]\nx = 1\n[FILE_END: app.py]")

    monkeypatch.setattr(backends, "run_agy_stream", run)
    output = backends.call_agy(app, "Implement", role="developer", model="test-model")
    assert "FILE_START" in output
    assert seen["policy"] == {
        "version": 1,
        "role": "developer",
        "stage": "IMPLEMENTING",
        "mode": "accept-edits",
        "structured_response": False,
        "allow_commands": False,
        "workspace": str(app.agent_workspace().resolve()),
        "writable_paths": [],
    }
    assert not seen["path"].exists()


def test_call_agy_removes_policy_file_when_cancelled(
    initialized_orchestrator, monkeypatch
):
    seen = []

    def run(_cmd, **kwargs):
        path = Path(kwargs["env"]["MULTI_AGENTS_POLICY"])
        seen.append(path)
        assert path.is_file()
        raise ModelCallCancelled("owner cancelled")

    monkeypatch.setattr(backends, "run_agy_stream", run)
    with pytest.raises(ModelCallCancelled, match="owner cancelled"):
        backends.call_agy(
            initialized_orchestrator, "p", role="reviewer", model="test-model"
        )
    assert not seen[0].exists()


def test_call_agy_removes_policy_file_on_contract_failure(
    initialized_orchestrator, monkeypatch
):
    seen = []

    def run(_cmd, **kwargs):
        path = Path(kwargs["env"]["MULTI_AGENTS_POLICY"])
        seen.append(path)
        assert path.is_file()
        return agy_result("")

    monkeypatch.setattr(backends, "run_agy_stream", run)
    with pytest.raises(ResponseContractError):
        backends.call_agy(
            initialized_orchestrator, "p", role="reviewer", model="test-model"
        )
    assert not seen[0].exists()


def test_run_model_cli_overrides_existing_policy_env_without_mutating_parent(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("MULTI_AGENTS_POLICY", "/stale/parent.json")
    command = [
        sys.executable,
        "-c",
        "import os; print(os.environ.get('MULTI_AGENTS_POLICY'))",
    ]
    done = backends.run_model_cli(
        command,
        cwd=tmp_path,
        env={"MULTI_AGENTS_POLICY": "/new/call.json"},
        timeout=30,
    )
    assert done.stdout.strip() == "/new/call.json"
    assert os.environ["MULTI_AGENTS_POLICY"] == "/stale/parent.json"


def test_call_codex_does_not_pass_policy_env(initialized_orchestrator, monkeypatch):
    app = initialized_orchestrator
    run = Mock(return_value=Mock(returncode=0, stdout="codex reply", stderr=""))
    monkeypatch.setattr(backends, "run_model_cli", run)
    result = backends.call_codex(app, "Task", role="manager", model="gpt-6-luna")
    assert result == "codex reply"
    assert run.call_args.kwargs.get("env") is None
    assert not (app.ai_dir / "agy-policy").exists()


def test_agy_task_policy_isolates_concurrent_contexts(initialized_orchestrator):
    app = initialized_orchestrator
    with backends.agy_task_policy(app, "reviewer", "plan", False) as outer:
        with backends.agy_task_policy(app, "qa", "plan", True) as inner:
            assert outer != inner
            assert outer.is_file()
            assert inner.is_file()
            assert json.loads(outer.read_text(encoding="utf-8"))["role"] == "reviewer"
            assert json.loads(inner.read_text(encoding="utf-8"))["role"] == "qa"
        assert not inner.exists()
        assert outer.is_file()
    assert not outer.exists()


def test_agy_task_policy_enforced_end_to_end_by_guard_script(initialized_orchestrator):
    app = initialized_orchestrator
    ws = app.agent_workspace().resolve()
    with backends.agy_task_policy(app, "reviewer", "plan", False) as policy_path:

        def invoke(tool_name, args=None):
            done = backends.run_model_cli(
                [sys.executable, str(GUARD)],
                cwd=ws,
                env={"MULTI_AGENTS_POLICY": str(policy_path)},
                input=json.dumps(payload(ws, tool_name, args)),
                timeout=30,
            )
            assert done.returncode == 0, done.stderr
            return json.loads(done.stdout)

        cmd = invoke("run_command")
        assert cmd["decision"] == "deny"
        assert "reviewer" in cmd["reason"]

        write = invoke("write_to_file", {"TargetFile": str(ws / "app.py")})
        assert write["decision"] == "deny"
        assert "reviewer" in write["reason"]

        view = invoke("view_file", {"AbsolutePath": str(ws / "app.py")})
        assert view == {"decision": "allow"}


@pytest.mark.parametrize(
    "output,complete",
    [
        (
            '{"event": "assistant", "message": "hi"}\n'
            '{"event": "result", "result": {"status": "SUCCESS"}}\n',
            True,
        ),
        ('{"event": "result", "result": null}\n', False),
        ('{"event": "result", "result": "ok"}\n', False),
        ("[1, 2]\n", False),
        ("", False),
    ],
)
def test_stream_result_complete_edge_cases(output, complete):
    assert backends._stream_result_complete(output) is complete
