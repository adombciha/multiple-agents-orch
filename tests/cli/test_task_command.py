"""`task`: one routed, text-only model call that leaves workflow state alone (#222)."""

from __future__ import annotations

import hashlib
import json
import shutil
import sys
from unittest.mock import Mock

import pytest

from orchestrator.backends.cloud_routing import ModelDiscoveryError
from orchestrator.backends.local_resources import LocalResourceBusy
from orchestrator.backends.ollama_client import InputContextExceeded
from orchestrator.cli.main import main
from orchestrator.core.errors import ModelCallCancelled
from orchestrator.core.runlock import RunLock
from tests.helpers.ai_company import write_ai_company

BACKENDS = "orchestrator.backends.backends."
OLLAMA = [["ollama", "auto"]]
CODEX_THEN_OLLAMA = [["codex", "auto"], ["ollama", "auto"]]


def _forbidden(name):
    return Mock(side_effect=AssertionError(f"Unexpected {name} call"))


def _setup(tmp_path, monkeypatch, no_git, routes=None, role="assistant", **backends):
    """An initialized project, mocked backends, and the paths `task` needs."""
    monkeypatch.chdir(tmp_path)
    overrides = {"ollama_router_enabled": True}
    if routes is not None:
        overrides["role_model_routes"] = {role: routes}
    write_ai_company(tmp_path, config_overrides=overrides)
    mocks = {
        "call_codex": backends.get("codex", _forbidden("codex")),
        "call_agy": backends.get("agy", _forbidden("agy")),
        "call_ollama": backends.get("ollama", _forbidden("ollama")),
        "ollama_auto_candidates": backends.get(
            "candidates", Mock(return_value=["gemma4:e2b"])
        ),
        "route_ollama_model_with_router": Mock(return_value=None),
        "backend_available": Mock(return_value=True),
    }
    targets = {
        "call_codex": "orchestrator.backends.backends.call_codex",
        "call_agy": "orchestrator.backends.backends.call_agy",
        "call_ollama": "orchestrator.backends.ollama_client.call_ollama",
        "ollama_auto_candidates": "orchestrator.backends.ollama_client.ollama_auto_candidates",
        "route_ollama_model_with_router": "orchestrator.backends.model_router.route_ollama_model_with_router",
        "backend_available": "orchestrator.backends.vendor_quota.backend_available",
    }
    for name, mock in mocks.items():
        monkeypatch.setattr(targets[name], mock)
    prompt = tmp_path / "prompt.txt"
    prompt.write_text("Say hi.", encoding="utf-8")
    workspace = tmp_path / "ws"
    workspace.mkdir()
    return mocks, prompt, workspace


def _run(monkeypatch, capsys, role, prompt, workspace, *extra):
    argv = ["orchestrator.py", "task", "--role", role]
    argv += ["--prompt-file", str(prompt), "--workspace", str(workspace), *extra]
    monkeypatch.setattr(sys, "argv", argv)
    code = main()
    captured = capsys.readouterr()
    return (code or 0), captured.out, captured.err


def _json(out):
    lines = out.splitlines()
    assert len(lines) == 1, out
    return json.loads(lines[0])


