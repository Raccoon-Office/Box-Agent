"""Current-page binding must not change independent URL work or nested reads."""
import json

import pytest
from mcp.types import CallToolResult, TextContent

from box_agent.schema import Message
from box_agent.tools.browser_intent import BrowserToolIntentPolicy, bind_browser_intent, user_tab_receipt
from box_agent.tools.mcp_loader import MCPTool
from tests.test_browser_continuation_compatibility import A, B, previous_turn


class Gateway:
    def __init__(self, identity=B, action="read_page"):
        self.identity, self.action, self.calls = identity, action, []

    async def call_tool(self, name, arguments, **kwargs):
        self.calls.append(arguments)
        return CallToolResult(content=[TextContent(type="text", text=json.dumps({
            "ok": True, "source": "browser_connector", "action": self.action,
            "session_id": "cache", "data": {"mode": "full", "content": "body",
                "metadata": {"tabBinding": self.identity}},
        }))])


def policy(text="继续", prior=True):
    messages = previous_turn(A) if prior else [Message(role="user", content=text)]
    return BrowserToolIntentPolicy.for_turn(current_turn_text=text, messages=messages)


def tool(name, gateway, *, nested=False, supported=True):
    fields = {"url": {"type": "string"}}
    if supported:
        fields["expected_tab"] = {"type": "string"}
    params = {"type": "object", "properties": fields}
    if nested:
        params = {"type": "object", "properties": {
            "session_id": {"type": "string"}, "action": {"type": "string"},
            "args": {"type": "object", "properties": fields if supported else {},
                     "additionalProperties": True},
        }}
    return MCPTool(name, name, params, gateway, server_name="browser-gateway")


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["继续", "帮我看看", "下一页", "continue"])
@pytest.mark.parametrize("prior", [False, True])
@pytest.mark.parametrize("name,nested", [
    ("user_browser_open_tab_and_read", False),
    ("user_browser_read_page", False),
    ("user_browser_read_article", False),
    ("user_browser_extract_structured_data", False),
    ("user_browser_session_call", True),
])
async def test_continuation_keeps_explicit_url_requests_independent(text, prior, name, nested):
    gateway = Gateway()
    target = tool(name, gateway, nested=nested)
    args = {"url": "https://example.test/next"}
    if nested:
        args = {"session_id": "cache", "action": "read_page", "args": args}
    with bind_browser_intent(policy(text, prior)):
        result = await target.invoke(args)
    assert result.success, result.error
    assert gateway.calls == [args]
    assert "expected_tab" not in (gateway.calls[0]["args"] if nested else gateway.calls[0])
    assert result._user_browser_tab == B


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["read_page", "read_article"])
@pytest.mark.parametrize("supplied", [False, True])
async def test_nested_current_page_continuation_uses_the_declared_args_capability(action, supplied):
    gateway = Gateway(A, action)
    target = tool("user_browser_session_call", gateway, nested=True)
    args = {"session_id": "cache", "action": action}
    if supplied:
        args["args"] = {"expected_tab": B, "format_hint": "article"}
    with bind_browser_intent(policy()):
        result = await target.invoke(args)
    assert result.success, result.error
    expected = {"expected_tab": A, **({"format_hint": "article"} if supplied else {})}
    assert gateway.calls == [{"session_id": "cache", "action": action, "args": expected}]
    assert result._user_browser_tab == A


@pytest.mark.asyncio
async def test_nested_continuation_rejects_an_older_undeclared_capability_before_dispatch():
    gateway = Gateway(A)
    target = tool("user_browser_session_call", gateway, nested=True, supported=False)
    with bind_browser_intent(policy()):
        result = await target.invoke({"session_id": "cache", "action": "read_page"})
    assert not result.success and "CURRENT_PAGE_INTENT_REQUIRED" in result.error
    assert gateway.calls == []


@pytest.mark.parametrize("name", ["user_browser_read_page", "user_browser_read_article"])
def test_whitespace_url_is_a_current_page_read(name):
    target = tool(name, Gateway())
    args, expected = policy().prepare_call(name, {"url": "  "}, target.parameters)
    assert args == {"url": "  ", "expected_tab": A} and expected == A
    with pytest.raises(ValueError, match="CURRENT_PAGE_INTENT_REQUIRED"):
        policy(prior=False).prepare_call(name, {"url": "  "}, target.parameters)


@pytest.mark.parametrize("name", ["user_browser_read_section", "user_browser_session_call"])
def test_cached_section_receipt_preserves_its_original_tab_for_the_next_turn(name):
    from box_agent.tools.base import ToolResult

    result = ToolResult(success=True, content=json.dumps({
        "ok": True, "source": "browser_connector", "action": "read_section",
        "session_id": "cache", "data": {"mode": "section", "content": "cached", "tabBinding": A},
    }))
    assert user_tab_receipt(result, name, None) == A
    messages = [Message(role="user", content="读取章节"),
                Message(role="tool", name=name, content=result.content, user_browser_tab=result._user_browser_tab),
                Message(role="user", content="继续")]
    current = BrowserToolIntentPolicy.for_turn(current_turn_text="继续", messages=messages)
    assert current.continued_tab == A
