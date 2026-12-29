"""SenseNova DSML tool-call fallback: parsing, hook gating, and loop integration."""

import pytest

from box_agent.dsml_fallback import (
    DsmlToolCallRecoveryHook,
    parse_dsml_tool_calls,
    recover_dsml_tool_calls,
)
from box_agent.events import (
    ContentEvent, DoneEvent, ErrorEvent, InjectedMessageEvent, LLMActivityEvent, LLMOutputEvent, StopReason, ToolCallResult,
)
from box_agent.hooks import HookManager
from box_agent.runtime import run_agent_loop
from box_agent.schema import FunctionCall, LLMResponse, Message, StreamEvent, TokenUsage, ToolCall
from box_agent.tools.base import Tool, ToolResult

DSML_SINGLE = (
    "<｜DSML｜tool_calls>\n"
    '<｜DSML｜invoke name="bash">\n'
    '<｜DSML｜parameter name="command" string="true">ls -la</｜DSML｜parameter>\n'
    "</｜DSML｜invoke>\n"
    "</｜DSML｜tool_calls>"
)

DSML_MULTI = (
    "<｜DSML｜tool_calls>\n"
    '<｜DSML｜invoke name="bash">\n'
    '<｜DSML｜parameter name="command" string="true">ls</｜DSML｜parameter>\n'
    "</｜DSML｜invoke>\n"
    '<｜DSML｜invoke name="read_file">\n'
    '<｜DSML｜parameter name="path" string="true">/tmp/a.txt</｜DSML｜parameter>\n'
    '<｜DSML｜parameter name="limit">10</｜DSML｜parameter>\n'
    "</｜DSML｜invoke>\n"
    "</｜DSML｜tool_calls>"
)


@pytest.fixture(autouse=True)
def _stable_sensenova_prefixes(monkeypatch):
    monkeypatch.delenv("BOX_AGENT_SENSENOVA_MODEL_PREFIXES", raising=False)


# ── Parser unit tests ─────────────────────────────────────────


def test_parse_single_invoke_from_thinking_text():
    calls = parse_dsml_tool_calls(f"我先想一下。\n{DSML_SINGLE}\n然后执行。")

    assert len(calls) == 1
    assert calls[0].name == "bash"
    assert calls[0].arguments == {"command": "ls -la"}


def test_parse_multiple_invokes():
    calls = parse_dsml_tool_calls(DSML_MULTI)

    assert [c.name for c in calls] == ["bash", "read_file"]
    assert calls[0].arguments == {"command": "ls"}
    # Non-string parameters are JSON-coerced when possible.
    assert calls[1].arguments == {"path": "/tmp/a.txt", "limit": 10}


def test_parse_accepts_ascii_pipe_delimiter():
    text = DSML_SINGLE.replace("｜", "|")
    calls = parse_dsml_tool_calls(text)

    assert len(calls) == 1
    assert calls[0].name == "bash"


@pytest.mark.parametrize("value", ["    return 1\n", "\tline\r\n", " \n", ""])
def test_recovery_preserves_string_parameter_whitespace(value):
    response = LLMResponse(content="", finish_reason="stop", thinking=(
        '<｜DSML｜invoke name="write_file">'
        f'<｜DSML｜parameter name="content" string="true">{value}</｜DSML｜parameter>'
        '</｜DSML｜invoke>'
    ))
    assert recover_dsml_tool_calls(response) == ["write_file"]
    assert response.tool_calls[0].function.arguments == {"content": value}


@pytest.mark.parametrize("body", [
    '<｜DSML｜parameter name="command" string="true">echo one'
    '<｜DSML｜parameter name="timeout">30</｜DSML｜parameter>',
    '<｜DSML｜parameter name="command" string="true">first</｜DSML｜parameter>'
    '<｜DSML｜parameter name="command" string="true">second</｜DSML｜parameter>',
])
def test_recovery_leaves_ambiguous_parameters_untouched(body):
    response = LLMResponse(content="", thinking=(
        f'<｜DSML｜invoke name="bash">{body}</｜DSML｜invoke>'
    ), finish_reason="stop")
    original = response.model_copy(deep=True)
    assert recover_dsml_tool_calls(response) == []
    assert response == original


def test_parse_does_not_rescan_inside_an_unclosed_invoke():
    text = '<｜DSML｜invoke name="broken">unfinished\n' + DSML_SINGLE
    assert parse_dsml_tool_calls(text) == []


@pytest.mark.parametrize("examples", [DSML_SINGLE, DSML_SINGLE + DSML_SINGLE])
@pytest.mark.parametrize("prefix", ["", DSML_SINGLE])
def test_parse_does_not_execute_dsml_example_inside_string_parameter(examples, prefix):
    text = (
        prefix + '<｜DSML｜invoke name="write_file">'
        '<｜DSML｜parameter name="content" string="true">'
        + examples
        + '</｜DSML｜parameter></｜DSML｜invoke>'
    )
    assert parse_dsml_tool_calls(text) == []


@pytest.mark.parametrize(
    "text",
    [
        # Unclosed invoke block.
        '<｜DSML｜invoke name="bash">\n'
        '<｜DSML｜parameter name="command" string="true">ls</｜DSML｜parameter>\n',
        # Missing name.
        "<｜DSML｜invoke>\n"
        '<｜DSML｜parameter name="command" string="true">ls</｜DSML｜parameter>\n'
        "</｜DSML｜invoke>",
        # Unclosed parameter inside an otherwise closed invoke.
        '<｜DSML｜invoke name="bash">\n'
        '<｜DSML｜parameter name="command" string="true">ls -la\n'
        "</｜DSML｜invoke>",
        # Plain reasoning text without any DSML markup.
        "让我想想，应该先列出目录。",
        "",
        None,
    ],
)
def test_parse_skips_malformed_or_absent_blocks(text):
    assert parse_dsml_tool_calls(text) == []


