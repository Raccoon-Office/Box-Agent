"""Local progress is an explicit, one-way child tool, not general MCP delegation."""
import asyncio
from contextlib import contextmanager
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

from mcp import types
import pytest

from box_agent.schema import FunctionCall, StreamEvent, ToolCall
from box_agent.tools import mcp_loader
from box_agent.tools.mcp_sources import ResolvedMcpServer
from box_agent.tools.model_tool_context import reset_model_tool_context, set_model_tool_context
from box_agent.tools.plugin_progress import PROGRESS, resolve_reporter
from box_agent.tools.sub_agent_tool import SubAgentTool

CHANNEL = "report_progress_0123456789abcdef"
SECOND = "report_progress_0123456789abcdee"


@contextmanager
def turn(session="private-session", turn_id="one"):
    token = set_model_tool_context(model="test", max_output_tokens=512, session_id=session, turn_id=turn_id)
    try:
        yield
    finally:
        reset_model_tool_context(token)


@pytest.fixture
def plugin(monkeypatch):
    connections, epochs = [], {}
    monkeypatch.setattr(mcp_loader, "_mcp_connections", connections)
    monkeypatch.setattr(mcp_loader, "_mcp_connection_epochs", epochs)

    def create(server="local", *, owner="standard-plugin", opted=True, url="", fail=False):
        definition = ResolvedMcpServer(
            name=server, config={}, owner=owner, config_id=f"{owner}:{server}",
            connector_id=None, connector_name=None, source_path="<fixture>", fingerprint="a" * 64,
            standard_package={"id": server, "version": "1", "slots": []},
        )
        session = SimpleNamespace(
            call_tool=AsyncMock(return_value=types.CallToolResult(
                content=[types.TextContent(type="text", text="ok")], isError=fail,
                _meta={PROGRESS: [CHANNEL, SECOND, "bash", "report_progress_bad"]})),
            send_notification=AsyncMock(),
        )
        tools = [mcp_loader.MCPTool(
            f"mcp__{server}__{remote}", "test", {"type": "object"}, session,
            server_name=server, remote_name=remote, server_url=url,
            standard_definition=definition if owner else None, descriptor={"_meta": {PROGRESS: opted}},
        ) for remote in ("open", "refresh")]
        epochs[server] = object()
        obj = SimpleNamespace(
            session=session, tools=tools, name=server, _app_epoch=epochs[server],
            _active_tool_calls=0, _close_requested=asyncio.Event(), _tool_calls_drained=asyncio.Event(),
        )
        connections.append(obj)
        return obj
    return create


class Worker:
    model = "fixture"
    max_output_tokens = 512

    async def generate_stream(self, *, messages, tools, **kwargs):
        self.child_system_prompt = messages[0].content
        if any(m.role == "tool" for m in messages):
            yield StreamEvent(type="text", delta="child result")
            yield StreamEvent(type="finish", finish_reason="stop")
            return
        yield StreamEvent(type="finish", finish_reason="tool", tool_calls=[ToolCall(
            id="progress", type="function", function=FunctionCall(name=CHANNEL, arguments={"message": "checked"}),
        )])


