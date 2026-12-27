"""Schedule writes must survive lost replies without blind resubmission."""

import asyncio
from unittest.mock import AsyncMock

import pytest
from mcp import types

from box_agent.tools.mcp_loader import MCPTool
from box_agent.tools.mcp_session import HttpServerError, ReplyBodyLost, RequestNotSent
from box_agent.tools.schedule_policy import scheduled_turn

TASK = "019b4d31-7b01-7000-8000-000000000001"
CREATE = {"name": "report", "prompt": "summarize", "cron": "0 1 * * *"}
DAILY = {"name": "report", "prompt": "summarize", "cron_expr": "0 9 * * *"}


def tool(session, name, **options):
    return MCPTool("alias", "schedule", {"type": "object"}, session, remote_name=name,
                   server_name="schedule", system_mcp=True, server_url="http://server:8081", **options)


def reply(error=False, **meta):
    return types.CallToolResult(content=[types.TextContent(type="text", text="error" if error else "ok")],
                                isError=error, _meta=meta)


@pytest.mark.parametrize("name,args,lookup", [
    ("create_schedule", CREATE, "list_schedules"),
    ("run_schedule", {"id": TASK}, "list_schedule_runs"),
])
@pytest.mark.parametrize("lost", [
    HttpServerError(502), ReplyBodyLost("lost"), TimeoutError(),
    reply(True, scheduleWriteOutcome="unknown"),
])
async def test_lost_write_only_blocks_same_operation_in_this_turn(name, args, lookup, lost):
    session = AsyncMock()
    session.call_tool.side_effect = [lost, reply(), reply(), reply()]
    with scheduled_turn(False):
        first = await tool(session, name).execute(**args)
        assert not first.success and "SCHEDULE_WRITE_OUTCOME_UNKNOWN" in first.error
        assert lookup in first.error
        assert (await tool(session, lookup).execute()).success
        # Rebuilt tool objects and equivalent arguments must share the guard.
        retry = dict(CREATE, cron="0  1 * * *", fire_at=None) if name == "create_schedule" else {"id": TASK.upper()}
        second = await tool(session, name).execute(**retry)
        assert not second.success and second._invocation_rejected
        assert session.call_tool.await_count == 2
        different = dict(CREATE, name="other") if name == "create_schedule" else {"id": TASK[:-1]+"2"}
        assert (await tool(session, name).execute(**different)).success
    with scheduled_turn(False):
        assert (await tool(session, name).execute(**args)).success
    assert session.call_tool.await_count == 4


@pytest.mark.parametrize("rejected", [RequestNotSent("not sent"), reply(True)])
async def test_explicit_rejection_does_not_reserve_write(rejected):
    session = AsyncMock()
    session.call_tool.side_effect = [rejected, reply()]
    with scheduled_turn(False):
        create = tool(session, "create_schedule")
        result = await create.execute(**CREATE)
        assert not result.success and "OUTCOME_UNKNOWN" not in result.error
        assert (await create.execute(**CREATE)).success
    assert session.call_tool.await_count == 2


async def test_parallel_duplicate_and_cancelled_write_are_not_resent():
    started = asyncio.Event()

    async def stall(*args, **kwargs):
        started.set()
        await asyncio.Event().wait()

    session = AsyncMock()
    session.call_tool.side_effect = stall
    with scheduled_turn(False):
        run = tool(session, "run_schedule")
        pending = asyncio.create_task(run.execute(id=TASK))
        await asyncio.wait_for(started.wait(), 2)
        assert (await asyncio.wait_for(run.execute(id=TASK), 1))._invocation_rejected
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
        assert (await asyncio.wait_for(run.execute(id=TASK), 1))._invocation_rejected
        assert session.call_tool.await_count == 1


async def test_same_instant_with_different_offset_and_unrelated_server():
    session = AsyncMock()
    session.call_tool.side_effect = [ReplyBodyLost("lost"), reply()]
    args = {"name": "once", "prompt": "report"}
    with scheduled_turn(False):
        create = tool(session, "create_schedule")
        assert not (await create.execute(**args, fire_at="2099-01-01T09:00:00+08:00")).success
        assert (await create.execute(**args, fire_at="2099-01-01T01:00:00Z"))._invocation_rejected
        custom = MCPTool("custom", "custom", {}, session, server_name="schedule", remote_name="create_schedule")
        assert (await custom.execute(**args, fire_at="2099-01-01T01:00:00Z")).success
    assert session.call_tool.await_count == 2