def test_parse_keeps_valid_invoke_when_sibling_is_malformed():
    text = (
        DSML_SINGLE
        + "\n"
        + '<｜DSML｜invoke name="bash">\n'
        + '<｜DSML｜parameter name="command" string="true">broken\n'
        + "</｜DSML｜invoke>"
    )
    calls = parse_dsml_tool_calls(text)

    assert len(calls) == 1
    assert calls[0].arguments == {"command": "ls -la"}


def test_parse_never_raises_on_pathological_input():
    assert parse_dsml_tool_calls("<｜DSML｜" * 500) == []


# ── Response-level recovery ───────────────────────────────────


def test_recover_fills_tool_calls_and_cleans_thinking():
    response = LLMResponse(
        content="",
        thinking=f"先确认目录。\n{DSML_SINGLE}\n马上执行。",
        finish_reason="stop",
    )

    names = recover_dsml_tool_calls(response)

    assert names == ["bash"]
    assert response.finish_reason == "tool_calls"
    assert response.tool_calls is not None and len(response.tool_calls) == 1
    call = response.tool_calls[0]
    assert call.id.startswith("call_")
    assert call.type == "function"
    assert call.function.name == "bash"
    assert call.function.arguments == {"command": "ls -la"}
    # Parsed DSML markup is removed; surrounding reasoning text is kept.
    assert response.thinking is not None
    assert "DSML" not in response.thinking
    assert "先确认目录。" in response.thinking
    assert "马上执行。" in response.thinking


def test_recover_multiple_invokes_generate_unique_ids():
    response = LLMResponse(content="", thinking=DSML_MULTI, finish_reason="stop")

    names = recover_dsml_tool_calls(response)

    assert names == ["bash", "read_file"]
    ids = [call.id for call in response.tool_calls or []]
    assert len(ids) == len(set(ids)) == 2
    assert all(call.id.startswith("call_") for call in response.tool_calls or [])


def test_recover_from_content_when_thinking_has_no_dsml():
    response = LLMResponse(content=DSML_SINGLE, thinking=None, finish_reason="stop")

    names = recover_dsml_tool_calls(response)

    assert names == ["bash"]
    assert response.tool_calls[0].function.arguments == {"command": "ls -la"}
    assert response.content == ""


def test_recover_prefers_thinking_over_content():
    response = LLMResponse(
        content='<｜DSML｜invoke name="read_file">\n'
        '<｜DSML｜parameter name="path" string="true">/x</｜DSML｜parameter>\n'
        "</｜DSML｜invoke>",
        thinking=DSML_SINGLE,
        finish_reason="stop",
    )

    names = recover_dsml_tool_calls(response)

    assert names == ["bash"]
    # Content is untouched when thinking already yielded valid calls.
    assert "read_file" in response.content


def test_recover_leaves_response_untouched_without_valid_dsml():
    response = LLMResponse(
        content="",
        thinking='<｜DSML｜invoke name="bash">\n<｜DSML｜parameter name="command" string="true">ls\n',
        finish_reason="stop",
    )

    assert recover_dsml_tool_calls(response) == []
    assert response.tool_calls is None
    assert response.finish_reason == "stop"
    assert "DSML" in (response.thinking or "")


# ── Hook-level gating (HookManager + DsmlToolCallRecoveryHook) ──


async def _fire(hook: DsmlToolCallRecoveryHook, response: LLMResponse) -> None:
    mgr = HookManager([hook])
    await mgr.fire_llm_response(response=response)


@pytest.mark.asyncio
async def test_hook_recovers_sensenova_response_in_place():
    response = LLMResponse(
        content="",
        thinking=f"思考一下。\n{DSML_SINGLE}",
        finish_reason="stop",
        provider_response_id="chatcmpl-test",
    )
    hook = DsmlToolCallRecoveryHook(model_getter=lambda: "sensenova-flash-284b-vision-v16")

    await _fire(hook, response)

    assert response.finish_reason == "tool_calls"
    assert response.tool_calls is not None and len(response.tool_calls) == 1
    assert response.tool_calls[0].id.startswith("call_")
    assert response.tool_calls[0].function.name == "bash"
    assert response.tool_calls[0].function.arguments == {"command": "ls -la"}
    assert "DSML" not in (response.thinking or "")
    assert "思考一下。" in (response.thinking or "")


@pytest.mark.asyncio
@pytest.mark.parametrize("fields", [
    {"finish_reason": "length"},
    {"finish_reason": "max_tokens"},
    {"finish_reason": "tool_argument_limit"},
    {"finish_reason": "provider_stale"},
    {"finish_reason": "content_filter"},
    {"truncated_tool_calls": [{"name": "bash"}]},
    {"oversized_tool_calls": [{"name": "write_file", "arguments_len": 10000}]},
    {"stream_dropped_mid_tool": True},
])
async def test_hook_preserves_provider_failure_and_truncation(fields):
    response = LLMResponse(**{
        "content": "", "thinking": DSML_SINGLE, "finish_reason": "stop", **fields,
    })
    original = response.model_copy(deep=True)
    await _fire(DsmlToolCallRecoveryHook(model_getter=lambda: "sensenova-test"), response)
    assert response == original


@pytest.mark.asyncio
async def test_hook_ignores_non_sensenova_model():
    response = LLMResponse(content="", thinking=DSML_SINGLE, finish_reason="stop")
    hook = DsmlToolCallRecoveryHook(model_getter=lambda: "deepseek-v4")

    await _fire(hook, response)

    assert response.tool_calls is None
    assert response.finish_reason == "stop"
    assert response.thinking == DSML_SINGLE