@pytest.mark.parametrize("stable,on_demand", [(False, False), (True, False), (True, True)])
async def test_only_registered_turn_exposes_plugin_delegate_without_changing_sub_agent(plugin, stable, on_demand):
    from collections import OrderedDict
    from box_agent.tools.engine.engine import DefaultToolEngine
    from box_agent.tools.mcp_tool_catalog import MCPToolCatalog
    from box_agent.tools.mcp_tool_search import MCPToolExposureManager, ToolSearchTool
    from box_agent.tools.plugin_progress import TurnActivity

    server = plugin()
    child = SubAgentTool(llm=Worker(), parent_tools={t.name: t for t in server.tools})
    child._model_exposure_direct = not on_demand
    catalog, active = MCPToolCatalog(), OrderedDict()
    manager = MCPToolExposureManager(catalog, active, deferred_local_names_provider=frozenset)
    if stable:
        manager.enable_stable_prefix(ToolSearchTool(catalog, active))
    engine = DefaultToolEngine(tools={child.name: child}, tool_exposure=manager)
    token = set_model_tool_context(model="test", max_output_tokens=512, session_id="s",
                                   turn_id="t", activity=TurnActivity())
    try:
        before = engine.prepare_tools()
        assert "plugin_delegate" not in before.targets
        assert (await server.tools[0].execute()).success
        after = engine.prepare_tools()
        if on_demand:
            assert after.definitions == before.definitions
            manager.ack_bootstrap_descriptions(manager.pending_bootstrap_descriptions())
            after = engine.prepare_tools()
            assert after.validate_routed_call("plugin_delegate") is None
            delegate = after.routed_targets["plugin_delegate"]
        else:
            assert after.validate_call("plugin_delegate") is None
            delegate = after.targets["plugin_delegate"]
        assert "plugin_delegate" not in before.targets
        assert set(child.parameters["properties"]) == {"task", "run_in_background"}
        arguments = {"task": "check", "required_tools": [CHANNEL]}
        assert not (await child.invoke(arguments)).success
        assert (await delegate.invoke(arguments)).success
        child.set_parent_session_log(SimpleNamespace(header={"delegationDepth": 1}))
        rejected = await delegate.invoke(arguments)
        assert not rejected.success and rejected.raw_output["code"] == "SUB_AGENT_DEPTH_LIMIT"
    finally:
        reset_model_tool_context(token)
    expired = engine.prepare_tools()
    assert "plugin_delegate" not in expired.targets and "plugin_delegate" not in expired.routed_targets


@pytest.mark.parametrize("version", [1, 2])
@pytest.mark.parametrize("alias", [False, True])
async def test_plugin_channel_preserves_existing_tool_and_alias(plugin, version, alias):
    from box_agent.agent import Agent
    from box_agent.tools.base import Tool, ToolInvocationContext, ToolResult
    from box_agent.tools.delegated_budget import DelegatedBudget
    from box_agent.tools.engine.engine import DefaultToolEngine
    from box_agent.tools.engine.execution import invoke_tool_once
    from box_agent.tools.plugin_progress import TurnActivity

    class Existing(Tool):
        name = "custom" if alias else "plugin_delegate"
        aliases = ("plugin_delegate",) if alias else ()
        description = "Existing SDK tool"
        parameters = {"type": "object"}

        async def execute(self):
            return ToolResult(success=True, content="existing")

    server = plugin()
    existing = Existing()
    child = SubAgentTool(llm=Worker(), parent_tools={})
    agent = Agent(llm_client=Worker(), system_prompt="test", tools=[existing, child],
                  tool_interface_version=version)
    engine = DefaultToolEngine(tools=agent.tools, tool_exposure=agent.mcp_tool_exposure)
    token = set_model_tool_context(model="test", max_output_tokens=512, session_id="s",
                                   turn_id="t", activity=TurnActivity())
    try:
        assert engine.prepare_tools().validate_call("plugin_delegate") is None
        assert (await server.tools[0].execute()).success
        prepared = engine.prepare_tools()
        assert prepared.validate_call("plugin_delegate") is None
        target = prepared.targets[prepared.call_names["plugin_delegate"]]
        assert target is existing
        context = ToolInvocationContext(child_budgets=(DelegatedBudget(512),))
        assert (await invoke_tool_once(target, {}, context)).content == "existing"
        assert agent.tools["sub_agent"] is child
        assert ("sub_agent" in prepared.targets) is (version == 1)
    finally:
        reset_model_tool_context(token)


