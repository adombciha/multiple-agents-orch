"""agy PreToolUse hook: enforce the per-call task policy named by POLICY_ENV.

agy lets the tool call through when a hook cannot run, so every failure to read
the policy or the hook input has to end in an explicit deny, not a crash.
"""

import json
import os
import sys
from pathlib import Path

POLICY_ENV = "MULTI_AGENTS_POLICY"
WRITE_TOOLS = frozenset(
    {"write_to_file", "replace_file_content", "multi_replace_file_content"}
)


def _deny(reason: str) -> dict:
    return {"decision": "deny", "reason": reason}


def _is_writable(target, policy: dict, payload: dict) -> bool:
    if not isinstance(target, str) or not target:
        return False
    try:
        base = Path(policy.get("workspace") or payload.get("cwd") or ".")
        resolved = (base / target).resolve()
        return any(
            resolved == (base / path).resolve()
            for path in policy.get("writable_paths") or []
        )
    except (OSError, ValueError, TypeError, RuntimeError):
        return False


def decide(payload: dict, environ) -> dict:
    policy_path = environ.get(POLICY_ENV)
    if not policy_path:
        return {"decision": "allow"}
    try:
        policy = json.loads(Path(policy_path).read_text(encoding="utf-8"))
        if not isinstance(policy, dict):
            raise ValueError("not a JSON object")
    except (OSError, ValueError) as error:
        return _deny(
            f"multi-agents guard: the task policy {policy_path} could not be read "
            f"({error}); commands and file writes are blocked for this call. Answer "
            "from the context in the request in the required format."
        )
    tool = payload.get("toolCall")
    tool = tool if isinstance(tool, dict) else {}
    name = tool.get("name")
    args = tool.get("args")
    args = args if isinstance(args, dict) else {}
    role = policy.get("role") or "current"
    if name == "run_command" and not policy.get("allow_commands"):
        return _deny(
            f"multi-agents: the {role} role may not run commands in this call. The "
            "diff, test results and project context it needs are already in the "
            "request; answer directly from them in the required format."
        )
    if name in WRITE_TOOLS:
        target = args.get("TargetFile")
        if not _is_writable(target, policy, payload):
            return _deny(
                f"multi-agents: the {role} role may not write {target!r} in this "
                "call; return file contents in the required response format instead."
            )
    return {"decision": "allow"}


def main(stdin=sys.stdin, stdout=sys.stdout, environ=os.environ) -> int:
    try:
        payload = json.loads(stdin.read())
    except ValueError:
        payload = None
    if isinstance(payload, dict):
        result = decide(payload, environ)
    elif environ.get(POLICY_ENV):
        result = _deny("multi-agents guard: hook input was not a JSON object")
    else:
        result = {"decision": "allow"}
    print(json.dumps(result), file=stdout)
    return 0


if __name__ == "__main__":
    sys.exit(main())
