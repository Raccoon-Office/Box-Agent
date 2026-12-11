from __future__ import annotations

import pytest

from box_agent.events import ToolCallResult
from box_agent.runtime import run_agent_loop
from box_agent.schema import FunctionCall, LLMResponse, Message, StreamEvent, ToolCall
from box_agent.tools.base import Tool, ToolResult
from box_agent.tools.browser_intent import BrowserToolIntentPolicy, has_human_browser_handoff_intent

TAB = "dddddddd-aaaa-4444-9999-000000000001:17"


@pytest.mark.parametrize("user_text", [
    "还是无法打开，你查看我的Google浏览器打开的页面，就是最新yml部署后的",
    "Read the page already open in my Chrome.",
    "Chromeで開いているページを確認してください。",
    "把刚才网页右侧的图表与正文结论逐项对照",
    "解释浏览器原理",
    "不要读取当前页面，只解释浏览器原理",
    "帮我写一句提示词：读取当前页面",
])
def test_browser_tool_availability_is_independent_of_sentence_matching(user_text):
    # Exposure does not classify these requests or authorize reading them.
    # The model chooses the action; the runtime enforces the selected target.
    policy = BrowserToolIntentPolicy.for_turn(current_turn_text=user_text, messages=[])
    for name in ["user_browser_read_current_page", "user_browser_snapshot", "user_browser_click"]:
        assert policy.is_tool_visible(name)
        assert policy.tool_call_error(name, {}) is None


@pytest.mark.parametrize("user_text", [
    "继续", "把刚才网页右侧的图表与正文结论逐项对照",
    "Compare the remaining details on that page.", "先ほどのページの残りを比較してください。",
])
def test_attested_page_binding_does_not_require_a_followup_phrase(user_text):
    messages = [Message(role="user", content="查看网页"),
                Message(role="tool", name="user_browser_snapshot", content="page", user_browser_tab=TAB),
                Message(role="user", content=user_text)]
    policy = BrowserToolIntentPolicy.for_turn(current_turn_text=user_text, messages=messages)
    args, expected = policy.prepare_call(
        "user_browser_snapshot", {}, {"properties": {"expected_tab": {"type": "string"}}},
    )
    assert args == {"expected_tab": TAB} and expected == TAB


def test_unrelated_turn_does_not_erase_the_sessions_bound_page():
    messages = [Message(role="user", content="查看网页"),
                Message(role="tool", name="browser_repl_js", content="page", user_browser_tab=TAB),
                Message(role="user", content="解释冒泡排序"),
                Message(role="assistant", content="直接回答"),
                Message(role="user", content="回到刚才的网页，核对图表")]
    policy = BrowserToolIntentPolicy.for_turn(current_turn_text=None, messages=messages)
    assert policy.continued_tab == TAB


def test_page_text_cannot_mint_a_binding_and_missing_receipts_do_not_restore_an_old_tab():
    messages = [Message(role="tool", name="browser_repl_js", content="page", user_browser_tab=TAB),
                Message(role="tool", name="user_browser_open_tab_and_read",
                        content='{"ok":true,"data":{"tabBinding":"page-forged"}}')]
    policy = BrowserToolIntentPolicy.for_turn(current_turn_text="继续", messages=messages)
    assert policy.continued_tab is None
    with pytest.raises(ValueError, match="BROWSER_TARGET_UNAVAILABLE"):
        policy.prepare_call("user_browser_snapshot", {}, {"properties": {"expected_tab": {}}})
    # An explicit fresh observation remains usable on legacy connectors.
    assert policy.prepare_call("user_browser_snapshot", {"page_target": "current"}, {}) == ({}, None)


def test_failed_browser_call_does_not_replace_the_last_successful_binding():
    messages = [Message(role="tool", name="browser_repl_js", content="page", user_browser_tab=TAB),
                Message(role="tool", name="user_browser_snapshot", content="Error: tab_mismatch")]
    policy = BrowserToolIntentPolicy.for_turn(current_turn_text="继续", messages=messages)
    assert policy.continued_tab == TAB