@pytest.mark.asyncio
async def test_hook_ignores_response_with_tool_calls_or_content():
    hook = DsmlToolCallRecoveryHook(model_getter=lambda: "sensenova-flash-284b-vision-v16")

    with_tools = LLMResponse(
        content="",
        thinking=DSML_SINGLE,
        tool_calls=[ToolCall(id="t0", type="function",
                             function=FunctionCall(name="echo", arguments={"text": "x"}))],
        finish_reason="tool_calls",
    )
    await _fire(hook, with_tools)
    assert [c.id for c in with_tools.tool_calls] == ["t0"]
    assert with_tools.thinking == DSML_SINGLE

    with_content = LLMResponse(content="正常答复", thinking=DSML_SINGLE, finish_reason="stop")
    await _fire(hook, with_content)
    assert with_content.tool_calls is None
    assert with_content.thinking == DSML_SINGLE


@pytest.mark.asyncio
async def test_hook_leaves_malformed_dsml_untouched_and_never_raises():
    hook = DsmlToolCallRecoveryHook(model_getter=lambda: "sensenova-flash-284b-vision-v16")

    malformed = LLMResponse(
        content="",
        thinking='<｜DSML｜invoke name="bash">\n<｜DSML｜parameter name="command" string="true">ls\n',
        finish_reason="stop",
    )
    await _fire(hook, malformed)
    assert malformed.tool_calls is None
    assert malformed.finish_reason == "stop"

    garbage = LLMResponse(content="", thinking="<｜DSML｜" * 100, finish_reason="stop")
    await _fire(hook, garbage)
    assert garbage.tool_calls is None


@pytest.mark.asyncio
async def test_hook_without_model_source_is_inert():
    """config.yaml-loaded hooks (no-arg construction) never match the gate."""
    response = LLMResponse(content="", thinking=DSML_SINGLE, finish_reason="stop")
    hook = DsmlToolCallRecoveryHook()

    await _fire(hook, response)

    assert response.tool_calls is None
    assert response.thinking == DSML_SINGLE


@pytest.mark.asyncio
async def test_hook_reads_model_from_response_field_when_present():
    class ResponseWithModel(LLMResponse):
        model: str = ""

    response = ResponseWithModel(
        content="", thinking=DSML_SINGLE, finish_reason="stop",
        model="sensenova-flash-284b-vision-v16",
    )
    hook = DsmlToolCallRecoveryHook()

    await _fire(hook, response)

    assert response.tool_calls is not None
    assert response.tool_calls[0].function.name == "bash"


# ── End-to-end loop integration ───────────────────────────────


class CountingEchoTool(Tool):
    def __init__(self):
        self.calls: list[str] = []

    @property
    def name(self):
        return "echo"

    @property
    def description(self):
        return "Echoes text back"

    @property
    def parameters(self):
        return {"type": "object", "properties": {"text": {"type": "string"}}}

    async def execute(self, text: str = ""):
        self.calls.append(text)
        return ToolResult(success=True, content=f"echo:{text}")


class MockLLM:
    """Deterministic LLM that replays pre-configured responses in order."""

    def __init__(self, responses: list[LLMResponse], model: str = ""):
        self._responses = list(responses)
        self._idx = 0
        self.model = model

    async def generate_stream(self, messages, tools=None, **_):
        resp = self._responses[self._idx]
        self._idx += 1
        if resp.thinking:
            yield StreamEvent(type="thinking", delta=resp.thinking)
        if resp.content:
            yield StreamEvent(type="text", delta=resp.content)
        yield StreamEvent(
            type="finish",
            finish_reason=resp.finish_reason,
            usage=resp.usage,
            tool_calls=resp.tool_calls,
        )


def _msgs():
    return [
        Message(role="system", content="sys"),
        Message(role="user", content="hi"),
    ]


async def _collect(gen) -> list:
    return [event async for event in gen]


def _echo_call(text: str) -> ToolCall:
    return ToolCall(
        id="t0",
        type="function",
        function=FunctionCall(name="echo", arguments={"text": text}),
    )


_DSML_ECHO = (
    "<｜DSML｜tool_calls>\n"
    '<｜DSML｜invoke name="echo">\n'
    '<｜DSML｜parameter name="text" string="true">hello-dsml</｜DSML｜parameter>\n'
    "</｜DSML｜invoke>\n"
    "</｜DSML｜tool_calls>"
)


def _scripted_responses(dsml_response: LLMResponse) -> list[LLMResponse]:
    return [
        # Step 1: a normal visible tool call so visible_tool_call_total > 0,
        # which is the precondition of the empty-final-answer retry path.
        LLMResponse(content="", tool_calls=[_echo_call("first")], finish_reason="tool"),
        # Step 2: the channel-misrouted response under test.
        dsml_response,
        # Step 3: the final answer.
        LLMResponse(content="结论：完成。", finish_reason="stop"),
    ]


@pytest.mark.asyncio
async def test_loop_recovers_sensenova_dsml_into_tool_execution():
    echo = CountingEchoTool()
    llm = MockLLM(
        _scripted_responses(
            LLMResponse(content="", thinking=_DSML_ECHO, finish_reason="stop")
        ),
        model="sensenova-flash-284b-vision-v16",
    )

    events = await _collect(
        run_agent_loop(
            llm=llm,
            messages=_msgs(),
            tools={"echo": echo},
            max_steps=6,
        )
    )

    # The recovered call went through the normal tool execution path …
    assert echo.calls == ["first", "hello-dsml"]
    tool_results = [e for e in events if isinstance(e, ToolCallResult)]
    assert any("echo:hello-dsml" in getattr(e, "content", "") for e in tool_results)
    # … instead of the empty-final-answer retry/error path.
    injected = [e for e in events if isinstance(e, InjectedMessageEvent)]
    assert not any("produced no visible final answer" in e.content for e in injected)
    done = [e for e in events if isinstance(e, DoneEvent)]
    assert done[-1].stop_reason == StopReason.END_TURN
    assert done[-1].final_content == "结论：完成。"


