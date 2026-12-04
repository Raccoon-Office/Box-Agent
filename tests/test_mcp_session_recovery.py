"""Ordinary MCP recovery rebuilds transport without replaying business calls."""

import asyncio
import json
import threading

import pytest

from box_agent.tools import mcp_loader
from tests.test_mcp_web_search_recovery import search_server


@pytest.mark.parametrize("search_server", ["generic"], indirect=True)
async def test_rejected_call_reconnects_but_requires_a_fresh_call(search_server):
    state = search_server
    state.expired.add("1")
    result = await state.tool.invoke({"value": "original"})
    assert not result.success and "reinitialized" in result.error and "tool_search" in result.error
    assert state.initialized == 2 and len(state.calls) == 1 and not state.executed
    fresh = mcp_loader.get_mcp_tools_for_server(state.tool.server_name)[0]
    assert (await fresh.invoke({"value": "fresh"})).success
    assert [p["arguments"]["value"] for p in state.executed] == ["fresh"]


@pytest.mark.parametrize("search_server", ["generic"], indirect=True)
async def test_concurrent_rejections_share_reconnect_without_replaying(search_server):
    state = search_server
    state.expired.add("1")
    state.barrier = asyncio.Event()
    results = await asyncio.wait_for(asyncio.gather(*(
        state.tool.invoke({"value": str(index)}) for index in range(5)
    )), 3)
    assert all(not result.success and "tool_search" in result.error for result in results)
    assert state.initialized == 2 and len(state.calls) == 5 and not state.executed


@pytest.mark.parametrize("search_server", ["generic"], indirect=True)
async def test_login_change_during_recovery_does_not_replay_old_write(search_server, monkeypatch, tmp_path):
    state = search_server
    state.expired.add("1")
    login = tmp_path / "fixture-auth.json"
    login.write_text(json.dumps({"access_token": "fixture-account-a", "office_identity": "org-a"}))
    monkeypatch.setattr(mcp_loader, "_mcp_auth_file", str(login))
    connection = mcp_loader._mcp_connections[0]
    connection.auth.auth_file = str(login)
    call_tool = connection.session.call_tool

    async def change_login_after_refusal(*args, **kwargs):
        try:
            return await call_tool(*args, **kwargs)
        except mcp_loader.SessionRejected:
            login.write_text(json.dumps({"access_token": "fixture-account-b", "office_identity": "org-b"}))
            raise

    monkeypatch.setattr(connection.session, "call_tool", change_login_after_refusal)
    result = await state.tool.invoke({"value": "for-account-a"})
    assert not result.success and "reinitialized" in result.error
    assert len(state.calls) == 1 and not state.executed
    assert state.calls[0][2]["authorization"] == "Bearer fixture-account-a"
    fresh = mcp_loader.get_mcp_tools_for_server(state.tool.server_name)[0]
    assert (await fresh.invoke({"value": "new-request"})).success
    assert state.calls[-1][2]["authorization"] == "Bearer fixture-account-b"
    assert [p["arguments"]["value"] for p in state.executed] == ["new-request"]


@pytest.mark.parametrize("search_server", ["generic"], indirect=True)
@pytest.mark.parametrize("readd", [False, True])
async def test_revocation_while_recovery_waits_cannot_resume_old_call(search_server, monkeypatch, readd):
    state = search_server
    state.expired.add("1")
    name = state.tool.server_name
    definition = mcp_loader._mcp_server_definitions[name]
    entered, release = asyncio.Event(), asyncio.Event()
    reconnect = mcp_loader.reconnect_mcp_server

    async def pause(*args, **kwargs):
        entered.set()
        await release.wait()
        return await reconnect(*args, **kwargs)

    monkeypatch.setattr(mcp_loader, "reconnect_mcp_server", pause)
    task = asyncio.create_task(state.tool.invoke({"value": "old"}))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        assert (await mcp_loader.disconnect_mcp_server(name, remove_definition=True))["success"]
        if readd:
            mcp_loader._mcp_server_definitions[name] = definition
            assert (await reconnect(name))["success"]
        release.set()
        result = await asyncio.wait_for(task, 2)
        assert not result.success and not state.executed
        assert state.initialized == (2 if readd else 1)
    finally:
        release.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("search_server", ["generic"], indirect=True)
