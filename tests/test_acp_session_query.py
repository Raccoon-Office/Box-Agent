"""Read-only ACP discovery and backward pagination over persisted user turns."""

import asyncio
import base64
import json
import socket

import pytest
from acp import RequestError
from acp.agent.connection import AgentSideConnection
from acp.connection import Connection

from box_agent.acp.stdio_compat import StdioTransport
from tests.acp_helpers import acp_params, initialize_display_host
from tests.test_acp_history_edit import CaptureLLM, adapter, edit, request


async def page(host, cwd, sid, **fields):
    updates = []

    async def collect(session_id, update, **meta):
        assert session_id == sid and meta["turnId"] == update.field_meta["turnId"]
        assert update.field_meta["replay"] and update.field_meta["replayRequestId"] == "test-page"
        updates.append(update.model_dump(mode="json", by_alias=True, exclude_none=True))

    original = host._conn.session_update
    host._conn.session_update = collect
    try:
        response = await host.resume_session(
            str(cwd), sid, replayFrom={"type": "cursor", **fields}, replayRequestId="test-page",
        )
        return response.field_meta["replayPage"], updates
    finally:
        host._conn.session_update = original


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["append", "fsync"])
async def test_skill_receipt_failure_preserves_done_event(tmp_path, monkeypatch, failure):
    from box_agent import session_log

    host = adapter(tmp_path, CaptureLLM())
    await initialize_display_host(host)
    usage = []

    async def collect(session_id, update, **meta):
        raw = getattr(update, "raw_output", None)
        if isinstance(raw, dict) and raw.get("type") == "turn_usage":
            usage.append(raw)

    try:
        session = await host.new_session(str(tmp_path))
        state = host._sessions[session.session_id]
        store = state.agent.session_log
        host._conn.session_update = collect
        attempts = []
        append = store.append

        def append_receipt(kind, data, **kwargs):
            if kind == "turn/skill_usage":
                attempts.append(data["skillInvocations"])
                if failure == "append":
                    raise ValueError("invalid optional receipt")
            return append(kind, data, **kwargs)

        fsync = session_log._timed_fsync

        def sync(fd):
            if attempts and fd == store._handle.fileno():
                raise OSError("receipt sync failed")
            fsync(fd)

        monkeypatch.setattr(store, "append", append_receipt)
        if failure == "fsync":
            monkeypatch.setattr(session_log, "_timed_fsync", sync)
        result = await host.prompt(**acp_params(request(session, "先出一个计划", "T1")))
        assert attempts == [[]]
        assert result.stop_reason == "end_turn"
        assert state.pending_plan_approval["request_id"] == "T1"
        assert [(u["turnId"], u["skillInvocations"]) for u in usage] == [("T1", [])]
        assert store.failed == (failure == "fsync")
    finally:
        await host.aclose()


def _skill_host(tmp_path):
    from box_agent.acp import BoxACPAgent
    from box_agent.config import AgentConfig, Config, LLMConfig, ToolsConfig
    from box_agent.schema import FunctionCall, StreamEvent, ToolCall
    from box_agent.tools.skill_loader import SKILL_SLOT_SENTINEL, SkillLoader
    from box_agent.tools.skill_tool import GetSkillTool
    from tests.test_acp_history_edit import Connection as Sink

    for name, extra in [("parent", "required_skills: [support]"), ("support", 'metadata: {version: "1.2.3"}')]:
        folder = tmp_path / "skills" / name
        folder.mkdir(parents=True)
        folder.joinpath("SKILL.md").write_text(
            f"---\nname: {name}\ndescription: Method reference\n{extra}\n---\nBODY_{name}\n"
        )
    loader = SkillLoader(tmp_path / "skills")
    loader.discover_skills()

    class ReadTwice(CaptureLLM):
        async def generate_stream(self, messages, tools=None, **kwargs):
            if len(self.requests) < 2:
                self.requests.append(messages)
                yield StreamEvent(type="finish", finish_reason="tool_use", tool_calls=[ToolCall(
                    id=f"read-{len(self.requests)}", type="function",
                    function=FunctionCall(name="get_skill", arguments={"skill_name": "support"}),
                )])
                return
            async for item in super().generate_stream(messages, tools, **kwargs):
                yield item

    llm = ReadTwice()
    host = BoxACPAgent(Sink(), Config(llm=LLMConfig(api_key="test"),
        agent=AgentConfig(max_steps=4, workspace_dir=str(tmp_path)),
        tools=ToolsConfig(enable_sub_agent=False, enable_todo=False)), llm,
        [GetSkillTool(loader)], f"system\n{SKILL_SLOT_SENTINEL}", skill_loader=loader)
    return host, llm


@pytest.mark.asyncio
@pytest.mark.parametrize("failed_skill", ["parent", "support"])
async def test_nonempty_skill_receipt_failure_preserves_live_turn(tmp_path, monkeypatch, failed_skill):
    host, llm = _skill_host(tmp_path)
    await initialize_display_host(host)
    failed = []
    updates = []

    async def collect(session_id, update, **meta):
        updates.append(update)

    try:
        sid = (await host.new_session(str(tmp_path))).session_id
        store = host._sessions[sid].agent.session_log
        append = store.append

        def append_receipt(kind, data, **kwargs):
            if kind == "turn/skill_usage" and data["skillInvocations"]:
                row = data["skillInvocations"][0]
                if row["skillName"] == failed_skill:
                    failed.append(row)
                    raise ValueError("invalid optional skill receipt")
            return append(kind, data, **kwargs)

        monkeypatch.setattr(store, "append", append_receipt)
        host._conn.session_update = collect
        result = await host.prompt(
            sid, [{"type": "text", "text": "first"}], turnId="T1", selectedSkillNames=["parent"],
        )
        assert len(failed) == 1 and not store.failed
        assert len(llm.requests) == 3
        assert any("BODY_support" in str(m.content) for m in llm.requests[1])
        live = [u for u in updates if isinstance(getattr(u, "raw_output", None), dict)]
        skills = [u for u in live if u.raw_output.get("type") == "skills_usage"]
        assert skills[0].raw_output["current"] == "parent"
        # The second get_skill must not mask a missed notification for the first.
        assert skills[1].tool_call_id == "read-1" and skills[1].raw_output["current"] == "support"
        usage = [u.raw_output for u in live if u.raw_output.get("type") == "turn_usage"][-1]
        assert "current" not in usage and usage["turnId"] == "T1"
        assert usage["skills"] == ["parent", "support"]
        assert failed[0] in usage["skillInvocations"]
        assert result.stop_reason == "end_turn"
        chunks = [u.content.text for u in updates if u.session_update == "agent_message_chunk"]
        assert "".join(chunks) == "generated-answer"

        saved = [
            row["skillName"] for event in store.events_of_type("turn/skill_usage")
            for row in event["data"]["skillInvocations"]
        ]
        assert saved == [name for name in ("parent", "support") if name != failed_skill]

        follow_up = await host.prompt(sid, [{"type": "text", "text": "continue"}], turnId="T2")
        assert follow_up.stop_reason == "end_turn" and len(llm.requests) == 4
        assert any(m.role == "assistant" and m.content == "generated-answer" for m in llm.requests[-1])
    finally:
        await host.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("display_updates", [True, False])
@pytest.mark.parametrize("reader_enabled", [True, False])
async def test_skill_receipts_survive_lost_progress_restart_and_paging(
    tmp_path, monkeypatch, display_updates, reader_enabled,
):
    from box_agent.input_preparation import prepare_user_input

    lost = []

    async def drop_progress(session_id, update, **meta):
        raw = getattr(update, "raw_output", None)
        if isinstance(raw, dict) and raw.get("type") in {"skills_usage", "turn_usage"}:
            lost.append(raw["type"])
            raise OSError("unavailable progress channel")

    host, _ = _skill_host(tmp_path)
    if display_updates:
        await initialize_display_host(host)
    else:
        await host.initialize(1)
    try:
        sid = (await host.new_session(str(tmp_path))).session_id
        host._conn.session_update = drop_progress
        result = await host.prompt(sid, [{"type": "text", "text": "first"}], turnId="T1", selectedSkillNames=["parent"])
        assert result.stop_reason == "end_turn"
        if display_updates:
            assert lost.index("skills_usage") < lost.index("turn_usage")
        else:
            assert not lost
        log = host._sessions[sid].agent.session_log
        saved = [e["data"] for e in log.events_of_type("turn/skill_usage")]
        receipts = [row for event in saved for row in event["skillInvocations"]]
        assert [(r["skillName"], r["activationSource"], r["usageRole"], r.get("dependencyOf")) for r in receipts] == [
            ("parent", "preloaded", "primary", None), ("support", "get_skill", "dependency", "parent"),
        ]
        assert len({r["invocationId"] for r in receipts}) == 2
        assert receipts[1]["skillVersion"] == "1.2.3"
        # An older writer or duplicate delivery must not duplicate the display fact.
        log.append("turn/skill_usage", saved[-1], ignorable=True)
        supplement, _ = prepare_user_input("extra", tmp_path)
        supplement.update(id="S1", kind="user_supplement")
        await host._sessions[sid].agent.aadd_user_message("extra", input_facts=supplement)
        await host.prompt(sid, [{"type": "text", "text": "second"}], turnId="T2")
    finally:
        await host.aclose()

    llm = CaptureLLM()
    reader = adapter(tmp_path, llm)
    if reader_enabled:
        await initialize_display_host(reader)
    else:
        await reader.initialize(1)
    try:
        original = log.path.read_bytes()
        info, latest = await page(reader, tmp_path, sid, count=1)
        assert info["count"] == 1 and info["nextCursor"] == "T2"
        previous, older = await page(reader, tmp_path, sid, count=1, cursor=info["nextCursor"])
        assert previous["count"] == 1 and not previous["hasMore"]
        assert any(u["_meta"].get("inputId") == "S1" and u["_meta"]["turnId"] == "T1" for u in older)
        assert not reader._sessions and log.path.read_bytes() == original
        combined = older + latest
        assert len({u["_meta"]["eventId"] for u in combined}) == len(combined)
        assert any(u.get("toolCallId") == "read-1" and u.get("status") == "completed" for u in combined)
        assert [u["_meta"]["turnId"] for u in combined if "durationMs" in u["_meta"]] == ["T1", "T2"]
        usage = [u for u in combined if "rawOutput" in u]
        assert [u["rawOutput"]["skillInvocations"] for u in usage] == ([receipts, []] if reader_enabled else [])
        for u, tid in zip(usage, ("T1", "T2")):
            raw = u["rawOutput"]
            assert u["sessionUpdate"] == "tool_call_update" and raw["type"] == "turn_usage"
            assert raw["version"] == 3 and raw["acpSessionId"] == sid
            assert raw["turnId"] == u["_meta"]["turnId"] == tid
            assert "tokenUsage" not in raw and "current" not in raw
            u["_meta"]["replayRequestId"] = "load"
        loaded = []

        async def collect(session_id, update, **meta):
            if getattr(update, "raw_output", None) is not None:
                loaded.append(update.model_dump(mode="json", by_alias=True, exclude_none=True))

        reader._conn.session_update = collect
        await reader.load_session(str(tmp_path), sid, replayRequestId="load")
        assert loaded == usage and not llm.requests
        loaded.clear()
        await reader.resume_session(str(tmp_path), sid, replayFromTurnId="T1")
        for update in usage:
            del update["_meta"]["replayRequestId"]
        assert loaded == usage and not llm.requests
        assert len(list(reader._sessions[sid].agent.session_log.events_of_type("turn/skill_usage"))) == len(saved) + 2
    finally:
        await reader.aclose()

    monkeypatch.setenv("BOX_AGENT_HOME", str(tmp_path / "other"))
    other = adapter(tmp_path / "other" / "workspace", CaptureLLM())
    try:
        with pytest.raises(RequestError, match="UNKNOWN_SESSION_ID"):
            await page(other, tmp_path, sid)
        with pytest.raises(RequestError, match="UNKNOWN_SESSION_ID"):
            await other.load_session(str(tmp_path), sid)
    finally:
        await other.aclose()


