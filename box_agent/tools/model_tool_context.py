"""Turn-scoped model capabilities available to model-invoked tools."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextvars import ContextVar, Token
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, TypeVar

if TYPE_CHECKING:
    from .plugin_progress import TurnActivity


@dataclass(frozen=True, slots=True)
class ModelToolContext:
    model: str
    max_output_tokens: int
    session_id: str = ""
    turn_id: str = ""
    activity: TurnActivity | None = field(default=None, repr=False, compare=False)


_CURRENT_MODEL_TOOL_CONTEXT: ContextVar[ModelToolContext | None] = ContextVar(
    "box_agent_model_tool_context",
    default=None,
)
_CURRENT_TOOL_LLM: ContextVar[object | None] = ContextVar("box_agent_tool_llm", default=None)

_EventT = TypeVar("_EventT")


def current_model_tool_context() -> ModelToolContext | None:
    return _CURRENT_MODEL_TOOL_CONTEXT.get()


def current_tool_llm() -> object | None:
    """Return the model driving this loop, including a delegated or overridden model."""
    return _CURRENT_TOOL_LLM.get()


def set_model_tool_context(
    *,
    model: object,
    max_output_tokens: object,
    session_id: str = "",
    turn_id: str = "",
    activity: TurnActivity | None = None,
) -> Token[ModelToolContext | None]:
    normalized_model = model.strip() if isinstance(model, str) else ""
    normalized_max_tokens = (
        max_output_tokens
        if isinstance(max_output_tokens, int)
        and not isinstance(max_output_tokens, bool)
        and max_output_tokens > 0
        else 0
    )
    context = (
        ModelToolContext(
            model=normalized_model,
            max_output_tokens=normalized_max_tokens,
            session_id=session_id.strip(),
            turn_id=turn_id.strip(),
            activity=activity,
        )
        if normalized_model and normalized_max_tokens
        else None
    )
    return _CURRENT_MODEL_TOOL_CONTEXT.set(context)


def reset_model_tool_context(token: Token[ModelToolContext | None]) -> None:
    _CURRENT_MODEL_TOOL_CONTEXT.reset(token)


class _ScopedModelToolIterator(AsyncIterator[_EventT]):
    def __init__(
        self,
        events: AsyncIterator[_EventT],
        *,
        model: object,
        max_output_tokens: object,
        session_id: str = "",
        llm: object | None = None,
        turn_id: str = "",
        activity: TurnActivity | None = None,
    ) -> None:
        self._events = events.__aiter__()
        self._model = model
        self._max_output_tokens = max_output_tokens
        self._session_id = session_id
        self._llm = llm
        self._turn_id = turn_id
        self._activity = activity

    def __aiter__(self) -> "_ScopedModelToolIterator[_EventT]":
        return self

    async def __anext__(self) -> _EventT:
        llm_token = _CURRENT_TOOL_LLM.set(self._llm)
        token = set_model_tool_context(
            model=self._model,
            max_output_tokens=self._max_output_tokens,
            session_id=self._session_id,
            turn_id=self._turn_id,
            activity=self._activity,
        )
        try:
            event = await self._events.__anext__()
            if self._activity and self._activity.subscribed:
                await self._activity.observe(event)
            return event
        except BaseException:
            await self._close_jobs()
            raise
        finally:
            reset_model_tool_context(token)
            _CURRENT_TOOL_LLM.reset(llm_token)

    async def _close_jobs(self) -> None:
        if self._activity and self._activity.jobs:
            await self._activity.jobs.close()

    async def aclose(self) -> None:
        await self._close_jobs()
        close = getattr(self._events, "aclose", None)
        if callable(close):
            await close()


def scoped_model_tool_context(
    events: AsyncIterator[_EventT],
    *,
    model: object,
    max_output_tokens: object,
    session_id: str = "",
    llm: object | None = None,
    turn_id: str = "",
    activity: TurnActivity | None = None,
) -> AsyncIterator[_EventT]:
    return _ScopedModelToolIterator(
        events,
        model=model,
        max_output_tokens=max_output_tokens,
        session_id=session_id,
        llm=llm,
        turn_id=turn_id,
        activity=activity,
    )


__all__ = [
    "ModelToolContext",
    "current_model_tool_context",
    "current_tool_llm",
    "reset_model_tool_context",
    "scoped_model_tool_context",
    "set_model_tool_context",
]