async def test_revocation_during_config_read_is_not_reversed(search_server, monkeypatch):
    state = search_server
    state.expired.add("1")
    name = state.tool.server_name
    definition = mcp_loader._mcp_server_definitions[name]
    entered, release = threading.Event(), threading.Event()

    def read_snapshot(_):
        entered.set()
        assert release.wait(5)
        return {name: definition}

    monkeypatch.setattr(mcp_loader, "_mcp_config_path", "fixture-config")
    monkeypatch.setattr(mcp_loader, "_read_registered_servers", read_snapshot)
    task = asyncio.create_task(state.tool.invoke({"value": "old"}))
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        assert (await mcp_loader.disconnect_mcp_server(name, remove_definition=True))["success"]
        release.set()
        assert not (await asyncio.wait_for(task, 2)).success
        assert not state.executed and state.initialized == 1
        assert name not in mcp_loader._mcp_server_definitions
    finally:
        release.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("search_server", ["generic"], indirect=True)
async def test_peer_response_loss_does_not_prevent_connection_recovery(search_server, monkeypatch):
    state = search_server
    state.hold_accepted, state.release_accepted = asyncio.Event(), asyncio.Event()
    recovering = asyncio.Event()
    reconnect = mcp_loader.reconnect_mcp_server

    async def observe(*args, **kwargs):
        recovering.set()
        return await reconnect(*args, **kwargs)

    monkeypatch.setattr(mcp_loader, "reconnect_mcp_server", observe)
    accepted = asyncio.create_task(state.tool.invoke({"value": "held"}))
    refused = None
    try:
        await asyncio.wait_for(state.hold_accepted.wait(), 2)
        state.expired.add("1")
        refused = asyncio.create_task(state.tool.invoke({"value": "refused"}))
        await asyncio.wait_for(recovering.wait(), 2)
        state.fail_after_execution = True
        state.release_accepted.set()
        unknown, recovered = await asyncio.wait_for(asyncio.gather(accepted, refused), 3)
        assert not unknown.success
        assert not recovered.success and "reinitialized" in recovered.error
        assert state.initialized == 2
        assert [p["arguments"]["value"] for p in state.executed] == ["held"]
        fresh = mcp_loader.get_mcp_tools_for_server(state.tool.server_name)[0]
        assert (await fresh.invoke({"value": "new"})).success
        assert [p["arguments"]["value"] for p in state.executed] == ["held", "new"]
    finally:
        state.release_accepted.set()
        for task in (accepted, refused):
            if task is not None:
                task.cancel()
        await asyncio.gather(*(task for task in (accepted, refused) if task is not None), return_exceptions=True)


@pytest.mark.parametrize("search_server", ["generic"], indirect=True)
@pytest.mark.parametrize("fail", [False, True])
async def test_recovery_notifies_host_after_settling(search_server, fail):
    state = search_server
    state.expired.add("1")
    state.fail_initialize = fail
    notices = []
    with mcp_loader.bind_mcp_recovery_notifications(
        lambda: notices.append(mcp_loader._mcp_status[state.tool.server_name].state),
    ):
        result = await state.tool.invoke({"value": "one"})
    assert not result.success and not state.executed
    assert notices == ["failed" if fail else "connected"]
    assert mcp_loader._mcp_recovery_notification.get() is None