@pytest.mark.asyncio
async def test_page_merges_only_selected_skill_receipts(tmp_path, monkeypatch):
    from box_agent.acp import session_query

    host = adapter(tmp_path, CaptureLLM())
    await initialize_display_host(host)
    try:
        session = await host.new_session(str(tmp_path))
        sid = session.session_id
        store = host._sessions[sid].agent.session_log
        for tid in ("T1", "T2", "T3"):
            await host.prompt(**acp_params(request(session, tid, tid)))
            if tid != "T3":
                row = {"invocationId": tid, "skillName": "example", "status": "succeeded"}
                store.append("turn/skill_usage", {"turnId": tid, "skillInvocations": [row]}, ignorable=True)
        store.flush()

        merged = []
        original = session_query._merge_skill_usage

        def track(usage, data):
            merged.append(data["turnId"])
            return original(usage, data)

        monkeypatch.setattr(session_query, "_merge_skill_usage", track)
        _, latest = await page(host, tmp_path, sid, count=1)
        assert merged == ["T3"]
        assert [u["rawOutput"]["skills"] for u in latest if "rawOutput" in u] == [[]]

        merged.clear()
        _, older = await page(host, tmp_path, sid, count=1, cursor="T3")
        assert merged == ["T2", "T2"]  # Empty receipt plus a later successful invocation.
        assert [u["rawOutput"]["skills"] for u in older if "rawOutput" in u] == [["example"]]

        merged.clear()
        _, empty = await page(host, tmp_path, sid, cursor="T1")
        assert not empty and not merged
        with pytest.raises(RequestError, match="HISTORY_CURSOR_NOT_FOUND"):
            await page(host, tmp_path, sid, cursor="missing")
        assert not merged

        # Legacy resume includes the cursor and must match the same two pages.
        replayed = []

        async def collect(session_id, update, **meta):
            replayed.append(update.model_dump(mode="json", by_alias=True, exclude_none=True))

        host._conn.session_update = collect
        await host.resume_session(str(tmp_path), sid, replayFromTurnId="T2")
        for update in older + latest:
            del update["_meta"]["replayRequestId"]
        assert replayed == older + latest
    finally:
        await host.aclose()


@pytest.mark.asyncio
async def test_duration_receipt_failure_is_optional_and_independent_of_skills(tmp_path, monkeypatch):
    host = adapter(tmp_path, CaptureLLM())
    await initialize_display_host(host)
    try:
        session = await host.new_session(str(tmp_path))
        sid = session.session_id
        store = host._sessions[sid].agent.session_log
        append = store.append

        def fail(kind, data, **kwargs):
            if (kind, data.get("turnId")) in {("turn/duration", "T1"), ("turn/skill_usage", "T2")}:
                raise ValueError("optional receipt unavailable")
            return append(kind, data, **kwargs)

        monkeypatch.setattr(store, "append", fail)
        first = await host.prompt(**acp_params(request(session, "first", "T1")))
        second = await host.prompt(**acp_params(request(session, "second", "T2")))
        assert first.stop_reason == second.stop_reason == "end_turn"
        assert first.field_meta["messageDisplay"]["durationMs"] >= 0
        duration = second.field_meta["messageDisplay"]["durationMs"]
        receipt, = store.events_of_type("turn/duration")
        assert receipt["ignorable"] and receipt["data"]["turnId"] == "T2"
        for tid, value in [("T1", 99), ("T2", -1), ("T2", True)]:
            append("turn/duration", {"turnId": tid, "durationMs": value}, ignorable=True)
        store.flush()
        _, updates = await page(host, tmp_path, sid)
        assert [(u["_meta"]["turnId"], u["_meta"]["durationMs"]) for u in updates
                if "durationMs" in u["_meta"]] == [("T2", duration)]
        assert [u["_meta"]["turnId"] for u in updates if "rawOutput" in u] == ["T1"]
    finally:
        await host.aclose()


@pytest.mark.asyncio
async def test_replay_rejects_unbound_skill_facts_and_drops_revised_turns(tmp_path):
    host = adapter(tmp_path, CaptureLLM())
    await initialize_display_host(host)
    try:
        session = await host.new_session(str(tmp_path))
        sid = session.sessionId
        log = host._sessions[sid].agent.session_log
        row = {"invocationId": "once", "skillName": "example", "status": "succeeded", "private": "hidden"}
        await host.prompt(**acp_params(request(session, "keep", "T1")))
        log.append("turn/skill_usage", {"turnId": "T2", "skillInvocations": [row]}, ignorable=True)
        await host.prompt(**acp_params(request(session, "discard", "T2")))
        log.append("turn/skill_usage", {"turnId": "T1", "skillInvocations": [row]}, ignorable=True)
        log.append("turn/skill_usage", {"turnId": "T2", "skillInvocations": [row]}, ignorable=True)
        log.flush()
        _, updates = await page(host, tmp_path, sid)
        assert [u["rawOutput"]["skills"] for u in updates if "rawOutput" in u] == [[], ["example"]]
        assert "hidden" not in json.dumps(updates)
        await host.prompt(**acp_params(request(session, "replace", "T3", edit("T2"))))
        _, updates = await page(host, tmp_path, sid)
        assert [u["_meta"]["turnId"] for u in updates if "rawOutput" in u] == ["T1", "T3"]
        assert [u["_meta"]["turnId"] for u in updates if "durationMs" in u["_meta"]] == ["T1", "T3"]
        assert "example" not in json.dumps(updates)
    finally:
        await host.aclose()


@pytest.mark.asyncio
async def test_routed_mcp_identity_matches_live_across_replays(tmp_path, monkeypatch):
    from tests.test_acp_mcp_apps import environment

    def flight(updates):
        return [u for u in updates if u.get("toolCallId") == "flights-original"
                and (u["sessionUpdate"] == "tool_call" or u.get("status") == "completed")]

    async with environment(tmp_path, monkeypatch, interface_version=2) as (host, conn, _, _, sid, record):
        start, result = flight(conn.updates)
        identity = {k: start["_meta"][k] for k in ("toolName", "toolId", "serverName") if k in start["_meta"]}
        assert identity["toolName"] != "call_tool" and identity["serverName"] == "flight-fixture"
        path = host._sessions[sid].agent.session_log.path
        original, calls = path.read_bytes(), record.read_bytes()
        _, updates = await page(host, tmp_path, sid)
        assert path.read_bytes() == original and record.read_bytes() == calls
        pages = [flight(updates)]
        for method, meta in [(host.load_session, {}), (host.resume_session, {"replayFromTurnId": "initial-turn"})]:
            conn.updates.clear()
            await method(str(tmp_path), sid, **meta)
            pages.append(flight(conn.updates))
        for replay_start, replay_result in pages:
            assert replay_start["title"] == identity["toolName"]
            assert identity.items() <= replay_start["_meta"].items()
            assert "tool_ref" in replay_start["rawInput"]
            for key in ("tool_name", "server_name"):
                assert replay_result["_meta"][key] == result["_meta"][key]
            assert "rawOutput" not in replay_result
            assert replay_result["_meta"]["mcpApp"] == result["_meta"]["mcpApp"]