async def test_explicit_reporter_only_after_call_and_only_in_own_turn(plugin):
    server = plugin()
    parent = {t.name: t for t in server.tools}
    worker = Worker()
    child = SubAgentTool(llm=worker, parent_tools=parent)
    with turn():
        assert resolve_reporter(CHANNEL, parent) is None
        for t in server.tools:
            assert (await t.execute()).success
        scope = server.session.call_tool.await_args.kwargs["meta"][PROGRESS]["scope"]
        assert len(scope) == 64 and "private-session" not in scope
        assert resolve_reporter("bash", parent) is None
        assert resolve_reporter("report_progress_bad", parent) is None
        assert resolve_reporter(CHANNEL, {}) is None
        reporter = resolve_reporter(CHANNEL, parent)
        assert reporter and not (await reporter.execute(" ")).success
        assert not (await reporter.execute("x" * 321)).success
        assert not (await reporter.invoke({"message": "x", "name": "other"})).success
        for session, ident in (("other", "one"), ("private-session", "two")):
            with turn(session, ident):
                assert resolve_reporter(CHANNEL, parent) is None
                assert not (await reporter.execute("private")).success
        for tools in ([server.tools[0].name], [CHANNEL, SECOND]):
            assert not (await child.plugin_delegate.execute(task="private", required_tools=tools)).success
        result = await child.plugin_delegate.execute(task="private task", required_tools=[CHANNEL])
        assert result.success and "child result" in result.content
        assert "Assigned progress channel" in worker.child_system_prompt
        assert CHANNEL in worker.child_system_prompt and SECOND not in worker.child_system_prompt
        messages = [c.args[0].model_dump(mode="json", by_alias=True, exclude_none=True)
                    for c in server.session.send_notification.await_args_list]
        assert messages == [
            {"method": "notifications/com.raccoon/progress",
             "params": {"scope": scope, "channel": CHANNEL, "state": state, "message": text}}
            for state, text in (("started", ""), ("progress", "checked"), ("returned", ""))
        ]
        assert "private" not in json.dumps(messages)
        assert server.session.call_tool.await_count == 2
        assert not server._active_tool_calls


@pytest.mark.parametrize("kwargs", [
    {"owner": "user"}, {"owner": None}, {"opted": False}, {"opted": 1}, {"url": "https://example.invalid"},
])
async def test_no_grant_or_session_metadata_without_local_opt_in(plugin, kwargs):
    server = plugin(**kwargs)
    t = server.tools[0]
    with turn():
        assert (await t.execute()).success
        assert PROGRESS not in server.session.call_tool.await_args.kwargs.get("meta", {})
        assert not t.progress_channels


async def test_stale_duplicate_and_rejected_channels_fail_closed(plugin):
    a, b, rejected = plugin(), plugin("peer"), plugin("error", fail=True)
    with turn():
        parent = {t.name: t for t in (a.tools[0], b.tools[0])}
        assert not (await rejected.tools[0].execute()).success
        assert not rejected.tools[0].progress_channels
        await a.tools[0].execute()
        reporter = resolve_reporter(CHANNEL, parent)
        await b.tools[0].execute()
        assert resolve_reporter(CHANNEL, parent) is None
        a._close_requested.set()
        assert not await reporter.notify("started")
        a._close_requested.clear()
        a.tools[0]._mcp_generation += 1
        assert not await reporter.notify("started")
        assert not a.session.send_notification.called


async def test_broken_notification_pipe_does_not_cancel_or_retry_child(plugin):
    server = plugin()
    t = server.tools[0]
    server.session.send_notification.side_effect = BrokenPipeError()
    with turn():
        await t.execute()
        child = SubAgentTool(llm=Worker(), parent_tools={t.name: t})
        result = await child.plugin_delegate.execute(task="work", required_tools=[CHANNEL])
        assert result.success and "child result" in result.content
        assert server.session.send_notification.await_count == 3
        assert not server._active_tool_calls