@pytest.mark.asyncio
async def test_loop_ignores_dsml_for_non_sensenova_model():
    echo = CountingEchoTool()
    llm = MockLLM(
        _scripted_responses(
            LLMResponse(content="", thinking=_DSML_ECHO, finish_reason="stop")
        ),
        model="deepseek-v4",
    )

    events = await _collect(
        run_agent_loop(
            llm=llm,
            messages=_msgs(),
            tools={"echo": echo},
            max_steps=6,
        )
    )

    # Behavior is unchanged: the DSML text is not executed and the existing
    # empty-final-answer retry fires instead.
    assert echo.calls == ["first"]
    injected = [e for e in events if isinstance(e, InjectedMessageEvent)]
    assert any("produced no visible final answer" in e.content for e in injected)
    done = [e for e in events if isinstance(e, DoneEvent)]
    assert done[-1].final_content == "结论：完成。"


@pytest.mark.asyncio
async def test_loop_falls_back_to_retry_when_dsml_is_malformed():
    echo = CountingEchoTool()
    llm = MockLLM(
        _scripted_responses(
            LLMResponse(
                content="",
                thinking='<｜DSML｜invoke name="echo">\n'
                '<｜DSML｜parameter name="text" string="true">never-closed\n',
                finish_reason="stop",
            )
        ),
        model="sensenova-flash-284b-vision-v16",
    )

    events = await _collect(
        run_agent_loop(
            llm=llm,
            messages=_msgs(),
            tools={"echo": echo},
            max_steps=6,
        )
    )

    assert echo.calls == ["first"]
    injected = [e for e in events if isinstance(e, InjectedMessageEvent)]
    assert any("produced no visible final answer" in e.content for e in injected)
    done = [e for e in events if isinstance(e, DoneEvent)]
    assert done[-1].final_content == "结论：完成。"


@pytest.mark.asyncio
async def test_loop_untouched_when_sensenova_returns_normal_tool_calls():
    echo = CountingEchoTool()
    llm = MockLLM(
        [
            LLMResponse(
                content="",
                tool_calls=[_echo_call("organic")],
                finish_reason="tool_calls",
            ),
            LLMResponse(content="done", finish_reason="stop"),
        ],
        model="sensenova-flash-284b-vision-v16",
    )

    events = await _collect(
        run_agent_loop(
            llm=llm,
            messages=_msgs(),
            tools={"echo": echo},
            max_steps=4,
        )
    )

    assert echo.calls == ["organic"]
    done = [e for e in events if isinstance(e, DoneEvent)]
    assert done[-1].final_content == "done"


@pytest.mark.asyncio
async def test_user_hooks_observe_the_recovered_response():
    """The built-in recovery hook is registered ahead of user hooks."""

    observed: list[LLMResponse] = []

    class Observer:
        async def on_llm_response(self, *, response):
            observed.append(response.model_copy(deep=True))

    echo = CountingEchoTool()
    llm = MockLLM(
        _scripted_responses(
            LLMResponse(content="", thinking=_DSML_ECHO, finish_reason="stop")
        ),
        model="sensenova-flash-284b-vision-v16",
    )

    events = await _collect(
        run_agent_loop(
            llm=llm,
            messages=_msgs(),
            tools={"echo": echo},
            max_steps=6,
            hooks=[Observer()],
        )
    )

    assert echo.calls == ["first", "hello-dsml"]
    # The second observed response already carries the recovered tool call.
    assert len(observed) >= 2
    assert observed[1].tool_calls is not None
    assert observed[1].tool_calls[0].function.name == "echo"
    done = [e for e in events if isinstance(e, DoneEvent)]
    assert done[-1].final_content == "结论：完成。"