@pytest.mark.parametrize("original,retry", [
    (dict(DAILY, cron_expr="0 09 * * 1,2,"), dict(DAILY, cron_expr="0 9 * * 1,2,")),
    (dict(DAILY, cron_expr="0 9 * * MON,TUE,"), dict(DAILY, cron_expr="0 9 * * 1,2")),
    (dict(DAILY, cron_expr="0 9 * * 1-5"), dict(DAILY, cron_expr="0 9 * * MON-FRI")),
    (dict(DAILY, cron_expr="0 9 * JAN,MAR Mon-Fri"),
     dict(DAILY, cron_expr="0 0 09 * 3,01 5,4,3,2,1")),
    (dict(DAILY, cron_expr="*/15 9 * * SUN"), dict(DAILY, cron_expr="0,15,30,45 9 * * 0")),
    (dict(DAILY, cron_expr="5/20 9 * * *"), dict(DAILY, cron_expr="5,25,45 9 * * *")),
    (dict(CREATE, cron="0 9-17/2 * * MON-FRI"),
     dict(DAILY, cron_expr="0 9,11,13,15,17 ? * 1-5", timezone="UTC")),
    (DAILY, dict(DAILY, cron_expr="0 09 * * *")),
    (dict(DAILY, cron_expr="00 00 09 * * *"), DAILY),
    (dict(CREATE, cron="05,00 09-17/02 * JAN MON-FRI"),
     dict(CREATE, cron="0,5 9-17/2 * jan mon-fri")),
    (DAILY, dict(DAILY, cron_expr="0  0 9 * * *", trigger_type="cron", timezone="Asia/Shanghai")),
    (DAILY, dict(DAILY, cron_expr="CRON_TZ=Asia/Shanghai 0 9 * * *")),
    (DAILY, dict(CREATE, cron="TZ=Asia/Shanghai 0 9 * * *")),
    (CREATE, dict(DAILY, cron_expr=CREATE["cron"], timezone="UTC")),
    (CREATE, dict(CREATE, cron_expr=CREATE["cron"])),
    (DAILY, dict(DAILY, execution_agent="remote_agent", workspace_dir="", skill_names=[],
                 source_bindings=[], uploaded_files=None, model_binding=None, connector_ids=[])),
    ({"fire_at": "2099-01-01 09:00:00"}, {"trigger_type": "once", "fire_at": "2099-01-01T01:00:00Z"}),
    ({"fire_at": "2099-01-01T09:00:00"}, {"fire_at": "2099-01-01T09:00:00+08:00"}),
    (dict(DAILY, model_binding={"model": "m", "source": "builtin"}, connector_ids=["a", "b"]),
     dict(DAILY, model_binding={"source": "builtin", "model": "m", "maxTokens": 0}, connector_ids=["b", "a"])),
    (dict(DAILY, uploaded_files=[{"name": "a", "path": "p/uploads/a"}]),
     dict(DAILY, uploaded_files=[{"path": "p/uploads/a", "name": "a", "size": 0}])),
    (dict(DAILY, uploaded_files=[{"name": "a", "path": "p/uploads/a", "size": 512}]),
     dict(DAILY, uploaded_files=[{"name": "a", "path": "p/uploads/a"}])),
    (dict(DAILY, source_bindings=[dict(type="local_file", relative_paths=["p/a"], selected_at="10:00")]),
     dict(DAILY, source_bindings=[dict(type="local_file", relative_paths=["p/a"], selected_at="10:05")])),
    (dict(DAILY, source_bindings=[dict(type="local_file", relative_paths=["p/a"], title="data",
                                     token="fixture", url="https://example.org", source_id="1")]),
     dict(DAILY, source_bindings=[dict(type="local_file", relative_paths=["p/a"])])),
    (dict(DAILY, model_binding=dict(source="builtin", model="m"),
          model_selection=dict(kind="hosted", id="m", label="Reports", modelName="Model")),
     dict(DAILY, model_binding=dict(source="builtin", model="m"), model_selection=dict(kind="hosted", id="m"))),
])
async def test_equivalent_create_after_lost_reply_is_not_resent(original, retry):
    session = AsyncMock()
    session.call_tool.side_effect = [ReplyBodyLost("lost"), reply()]
    with scheduled_turn(False):
        base = {"name": "report", "prompt": "summarize"}
        first = await tool(session, "create_schedule").execute(**(base | original))
        assert "SCHEDULE_WRITE_OUTCOME_UNKNOWN" in first.error
        duplicate = await tool(session, "create_schedule").execute(**(base | retry))
        assert not duplicate.success and duplicate._invocation_rejected
        assert session.call_tool.await_count == 1


