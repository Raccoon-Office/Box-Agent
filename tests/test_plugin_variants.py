"""A local comparison consumes one explicit grant, tied to its turn and card."""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from box_agent.schema import Message
from box_agent.tools.plugin_variants import (
    VARIANTS, VariantTurn, launch_variants, offer_variants, saved_variants, supported, variant_scope,
)
from box_agent.tools.sub_agent_tool import SubAgentTool


def settings(count=2, **changes):
    return dict({
        "plugin": "compare", "tool": "start", "version": "1", "skill": "compare", "seconds": 90, "limit": 0, "blind": True,
        "format": "auto", "items": [
            {"style": str(i), "label": "Test", "binding": {"model": "private-" + str(i)}}
            for i in range(count)
        ],
    }, **changes)


def local_tool():
    return SimpleNamespace(
        standard_plugin={"id": "compare", "version": "1", "tool": "start"}, standard_aux_pane=True,
        mcp_ui_resource_uri="ui://compare/main.html", standard_composer_skills={"compare"}, mcp_generation=1,
    )


def snapshot(ident):
    return {"toolCallId": "card", "result": {
        "_meta": {VARIANTS: {"id": ident}},
        "structuredContent": {"id": ident, "revision": 1, "access": "INTERNAL",
                              "status": "running", "brief": "Brief", "rows": []},
    }}


@pytest.mark.parametrize("invalid", [
    {"tool": ""}, {"blind": 1}, {"items": [{}]}, {"items": [{"style": "x"}] * 7}, {"seconds": 0}, {"limit": -1},
    {"items": [{"style": "x", "binding": {"routing_mode": "auto", "auto_routing": {"models": []}}}] * 2},
    {"contextTurns": True}, {"contextTurns": 11}, {"format": "other"}, {"version": " " * 100 + "1"},
    {"items": [{"style": "x"}, {"style": "z", "binding": {"autoRouting": True}}]},
])
def test_invalid_settings(invalid):
    assert not supported(settings(**invalid), ("compare",))


async def test_grant_bound_to_explicit_turn_and_isolated_from_other_requests():
    tool = local_tool()
    context = SimpleNamespace(turn_id="one")
    assert offer_variants(tool, context) is None
    parent = SubAgentTool(llm=SimpleNamespace(), parent_tools={})
    current = Message(role="user", content="current")
    messages = [
        Message(role="system", content="excluded"),
        Message(role="user", content="too old"),
        Message(role="user", content="expanded", input_facts={"blocks": [
            {"type": "text", "text": "prior"}, {"type": "image", "source": "internal"}]}),
        Message(role="user", source="runtime", content="tool descriptors"),
        Message(role="tool", content="tool secret"),
        Message(role="assistant", content="reply", thinking="excluded"),
        current, Message(role="user", source="runtime", content="not history"),
    ]
    state = SimpleNamespace(agent=SimpleNamespace(messages=messages, tools={"sub_agent": parent}))
    plan = settings(contextTurns=1)
    async with variant_scope(state, plan, ("other",), "one", AsyncMock(), current_input=current):
        assert offer_variants(tool, context) is None
    async with variant_scope(state, plan, ("compare",), "one", AsyncMock(), current_input=current):
        turn = state.variant_turn
        assert turn.history == "user: prior\nassistant: reply"
        assert offer_variants(tool, SimpleNamespace(turn_id="two")) is None
        tool.standard_plugin["version"] = "2"
        assert offer_variants(tool, context) is None
        tool.standard_plugin["version"] = "1"
        tool.standard_plugin["tool"] = "other"
        assert offer_variants(tool, context) is None
        tool.standard_plugin["tool"] = "start"
        grant = offer_variants(tool, context)
        assert "binding" not in json.dumps(grant) and "private-" not in json.dumps(grant)
        assert offer_variants(tool, context) == {"duplicate": True}
        for payload in ({"id": "wrong"}, {"tasks": ["one"]}, {"keys": ["A", "A"]}, {"tasks": ["one", ""]}):
            launch_variants(tool, "local", {"id": grant["id"], "tasks": ["one", "two"], "keys": ["B", "A"], **payload})
            assert not turn.tasks
    assert turn.closed and state.variant_turn is None and offer_variants(tool, context) is None
    async with variant_scope(state, settings(), ("compare",), "one", AsyncMock(), current_input=current):
        assert state.variant_turn.history == ""