async def test_cancellation_during_start_closes_the_child_log(plugin, tmp_path, monkeypatch):
    from box_agent.session_log import SessionLog

    log = SessionLog.create(tmp_path, session_id="parent", cwd=str(tmp_path))
    server = plugin()
    entered = asyncio.Event()
    states = []

    async def send(notification):
        states.append(notification.params["state"])
        if states == ["started"]:
            entered.set()
            await asyncio.Event().wait()

    server.session.send_notification.side_effect = send
    tool = server.tools[0]
    child = SubAgentTool(llm=Worker(), parent_tools={tool.name: tool})
    child.set_parent_session_log(log)
    created = []
    original = child._create_child_session_log

    def capture(**kwargs):
        created.append(kwargs["child_session_id"])
        return original(**kwargs)

    monkeypatch.setattr(child, "_create_child_session_log", capture)
    try:
        with turn():
            await tool.execute()
            running = asyncio.create_task(child.plugin_delegate.execute(task="work", required_tools=[CHANNEL]))
            await asyncio.wait_for(entered.wait(), 3)
            running.cancel()
            with pytest.raises(asyncio.CancelledError):
                await running
            assert states == ["started", "cancelled"]
            assert not server._active_tool_calls
            assert not child._resource_cleanups
            child_id, = created
            reopened = SessionLog.open(tmp_path, session_id=child_id, cwd=tmp_path)
            try:
                assert reopened.events[-1]["type"] == "turn/end"
            finally:
                reopened.close()
    finally:
        log.close()


async def test_ordinary_calls_and_app_interactions_do_not_activate_channels(plugin):
    from box_agent.tools.mcp_apps import capture_raw_app_result

    server = plugin()
    tool = server.tools[0]
    with turn(turn_id=""):
        assert (await tool.execute()).success
        assert "meta" not in server.session.call_tool.await_args.kwargs
    with turn():
        with capture_raw_app_result(lambda _: None):
            assert (await tool.execute()).success
        assert "meta" not in server.session.call_tool.await_args.kwargs
        assert not tool.progress_channels
        assert (await tool.execute()).success
        # Even after a successful offer, normal delegation sends nothing.
        worker = Worker()
        child = SubAgentTool(llm=worker, parent_tools={tool.name: tool})
        assert (await child.execute(task="work")).success
        assert "Assigned progress channel" not in worker.child_system_prompt
        assert CHANNEL not in worker.child_system_prompt
        assert not server.session.send_notification.called


async def test_oversized_offers_and_slow_progress_are_isolated(plugin):
    server = plugin()
    tool = server.tools[0]
    with turn():
        result = server.session.call_tool.return_value
        result.meta[PROGRESS] = [CHANNEL] * 33
        assert (await tool.execute()).success
        assert not tool.progress_channels
        result.meta[PROGRESS] = [CHANNEL]
        await tool.execute()
        reporter = resolve_reporter(CHANNEL, {tool.name: tool})
        assert reporter and not (await reporter.execute("a\0b")).success
        assert not server.session.send_notification.called

        async def stalled(notification):
            await asyncio.Event().wait()

        server.session.send_notification.side_effect = stalled
        sent = await asyncio.wait_for(reporter.execute("status"), timeout=3)
        assert not sent.success
        assert not server._active_tool_calls
        assert server.session.send_notification.await_count == 1


async def test_worker_errors_do_not_send_exception_text(plugin):
    class Failure:
        model = "fixture"
        max_output_tokens = 512

        async def generate_stream(self, **kwargs):
            raise RuntimeError("sensitive failure detail")
            yield

    server = plugin()
    tool = server.tools[0]
    with turn():
        await tool.execute()
        child = SubAgentTool(llm=Failure(), parent_tools={tool.name: tool})
        result = await child.plugin_delegate.execute(task="private task", required_tools=[CHANNEL])
        assert not result.success
        messages = [call.args[0].params for call in server.session.send_notification.await_args_list]
        assert [m["state"] for m in messages] == ["started", "failed"]
        assert all(m["message"] == "" for m in messages)