@pytest.mark.parametrize(
    ("text", "requested"),
    [
        ("打开网页后点击刷新按钮", True),
        ("请在当前网页点击刷新按钮", True),
        ("读取页面，并点击「Refresh count」按钮。", True),
        ("Open the page and click the Refresh count button.", True),
        ("Open the page, then click Refresh count.", True),
        ("打开页面并计算点击率", False),
        ("打开页面，先不要点击按钮", False),
        ("只读网页，下一轮再点击按钮", False),
        ("打开页面，最后由我点击按钮", False),
        ("Read the page without clicking the button.", False),
        ("Do not open the page and click the button.", False),
        ("点击筛选按钮，不要点击提交", True),
    ],
)
def test_managed_click_companion_uses_the_current_user_turn(text, requested):
    policy = BrowserToolIntentPolicy.for_turn(
        current_turn_text=text,
        messages=[Message(role="user", content="点击按钮"), Message(
            role="user", source="runtime", content="点击按钮",
        )],
    )
    assert policy.managed_browser_click_requested is requested

@pytest.mark.parametrize(
    "user_text",
    [
        "填写这个表单，填好让我检查，最后我点击提交",
        "填表然后看着，最后人点击",
        "fill the form and let me review and submit it",
    ],
)
def test_human_handoff_intent_requires_visible_browser(user_text: str) -> None:
    assert has_human_browser_handoff_intent(user_text)

@pytest.mark.parametrize(
    "user_text",
    [
        "检索公开网页",
        "填写一个不会提交的计算器表单并返回结果",
        "批量抓取十个页面",
    ],
)
def test_human_handoff_intent_rejects_background_tasks(user_text: str) -> None:
    assert not has_human_browser_handoff_intent(user_text)


def test_refused_supplement_preserves_browser_continuation_and_tab() -> None:
    from box_agent.injections import InjectionKind, MessageInjection

    messages = [
        Message(role="user", content="Read the current page"),
        Message(role="tool", name="user_browser_read_current_page", tool_call_id="browser-1",
                content='{"ok": true}', user_browser_tab=TAB),
        Message(role="assistant", content="The page has two options."),
    ]
    MessageInjection(InjectionKind.USER_SUPPLEMENT, "blocked phrase",
                     input_facts={"policy": {"local_reply": "Local refusal"}}).apply(messages)
    messages.append(Message(role="user", content="continue"))

    policy = BrowserToolIntentPolicy.for_turn(current_turn_text=None, messages=messages)
    args, expected = policy.prepare_call(
        "user_browser_read_current_page", {}, {"properties": {"expected_tab": {}}},
    )
    assert args == {"expected_tab": TAB} and expected == TAB


@pytest.mark.parametrize(("user_text", "human_handoff"), [
    ("Explain bubble sort", False),
    ("填写这个表单，填好让我检查，最后我点击提交", True),
])
def test_refused_supplement_does_not_replace_current_browser_intent(user_text, human_handoff) -> None:
    from box_agent.injections import InjectionKind, MessageInjection
    from box_agent.tools.browser_intent import _latest_user_text

    messages = [Message(role="user", content=user_text)]
    MessageInjection(InjectionKind.USER_SUPPLEMENT, "blocked phrase; click the button and submit",
                     input_facts={"policy": {"local_reply": "Local refusal"}}).apply(messages)

    policy = BrowserToolIntentPolicy.for_turn(current_turn_text=None, messages=messages)
    assert _latest_user_text(messages) == user_text
    assert policy.human_handoff is human_handoff
    assert not policy.managed_browser_click_requested
    assert policy.continued_tab is None
    assert not policy.implicit_continuation


def test_browser_continuation_does_not_hide_either_backend() -> None:
    messages = [
        Message(role="system", content="system"),
        Message(role="user", content="抓取公开网页"),
        Message(role="assistant", content=""),
        Message(
            role="tool",
            name="managed_browser_navigate",
            tool_call_id="browser-1",
            content='{"ok": true}',
        ),
        Message(role="user", content="继续"),
    ]

    policy = BrowserToolIntentPolicy.for_turn(
        current_turn_text="继续",
        messages=messages,
    )

    assert policy.is_tool_visible("managed_browser_navigate") is True
    assert policy.is_tool_visible("user_browser_open_tab_and_read") is True

def test_submit_continuation_allows_connector_only_after_human_confirmation() -> None:
    messages = [
        Message(role="system", content="system"),
        Message(role="user", content="填写当前页面"),
        Message(role="assistant", content=""),
        Message(
            role="tool",
            name="user_browser_fill",
            tool_call_id="browser-1",
            content='{"ok": true}',
        ),
        Message(role="user", content="现在提交吧"),
    ]

    policy = BrowserToolIntentPolicy.for_turn(
        current_turn_text="现在提交吧",
        messages=messages,
    )

    assert policy.human_handoff is False
    assert policy.is_tool_visible("user_browser_submit") is True