async def test_cap_concurrency_isolate_failures_and_release_on_close(monkeypatch):
    blocked = asyncio.Event()
    running = []
    captured = []

    async def resolve(binding):
        model = binding["model"]
        if model == "private-1":
            raise TimeoutError
        return SimpleNamespace(model=model)

    async def worker(self, task):
        assert self._resolve_child_tools() == {}
        running.append(task)
        await blocked.wait()

    async def deliver(tool, scope, index, **msg):
        captured.append((index, msg))
        return True

    monkeypatch.setattr(SubAgentTool, "execute", worker)
    turn = VariantTurn(settings(6), "one", SubAgentTool(llm=None, parent_tools={}), resolve)
    turn._deliver = deliver
    turn.launch(local_tool(), "scope", {"id": turn.run_id, "keys": list("ABCDEF"), "tasks": list("abcdef")})
    await asyncio.sleep(0)
    assert running == list("acde")
    assert any(i == 1 and m.get("error") == "timeout" for i, m in captured)
    cancel = {"_meta": {VARIANTS: {"id": turn.run_id, "cancel": [0]}}}
    turn.control(snapshot("different"), cancel)
    await asyncio.sleep(0)
    assert not turn.tasks[0].done()
    turn.control(snapshot(turn.run_id), cancel)
    await asyncio.gather(turn.tasks[0], return_exceptions=True)
    assert turn.tasks[0].cancelled() and running == list("acdef")
    await turn.close()
    assert all(task.done() for task in turn.tasks)


async def test_retry_requires_matching_card_and_server_acknowledgment():
    turn = VariantTurn(settings(), "one", None, None)
    turn._run = AsyncMock()
    response = {"id": turn.run_id, "keys": ["B", "A"], "tasks": ["one", "two"]}
    turn.launch(local_tool(), "scope", response)
    await asyncio.gather(*turn.tasks)
    card = snapshot(turn.run_id)
    args = {"id": turn.run_id, "keys": ["B"]}
    assert turn.retry_index(card, args) == 0
    assert turn.retry_index(card, dict(args, target="other")) is None
    assert turn.retry_index(snapshot("other"), args) is None
    assert turn.retry_index(card, dict(args, keys=["A", "B"])) is None
    retry = {"_meta": {VARIANTS: {"id": turn.run_id, "retry": 0}}}
    turn.control(card, retry)
    turn.control(card, retry, retry=1)
    assert turn._run.call_count == 2
    turn.control(card, retry, retry=0)
    assert turn.retry_index(card, args) is None
    await asyncio.gather(*turn.tasks)
    assert turn._run.call_count == 3 and turn._run.call_args.args[2:] == (0, "one")
    await turn.close()
    assert turn.retry_index(card, args) is None


def test_read_only_uses_latest_matching_selection_without_capability_or_blind_labels():
    card = snapshot("mine")

    def event(revision, *, ident="mine", call="card", status="completed", **kwargs):
        return {"type": "mcp-app/interaction", "data": {
            "status": status, "toolCallId": call, "result": {
                "structuredContent": dict(id=ident, revision=revision, brief="Brief", rows=[
                    {"key": "A", "label": "Provider", "body": f"Answer {revision}", "state": "ready"},
                    {"key": "B", "body": "not ready", "state": "failed"},
                ], **kwargs),
            },
        }}

    events = [
        event(99), {"type": "mcp-app/snapshot", "data": card}, event(3), event(5), event(4),
        event(6, call="unrelated"), event(7, ident="history"), event(8, status="started"),
        {"type": "other", "data": ["ignored"]},
    ]
    assert saved_variants(card, events) == {"content": [{"type": "text", "text": "Brief\n\nA\nAnswer 5"}]}
    events.append(event(9, picked=["A"], note="Use this", revealed=True))
    assert saved_variants(card, events)["content"][0]["text"] == "Brief\n\n✓ A\n\nUse this\n\nA · Provider\nAnswer 9"
    assert saved_variants(card, events + [{"type": "surface/reset"}])["content"][0]["text"] == "Brief"
    other = {"result": {"structuredContent": {"normal": True}}}
    assert saved_variants(other, events) == other["result"]


def test_implicit_version_and_manual_aliases():
    plan = settings(version="unversioned-" + "f" * 64)
    plan["items"][0]["binding"]["routing_mode"] = "manual"
    assert supported(plan, ("compare",))