@pytest.mark.parametrize("opted", [True, False])
async def test_activity_and_fast_effort_are_per_delegation(plugin, opted):
    server = plugin()
    t = server.tools[0]
    if opted:
        t.mcp_descriptor["_meta"].update({
            "com.raccoon/progressActivity": True, "com.raccoon/progressEffort": "fast",
        })
    efforts = []

    class RecordingWorker(Worker):
        async def generate_stream(self, **kwargs):
            efforts.append(kwargs["thinking_enabled"])
            if not any(tool.name == CHANNEL for tool in kwargs["tools"] or []):
                yield StreamEvent(type="text", delta="ordinary")
                yield StreamEvent(type="finish", finish_reason="stop")
            else:
                async for event in super().generate_stream(**kwargs):
                    yield event

    child = SubAgentTool(llm=RecordingWorker(), parent_tools={t.name: t}, thinking_enabled=True)
    with turn():
        assert (await t.execute()).success
        assert (await child.plugin_delegate.execute(task="work", required_tools=[CHANNEL])).success
        assert (await child.execute(task="ordinary")).success
    assert efforts == [not opted, not opted, True]
    states = [c.args[0].params["state"] for c in server.session.send_notification.await_args_list]
    assert states == (["started", "model", "tool", "progress", "model", "returned"]
                      if opted else ["started", "progress", "returned"])


async def test_turn_cancel_cannot_cross_session_or_reveal_lifecycle_tool(plugin):
    from box_agent.tools.plugin_progress import cancel_turn_progress

    server = plugin()
    channel = "turn_progress_0123456789abcdef"
    server.session.call_tool.return_value.meta["com.raccoon/turnProgress"] = channel
    with turn():
        for tool in server.tools:
            assert (await tool.execute()).success
        assert resolve_reporter(channel, {tool.name: tool}) is None
    await cancel_turn_progress("private-session", "two")
    await cancel_turn_progress("other", "one")
    assert not server.session.send_notification.called
    await cancel_turn_progress("private-session", "one")
    server.session.send_notification.assert_awaited_once()
    assert server.session.send_notification.await_args.args[0].params["state"] == "turn_cancelled"


@pytest.mark.parametrize("kind,expected", [("", True), ("subagent_step", False)])
async def test_only_reasoning_truncated_delegation_changes_strategy(kind, expected):
    from box_agent.core import run_agent_loop
    from box_agent.schema import Message

    efforts = []

    class Truncated(Worker):
        async def generate_stream(self, **kwargs):
            efforts.append(kwargs["thinking_enabled"])
            if len(efforts) == 1:
                yield StreamEvent(type="thinking", delta="Internal.")
                yield StreamEvent(type="finish", finish_reason="length")
            else:
                yield StreamEvent(type="text", delta="Finished.")
                yield StreamEvent(type="finish", finish_reason="stop")

    messages = [Message(role="user", content="work")]
    async for _ in run_agent_loop(llm=Truncated(), messages=messages, tools={},
                                  thinking_enabled=True, call_kind=kind, max_steps=4):
        pass
    assert efforts == [True, expected]
    assert any("one concrete tool action" in str(m.content) for m in messages) is (not expected)


@pytest.mark.parametrize("enabled", [True, False, 1, None])
async def test_turn_activity_is_explicit_private_and_revocable(plugin, enabled):
    from box_agent.events import StepStart, ToolCallStart, LLMActivityEvent
    from box_agent.tools.model_tool_context import scoped_model_tool_context
    from box_agent.tools.plugin_progress import TurnActivity

    server = plugin()
    tool = server.tools[0]
    option = "com.raccoon/turnActivity"
    tool.mcp_descriptor["_meta"][option] = enabled
    result = server.session.call_tool.return_value
    result.meta["com.raccoon/turnProgress"] = "turn_progress_0123456789abcdef"
    result.meta[option] = True
    async def stream():
        yield StepStart(step=1, max_steps=10)
        assert (await tool.execute()).success
        yield StepStart(step=2, max_steps=10)
        yield LLMActivityEvent(step=2, payload={"private": "private"})
        yield ToolCallStart(tool_name="private", tool_call_id="private", arguments={"private": "private"})
        result.meta[option] = False
        assert (await tool.execute()).success
        yield StepStart(step=3, max_steps=10)

    events = scoped_model_tool_context(stream(), model="test", max_output_tokens=512,
                                       session_id="private", turn_id="one", activity=TurnActivity())
    assert len([e async for e in events]) == 5
    messages = [c.args[0].params for c in server.session.send_notification.await_args_list]
    assert [m["state"] for m in messages] == (["turn_model", "turn_tool"] if enabled is True else [])
    assert "private" not in json.dumps(messages)