def _digests(root):
    return {
        str(path.relative_to(root)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def test_task_prints_one_json_line_with_the_route_that_answered(
    tmp_path, monkeypatch, capsys, no_git
):
    mocks, prompt, ws = _setup(
        tmp_path,
        monkeypatch,
        no_git,
        CODEX_THEN_OLLAMA,
        codex=Mock(side_effect=RuntimeError("codex down")),
        ollama=Mock(return_value="reply"),
    )

    code, out, err = _run(monkeypatch, capsys, "assistant", prompt, ws, "--json")

    assert code == 0
    assert _json(out) == {
        "status": "ok",
        "backend": "ollama",
        "model": "gemma4:e2b",
        "result": "reply",
        "files_changed": [],
        "reason": None,
    }
    assert "codex/auto failed" in err


def test_task_plain_mode_prints_only_the_reply(tmp_path, monkeypatch, capsys, no_git):
    _, prompt, ws = _setup(
        tmp_path, monkeypatch, no_git, OLLAMA, ollama=Mock(return_value="reply")
    )

    code, out, _ = _run(monkeypatch, capsys, "assistant", prompt, ws)

    assert (code, out) == (0, "reply\n")


def test_task_without_routes_calls_no_backend_and_exits_3(
    tmp_path, monkeypatch, capsys, no_git
):
    mocks, prompt, ws = _setup(tmp_path, monkeypatch, no_git, [])

    code, out, _ = _run(monkeypatch, capsys, "assistant", prompt, ws, "--json")

    result = _json(out)
    assert code == 3
    assert result["status"] == "failed"
    assert result["backend"] is None and result["model"] is None
    assert "assistant" in result["reason"] and "route" in result["reason"]
    for name in ("call_codex", "call_agy", "call_ollama"):
        mocks[name].assert_not_called()


@pytest.mark.parametrize(
    "ollama_error, candidates",
    [
        (None, []),
        (InputContextExceeded("too big"), ["gemma4:e2b"]),
        (LocalResourceBusy("busy"), ["gemma4:e2b"]),
        (ModelDiscoveryError("ollama", "unavailable", "x"), ["gemma4:e2b"]),
    ],
)
def test_task_exits_3_when_no_model_ran(
    tmp_path, monkeypatch, capsys, no_git, ollama_error, candidates
):
    ollama = Mock(side_effect=ollama_error or AssertionError("Unexpected ollama call"))
    _, prompt, ws = _setup(
        tmp_path,
        monkeypatch,
        no_git,
        OLLAMA,
        ollama=ollama,
        candidates=Mock(return_value=candidates),
    )

    code, out, _ = _run(monkeypatch, capsys, "assistant", prompt, ws, "--json")

    result = _json(out)
    assert code == 3
    assert result["status"] == "failed"
    assert result["reason"]


def test_task_exits_1_when_a_model_ran_and_failed(
    tmp_path, monkeypatch, capsys, no_git
):
    _, prompt, ws = _setup(
        tmp_path,
        monkeypatch,
        no_git,
        OLLAMA,
        ollama=Mock(side_effect=RuntimeError("boom")),
    )
    code, out, _ = _run(monkeypatch, capsys, "assistant", prompt, ws, "--json")
    assert code == 1
    assert "boom" in _json(out)["reason"]


def test_task_exits_1_when_codex_ran_before_a_local_refusal(
    tmp_path, monkeypatch, capsys, no_git
):
    _, prompt, ws = _setup(
        tmp_path,
        monkeypatch,
        no_git,
        CODEX_THEN_OLLAMA,
        codex=Mock(side_effect=RuntimeError("codex crashed")),
        ollama=Mock(side_effect=InputContextExceeded("too big")),
    )
    code, out, _ = _run(monkeypatch, capsys, "assistant", prompt, ws, "--json")
    assert code == 1
    assert _json(out)["status"] == "failed"


def _quota_then_ollama():
    return {
        "codex": Mock(side_effect=RuntimeError("quota exceeded")),
        "ollama": Mock(return_value="reply"),
    }


@pytest.mark.parametrize(
    "routes, backends",
    [
        (OLLAMA, {"ollama": Mock(return_value="reply")}),
        (CODEX_THEN_OLLAMA, _quota_then_ollama()),
        (OLLAMA, {"ollama": Mock(side_effect=RuntimeError("boom"))}),
    ],
    ids=["success", "codex-quota", "route-failure"],
)
def test_task_leaves_every_project_and_workspace_file_untouched(
    tmp_path, monkeypatch, capsys, no_git, routes, backends
):
    _, prompt, ws = _setup(tmp_path, monkeypatch, no_git, routes, **backends)
    (ws / "keep.txt").write_text("x", encoding="utf-8")
    before = _digests(tmp_path)

    _run(monkeypatch, capsys, "assistant", prompt, ws, "--json")

    assert _digests(tmp_path) == before
    state = json.loads((tmp_path / ".ai-company" / "state.json").read_text("utf-8"))
    assert "failed_model_routes" not in state
    assert "quota_exhausted_backends" not in state


def test_task_runs_cloud_clis_in_the_given_workspace(
    tmp_path, monkeypatch, capsys, no_git
):
    seen = []
    codex = Mock(
        side_effect=lambda orch, *a, **k: seen.append(orch.agent_workspace()) or "ok"
    )
    _, prompt, ws = _setup(
        tmp_path, monkeypatch, no_git, [["codex", "auto"]], codex=codex
    )
    (tmp_path / ".ai-company" / "worktree").mkdir()

    code, _, _ = _run(monkeypatch, capsys, "assistant", prompt, ws, "--json")

    assert code == 0
    assert seen == [ws.resolve()]


@pytest.mark.parametrize(
    "role", ["developer_junior", "developer_senior", "architect", "reviewer"]
)
def test_task_rejects_developer_and_review_roles(
    tmp_path, monkeypatch, capsys, no_git, role
):
    mocks, prompt, ws = _setup(tmp_path, monkeypatch, no_git, OLLAMA, role=role)

    code, out, _ = _run(monkeypatch, capsys, role, prompt, ws, "--json")

    result = _json(out)
    assert code == 1 and result["status"] == "failed"
    assert "continue" not in result["reason"]
    assert "set-backend" not in result["reason"]
    for name in ("call_codex", "call_agy", "call_ollama"):
        mocks[name].assert_not_called()


def _no_config(tmp_path, prompt, ws):
    (tmp_path / ".ai-company" / "config.json").unlink()
    return "assistant", prompt, ws


def _missing_prompt(tmp_path, prompt, ws):
    return "assistant", tmp_path / "missing.txt", ws


def _blank_prompt(tmp_path, prompt, ws):
    prompt.write_text("  \n\t", encoding="utf-8")
    return "assistant", prompt, ws


def _workspace_is_a_file(tmp_path, prompt, ws):
    return "assistant", prompt, prompt


def _unknown_role(tmp_path, prompt, ws):
    return "nosuchrole", prompt, ws


@pytest.mark.parametrize(
    "arrange",
    [_no_config, _missing_prompt, _blank_prompt, _workspace_is_a_file, _unknown_role],
)
def test_task_input_errors_exit_1(tmp_path, monkeypatch, capsys, no_git, arrange):
    mocks, prompt, ws = _setup(tmp_path, monkeypatch, no_git, OLLAMA)
    role, prompt, ws = arrange(tmp_path, prompt, ws)

    code, out, _ = _run(monkeypatch, capsys, role, prompt, ws, "--json")

    assert code == 1
    assert _json(out)["status"] == "failed"
    mocks["call_ollama"].assert_not_called()


def test_task_reports_a_cancelled_model_call(tmp_path, monkeypatch, capsys, no_git):
    _, prompt, ws = _setup(
        tmp_path,
        monkeypatch,
        no_git,
        OLLAMA,
        ollama=Mock(side_effect=ModelCallCancelled("x")),
    )

    code, out, _ = _run(monkeypatch, capsys, "assistant", prompt, ws, "--json")

    assert code == 1
    assert _json(out)["status"] == "failed"


def test_task_runs_while_execution_lock_is_held(tmp_path, monkeypatch, capsys, no_git):
    _, prompt, ws = _setup(
        tmp_path, monkeypatch, no_git, OLLAMA, ollama=Mock(return_value="reply")
    )

    with RunLock(tmp_path / ".ai-company", "run"):
        code, out, _ = _run(monkeypatch, capsys, "assistant", prompt, ws, "--json")

    assert code == 0
    assert _json(out)["status"] == "ok"
    assert _json(out)["result"] == "reply"


@pytest.mark.parametrize(
    "routes, ollama, expected_code, expected_text",
    [
        ([], _forbidden("ollama"), 3, "route"),
        (OLLAMA, Mock(side_effect=RuntimeError("boom")), 1, "boom"),
    ],
    ids=["no-routes", "model-failed"],
)
def test_task_plain_mode_sends_errors_to_stderr_and_keeps_stdout_empty(
    tmp_path, monkeypatch, capsys, no_git, routes, ollama, expected_code, expected_text
):
    _, prompt, ws = _setup(tmp_path, monkeypatch, no_git, routes, ollama=ollama)

    code, out, err = _run(monkeypatch, capsys, "assistant", prompt, ws)

    assert code == expected_code
    assert out == ""
    assert expected_text in err


def test_task_plain_mode_keeps_fallback_logs_off_stdout(
    tmp_path, monkeypatch, capsys, no_git
):
    _, prompt, ws = _setup(
        tmp_path,
        monkeypatch,
        no_git,
        CODEX_THEN_OLLAMA,
        codex=Mock(side_effect=RuntimeError("codex down")),
        ollama=Mock(return_value="reply"),
    )

    code, out, err = _run(monkeypatch, capsys, "assistant", prompt, ws)

    assert (code, out) == (0, "reply\n")
    assert "codex/auto failed" in err


def test_task_uses_router_ranking_and_omits_system_prompt(
    tmp_path, monkeypatch, capsys, no_git
):
    seen = []

    def fake_ollama(orch, prompt, system_prompt, role, model, *a, **k):
        seen.append((prompt, system_prompt, model))
        return "routed reply"

    _, prompt, ws = _setup(
        tmp_path,
        monkeypatch,
        no_git,
        OLLAMA,
        ollama=Mock(side_effect=fake_ollama),
        candidates=Mock(return_value=["gemma4:e2b", "gemma4:e4b"]),
    )
    router = Mock(return_value=["gemma4:e4b", "gemma4:e2b"])
    monkeypatch.setattr(
        "orchestrator.backends.model_router.route_ollama_model_with_router", router
    )

    code, out, _ = _run(monkeypatch, capsys, "assistant", prompt, ws, "--json")

    result = _json(out)
    assert code == 0
    assert result["backend"] == "ollama"
    assert result["model"] == "gemma4:e4b"
    assert result["result"] == "routed reply"
    assert seen == [("Say hi.", None, "gemma4:e4b")]
    assert router.called


def test_task_exits_1_when_local_resource_busy_happens_after_inference_attempt(
    tmp_path, monkeypatch, capsys, no_git
):
    def busy_after_attempt(orch, *a, **k):
        orch._ollama_chat_attempts = 1
        raise LocalResourceBusy("busy after attempt")

    _, prompt, ws = _setup(
        tmp_path,
        monkeypatch,
        no_git,
        OLLAMA,
        ollama=Mock(side_effect=busy_after_attempt),
    )

    code, out, _ = _run(monkeypatch, capsys, "assistant", prompt, ws, "--json")

    result = _json(out)
    assert code == 1
    assert result["status"] == "failed"
    assert "busy after attempt" in result["reason"]


def test_task_exits_3_when_all_configured_backends_are_unavailable(
    tmp_path, monkeypatch, capsys, no_git
):
    mocks, prompt, ws = _setup(tmp_path, monkeypatch, no_git, [["codex", "auto"]])
    monkeypatch.setattr(
        "orchestrator.backends.vendor_quota.backend_available", Mock(return_value=False)
    )

    code, out, _ = _run(monkeypatch, capsys, "assistant", prompt, ws, "--json")

    result = _json(out)
    assert code == 3
    assert result["status"] == "failed"
    assert result["reason"]
    mocks["call_codex"].assert_not_called()


def test_task_honors_qa_local_only_for_qa_roles(tmp_path, monkeypatch, capsys, no_git):
    mocks, prompt, ws = _setup(
        tmp_path,
        monkeypatch,
        no_git,
        [["codex", "auto"]],
        role="qa_senior",
        ollama=Mock(return_value="local qa reply"),
    )
    config_path = tmp_path / ".ai-company" / "config.json"
    config = json.loads(config_path.read_text(encoding="utf-8"))
    config["qa_local_only"] = True
    config_path.write_text(json.dumps(config), encoding="utf-8")

    code, out, _ = _run(monkeypatch, capsys, "qa_senior", prompt, ws, "--json")

    result = _json(out)
    assert code == 0
    assert result["backend"] == "ollama"
    assert result["result"] == "local qa reply"
    mocks["call_codex"].assert_not_called()


def test_task_reports_resolved_cloud_model_in_json(
    tmp_path, monkeypatch, capsys, no_git
):
    def fake_codex(orch, *a, **k):
        orch._resolved_cloud_model = "gpt-5.3-codex"
        return "cloud reply"

    _, prompt, ws = _setup(
        tmp_path,
        monkeypatch,
        no_git,
        [["codex", "auto"]],
        codex=Mock(side_effect=fake_codex),
    )

    code, out, _ = _run(monkeypatch, capsys, "assistant", prompt, ws, "--json")

    result = _json(out)
    assert code == 0
    assert result["backend"] == "codex"
    assert result["model"] == "gpt-5.3-codex"
    assert result["result"] == "cloud reply"


def test_task_json_mode_keeps_multiline_unicode_reply_on_one_line(
    tmp_path, monkeypatch, capsys, no_git
):
    reply = "第一行\n第二行\n完成"
    _, prompt, ws = _setup(
        tmp_path, monkeypatch, no_git, OLLAMA, ollama=Mock(return_value=reply)
    )

    code, out, _ = _run(monkeypatch, capsys, "assistant", prompt, ws, "--json")

    assert code == 0
    assert _json(out)["result"] == reply


def _no_ai_dir(tmp_path, prompt, ws):
    shutil.rmtree(tmp_path / ".ai-company")
    return "assistant", prompt, ws


def _corrupt_config(tmp_path, prompt, ws):
    (tmp_path / ".ai-company" / "config.json").write_text("{not json", encoding="utf-8")
    return "assistant", prompt, ws


def _non_object_config(tmp_path, prompt, ws):
    (tmp_path / ".ai-company" / "config.json").write_text("[]", encoding="utf-8")
    return "assistant", prompt, ws


def _non_utf8_prompt(tmp_path, prompt, ws):
    prompt.write_bytes(b"\xff\xfe")
    return "assistant", prompt, ws


def _missing_workspace(tmp_path, prompt, ws):
    return "assistant", prompt, tmp_path / "does-not-exist"


def _bare_developer_role(tmp_path, prompt, ws):
    return "developer", prompt, ws


def _middle_developer_role(tmp_path, prompt, ws):
    return "developer_middle", prompt, ws


@pytest.mark.parametrize(
    "arrange",
    [
        _no_ai_dir,
        _corrupt_config,
        _non_object_config,
        _non_utf8_prompt,
        _missing_workspace,
        _bare_developer_role,
        _middle_developer_role,
    ],
)
def test_task_additional_input_and_role_errors_exit_1(
    tmp_path, monkeypatch, capsys, no_git, arrange
):
    mocks, prompt, ws = _setup(tmp_path, monkeypatch, no_git, OLLAMA)
    role, prompt, ws = arrange(tmp_path, prompt, ws)

    code, out, _ = _run(monkeypatch, capsys, role, prompt, ws, "--json")

    result = _json(out)
    assert code == 1
    assert result["status"] == "failed"
    assert result["reason"]
    mocks["call_ollama"].assert_not_called()


def test_task_codex_prompt_goes_through_no_shared_project_file(
    tmp_path, monkeypatch, capsys, no_git
):
    # `task` holds no run lock, so a fixed prompt file under .ai-company would be
    # truncated under a running workflow's codex call (PR #224 review).
    from orchestrator.backends import backends

    _, prompt, ws = _setup(
        tmp_path,
        monkeypatch,
        no_git,
        [["codex", "gpt-test"]],
        codex=backends.call_codex,
    )
    before = _digests(tmp_path)
    seen = {}

    def fake_cli(cmd, **kwargs):
        seen["prompt"] = kwargs["stdin"].read()
        seen["files"] = _digests(tmp_path)
        return Mock(returncode=0, stdout="ok", stderr="")

    monkeypatch.setattr(BACKENDS + "run_model_cli", fake_cli)

    code, out, _ = _run(monkeypatch, capsys, "assistant", prompt, ws, "--json")

    assert code == 0, out
    assert "Say hi." in seen["prompt"]
    assert seen["files"] == before
    assert _digests(tmp_path) == before


def test_task_leaves_a_running_workflows_local_model_activity_alone(
    tmp_path, monkeypatch, capsys, no_git
):
    from orchestrator.backends import ollama_client

    seen = []

    def ollama(orch, *args, **kwargs):
        ollama_client._set_local_model_activity(
            orch, {"phase": "running", "model": "x"}
        )
        seen.append(_digests(tmp_path))
        ollama_client._set_local_model_activity(orch, None)
        return "reply"

    _, prompt, ws = _setup(
        tmp_path, monkeypatch, no_git, OLLAMA, ollama=Mock(side_effect=ollama)
    )
    activity = tmp_path / ".ai-company" / "local_model_activity.json"
    activity.write_text('{"phase": "running", "model": "workflow"}', encoding="utf-8")
    before = _digests(tmp_path)

    code, out, _ = _run(monkeypatch, capsys, "assistant", prompt, ws, "--json")

    assert code == 0, out
    assert seen == [before]
    assert _digests(tmp_path) == before