_TEXT_CALL = _DSML_ECHO.replace("tool_calls>", "calls>").replace("｜calls>", "｜call>", 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("delimiter", ["｜", "|"])
@pytest.mark.parametrize("prompt,markup", [
    ("hi", _TEXT_CALL),
    ("hi", _TEXT_CALL.replace("\n", "")),
    ("hi", _DSML_ECHO.replace("\n", "")),
    ("hi", _DSML_ECHO.replace("tool_calls", "function_calls")),
    ("hi", _DSML_ECHO.replace("tool_calls", "function_calls").replace("\n", "")),
    ("hi", '<｜DSML｜function_calls><｜DSML｜invoke name="unknown"/><｜DSML｜invoke name="echo"/></｜DSML｜function_calls>'),
    ("hi", _DSML_ECHO + _DSML_ECHO),
    ("hi", "1. " + _DSML_ECHO.replace("\n", "")),
    ("hi", "- " + _DSML_ECHO),
    ("hi", '<｜DSML｜invoke name="echo"/> <｜DSML｜invoke name="echo"/>'),
    ("hi", '<｜DSML｜invoke name="echo">\n</｜DSML｜invoke>'),
    ("hi", '<｜DSML｜calls><｜DSML｜invoke name="echo" /></｜DSML｜calls>'),
    ("刚才怎么吐 DSML 了，帮我继续跑测试", _TEXT_CALL),
    ("The DSML example failed. Continue testing.", _TEXT_CALL),
], ids=["multiline", "inline-call", "inline-tool-calls", "function", "inline-function", "mixed", "adjacent",
        "ordered", "bullet", "bare-pair",
        "empty", "self-closing", "mention", "failed-example"])
async def test_text_call_regenerates_only_through_structured_tools(delimiter, prompt, markup):
    text = "Next step.\n" + markup.replace("｜", delimiter)
    echo = CountingEchoTool()
    messages = _msgs()
    messages[-1].content = prompt

    class SplitStream(MockLLM):
        async def generate_stream(self, messages, **kwargs):
            if self._idx == 0:
                for char in text:
                    yield StreamEvent(type="text", delta=char)
                yield StreamEvent(type="finish", finish_reason="stop", usage=TokenUsage(prompt_tokens=42))
                self._idx += 1
                return
            if self._idx == 1:
                assert [m.role for m in messages[-3:]] == ["user", "assistant", "user"]
                assert messages[-2].usage.prompt_tokens == 42
                assert messages[-1].source == "runtime"
                assert messages[-3].content == prompt
                assert all("DSML" not in m.content and "hello-dsml" not in m.content for m in messages[-2:])
            async for event in super().generate_stream(messages, **kwargs):
                yield event

    llm = SplitStream([
        None,
        LLMResponse(content="", tool_calls=[_echo_call("structured")], finish_reason="tool_calls"),
        LLMResponse(content="done", finish_reason="stop"),
    ])
    events = await _collect(run_agent_loop(llm=llm, messages=messages, tools={"echo": echo}, max_steps=4))
    assert echo.calls == ["structured"]
    assert all("DSML" not in e.content for e in events if isinstance(e, LLMOutputEvent))
    assert sum(isinstance(e, InjectedMessageEvent) and e.kind == "output_recovery" for e in events) == 1
    assert "".join(e.content for e in events if isinstance(e, ContentEvent)) == "Next step.\ndone"
    assert events[-1].final_content == "done"


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["repeat", "mixed", "adjacent", "list", "corrected"])
async def test_delegated_text_call_requires_structured_recovery(tmp_path, outcome):
    from box_agent.tools.file.read_tool import ReadTool
    from box_agent.tools.sub_agent_tool import SubAgentTool

    (tmp_path / "input.txt").write_text("verified evidence")
    markup = _DSML_ECHO.replace("echo", "read_file").replace('name="text"', 'name="path"')
    malformed = LLMResponse(content=markup, finish_reason="stop")
    responses = [malformed]
    corrected = outcome == "corrected"
    if corrected:
        responses.extend([
            LLMResponse(content="", finish_reason="tool_calls", tool_calls=[
                ToolCall(id="read", type="function",
                         function=FunctionCall(name="read_file", arguments={"path": "input.txt"})),
            ]),
            LLMResponse(content="Verified.", finish_reason="stop"),
        ])
    else:
        if outcome == "mixed":
            unknown = '<｜DSML｜invoke name="unknown"><｜DSML｜parameter name="x">1</｜DSML｜parameter></｜DSML｜invoke>'
            markup = markup.replace("tool_calls", "function_calls").replace("\n", "")
            markup = markup.replace("<｜DSML｜invoke", unknown + "<｜DSML｜invoke")
        elif outcome == "adjacent":
            markup += markup
        elif outcome == "list":
            markup = '10. ~~~xml\n    <｜DSML｜invoke name="read_file"/>\n    ~~~\n' + markup
        responses.append(LLMResponse(content="One item pending.\n" + markup, finish_reason="stop"))
    llm = MockLLM(responses)
    child = SubAgentTool(llm=llm, parent_tools={"read_file": ReadTool(str(tmp_path))},
                         workspace_dir=str(tmp_path), thinking_enabled=True)
    result = await child.execute(task="Review input.txt")
    assert llm._idx == len(responses)
    assert result.raw_output["tool_calls"] == int(corrected)
    if corrected:
        assert result.success and result.content == "Verified."
    else:
        assert not result.success
        assert result.raw_output["error_code"] == "INCOMPLETE_CHILD_HANDOFF"
        assert result.raw_output["stop_reason"] != "end_turn"
        assert "One item pending." in result.raw_output["partial_answer"]
        assert "没有执行" in result.error and "hello-dsml" not in result.error


@pytest.mark.asyncio
@pytest.mark.parametrize("prefix", ["", "1. ", "- ", "  10) "])
@pytest.mark.parametrize("repeat", [True, False])
async def test_child_recovery_when_sibling_spends_last_tool_call(tmp_path, prefix, repeat):
    from box_agent.tools.base import ToolInvocationContext
    from box_agent.tools.delegated_budget import BudgetCharge, DelegatedBudget
    from box_agent.tools.file.read_tool import ReadTool
    from box_agent.tools.sub_agent_tool import SubAgentTool

    quota = DelegatedBudget(1)
    markup = _DSML_ECHO.replace("echo", "read_file").replace("\n", "")
    requests = []

    class Provider(MockLLM):
        async def generate_stream(self, messages, tools=None, **kwargs):
            requests.append(bool(tools))
            if len(requests) == 1:
                assert BudgetCharge().reserve((quota,))
                text = prefix + markup
            else:
                assert any("printed a tool invocation" in str(m.content) for m in messages)
                text = "Partial finding." + ("\n" + prefix + markup if repeat else "")
            for char in text:
                yield StreamEvent(type="text", delta=char)
            yield StreamEvent(type="finish", finish_reason="stop")

    child = SubAgentTool(llm=Provider([]), parent_tools={"read_file": ReadTool(str(tmp_path))},
                         workspace_dir=str(tmp_path), thinking_enabled=True)
    result = await child.execute(task="Review input.txt", _context=ToolInvocationContext(child_budgets=(quota,)))
    assert requests == [True, False]
    assert quota.used == 1 and result.raw_output["tool_calls"] == 0
    if repeat:
        assert not result.success and result.raw_output["error_code"] == "INCOMPLETE_CHILD_HANDOFF"
        assert "Partial finding." in result.raw_output["partial_answer"]
        assert "DSML" not in result.error and "hello-dsml" not in result.error
    else:
        assert result.success and result.content == "Partial finding."


