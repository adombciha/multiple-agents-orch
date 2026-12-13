"""The repo-shipped agy PreToolUse hook enforces the per-call task policy."""

import importlib.util
import io
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent
PLUGIN = ROOT / "plugins" / "multi-agents-guard"
GUARD = PLUGIN / "guard.py"


@pytest.fixture(scope="module")
def guard():
    spec = importlib.util.spec_from_file_location("agy_guard", GUARD)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def payload(ws, name="run_command", args=None):
    if args is None:
        args = {"CommandLine": ".venv/bin/python -B -m unittest discover -s tests -v"}
    return {
        "toolCall": {"id": "toolu_01", "name": name, "args": args},
        "stepIdx": 19,
        "hookEventName": "PreToolUse",
        "cwd": str(ws),
        "conversationId": "c1",
        "workspacePaths": [str(ws)],
    }


def policy_env(tmp_path, **fields):
    path = tmp_path / "policy.json"
    path.write_text(
        json.dumps(
            {
                "role": "reviewer",
                "allow_commands": False,
                "workspace": str(tmp_path / "ws"),
                "writable_paths": [],
                **fields,
            }
        ),
        encoding="utf-8",
    )
    return {"MULTI_AGENTS_POLICY": str(path)}


def test_guard_allows_commands_and_writes_without_policy_env(guard, tmp_path):
    write = payload(
        tmp_path, "write_to_file", {"TargetFile": str(tmp_path / "other.py")}
    )
    assert guard.decide(payload(tmp_path), {}) == {"decision": "allow"}
    assert guard.decide(write, {}) == {"decision": "allow"}


def test_guard_denies_run_command_under_policy_with_actionable_reason(guard, tmp_path):
    result = guard.decide(payload(tmp_path / "ws"), policy_env(tmp_path))
    assert set(result) == {"decision", "reason"}
    assert result["decision"] == "deny"
    assert "reviewer" in result["reason"]
    assert "request" in result["reason"]


