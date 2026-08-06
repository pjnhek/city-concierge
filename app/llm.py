"""The whole provider layer. Deliberately about fifty lines.

v1 had `llm_factory.py`, an `adapters/` package and a `gemini_compat` shim,
and they existed to fight a problem this architecture does not have: a tool
loop that had to replay prior reasoning back to the model on every turn, which
every provider represents differently. v2 makes two independent structured
calls, so "messages in, parsed pydantic out" is the entire interface a
provider has to satisfy.

Provider `openai` is the only one implemented. Adding a second is a branch in
`get_client`, not a framework. Building the framework first is how v1 got
`adapters/`.
"""

from __future__ import annotations

from dataclasses import dataclass

from openai import AsyncOpenAI

from app.config import get_model_config, get_settings

SUPPORTED_PROVIDERS: frozenset[str] = frozenset({"openai"})


@dataclass(frozen=True)
class LLM:
    """A configured client plus the settings one stage should call it with."""

    client: AsyncOpenAI
    model: str
    temperature: float


def get_llm(stage: str) -> LLM:
    """Build the client for a pipeline stage: 'parse' or 'compose'.

    Not cached. An `AsyncOpenAI` client is bound to the event loop's httpx
    transport, and caching one across loops is a class of bug that only shows
    up under a reloader or in tests. Constructing it is cheap; the connection
    pool underneath is what costs, and httpx manages that per client.
    """
    resolved = get_model_config().for_stage(stage)
    if resolved.provider not in SUPPORTED_PROVIDERS:
        raise ValueError(
            f"Unsupported LLM provider {resolved.provider!r} for stage {stage!r}. "
            f"v2 implements {sorted(SUPPORTED_PROVIDERS)}; set LLM_PROVIDER accordingly."
        )
    api_key = get_settings().openai_api_key
    if not api_key:
        raise RuntimeError(f"Missing OPENAI_API_KEY; the {stage} stage cannot run without it.")
    return LLM(
        client=AsyncOpenAI(api_key=api_key),
        model=resolved.model,
        temperature=resolved.temperature,
    )