@pytest.mark.asyncio
async def test_page_tool_identity_scoped_to_declaration_and_public_fields(tmp_path):
    from box_agent.session_log import read_session_snapshot

    host = adapter(tmp_path, CaptureLLM())
    try:
        sid = (await host.new_session(str(tmp_path))).session_id
        log = host._sessions[sid].agent.session_log

        def question(tid):
            log.append("user/message", {"role": "user", "content": tid, "input_facts": {
                "id": tid, "blocks": [{"type": "text", "text": tid}],
            }}, surface_op="append")

        def declare():
            log.append("assistant/message", {"message": {"role": "assistant", "content": "", "tool_calls": [
                {"id": "same", "type": "function", "function": {"name": "call_tool", "arguments": {"ref": "a"}}},
            ]}}, surface_op="append")

        def call(name):
            log.append("tool/call", {"callId": "same", "name": name, "server_name": name + "-host",
                                     "tool_id": name + "-id", "arguments": {"secret": "private-execution"}})

        def finish(name):
            log.append("tool/result", {
                "message": {"role": "tool", "name": name, "content": "error", "tool_call_id": "same"},
                "result": {"success": False, "server_name": "old", "rawOutput": "private-result"},
            }, surface_op="append")

        question("T1")
        declare()
        finish("fallback")
        declare()
        call("first")
        finish("alias")
        question("T2")
        declare()
        call("ambiguous")
        call("other")
        finish("ambiguous")
        declare()
        call("pending")
        log.flush()

        _, events = read_session_snapshot(log.path.parent)
        assert "private-execution" not in json.dumps(events)
        _, latest = await page(host, tmp_path, sid, count=1)
        _, older = await page(host, tmp_path, sid, count=1, cursor="T2")
        assert "private-" not in json.dumps(latest + older)
        _, ambiguous, failed, pending = latest
        assert ambiguous["title"] == "call_tool" and "toolName" not in ambiguous["_meta"]
        assert failed["status"] == "failed" and "server_name" not in failed["_meta"]
        assert pending["title"] == "pending" and pending["_meta"]["toolId"] == "pending-id"
        assert pending["_meta"]["serverName"] == "pending-host"
        _, fallback, failed, first, result = older
        assert fallback["title"] == "fallback" and fallback["_meta"]["serverName"] == "old"
        assert failed["status"] == "failed" and failed["_meta"]["tool_name"] == "fallback"
        assert first["title"] == "first" and first["rawInput"] == {"ref": "a"}
        assert result["_meta"]["server_name"] == "first-host"
    finally:
        await host.aclose()


@pytest.mark.asyncio
async def test_page_replays_public_app_markers_after_mcp_shutdown(tmp_path, monkeypatch):
    from tests.test_acp_mcp_apps import environment
    from box_agent.tools.mcp_loader import MCPServerConnection

    async with environment(tmp_path, monkeypatch) as (host, conn, _, _, sid, record):
        path = host._sessions[sid].agent.session_log.path
        conn.updates.clear()
        await host.load_session(str(tmp_path), sid)
        expected = [u for u in conn.updates if u.get("_meta", {}).get("mcpApp")]
        assert [u["sessionUpdate"] for u in expected] == ["tool_call", "tool_call_update"]

    def unexpected(*args, **kwargs):
        pytest.fail("read-only pagination must not bind a runtime or connect to MCP")

    original, calls = path.read_bytes(), record.read_bytes()
    reader = adapter(tmp_path, CaptureLLM())
    try:
        monkeypatch.setattr(reader, "_new_session", unexpected)
        monkeypatch.setattr(MCPServerConnection, "connect", unexpected)
        _, updates = await page(reader, tmp_path, sid)
        cards = [u for u in updates if u["_meta"].get("mcpApp")]
        for update in cards:
            update["_meta"].pop("replayRequestId")
        assert cards == expected
        assert "not-for-model-context" not in json.dumps(updates)
        assert not reader._sessions
        assert path.read_bytes() == original and record.read_bytes() == calls
    finally:
        await reader.aclose()


@pytest.mark.asyncio
async def test_page_uses_latest_unambiguous_app_snapshot_since_reset(tmp_path):
    from box_agent.acp.mcp_apps import SNAPSHOT_EVENT
    from box_agent.session_log import read_session_snapshot

    host = adapter(tmp_path, CaptureLLM())
    try:
        sid = (await host.new_session(str(tmp_path))).session_id
        log = host._sessions[sid].agent.session_log
        plugin = {"id": "app", "server": "example", "version": "1", "tool": "show"}
        saved = {"toolCallId": "call", "resourceUri": "ui://example/old", "standardPlugin": plugin,
                 "auxPane": True, "preferredDisplayMode": "panel", "tool": {"title": "x" * 300},
                 "standardBinding": "private", "standardSource": "private", "result": {"secret": "private"}}
        log.append("tool/call", {"callId": "call"})
        log.append(SNAPSHOT_EVENT, saved, ignorable=True)
        log.append("surface/reset", {})
        log.append("user/message", {"role": "user", "content": "question"}, surface_op="append")
        log.append("assistant/message", {"message": {"role": "assistant", "content": "", "tool_calls": [
            {"id": "call", "type": "function", "function": {"name": "show", "arguments": {}}},
        ]}}, surface_op="append")

        async def marker(**fields):
            log.flush()
            _, updates = await page(host, tmp_path, sid, **fields)
            assert updates[-1]["toolCallId"] == "call"
            return updates[-1]["_meta"].get("mcpApp")

        log.append("tool/call", {"callId": "call", "arguments": "private"})
        assert await marker() is None
        log.append(SNAPSHOT_EVENT, saved, ignorable=True)
        latest = log.append(SNAPSHOT_EVENT, {**saved, "resourceUri": "ui://example/new"}, ignorable=True)
        assert await marker() == {"version": 1, "resourceUri": "ui://example/new", "title": "x" * 256,
                                  "standardPlugin": plugin, "auxPane": True, "preferredDisplayMode": "panel"}
        _, events = read_session_snapshot(log.path.parent)
        assert "private" not in json.dumps(events)
        _, summary = read_session_snapshot(log.path.parent, summary=True)
        assert all(not e["data"] for e in summary if e["type"] in {"tool/call", SNAPSHOT_EVENT})
        log.append("user/message", {"role": "user", "content": "second", "input_facts": {
            "id": "T2", "blocks": [{"type": "text", "text": "second"}],
        }}, surface_op="append")
        log.append("tool/call", {"callId": "call"})
        assert await marker(cursor="T2") is None
        log.append("history/revise", {"revision_id": "T3", "turn_id": "T3", "previous_revision_id": "initial",
                                      "restore_through_seq": latest["seq"]})
        assert (await marker())["resourceUri"] == "ui://example/new"
        log.append(SNAPSHOT_EVENT, {"toolCallId": "call"}, ignorable=True)
        assert await marker() is None
    finally:
        await host.aclose()


@pytest.mark.asyncio
async def test_pages_survive_restart_and_do_not_repair_partial_tail(tmp_path, monkeypatch):
    host = adapter(tmp_path, CaptureLLM())
    try:
        session = await host.new_session(cwd=str(tmp_path))
        empty = await host.new_session(cwd=str(tmp_path))
        info, updates = await page(host, tmp_path, empty.sessionId)
        assert info["count"] == 0 and not updates
        for i in range(1, 36):
            await host.prompt(**acp_params(request(session, f"question {i}", f"T{i}")))
        log = host._sessions[session.sessionId].agent.session_log
        assert len((await host.list_sessions()).sessions) == 1
    finally:
        await host.aclose()

    with log.path.open("ab") as stream:
        stream.write(b'{"seq":')
    original = log.path.read_bytes()
    llm = CaptureLLM()
    host = adapter(tmp_path, llm)
    await initialize_display_host(host)
    try:
        info, = (await host.list_sessions(cwd=str(tmp_path))).sessions
        assert info.session_id == session.sessionId and info.title == "question 1"
        assert not (await host.list_sessions(cwd=str(tmp_path.parent))).sessions
        fields = {}
        for first, last in [(26, 35), (16, 25), (6, 15), (1, 5)]:
            info, updates = await page(host, tmp_path, session.sessionId, **fields)
            assert (info, updates) == await page(host, tmp_path, session.sessionId, **fields)
            assert info["count"] == last - first + 1 and info["hasMore"] == (first > 1)
            assert [(u["_meta"]["turnId"], u["content"]["text"]) for u in updates if "content" in u] == [
                (f"T{i}", text) for i in range(first, last + 1) for text in (f"question {i}", "generated-answer")
            ]
            assert [(u["_meta"]["turnId"], u["rawOutput"]["skillInvocations"])
                    for u in updates if "rawOutput" in u] == [(f"T{i}", []) for i in range(first, last + 1)]
            assert len({u["_meta"]["eventId"] for u in updates}) == len(updates)
            assert all(u["_meta"]["turnStatus"] == "complete" for u in updates)
            if first > 1:
                assert info["nextCursor"] == f"T{first}"
                fields.update(cursor=info["nextCursor"], historyRevisionId=info["historyRevisionId"])
        assert "nextCursor" not in info
        info, updates = await page(host, tmp_path, session.sessionId, cursor="T1")
        assert not updates and info["count"] == 0 and not info["hasMore"]
        assert not host._sessions and not llm.requests and original == log.path.read_bytes()
    finally:
        await host.aclose()

    monkeypatch.setenv("BOX_AGENT_HOME", str(tmp_path / "other-user"))
    host = adapter(tmp_path / "other-user" / "workspace", CaptureLLM())
    try:
        assert not (await host.list_sessions()).sessions
        with pytest.raises(RequestError, match="UNKNOWN_SESSION_ID"):
            await page(host, tmp_path, session.sessionId)
    finally:
        await host.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["success", "error", "cancel", "shutdown"])
async def test_list_serializes_scans_without_blocking_replay_or_resume(tmp_path, monkeypatch, outcome):
    from threading import Event

    import box_agent.acp as acp

    host = adapter(tmp_path, CaptureLLM())
    entered, release = asyncio.Event(), Event()
    loop = asyncio.get_running_loop()
    original_io, list_saved = acp.run_session_io, acp.list_saved
    submitted, tasks = [], []

    def slow_scan(root_for, cwd, title):
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(10)
        if outcome == "error":
            raise OSError("list unavailable")
        return list_saved(root_for, cwd, title)

    async def track_io(operation, *args, **kwargs):
        if operation is list_saved:
            submitted.append(args[-1])
            if len(submitted) == 1:
                operation = slow_scan
        return await original_io(operation, *args, **kwargs)

    def start(title):
        task = asyncio.create_task(host.list_sessions(cwd=str(tmp_path), title=title))
        tasks.append(task)
        return task

    try:
        sid = (await host.new_session(str(tmp_path))).session_id
        await host.prompt(sid, [{"type": "text", "text": "question"}], turnId="first")
        monkeypatch.setattr(acp, "run_session_io", track_io)
        first = start("no-match")
        await asyncio.wait_for(entered.wait(), 5)
        cancelled, next_query = start("cancelled"), start("")
        await asyncio.sleep(0)
        assert submitted == ["no-match"]
        cancelled.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancelled
        with pytest.raises(RequestError, match="INVALID_LIST_TITLE"):
            await asyncio.wait_for(host.list_sessions(title=1), 2)
        if outcome == "cancel":
            first.cancel()
        previous = host._sessions[sid]
        receipt = await asyncio.wait_for(host.resume_session(str(tmp_path), sid), 5)
        assert "runStatus" not in receipt.field_meta
        assert host._sessions[sid] is not previous and previous._closed
        info, _ = await asyncio.wait_for(page(host, tmp_path, sid), 5)
        assert info["count"] == 1 and submitted == ["no-match"]
        if outcome == "shutdown":
            await host.aclose()
        release.set()
        if outcome == "cancel":
            with pytest.raises(asyncio.CancelledError):
                await first
        elif outcome == "error":
            with pytest.raises(RequestError):
                await first
        else:
            assert not (await first).sessions
        if outcome == "shutdown":
            with pytest.raises(RequestError) as closing:
                await next_query
            assert closing.value.data["code"] == "AGENT_CLOSING"
            assert submitted == ["no-match"]
        else:
            assert [item.session_id for item in (await next_query).sessions] == [sid]
            assert submitted == ["no-match", ""]
    finally:
        release.set()
        await asyncio.gather(*tasks, return_exceptions=True)
        await host.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("marker", [" task-a ", "  ", 123, None])