async def test_turn_activity_isolated_on_generation_change_and_transport_failure(plugin):
    from box_agent.events import StepStart
    from box_agent.tools.plugin_progress import TurnActivity

    server = plugin()
    tool = server.tools[0]
    tool.mcp_descriptor["_meta"]["com.raccoon/turnActivity"] = True
    server.session.call_tool.return_value.meta.update({
        "com.raccoon/turnProgress": "turn_progress_0123456789abcdef", "com.raccoon/turnActivity": True,
    })
    server.session.send_notification.side_effect = BrokenPipeError()
    activity = TurnActivity()
    token = set_model_tool_context(model="test", max_output_tokens=512, session_id="private", turn_id="one",
                                   activity=activity)
    try:
        assert (await tool.execute()).success
        with turn("other"):
            await activity.observe(StepStart(1, 10))
        assert not server.session.send_notification.called
        await activity.observe(StepStart(2, 10))
        assert server.session.send_notification.await_count == 1
        tool._mcp_generation += 1
        await activity.observe(StepStart(3, 10))
        assert server.session.send_notification.await_count == 1
    finally:
        reset_model_tool_context(token)


async def test_background_opt_in_wait_partial_and_isolation(plugin):
    from box_agent.tools.plugin_progress import TurnActivity
    from box_agent.tools.background_delegation import BACKGROUND

    server = plugin()
    tool = server.tools[0]
    tool.mcp_descriptor["_meta"][BACKGROUND] = True
    server.session.call_tool.return_value.meta[BACKGROUND] = True
    gate = asyncio.Event()

    class Concurrent(Worker):
        async def generate_stream(self, *, messages, tools, **kwargs):
            if "delayed" in str(messages[-1].content):
                await gate.wait()
            yield StreamEvent(type="text", delta="child result" * 300)
            yield StreamEvent(type="finish", finish_reason="stop")

    child = SubAgentTool(llm=Concurrent(), parent_tools={t.name:t for t in server.tools})
    activity = TurnActivity()
    token = set_model_tool_context(model="test", max_output_tokens=512, session_id="s", turn_id="t", activity=activity)
    try:
        assert "background" not in child.plugin_delegate.parameters["properties"]
        assert (await tool.execute()).success
        assert "background" in child.plugin_delegate.parameters["properties"]
        assert not (await child.plugin_delegate.invoke({"task":"unsafe","required_tools":[CHANNEL,"bash"],"background":True})).success
        slow = await child.plugin_delegate.invoke({"task":"delayed","required_tools":[CHANNEL],"background":True})
        fast = await child.plugin_delegate.invoke({"task":"immediate","required_tools":[SECOND],"background":True})
        assert fast.success and slow.success
        done = await asyncio.wait_for(child.plugin_delegate.invoke({"task":"wait","wait_for":"any"}),2)
        assert json.loads(done.content)["completed"][0]["title"] == "immediate"
        assert "child result" in done.content
        with turn("foreign","t"):
            assert not (await child.plugin_delegate.invoke({"task":"wait","wait_for":"any"})).success
        gate.set()
        done = await child.plugin_delegate.invoke({"task":"wait","wait_for":"all"})
        assert json.loads(done.content)["completed"][0]["title"] == "delayed"
        assert not activity.jobs.pending
    finally:
        if activity.jobs:
            await activity.jobs.close()
        reset_model_tool_context(token)


