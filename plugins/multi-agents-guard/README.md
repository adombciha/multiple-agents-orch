# multi-agents-guard

An agy plugin whose `PreToolUse` hook enforces the task policy the orchestrator
writes for each agy call. While `MULTI_AGENTS_POLICY` points to that policy, it
denies `run_command`, and file writes outside the policy's `writable_paths`, with
a reason the model can act on.

Install:

```sh
agy plugin install <repo>/plugins/multi-agents-guard
```

- Needs `python3` on `PATH`.
- Has no effect without `MULTI_AGENTS_POLICY`, so your own agy sessions are
  unchanged.
- agy fails open: if the hook cannot run, the tool call is not blocked.