@pytest.mark.parametrize("search_server", ["generic"], indirect=True)
async def test_stalled_reinitialization_leaves_another_acp_session_responsive(search_server, tmp_path):
    import socket
    from acp import PROTOCOL_VERSION
    from acp.agent.connection import AgentSideConnection
    from acp.client.connection import ClientSideConnection
    from box_agent.acp import BoxACPAgent
    from box_agent.acp.stdio_compat import StdioTransport
    from box_agent.config import Config, AgentConfig, LLMConfig, ToolsConfig, MCPConfig
    from box_agent.schema import FunctionCall, StreamEvent, ToolCall
    from tests.test_acp_mcp_apps import Connection

    state = search_server
    state.expired.add("1")
    state.stall_initialize = asyncio.Event()
    state.tool._execute_timeout = 1
    from dataclasses import replace
    definition = mcp_loader._mcp_server_definitions[state.tool.server_name]
    mcp_loader._mcp_server_definitions[state.tool.server_name] = replace(
        definition, config={**definition.config, "connect_timeout": 2},
    )

    class Model:
        model = "offline-recovery-fixture"
        max_output_tokens = 100

        async def generate_stream(self, messages, tools=None, **kwargs):
            recovering = any(m.role == "user" and "recover" in str(m.content) for m in messages)
            discovered = next((m for m in messages if m.role == "tool" and m.tool_call_id == "discover"), None)
            if recovering and discovered is None:
                call = ToolCall(id="discover", type="function", function=FunctionCall(
                    name="tool_search", arguments={"tool_names": [state.tool.name]}))
            elif recovering and not any(m.role == "tool" and m.tool_call_id == "recover-call" for m in messages):
                target = next(row for row in json.loads(discovered.content)["activated"]
                              if row["name"] == state.tool.name)
                call = ToolCall(id="recover-call", type="function", function=FunctionCall(
                    name="call_tool", arguments={"tool_ref": target["tool_ref"],
                                                 "arguments_json": json.dumps({"value": "one"})}))
            else:
                yield StreamEvent(type="text", delta="Ready.")
                yield StreamEvent(type="finish", finish_reason="stop")
                return
            yield StreamEvent(type="finish", finish_reason="tool", tool_calls=[call])

    notified = asyncio.Event()

    class Callbacks(Connection):
        async def ext_notification(self, method, params):
            await super().ext_notification(method, params)
            if method == "mcp/status_changed":
                notified.set()

    callbacks = Callbacks()
    config = Config(llm=LLMConfig(api_key="fixture-unused"),
        agent=AgentConfig(workspace_dir=str(tmp_path), max_steps=3, enable_memory=False, tool_interface_version=2),
        tools=ToolsConfig(enable_sub_agent=False, mcp=MCPConfig(deferred_loading_enabled=False)))
    host = BoxACPAgent(callbacks, config, Model(), [state.tool], "system")
    local, remote = socket.socketpair()
    client_reader, client_writer = await asyncio.open_connection(sock=local)
    agent_reader, agent_writer = await asyncio.open_connection(sock=remote)

    def bind(connection):
        host._conn = connection
        return host

    server = AgentSideConnection(bind, StdioTransport(agent_reader, agent_writer))
    client = ClientSideConnection(callbacks, StdioTransport(client_reader, client_writer))
    pending = None
    try:
        await client.initialize(PROTOCOL_VERSION)
        first = await client.new_session(str(tmp_path))
        pending = asyncio.create_task(client.prompt(first.session_id, [{"type": "text", "text": "recover"}]))
        await asyncio.wait_for(state.stall_initialize.wait(), 3)
        peer_dir = tmp_path / "peer"
        peer_dir.mkdir()
        second = await asyncio.wait_for(client.new_session(str(peer_dir)), 2)
        before = len(callbacks.updates)
        reply = await asyncio.wait_for(client.prompt(second.session_id, [{"type": "text", "text": "reply"}]), 2)
        assert reply.stop_reason == "end_turn"
        assert any(u.get("sessionUpdate") == "agent_message_chunk" for u in callbacks.updates[before:])
        assert not pending.done()
        await asyncio.wait_for(pending, 5)
        assert ("mcp/status_changed", {}) not in callbacks.notifications
        await asyncio.wait_for(asyncio.gather(*tuple(mcp_loader._mcp_recovery_jobs)), 3)
        assert state.initialized == 2 and len(state.calls) == 1
        await asyncio.wait_for(notified.wait(), 1)
        assert ("mcp/status_changed", {}) in callbacks.notifications
        assert state.tool.name not in host._sessions[second.session_id].agent.tools
    finally:
        if pending is not None:
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
        await host.aclose()
        await client.close()
        await server.close()
        client_writer.close()
        agent_writer.close()
        await asyncio.gather(client_writer.wait_closed(), agent_writer.wait_closed())