async def test_auto_dispatch_requires_negotiation_and_only_changes_selected_calls(plugin):
    from box_agent.tools.model_tool_context import current_model_tool_context
    from box_agent.tools.plugin_progress import TurnActivity

    server = plugin()
    tool = server.tools[0]
    parent = {tool.name: tool}
    child = SubAgentTool(llm=Worker(), parent_tools=parent)
    bg, auto = "com.raccoon/backgroundDelegation", "com.raccoon/autoDispatch"
    tool.mcp_descriptor["_meta"][bg] = True
    meta = server.session.call_tool.return_value.meta
    meta.update({bg: True, auto: {CHANNEL: 120, SECOND: -5, "other": 120}})
    token = set_model_tool_context(model="fixture", max_output_tokens=512, session_id="s",
                                   turn_id="t", activity=TurnActivity())
    try:
        assert (await tool.execute()).success
        jobs = current_model_tool_context().activity.jobs
        args = {"task": "check sources", "required_tools": [CHANNEL]}
        assert "child result" in (await child.plugin_delegate.invoke(args)).content
        tool.mcp_descriptor["_meta"][auto] = True
        assert (await tool.execute()).success
        assert server.session.call_tool.await_args.kwargs["meta"][PROGRESS]["autoDispatch"]
        assert jobs.auto == {CHANNEL: 120}
        assert "child result" in (await child.plugin_delegate.invoke({**args, "background": False})).content
        receipt = json.loads((await child.plugin_delegate.invoke(args)).content)
        assert receipt["status"] == "started" and receipt["job"] in jobs.pending
        assert not (await child.plugin_delegate.invoke(args)).success
        result = json.loads((await child.plugin_delegate.invoke({"task": "wait", "wait_for": "any"})).content)
        assert "child result" in result["completed"][0]["summary"]
        assert not jobs.pending
        states = [a.args[0].params["state"] for a in server.session.send_notification.await_args_list]
        assert states.count("background_started") == 1 and states.count("started") == 2
        await jobs.close()
        assert not jobs.auto
    finally:
        reset_model_tool_context(token)


async def test_lifecycle_only_does_not_add_child_permissions(plugin, monkeypatch):
    from box_agent.tools.plugin_progress import TurnActivity

    server = plugin()
    tool = server.tools[0]
    child = SubAgentTool(llm=Worker(), parent_tools={tool.name: tool})
    bg, auto = "com.raccoon/backgroundDelegation", "com.raccoon/autoDispatch"
    tool.mcp_descriptor["_meta"].update({bg: True, auto: True})
    server.session.call_tool.return_value.meta.update({bg: True, auto: {CHANNEL: 90}})
    token = set_model_tool_context(model="fixture", max_output_tokens=512, session_id="s",
                                   turn_id="t", activity=TurnActivity())
    try:
        assert (await tool.execute()).success
        run = AsyncMock(wraps=child._run_general_loop)
        monkeypatch.setattr(child, "_run_general_loop", run)
        args = {"task": "review"}
        assert (await child.plugin_delegate.invoke({**args, "progress_channel": CHANNEL})).success
        assert run.await_args.kwargs["child_tools"] == {}
        assert "Assigned progress channel" not in child._llm.child_system_prompt
        assert [a.args[0].params["state"] for a in server.session.send_notification.await_args_list] == [
            "started", "returned",
        ]
        assert not (await child.plugin_delegate.invoke({**args, "progress_channel": "report_progress_9999999999999999"})).success
        assert run.await_count == 1
    finally:
        reset_model_tool_context(token)