@pytest.mark.parametrize("limit,expected", [(100, [60]), (250, [210, 250 - 100 - 4 * (12 + 8)])])
async def test_continuation_recalculates_remaining_budget(limit, expected):
    from box_agent.schema import StreamEvent, TokenUsage

    caps = []

    class Client:
        model = "model"
        max_output_tokens = 1000

        def estimate_text_tokens(self, text):
            return 12

        def for_model(self, model, max_output_tokens=None):
            self.max_output_tokens = max_output_tokens
            return self

        async def generate_stream(self, **kwargs):
            caps.append(kwargs.get("max_output_tokens") or self.max_output_tokens)
            yield StreamEvent(type="text", delta="Answer")
            yield StreamEvent(type="finish", finish_reason="length" if len(caps) == 1 else "stop",
                              usage=TokenUsage(prompt_tokens=40, completion_tokens=60, total_tokens=100))

    turn = VariantTurn(settings(limit=limit), "one", SubAgentTool(llm=None, parent_tools={}),
                       AsyncMock(return_value=Client()))
    turn._deliver = AsyncMock(return_value=True)
    await turn._run(local_tool(), "scope", 0, "Example")
    assert caps == expected
    if limit == 100:
        assert turn._deliver.call_args.kwargs["text"] == "Answer"
    assert turn._deliver.call_args.kwargs["error"] == ("budget" if limit == 100 else "")


async def test_slow_start_notification_does_not_revoke_generation(monkeypatch):
    from box_agent.tools import mcp_loader
    from contextlib import nullcontext

    tool = local_tool()
    tool.server_name = "compare"
    tool._session = SimpleNamespace(send_notification=AsyncMock(side_effect=[TimeoutError, None]))
    monkeypatch.setattr(mcp_loader, "get_mcp_tools_for_server", lambda name: [tool])
    monkeypatch.setattr(mcp_loader, "_plugin_request", lambda *_: nullcontext())
    resolve = AsyncMock(return_value=SimpleNamespace(model="test"))
    monkeypatch.setattr(SubAgentTool, "execute", AsyncMock(return_value=SimpleNamespace(
        success=True, content="ok", raw_output={})))
    turn = VariantTurn(settings(), "one", SubAgentTool(llm=None, parent_tools={}), resolve)
    turn.generation = 1
    await turn._run(tool, "scope", 0, "Example")
    resolve.assert_awaited_once()
    assert tool._session.send_notification.await_count == 2
    tool.mcp_generation = 2
    await turn._run(tool, "scope", 1, "Revoked")
    resolve.assert_awaited_once()


async def test_failed_card_storage_does_not_report_capture_success():
    from box_agent.acp.mcp_apps import McpAppsACP
    from box_agent.tools import mcp_apps
    from tests.test_mcp_apps import make_tool, Session
    from unittest.mock import Mock

    log = Mock()
    log.append.side_effect = OSError("disk full")
    state = SimpleNamespace(agent=SimpleNamespace(session_log=log))
    session = Session()
    tool = make_tool(session)
    token = mcp_apps.set_mcp_app_capture(McpAppsACP.capture(None, state))
    try:
        with mcp_apps.mcp_app_invocation("card", {}):
            result = await session.call_tool("search", {"date": "now"})
            assert not await mcp_apps.acapture_mcp_app_result(tool, result)
        log.append.assert_called_once()
    finally:
        mcp_apps.reset_mcp_app_capture(token)


async def test_completed_bodies_are_saved_before_the_next_poll(monkeypatch):
    from box_agent.tools.mcp_apps import mcp_app_invocation

    events = []
    log = SimpleNamespace(
        append=lambda kind, data, **_: events.append({"type": kind, "data": data}),
        flush=lambda: None,
    )

    async def worker(self, task):
        return SimpleNamespace(success=True, content="Answer " + task, raw_output={})

    monkeypatch.setattr(SubAgentTool, "execute", worker)
    turn = VariantTurn(settings(), "one", SubAgentTool(llm=None, parent_tools={}),
                       AsyncMock(return_value=SimpleNamespace(model="test")), session_log=log)
    turn._deliver = AsyncMock(return_value=True)
    card = snapshot(turn.run_id)
    card["result"]["structuredContent"]["rows"] = [
        {"key": "A", "state": "running"}, {"key": "B", "state": "queued"},
    ]
    with mcp_app_invocation("card", {}):
        turn.launch(local_tool(), "scope", {"id": turn.run_id, "keys": ["B", "A"], "tasks": ["one", "two"]})
    await asyncio.gather(*turn.tasks)
    assert saved_variants(card, events)["content"][0]["text"] == "Brief\n\nA\nAnswer two\n\nB\nAnswer one"
    assert "private-" not in json.dumps(events)
    assert saved_variants(dict(card, toolCallId="other"), events)["content"][0]["text"] == "Brief"
    assert saved_variants(card, events + [{"type": "surface/reset"}])["content"][0]["text"] == "Brief"


