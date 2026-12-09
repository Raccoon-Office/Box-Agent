"""Current-page browser intent guards shared by ACP and CLI turns."""

from __future__ import annotations

import re
import json
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Sequence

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
        raise ValueError("CURRENT_PAGE_INTENT_REQUIRED: connector did not confirm the previous tab")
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
_CURRENT_PAGE_REFERENCE_RE = re.compile(
    r"(?:"
    r"当前(?:页|页面|网页|标签页|网站)"
    r"|(?:这个|这一个|此|本)(?:页面|网页|标签页|网站)"
    r"|(?:我的|我现在的)?浏览器(?:里|中|当前)(?:打开的)?(?:页面|网页|标签页)?"
    r"|我(?:现在|正在|刚刚|刚)?(?:打开|正在看|看|浏览)的(?:这个|那个)?(?:页面|网页|标签页|网站)"
    r"|(?:我)?(?:已经|已)?登录(?:后(?:的)?|着|的)?(?:页面|网页|网站)"
    r"|(?:这篇|当前|这个)公众号(?:文章|页面)?"
    r"|current\s+(?:browser\s+)?(?:page|tab)"
    r"|this\s+(?:browser\s+)?(?:page|tab|website|site)\b"
    r"|(?:page|tab)\s+i(?:'|’)m\s+(?:currently\s+)?(?:viewing|on)"
    r"|(?:page|tab)\s+i\s+have\s+open"
    r")",
    re.IGNORECASE,
)
_CONNECTOR_CONTEXT_RE = re.compile(
    r"(?:"
    r"真实浏览器|浏览器连接器|浏览器插件"
    r"|登录态|已经登录|已登录|登录后的?"
    r"|(?:当前|我的|现有|已有|保留|使用|依赖).{0,8}cookie"
    r"|cookie.{0,8}(?:登录|会话|状态)"
    r"|内网(?:页面|网站|系统|地址|链接|数据|后台)|公司内部网站"
    r"|公众号(?:文章|页面|链接)"
    r"|\bbrowser\s+connector\b|\breal\s+browser\b|\blogged[\s-]?in\b"
    r"|\b(?:existing|current|my)\s+cookies?\b|\bintranet\s+(?:page|site|system)\b"
    r")",
    re.IGNORECASE,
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
_BROWSER_CONTINUATION_RE = re.compile(
    r"^\s*(?:请)?(?:"
    r"(?:继续|接着)(?:(?:帮我|给我)?(?:看|看看|往下看|分析|对比|总结|解读))?"
    r"|(?:帮我|给我)?(?:看看|看一下)"
    r"|往下看"
    r"|再往下"
    r"|下一页"
    r"|翻页"
    r"|展开(?:一下)?"
    r"|再看(?:一下)?"
    r"|继续对比(?:一下)?"
    r"|(?:现在)?提交(?:吧|表单)?"
    r"|确认提交"
    r"|continue"
    r"|keep\s+going"
    r"|next\s+page"
    r")(?:一下|下)?(?:吧|呢|好吗|可以吗)?\s*[。.!！?？]?\s*$",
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
_CURRENT_PAGE_INTENT_ERROR = (
    "CURRENT_PAGE_INTENT_REQUIRED: the latest user request does not explicitly "
    "refer to the current browser page or continue a recent successful browser "
    "interaction. Do not inspect the user's active tab. Answer directly, use "
    "web_search, or use a URL-based browser tool instead."
)
_HUMAN_FINAL_ACTION_REQUIRED_ERROR = (
    "HUMAN_FINAL_ACTION_REQUIRED: the user asked to review, take over, or "
    "perform the final click themselves. Fill the visible real-browser form, "
    "stop before submission, and ask the user to review it."
)


def _has_url(arguments: dict[str, Any]) -> bool:
    url = arguments.get("url")
    return isinstance(url, str) and bool(url.strip())


def has_explicit_current_page_intent(user_text: str | None) -> bool:
    """Return whether the user explicitly refers to their current browser page."""
    if not user_text or not user_text.strip():
        return False
    return _CURRENT_PAGE_REFERENCE_RE.search(user_text.strip()) is not None


def is_browser_continuation(user_text: str | None) -> bool:
    """Return whether a short request continues the immediately prior browser task."""
    if not user_text or not user_text.strip():
        return False
    return _BROWSER_CONTINUATION_RE.fullmatch(user_text.strip()) is not None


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


def _previous_turn(messages: Sequence[Message]) -> Sequence[Message]:
    # Refused supplements do not start a new task or sever the current browser continuation.
    user_indices = [index for index, message in enumerate(messages)
                    if message.is_user_request]
    return messages[user_indices[-2] + 1 : user_indices[-1]] if len(user_indices) >= 2 else ()


def has_recent_successful_browser_context(messages: Sequence[Message]) -> bool:
    """Honor successful legacy tool messages and host-attested REPL operations."""
    for message in reversed(_previous_turn(messages)):
        if message.role == "tool" and message.user_browser_tab:
            return True
        if (
            message.role != "tool"
            or (message.name or "") not in _BROWSER_CONTEXT_TOOLS
        ):
            continue
        content = message.content if isinstance(message.content, str) else str(message.content)
        if content.lstrip().startswith("Error:"):
            continue
        return True
    return False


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


@dataclass(frozen=True, slots=True)
class BrowserToolIntentPolicy:
    """Guard tools that access the user's active browser tab."""

    allow_current_page: bool
    human_handoff: bool
    managed_browser_click_requested: bool = False
    implicit_continuation: bool = False
    continued_tab: str | None = None

    def prepare_call(self, tool_name: str, arguments: dict[str, Any], parameters: dict) -> tuple[dict, str | None]:
        """Bind implicit current-page calls before either interface dispatches."""
        if issue := self.tool_call_error(tool_name, arguments):
            raise ValueError(issue)
        if not self.implicit_continuation or not tool_name.startswith("user_browser_"):
            return arguments, None
        nested = tool_name == "user_browser_session_call"
        target = arguments.get("args", {}) if nested else arguments
        action = arguments.get("action") if nested else None
        current = (tool_name in _CURRENT_PAGE_ONLY_TOOLS
                   or (tool_name in _OPTIONAL_URL_CURRENT_PAGE_TOOLS and not _has_url(arguments))
                   or (nested and action in {"read_page", "read_article", "read_current_page"}
                       and (not isinstance(target, dict) or not _has_url(target))))
        if not current:
            return arguments, None  # URL work and cached sections do not inspect the current page.
        properties = parameters.get("properties", {})
        if nested:
            properties = properties.get("args", {}).get("properties", {})
        if (not isinstance(target, dict) or not self.continued_tab
                or "expected_tab" not in properties):
            raise ValueError("CURRENT_PAGE_INTENT_REQUIRED: cannot bind this operation to the previous tab. "
                             "Ask the user to confirm the current page.")
        guarded = {**target, "expected_tab": self.continued_tab}
        return ({**arguments, "args": guarded} if nested else guarded), self.continued_tab

    @classmethod
    def for_turn(
        cls,
        *,
        current_turn_text: str | None,
        messages: Sequence[Message],
    ) -> "BrowserToolIntentPolicy":
        user_text = current_turn_text if current_turn_text is not None else _latest_user_text(messages)
        human_handoff = has_human_browser_handoff_intent(user_text)
        implicit = is_browser_continuation(user_text)
        continued_tab = next((m.user_browser_tab for m in reversed(_previous_turn(messages))
                              if m.role == "tool" and m.user_browser_tab), None) if implicit else None
        allow_current_page = (
            has_explicit_current_page_intent(user_text)
            or human_handoff
            or _CONNECTOR_CONTEXT_RE.search(user_text or "") is not None
            or (
                implicit
                and has_recent_successful_browser_context(messages)
            )
        )
        return cls(
            allow_current_page=allow_current_page,
            human_handoff=human_handoff,
            implicit_continuation=implicit,
            continued_tab=continued_tab,
            managed_browser_click_requested=any(
                _CLICK_REQUEST_RE.search(clause) and not _CLICK_WITHHELD_RE.search(clause)
                for clause in re.split(r"[\n，。！？；,;!?]|\.\s+", user_text or "")
            ),
        )

    def is_tool_visible(self, tool_name: str) -> bool:
        """Hide active-tab tools unless the current turn explicitly needs them."""
        if not self.allow_current_page and tool_name in _CURRENT_PAGE_ONLY_TOOLS:
            return False
        if self.human_handoff and tool_name == "user_browser_submit":
            return False
        return True

    def tool_call_error(
        self,
        tool_name: str,
        arguments: dict[str, Any],
    ) -> str | None:
        """Return an internal denial reason for a disallowed active-tab call."""
        if self.human_handoff and tool_name == "user_browser_submit":
            return _HUMAN_FINAL_ACTION_REQUIRED_ERROR
        if self.allow_current_page:
            return None
        if tool_name in _CURRENT_PAGE_ONLY_TOOLS:
            return _CURRENT_PAGE_INTENT_ERROR
        if tool_name in _OPTIONAL_URL_CURRENT_PAGE_TOOLS and not _has_url(arguments):
            return _CURRENT_PAGE_INTENT_ERROR
        if tool_name == "user_browser_session_call":
            action = str(arguments.get("action") or "")
            nested_args = arguments.get("args")
            if (
                action in {"read_page", "read_article"}
                and not isinstance(nested_args, dict)
            ):
                return _CURRENT_PAGE_INTENT_ERROR
            if (
                action in {"read_page", "read_article"}
                and isinstance(nested_args, dict)
                and not _has_url(nested_args)
            ):
                return _CURRENT_PAGE_INTENT_ERROR
        return None
