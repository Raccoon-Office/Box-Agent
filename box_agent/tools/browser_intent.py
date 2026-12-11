"""User-browser target binding shared by ACP, CLI and Browser REPL."""

from __future__ import annotations

import asyncio
import copy
import json
import re
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, Callable, Sequence

from box_agent.schema import Message
from .base import ToolResult

_active_browser_policy: ContextVar[BrowserToolIntentPolicy | None] = ContextVar(
    "browser_intent_policy", default=None,
)


@contextmanager
def bind_browser_intent(policy: BrowserToolIntentPolicy):
    token = _active_browser_policy.set(policy)
    try:
        yield
    finally:
        _active_browser_policy.reset(token)


def current_browser_intent() -> BrowserToolIntentPolicy | None:
    return _active_browser_policy.get()


def browser_history_reader(session_log):
    """Read newest tool receipts first, retaining compatibility with older stores."""
    iterator = getattr(session_log, "iter_history_messages", None)
    if callable(iterator):
        return lambda: iterator(reverse=True, roles={"tool"})
    reader = getattr(session_log, "history_messages", None)
    return (lambda: reversed(reader())) if callable(reader) else None


def scoped_browser_intent(events, *, messages, current_turn_text=None, session_log=None, tools=()):
    """Compose target scope for every public run, including Agent without plugins."""
    policy = BrowserToolIntentPolicy.for_turn(
        current_turn_text=current_turn_text, messages=messages,
        history_reader=browser_history_reader(session_log),
    )
    for tool in tools:
        invalidate = getattr(tool, "user_browser_target_invalidator", None)
        if callable(invalidate):
            policy.add_target_invalidator(invalidate)
    return _BrowserIntentEvents(events, policy)


class _BrowserIntentEvents:
    """Bind per pull so anext and aclose can safely run in different tasks."""

    def __init__(self, events, policy):
        self.events = events.__aiter__()
        self.policy = policy

    def __aiter__(self):
        return self

    async def __anext__(self):
        with bind_browser_intent(self.policy):
            return await self.events.__anext__()

    async def aclose(self):
        if close := getattr(self.events, "aclose", None):
            with bind_browser_intent(self.policy):
                await close()


def user_tab_receipt(result: ToolResult, operation: str, expected: str | None) -> str | None:
    """Accept only connector-owned identity, never page text or JS output."""
    binding = result._user_browser_tab
    if binding is None:
        try:
            payload = json.loads(result.content)
        except (TypeError, ValueError):
            payload = None
        if isinstance(payload, dict) and payload.get("ok") is True and payload.get("source") == "browser_connector":
            data = payload.get("data")
            if isinstance(data, dict):
                metadata_read = operation in {
                    "user_browser_read_current_page", "user_browser_open_tab_and_read",
                    "user_browser_read_page", "user_browser_read_article", "user_browser_extract_structured_data",
                } or (operation == "user_browser_session_call" and payload.get("action") != "read_section")
                container = data.get("metadata") if metadata_read else data
                if isinstance(container, dict) and "tabBinding" in container:
                    candidate = container.pop("tabBinding")
                    if isinstance(candidate, str) and re.fullmatch(r"[0-9a-f-]{36}:(?:0|[1-9][0-9]{0,11})", candidate):
                        binding = candidate
                    result.content = json.dumps(payload, ensure_ascii=False)
    if expected and binding != expected:
        raise ValueError("BROWSER_TARGET_MISMATCH: connector did not confirm the bound tab")
    result._user_browser_tab = binding
    return binding