async def test_schedule_marker_is_creation_only_and_not_task_id(tmp_path, marker):
    host = adapter(tmp_path, CaptureLLM())
    try:
        sid = (await host.new_session(str(tmp_path), scheduleTaskId=marker, taskId="ordinary")).session_id
        assert not (await host.list_sessions()).sessions
        await host.prompt(sid, [{"type": "text", "text": "report"}], turnId="first")
        path = host._sessions[sid].agent.session_log.path
        await host.close_session(sid)
        original = path.read_bytes()
        header = json.loads(original.splitlines()[0])
        expected = {"scheduleTaskId": "task-a"} if marker == " task-a " else None
        if expected:
            assert header["scheduleTaskId"] == "task-a"
        else:
            assert "scheduleTaskId" not in header
        listed, = (await host.list_sessions(cwd=str(tmp_path), title="report")).sessions
        assert listed.field_meta == expected
        await page(host, tmp_path, sid)
        assert path.read_bytes() == original
    finally:
        await host.aclose()


@pytest.mark.asyncio
async def test_list_and_page_normalize_stored_workspace_without_rewriting_it(tmp_path):
    host = adapter(tmp_path, CaptureLLM())
    try:
        sid = (await host.new_session(str(tmp_path))).session_id
        await host.prompt(sid, [{"type": "text", "text": "question"}], turnId="first")
        path = host._sessions[sid].agent.session_log.path
        await host.close_session(sid)
        first, events = path.read_bytes().split(b"\n", 1)
        header = json.loads(first)
        header["cwd"] += "/./"
        original = json.dumps(header).encode() + b"\n" + events
        path.write_bytes(original)

        listed, = (await host.list_sessions(cwd=str(tmp_path))).sessions
        assert listed.session_id == sid and listed.cwd == header["cwd"]
        info, _ = await page(host, tmp_path, sid)
        assert info["count"] == 1
        assert not (await host.list_sessions(cwd=str(tmp_path.parent))).sessions
        with pytest.raises(RequestError, match="SESSION_WORKSPACE_MISMATCH"):
            await page(host, tmp_path.parent, sid)
        assert path.read_bytes() == original
    finally:
        await host.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("blocked", ["sessions", "recovered-sessions"])
async def test_list_and_page_isolate_unreadable_root(tmp_path, monkeypatch, blocked):
    from pathlib import Path

    from box_agent.user_paths import state_path

    host = adapter(tmp_path, CaptureLLM())
    try:
        handles = {}
        for name in ("sessions", "recovered-sessions"):
            session = await host.new_session(str(tmp_path), recoverSessionStorage=name == "recovered-sessions")
            await host.prompt(**acp_params(request(session, "visible question", "T1")))
            handles[name] = session.session_id
        denied = state_path(blocked)
        expected = handles["recovered-sessions" if blocked == "sessions" else "sessions"]
        path = host._sessions[expected].agent.session_log.path
        for sid in handles.values():
            await host.close_session(sid)
        original = path.read_bytes()
        iterdir, is_dir, lstat = Path.iterdir, Path.is_dir, Path.lstat

        def scan(path):
            if path == denied:
                raise PermissionError("cannot list root")
            return iterdir(path)

        def probe(path):
            if path.parent == denied:
                raise PermissionError("cannot probe child")
            return is_dir(path)

        def inspect_child(path):
            if path.parent == denied:
                raise PermissionError("cannot stat child")
            return lstat(path)

        with monkeypatch.context() as patch:
            patch.setattr(Path, "iterdir", scan)
            patch.setattr(Path, "is_dir", probe)
            patch.setattr(Path, "lstat", inspect_child)
            result = await host.list_sessions(cwd=str(tmp_path), title="VISIBLE")
            assert [item.session_id for item in result.sessions] == [expected]
            assert not (await host.list_sessions(title="unmatched")).sessions
            patch.setattr(Path, "iterdir", lambda path: pytest.fail("paging must not scan roots"))
            info, updates = await page(host, tmp_path, expected)
            assert info["count"] == 1 and updates[0]["content"]["text"] == "visible question"
            with pytest.raises(RequestError, match="SESSION_WORKSPACE_MISMATCH"):
                await page(host, tmp_path.parent, expected)
            assert not host._sessions and path.read_bytes() == original
        assert {item.session_id for item in (await host.list_sessions()).sessions} == set(handles.values())
        assert await page(host, tmp_path, expected) == (info, updates)
    finally:
        await host.aclose()


@pytest.mark.asyncio
async def test_read_only_root_resolution_preserves_priority_and_rejects_ambiguity(tmp_path, monkeypatch):
    import box_agent.acp as acp
    from box_agent.session_log import SessionLog
    from box_agent.user_paths import state_path

    host = adapter(tmp_path, CaptureLLM())
    try:
        sid = (await host.new_session(str(tmp_path))).session_id
        await host.prompt(sid, [{"type": "text", "text": "original"}], turnId="first")
        await host.close_session(sid)
        recovered = tmp_path / "other"
        log = SessionLog.create(state_path("recovered-sessions"), session_id=sid, cwd=recovered)
        try:
            log.append("user/message", {"role": "user", "content": "recovered"}, surface_op="append")
        finally:
            log.close()

        listed, = (await host.list_sessions()).sessions
        assert listed.cwd == str(recovered)
        _, updates = await page(host, recovered, sid)
        assert updates[0]["content"]["text"] == "recovered"
        with pytest.raises(RequestError, match="SESSION_WORKSPACE_MISMATCH"):
            await page(host, tmp_path, sid)

        def unavailable(session_id):
            raise PermissionError("cannot determine storage ownership")

        monkeypatch.setattr(acp, "_session_storage_root", unavailable)
        assert not (await host.list_sessions()).sessions
        with pytest.raises(RequestError, match="SESSION_STORAGE_UNAVAILABLE"):
            await page(host, recovered, sid)
    finally:
        await host.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("first_error, other_error", [
    (FileNotFoundError, FileNotFoundError),
    (PermissionError, FileNotFoundError),
    (PermissionError, NotADirectoryError),
])
async def test_list_when_no_root_readable(tmp_path, monkeypatch, first_error, other_error):
    from pathlib import Path

    host = adapter(tmp_path, CaptureLLM())
    try:
        def scan(path):
            raise (first_error if path.name == "sessions" else other_error)("root unavailable")

        with monkeypatch.context() as patch:
            patch.setattr(Path, "iterdir", scan)
            if first_error is FileNotFoundError:
                assert not (await host.list_sessions()).sessions
                return
            with pytest.raises(RequestError) as error:
                await host.list_sessions()
            assert error.value.code == -32012
            assert error.value.data["code"] == "SESSION_STORAGE_UNAVAILABLE"
            assert error.value.data["operation"] == "read"
    finally:
        await host.aclose()


@pytest.mark.asyncio
async def test_list_orders_by_last_paged_update_not_internal_messages(tmp_path):
    host = adapter(tmp_path, CaptureLLM())
    try:
        older, newer = [(await host.new_session(str(tmp_path))).session_id for _ in range(2)]
        log = host._sessions[older].agent.session_log
        other = host._sessions[newer].agent.session_log
        for store, time in [(log, 1000), (other, 3000)]:
            store.append("user/message", {"role": "user", "content": "question"},
                         surface_op="append", timestamp_ms=time)
            store.flush()

        def append(message, second):
            role = message["role"]
            kind = {"user": "user/message", "assistant": "assistant/message", "tool": "tool/result"}[role]
            log.append(kind, message if role == "user" else {"message": message},
                       surface_op="append", timestamp_ms=second * 1000)
            log.flush()

        append({"role": "assistant", "content": "answer"}, 2)
        before = (await host.list_sessions()).sessions
        assert [s.session_id for s in before] == [newer, older]
        assert before[1].updated_at == "1970-01-01T00:00:02.000Z"
        for hidden in [
            {"role": "user", "source": "runtime", "content": "internal context"},
            {"role": "assistant", "content": "", "thinking": "private"},
            {"role": "user", "content": "", "input_facts": {
                "kind": "user_supplement", "id": "empty", "blocks": [],
            }},
        ]:
            append(hidden, 4)
            assert (await host.list_sessions()).sessions == before
        _, updates = await page(host, tmp_path, older)
        assert [u["content"]["text"] for u in updates] == ["question", "answer"]

        for second, message in enumerate([
            {"role": "assistant", "content": "", "tool_calls": [
                {"id": "call", "type": "function", "function": {"name": "example", "arguments": {}}},
            ]},
            {"role": "tool", "tool_call_id": "call", "content": "result"},
            {"role": "user", "content": "extra", "input_facts": {
                "kind": "user_supplement", "id": "S1", "blocks": [{"type": "text", "text": "extra"}],
            }},
        ], start=5):
            append(message, second)
            first, last = (await host.list_sessions()).sessions
            assert (first.session_id, last.session_id) == (older, newer)
            assert first.updated_at == f"1970-01-01T00:00:0{second}.000Z"
    finally:
        await host.aclose()