@pytest.mark.asyncio
async def test_supplement_after_repeated_unexecuted_text_call_keeps_original_task():
    from box_agent.acp.message_display import MessageDisplay
    from box_agent.injections import InjectionManager
    from box_agent.loop_guards import format_injected_message

    echo, queue, display = CountingEchoTool(), InjectionManager(), MessageDisplay()
    text = _TEXT_CALL.replace("</｜DSML｜invoke>", '<｜DSML｜invoke name="echo">')
    llm = MockLLM([LLMResponse(content=text, finish_reason="stop")] * 2 + [
        LLMResponse(content="Resolved.", finish_reason="stop"),
    ])
    messages, ids = _msgs(), []
    async for event in run_agent_loop(
        llm=llm, messages=messages, tools={"echo": echo}, max_steps=5, inject_queue=queue,
    ):
        meta = display.observe(event)
        if isinstance(event, LLMOutputEvent):
            ids.append(meta["messageId"])
            if event.step == 2:
                queue.submit("Next question")
    assert len(ids) == 3 and not echo.calls
    assert [m.content for m in messages if m.role == "user"][-1] == format_injected_message("Next question")
    assert display.receipt(completed=True, duration_ms=1)["finalMessageIds"] == ids[-1:]


@pytest.mark.asyncio
@pytest.mark.parametrize("steps,tool_limit,expected", [(1, None, 1), (4, 0, 1), (4, None, 2)])
async def test_repeated_malformed_text_calls_are_unverified_and_never_run(steps, tool_limit, expected):
    errors = []

    class Observer:
        async def on_error(self, *, message, is_fatal, exception):
            errors.append((message, is_fatal, exception))

    echo = CountingEchoTool()
    text = _TEXT_CALL.replace("</｜DSML｜invoke>", '<｜DSML｜invoke name="echo">')
    llm = MockLLM([LLMResponse(content=text, finish_reason="stop")] * expected)
    messages = _msgs()
    events = await _collect(run_agent_loop(
        llm=llm, messages=messages, tools={"echo": echo}, max_steps=steps, max_tool_calls=tool_limit,
        hooks=[Observer()],
    ))
    assert errors == [(next(e.message for e in events if isinstance(e, ErrorEvent)), False, None)]
    assert not echo.calls and llm._idx == expected
    assert sum(isinstance(e, InjectedMessageEvent) and e.kind == "output_recovery" for e in events) == expected - 1
    assert any(isinstance(e, ErrorEvent) and not e.is_fatal and e.error_code == "COMPLETION_GATE_UNSATISFIED"
               for e in events)
    assert "没有执行" in events[-1].final_content
    assert not any("DSML" in str(m.content) for m in messages)
    assert all("DSML" not in e.content for e in events if isinstance(e, (ContentEvent, LLMOutputEvent)))
    assert [e.content for e in events if isinstance(e, LLMOutputEvent)][-1] == events[-1].final_content


@pytest.mark.asyncio
@pytest.mark.parametrize("text", [
    "~~~xml\n" + _TEXT_CALL + "\n~~~", "```xml\n" + _TEXT_CALL + "\n```",
    "\n".join("> " + line for line in _TEXT_CALL.splitlines()),
    "\n".join("    " + line for line in _TEXT_CALL.splitlines()),
    '<｜DSML｜invoke name="echo">',
    '<｜DSML｜invoke name="unknown"/>',
    '> <｜DSML｜call><｜DSML｜invoke name="echo"/>',
    '~~~xml\n<｜DSML｜call><｜DSML｜invoke name="echo"/>\n~~~',
    '`<｜DSML｜invoke name="echo"/>`',
    '1. ```xml\n   - <｜DSML｜invoke name="echo"/>\n   ```',
    '- <｜DSML｜invoke name="unknown"/>',
    _TEXT_CALL.replace("echo", "unknown"),
    _DSML_ECHO.replace("echo", "unknown").replace("hello-dsml", '<｜DSML｜invoke name="echo"/>'),
    "See `<｜DSML｜invoke name=\"echo\">`.", "x < y <|D",
])
async def test_quoted_or_unoffered_text_is_unchanged(text):
    llm = MockLLM([LLMResponse(content=text, finish_reason="stop")])
    events = await _collect(run_agent_loop(llm=llm, messages=_msgs(), tools={"echo": CountingEchoTool()}))
    assert events[-1].final_content == text
    assert "".join(e.content for e in events if isinstance(e, ContentEvent)) == text
    assert not any(isinstance(e, InjectedMessageEvent) and e.kind == "output_recovery" for e in events)


@pytest.mark.asyncio
@pytest.mark.parametrize("native,prompt", [
    (True, "hi"),
    (False, "Show me a DSML example."),
    (False, "请给我一个 DSML 调用示例。"),
    (False, "請展示 DSML 範例。"),
    (False, "DSML の例を見せてください。"),
])
async def test_text_call_does_not_replace_native_calls_or_explicit_dsml_examples(native, prompt):
    echo = CountingEchoTool()
    messages = _msgs()
    messages[-1].content = prompt
    llm = MockLLM([
        LLMResponse(content=_TEXT_CALL, tool_calls=[_echo_call("native")] if native else None, finish_reason="stop"),
        LLMResponse(content="done", finish_reason="stop"),
    ])
    events = await _collect(run_agent_loop(llm=llm, messages=messages, tools={"echo": echo}))
    assert echo.calls == (["native"] if native else [])
    assert events[-1].final_content == ("done" if native else _TEXT_CALL)
    assert not any(isinstance(e, InjectedMessageEvent) and e.kind == "output_recovery" for e in events)