@pytest.mark.parametrize('search_server', ['generic'], indirect=True)
@pytest.mark.parametrize('deferred', [False, True])
async def test_model_continues_with_a_fresh_call_after_recovery(search_server, monkeypatch, tmp_path, deferred):
    import json
    from box_agent.acp import BoxACPAgent
    from box_agent.config import Config, AgentConfig, LLMConfig, ToolsConfig, MCPConfig
    from box_agent.schema import FunctionCall, StreamEvent, ToolCall
    from tests.test_acp_mcp_apps import Connection
    state = search_server
    state.expired.add('1')
    monkeypatch.setenv('BOX_AGENT_HOME', str(tmp_path))
    monkeypatch.setenv('BOX_AGENT_SESSION_TRACE_ENABLED', '0')
    monkeypatch.setattr('box_agent.agent.get_mcp_tool_catalog', lambda: state.catalog)
    class Model:
        model='offline-ref-probe'
        max_output_tokens=100
        receipts={}
        refs=[]
        async def generate_stream(self, messages, tools=None, **kwargs):
            for message in messages:
                if message.role=='tool':
                    self.receipts[message.tool_call_id]=message.content
            if 'discover-old' not in self.receipts:
                ident,name,args='discover-old','tool_search',{'tool_names':[state.tool.name]}
            elif 'initial' not in self.receipts:
                old=next(row for row in json.loads(self.receipts['discover-old'])['activated'] if row['name']==state.tool.name)['tool_ref']
                self.refs.append(old)
                ident,name,args='initial','call_tool',{'tool_ref':old,'arguments_json':json.dumps({'value':'initial'})}
            elif 'discover-new' not in self.receipts:
                ident,name,args='discover-new','tool_search',{'tool_names':[state.tool.name]}
            elif 'fresh' not in self.receipts:
                new=next(row for row in json.loads(self.receipts['discover-new'])['activated'] if row['name']==state.tool.name)['tool_ref']
                self.refs.append(new)
                ident,name,args='fresh','call_tool',{'tool_ref':new,'arguments_json':json.dumps({'value':'initial'})}
            else:
                yield StreamEvent(type='text',delta='Done.')
                yield StreamEvent(type='finish',finish_reason='stop')
                return
            yield StreamEvent(type='finish',finish_reason='tool',tool_calls=[ToolCall(id=ident,type='function',function=FunctionCall(name=name,arguments=args))])
    model=Model()
    callbacks=Connection()
    config=Config(llm=LLMConfig(api_key='unused-fixture'),
        agent=AgentConfig(workspace_dir=str(tmp_path),max_steps=8,enable_memory=False,tool_interface_version=2),
        tools=ToolsConfig(enable_sub_agent=False,mcp=MCPConfig(deferred_loading_enabled=deferred)))
    host=BoxACPAgent(callbacks,config,model,[state.tool],'system')
    try:
        session=await host.new_session(str(tmp_path))
        result=await host.prompt(session.session_id,[{'type':'text','text':'probe'}])
        assert model.refs[0] != model.refs[1]
        assert 'reinitialized' in model.receipts['initial'] and 'search result' in model.receipts['fresh']
        assert [p['arguments']['value'] for p in state.executed]==['initial']
        assert state.initialized==2
        assert result.stop_reason == 'end_turn'
    finally:
        await host.aclose()