def test_guard_denies_write_outside_writable_paths(guard, tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    env = policy_env(tmp_path, writable_paths=["app.py"])

    def decision(args):
        return guard.decide(payload(ws, "write_to_file", args), env)["decision"]

    assert decision({"TargetFile": str(ws / "other.py")}) == "deny"
    assert decision({"TargetFile": str(ws / "sub/../../app.py")}) == "deny"
    assert decision({"TargetFile": str(ws / "app.py")}) == "allow"
    assert decision({}) == "deny"


@pytest.mark.parametrize("content", [None, "{not json", "[]"])
def test_guard_denies_when_policy_missing_or_corrupt(guard, tmp_path, content):
    path = tmp_path / "policy.json"
    if content is not None:
        path.write_text(content, encoding="utf-8")
    result = guard.decide(payload(tmp_path), {"MULTI_AGENTS_POLICY": str(path)})
    assert result["decision"] == "deny"
    assert str(path) in result["reason"]


def test_guard_allows_other_tools_under_policy(guard, tmp_path):
    view = payload(tmp_path, "view_file", {"AbsolutePath": str(tmp_path / "a.py")})
    assert guard.decide(view, policy_env(tmp_path)) == {"decision": "allow"}


def test_guard_script_prints_one_json_object_and_exits_zero(tmp_path):
    bare = {k: v for k, v in os.environ.items() if k != "MULTI_AGENTS_POLICY"}
    under_policy = {**bare, **policy_env(tmp_path)}

    def run(stdin, env):
        done = subprocess.run(
            [sys.executable, str(GUARD)],
            input=stdin,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert done.returncode == 0, done.stderr
        return json.loads(done.stdout)

    command = json.dumps(payload(tmp_path))
    assert run(command, under_policy)["decision"] == "deny"
    assert run("{not json", under_policy)["decision"] == "deny"
    assert run("[]", under_policy)["decision"] == "deny"
    assert run(command, bare) == {"decision": "allow"}
    assert run("{not json", bare) == {"decision": "allow"}


def test_plugin_hooks_json_routes_command_and_write_tools_to_guard():
    manifest = json.loads((PLUGIN / "plugin.json").read_text(encoding="utf-8"))
    assert manifest["name"] == "multi-agents-guard"
    hooks = json.loads((PLUGIN / "hooks.json").read_text(encoding="utf-8"))
    (entry,) = hooks["multi-agents-guard"]["PreToolUse"]
    for name in (
        "run_command",
        "write_to_file",
        "replace_file_content",
        "multi_replace_file_content",
    ):
        assert re.fullmatch(entry["matcher"], name)
    assert not re.fullmatch(entry["matcher"], "view_file")
    assert "./guard.py" in entry["hooks"][0]["command"]
    assert GUARD.is_file()


def test_guard_allows_when_policy_env_is_empty_string(guard, tmp_path):
    empty_env = {"MULTI_AGENTS_POLICY": ""}
    write = payload(
        tmp_path, "write_to_file", {"TargetFile": str(tmp_path / "other.py")}
    )
    assert guard.decide(payload(tmp_path), empty_env) == {"decision": "allow"}
    assert guard.decide(write, empty_env) == {"decision": "allow"}

    stdout = io.StringIO()
    exit_code = guard.main(
        stdin=io.StringIO("{not json"), stdout=stdout, environ=empty_env
    )
    assert exit_code == 0
    assert json.loads(stdout.getvalue()) == {"decision": "allow"}


def test_guard_allows_run_command_when_policy_permits_commands(guard, tmp_path):
    env = policy_env(tmp_path, allow_commands=True)
    assert guard.decide(payload(tmp_path / "ws"), env) == {"decision": "allow"}


@pytest.mark.parametrize(
    "tool_name", ["replace_file_content", "multi_replace_file_content"]
)
def test_guard_enforces_writable_paths_for_all_write_tools(guard, tmp_path, tool_name):
    ws = tmp_path / "ws"
    ws.mkdir()
    env = policy_env(tmp_path, role="qa", writable_paths=["allowed.py"])

    denied = guard.decide(
        payload(ws, tool_name, {"TargetFile": str(ws / "blocked.py")}), env
    )
    assert set(denied) == {"decision", "reason"}
    assert denied["decision"] == "deny"
    assert "qa" in denied["reason"]
    assert repr(str(ws / "blocked.py")) in denied["reason"]

    allowed = guard.decide(
        payload(ws, tool_name, {"TargetFile": str(ws / "allowed.py")}), env
    )
    assert allowed == {"decision": "allow"}


def test_guard_resolves_relative_paths_symlinks_and_cwd_fallback(guard, tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "app.py").write_text("x = 1\n", encoding="utf-8")
    outside = tmp_path / "outside.py"
    outside.write_text("secret = 1\n", encoding="utf-8")
    (ws / "link_outside.py").symlink_to(outside)
    (ws / "link_to_app.py").symlink_to(ws / "app.py")

    env = policy_env(tmp_path, writable_paths=["app.py"])

    def decision(target, custom_env=env, cwd=ws):
        return guard.decide(
            payload(cwd, "write_to_file", {"TargetFile": target}), custom_env
        )["decision"]

    assert decision("app.py") == "allow"
    assert decision("sub/../app.py") == "allow"
    assert decision("../outside.py") == "deny"
    assert decision(str(ws / "link_outside.py")) == "deny"
    assert decision(str(ws / "link_to_app.py")) == "allow"

    # When policy omits workspace, relative paths resolve against payload["cwd"].
    no_ws_env = policy_env(tmp_path, workspace="", writable_paths=["app.py"])
    assert decision("app.py", custom_env=no_ws_env) == "allow"
    assert decision("other.py", custom_env=no_ws_env) == "deny"


@pytest.mark.parametrize("role_value", [None, ""])
def test_guard_uses_default_role_when_policy_omits_role(guard, tmp_path, role_value):
    env = policy_env(tmp_path, role=role_value)
    cmd_result = guard.decide(payload(tmp_path / "ws"), env)
    assert cmd_result["decision"] == "deny"
    assert "current" in cmd_result["reason"]

    write_result = guard.decide(
        payload(tmp_path / "ws", "write_to_file", {"TargetFile": "a.py"}), env
    )
    assert write_result["decision"] == "deny"
    assert "current" in write_result["reason"]


def test_guard_handles_malformed_payload_and_unreadable_policy_without_crashing(
    guard, tmp_path
):
    env = policy_env(tmp_path)
    for bad_tool_call in (None, "run_command", []):
        assert guard.decide({"toolCall": bad_tool_call}, env) == {"decision": "allow"}

    # Non-dict args or invalid TargetFile on a write tool must fail closed.
    assert (
        guard.decide({"toolCall": {"name": "write_to_file", "args": None}}, env)[
            "decision"
        ]
        == "deny"
    )
    for bad_target in ("", 123, ["app.py"]):
        assert (
            guard.decide(
                payload(tmp_path, "write_to_file", {"TargetFile": bad_target}), env
            )["decision"]
            == "deny"
        )

    # Policy path pointing to a directory or invalid UTF-8 bytes must fail closed.
    dir_result = guard.decide(payload(tmp_path), {"MULTI_AGENTS_POLICY": str(tmp_path)})
    assert dir_result["decision"] == "deny"
    assert str(tmp_path) in dir_result["reason"]

    bad_utf8 = tmp_path / "bad-utf8.json"
    bad_utf8.write_bytes(b"\xff\xfe")
    utf8_result = guard.decide(
        payload(tmp_path), {"MULTI_AGENTS_POLICY": str(bad_utf8)}
    )
    assert utf8_result["decision"] == "deny"
    assert str(bad_utf8) in utf8_result["reason"]