@pytest.mark.parametrize("first,other", [
    (dict(DAILY, cron_expr="0 9 * * 1,2,"), dict(DAILY, cron_expr="0 9 * * 1,3")),
    (dict(DAILY, cron_expr="0 9 * * MON-FRI"), dict(DAILY, cron_expr="0 9 * * SAT,SUN")),
    (dict(DAILY, cron_expr="0 9 * * MON"), dict(DAILY, cron_expr="0 9 1-31 * MON")),
    (dict(DAILY, cron_expr="0 9 * JAN *"), dict(DAILY, cron_expr="0 9 * FEB *")),
    (dict(DAILY, cron_expr="0 9 * * MON-FRI"), dict(DAILY, cron_expr="0 9 * * 1-5", prompt="translate")),
    (DAILY, dict(DAILY, cron_expr="01 09 * * *")),
    (dict(DAILY, cron_expr="0 09-17/02 * * *"), dict(DAILY, cron_expr="0 9-17/3 * * *")),
    (DAILY, dict(DAILY, cron_expr="0 10 * * *")),
    (DAILY, dict(DAILY, cron_expr="30 0 9 * * *")),
    (DAILY, dict(DAILY, timezone="Europe/Paris")),
    (DAILY, dict(CREATE, cron=DAILY["cron_expr"])),  # UTC vs Asia/Shanghai
    (DAILY, {"name": "report", "prompt": "summarize", "trigger_type": "manual"}),
    (DAILY, dict(DAILY, workspace_dir="annual")),
    (DAILY, dict(DAILY, skill_names=["report"])),
    (DAILY, dict(DAILY, connector_ids=["news"])),
    (dict(DAILY, source_bindings=[{"type": "local_file", "relative_paths": ["p/a"]}]),
     dict(DAILY, source_bindings=[{"type": "local_file", "relative_paths": ["p/b"]}])),
    (DAILY, dict(DAILY, uploaded_files=[{"name": "a", "path": "p/uploads/a"}])),
    (dict(DAILY, uploaded_files=[dict(name="a", path="p/uploads/a")]),
     dict(DAILY, uploaded_files=[dict(name="b", path="p/uploads/a")])),
    (dict(DAILY, uploaded_files=[dict(name="a", path="p/uploads/a")]),
     dict(DAILY, uploaded_files=[dict(name="a", path="p/uploads/b")])),
    (dict(DAILY, model_binding=dict(source="builtin", model="m"), model_selection=dict(kind="preset", id="a")),
     dict(DAILY, model_binding=dict(source="builtin", model="m"), model_selection=dict(kind="preset", id="b"))),
    (DAILY, dict(DAILY, model_binding={"source": "builtin", "model": "m"})),
    (dict(DAILY, model_binding={"source": "builtin", "model": "m", "maxTokens": 4096}),
     dict(DAILY, model_binding={"source": "builtin", "model": "m", "maxTokens": 8192})),
    (dict(DAILY, model_binding={"source": "builtin", "model": "m"}),
     dict(DAILY, model_binding={"source": "builtin", "model": "m"}, model_selection={"kind": "hosted", "id": "m"})),
])
async def test_different_schedule_configuration_can_proceed(first, other):
    session = AsyncMock()
    session.call_tool.side_effect = [reply(True, scheduleWriteOutcome="unknown"), reply()]
    with scheduled_turn(False):
        create = tool(session, "create_schedule")
        assert not (await create.execute(**first)).success
        assert (await create.execute(**other)).success
        assert (await create.execute(**first))._invocation_rejected
        assert session.call_tool.await_count == 2


@pytest.mark.parametrize("expression", ["@daily", "0 9 * * FUNDAY", "*/0 9 * * *", "0-999999999 9 * * *"])
async def test_unrecognized_cron_is_forwarded_and_still_guarded(expression):
    session = AsyncMock()
    session.call_tool.side_effect = [ReplyBodyLost("lost"), reply()]
    args = dict(DAILY, cron_expr=expression)
    with scheduled_turn(False):
        create = tool(session, "create_schedule")
        assert "SCHEDULE_WRITE_OUTCOME_UNKNOWN" in (await create.execute(**args)).error
        assert session.call_tool.await_args.kwargs["arguments"] == args
        assert (await create.execute(**args))._invocation_rejected
        assert (await tool(session, "list_schedules").execute()).success
        assert session.call_tool.await_count == 2


@pytest.mark.parametrize("expression", ["00 09 * * MON-FRI", "00 09 * * MON-FRI,"])
async def test_pending_create_preserves_wire_arguments_and_releases_on_success(expression):
    started, release = asyncio.Event(), asyncio.Event()

    async def submit(name, arguments, **kwargs):
        if not started.is_set():
            started.set()
            await release.wait()
        return reply()

    session = AsyncMock()
    session.call_tool.side_effect = submit
    with scheduled_turn(False):
        create = tool(session, "create_schedule")
        args = dict(DAILY, cron_expr=expression, connector_ids=["news", "crm"],
                    source_bindings=[dict(type="local_file", relative_paths=["p/a"], title="report")])
        first = asyncio.create_task(create.execute(**args))
        try:
            await asyncio.wait_for(started.wait(), 2)
            retry = dict(DAILY, cron_expr="0 9 * * 1-5", timezone="Asia/Shanghai", connector_ids=["crm", "news"],
                         source_bindings=[dict(type="local_file", relative_paths=["p/a"])])
            assert (await create.execute(**retry))._invocation_rejected
            assert (await create.execute(**dict(args, timezone="UTC"))).success
            sent = session.call_tool.await_args_list[0].kwargs["arguments"]
            assert sent == args
            assert sent["cron_expr"] == expression
            assert sent["source_bindings"][0]["title"] == "report"
        finally:
            release.set()
            assert (await first).success
        assert (await create.execute(**retry)).success
        assert session.call_tool.await_count == 3