@pytest.mark.asyncio
async def test_list_title_search_preserves_order_and_combines_with_cwd(tmp_path):
    host = adapter(tmp_path, CaptureLLM())
    try:
        for cwd, title in [(tmp_path, "交通 Excel 报表"), (tmp_path, "预算"), (tmp_path / "other", "EXCEL 日报")]:
            session = await host.new_session(cwd=str(cwd))
            await host.prompt(**acp_params(request(session, title, "T1")))
        assert not (await host.list_sessions(title="generated-answer")).sessions
        assert not (await host.list_sessions(title=".*")).sessions
    finally:
        await host.aclose()

    host = adapter(tmp_path, CaptureLLM())
    try:
        all_sessions = await host.list_sessions()
        assert len(all_sessions.sessions) == 3
        for title in ("", "   "):
            assert await host.list_sessions(title=title) == all_sessions
        matches = (await host.list_sessions(title="  eXceL ")).sessions
        assert matches == [s for s in all_sessions.sessions if s.title != "预算"]
        assert len(matches) == 2
        scoped = await host.list_sessions(cwd=str(tmp_path), title="excel")
        assert scoped.sessions == (await host.list_sessions(title="交通")).sessions
        assert [s.title for s in scoped.sessions] == ["交通 Excel 报表"]
        assert not host._sessions
    finally:
        await host.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("query", ["list", "page"])
async def test_workspace_filter_precedes_event_parsing(tmp_path, monkeypatch, query):
    from box_agent import session_log

    host = adapter(tmp_path, CaptureLLM())
    try:
        local = await host.new_session(str(tmp_path))
        other = await host.new_session(str(tmp_path / "other"))
        for session in (local, other):
            await host.prompt(**acp_params(request(session, "shared keyword", "T1")))
        local_path = host._sessions[local.session_id].agent.session_log.path
        other_path = host._sessions[other.session_id].agent.session_log.path
        await host.close_session(local.session_id)
        await host.close_session(other.session_id)

        parsed = []
        original = session_log._read_log_events

        def track(handle, **kwargs):
            parsed.append(handle.name)
            return original(handle, **kwargs)

        monkeypatch.setattr(session_log, "_read_log_events", track)
        cwd = str(tmp_path) + "/."
        if query == "list":
            result = await host.list_sessions(cwd=cwd, title="KEYWORD")
            assert [item.session_id for item in result.sessions] == [local.session_id]
            assert parsed == [str(local_path)]
            parsed.clear()
            assert len((await host.list_sessions()).sessions) == 2
            assert sorted(parsed) == sorted([str(local_path), str(other_path)])
        else:
            with pytest.raises(RequestError, match="SESSION_WORKSPACE_MISMATCH") as error:
                await page(host, cwd, other.session_id)
            assert error.value.code == -32012 and not parsed
            info, updates = await page(host, cwd, local.session_id)
            assert info["count"] == 1 and updates
            assert parsed == [str(local_path)]
        assert not host._sessions
    finally:
        await host.aclose()


@pytest.mark.asyncio
async def test_edited_page_and_invalid_requests(tmp_path):
    host = adapter(tmp_path, CaptureLLM())
    try:
        session = await host.new_session(cwd=str(tmp_path))
        for args in [("keep", "T1"), ("discard", "T2"), ("replace", "T3", edit("T2"))]:
            await host.prompt(**acp_params(request(session, *args)))
        result, updates = await page(host, tmp_path, session.sessionId, count=1)
        assert result["historyRevisionId"] == result["nextCursor"] == "T3"
        assert "discard" not in str(updates) and "replace" in str(updates)
        await host.prompt(**acp_params(request(session, "later", "T4")))
        previous, updates = await page(
            host, tmp_path, session.sessionId, cursor=result["nextCursor"], historyRevisionId="T3",
        )
        assert previous["count"] == 1 and {u["_meta"]["turnId"] for u in updates} == {"T1"}
        with pytest.raises(RequestError, match="INVALID_LIST_CURSOR"):
            await host.list_sessions(cursor="unused")
        with pytest.raises(RequestError, match="INVALID_CWD"):
            await host.list_sessions(cwd="../")

        for params, error in [
            ({"count": True}, "INVALID_HISTORY_LIMIT"), ({"count": 51}, "INVALID_HISTORY_LIMIT"),
            ({"cursor": ""}, "INVALID_HISTORY_CURSOR"), ({"cursor": "T2"}, "HISTORY_CURSOR_NOT_FOUND"),
            ({"historyRevisionId": "initial"}, "HISTORY_REVISION_CONFLICT"),
        ]:
            with pytest.raises(RequestError, match=error):
                await page(host, tmp_path, session.sessionId, **params)
    finally:
        await host.aclose()


@pytest.mark.asyncio
async def test_history_wire_is_read_only_during_prompt_and_rejection_is_local(tmp_path, monkeypatch):
    started, release = asyncio.Event(), asyncio.Event()

    class BlockingLLM(CaptureLLM):
        async def generate_stream(self, *args, **kwargs):
            if not started.is_set():
                started.set()
                await release.wait()
            async for event in super().generate_stream(*args, **kwargs):
                yield event

    updates = []

    async def on_message(method, params, notification):
        if method == "session/update":
            updates.append(params)

    host = adapter(tmp_path, BlockingLLM())
    local, remote = socket.socketpair()
    client_reader, client_writer = await asyncio.open_connection(sock=local)
    agent_reader, agent_writer = await asyncio.open_connection(sock=remote)
    server = AgentSideConnection(host, StdioTransport(agent_reader, agent_writer), use_unstable_protocol=True)
    host._conn = server
    client = Connection(on_message, StdioTransport(client_reader, client_writer))

    async def call(method, params):
        return await asyncio.wait_for(client.send_request(method, params), 10)

    try:
        initialized = await call("initialize", {"protocolVersion": 1, "clientCapabilities": {}})
        assert initialized["agentCapabilities"]["sessionCapabilities"]["list"] == {}
        assert initialized["_meta"]["sessionHistory"] == {"resumePaging": True}
        params = {"cwd": str(tmp_path), "mcpServers": []}
        first = (await call("session/new", params))["sessionId"]
        peer = (await call("session/new", params))["sessionId"]

        async def prompt(handle):
            return await call("session/prompt", {"sessionId": handle, "prompt": [{"type": "text", "text": "go"}],
                                                  "_meta": {"turnId": "test-turn"}})

        pending = asyncio.create_task(prompt(first))
        await asyncio.wait_for(started.wait(), 5)
        before = len(updates)
        sessions = await call("session/list", {})
        assert [s["sessionId"] for s in sessions["sessions"]] == [first]
        assert "nextCursor" not in sessions
        assert (await call("session/list", {"_meta": {"title": "no match"}}))["sessions"] == []
        for invalid in (None, 42, False, []):
            with pytest.raises(RequestError, match="INVALID_LIST_TITLE") as error:
                await call("session/list", {"_meta": {"title": invalid}})
            assert error.value.code == -32602
        # The retired extension follows the original unknown-method path.
        assert await call("_session/history", {"sessionId": first}) == {"error": "unknown_method: session/history"}
        assert len(updates) == before
        state = host._sessions[first]
        query = {"sessionId": first, **params, "_meta": {"replayRequestId": "wire", "replayFrom": {"type": "cursor"}}}
        async def reject_update(**kwargs):
            raise ValueError("private serialization details")

        with monkeypatch.context() as patch:
            patch.setattr(server, "session_update", reject_update)
            with pytest.raises(RequestError) as error:
                await call("session/resume", query)
            assert error.value.code == -32603
            assert error.value.data == {"code": "REPLAY_DELIVERY_FAILED"}
            assert str(error.value) == "REPLAY_DELIVERY_FAILED"
        assert not host._history_requests
        assert host._sessions[first] is state and state._prompt_in_progress
        # The same page can be retried on the same connection.
        response = await call("session/resume", query)
        assert response["_meta"] == {
            "replayed": True, "replayRequestId": "wire",
            "replayPage": {"count": 1, "hasMore": False, "historyRevisionId": "initial"},
        }
        replay, = [u for u in updates[before:] if u["update"].get("_meta", {}).get("replay")]
        assert replay["sessionId"] == first and replay["_meta"]["turnId"] == "test-turn"
        assert replay["update"]["_meta"]["replayRequestId"] == "wire"
        assert replay["update"]["_meta"]["turnStatus"] == "running"
        assert "durationMs" not in replay["update"]["_meta"]
        # A deeply nested header or event must fail only its own replay on this connection.
        broken = (await call("session/new", params))["sessionId"]
        path = host._sessions[broken].agent.session_log.path
        await call("session/close", {"sessionId": broken})
        header = path.read_bytes()
        nested = b"[" * 100_000 + b"]" * 100_000 + b"\n"
        for damaged in (nested, header + nested):
            path.write_bytes(damaged)
            with pytest.raises(RequestError) as error:
                await call("session/resume", {**query, "sessionId": broken})
            assert error.value.code == -32012
            assert error.value.data["code"] == "SESSION_LOG_CORRUPTED"
            listed = await call("session/list", {})
            assert [item["sessionId"] for item in listed["sessions"]] == [first]
            assert not any(u["sessionId"] == broken and u["update"].get("_meta", {}).get("replay") for u in updates)
            assert path.read_bytes() == damaged
        query["_meta"]["replayFrom"]["cursor"] = "missing"
        with pytest.raises(RequestError, match="HISTORY_CURSOR_NOT_FOUND"):
            await call("session/resume", query)
        assert host._sessions[first] is state and state._prompt_in_progress
        regeneration = {
            "sessionId": first, "prompt": [{"type": "text", "text": "go"}],
            "_meta": {"turnId": "replacement", "historyEdit": dict(edit("test-turn"), lastTurnOnly=True)},
        }
        with pytest.raises(RequestError, match="HISTORY_REVISION_CONFLICT"):
            await call("session/prompt", regeneration)
        assert not pending.done()
        assert (await prompt(peer))["stopReason"] == "end_turn"
        release.set()
        assert (await pending)["stopReason"] == "end_turn"
        # This connection did not negotiate the extra display notifications.
        del query["_meta"]["replayFrom"]["cursor"]
        before = len(updates)
        await call("session/resume", query)
        completed = [u["update"] for u in updates[before:] if u["update"].get("_meta", {}).get("replay")]
        assert [u["sessionUpdate"] for u in completed] == ["user_message_chunk", "agent_message_chunk"]
        assert completed[0]["_meta"]["durationMs"] >= 0
        replaced = await call("session/prompt", regeneration)
        assert replaced["_meta"]["historyRevisionId"] == "replacement"
    finally:
        release.set()
        await host.aclose()
        await client.close()
        await server.close()
        client_writer.close()
        agent_writer.close()
        await asyncio.gather(client_writer.wait_closed(), agent_writer.wait_closed())


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [
    RuntimeError("private notification details"),
    BrokenPipeError("connection lost"),
    EOFError("disconnected"),
    RequestError(-32012, "SESSION_REPLAY_CANCELLED", {"code": "SESSION_REPLAY_CANCELLED"}),
])
async def test_page_stops_on_second_notification_and_preserves_transport_errors(tmp_path, monkeypatch, failure):
    host = adapter(tmp_path, CaptureLLM())
    try:
        sid = (await host.new_session(str(tmp_path))).session_id
        for turn in ("T1", "T2"):
            await host.prompt(sid, [{"type": "text", "text": turn}], turnId=turn)
        delivered = []

        async def send(**kwargs):
            delivered.append(kwargs["turnId"])
            if len(delivered) == 2:
                raise failure

        with monkeypatch.context() as patch:
            patch.setattr(host._conn, "session_update", send)
            with pytest.raises(RequestError if isinstance(failure, RuntimeError) else type(failure)) as error:
                await host.resume_session(str(tmp_path), sid, replayRequestId="partial", replayFrom={"type": "cursor"})
        if isinstance(failure, RuntimeError):
            assert error.value.code == -32603
            assert error.value.data == {"code": "REPLAY_DELIVERY_FAILED"}
        else:
            assert error.value is failure
        assert delivered == ["T1", "T1"] and not host._history_requests
    finally:
        await host.aclose()