@pytest.mark.parametrize("search_server", ["generic"], indirect=True)
@pytest.mark.parametrize("interruption", ["cancel", "timeout"])
async def test_stopped_waiter_does_not_cancel_shared_initialize(search_server, monkeypatch, interruption):
    import httpx

    state = search_server
    state.expired.add("1")
    state.barrier = asyncio.Event()
    state.tool._execute_timeout = 3
    both, initializing, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    rejected, jobs, notices = [], {}, {"a": [], "b": []}
    reconnect = mcp_loader.reconnect_mcp_server
    start = mcp_loader._start_mcp_recovery
    factory = mcp_loader._mcp_http_client_options(state.tool._server_url)["httpx_client_factory"]

    def finite_factory(**kwargs):
        client = factory(**kwargs)
        send = client._transport.handle_async_request

        async def handle(request):
            if request.method == "POST" and json.loads(request.content)["method"] == "initialize":
                initializing.set()
                await asyncio.wait_for(release.wait(), 2)
            return await send(request)

        client._transport = httpx.MockTransport(handle)
        return client

    def observe_start(*args, **kwargs):
        job = start(*args, **kwargs)
        jobs[asyncio.current_task()] = job
        return job

    async def observe_reconnect(*args, **kwargs):
        rejected.append(asyncio.current_task())
        if len(rejected) == 2:
            both.set()
        await both.wait()
        return await reconnect(*args, **kwargs)

    async def invoke(label):
        with mcp_loader.bind_mcp_recovery_notifications(
            lambda: notices[label].append(mcp_loader._mcp_status[state.tool.server_name].state),
        ):
            return await state.tool.invoke({"value": label})

    monkeypatch.setattr(mcp_loader, "_mcp_http_client_options", lambda _: {"httpx_client_factory": finite_factory})
    monkeypatch.setattr(mcp_loader, "_start_mcp_recovery", observe_start)
    monkeypatch.setattr(mcp_loader, "reconnect_mcp_server", observe_reconnect)
    calls = [asyncio.create_task(invoke(label)) for label in ("a", "b")]
    try:
        async def wait_for_posts():
            while state.waiting != 2:
                await asyncio.sleep(0)
        await asyncio.wait_for(wait_for_posts(), 1)
        state.barrier.set()
        await asyncio.wait_for(initializing.wait(), 1)
        # Both jobs have real 404 receipts; the last arrival opens the barrier
        # and takes the service lock before the first waiting job resumes.
        owner = next(call for call in calls if jobs[call] is rejected[-1])
        peer = next(call for call in calls if call is not owner)
        if interruption == "cancel":
            owner.cancel()
            with pytest.raises(asyncio.CancelledError):
                await owner
        else:
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(owner, 0.01)
        assert not peer.done()
        assert notices == {"a": [], "b": []}
        release.set()
        result = await asyncio.wait_for(peer, 2)
        assert not result.success and "tool_search" in result.error
        assert state.initialized == 2 and not state.executed
        assert notices == {"a": ["connected"], "b": ["connected"]}
        assert not mcp_loader._mcp_recovery_jobs
        fresh = mcp_loader.get_mcp_tools_for_server(state.tool.server_name)[0]
        assert (await fresh.invoke({"value": "fresh"})).success
        assert [p["arguments"]["value"] for p in state.executed] == ["fresh"]
    finally:
        release.set()
        for call in calls:
            call.cancel()
        await asyncio.gather(*calls, return_exceptions=True)


@pytest.mark.parametrize("search_server", ["generic"], indirect=True)
async def test_global_cleanup_stops_recovery_after_waiter_leaves(search_server):
    state = search_server
    state.expired.add("1")
    state.stall_initialize = asyncio.Event()
    call = asyncio.create_task(state.tool.invoke({"value": "old"}))
    try:
        await asyncio.wait_for(state.stall_initialize.wait(), 2)
        call.cancel()
        await asyncio.gather(call, return_exceptions=True)
        assert mcp_loader._mcp_recovery_jobs
        await asyncio.wait_for(mcp_loader.cleanup_mcp_connections(), 2)
        assert not mcp_loader._mcp_recovery_jobs
        assert not mcp_loader._mcp_connections
        assert not state.executed
    finally:
        call.cancel()
        await asyncio.gather(call, return_exceptions=True)


