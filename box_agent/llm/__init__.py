"""LLM clients package supporting both Anthropic and OpenAI protocols."""

from .base import LLMClientBase
from .lightweight import (
    LightweightInvalidArgs,
    LightweightPromptError,
    LightweightResult,
    LightweightTimeout,
    run_lightweight_prompt,
)
from .llm_wrapper import LLMClient, SessionBoundLLM

__all__ = [
    "LLMClientBase",
    "AnthropicClient",
    "OpenAIClient",
    "LLMClient",
    "SessionBoundLLM",
    "run_lightweight_prompt",
    "LightweightResult",
    "LightweightPromptError",
    "LightweightTimeout",
    "LightweightInvalidArgs",
]


def __getattr__(name: str):
    # Each provider SDK takes hundreds of milliseconds to import; a process
    # only pays for the provider it actually constructs.
    if name == "AnthropicClient":
        from .anthropic_client import AnthropicClient

        return AnthropicClient
    if name == "OpenAIClient":
        from .openai_client import OpenAIClient

        return OpenAIClient
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