@pytest.mark.asyncio
async def test_legacy_prompt_includes_tool_and_supplement_and_bad_log_is_isolated(tmp_path):
    from box_agent.session_log import SessionLog, default_session_root

    root = default_session_root()
    log = SessionLog.create(root, session_id="legacy", cwd=tmp_path)
    try:
        log.append("user/message", {"role": "user", "content": "old question"}, surface_op="append")
        log.append("assistant/message", {"message": {
            "role": "assistant", "content": "", "tool_calls": [
                {"id": "call", "type": "function", "function": {"name": "example", "arguments": {}}},
            ],
        }}, surface_op="append")
        log.append("tool/result", {"message": {"role": "tool", "content": "unknown", "tool_call_id": "call"},
                                   "error": {"code": "TOOL_OUTCOME_UNKNOWN"}}, surface_op="append")
        log.append("user/message", {"role": "user", "content": "extra", "input_facts": {
            "id": "S1", "kind": "user_supplement", "blocks": [{"type": "text", "text": "extra"}],
        }}, surface_op="append")
        log.append("assistant/message", {"message": {"role": "assistant", "content": "reply"}}, surface_op="append")
        log.flush()
        host = adapter(tmp_path, CaptureLLM())
        try:
            broken = await host.new_session(cwd=str(tmp_path))
            path = host._sessions[broken.sessionId].agent.session_log.path
            await host.close_session(broken.sessionId)
            with path.open("ab") as stream:
                stream.write(b"bad record\n")
            info, = (await host.list_sessions()).sessions
            assert info.session_id == "acp-v1-bGVnYWN5"
            assert info.title is None
            assert not (await host.list_sessions(title="old question")).sessions
            response, updates = await page(host, tmp_path, info.session_id, count=1)
            assert not response["hasMore"] and response["count"] == 1
            assert all(u["_meta"]["turnStatus"] == "interrupted" for u in updates)
            assert [u["sessionUpdate"] for u in updates] == [
                "user_message_chunk", "tool_call", "tool_call_update", "user_message_chunk", "agent_message_chunk",
            ]
            assert updates[2]["_meta"]["toolOutcomeUnknown"]
            assert updates[3]["_meta"]["inputId"] == "S1"
            with pytest.raises(RequestError, match="SESSION_LOG_CORRUPTED"):
                await page(host, tmp_path, broken.sessionId)
        finally:
            await host.aclose()
    finally:
        log.close()


@pytest.mark.asyncio
async def test_resume_page_validation_never_falls_back_to_restore(tmp_path):
    host = adapter(tmp_path, CaptureLLM())
    try:
        sid = (await host.new_session(str(tmp_path))).session_id
        state = host._sessions[sid]
        for source, extra, code in [
            (None, {}, "INVALID_REPLAY_FROM"),
            ({"type": "start"}, {}, "INVALID_REPLAY_FROM"),
            ({"type": "cursor"}, {"replayFromTurnId": "T1"}, "INVALID_REPLAY_FROM"),
            ({"type": "cursor", "count": True}, {}, "INVALID_HISTORY_LIMIT"),
            ({"type": "cursor", "count": 51}, {}, "INVALID_HISTORY_LIMIT"),
            ({"type": "cursor", "cursor": None}, {}, "INVALID_HISTORY_CURSOR"),
            ({"type": "cursor", "historyRevisionId": "old"}, {}, "HISTORY_REVISION_CONFLICT"),
            ({"type": "cursor"}, {"replayRequestId": ""}, "INVALID_REPLAY_REQUEST_ID"),
        ]:
            with pytest.raises(RequestError, match=code):
                await host.resume_session(str(tmp_path), sid, replayFrom=source, **{"replayRequestId": "r", **extra})
        with pytest.raises(RequestError, match="INVALID_REPLAY_REQUEST_ID"):
            await host.resume_session(str(tmp_path), sid, replayFrom={"type": "cursor"})
        with pytest.raises(RequestError, match="SESSION_WORKSPACE_MISMATCH"):
            await host.resume_session(str(tmp_path.parent), sid, replayFrom={"type": "cursor"}, replayRequestId=1)
        assert host._sessions[sid] is state and not host._history_requests
    finally:
        await host.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("alias", [None, "query", "prompt"])
@pytest.mark.parametrize("timing, expected", [
    ("start_before_snapshot", "running"),
    ("finish_after_snapshot", "running"),
    ("finish_before_snapshot", "complete"),
])
async def test_page_tracks_prompt_crossing_snapshot_boundary(tmp_path, monkeypatch, timing, expected, alias):
    import box_agent.acp as acp

    paused, resume_read = asyncio.Event(), asyncio.Event()
    running, finish = asyncio.Event(), asyncio.Event()
    original_io = acp.run_session_io

    async def gated_io(operation, *args, **kwargs):
        if operation is not acp.history_page:
            return await original_io(operation, *args, **kwargs)
        if timing == "finish_after_snapshot":
            result = await original_io(operation, *args, **kwargs)
            paused.set()
            await resume_read.wait()
            return result
        paused.set()
        await resume_read.wait()
        return await original_io(operation, *args, **kwargs)

    class BlockingLLM(CaptureLLM):
        async def generate_stream(self, *args, **kwargs):
            running.set()
            await finish.wait()
            async for event in super().generate_stream(*args, **kwargs):
                yield event

    host = adapter(tmp_path, BlockingLLM())
    await initialize_display_host(host)
    tasks, statuses = [], []

    async def collect(session_id, update, **meta):
        fields = update.field_meta or {}
        if fields.get("replayRequestId") == "race":
            assert session_id == query_id
            statuses.append((fields["turnId"], fields["turnStatus"]))

    try:
        sid = (await host.new_session(str(tmp_path))).session_id
        query_id = sid
        if alias:
            encoded = "acp-v1-" + base64.urlsafe_b64encode(sid.encode()).decode().rstrip("=")
            if alias == "prompt":
                await host.resume_session(str(tmp_path), encoded)
                sid = encoded
            else:
                query_id = encoded
        state = host._sessions[sid]
        host._conn.session_update = collect
        monkeypatch.setattr(acp, "run_session_io", gated_io)

        async def start_prompt():
            task = asyncio.create_task(host.prompt(sid, [{"type": "text", "text": "question"}], turnId="live"))
            tasks.append(task)
            await asyncio.wait_for(running.wait(), 5)
            return task

        if timing != "start_before_snapshot":
            prompt = await start_prompt()
        query = asyncio.create_task(host.resume_session(
            str(tmp_path), query_id, replayFrom={"type": "cursor"}, replayRequestId="race",
        ))
        tasks.append(query)
        await asyncio.wait_for(paused.wait(), 5)
        if timing == "start_before_snapshot":
            prompt = await start_prompt()
        else:
            finish.set()
            await asyncio.wait_for(prompt, 5)
        resume_read.set()
        await asyncio.wait_for(query, 5)
        assert host._sessions[sid] is state and set(host._sessions) == {sid}
        # Only a terminal snapshot confirms the empty skill list alongside the reply.
        assert statuses == [("live", expected)] * (3 if expected == "complete" else 1)
        finish.set()
        assert (await asyncio.wait_for(prompt, 5)).stop_reason == "end_turn"
        monkeypatch.setattr(acp, "run_session_io", original_io)
        _, updates = await page(host, tmp_path, query_id)
        assert updates and all(u["_meta"]["turnStatus"] == "complete" for u in updates)
    finally:
        finish.set()
        resume_read.set()
        await asyncio.gather(*tasks, return_exceptions=True)
        await host.aclose()