@pytest.mark.parametrize("search_server", ["generic"], indirect=True)
@pytest.mark.parametrize("waiting_for", ["initialize", "peer"])
@pytest.mark.parametrize("compat_timeout", [False, True], ids=["default", "py310"])
async def test_original_deadline_preserves_rejected_outcome_and_background_recovery(
    search_server, monkeypatch, waiting_for, compat_timeout,
):
    state = search_server
    if compat_timeout:
        monkeypatch.setattr(mcp_loader, "_timeout", mcp_loader._timeout_compat)
    release = asyncio.Event()
    accepted = None
    notices = []
    expected_writes = []
    if waiting_for == "initialize":
        state.stall_initialize = asyncio.Event()
        state.release_initialize = release
    else:
        state.hold_accepted = asyncio.Event()
        state.release_accepted = release
        accepted = asyncio.create_task(state.tool.invoke({"value": "held"}))
        expected_writes = ["held"]
    try:
        if accepted is not None:
            await asyncio.wait_for(state.hold_accepted.wait(), 2)
        state.expired.add("1")
        state.tool._execute_timeout = 0.1
        with mcp_loader.bind_mcp_recovery_notifications(
            lambda: notices.append(mcp_loader._mcp_status[state.tool.server_name].state),
        ):
            result = await asyncio.wait_for(state.tool.invoke({"value": "rejected"}), 2)
        assert not result.success
        assert "recovery wait timed out" in result.error
        assert "original 0.1s tool deadline" in result.error
        assert "The rejected call was not executed" in result.error
        assert "tool_search" in result.error
        assert "execution timed out" not in result.error
        if accepted is None:
            assert state.stall_initialize.is_set()
        else:
            assert not accepted.done()
        assert [p["arguments"]["value"] for p in state.executed] == expected_writes
        jobs = tuple(mcp_loader._mcp_recovery_jobs)
        assert len(jobs) == 1 and not jobs[0].done()
        assert notices == []

        release.set()
        if accepted is not None:
            assert (await asyncio.wait_for(accepted, 2)).success
        await asyncio.wait_for(asyncio.gather(*jobs), 2)
        assert not mcp_loader._mcp_recovery_jobs
        assert notices == ["connected"]
        assert state.initialized == 2
        assert [p["arguments"]["value"] for p in state.executed] == expected_writes
        fresh = mcp_loader.get_mcp_tools_for_server(state.tool.server_name)[0]
        assert (await fresh.invoke({"value": "fresh"})).success
        assert [p["arguments"]["value"] for p in state.executed] == [*expected_writes, "fresh"]
    finally:
        release.set()
        if accepted is not None:
            accepted.cancel()
            await asyncio.gather(accepted, return_exceptions=True)


@pytest.mark.parametrize("search_server", ["generic"], indirect=True)
async def test_business_deadline_does_not_claim_the_call_was_rejected(search_server):
    state = search_server
    state.hold_accepted, state.release_accepted = asyncio.Event(), asyncio.Event()
    state.tool._execute_timeout = 0.1
    try:
        result = await asyncio.wait_for(state.tool.invoke({"value": "held"}), 2)
        assert not result.success
        assert "MCP tool execution timed out after 0.1s" in result.error
        assert "not executed" not in result.error
        assert [p["arguments"]["value"] for p in state.executed] == ["held"]
        assert not mcp_loader._mcp_recovery_jobs
        assert state.initialized == 1
    finally:
        state.release_accepted.set()


@pytest.mark.parametrize("search_server", ["generic"], indirect=True)
async def test_recovery_wait_timeout_preserves_rejected_call_outcome(search_server, monkeypatch):
    state = search_server
    state.hold_accepted, state.release_accepted = asyncio.Event(), asyncio.Event()
    monkeypatch.setattr(mcp_loader, "_MCP_CONNECTION_CLOSE_TIMEOUT", 0.03)
    accepted = asyncio.create_task(state.tool.invoke({"value": "held"}))
    try:
        await asyncio.wait_for(state.hold_accepted.wait(), 1)
        state.expired.add("1")
        result = await asyncio.wait_for(state.tool.invoke({"value": "rejected"}), 1)
        assert not result.success
        assert "recovery wait timed out after 0.03s" in result.error
        assert "The rejected call was not executed" in result.error
        assert "execution timed out" not in result.error
        assert "300" not in result.error
        assert state.initialized == 1 and not accepted.done()
        assert [p["arguments"]["value"] for p in state.executed] == ["held"]
        state.release_accepted.set()
        assert (await asyncio.wait_for(accepted, 1)).success
    finally:
        state.release_accepted.set()
        accepted.cancel()
        await asyncio.gather(accepted, return_exceptions=True)