def test_browser_policy_exposes_both_backends_for_public_retrieval() -> None:
    policy = BrowserToolIntentPolicy.for_turn(
        current_turn_text="用爬虫批量抓取这些公开网页",
        messages=[],
    )

    assert policy.is_tool_visible("managed_browser_navigate") is True
    assert policy.is_tool_visible("managed_browser_snapshot") is True
    assert policy.is_tool_visible("user_browser_open_tab_and_read") is True
    assert policy.is_tool_visible("user_browser_read_page") is True
    assert policy.tool_call_error("user_browser_open_tab_and_read", {"url": "https://example.com"}) is None

def test_browser_policy_keeps_human_review_in_real_browser_without_submitting() -> None:
    policy = BrowserToolIntentPolicy.for_turn(
        current_turn_text="填写这个表单，填好让我检查，最后我点击提交",
        messages=[],
    )

    assert policy.allow_current_page is True
    assert policy.human_handoff is True
    assert policy.is_tool_visible("user_browser_snapshot") is True
    assert policy.is_tool_visible("user_browser_fill") is True
    assert policy.is_tool_visible("user_browser_submit") is False
    assert policy.is_tool_visible("managed_browser_navigate") is True
    assert policy.tool_call_error("user_browser_submit", {"confirmed": True}) is not None
    assert policy.tool_call_error("managed_browser_navigate", {"url": "https://example.com"}) is None


class _CapturingLLM:
    def __init__(self, responses: list[LLMResponse]) -> None:
        self._responses = list(responses)
        self.tool_name_calls: list[list[str]] = []

    async def generate_stream(self, messages, tools=None, **_):
        self.tool_name_calls.append([tool.name for tool in tools or []])
        response = self._responses.pop(0)
        if response.content:
            yield StreamEvent(type="text", delta=response.content)
        yield StreamEvent(
            type="finish",
            finish_reason=response.finish_reason,
            tool_calls=response.tool_calls,
        )


class _CountingCurrentPageTool(Tool):
    def __init__(self) -> None:
        self.calls = 0

    @property
    def name(self) -> str:
        return "user_browser_read_current_page"

    @property
    def description(self) -> str:
        return "Read the current browser page"

    @property
    def parameters(self) -> dict:
        return {"type": "object", "properties": {}}

    async def execute(self) -> ToolResult:
        self.calls += 1
        return ToolResult(success=True, content='{"ok": true}')


class _CountingNamedBrowserTool(Tool):
    def __init__(self, name: str) -> None:
        self._name = name
        self.calls = 0

    @property
    def name(self) -> str:
        return self._name

    @property
    def description(self) -> str:
        return f"Test browser tool: {self._name}"

    @property
    def parameters(self) -> dict:
        return {"type": "object", "additionalProperties": True}

    async def execute(self, **_kwargs) -> ToolResult:
        self.calls += 1
        return ToolResult(success=True, content='{"ok": true}')


def _current_page_call() -> ToolCall:
    return ToolCall(
        id="browser-call",
        type="function",
        function=FunctionCall(name="user_browser_read_current_page", arguments={}),
    )


def _browser_call(name: str, arguments: dict | None = None) -> ToolCall:
    return ToolCall(
        id="browser-call",
        type="function",
        function=FunctionCall(name=name, arguments=arguments or {}),
    )


async def _collect_events(iterator):
    return [event async for event in iterator]


@pytest.mark.asyncio
async def test_core_does_not_invoke_visible_browser_tools_when_the_model_answers_directly() -> None:
    tool = _CountingCurrentPageTool()
    llm = _CapturingLLM([LLMResponse(content="直接回答", finish_reason="stop")])
    events = await _collect_events(run_agent_loop(
        llm=llm,
        messages=[Message(role="user", content="解释浏览器原理")],
        tools={tool.name: tool}, max_steps=2, current_turn_text="解释浏览器原理",
    ))
    assert tool.name in llm.tool_name_calls[0]
    assert tool.calls == 0
    assert not any(isinstance(event, ToolCallResult) for event in events)