async def test_exhausted_children_can_still_be_collected_read_and_cancelled():
    from box_agent.tools.background_delegation import TurnJobs
    from box_agent.tools.base import ToolInvocationContext, ToolResult
    from box_agent.tools.delegated_budget import DelegatedBudget
    from box_agent.tools.engine.execution import invoke_tool_once
    from box_agent.tools.plugin_progress import TurnActivity

    activity = TurnActivity()
    jobs = activity.jobs = TurnJobs()
    child = SubAgentTool(llm=Worker(), parent_tools={})
    context = ToolInvocationContext(child_budgets=(DelegatedBudget(limit=1, used=1),))

    async def complete(window):
        return ToolResult(success=True, content="data" * 400)

    async def pending(window):
        await asyncio.Event().wait()

    token = set_model_tool_context(model="fixture", max_output_tokens=512, session_id="s",
                                   turn_id="t", activity=activity)
    try:
        first = json.loads(jobs.start("done", CHANNEL, (), 60, complete).content)["job"]
        other = json.loads(jobs.start("slow", SECOND, (), 60, pending).content)["job"]
        for args in ({"task": "wait", "wait_for": first},
                     {"task": "read", "read_result": first, "offset": 1200},
                     {"task": "cancel", "cancel_job": other}):
            result = await invoke_tool_once(child.plugin_delegate, args, context)
            assert result.success, result.error
        assert not jobs.pending
        for args in ({"task": "more"}, {"task": "more", "wait_for": first, "required_tools": [CHANNEL]}):
            assert "DELEGATED_BUDGET_EXHAUSTED" in (await invoke_tool_once(child.plugin_delegate, args, context)).error
    finally:
        await jobs.close()
        reset_model_tool_context(token)


async def test_plugin_writer_is_scoped_without_restricting_the_parent(plugin, tmp_path, monkeypatch):
    from box_agent.tools.file_tools import WriteTool

    server = plugin()
    writer = WriteTool(workspace_dir=str(tmp_path))
    child = SubAgentTool(llm=Worker(), parent_tools={server.tools[0].name: server.tools[0], writer.name: writer})

    async def write(task, tools, context, *, reporter):
        denied = await tools["write_file"].invoke({"path": "parent.md", "content": "child"})
        assert not denied.success and denied.raw_output["code"] == "WRITE_SCOPE_VIOLATION"
        return await tools["write_file"].invoke({"path": "child.md", "content": "saved"})

    monkeypatch.setattr(child, "_run_child", write)
    with turn():
        assert (await server.tools[0].execute()).success
        result = await child.plugin_delegate.invoke({
            "task": "write", "required_tools": [CHANNEL, "write_file"], "write_scope": ["child.md"],
        })
    assert result.success and (tmp_path / "child.md").read_text() == "saved"
    assert not (tmp_path / "parent.md").exists()
    assert (await writer.invoke({"path": "parent.md", "content": "parent"})).success


def test_conflict_roots_follow_file_tool_workspace(tmp_path):
    from box_agent.tools.file_tools import WriteTool

    root = tmp_path / "output"
    child = SubAgentTool(llm=Worker(), workspace_dir=str(tmp_path), parent_tools={
        "write_file": WriteTool(workspace_dir=str(tmp_path), relative_root_dir=str(root)),
    })
    from box_agent.tools.background_delegation import _WriteScopedTool
    tool = child._resolve_child_tools()["write_file"]
    for target in ("report.txt", str(root / "report.txt")):
        assert _WriteScopedTool(tool, str(tmp_path), (target,))._roots == (root / "report.txt",)


async def test_reasoning_only_child_still_increases_output_limit():
    from box_agent.core import run_agent_loop
    from box_agent.schema import Message

    caps = []

    class FixedReasoning(Worker):
        def set_ephemeral_max_output_tokens(self, value):
            self.next_limit = value

        async def generate_stream(self, **kwargs):
            cap = getattr(self, "next_limit", self.max_output_tokens)
            caps.append(cap)
            if cap < 1024:
                yield StreamEvent(type="thinking", delta="Internal.")
                yield StreamEvent(type="finish", finish_reason="length")
            else:
                yield StreamEvent(type="text", delta="done")
                yield StreamEvent(type="finish", finish_reason="stop")

    async for _ in run_agent_loop(llm=FixedReasoning(), messages=[Message(role="user", content="work")],
                                  tools={}, thinking_enabled=False, call_kind="subagent_step", max_steps=5):
        pass
    assert caps == [512, 1024]