_CURRENT_PAGE_ONLY_TOOLS = frozenset(
    {
        "user_browser_read_current_page",
        "user_browser_snapshot",
        "user_browser_click",
        "user_browser_fill",
        "user_browser_submit",
    }
)
_BROWSER_CONTEXT_TOOLS = frozenset(
    {
        "user_browser_open_tab_and_read",
        "user_browser_read_page",
        "user_browser_read_article",
        "user_browser_read_current_page",
        "user_browser_read_section",
        "user_browser_extract_structured_data",
        "user_browser_snapshot",
        "user_browser_click",
        "user_browser_fill",
        "user_browser_submit",
        "user_browser_session_start",
        "user_browser_session_call",
        "user_browser_session_end",
    }
)
_OPTIONAL_URL_CURRENT_PAGE_TOOLS = frozenset(
    {
        "user_browser_read_page",
        "user_browser_read_article",
    }
)
_FORM_INTERACTION_RE = re.compile(
    r"(?:填表|填写|填好|填完|录入|表单|字段|\bfill(?:ing)?\b|\bform\b|\binput\b)",
    re.IGNORECASE,
)
_HUMAN_REVIEW_RE = re.compile(
    r"(?:"
    r"(?:让我|给我|由我|我来|用户|人工|手动|最后人|最后用户).{0,16}"
    r"(?:看|查看|检查|确认|审核|点击|提交|接管)"
    r"|(?:填好|填完|填写完成).{0,16}(?:让我|给我|由我|我来|用户|人工|手动|看着|查看|确认|提交)"
    r"|(?:看着|显示浏览器|打开浏览器给我看|不要关闭浏览器)"
    r"|\b(?:let\s+me|i(?:'|’)ll|user|human|manually)\b.{0,40}"
    r"\b(?:review|inspect|verify|confirm|click|submit|take\s+over)\b"
    r"|\bhand(?:\s|-)?off\b"
    r")",
    re.IGNORECASE,
)
_CLICK_REQUEST_RE = re.compile(
    r"(?:^|然后|接着|再|并|后|\b(?:and|then)\s+)\s*"
    r"(?:(?:请(?:帮我)?|帮我)\s*)?(?:"
    r"(?:在[^\n，。！？；]{0,24}?(?:页面|网页|浏览器|看板)[里中上]?\s*)?"
    r"(?:点击|单击|双击)(?!率|数|量|事件|工具|说明|日志)"
    r"|(?:please\s+)?(?:click|double[- ]click)\s+(?:on\s+)?"
    r"(?:the\b|this\b|that\b|[\"'`]|(?-i:[A-Z])))",
    re.IGNORECASE,
)
_CLICK_WITHHELD_RE = re.compile(
    r"(?:不要|别|无需|不用|不需要|请勿|禁止|避免|由我|我来|我会|等我|手动|下(?:一)?轮|下次)"
    r".{0,20}(?:点击|单击|双击)"
    r"|\b(?:do\s+not|don['’]t|never|avoid|without|let\s+me|i['’]ll|i\s+will|next\s+turn)"
    r".{0,32}\b(?:click|clicking|double[- ]click)\b",
    re.IGNORECASE,
)
_HUMAN_FINAL_ACTION_REQUIRED_ERROR = (
    "HUMAN_FINAL_ACTION_REQUIRED: the user asked to review, take over, or "
    "perform the final click themselves. Fill the visible real-browser form, "
    "stop before submission, and ask the user to review it."
)


def _has_url(arguments: dict[str, Any]) -> bool:
    url = arguments.get("url")
    return isinstance(url, str) and bool(url.strip())


def has_human_browser_handoff_intent(user_text: str | None) -> bool:
    """Return whether a visible browser must remain available for human review."""
    if not user_text or not user_text.strip():
        return False
    text = user_text.strip()
    return _HUMAN_REVIEW_RE.search(text) is not None and (
        _FORM_INTERACTION_RE.search(text) is not None
        or re.search(
            r"(?:浏览器|页面|网页|标签页|\bbrowser\b|\bpage\b)",
            text,
            re.IGNORECASE,
        )
        is not None
        or re.search(
            r"(?:最后人|最后用户|用户|人工|手动|我来).{0,16}(?:点击|提交|接管)",
            text,
            re.IGNORECASE,
        )
        is not None
    )


def _legacy_repl_user_page(data: dict[str, Any]) -> bool:
    """Old REPL cells persisted operations even when the connector had no identity."""
    result = data.get("result")
    raw_output = result.get("rawOutput") if isinstance(result, dict) else None
    operations = raw_output.get("operations") if isinstance(raw_output, dict) else None
    return isinstance(operations, list) and any(
        isinstance(operation, dict) and operation.get("success") is True
        and isinstance(operation.get("tool"), str) and operation["tool"] in _PAGE_RESULT_TOOLS
        for operation in operations
    )


def _latest_user_browser_context(messages: Sequence[Message]) -> tuple[str | None, bool]:
    """Recover only runtime-owned bindings, independently of the user's wording."""
    for message in reversed(messages):
        if message.role != "tool":
            continue
        # Empty marks a completed operation whose connector supplied no identity.
        # It must not resurrect an older page after a URL open or explicit rebind.
        if message.user_browser_tab is not None:
            return message.user_browser_tab or None, True
        if message.name not in _PAGE_RESULT_TOOLS | {"user_browser_session_call"}:
            continue
        content = message.content if isinstance(message.content, str) else str(message.content)
        if content.lstrip().startswith("Error:"):
            continue
        try:
            payload = json.loads(content)
        except (TypeError, ValueError):
            payload = None
        if isinstance(payload, dict) and payload.get("ok") is False:
            continue
        if message.name == "user_browser_session_call" and (
            not isinstance(payload, dict) or payload.get("action") not in _PAGE_RESULT_ACTIONS
        ):
            continue
        # Legacy history can prove that a page was used, not which tab it was.
        return None, True
    return None, False


