# Project Context

- **Project**: multi-agents — a Python multi-agent LLM orchestrator. It coordinates PM, Architect, Developer, QA, Reviewer and other roles through a state machine (`.ai-company/state.json`), with a CLI (`orchestrator.py`) and a local web GUI.
- **Tech stack**: Python 3.12/3.13, pytest, litellm, requests. Backends: Ollama, codex, agy, and cloud models through litellm. Formatting is done by pyink and prettier via `.githooks/pre-commit`. CI runs on GitHub Actions.
- **Current phase**: active dogfooding. Real downstream projects run through the orchestrator, and each gap found gets fixed in the orchestrator itself, never hand-fixed in the stuck instance.
- **Key constraints**: single maintainer. Offline tests only (no paid model calls in CI). Delivery is gated by human review. The GUI binds to 127.0.0.1 with Host/Origin and CSRF checks.
- **Done looks like**: the orchestrator runs unattended reliably, and every failure is visible in state or logs, never swallowed silently.
