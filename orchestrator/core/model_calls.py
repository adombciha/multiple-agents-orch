"""Model calls (issue #84): one seam that sends a routed request to its backend adapter."""

from collections.abc import Callable
from typing import Any


# Each adapter looks the method up on the instance at call time, so tests that
# patch app.call_codex / app.call_agy / app.call_agent_ollama_fallback still apply.
def _ollama(
    app: Any,
    *,
    role: str,
    model: str,
    prompt: str,
    system_prompt: str | None,
    image_paths: list[str] | None,
    response_schema: dict | None,
) -> str:
    return app.call_agent_ollama_fallback(
        role,
        prompt,
        system_prompt,
        model=model,
        **({"image_paths": image_paths} if image_paths else {}),
        **({"response_schema": response_schema} if response_schema is not None else {}),
    )


def _codex(
    app: Any,
    *,
    role: str,
    model: str,
    prompt: str,
    system_prompt: str | None,
    image_paths: list[str] | None,
    response_schema: dict | None,
) -> str:
    return app.call_codex(prompt, system_prompt, role=role, model=model)


def _agy(
    app: Any,
    *,
    role: str,
    model: str,
    prompt: str,
    system_prompt: str | None,
    image_paths: list[str] | None,
    response_schema: dict | None,
) -> str:
    return app.call_agy(
        prompt,
        system_prompt,
        role=role,
        model=model,
        **({"response_schema": response_schema} if response_schema is not None else {}),
    )


ADAPTERS: dict[str, Callable[..., str]] = {
    "ollama": _ollama,
    "codex": _codex,
    "agy": _agy,
}


def dispatch(
    app: Any,
    backend: str,
    *,
    role: str,
    model: str,
    prompt: str,
    system_prompt: str | None = None,
    image_paths: list[str] | None = None,
    response_schema: dict | None = None,
) -> str:
    adapter = ADAPTERS.get(backend)
    if adapter is None:
        raise ValueError(f"Unsupported backend in route: {backend}")
    return adapter(
        app,
        role=role,
        model=model,
        prompt=prompt,
        system_prompt=system_prompt,
        image_paths=image_paths,
        response_schema=response_schema,
    )