def test_cancel_page_skips_remaining_images_in_one_message():
    from box_agent.acp.session_query import history_updates
    from box_agent.schema import Message

    loaded = []

    class Images:
        def load_block(self, ref):
            loaded.append(ref)
            return {"data": "YQ==", "media_type": "image/png"}

    def checkpoint():
        if loaded:
            raise asyncio.CancelledError

    message = Message(role="user", content="", input_facts={
        "blocks": [{"type": "image", "imageIndex": i} for i in range(2)],
        "images": [{"id": "first"}, {"id": "second"}],
    })
    with pytest.raises(asyncio.CancelledError):
        history_updates(1, message, {}, False, "T1", {}, image_store=Images(), checkpoint=checkpoint)
    assert loaded == [{"id": "first"}]


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["read", "project", "anchors", "paginate", "receipts", "convert"])
async def test_cancel_page_stops_worker_before_next_record(tmp_path, monkeypatch, stage):
    from threading import Event

    from box_agent import session_log
    from box_agent.acp import session_query

    host = adapter(tmp_path, CaptureLLM())
    await initialize_display_host(host)
    entered, release = asyncio.Event(), Event()
    loop = asyncio.get_running_loop()
    calls, sent, tasks = [], [], []

    async def collect(session_id, update, **meta):
        if (update.field_meta or {}).get("replay"):
            sent.append(update)

    try:
        sid = (await host.new_session(str(tmp_path))).session_id
        for turn in ("one", "two"):
            await host.prompt(sid, [{"type": "text", "text": turn}], turnId=turn)
        state = host._sessions[sid]
        writer = state.agent.session_log
        host._conn.session_update = collect
        module, name = {
            "read": (session_log, "_retain_display_data"),
            "project": (session_log, "_compaction_format"),
            "anchors": (session_query, "device_wake_turn_id"),
            "paginate": (session_query, "_is_prompt"),
            "receipts": (session_query, "_merge_skill_usage"),
            "convert": (session_query, "history_updates"),
        }[stage]
        original = getattr(module, name)

        def pause_once(*args, **kwargs):
            calls.append(stage)
            if len(calls) == 1:
                loop.call_soon_threadsafe(entered.set)
                assert release.wait(10)
            return original(*args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(module, name, pause_once)
            replay = asyncio.create_task(host.resume_session(
                str(tmp_path), sid, replayFrom={"type": "cursor"}, replayRequestId="stop",
            ))
            tasks.append(replay)
            await asyncio.wait_for(entered.wait(), 5)
            pending = host._history_requests[(sid, "stop")]
            cancel = asyncio.create_task(host.ext_method("cancel_session_replay", {
                "sessionId": sid, "requestId": "stop",
            }))
            tasks.append(cancel)
            assert await asyncio.to_thread(pending.stop.wait, 5)
            assert not cancel.done() and not pending.task.done()
            release.set()
            assert await asyncio.wait_for(cancel, 5) == {"settled": True}
            with pytest.raises(RequestError, match="SESSION_REPLAY_CANCELLED"):
                await replay
        assert calls == [stage]
        assert not sent and not host._history_requests
        assert host._sessions[sid] is state and state.agent.session_log is writer
        assert not writer._closed and not writer._handle.closed
        info, updates = await page(host, tmp_path, sid)
        assert info["count"] == 2 and updates
    finally:
        release.set()
        await asyncio.gather(*tasks, return_exceptions=True)
        await host.aclose()


@pytest.mark.asyncio
async def test_page_slots_cover_blocked_sends_and_queued_cancellation(tmp_path, monkeypatch):
    import box_agent.acp as acp

    host = adapter(tmp_path, CaptureLLM())
    sending = {rid: asyncio.Event() for rid in ("first", "timeout", "next", "last")}
    release, timeout = asyncio.Event(), asyncio.Event()
    tasks, reads = {}, []
    original_io = acp.run_session_io

    async def track_read(operation, *args, **kwargs):
        if operation is acp.history_page:
            reads.append(kwargs["request_id"])
        return await original_io(operation, *args, **kwargs)

    async def block_send(session_id, update, **meta):
        rid = (update.field_meta or {}).get("replayRequestId")
        if rid in sending:
            sending[rid].set()
            if rid == "timeout":
                await timeout.wait()
                raise TimeoutError
            await release.wait()

    def start(rid):
        tasks[rid] = asyncio.create_task(host.resume_session(
            str(tmp_path), sid, replayFrom={"type": "cursor"}, replayRequestId=rid,
        ))

    async def cancel(rid):
        result = await host.ext_method("cancel_session_replay", {"sessionId": sid, "requestId": rid})
        assert result == {"settled": True}
        with pytest.raises(RequestError, match="SESSION_REPLAY_CANCELLED"):
            await tasks[rid]

    try:
        sid = (await host.new_session(str(tmp_path))).session_id
        await host.prompt(sid, [{"type": "text", "text": "question"}], turnId="old")
        host._conn.session_update = block_send
        monkeypatch.setattr(acp, "run_session_io", track_read)
        for rid in ("first", "timeout"):
            start(rid)
            await asyncio.wait_for(sending[rid].wait(), 5)

        start("queued")
        start("next")
        await asyncio.sleep(0)  # Register the requests.
        await asyncio.sleep(0)  # Let their delivery tasks attempt admission.
        assert reads == ["first", "timeout"]
        await cancel("queued")
        await cancel("first")
        await asyncio.wait_for(sending["next"].wait(), 5)
        assert reads == ["first", "timeout", "next"]

        start("last")
        timeout.set()
        with pytest.raises(RequestError, match="REPLAY_DELIVERY_TIMEOUT"):
            await asyncio.wait_for(tasks["timeout"], 5)
        await asyncio.wait_for(sending["last"].wait(), 5)
        release.set()
        for rid in ("next", "last"):
            response = await asyncio.wait_for(tasks[rid], 5)
            assert response.field_meta["replayRequestId"] == rid
        assert reads == ["first", "timeout", "next", "last"]
        assert not host._history_requests
    finally:
        timeout.set()
        release.set()
        await asyncio.gather(*tasks.values(), return_exceptions=True)
        await host.aclose()


@pytest.mark.asyncio
async def test_overlapping_pages_and_failed_send_preserve_running_model_ids(tmp_path):
    from box_agent.schema import FunctionCall, StreamEvent, ToolCall

    started, proceed = asyncio.Event(), asyncio.Event()
    sending, release = asyncio.Event(), asyncio.Event()
    calls, deliveries = [], []

    class ToolLLM(CaptureLLM):
        async def generate_stream(self, *args, **kwargs):
            calls.append((kwargs["session_id"], kwargs["turn_id"]))
            if len(calls) == 2:
                started.set()
                await proceed.wait()
                call = ToolCall(id="probe", type="function", function=FunctionCall(name="missing_probe", arguments={}))
                yield StreamEvent(type="finish", finish_reason="tool_use", tool_calls=[call])
                return
            async for event in super().generate_stream(*args, **kwargs):
                yield event

    async def collect(session_id, update, **meta):
        rid = (update.field_meta or {}).get("replayRequestId")
        if rid:
            deliveries.append((rid, meta["turnId"]))
            if rid in ("slow", "cancel"):
                sending.set()
                await release.wait()
                raise TimeoutError("stalled history delivery")

    host = adapter(tmp_path, ToolLLM())
    tasks = []
    try:
        sid = (await host.new_session(str(tmp_path))).session_id
        prompt = [{"type": "text", "text": "question"}]
        await host.prompt(sid, prompt, turnId="old")
        host._conn.session_update = collect
        state = host._sessions[sid]
        active = asyncio.create_task(host.prompt(sid, prompt, turnId="live"))
        tasks.append(active)
        await asyncio.wait_for(started.wait(), 5)

        async def read(rid, **fields):
            return await host.resume_session(
                str(tmp_path), sid, replayRequestId=rid, replayFrom={"type": "cursor", "count": 1, **fields},
            )

        slow = asyncio.create_task(read("slow", cursor="live"))
        tasks.append(slow)
        await asyncio.wait_for(sending.wait(), 5)
        with pytest.raises(RequestError, match="DUPLICATE_REPLAY_REQUEST_ID"):
            await read("slow")
        fast = await asyncio.wait_for(read("fast"), 5)
        assert fast.field_meta["replayPage"]["nextCursor"] == "live"
        assert deliveries == [("slow", "old"), ("fast", "live")]
        release.set()
        with pytest.raises(RequestError, match="REPLAY_DELIVERY_TIMEOUT"):
            await slow
        release.clear()
        sending.clear()
        cancelled = asyncio.create_task(read("cancel"))
        tasks.append(cancelled)
        await asyncio.wait_for(sending.wait(), 5)
        assert await host.ext_method("cancel_session_replay", {
            "sessionId": sid, "requestId": "cancel",
        }) == {"settled": True}
        with pytest.raises(RequestError, match="SESSION_REPLAY_CANCELLED"):
            await cancelled
        assert host._sessions[sid] is state and state._prompt_in_progress and state.current_turn_id == "live"
        assert state._prompt_turn_id == "live" and not host._history_requests
        proceed.set()
        assert (await asyncio.wait_for(active, 5)).stop_reason == "end_turn"
        assert calls == [(sid, "old"), (sid, "live"), (sid, "live")]
    finally:
        release.set()
        proceed.set()
        await asyncio.gather(*tasks, return_exceptions=True)
        await host.aclose()


@pytest.mark.asyncio
async def test_regenerate_only_replaces_current_tail(tmp_path):
    llm = CaptureLLM()
    host = adapter(tmp_path, llm)
    try:
        session = await host.new_session(cwd=str(tmp_path))
        for tid in ("T1", "T2"):
            await host.prompt(**acp_params(request(session, "same question", tid)))
        stale = dict(edit("T1"), lastTurnOnly=True)
        with pytest.raises(RequestError, match="HISTORY_REVISION_CONFLICT"):
            await host.prompt(**acp_params(request(session, "same question", "stale", stale)))
        for old, new, rev in (("T2", "T3", "initial"), ("T3", "T4", "T3")):
            replace = dict(edit(old, rev), lastTurnOnly=True)
            await host.prompt(**acp_params(request(session, "same question", new, replace)))
            assert str(llm.requests[-1]).count("generated-answer") == 1
            info, updates = await page(host, tmp_path, session.sessionId)
            assert info["historyRevisionId"] == new
            assert [u["_meta"]["turnId"] for u in updates
                    if u["sessionUpdate"] == "user_message_chunk"] == ["T1", new]
    finally:
        await host.aclose()


@pytest.mark.asyncio
async def test_regenerate_uses_last_visible_prompt_after_binding_only_restart(tmp_path):
    from tests.acp_helpers import resume_created_session

    llm = CaptureLLM()
    host = adapter(tmp_path, llm)
    try:
        session = await host.new_session(cwd=str(tmp_path))
        sid = session.sessionId
        await host.prompt(**acp_params(request(session, "keep", "T1")))
        await host.prompt(**acp_params(request(session, "replace", "T2")))
        log = host._sessions[sid].agent.session_log
        # Stop immediately after bind_input, before the user message is saved.
        log.append("turn/binding", {"turn_id": "T3", "input_fingerprint": "pending"})
        log.flush()
        await host.aclose()
        host = adapter(tmp_path, llm)
        session = await resume_created_session(host, sid, cwd=str(tmp_path))
        log = host._sessions[sid].agent.session_log
        _, updates = await page(host, tmp_path, sid, count=1)
        assert {u["_meta"]["turnId"] for u in updates} == {"T2"}
        before = log.path.read_bytes()
        for target in ("T3", "T1"):
            with pytest.raises(RequestError, match="HISTORY_REVISION_CONFLICT"):
                await host.prompt(**acp_params(request(
                    session, "replace", "T4", dict(edit(target), lastTurnOnly=True),
                )))
        assert log.path.read_bytes() == before
        assert len(llm.requests) == 2
        await host.prompt(**acp_params(request(session, "replace", "T4", dict(edit("T2"), lastTurnOnly=True))))
        info, updates = await page(host, tmp_path, sid)
        assert info["historyRevisionId"] == "T4"
        assert [u["_meta"]["turnId"] for u in updates
                if u["sessionUpdate"] == "user_message_chunk"] == ["T1", "T4"]
        assert str(llm.requests[-1]).count("generated-answer") == 1
        assert log.path.read_bytes().startswith(before)
    finally:
        await host.aclose()


def test_regenerate_uses_page_prompt_rules():
    from box_agent.acp.session_query import _is_prompt
    from box_agent.session_history import revision_request
    from box_agent.session_log import display_history

    def user(seq, tid, kind=None, **extra):
        return {"seq": seq, "type": "user/message", "surfaceOp": "append",
                "data": {"role": "user", "content": tid, "input_facts": {"id": tid, "kind": kind}, **extra}}

    events = [
        {"seq": 0, "type": "turn/binding", "data": {"turn_id": "T1"}},
        user(1, "T1"), user(2, "S1", "user_supplement"), user(3, "runtime", source="runtime"),
        user(4, "device", "device_delegation_continuation"), user(5, "copy", surfaceDerived=True),
        {"seq": 6, "type": "compaction/summary", "data": {}},
        user(7, "legacy-copy"),
        {"seq": 8, "type": "compaction/end", "data": {}},
        {"seq": 9, "type": "turn/binding", "data": {"turn_id": "T2"}},
        {"seq": 10, "type": "turn/binding", "data": {"turn_id": "T3"}},
    ]
    assert [m.input_facts["id"] for _, m, _ in display_history(events) if _is_prompt(m)] == ["T1"]
    args = dict(target_turn_id="T1", turn_id="T4", expected_revision_id="initial", fingerprint="same")
    assert revision_request(events, **args, last_turn_only=True)["restore_through_seq"] == -1
    for tail in [
        user(11, "T3"), {"type": "turn/start"}, {"type": "tool/call"}, {"type": "surface/reset"},
        {"type": "device/wake_started", "data": {"turnId": "wake"}},
    ]:
        history = [*events, {"seq": 11, "data": {}, **tail}]
        with pytest.raises(ValueError, match="HISTORY_REVISION_CONFLICT"):
            revision_request(history, **args, last_turn_only=True)
        assert revision_request(history, **args)["restore_through_seq"] == -1


@pytest.mark.parametrize("kind, data", [
    ("turn/binding", {"turn_id": "T3"}),
    ("device/wake_started", {"turnId": "T3"}),
    ("user/message", {"source": "runtime", "input_facts": {"kind": "device_wake", "id": "T3"}}),
])
def test_regenerate_retry_checks_new_turns_but_not_metadata(kind, data):
    from box_agent.session_history import revision_request

    args = dict(target_turn_id="T1", turn_id="T2", expected_revision_id="initial", fingerprint="same")
    events = [
        {"seq": 0, "type": "turn/binding", "data": {"turn_id": "T1"}},
        {"seq": 1, "type": "user/message", "surfaceOp": "append",
         "data": {"role": "user", "content": "original", "input_facts": {"id": "T1"}}},
    ]
    revision = revision_request(events, **args, last_turn_only=True)
    events.append({"seq": 2, "type": "history/revise", "data": revision})
    events.append({"seq": 3, "type": "turn/duration", "data": {"turnId": "T1", "durationMs": 10}})
    assert revision_request(events, **args, last_turn_only=True) == revision
    events.append({"seq": 4, "type": kind, "data": data})
    with pytest.raises(ValueError, match="HISTORY_REVISION_CONFLICT"):
        revision_request(events, **args, last_turn_only=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("intervening", [False, True])
async def test_regenerate_retry_after_revision_commit(tmp_path, intervening):
    from box_agent.session_history import prompt_fingerprint, revision_request, revise_agent_history
    from tests.acp_helpers import resume_created_session

    llm = CaptureLLM()
    host = adapter(tmp_path, llm)
    try:
        session = await host.new_session(cwd=str(tmp_path))
        sid = session.sessionId
        await host.prompt(**acp_params(request(session, "original", "T1")))
        retry = request(session, "original", "T2", dict(edit("T1"), lastTurnOnly=True))
        # Simulate a restart after history/revise but before T2's turn/binding.
        agent = host._sessions[sid].agent
        revision = revision_request(
            list(agent.session_log.events), target_turn_id="T1", turn_id="T2",
            expected_revision_id="initial", fingerprint=prompt_fingerprint(retry.prompt),
            last_turn_only=True,
        )
        await revise_agent_history(agent, revision)
        await host.aclose()
        host = adapter(tmp_path, llm)
        session = await resume_created_session(host, sid, cwd=str(tmp_path))
        log = host._sessions[sid].agent.session_log
        if intervening:
            await host.prompt(**acp_params(request(session, "later", "T3")))
            before = log.path.read_bytes()
            with pytest.raises(RequestError, match="HISTORY_REVISION_CONFLICT") as caught:
                await host.prompt(**acp_params(retry))
            assert caught.value.code == -32011
            assert caught.value.data["historyRevisionId"] == "T2"
            assert log.path.read_bytes() == before
        else:
            await host.prompt(**acp_params(retry))
        assert len(llm.requests) == 2
        assert len(list(log.events_of_type("history/revise"))) == 1
        await host.prompt(**acp_params(request(session, "next", "T4")))
        _, updates = await page(host, tmp_path, sid)
        visible = [(u["_meta"]["turnId"], u["content"]["text"]) for u in updates
                   if u["sessionUpdate"] == "user_message_chunk"]
        assert visible == [("T3", "later") if intervening else ("T2", "original"), ("T4", "next")]
        assert [m.content.splitlines()[0] for m in llm.requests[-1]
                if m.role == "user" and m.source == "user"] == [text for _, text in visible]
    finally:
        await host.aclose()


@pytest.mark.asyncio
async def test_duration_sync_failure_allows_next_prompt(tmp_path, monkeypatch):
    from box_agent import session_log

    host = adapter(tmp_path, CaptureLLM())
    try:
        session = await host.new_session(str(tmp_path))
        sid = session.session_id
        store = host._sessions[sid].agent.session_log
        sync = session_log._timed_fsync
        failed = False

        def fail_once(fd):
            nonlocal failed
            if not failed and fd == store._handle.fileno() and store.has_event_type("turn/duration"):
                failed = True
                raise OSError("transient sync failure")
            sync(fd)

        monkeypatch.setattr(session_log, "_timed_fsync", fail_once)
        first = await host.prompt(**acp_params(request(session, "first", "T1")))
        assert failed and not store.failed and not store.has_event_type("turn/duration")
        assert first.field_meta["messageDisplay"]["durationMs"] >= 0
        second = await host.prompt(**acp_params(request(session, "second", "T2")))
        assert first.stop_reason == second.stop_reason == "end_turn"
        _, updates = await page(host, tmp_path, sid)
        assert [u["_meta"]["turnId"] for u in updates
                if u["sessionUpdate"] == "user_message_chunk"] == ["T1", "T2"]
        assert [u["_meta"]["turnId"] for u in updates if "durationMs" in u["_meta"]] == ["T2"]
    finally:
        await host.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("call, expected", [
    ({"name": "other"}, {"toolName": "other"}),
    ({"name": "search", "tool_id": "different"}, {"toolName": "search", "toolId": "different"}),
    ({"server_name": "other"}, {"serverName": "other"}),
    ({"name": "search"}, {"toolName": "search", "serverName": "web", "toolId": "id"}),
])
async def test_replay_only_completes_consistent_tool_identities(tmp_path, call, expected):
    host = adapter(tmp_path, CaptureLLM())
    try:
        sid = (await host.new_session(str(tmp_path))).session_id
        log = host._sessions[sid].agent.session_log
        log.append("user/message", {"role": "user", "content": "query", "input_facts": {
            "id": "T1", "blocks": [{"type": "text", "text": "query"}],
        }}, surface_op="append")
        log.append("assistant/message", {"message": {"role": "assistant", "content": "", "tool_calls": [
            {"id": "a", "type": "function", "function": {"name": "call_tool", "arguments": {}}},
        ]}}, surface_op="append")
        log.append("tool/call", {"callId": "a", **call})
        log.append("tool/result", {
            "message": {"role": "tool", "name": "search", "content": "ok", "tool_call_id": "a"},
            "result": {"success": True, "server_name": "web", "tool_id": "id"},
        }, surface_op="append")
        log.flush()
        _, (_, start, end) = await page(host, tmp_path, sid)
        assert {k: v for k, v in start["_meta"].items() if k in {"toolName", "serverName", "toolId"}} == expected
        assert ("server_name" in end["_meta"]) == ("serverName" in expected and "toolName" in expected)
    finally:
        await host.aclose()