def _latest_user_text(messages: Sequence[Message]) -> str:
    for message in reversed(messages):
        if not message.is_user_request:
            continue
        if isinstance(message.content, str):
            return message.content
        return "\n".join(
            str(block.get("text", ""))
            for block in message.content
            if isinstance(block, dict)
        )
    return ""


_PAGE_OBSERVATION_TOOLS = frozenset({
    "user_browser_read_current_page", "user_browser_snapshot",
    "user_browser_read_page", "user_browser_read_article",
})
_PAGE_RESULT_TOOLS = _PAGE_OBSERVATION_TOOLS | frozenset({
    "user_browser_open_tab_and_read", "user_browser_extract_structured_data",
    "user_browser_click", "user_browser_fill", "user_browser_submit",
})
_CURRENT_READ_ACTIONS = frozenset({"read_page", "read_article", "read_current_page"})
_PAGE_RESULT_ACTIONS = _CURRENT_READ_ACTIONS | {"open_url", "extract_structured_data"}


def browser_target_parameters(tool_name: str, parameters: dict[str, Any]) -> dict[str, Any]:
    """Expose an Agent-local target selector; never extend the Gateway wire schema."""
    if tool_name not in _PAGE_OBSERVATION_TOOLS | {"user_browser_session_call"}:
        return parameters
    public = copy.deepcopy(parameters)
    public.setdefault("properties", {})["page_target"] = {
        "type": "string", "enum": ["bound", "current"], "default": "bound",
        "description": (
            "For a current-page read or snapshot, bound (default) keeps this session's "
            "last observed user-browser tab; on first use it observes the active tab. "
            "Use current only when the user explicitly selects the currently active tab "
            "as a new target, including after a tab change. It takes a fresh observation, "
            "does not grant permission, and must not be used to bypass a failed binding "
            "or silently retarget a follow-up. Do not combine current with a URL."
        ),
    }
    return public


def _current_page_call(tool_name: str, arguments: dict[str, Any]) -> bool:
    if tool_name in _CURRENT_PAGE_ONLY_TOOLS:
        return True
    if tool_name in _OPTIONAL_URL_CURRENT_PAGE_TOOLS:
        return not _has_url(arguments)
    return (tool_name == "user_browser_session_call"
            and arguments.get("action") in _CURRENT_READ_ACTIONS
            and not _has_url(arguments.get("args") or {}))