@pytest.mark.asyncio
@pytest.mark.parametrize("prefix", [
    'Example:\n~~~\n<｜DSML｜invoke name="echo"/>\n~~~\nVerified the input.\n',
    '10. ~~~xml\n    <｜DSML｜invoke name="echo"/>\n    ~~~\nVerified the input.\n',
    '10. ~~~xml\n\t<｜DSML｜invoke name="echo"/>\n\t~~~\n',
    '10. ~~~xml\n    <｜DSML｜invoke name="echo"/>\n\n',
    '1. ```xml\n   <｜DSML｜invoke name="echo"/>\nVerified.\n',
    '1. Example\n   ```xml\n   <｜DSML｜invoke name="echo"/>\n\n',
    '10. Example\n\n    ~~~xml\n    <｜DSML｜invoke name="echo"/>\n    ~~~\n',
    '  123) ```xml\r\n       <｜DSML｜invoke name="echo"/>\r\n        ```\r\n',
])
async def test_recovery_preserves_a_quoted_example_before_the_actual_text_call(prefix):
    from box_agent.loop_guards import DsmlStreamGuard

    guard = DsmlStreamGuard()
    assert "".join(guard.feed(c) for c in prefix) == prefix
    assert "".join(guard.feed(c) for c in _TEXT_CALL) == ""
    llm = MockLLM([
        LLMResponse(content=prefix + _TEXT_CALL, finish_reason="stop"),
        LLMResponse(content="done", finish_reason="stop"),
    ])
    messages = _msgs()
    echo = CountingEchoTool()
    events = await _collect(run_agent_loop(llm=llm, messages=messages, tools={"echo": echo}))
    assert not echo.calls
    assert "".join(e.content for e in events if isinstance(e, ContentEvent)) == prefix + "done"
    assert [e.content for e in events if isinstance(e, LLMOutputEvent)] == [prefix, "done"]
    assert messages[2].content.startswith(prefix) and "hello-dsml" not in messages[2].content