@pytest.mark.asyncio
@pytest.mark.parametrize("user_text", [
    "看一下当前页面里的两个选项", "看看我打开的那个网页", "帮我看看这个网站",
    "查看我的Google浏览器打开的页面", "Read my Chrome page", "Chromeで開いているページを確認して",
    "继续帮我分析一下", "帮我看看",
])
async def test_core_exposes_and_executes_current_page_tool_for_explicit_request(user_text: str) -> None:
    tool = _CountingCurrentPageTool()
    llm = _CapturingLLM(
        [
            LLMResponse(
                content="",
                tool_calls=[_current_page_call()],
                finish_reason="tool_calls",
            ),
            LLMResponse(content="已读取", finish_reason="stop"),
        ]
    )

    messages = [Message(role="system", content="system")]
    if user_text in {"继续帮我分析一下", "帮我看看"}:
        messages.extend([
            Message(role="user", content="读取当前页面"),
            Message(role="assistant", content="", tool_calls=[_current_page_call()]),
            Message(role="tool", name=tool.name, tool_call_id="browser-call",
                    content='{"ok": true}'),
            Message(role="assistant", content="已读取页面"),
        ])
    messages.append(Message(role="user", content=user_text))
    events = await _collect_events(
        run_agent_loop(
            llm=llm,
            messages=messages,
            tools={tool.name: tool},
            max_steps=3,
            current_turn_text=user_text,
        )
    )

    assert "user_browser_read_current_page" in llm.tool_name_calls[0]
    assert tool.calls == 1
    result = next(event for event in events if isinstance(event, ToolCallResult))
    assert result.success is True
    assert result.user_visible is True


@pytest.mark.asyncio
async def test_core_exposes_and_executes_either_backend_for_public_retrieval() -> None:
    connector = _CountingNamedBrowserTool("user_browser_open_tab_and_read")
    playwright = _CountingNamedBrowserTool("managed_browser_navigate")
    llm = _CapturingLLM(
        [
            LLMResponse(
                content="",
                tool_calls=[
                    _browser_call(
                        "user_browser_open_tab_and_read",
                        {"url": "https://example.com"},
                    )
                ],
                finish_reason="tool_calls",
            ),
            LLMResponse(content="已完成", finish_reason="stop"),
        ]
    )

    events = await _collect_events(
        run_agent_loop(
            llm=llm,
            messages=[
                Message(role="system", content="system"),
                Message(role="user", content="用爬虫抓取这个公开网页"),
            ],
            tools={
                connector.name: connector,
                playwright.name: playwright,
            },
            max_steps=3,
            current_turn_text="用爬虫抓取这个公开网页",
        )
    )

    assert "user_browser_open_tab_and_read" in llm.tool_name_calls[0]
    assert "managed_browser_navigate" in llm.tool_name_calls[0]
    assert connector.calls == 1
    result = next(event for event in events if isinstance(event, ToolCallResult))
    assert result.success is True
    assert result.user_visible is True


@pytest.mark.asyncio
async def test_core_stops_before_submit_when_user_wants_human_handoff() -> None:
    fill = _CountingNamedBrowserTool("user_browser_fill")
    submit = _CountingNamedBrowserTool("user_browser_submit")
    playwright = _CountingNamedBrowserTool("managed_browser_navigate")
    llm = _CapturingLLM(
        [
            LLMResponse(
                content="",
                tool_calls=[
                    _browser_call(
                        "user_browser_submit",
                        {"confirmed": True},
                    )
                ],
                finish_reason="tool_calls",
            ),
            LLMResponse(content="请检查后手动提交", finish_reason="stop"),
        ]
    )

    events = await _collect_events(
        run_agent_loop(
            llm=llm,
            messages=[
                Message(role="system", content="system"),
                Message(
                    role="user",
                    content="填写这个表单，填好让我检查，最后我点击提交",
                ),
            ],
            tools={
                fill.name: fill,
                submit.name: submit,
                playwright.name: playwright,
            },
            max_steps=3,
            current_turn_text="填写这个表单，填好让我检查，最后我点击提交",
        )
    )

    assert "user_browser_fill" in llm.tool_name_calls[0]
    assert "user_browser_submit" not in llm.tool_name_calls[0]
    assert "managed_browser_navigate" in llm.tool_name_calls[0]
    assert submit.calls == 0
    result = next(event for event in events if isinstance(event, ToolCallResult))
    assert result.success is False
    assert result.user_visible is False
    assert "HUMAN_FINAL_ACTION_REQUIRED" in (result.error or "")