@pytest.mark.parametrize("url,hosted", [
    ("https://xiaohuanxiong.com/v1", True), ("https://personal.example/v1", False),
])
async def test_candidate_stream_keeps_request_scope_and_provider_isolation(url, hosted):
    import httpx
    from openai import AsyncOpenAI

    from box_agent.llm import OpenAIClient
    from box_agent.llm.llm_wrapper import SessionBoundLLM
    from box_agent.retry import RetryConfig
    from tests.test_session_id_header import _API_KEY

    requests = []

    def handler(request):
        requests.append(request)
        chunk = {"id": "chunk", "object": "chat.completion.chunk", "created": 0, "model": "m",
                 "choices": [{"index": 0, "delta": {"content": "Answer"}, "finish_reason": "stop"}]}
        return httpx.Response(200, text="data: " + json.dumps(chunk) + "\n\ndata: [DONE]\n\n",
                              headers={"Content-Type": "text/event-stream"})

    client = OpenAIClient(api_key=_API_KEY, api_base=url, model="m", retry_config=RetryConfig(enabled=False))
    await client.client.close()
    client.client = AsyncOpenAI(api_key=_API_KEY, base_url=client.api_base,
                                http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    session = SessionBoundLLM(client)
    session.set_request_context(session_id="session", turn_id="turn", call_kind="subagent_step")
    turn = VariantTurn(settings(limit=3000), "turn", SubAgentTool(llm=None, parent_tools={}),
                       AsyncMock(return_value=session))
    turn._deliver = AsyncMock(return_value=True)
    try:
        await turn._run(local_tool(), "scope", 0, "Example")
    finally:
        await client.client.close()
    request, = requests
    assert turn._deliver.call_args.kwargs["state"] == "ready"
    body = json.loads(request.content)
    assert 0 < (body.get("max_tokens") or body.get("max_completion_tokens")) < 3000
    if hosted:
        assert request.headers["X-RACCOON-Session-ID"] == "session"
        assert request.headers["X-RACCOON-Turn-ID"] == "turn"
        assert request.headers["X-RACCOON-Call-Kind"] == "subagent_step"
    else:
        assert not any(key.startswith(("x-raccoon-", "x-client-")) for key in request.headers)


@pytest.mark.parametrize("restored", [False, True])
async def test_history_skips_local_refusals_without_using_a_turn(restored):
    prior = Message(role="user", content="allowed")
    refused = Message(role="user", content="blocked", input_facts={
        "blocks": [{"type": "text", "text": "private input"}],
        "policy": {"local_reply": "declined"},
    })
    if restored:
        refused = Message.model_validate_json(refused.model_dump_json())
    reply = Message(role="assistant", content="declined", source="runtime", runtime_kind="local_reply")
    current = Message(role="user", content="new")
    agent = SimpleNamespace(messages=[prior, refused, reply, current],
                            tools={"sub_agent": SubAgentTool(llm=None, parent_tools={})})
    state = SimpleNamespace(agent=agent)
    async with variant_scope(state, settings(contextTurns=1), ("compare",), "one", AsyncMock(),
                             current_input=current):
        assert state.variant_turn.history == "user: allowed"


@pytest.mark.parametrize("phase", ["live", "during_call", "during_receipt", "replaced"])
async def test_retry_receipt_matches_dispatch_even_if_turn_ends(monkeypatch, phase):
    from unittest.mock import Mock
    from box_agent.acp import mcp_apps
    from box_agent.tools import mcp_loader

    turn = VariantTurn(settings(), "one", None, None)
    turn._run = AsyncMock()
    turn._deliver = AsyncMock(return_value=True)
    turn.launch(local_tool(), "scope", {"id": turn.run_id, "keys": ["B", "A"], "tasks": ["one", "two"]})
    await asyncio.gather(*turn.tasks)
    turn._run.reset_mock()
    card = dict(snapshot(turn.run_id), serverName="compare")
    events = [{"type": "tool/call", "data": {"callId": "card"}},
              {"type": mcp_apps.SNAPSHOT_EVENT, "data": card}]
    log = SimpleNamespace(
        append=lambda kind, data, **_: events.append({"type": kind, "data": data}),
        flush=lambda: None, _active_events=lambda: events,
        events_of_type=lambda kind: [e for e in events if e["type"] == kind],
    )
    state = SimpleNamespace(agent=SimpleNamespace(session_log=log, active_tool_run_context=object()),
                            variant_turn=turn)
    monkeypatch.setattr(mcp_loader, "resolve_mcp_app_tool", lambda *a, **kw: SimpleNamespace(name="action"))
    host = object.__new__(mcp_apps.McpAppsACP)
    host.sessions = {"s": state}
    host.observations = Mock()
    host._interactions = {}
    binding = SimpleNamespace(server_identity="original", generation=1)
    args = {"action": "retry", "id": turn.run_id, "keys": ["B"]}
    params = dict(interactionId="retry", name="action", arguments=args, variantRetryApproved=True)
    result = {"_meta": {VARIANTS: {"id": turn.run_id, "retry": 0}},
              "structuredContent": {"rows": [{"key": "B", "state": "queued"}]}}

    async def end_turn():
        state.variant_turn = None
        await turn.close()

    async def invoke(*_):
        if phase == "during_call":
            await end_turn()
        elif phase == "replaced":
            state.variant_turn = Mock()
        return result, args, 0

    host._invoke = AsyncMock(side_effect=invoke)
    write = mcp_apps.run_session_write

    async def checkpoint(store, operation, status, **kwargs):
        if phase == "during_receipt" and status == "completed" and state.variant_turn is turn:
            await end_turn()
        return await write(store, operation, status, **kwargs)

    monkeypatch.setattr(mcp_apps, "run_session_write", checkpoint)
    response = await host._call("s", state, card, binding, params)
    assert await host._call("s", state, card, binding, params) == response
    host._invoke.assert_awaited_once()
    if phase == "replaced":
        state.variant_turn.control.assert_not_called()
    if phase == "live":
        await asyncio.gather(*turn.tasks)
        assert response == result
        turn._run.assert_awaited_once_with(turn.tool, "scope", 0, "one")
    else:
        assert response["isError"] and response["content"][0]["text"] == "retry_expired"
        turn._run.assert_not_awaited()
        turn._deliver.assert_awaited_once_with(turn.tool, "scope", 0, state="cancelled", error="cancelled")


def test_variant_authoring_uses_only_available_skill_resources():
    from pathlib import Path
    from box_agent.tools.plugin_variants import _authoring_context
    from box_agent.tools.skill_loader import SkillLoader
    from box_agent.tools.skill_tool import GetSkillTool

    loader = SkillLoader(Path(__file__).resolve().parents[1] / "box_agent/skills")
    loader.discover_skills()
    reader = GetSkillTool(loader)
    slides = _authoring_context(reader, "slides")
    assert "ppt-fast / references/html-editable.md" in slides
    assert ".slide {" in slides and "1920px" in slides
    assert "html_to_editable_pptx.js\" " not in slides
    assert "html-templates" in _authoring_context(reader, "web")
    assert "research-synthesis" in _authoring_context(reader, "report")
    assert _authoring_context(GetSkillTool(loader, allowed_skill_names=frozenset()), "slides") == ""
    assert _authoring_context(None, "slides") == ""
    assert "research-synthesis" in _authoring_context(reader, "text")


@pytest.mark.parametrize("kind,expected", [
    ("slides", "ppt-fast /"), ("report", "research-synthesis /"), ("text", "research-synthesis /"),
    ("web", "html-templates /"), (None, None), ("../private", None),
])
async def test_candidate_receives_skill_without_granting_parent_tools(monkeypatch, kind, expected):
    from pathlib import Path
    from box_agent.tools.skill_loader import SkillLoader
    from box_agent.tools.skill_tool import GetSkillTool

    loader = SkillLoader(Path(__file__).resolve().parents[1] / "box_agent/skills")
    loader.discover_skills()
    parent = SubAgentTool(llm=None, parent_tools={"get_skill": GetSkillTool(loader), "bash": object()})
    received = []

    async def worker(self, task):
        received.append((task, self._parent_tools()))
        return SimpleNamespace(success=True, content="source" * (18000 if expected else 1), raw_output={})

    monkeypatch.setattr(SubAgentTool, "execute", worker)
    turn = VariantTurn(settings(), "one", parent, AsyncMock(return_value=SimpleNamespace(model="test")))
    turn._deliver = AsyncMock(return_value=True)
    response = {"id": turn.run_id, "keys": ["B", "A"], "tasks": ["one", "two"], "authoring": kind}
    turn.launch(local_tool(), "scope", response)
    await asyncio.gather(*turn.tasks)
    assert len(received) == 2
    assert all(not tools for _, tools in received)
    assert all((expected in text if expected else "Use these Skill instructions" not in text) for text, _ in received)
    assert response["tasks"] == ["one", "two"]
    assert all(call.kwargs.get("state") in ("started", "ready") for call in turn._deliver.await_args_list)