@dataclass(slots=True)
class BrowserToolIntentPolicy:
    """Bind model-selected operations to session-owned pages, not phrase matches."""

    # Retained for callers of the former policy API; wording no longer gates tools.
    allow_current_page: bool
    human_handoff: bool
    managed_browser_click_requested: bool = False
    # Legacy field name: now means a page was observed, regardless of wording.
    implicit_continuation: bool = False
    continued_tab: str | None = None
    history_reader: Callable | None = field(default=None, repr=False)
    _history_restored: bool = field(default=False, init=False, repr=False)
    _history_lock: asyncio.Lock = field(default_factory=asyncio.Lock, init=False, repr=False)
    _target_invalidators: set[Callable[[], None]] = field(default_factory=set, init=False, repr=False)

    def add_target_invalidator(self, invalidate: Callable[[], None]) -> None:
        self._target_invalidators.add(invalidate)

    def _read_history_context(self) -> tuple[str | None, bool]:
        for _, message, data in self.history_reader():
            if (message.role == "tool" and message.name == "browser_repl_js"
                    and message.user_browser_tab is None and _legacy_repl_user_page(data)):
                return None, True
            binding, observed = _latest_user_browser_context((message,))
            if observed:
                return binding, observed
        return None, False

    async def restore_context(self) -> None:
        """Restore on first user-browser use, not on the ordinary chat path."""
        if self.history_reader is None or self._history_restored:
            return
        async with self._history_lock:
            if self._history_restored:
                return
            try:
                # Consume the lazy history in the worker, not on the shared event loop.
                binding, observed = await asyncio.to_thread(self._read_history_context)
            except (OSError, ValueError):
                # An unavailable source cannot turn a prior page into first use.
                # Only bound operations degrade; explicit new observations remain usable.
                binding, observed = None, True
            self.continued_tab, self.implicit_continuation = binding, observed
            self._history_restored = True

    def prepare_call(self, tool_name: str, arguments: dict[str, Any], parameters: dict) -> tuple[dict, str | None]:
        """Default to the bound page; a new active target requires an observation."""
        if issue := self.tool_call_error(tool_name, arguments):
            raise ValueError(issue)
        if not tool_name.startswith("user_browser_"):
            return arguments, None
        selection = arguments.get("page_target", "bound")
        if not isinstance(selection, str) or selection not in {"bound", "current"}:
            raise ValueError("INVALID_BROWSER_TARGET: page_target must be bound or current")
        cleaned = {key: value for key, value in arguments.items() if key != "page_target"}
        nested = tool_name == "user_browser_session_call"
        target = cleaned.get("args") if nested else cleaned
        if nested and target is None:
            target = {}
        if not isinstance(target, dict):
            raise ValueError("INVALID_BROWSER_TARGET: browser args must be an object")
        current = _current_page_call(tool_name, cleaned)
        if selection == "current":
            observation = (tool_name in _PAGE_OBSERVATION_TOOLS or
                           (nested and cleaned.get("action") in _CURRENT_READ_ACTIONS))
            if not current or not observation:
                raise ValueError("INVALID_BROWSER_TARGET: current selects only a fresh current-page read or snapshot")
            target = {key: value for key, value in target.items() if key != "expected_tab"}
            return ({**cleaned, "args": target} if nested else target), None
        if not current or not self.implicit_continuation:
            return cleaned, None
        properties = parameters.get("properties", {})
        if nested:
            properties = properties.get("args", {}).get("properties", {})
        if not self.continued_tab or "expected_tab" not in properties:
            raise ValueError(
                "BROWSER_TARGET_UNAVAILABLE: the previous user-browser page has no usable binding. "
                "Do not silently inspect another active tab. If the user selects the active page "
                "as a new target, use a read or snapshot with page_target=current."
            )
        guarded = {**target, "expected_tab": self.continued_tab}
        return ({**cleaned, "args": guarded} if nested else guarded), self.continued_tab

    def record_result(self, result: ToolResult, tool_name: str, arguments: dict, expected: str | None,
                      *, reselected: bool = False) -> str | None:
        binding = user_tab_receipt(result, tool_name, expected)
        page_operation = tool_name in _PAGE_RESULT_TOOLS or (
            tool_name == "user_browser_session_call" and arguments.get("action") in _PAGE_RESULT_ACTIONS
        )
        if binding or page_operation:
            try:
                payload = json.loads(result.content)
            except (TypeError, ValueError):
                payload = None
            if isinstance(payload, dict) and payload.get("ok") is False:
                return None
            target = arguments.get("args", {}) if tool_name == "user_browser_session_call" else arguments
            selected_url = page_operation and isinstance(target, dict) and _has_url(target)
            changed = (reselected or selected_url or not self.implicit_continuation
                       or self.continued_tab != (binding or None))
            self.continued_tab = binding or None
            self.implicit_continuation = True
            result._user_browser_tab = binding or ""
            if changed:
                for invalidate in self._target_invalidators:
                    invalidate()
        return result._user_browser_tab

    @classmethod
    def for_turn(cls, *, current_turn_text: str | None, messages: Sequence[Message],
                 history_reader: Callable | None = None) -> "BrowserToolIntentPolicy":
        user_text = current_turn_text if current_turn_text is not None else _latest_user_text(messages)
        binding, observed = _latest_user_browser_context(messages)
        return cls(
            allow_current_page=True,
            human_handoff=has_human_browser_handoff_intent(user_text),
            implicit_continuation=observed,
            continued_tab=binding,
            history_reader=history_reader,
            managed_browser_click_requested=any(
                _CLICK_REQUEST_RE.search(clause) and not _CLICK_WITHHELD_RE.search(clause)
                for clause in re.split(r"[\n，。！？；,;!?]|\.\s+", user_text or "")
            ),
        )

    def is_tool_visible(self, tool_name: str) -> bool:
        """Capability/permission exposure is separate from natural-language routing."""
        return not (self.human_handoff and tool_name == "user_browser_submit")

    def tool_call_error(self, tool_name: str, arguments: dict[str, Any]) -> str | None:
        if self.human_handoff and (
            tool_name == "user_browser_submit" or
            (tool_name == "user_browser_session_call" and arguments.get("action") == "submit")
        ):
            return _HUMAN_FINAL_ACTION_REQUIRED_ERROR
        return None