@pytest.mark.asyncio
@pytest.mark.parametrize("first", [
    "See <｜DSML｜invoke here.", "> <|DSML|invoke", "<｜DSML｜ is a marker.",
    '```xml\n- ```\n<｜DSML｜invoke name="echo"/>\n```',
    '- ```xml\n  <｜DSML｜invoke name="echo"/>\n  ```', '1. ~~~xml\n   <|DSML|invoke name="echo"/>\n   ~~~',
    '~~~xml\n<｜DSML｜invoke name="echo"/>\n~~~', '```xml\r\n<|DSML|invoke name="echo"/>\r\n```',
])
async def test_quoted_dsml_streams_before_finish(first):
    seen = []
    before_finish = []

    class Stream(MockLLM):
        async def generate_stream(self, messages, **kwargs):
            for char in first:
                yield StreamEvent(type="text", delta=char)
            yield StreamEvent(type="text", delta="\nMore text.")
            yield StreamEvent(type="activity", activity={"phase": "checkpoint"})
            yield StreamEvent(type="finish", finish_reason="stop")

    async for event in run_agent_loop(llm=Stream([]), messages=_msgs(), tools={"echo": CountingEchoTool()}):
        if isinstance(event, ContentEvent):
            seen.append(event.content)
        if isinstance(event, LLMActivityEvent) and event.payload.get("phase") == "checkpoint":
            before_finish.append("".join(seen))
    assert before_finish == [first + "\nMore text."]
    assert "".join(seen) == before_finish[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("suffix,expected", [("<", "<"), (_TEXT_CALL, "")])
async def test_interrupted_stream_releases_pending_prose_once(suffix, expected):
    from box_agent.retry import StreamInterrupted

    class Stream(MockLLM):
        async def generate_stream(self, messages, **kwargs):
            yield StreamEvent(type="text", delta="Result:\n" + suffix)
            raise StreamInterrupted(ConnectionError(), partial_text="Result:\n" + suffix)

    messages, echo = _msgs(), CountingEchoTool()
    events = await _collect(run_agent_loop(
        llm=Stream([]), messages=messages, tools={"echo": echo}, max_steps=1,
    ))
    assert "".join(e.content for e in events if isinstance(e, ContentEvent)) == "Result:\n" + expected
    assert messages[2].content == "Result:\n" + expected
    assert not echo.calls


@pytest.mark.asyncio
@pytest.mark.parametrize("prefix,suffix", [
    ("Before.\n", "\nAfter."),
    ("```inline```\n", "\nAfter."),
    ("Before.\n", '\nAfter.\n```xml\n<｜DSML｜invoke name="echo"/>\n```'),
    ("Before.\n", "\nBetween.\n" + _DSML_ECHO + "\nAfter."),
])
@pytest.mark.parametrize("markup", [
    _DSML_ECHO,
    _DSML_ECHO.removesuffix("\n</｜DSML｜tool_calls>"),
    _DSML_ECHO.replace("</｜DSML｜invoke>", ""),
], ids=["complete", "no-wrapper-end", "no-invoke-end"])
async def test_recovery_preserves_prose_after_a_closed_text_call(prefix, suffix, markup):
    text = prefix + markup + suffix
    expected = prefix + suffix.replace(_DSML_ECHO, "")
    messages, echo = _msgs(), CountingEchoTool()
    llm = MockLLM([LLMResponse(content=text, finish_reason="stop"),
                   LLMResponse(content="Done.", finish_reason="stop")])
    events = await _collect(run_agent_loop(llm=llm, messages=messages, tools={"echo": echo}))
    assert not echo.calls
    assert [e.content for e in events if isinstance(e, LLMOutputEvent)] == [expected, "Done."]
    assert "".join(e.content for e in events if isinstance(e, ContentEvent)) == expected + "Done."
    assert messages[2].content.startswith(expected)
    assert "hello-dsml" not in messages[2].content


@pytest.mark.asyncio
@pytest.mark.parametrize("retry", [False, True])
@pytest.mark.parametrize("second", ["", '\n<｜DSML｜parameter name="more">ignored</｜DSML｜parameter>'])
async def test_closed_parameters_preserve_independent_answer_without_outer_tags(retry, second):
    markup = _DSML_ECHO.split("\n</｜DSML｜invoke>")[0] + second
    suffix = "\n\nVerified finding.\n```python\nprint(42)\n```"
    expected = "Before.\n" + suffix

    class Provider(MockLLM):
        async def generate_stream(self, messages, **kwargs):
            if self._idx:
                assert messages[-2].content.startswith(expected)
            async for event in super().generate_stream(messages, **kwargs):
                yield event

    llm = Provider([LLMResponse(content="Before.\n" + markup + suffix, finish_reason="stop"),
                    LLMResponse(content="Done.", finish_reason="stop")])
    messages, echo = _msgs(), CountingEchoTool()
    events = await _collect(run_agent_loop(
        llm=llm, messages=messages, tools={"echo": echo}, max_steps=2 if retry else 1,
    ))
    assert not echo.calls and llm._idx == 1 + int(retry)
    streamed = "".join(e.content for e in events if isinstance(e, ContentEvent))
    snapshot = next(e.content for e in events if isinstance(e, LLMOutputEvent))
    for content in (streamed, snapshot, messages[2].content):
        assert content.startswith(expected)
        assert "DSML" not in content and "ignored" not in content
    saved = expected + "\n\n工具调用被写成了正文，这一步没有执行。"
    assert messages[2].content == saved
    assert streamed == (expected + "Done." if retry else saved)
    assert snapshot == (expected if retry else saved)
    assert events[-1].final_content == ("Done." if retry else saved)


@pytest.mark.asyncio
async def test_completion_repair_after_two_text_calls_does_not_report_unverified():
    from box_agent.tools.completion_checks import CompletionIssue

    class CheckedEcho(CountingEchoTool):
        async def create_completion_gate(self, context):
            return self

        async def check(self):
            if not self.calls:
                return CompletionIssue("PENDING", "Call echo to verify.")

    echo = CheckedEcho()
    llm = MockLLM([
        LLMResponse(content=_DSML_ECHO, finish_reason="stop"),
        LLMResponse(content=_DSML_ECHO, finish_reason="stop"),
        LLMResponse(content="", tool_calls=[_echo_call("structured")], finish_reason="tool_calls"),
        LLMResponse(content="Verified.", finish_reason="stop"),
    ])
    events = await _collect(run_agent_loop(llm=llm, messages=_msgs(), tools={"echo": echo}, max_steps=5))
    assert echo.calls == ["structured"]
    assert events[-1].stop_reason == StopReason.END_TURN and events[-1].final_content == "Verified."
    assert not any(isinstance(e, ErrorEvent) and e.error_code == "COMPLETION_GATE_UNSATISFIED" for e in events)


@pytest.mark.asyncio
async def test_usage_for_removed_dsml_does_not_compact_verified_tool_history():
    from box_agent.events import SummarizationEvent
    from box_agent.kernel import context_engine

    class Provider(MockLLM):
        provider = "openai"

        def estimate_text_tokens(self, text):
            return (len(text.encode()) + 1) // 2

        async def generate_stream(self, messages, tools=None, **kwargs):
            if self._idx == 0:
                prompt = context_engine._fallback_context_estimate(messages, {t.name: t for t in tools}, llm=self)
                output = self.estimate_text_tokens(body)
                self._responses[0].usage = TokenUsage(
                    prompt_tokens=prompt, completion_tokens=output, total_tokens=prompt + output,
                )
            else:
                assert kwargs.get("call_kind") != "context_summary"
                assert any(m.role == "tool" and m.content == "verified result" for m in messages)
                assert messages[-2].usage.completion_tokens > 6_000
                assert "DSML" not in messages[-2].content
            async for event in super().generate_stream(messages, tools, **kwargs):
                yield event

    call = _echo_call("first")
    messages = [*_msgs(), Message(role="assistant", content="", tool_calls=[call]),
                Message(role="tool", tool_call_id=call.id, name="echo", content="verified result")]
    body = _DSML_ECHO.replace("hello-dsml", "x" * 14_000)
    llm = Provider([LLMResponse(content=body, finish_reason="stop"),
                    LLMResponse(content="Done.", finish_reason="stop")], model="test")
    echo = CountingEchoTool()
    events = await _collect(run_agent_loop(
        llm=llm, messages=messages, tools={"echo": echo}, token_limit=6_000, max_steps=2,
    ))
    assert not any(isinstance(e, SummarizationEvent) for e in events)
    assert events[-1].final_content == "Done." and llm._idx == 2 and not echo.calls


@pytest.mark.asyncio
async def test_cancelled_text_call_never_retries():
    echo = CountingEchoTool()
    llm = MockLLM([LLMResponse(content=_TEXT_CALL, finish_reason="stop")])
    events = await _collect(run_agent_loop(
        llm=llm, messages=_msgs(), tools={"echo": echo}, is_cancelled=lambda: llm._idx > 0,
    ))
    assert not echo.calls and llm._idx == 1
    assert events[-1].stop_reason == StopReason.CANCELLED
    assert not any(isinstance(e, InjectedMessageEvent) and e.kind == "output_recovery" for e in events)
