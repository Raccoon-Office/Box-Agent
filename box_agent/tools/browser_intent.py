"""User-browser target binding shared by ACP, CLI and Browser REPL."""

from __future__ import annotations

import json
import re
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, Callable, Sequence

from box_agent.browser_target import CURRENT_READ_ACTIONS, PAGE_ACTIONS, PAGE_TOOLS, UserBrowserTarget
from box_agent.schema import Message
from box_agent.session_log import run_session_io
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


def commit_browser_target(message: Message, success: bool) -> None:
    """Only a committed receipt can change the next turn's in-memory target."""
    if message.user_browser_tab is None or (not success and message.name != "browser_repl_js"):
        return
    policy = current_browser_intent()
    if policy is not None and policy.memory_target is not None:
        policy.memory_target.tab = message.user_browser_tab
        policy.memory_target.needs_history = False


def scoped_browser_intent(events, *, messages, current_turn_text=None, session_log=None, tools=(),
                          memory_target: UserBrowserTarget | None = None):
    """Compose target scope for every public run, including Agent without plugins."""
    policy = BrowserToolIntentPolicy.for_turn(
        current_turn_text=current_turn_text, messages=messages, session_store=session_log,
        memory_target=memory_target,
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


def initial_browser_target(messages: Sequence[Message], session_store=None) -> UserBrowserTarget:
    """Seed a memory-only session or an older store without an incremental index."""
    if callable(getattr(session_store, "history_messages", None)):
        # An older store may have compacted away the page. Defer I/O until browser use.
        return UserBrowserTarget(tab="", needs_history=True)
    return _read_browser_target(messages)


def _read_browser_target(messages: Sequence[Message] = (), reader: Callable | None = None) -> UserBrowserTarget:
    target = UserBrowserTarget()
    if reader is not None:
        receipts = ((message, data) for _, message, data in reader())
    else:
        receipts = ((message, None) for message in messages)
    for message, data in receipts:
        if message.role == "assistant":
            for call in message.tool_calls or ():
                target.record_call(call.id, call.function.name, call.function.arguments)
        elif message.role == "tool":
            target.record_result(message.name, message.tool_call_id, message.user_browser_tab, message.content, data)
    target.clear_pending_calls()
    return target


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


def _current_page_call(tool_name: str, arguments: dict[str, Any]) -> bool:
    if tool_name in _CURRENT_PAGE_ONLY_TOOLS:
        return True
    if tool_name in _OPTIONAL_URL_CURRENT_PAGE_TOOLS:
        return not _has_url(arguments)
    return (tool_name == "user_browser_session_call"
            and arguments.get("action") in CURRENT_READ_ACTIONS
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
    memory_target: UserBrowserTarget | None = field(default=None, repr=False)
    _target_store: Any = field(default=None, repr=False)
    _target_invalidators: set[Callable[[], None]] = field(default_factory=set, init=False, repr=False)

    async def load_target(self) -> None:
        """Read the session target once, after the SDK has checkpointed its inputs."""
        store = self._target_store
        if store is None:
            return
        self._target_store = None
        target = self.memory_target
        if target is None:
            binding = store.user_browser_tab
        else:
            try:
                binding = (await run_session_io(_read_browser_target, reader=store.history_messages)).tab
            except (OSError, ValueError):
                # Keep this turn blocked. A later turn can retry unless a new URL was committed.
                return
            target.needs_history = False
            target.tab = binding
        self.implicit_continuation = binding is not None
        self.continued_tab = binding or None

    def add_target_invalidator(self, invalidate: Callable[[], None]) -> None:
        self._target_invalidators.add(invalidate)

    def include_user_supplement(self, text: str) -> None:
        """Keep a requested handoff through later form details in the same turn."""
        if has_human_browser_handoff_intent(text):
            self.human_handoff = True

    def prepare_call(self, tool_name: str, arguments: dict[str, Any], parameters: dict) -> tuple[dict, str | None]:
        """Only the first current-page operation may start without a session binding."""
        if issue := self.tool_call_error(tool_name, arguments):
            raise ValueError(issue)
        if not tool_name.startswith("user_browser_"):
            return arguments, None
        nested = tool_name == "user_browser_session_call"
        target = arguments.get("args") if nested else arguments
        if nested and target is None:
            target = {}
        if not isinstance(target, dict):
            raise ValueError("INVALID_BROWSER_TARGET: browser args must be an object")
        if "page_target" in arguments or "page_target" in target:
            raise ValueError("INVALID_BROWSER_TARGET: page_target is not supported")
        if not self.implicit_continuation or not _current_page_call(tool_name, arguments):
            return arguments, None
        properties = parameters.get("properties", {})
        if nested:
            properties = properties.get("args", {}).get("properties", {})
        if not self.continued_tab or "expected_tab" not in properties:
            raise ValueError(
                "BROWSER_TARGET_UNAVAILABLE: the previous user-browser tab cannot be verified."
            )
        guarded = {**target, "expected_tab": self.continued_tab}
        return ({**arguments, "args": guarded} if nested else guarded), self.continued_tab

    def record_result(self, result: ToolResult, tool_name: str, arguments: dict, expected: str | None) -> str | None:
        binding = user_tab_receipt(result, tool_name, expected)
        page_operation = tool_name in PAGE_TOOLS or (
            tool_name == "user_browser_session_call" and arguments.get("action") in PAGE_ACTIONS
        )
        # A cached section identifies its source, not a newly selected live tab.
        if not page_operation and self.implicit_continuation and binding != self.continued_tab:
            result._user_browser_tab = None
            return None
        if binding or page_operation:
            try:
                payload = json.loads(result.content)
            except (TypeError, ValueError):
                payload = None
            if isinstance(payload, dict) and payload.get("ok") is False:
                return None
            target = arguments.get("args", {}) if tool_name == "user_browser_session_call" else arguments
            selected_url = page_operation and isinstance(target, dict) and _has_url(target)
            changed = (selected_url or not self.implicit_continuation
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
                 session_store=None, memory_target: UserBrowserTarget | None = None) -> "BrowserToolIntentPolicy":
        user_text = current_turn_text if current_turn_text is not None else _latest_user_text(messages)
        if memory_target is None and not hasattr(session_store, "user_browser_tab"):
            memory_target = initial_browser_target(messages, session_store)
        binding = memory_target.tab if memory_target is not None else session_store.user_browser_tab
        return cls(
            allow_current_page=True,
            human_handoff=has_human_browser_handoff_intent(user_text),
            memory_target=memory_target,
            _target_store=session_store if memory_target is None or memory_target.needs_history else None,
            implicit_continuation=binding is not None,
            continued_tab=binding or None,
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
