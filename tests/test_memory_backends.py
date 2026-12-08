"""记忆后端的协议、身份隔离和完整用户轮次回归。"""

from tests.acp_helpers import acp_params

import asyncio
import hashlib
import json
import logging
import uuid
from collections import OrderedDict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from box_agent.agent_service import AgentService
from box_agent.agent_session import AgentSession
from box_agent.api import RunRequest
from box_agent.config import AgentConfig, Config, ExternalMemoryConfig, MemoryHttpOperation
from box_agent.events import DoneEvent, StopReason
from box_agent.memory import (
    MemoryBackendError, MemoryManager, MemoryRuntime,
    create_memory_backend, is_memory_history_message, memory_user_turn, place_memory_block,
)
from box_agent.session_context import HostBindings, SessionOptions
from box_agent.schema import FunctionCall, Message, StreamEvent, TokenUsage, ToolCall
from box_agent.tools.local_tool_exposure import LocalToolExposurePolicy, SKILL_TOOL_HINTS
from box_agent.tools.mcp_tool_catalog import MCPToolCatalog
from box_agent.tools.mcp_tool_search import ToolSearchTool
from box_agent.tools.memory_tool import create_memory_tools
from tests.test_agent_session import session_config
from tests.test_session_plugins import RecordingLLM


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    """测试不得访问用户的真实记忆目录。"""
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "home"))


@pytest.fixture
def memory_http(monkeypatch):
    """通过真实 httpx 编解码验证线协议，同时阻断外部服务访问。"""
    server = SimpleNamespace(calls=[], profile="用户偏好中文", handler=None, files={})

    def respond(request):
        payload = json.loads(request.content) if request.content else dict(request.url.params)
        server.calls.append((request.url.path, payload))
        if server.handler is not None:
            response = server.handler(request, payload)
            if response is not None:
                return response
        if request.url.path.endswith("/files/read"):
            path = payload["path"]
            files = {"memory://user.md": server.profile, "memory://memory.md": "长期项目资料", **server.files}
            content = files.get(path)
            data = core_file_response(path, content or "", exists=isinstance(content, str))
        elif request.url.path.endswith("/files/write"):
            path = payload["path"]
            files = {"memory://user.md": server.profile, "memory://memory.md": "长期项目资料", **server.files}
            current = files.get(path)
            if isinstance(current, str) and payload.get("base_revision") != core_file_response(path, current)["revision"]:
                return httpx.Response(409, json={"ok": False, "error": {"code": "MEMORY_REVISION_CONFLICT"}})
            server.files[path] = payload["content"]
            data = core_file_response(path, payload["content"])
        elif request.url.path.endswith("/resource_search"):
            data = {"results": [{"resource_type": "qa_chunk", "content": "历史问答", "path": "memory://qa/example"}]}
        else:
            data = {"source_id": "source-1"}
        return httpx.Response(200, json={"ok": True, "data": data})

    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: client(transport=httpx.MockTransport(respond), **kwargs))
    return server


def core_file_response(path, content, *, exists=True):
    """构造与 MemSense 文件协议一致的可核实版本。"""
    return {"path": path, "content": content, "exists": exists,
            "revision": "sha256:" + hashlib.sha256(content.encode("utf-8")).hexdigest()}


def backend_settings(tmp_path, **kwargs):
    """构造临时隔离的 MemSense 配置。"""
    return AgentConfig(memory_dir=str(tmp_path / "memory"), memory_backend_type="memsense",
                       memory_external=ExternalMemoryConfig(base_url="http://memory.test"), **kwargs)


async def managed_session(tmp_path, settings=None, *, prompt="系统提示", llm=None, session_log=None, resume=False):
    """使用现有插件装配和真实 AgentService，避免只测试保存辅助函数。"""
    config = session_config(tmp_path)
    config.agent = settings or backend_settings(tmp_path)
    config.agent.enable_memory_extraction = False
    backend = create_memory_backend(config.agent)
    llm = llm if llm is not None else RecordingLLM("最终回答")
    session = await AgentSession.open(config=config, host=HostBindings(
        llm_client=llm, system_prompt=prompt, tools=create_memory_tools(backend), memory_manager=backend,
        session_log=session_log,
    ), options=SessionOptions(workspace_dir=tmp_path, resume_session_log=resume))
    return session, llm


async def run(session, text, run_id="run-1"):
    handle = await AgentService().start(RunRequest(run_id, "session-1", text), session=session,
                                        options=session.build_run_options(logger=None, turn_id=run_id))
    async with handle:
        _ = [item async for item in handle.events()]
        return await handle.result()


def set_memory_date(monkeypatch, day):
    """独立控制会话刷新日期，MemSense 的日期文件仍使用独立的 UTC 时间戳。"""
    from box_agent import memory

    class FixedDate(date):
        @classmethod
        def today(cls):
            return day

    monkeypatch.setattr(memory, "date", FixedDate)


def history_snapshots(messages):
    """找出模型请求或回放里真正由运行时添加的记忆消息。"""
    return [message for message in messages if is_memory_history_message(message)]


def test_local_default_reuses_existing_storage_and_other_identities_are_isolated(tmp_path):
    root = tmp_path / "memory"
    old = MemoryManager(str(root))
    old.write_core("旧记忆")
    default = create_memory_backend(AgentConfig(memory_dir=str(root)))
    assert default.read_core() == "旧记忆"
    assert default.memory_dir == root
    managers = [create_memory_backend(AgentConfig(memory_dir=str(root), memory_tenant_id=tenant,
                                                 memory_user_id=user))
                for tenant, user in [("tenant-a", "u"), ("tenant-b", "u"), ("tenant-a", "../u"), ("tenant-a", "u2")]]
    for index, manager in enumerate(managers):
        assert manager.read_core() == ""
        assert manager.memory_dir.is_relative_to(root)
        manager.write_core(str(index))
    assert len({manager.memory_dir for manager in managers}) == 4
    assert [manager.read_core() for manager in managers] == ["0", "1", "2", "3"]
    assert default.read_core() == "旧记忆"


def test_yaml_loads_backend_configuration_and_defaults_empty_identity(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text("api_key: test\nmemory_backend_type: memsense\nmemory_tenant_id: null\n"
                    "memory_user_id: ''\nmemory_external:\n  base_url: http://memory.test\n", encoding="utf-8")
    config = Config.from_yaml(path)
    assert config.agent.memory_backend_type == "memsense"
    assert config.agent.memory_tenant_id == config.agent.memory_user_id == "default"
    assert config.agent.memory_external.base_url == "http://memory.test"
    with pytest.raises(ValueError):
        AgentConfig(memory_backend_type="unknown")


@pytest.mark.asyncio
@pytest.mark.parametrize(("backend_type", "expected_tools"), [
    ("local", {"memory_read", "memory_write", "memory_search"}),
    ("memsense", {"memory_read", "memory_write", "memory_edit", "memory_search"}),
    ("generic", {"memory_read", "memory_search"}),
    ("mem0", {"memory_read", "memory_search"}),
    ("memu", {"memory_read", "memory_search"}),
    ("desktop", {"memory_read", "memory_write", "memory_edit", "memory_search",
                 "memory_managed_read", "memory_experience_search"}),
])
async def test_memory_guide_and_tool_search_offer_correction_tools_only_for_local(tmp_path, backend_type, expected_tools):
    settings = AgentConfig(
        memory_dir=str(tmp_path / "memory"), memory_backend_type=backend_type,
        memory_external=ExternalMemoryConfig(
            base_url="http://memory.test", read=MemoryHttpOperation(path="/read"),
            search=MemoryHttpOperation(path="/search"),
        ),
    )
    backend = create_memory_backend(settings)
    tools = {tool.name: tool for tool in create_memory_tools(backend)}
    corrections = {"memory_list_corrections", "memory_write_correction",
                   "memory_supersede_correction", "memory_delete_correction"}
    enabled_corrections = corrections if backend_type == "local" else set()
    assert tools.keys() == expected_tools | enabled_corrections

    hints = SKILL_TOOL_HINTS["memory-guide"]
    active_skills = []
    policy = LocalToolExposurePolicy(
        lambda: tools, goal_provider=lambda: None, active_skills_provider=lambda: active_skills,
    )
    deferred_before = policy.deferred_names()
    active_skills.append("memory-guide")
    assert deferred_before - policy.deferred_names() == (hints & expected_tools) | enabled_corrections
    search = ToolSearchTool(MCPToolCatalog(), OrderedDict(), local_tools_provider=policy.candidate_tools)
    result = json.loads((await search.execute(tool_names=sorted(corrections))).content)
    assert {item["name"] for item in result["activated"]} == enabled_corrections
    assert set(result["missing"]) == corrections - enabled_corrections


@pytest.mark.asyncio
async def test_memsense_read_search_and_save_use_distinct_protocols(tmp_path, memory_http):
    backend = create_memory_backend(backend_settings(tmp_path, memory_tenant_id="tenant", memory_user_id="user"))
    tools = {tool.name: tool for tool in create_memory_tools(backend)}
    assert "memory_write" in tools and "memory_edit" in tools
    assert (await tools["memory_read"].execute(path="user.md")).success
    assert (await tools["memory_search"].execute(query="历史项目", limit=4)).success
    session_id = "674d479c-940f-47f5-b314-5eecb8495d17"
    await backend.save_turn("${tenant_id}", "最终答复", session_id=session_id, turn_id="turn", timestamp=123)
    assert memory_http.calls == [
        ("/v1/memory/files/read", {"tenant_id": "tenant", "user_id": "user", "path": "memory://user.md"}),
        ("/v1/memory/resource_search", {"tenant_id": "tenant", "user_id": "user", "query": "历史项目",
                                       "resource_types": ["date_session_title", "qa_chunk"], "filters": {},
                                       "top_k": 4, "mode": "hybrid", "scope": "user"}),
        ("/v1/memory/save", {"tenant_id": "tenant", "user_id": "user", "scope": "user",
                             "session_id": session_id, "agent_id": "box-agent", "source": "box_agent_auto",
                             "type_hint": "qa_chunk", "timestamp": 123,
                             "content": {"user": "${tenant_id}", "assistant": "最终答复"}}),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("session_id", ["cli-0123456789abcdef", "sess-1-badc0ffe", "自定义/会话"])
async def test_memsense_session_files_receive_stable_uuid_for_host_session_ids(tmp_path, memory_http, session_id):
    """MemSense 文件读取只接受 UUID，映射必须跨后端实例稳定且按身份隔离。"""
    settings = backend_settings(tmp_path)
    for _ in range(2):
        backend = create_memory_backend(settings)
        await backend.save_turn("问题", "回答", session_id=session_id, turn_id="turn", timestamp=123)
    await backend.save_turn("问题", "回答", session_id=session_id + "-other", turn_id="turn", timestamp=123)
    other = create_memory_backend(settings.model_copy(update={"memory_user_id": "other-user"}))
    await other.save_turn("问题", "回答", session_id=session_id, turn_id="turn", timestamp=123)
    identifiers = [body["session_id"] for path, body in memory_http.calls if path.endswith("/save")]
    assert all(str(uuid.UUID(value)) == value for value in identifiers)
    assert identifiers[0] == identifiers[1]
    assert len(set(identifiers)) == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("backend_type", ["generic", "mem0", "memu"])
async def test_generic_and_placeholder_types_do_not_force_memsense_protocol(tmp_path, memory_http, backend_type):
    memory_http.handler = lambda request, payload: httpx.Response(200, json={"items": ["通用结果"]})
    settings = AgentConfig(memory_backend_type=backend_type, memory_dir=str(tmp_path / "mem"),
        memory_external=ExternalMemoryConfig(base_url="http://memory.test", search=MemoryHttpOperation(
            path="/lookup", method="GET", request={"q": "${query}", "n": "${limit}"}, response_path="items"),
            save=MemoryHttpOperation(path="/remember", request={"messages": "${messages}"})))
    backend = create_memory_backend(settings)
    assert backend.capabilities == {"search", "save"}
    assert "memory_read" not in {tool.name for tool in create_memory_tools(backend)}
    assert not {"memory_write", "memory_edit"} & {tool.name for tool in create_memory_tools(backend)}
    assert await backend.load_context(query="任意") == ""
    assert await backend.search_memory("问题", 2) == ["通用结果"]
    await backend.save_turn("用户", "答复", session_id="s", turn_id="t")
    assert memory_http.calls == [
        ("/lookup", {"q": "问题", "n": "2"}),
        ("/remember", {"messages": [{"role": "user", "content": "用户"}, {"role": "assistant", "content": "答复"}]}),
    ]


@pytest.mark.asyncio
async def test_memsense_keeps_the_first_snapshot_across_days(tmp_path, memory_http, monkeypatch):
    today = date(2026, 11, 26)
    set_memory_date(monkeypatch, today)
    session, llm = await managed_session(tmp_path)
    try:
        await session.memory_runtime._warm_task
        await run(session, "问题一")
        await run(session, "问题二", "run-2")
        memory_http.profile = "偏好已更新"
        await run(session, "问题三", "run-3")
        set_memory_date(monkeypatch, today + timedelta(days=1))
        await run(session, "问题四", "run-4")
    finally:
        await session.aclose()
    first, same, changed, next_day = [request["messages"] for request in llm.requests]
    assert first[0] == same[0] == changed[0]
    assert first[0] == next_day[0] and "用户偏好中文" in next_day[0].content
    for prompt in (first[0].content, next_day[0].content):
        assert prompt.count("## Memory Rules") == 1
        assert "### User Profile" in prompt and "--- MEMORY START ---" not in prompt
    assert same[:len(first)] == first and changed[:len(same)] == same
    assert not any(history_snapshots(messages) for messages in (first, same, changed, next_day))
    assert len([call for call in memory_http.calls if call[0].endswith("/files/read")]) == 2
    saves = [body for path, body in memory_http.calls if path.endswith("/save")]
    assert [body["content"]["user"] for body in saves] == ["问题一", "问题二", "问题三", "问题四"]
    assert all(body["content"]["assistant"] == "最终回答" for body in saves)


def test_memsense_template_upgrade_refreshes_the_old_daily_snapshot(tmp_path):
    from box_agent.memory import MemoryHistory
    from box_agent.session_log import SessionLog

    log = SessionLog.create(tmp_path / "logs", session_id="session-1", cwd=tmp_path)
    try:
        scope = ("http://memory.test", "default", "default")
        old = MemoryHistory("memsense", scope)
        old.begin_system_day(log)
        old.finish_system_refresh("旧格式的记忆快照")

        current = MemoryHistory("memsense", scope, prompt_type="memsense")
        current.begin_system_day(log)
        assert current.needs_system_refresh() and not current.system_block
        current.finish_system_refresh("### Long-term Memory\n\n新格式的记忆")

        reopened = MemoryHistory("memsense", scope, prompt_type="memsense")
        reopened.begin_system_day(log)
        assert reopened.system_block == current.system_block and not reopened.needs_system_refresh()
    finally:
        log.close()


@pytest.mark.parametrize("backend_type", ["desktop", "memsense"])
@pytest.mark.parametrize("legacy_state", ["daily", "previous_reply"])
def test_upgrading_a_session_freezes_its_empty_baseline(tmp_path, backend_type, legacy_state):
    from box_agent.memory import MemoryHistory, SessionMemoryHistory
    from box_agent.session_log import SessionLog

    root = tmp_path / "sessions"
    log = SessionLog.create(root, session_id="session", cwd=tmp_path)
    old = MemoryHistory(backend_type, ("scope",), prompt_type="memsense")
    try:
        if legacy_state == "daily":
            old.begin_system_day(log)
            old.finish_system_refresh("legacy daily private data")
        else:
            log.append_unlogged_messages([Message(role="user", content="old request"),
                                          Message(role="assistant", content="old reply")], turn=1, step=1)
            log.flush()
        history = SessionMemoryHistory(backend_type, ("scope",))
        history.begin_session(log, "session")
        history.offer("later data")
        history.select_for_request()
        assert history.frozen and history.system_block == ""
    finally:
        log.close()
    log = SessionLog.open(root, session_id="session", cwd=tmp_path)
    try:
        event, = log.events_of_type("memory/session-preload")
        assert event["data"]["block"] == ""
    finally:
        log.close()


@pytest.mark.asyncio
async def test_late_snapshot_from_an_unindexed_log_keeps_the_dispatched_empty_prefix(tmp_path, monkeypatch):
    from box_agent.memory import SessionMemoryHistory
    from box_agent.session_log import SessionLog

    log = SessionLog.create(tmp_path / "logs", session_id="s", cwd=tmp_path)
    try:
        history = SessionMemoryHistory("desktop", ("owner",))
        log.append("memory/session-preload", {"backend": "desktop", "session_id": "s",
                                              "scope": history.name, "block": "old snapshot"}, ignorable=True)
        monkeypatch.setattr(log, "memory_preload", None)
        history.bind_session(log, "s")
        history.select_for_request()
        assert history.system_block == ""
        assert history.claim_snapshot(*history.selected_snapshot) == (True, None)
        await history.restore_session(log, "s", log.event_count)
        history.select_for_request()
        assert history.frozen and history.system_block == ""
    finally:
        log.close()


@pytest.mark.parametrize("ended", [None, "interrupted", "cancelled_after_dispatch", "cancelled_before_dispatch"])
def test_reopen_unknown_dispatch_keeps_private_preload_empty(tmp_path, ended):
    from box_agent.memory import SessionMemoryHistory
    from box_agent.session_log import SessionLog

    root = tmp_path / "logs"
    log = SessionLog.create(root, session_id="s", cwd=tmp_path)
    header = log.append("request/header", {"turn": 1, "step": 1, "header": {}})
    if ended == "cancelled_before_dispatch":
        log.undispatched_header_seq = header["seq"]
    if ended:
        log.append("turn/end", {"turn": 1, "reason": {"kind": ended}})
    log.flush()
    log.close()
    log = SessionLog.open(root, session_id="s", cwd=tmp_path)
    try:
        history = SessionMemoryHistory("desktop", ("owner",))
        history.begin_session(log, "s")
        history.offer("newer private text")
        history.select_for_request()
        assert history.system_block == ("newer private text" if ended == "cancelled_before_dispatch" else "")
    finally:
        log.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["read", "format"])
async def test_one_failed_core_file_silently_freezes_empty_for_the_session(tmp_path, memory_http, fault):
    memory_http.profile = "healthy profile"
    if fault == "read":
        memory_http.handler = lambda req, data: (
            httpx.Response(503) if data.get("path") == "memory://memory.md" else None)
    else:
        memory_http.files["memory://memory.md"] = '<mem time="bad">broken</mem>'

    session, model = await managed_session(tmp_path, backend_settings(tmp_path))
    try:
        await session.memory_runtime._warm_task
        await run(session, "first")
        first = model.requests[-1]["messages"][0].content
        assert "healthy profile" not in first and "## Memory Content" not in first
        assert session.memory_manager.memory_history.frozen
        memory_http.handler = None
        memory_http.files["memory://memory.md"] = "recovered"
        await run(session, "second", "next-turn")
        assert model.requests[-1]["messages"][0].content == first
    finally:
        await session.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("backend_type", ["memsense", "local", "generic"])
async def test_compaction_keeps_memory_in_system_and_out_of_the_summary(tmp_path, memory_http, backend_type):
    from box_agent.memory import local_memory_history

    class SummaryLLM(RecordingLLM):
        """分别记录摘要和主对话请求，验证压缩没有混入旧记忆。"""

        def estimate_text_tokens(self, text):
            return len(text.encode("utf-8")) // 3

        async def generate_stream(self, **kwargs):
            if kwargs.get("call_kind") == "context_summary":
                self.summary_messages = kwargs["messages"]
                yield StreamEvent(type="text", delta="<summary>继续做用户要求的任务。</summary>")
                yield StreamEvent(type="finish", finish_reason="stop")
                return
            async for event in super().generate_stream(**kwargs):
                yield event

    settings = backend_settings(tmp_path)
    settings.memory_backend_type = backend_type
    if backend_type == "generic":
        settings.memory_external.recall = MemoryHttpOperation(path="/context", response_path="text")
        memory_http.handler = lambda request, payload: httpx.Response(200, json={"text": memory_http.profile})
    session, llm = await managed_session(
        tmp_path, settings, llm=SummaryLLM("最终回答"), prompt="前置规则\n{MEMORY_BLOCK}\n后置规则",
    )
    session.agent.token_limit = 104_400
    try:
        if backend_type == "local":
            session.memory_manager.write_core("用户偏好中文")
        if backend_type == "memsense":
            await session.memory_runtime._warm_task
        await run(session, "旧任务")
        history = (local_memory_history(session.memory_manager) if backend_type == "local"
                   else session.memory_manager.memory_history)
        session.agent.messages.append(history.message("上个版本追加的快照"))
        if backend_type == "local":
            session.memory_manager.write_core("最新的画像")
        else:
            memory_http.profile = "最新的画像"
        await run(session, "继续任务", "run-2")
        system = llm.requests[-1]["messages"][0]
        assert "用户偏好中文" in system.content
        assert system.content.count("## Memory Rules") == 1
        assert (
            system.content.index("## Memory Content")
            < system.content.index("用户偏好中文")
            < system.content.index("后置规则")
        )
        assert not history_snapshots(llm.requests[-1]["messages"])
        session.agent.messages.extend([
            Message(role="user", content="先完成一次运行"),
            Message(role="assistant", content="x" * 200_000,
                    usage=TokenUsage(prompt_tokens=104_400, completion_tokens=100, total_tokens=104_500)),
        ])
        assert (await run(session, "压缩后继续", "run-3")).final_content == "最终回答"
        assert not history_snapshots(llm.summary_messages)
        assert not any("用户偏好中文" in str(msg.content) for msg in llm.summary_messages)
        assert not any("上个版本追加的快照" in str(msg.content) for msg in llm.summary_messages)
        assert llm.requests[-1]["messages"][0] == system
        durable = session.agent.messages[0].content
        assert "## Memory Content\n后置规则" in durable and "用户偏好中文" not in durable
        await run(session, "继续下一轮", "run-4")
        assert llm.requests[-1]["messages"][0] == system
    finally:
        await session.aclose()


@pytest.mark.asyncio
async def test_local_pins_system_memory_until_the_next_day_and_continues_on_read_failure(tmp_path, monkeypatch, caplog):
    today = date(2026, 11, 26)
    set_memory_date(monkeypatch, today)
    settings = AgentConfig(memory_dir=str(tmp_path / "memory"), enable_memory_extraction=False)
    session, llm = await managed_session(tmp_path, settings, prompt="之前\n{MEMORY_CONTEXT}\n之后")
    manager = session.memory_manager

    def unavailable():
        raise OSError("fixture: read failed")

    try:
        manager.write_core("本地偏好 A")
        await run(session, "问题一")
        await run(session, "问题二", "run-2")
        manager.write_core("本地偏好 B")
        await run(session, "问题三", "run-3")
        set_memory_date(monkeypatch, today + timedelta(days=1))
        with monkeypatch.context() as patch:
            patch.setattr(manager, "read_core", unavailable)
            await run(session, "读失败", "run-4")
        await run(session, "仍不重新读取", "run-5")
        set_memory_date(monkeypatch, today + timedelta(days=2))
        await run(session, "次日重新读取", "run-6")
    finally:
        await session.aclose()

    first, same, changed, failed, still_failed, next_day = [request["messages"] for request in llm.requests]
    assert first[0] == same[0] == changed[0] and "本地偏好 A" in first[0].content
    assert failed[0] == still_failed[0] and "--- MEMORY START ---" not in failed[0].content
    assert "本地偏好 B" in next_day[0].content
    assert "backend=local operation=recall reason=OSError" in caplog.text


@pytest.mark.asyncio
async def test_local_auto_match_uses_real_user_input_when_snapshot_is_last(tmp_path, monkeypatch):
    from box_agent.kernel.loop import _auto_match_memory_for_latest_prompt
    from box_agent.memory import local_memory_history

    manager = MemoryManager(str(tmp_path / "memory"))
    queries = []
    monkeypatch.setattr(manager, "auto_match_context", lambda query: queries.append(query) or [])
    messages = [Message(role="user", content="用户问题"), local_memory_history(manager).message("本地记忆")]

    await _auto_match_memory_for_latest_prompt(messages, manager)

    assert queries == ["用户问题"]


@pytest.mark.asyncio
@pytest.mark.parametrize("backend_type", ["memsense", "local", "generic"])
async def test_resume_deduplicates_the_same_identity_and_hides_other_identities(tmp_path, memory_http, backend_type):
    from box_agent.session_log import SessionLog

    root = tmp_path / "logs"
    settings = backend_settings(tmp_path)
    settings.memory_backend_type = backend_type
    if backend_type == "generic":
        settings.memory_external.recall = MemoryHttpOperation(path="/context", response_path="text")
        memory_http.handler = lambda request, payload: httpx.Response(200, json={"text": memory_http.profile})
    log = SessionLog.create(root, session_id="session-1", cwd=tmp_path)
    try:
        first, _ = await managed_session(tmp_path, settings, session_log=log)
        try:
            if backend_type == "local":
                first.memory_manager.write_core("第一份画像")
            if backend_type == "memsense":
                await first.memory_runtime._warm_task
            await run(first, "保存第一份快照")
            assert not history_snapshots(log.replay().messages)
            event, = log.events_of_type("memory/session-preload" if backend_type == "memsense" else "memory/system-snapshot")
            prior = event["data"]["block"]
        finally:
            await first.aclose()
    finally:
        log.close()

    for tenant_id, expected in (("default", prior), ("another-tenant", "隔离后的画像")):
        log = SessionLog.open(root, session_id="session-1", cwd=tmp_path)
        settings = settings.model_copy(update={"memory_tenant_id": tenant_id})
        try:
            reopened, llm = await managed_session(tmp_path, settings, session_log=log, resume=True)
            try:
                if tenant_id != "default":
                    if backend_type == "local":
                        reopened.memory_manager.write_core(expected)
                    else:
                        memory_http.profile = expected
                if tenant_id == "default":
                    if backend_type == "local":
                        reopened.memory_manager.write_core("同日重开后不应重新加载的偏好")
                    else:
                        memory_http.profile = "同日重开后不应重新加载的偏好"
                before = len([path for path, _ in memory_http.calls if not path.endswith("/save")])
                await run(reopened, "继续同一会话", f"resume-{tenant_id}")
                messages = llm.requests[-1]["messages"]
                if backend_type == "memsense" and tenant_id != "default":
                    assert "## Memory Content" not in messages[0].content
                else:
                    assert expected in messages[0].content
                assert not history_snapshots(messages)
                assert (prior in messages[0].content) == (tenant_id == "default")
                if tenant_id == "default":
                    assert len([path for path, _ in memory_http.calls if not path.endswith("/save")]) == before
            finally:
                await reopened.aclose()
        finally:
            log.close()


@pytest.mark.asyncio
async def test_memsense_prompt_and_read_tool_keep_entries_without_storage_attributes(tmp_path, memory_http):
    """自动注入与显式读取使用相同视图，正文 HTML 和原始数据不被改写。"""
    raw = '<mem time="2026-10-07 11:24:33" priority="1">称呼 <p>W</p> &lt;用户&gt;。\n第二行</mem>'
    memory_http.profile = raw
    memory_http.files["memory://memory.md"] = "<mem priority='2' time='2026-10-06 08:00:00'>先讨论再改代码</mem>"
    memory_http.files["memory://qa/example"] = raw
    session, llm = await managed_session(tmp_path)
    try:
        await session.memory_runtime._warm_task
        await run(session, "我叫什么")
        prompt = llm.requests[0]["messages"][0].content
        tools = {tool.name: tool for tool in create_memory_tools(session.memory_manager)}
        result = await tools["memory_read"].execute(path="user.md")
        assert result.success
        assert json.loads(result.content)["content"] == '<mem>称呼 <p>W</p> &lt;用户&gt;。\n第二行</mem>'
        assert '称呼 <p>W</p> &lt;用户&gt;。\n第二行' in prompt and '<mem>' not in prompt
        assert "### User Profile" in prompt and "### Long-term Memory" in prompt
        assert prompt.index("### Long-term Memory") < prompt.index("### User Profile")
        assert all(text not in prompt for text in ("### User-maintained Memory", "{USER_ITEMS}", "用户主动维护"))
        assert "### 最近几天的记忆摘要" not in prompt
        assert "time=" not in prompt and "priority=" not in prompt
        assert "回复和产物中不主动提及记忆" in prompt
        assert await session.memory_manager.read_memory("memory://qa/example") == raw
        assert "time=" not in await session.memory_manager.read_memory()
        assert memory_http.profile == raw
    finally:
        await session.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("failed_path", [None, "memory://user.md"])
async def test_memsense_daily_empty_snapshot_and_read_failure_keep_the_main_task_running(
    tmp_path, memory_http, caplog, failed_path, monkeypatch,
):
    memory_http.profile = memory_http.files["memory://memory.md"] = ""
    if failed_path:
        memory_http.handler = lambda request, payload: httpx.Response(400, json={"ok": False}) if payload.get("path") == failed_path else None
    session, llm = await managed_session(tmp_path, prompt="前置规则\n{MEMORY_CONTEXT}\n后置规则")
    try:
        await session.memory_runtime._warm_task
        assert (await run(session, "首次为空")).final_content == "最终回答"
        memory_http.handler = None
        memory_http.profile = "后来保存的画像"
        set_memory_date(monkeypatch, date(2026, 11, 29))
        await run(session, "继续", "run-2")
        first, second = [r["messages"][0].content for r in llm.requests]
        assert first == second and "## Memory Content" not in first and "后来保存的画像" not in first
        assert "前置规则" in first and "后置规则" in first
        assert all("date-memory" not in body.get("path", "") for _, body in memory_http.calls)
        if failed_path:
            assert "status=400" in caplog.text
    finally:
        await session.aclose()


@pytest.mark.asyncio
async def test_memsense_partial_read_failure_keeps_other_sections_and_logs(tmp_path, memory_http, caplog):
    """一个日期文件故障不丢弃成功的核心和日期内容，日志不泄漏正文。"""
    memory_http.files["memory://date-memory/2026-10-06.md"] = "有效日期摘要"
    memory_http.handler = lambda request, payload: (
        httpx.Response(400, json={"ok": False})
        if payload.get("path") in {"memory://memory.md", "memory://date-memory/2026-10-07.md"} else None)
    settings = backend_settings(tmp_path)
    settings.memory_external.date_memory_load_days = 2
    backend = create_memory_backend(settings)
    content = await backend.load_context(query="进展", timestamp=1791331200000)
    assert "用户偏好中文" in content and "有效日期摘要" in content
    assert "## Long-term Memory" not in content and "### 2026-10-07" not in content
    assert "operation=read" in caplog.text and "status=400" in caplog.text
    assert "有效日期摘要" not in caplog.text


@pytest.mark.asyncio
async def test_date_preload_can_be_disabled_without_disabling_core_files(tmp_path, memory_http):
    """天数为零只关闭日期预载，核心文件继续正常读取。"""
    settings = backend_settings(tmp_path)
    settings.memory_external.date_memory_load_days = 0
    content = await create_memory_backend(settings).load_context(query="画像")
    assert "## User Profile" in content
    assert [body["path"] for _, body in memory_http.calls] == ["memory://user.md", "memory://memory.md"]
    for invalid in [-1, 32]:
        with pytest.raises(ValueError):
            ExternalMemoryConfig(date_memory_load_days=invalid)


@pytest.mark.asyncio
@pytest.mark.parametrize("budget", [1, 300, 800, 2000])
@pytest.mark.parametrize("for_system_prompt", [False, True])
async def test_memsense_context_budget_keeps_complete_entry_boundaries(tmp_path, memory_http, budget, for_system_prompt):
    """总字符预算涵盖标题规则，截断不会把 mem 条目切成半个标签。"""
    memory_http.profile = '<mem time="2026-10-07 00:00:00" priority="1">' + "长内容" * 3000 + "</mem>"
    settings = backend_settings(tmp_path)
    settings.memory_external.context_max_chars = budget
    backend = create_memory_backend(settings)
    content = await backend.load_context(query="画像", for_system_prompt=for_system_prompt)
    assert len(content) <= budget
    assert content.count("<mem>") == content.count("</mem>")
    if content and for_system_prompt:
        assert content.startswith("### Long-term Memory\n\n```markdown\n")
        assert "### User Profile" not in content and "memory_read" not in content
        assert "--- MEMORY START ---" not in content and "{USER_PROFILE}" not in content
    elif content:
        assert content.startswith("# Memory Context") and content.endswith("用户询问记忆来源时如实说明。")


@pytest.mark.asyncio
@pytest.mark.parametrize("backend_type", ["generic", "mem0", "memu"])
async def test_mapped_backends_use_only_the_first_daily_query_for_system_memory(
    tmp_path, memory_http, backend_type, monkeypatch,
):
    """通用 HTTP 映射保留原始条目及查询参数，同日只请求一次。"""
    today = date(2026, 11, 26)
    set_memory_date(monkeypatch, today)
    content = '<mem time="自定义格式" priority="服务自己的值">通用结果</mem>'
    memory_http.profile = content
    memory_http.handler = lambda request, payload: (
        httpx.Response(403) if payload["q"] == "读取失败"
        else httpx.Response(200, json={"text": memory_http.profile})
    )
    settings = backend_settings(tmp_path)
    settings.memory_backend_type = backend_type
    settings.memory_external.recall = MemoryHttpOperation(
        path="/context", request={"q": "${query}"}, response_path="text",
    )
    session, llm = await managed_session(
        tmp_path, settings, prompt="之前\n{MEMORY_CONTEXT}\n--- MEMORY START ---旧记忆--- MEMORY END ---\n之后",
    )
    try:
        await run(session, "首轮")
        memory_http.profile = "新记忆"
        await run(session, "同日不刷新", "run-2")
        set_memory_date(monkeypatch, today + timedelta(days=1))
        await run(session, "次日首轮", "run-3")
        set_memory_date(monkeypatch, today + timedelta(days=2))
        await run(session, "读取失败", "run-4")
        await run(session, "同日不重试", "run-5")
        requests = [request["messages"] for request in llm.requests]
        first, same, changed, failed, no_retry = [messages[0].content for messages in requests]
        assert first == same and content in first
        assert "## User Profile" not in first and "## Recent Date Memory" not in first
        assert "新记忆" in changed and content not in changed
        assert failed == no_retry and "--- MEMORY START ---" not in failed
        assert first.index("之前") < first.index("之后")
        assert all(marker not in first for marker in ("{MEMORY_CONTEXT}", "旧记忆"))
        assert not any(history_snapshots(messages) for messages in requests)
        assert memory_http.calls == [
            ("/context", {"q": question}) for question in ("首轮", "次日首轮", "读取失败")
        ]
    finally:
        await session.aclose()


@pytest.mark.parametrize("profile", ["cli", "acp", "python"])
@pytest.mark.parametrize("prepared", [False, True])
@pytest.mark.parametrize("mode", ["local", "disabled", "utility", "memsense"])
@pytest.mark.asyncio
async def test_shared_prompt_slot_respects_local_and_disabled_sessions(tmp_path, memory_http, profile, prepared, mode):
    """三种宿主和旧资源装配路径使用同一个槽位规则，关闭后不泄漏占位符。"""
    config = session_config(tmp_path)
    config.agent = backend_settings(tmp_path) if mode == "memsense" else AgentConfig(
        enable_memory=mode != "disabled", memory_dir=str(tmp_path / "memory"),
        enable_memory_extraction=False, memory_maintainer_enabled=False)
    backend = create_memory_backend(config.agent)
    if mode == "local":
        backend.write_core("原有本地记忆")
        backend.write_context("项目规则来自本地搜索索引", topic="project")
    prompt = "之前\n{MEMORY_BLOCK}\n之后"
    llm = RecordingLLM()
    session = await AgentSession.open(config=config, host=HostBindings(
        llm_client=llm, system_prompt=prompt, tools=[] if prepared else None,
        base_tools=[], memory_manager=backend if mode in {"local", "memsense"} else None,
    ), options=SessionOptions(workspace_dir=tmp_path, profile=profile, utility=mode == "utility"))
    try:
        result = session.agent.system_prompt
        assert "{MEMORY_BLOCK}" not in result and "{MEMORY_CONTENT}" not in result
        assert result.count("## Memory Rules") == 1
        assert "## Memory Content\n之后" in result
        if mode == "local":
            assert result.index("之前") < result.index("之后")
            assert "原有本地记忆" not in result
            await run(session, "使用本地记忆")
            snapshot = llm.requests[-1]["messages"][0]
            assert snapshot.role == "system" and "[Core Memory]" in snapshot.content
            assert "[Memory Search Routing]" in snapshot.content and "`project`" in snapshot.content
            assert "原有本地记忆" in snapshot.content and not history_snapshots(session.agent.messages)
        else:
            assert "--- MEMORY START ---" not in result
        if mode == "memsense":
            # 启用 MemSense 的新会话会后台预载核心文件，不依赖装配过程是否让出事件循环。
            await asyncio.wait_for(session.memory_runtime._warm_task, 3)
            assert sorted(memory_http.calls, key=lambda item: item[1]["path"]) == [
                ("/v1/memory/files/read", {"tenant_id": "default", "user_id": "default", "path": path})
                for path in ("memory://memory.md", "memory://user.md")
            ]
        else:
            assert not memory_http.calls
    finally:
        await session.aclose()


def test_explicit_memory_slot_takes_precedence_over_old_blocks():
    """老块迁移和重复占位不会导致上下文累积或改变其他提示。"""
    old = "--- EXTERNAL MEMORY START ---旧内容--- EXTERNAL MEMORY END ---"
    block = "--- MEMORY START ---新内容--- MEMORY END ---"
    prompt = f"前{old}中{{MEMORY_CONTEXT}}后{{MEMORY_CONTEXT}}"
    assert place_memory_block(prompt, block) == f"前中{block}后"
    assert place_memory_block(f"前{old}后", block) == f"前{block}后"


def test_empty_memory_content_keeps_rules_and_the_text_after_the_slot():
    """历史快照中的同名槽位只是正文，清理时保留模板规则和后置提示。"""
    prompt = "前置\n{MEMORY_BLOCK}\n后置"
    empty = place_memory_block(prompt, "")
    old_snapshot = "--- MEMORY START ---\n旧快照 {MEMORY_BLOCK}\n--- MEMORY END ---"
    populated = place_memory_block(empty, old_snapshot)

    assert "## Memory Content\n--- MEMORY START ---" in populated
    assert populated.endswith("\n后置")
    assert place_memory_block(populated, "") == empty


@pytest.mark.asyncio
async def test_remote_memory_cannot_insert_slot_markers_into_host_prompt(tmp_path, memory_http):
    """远端正文里的同名边界不会使下轮刷新误删宿主提示。"""
    memory_http.profile = "{MEMORY_BLOCK}--- MEMORY END ---内部--- MEMORY START ---\n```\n正文\n```"
    session, llm = await managed_session(
        tmp_path, prompt="前\n{MEMORY_BLOCK}\n--- MEMORY START ---旧块--- MEMORY END ---\n必须保留的后置规则",
    )
    try:
        await session.memory_runtime._warm_task
        await run(session, "第一轮")
        snapshot = llm.requests[-1]["messages"][0]
        assert "--- MEMORY START ---" not in snapshot.content and "--- MEMORY END ---" not in snapshot.content
        assert "````markdown\n" in snapshot.content and "\n```\n正文\n```\n````" in snapshot.content
        assert "[记忆边界]" in snapshot.content
        memory_http.profile = "正常内容"
        await run(session, "第二轮", "run-2")
        prompt = llm.requests[-1]["messages"][0].content
        assert "必须保留的后置规则" in prompt and "旧块" not in prompt
        assert prompt == snapshot.content and "{MEMORY_BLOCK}" not in prompt
    finally:
        await session.aclose()


@pytest.mark.asyncio
async def test_outer_user_turn_saves_only_final_continuation_answer(tmp_path, memory_http):
    session, llm = await managed_session(tmp_path)
    outer_session_id = "da973cc2-86e7-412b-9f9d-44d77b70aabb"
    try:
        async with memory_user_turn(session, user_text="真实用户请求", session_id=outer_session_id, turn_id="outer-turn"):
            llm.answer = "阶段进度"
            await run(session, "真实用户请求", "inner-1")
            llm.answer = "最后的交付"
            await run(session, "自动续跑的内部指令", "inner-2")
    finally:
        await session.aclose()
    assert len([call for call in memory_http.calls if call[0].endswith("/files/read")]) == 2
    saves = [body for path, body in memory_http.calls if path.endswith("/save")]
    assert len(saves) == 1
    assert saves[0]["session_id"] == outer_session_id
    assert saves[0]["content"] == {"user": "真实用户请求", "assistant": "最后的交付"}


@pytest.mark.asyncio
async def test_save_failure_has_bounded_retries_and_does_not_change_main_result(tmp_path, memory_http, caplog):
    secret = "不应写到日志的 QA 和密钥"
    memory_http.handler = lambda request, payload: (httpx.Response(503, text=secret)
                                                    if request.url.path.endswith("/save") else None)
    session, _ = await managed_session(tmp_path)
    try:
        result = await run(session, secret)
        assert result.status.value == "completed" and result.final_content == "最终回答"
    finally:
        await session.aclose()
    assert len([call for call in memory_http.calls if call[0].endswith("/save")]) == 2
    assert "operation=save" in caplog.text and "status=503" in caplog.text and "abandoned" in caplog.text
    assert "tenant=default user=default session=session-1 turn=run-1" in caplog.text
    assert secret not in caplog.text


@pytest.mark.asyncio
async def test_first_read_failure_adds_no_snapshot_and_preserves_main_task(tmp_path, memory_http, caplog):
    memory_http.handler = lambda request, payload: httpx.Response(400, json={"ok": False}) if request.url.path.endswith("/files/read") else None
    session, llm = await managed_session(tmp_path)
    try:
        await session.memory_runtime._warm_task
        result = await run(session, "第一次")
        assert result.final_content == "最终回答"
        assert not history_snapshots(llm.requests[-1]["messages"])
    finally:
        await session.aclose()
    assert "operation=read" in caplog.text and "status=400" in caplog.text


@pytest.mark.asyncio
async def test_failed_cleanup_after_done_does_not_save_successful_looking_qa(tmp_path, memory_http):
    session, _ = await managed_session(tmp_path)

    async def failed_stream(**kwargs):
        yield DoneEvent(stop_reason=StopReason.END_TURN, final_content="看起来成功")
        raise RuntimeError("清理失败")

    session.run_events = failed_stream
    try:
        with pytest.raises(RuntimeError, match="清理失败"):
            await run(session, "用户请求")
    finally:
        await session.aclose()
    assert not [call for call in memory_http.calls if call[0].endswith("/save")]


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", [StopReason.CANCELLED, StopReason.ERROR, StopReason.WAITING_FOR_USER])
async def test_incomplete_runs_do_not_save_qa(tmp_path, memory_http, reason):
    session, _ = await managed_session(tmp_path)

    async def incomplete_stream(**kwargs):
        yield DoneEvent(stop_reason=reason, final_content="未完成片段")

    session.run_events = incomplete_stream
    try:
        await run(session, "请求")
    finally:
        await session.aclose()
    assert not [call for call in memory_http.calls if call[0].endswith("/save")]


@pytest.mark.asyncio
async def test_session_identity_rebinds_borrowed_memory_tools(tmp_path, memory_http):
    config = session_config(tmp_path)
    config.agent = backend_settings(tmp_path, memory_tenant_id="tenant")
    process_backend = create_memory_backend(config.agent)
    sessions = []
    try:
        for user in ("alice", "bob"):
            session = await AgentSession.open(config=config, host=HostBindings(
                llm_client=RecordingLLM(), system_prompt="system", base_tools=create_memory_tools(process_backend),
                memory_manager=process_backend, output=lambda _: None),
                options=SessionOptions(profile="acp", workspace_dir=tmp_path, memory_user_id=user))
            sessions.append(session)
            assert session.memory_extractor is None
            assert "memory_write" in session.agent.tools and "memory_edit" in session.agent.tools
            await session.agent.tools["memory_search"].execute(query="test")
        assert config.agent.memory_user_id == "default"
        searches = [body for path, body in memory_http.calls if path.endswith("/resource_search")]
        assert [body["user_id"] for body in searches] == ["alice", "bob"]
        assert all(body["tenant_id"] == "tenant" for body in searches)
        assert sessions[0].memory_manager.corrections.memory_dir != sessions[1].memory_manager.corrections.memory_dir
        assert sessions[0].memory_runtime is not sessions[1].memory_runtime
    finally:
        for session in sessions:
            await session.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("profile", ["cli", "acp", "python"])
async def test_identity_override_preserves_borrowed_local_backend(tmp_path, memory_http, enabled, profile):
    config = session_config(tmp_path)
    config.agent = backend_settings(tmp_path, enable_memory=enabled, enable_memory_extraction=False)
    backend = MemoryManager(config.agent.memory_dir)
    session = await AgentSession.open(config=config, host=HostBindings(
        llm_client=RecordingLLM(), system_prompt="system", base_tools=create_memory_tools(backend),
        memory_manager=backend, output=lambda _: None), options=SessionOptions(
            profile=profile, workspace_dir=tmp_path, memory_user_id="alice"))
    try:
        assert isinstance(session.memory_manager, MemoryManager)
        assert session.memory_manager.memory_dir != backend.memory_dir
        assert session.memory_runtime is None
        await run(session, "只使用本地记忆")
    finally:
        await session.aclose()
    assert memory_http.calls == []


@pytest.mark.asyncio
async def test_disabled_memory_removes_borrowed_tools_and_performs_no_http(tmp_path, memory_http):
    config = session_config(tmp_path)
    config.agent = backend_settings(tmp_path, enable_memory=False)
    backend = create_memory_backend(config.agent)
    session = await AgentSession.open(config=config, host=HostBindings(
        llm_client=RecordingLLM(), system_prompt="system", base_tools=create_memory_tools(backend),
        memory_manager=backend, output=lambda _: None), options=SessionOptions(profile="acp", workspace_dir=tmp_path))
    try:
        assert session.memory_runtime is None
        assert not any(name.startswith("memory_") for name in session.agent.tools)
        await run(session, "无需记忆")
    finally:
        await session.aclose()
    assert memory_http.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["read", "search", "save"])
async def test_malformed_external_response_reports_failure(tmp_path, memory_http, caplog, operation):
    memory_http.handler = lambda request, payload: httpx.Response(200, json={"ok": True, "data": "错误类型"})
    backend = create_memory_backend(backend_settings(tmp_path))
    if operation == "save":
        with pytest.raises(MemoryBackendError):
            await backend.save_turn("问题", "回答", session_id="s", turn_id="t", timestamp=1)
    else:
        tool = next(tool for tool in create_memory_tools(backend) if tool.name == "memory_" + operation)
        result = await tool.execute(**({"query": "项目"} if operation == "search" else {"path": "user.md"}))
        assert result.success and json.loads(result.content) == ([] if operation == "search" else {})
    expected = "invalid_file_response" if operation == "read" else f"invalid_{operation}_response"
    assert expected in caplog.text


@pytest.mark.asyncio
async def test_shutdown_cancels_pending_save_with_diagnostic(tmp_path, caplog):
    backend = create_memory_backend(backend_settings(tmp_path))
    backend.config.shutdown_timeout_seconds = 0.01
    runtime = MemoryRuntime(backend)

    async def unfinished_result(**kwargs):
        await asyncio.Event().wait()

    from box_agent.memory import _MemoryTurn

    runtime.schedule(_MemoryTurn("用户", "session", "turn", 1, SimpleNamespace(result=unfinished_result)))
    await runtime.aclose()
    assert not runtime.tasks
    assert "abandoned_shutdown" in caplog.text


@pytest.mark.asyncio
async def test_acp_completes_while_memsense_warmup_is_stalled(tmp_path, memory_http, monkeypatch):
    from box_agent.acp import BoxACPAgent
    from box_agent.memory import MemsenseMemoryBackend
    from tests.test_acp import DoneLLM, DummyConn

    started, release = asyncio.Event(), asyncio.Event()

    async def blocked_context(self, **kwargs):
        started.set()
        await release.wait()
        return "late content"

    monkeypatch.setattr(MemsenseMemoryBackend, "load_context", blocked_context)
    config = session_config(tmp_path)
    config.agent = backend_settings(tmp_path, enable_memory_extraction=False)
    llm = DoneLLM()
    host = BoxACPAgent(DummyConn(), config, llm, [], "system")
    try:
        info = await host.new_session(**acp_params(SimpleNamespace(cwd=str(tmp_path), field_meta={})))
        await asyncio.wait_for(started.wait(), 1)
        for expected in (1, 2):
            response = await asyncio.wait_for(host.prompt(**acp_params(SimpleNamespace(
                sessionId=info.sessionId, field_meta={}, prompt=[{"text": "继续"}]))), 2)
            assert response.stopReason == "end_turn" and llm.calls == expected
            release.set()
        history = host._sessions[info.sessionId].memory_manager.memory_history
        assert history.frozen and not history.system_block
    finally:
        release.set()
        await host.aclose()


@pytest.mark.asyncio
async def test_acp_autopilot_saves_latest_user_request_with_session_identity(tmp_path, memory_http, capsys):
    from box_agent.acp import BoxACPAgent
    from tests.test_acp import DummyConn, GoalAutopilotCompleteLLM

    config = session_config(tmp_path)
    # GoalAutopilotCompleteLLM scripts direct legacy goal_write calls.
    config.agent = backend_settings(tmp_path, max_steps=3, goal_autopilot_max_turns=2, tool_interface_version=1)
    config.agent.enable_memory_extraction = False
    host = BoxACPAgent(DummyConn(), config, GoalAutopilotCompleteLLM(), [], "system")
    try:
        info = await host.new_session(**acp_params(SimpleNamespace(cwd=str(tmp_path), field_meta={
            "session_mode": "general", "memory": {"tenant_id": "tenant-acp", "user_id": "user-acp"},
            "goal": {"objective": "完成请求", "status": "active"},
        })))
        response = await host.prompt(**acp_params(SimpleNamespace(sessionId=info.sessionId, field_meta={"ui_language": "zh"},
            prompt=[{"text": "此前聊天：旧问题与旧回答\n当前用户问题：真实请求"}])))
        assert response.stopReason == "end_turn"
        assert response.field_meta["goalAutopilot"]["continuations"] == 1
        state = host._sessions[info.sessionId]
        assert "memory_write" not in state.agent.tools
        assert (await host.ext_method("memory_proposal_list", {"sessionId": info.sessionId}))["candidates"] == []
        assert (await host.ext_method("memory_proposal_apply", {"sessionId": info.sessionId}))["error"] == "memory_unavailable"
    finally:
        await host.aclose()
    assert len([call for call in memory_http.calls if call[0].endswith("/files/read")]) == 2
    saves = [body for path, body in memory_http.calls if path.endswith("/save")]
    assert len(saves) == 1
    assert saves[0]["tenant_id"] == "tenant-acp" and saves[0]["user_id"] == "user-acp"
    assert str(uuid.UUID(saves[0]["session_id"])) == saves[0]["session_id"]
    assert saves[0]["content"] == {"user": "真实请求", "assistant": "goal done"}
    assert capsys.readouterr().out == ""


def test_cli_autopilot_refreshes_once_and_saves_only_final_qa(tmp_path, memory_http, monkeypatch):
    import box_agent.cli as cli

    path = tmp_path / "config.yaml"
    path.write_text("api_key: test\n", encoding="utf-8")
    config = session_config(tmp_path)
    config.agent = backend_settings(tmp_path, goal_autopilot_max_turns=2)
    config.agent.enable_memory_extraction = False
    config.agent.memory_maintainer_enabled = False
    config.tools.allow_full_access = True
    calls = []

    async def base_tools(*args, **kwargs):
        return [], None, None, None

    async def agent_run(self, **kwargs):
        calls.append(self.system_prompt)
        yield DoneEvent(stop_reason=StopReason.END_TURN, final_content=f"回复{len(calls)}")

    monkeypatch.setattr(cli.Config, "get_default_config_path", staticmethod(lambda: path))
    monkeypatch.setattr(cli.Config, "from_yaml", staticmethod(lambda _: config))
    monkeypatch.setattr(cli.Config, "find_config_file", staticmethod(lambda _: None))
    monkeypatch.setattr(cli, "LLMClient", lambda **kwargs: RecordingLLM())
    monkeypatch.setattr(cli, "initialize_base_tools", base_tools)
    monkeypatch.setattr(cli, "add_workspace_tools", lambda *args, **kwargs: None)
    monkeypatch.setattr(cli.Agent, "run_events", agent_run)
    monkeypatch.setattr(cli, "should_continue_goal_autopilot", lambda *args: len(calls) < 2)
    result = asyncio.run(cli.run_agent(tmp_path, task="用户任务", initial_goal="完成用户任务",
                                       sandbox_mode=False, verify_api=False))
    assert result == 0 and len(calls) == 2
    assert all("用户偏好中文" not in prompt for prompt in calls)
    assert len([call for call in memory_http.calls if call[0].endswith("/files/read")]) == 2
    saves = [body for path, body in memory_http.calls if path.endswith("/save")]
    assert len(saves) == 1
    assert saves[0]["content"] == {"user": "用户任务", "assistant": "回复2"}
    assert str(uuid.UUID(saves[0]["session_id"])) == saves[0]["session_id"]


@pytest.mark.asyncio
async def test_generic_optional_recall_read_identity_mapping_and_error_flag(tmp_path, memory_http):
    memory_http.handler = lambda request, payload: httpx.Response(200, json={"success": True, "value": "通用内容"})
    config = ExternalMemoryConfig(base_url="http://memory.test",
        recall=MemoryHttpOperation(path="/context", request={"owner": "${user_id}"}, response_path="value"),
        read=MemoryHttpOperation(path="/get", request={"key": "${path}"}, response_path="value",
                                 success_path="success"))
    settings = AgentConfig(memory_dir=str(tmp_path / "mem"), memory_backend_type="generic",
                           memory_user_id="user-a", memory_external=config)
    backend = create_memory_backend(settings)
    assert await backend.load_context(query="q") == "通用内容"
    assert await backend.read_memory("profile-key") == "通用内容"
    tools = {tool.name: tool for tool in create_memory_tools(backend)}
    assert "required" not in tools["memory_read"].parameters
    assert (await tools["memory_read"].invoke({})).content == "通用内容"
    assert "memory_write" not in tools and "memory_edit" not in tools
    assert memory_http.calls == [("/context", {"owner": "user-a"}), ("/get", {"key": "profile-key"}),
                                 ("/get", {"key": ""})]
    memory_http.handler = lambda request, payload: httpx.Response(200, json={"success": False, "value": "失败"})
    with pytest.raises(MemoryBackendError):
        await backend.read_memory("profile-key")


@pytest.mark.asyncio
async def test_read_tool_reports_failure_and_missing_core_file_is_empty(tmp_path, memory_http):
    backend = create_memory_backend(backend_settings(tmp_path))
    tool = next(tool for tool in create_memory_tools(backend) if tool.name == "memory_read")
    memory_http.handler = lambda request, payload: httpx.Response(200, json={
        "ok": True, "data": core_file_response(payload["path"], "", exists=False)})
    result = await tool.execute(path="user.md")
    assert result.success and json.loads(result.content)["exists"] is False
    memory_http.handler = lambda request, payload: httpx.Response(400, json={"ok": False})
    assert (await tool.execute(path="user.md")).content == "{}"


@pytest.mark.asyncio
async def test_memsense_core_tools_require_two_short_paths_and_block_other_resources(tmp_path, memory_http):
    """参数枚举和直接执行均不能访问其他记忆资源，也不能省略路径。"""
    tools = {tool.name: tool for tool in create_memory_tools(create_memory_backend(backend_settings(tmp_path)))}
    for name, arguments in (
        ("memory_read", {}), ("memory_write", {"content": "<mem>新记忆</mem>"}),
        ("memory_edit", {"old_text": "", "new_text": "<mem>新记忆</mem>"}),
    ):
        tool = tools[name]
        assert "path" in tool.parameters["required"]
        assert tool.parameters["properties"]["path"]["enum"] == ["user.md", "memory.md"]
        assert "user.md" in tool.description and "memory.md" in tool.description
        if tool.name == "memory_edit":
            assert "memory-guide" in tool.description and "确认条目已删除" in tool.description
        if name != "memory_read":
            assert "memory_read" in tool.description
        expected = {} if name == "memory_read" else {"applied": None}
        assert json.loads((await tool.invoke(arguments)).content) == expected
        for path in ("", "memory://user.md", "date-memory/2026-10-09.md", "../user.md", "user.md/", "qa/chunk"):
            assert json.loads((await tool.invoke({"path": path, **arguments})).content) == expected
            result = await tool.execute(path=path, **arguments)
            if name == "memory_read":
                assert json.loads(result.content) == {}
            else:
                assert not result.success and result.error
    assert memory_http.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("path,rule_field", [("user.md", "user_profile_update_rules"),
                                          ("memory.md", "long_term_memory_update_rules")])
async def test_memsense_read_returns_separate_model_visible_rules_without_storage_metadata(tmp_path, memory_http, path, rule_field):
    """规则与正文分字段返回，不能泄漏原始属性或混进记忆条目。"""
    raw = '<mem time="2026-10-07 11:24:33" priority="2">称呼 <p>W</p> &lt;用户&gt;。\n第二行</mem>'
    memory_http.files["memory://" + path] = raw
    tool = next(tool for tool in create_memory_tools(create_memory_backend(backend_settings(tmp_path)))
                if tool.name == "memory_read")
    result = await tool.invoke({"path": path})
    data = json.loads(result.content)
    assert result.success and data == result.raw_output == json.loads(result.model_context)
    assert data["path"] == path and data["exists"] is True
    assert data["content"] == "<mem>称呼 <p>W</p> &lt;用户&gt;。\n第二行</mem>"
    assert "完整重写" in data["memory_edit_write_rules"] and data[rule_field]
    assert set(data) == {"path", "exists", "content", "memory_edit_write_rules", rule_field}
    assert memory_http.files["memory://" + path] == raw


@pytest.mark.asyncio
async def test_memsense_modifications_require_explicit_read_of_same_file(tmp_path, memory_http):
    """自动预载不解锁修改，读取另一文件也不能解锁目标文件。"""
    backend = create_memory_backend(backend_settings(tmp_path))
    tools = {tool.name: tool for tool in create_memory_tools(backend)}
    await backend.load_context(query="记住偏好")
    for name, arguments in (("memory_write", {"content": "<mem>新记忆</mem>"}),
                            ("memory_edit", {"old_text": "", "new_text": "<mem>新记忆</mem>"})):
        result = await tools[name].invoke({"path": "user.md", **arguments})
        assert not result.success and result.error
    await tools["memory_read"].invoke({"path": "memory.md"})
    result = await tools["memory_write"].invoke({"path": "user.md", "content": "<mem>新记忆</mem>"})
    assert not result.success and result.error
    assert not [call for call in memory_http.calls if call[0].endswith("/write")]


@pytest.mark.asyncio
async def test_memsense_create_after_missing_read_then_append_replace_and_delete(tmp_path, memory_http):
    """创建与连续编辑复用成功版本，真实请求只携带存储条目和身份。"""
    backend = create_memory_backend(backend_settings(tmp_path, memory_tenant_id="tenant", memory_user_id="user"))
    tools = {tool.name: tool for tool in create_memory_tools(backend)}
    memory_http.files["memory://user.md"] = None
    read = json.loads((await tools["memory_read"].invoke({"path": "user.md"})).content)
    assert read["exists"] is False and read["memory_edit_write_rules"]
    assert not (await tools["memory_edit"].invoke({"path": "user.md", "old_text": "", "new_text": "<mem>新增</mem>"})).success
    assert (await tools["memory_write"].invoke({"path": "user.md", "content": "<mem>用户姓名为 W</mem>"})).success
    created = memory_http.files["memory://user.md"]
    first = [body for path, body in memory_http.calls if path.endswith("/write")][0]
    assert set(first) == {"tenant_id", "user_id", "path", "content"}
    assert first["tenant_id"] == "tenant" and first["user_id"] == "user"
    assert 'priority="1"' in created and 'time="' in created
    assert "rules" not in created
    edits = [
        ("", "<mem>用户偏好简洁回答</mem><mem>用户喜欢先讨论方案</mem>"),
        ("<mem>用户偏好简洁回答</mem><mem>用户喜欢先讨论方案</mem>",
         "<mem>用户偏好简洁回答</mem><mem>改代码前需要确认</mem>"),
        ("<mem>改代码前需要确认</mem>", ""),
    ]
    for old_text, new_text in edits:
        before = memory_http.files["memory://user.md"]
        result = await tools["memory_edit"].invoke({"path": "user.md", "old_text": old_text, "new_text": new_text})
        assert result.success, result.error
        request_path, body = memory_http.calls[-1]
        assert request_path == "/v1/memory/files/write"
        assert body["base_revision"] == core_file_response("memory://user.md", before)["revision"]
        assert created in body["content"]
    assert json.loads(result.content)["content"] == "<mem>用户姓名为 W</mem>\n<mem>用户偏好简洁回答</mem>\n"


@pytest.mark.asyncio
async def test_memsense_full_rewrite_preserves_unchanged_entry_metadata(tmp_path, memory_http):
    """完整重写保留未变条目属性，替换条目按新记忆生成普通优先级。"""
    old = '<mem time="2026-10-07 11:24:33" priority="3">原样保留</mem>'
    memory_http.files["memory://memory.md"] = old + '\n<mem time="2026-10-06 08:00:00" priority="2">被替换</mem>'
    tools = {tool.name: tool for tool in create_memory_tools(create_memory_backend(backend_settings(tmp_path)))}
    await tools["memory_read"].invoke({"path": "memory.md"})
    result = await tools["memory_write"].invoke({"path": "memory.md", "content": "<mem>原样保留</mem><mem>新条目</mem>"})
    assert result.success
    stored = memory_http.files["memory://memory.md"]
    assert stored.startswith(old + "\n")
    assert 'priority="1">新条目</mem>' in stored and "被替换" not in stored


@pytest.mark.asyncio
async def test_memsense_edit_preserves_protected_entries_and_rejects_ambiguous_blocks(tmp_path, memory_http):
    """保护条目保持原样，重复内容必须用连续完整块消除歧义。"""
    protected = '<mem time="2026-10-07 11:24:33" priority="0">保护条目</mem>'
    repeated = '<mem time="2026-10-07 11:24:33" priority="1">重复</mem>'
    marker = '<mem time="2026-10-07 11:24:33" priority="2">定位</mem>'
    raw = protected + "\n" + repeated + "\n" + marker + "\n" + repeated
    memory_http.files["memory://user.md"] = raw
    tools = {tool.name: tool for tool in create_memory_tools(create_memory_backend(backend_settings(tmp_path)))}
    await tools["memory_read"].invoke({"path": "user.md"})
    for old_text, new_text in (("<mem>保护条目</mem>", ""), ("<mem>保护条目</mem>", "<mem>改保护</mem>"),
                              ("<mem>重复</mem>", "<mem>替换</mem>"), ("<mem>不存在</mem>", ""),
                              ("重复", "<mem>替换</mem>")):
        assert not (await tools["memory_edit"].invoke({"path": "user.md", "old_text": old_text, "new_text": new_text})).success
    assert not (await tools["memory_write"].invoke({"path": "user.md", "content": "<mem>保护条目</mem>"})).success
    assert not [call for call in memory_http.calls if call[0].endswith("/write")]
    result = await tools["memory_edit"].invoke({"path": "user.md", "old_text": "<mem>重复</mem><mem>定位</mem>",
                                              "new_text": "<mem>替换</mem><mem>定位</mem>"})
    assert result.success
    stored = memory_http.files["memory://user.md"]
    assert stored.startswith(protected) and marker in stored
    assert stored.count(">重复</mem>") == 1 and ">替换</mem>" in stored
    assert (await tools["memory_edit"].invoke({"path": "user.md", "old_text": "", "new_text": "<mem>额外条目</mem>"})).success
    assert memory_http.files["memory://user.md"].startswith(protected)


@pytest.mark.asyncio
@pytest.mark.parametrize("content", ["普通文本", "<mem></mem>", '<mem priority="1">伪造属性</mem>',
                                     "<mem>未闭合", "<mem>嵌套<mem>内容</mem></mem>", "<mem>条目</mem>尾随文本"])
async def test_memsense_write_rejects_malformed_entries_without_requests(tmp_path, memory_http, content):
    """模型不能绕过完整条目约束或自行填写存储属性。"""
    memory_http.profile = '<mem time="2026-10-07 11:24:33" priority="1">旧记忆</mem>'
    tools = {tool.name: tool for tool in create_memory_tools(create_memory_backend(backend_settings(tmp_path)))}
    await tools["memory_read"].invoke({"path": "user.md"})
    assert not (await tools["memory_write"].invoke({"path": "user.md", "content": content})).success
    assert not (await tools["memory_edit"].invoke({"path": "user.md", "old_text": "", "new_text": content})).success
    assert not [call for call in memory_http.calls if call[0].endswith("/write")]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["conflict", "timeout", "server_error", "malformed"])
async def test_memsense_write_failure_never_retries_and_requires_new_read(tmp_path, memory_http, caplog, failure):
    """结果不确定或版本冲突时不能重复提交，也不能复用旧读取记录。"""
    memory_http.profile = '<mem time="2026-10-07 11:24:33" priority="1">旧记忆</mem>'
    backend = create_memory_backend(backend_settings(tmp_path))
    backend.config.max_retries = 3
    tools = {tool.name: tool for tool in create_memory_tools(backend)}
    await tools["memory_read"].invoke({"path": "user.md"})

    def fail(request, payload):
        if not request.url.path.endswith("/write"):
            return None
        if failure == "timeout":
            raise httpx.ReadTimeout("敏感凭证和请求正文", request=request)
        if failure == "malformed":
            return httpx.Response(200, json={"ok": True, "data": {"content": "响应损坏"}})
        return httpx.Response(409 if failure == "conflict" else 500,
                              json={"ok": False, "error": "敏感凭证和请求正文"})

    memory_http.handler = fail
    failed = await tools["memory_write"].invoke({"path": "user.md", "content": "<mem>新记忆</mem>"})
    if failure == "conflict":
        assert not failed.success and failed.error
    else:
        assert json.loads(failed.content) == {"applied": None} and failed.error is None
    retry = await tools["memory_edit"].invoke({"path": "user.md", "old_text": "", "new_text": "<mem>新记忆</mem>"})
    assert not retry.success and retry.error
    assert len([call for call in memory_http.calls if call[0].endswith("/write")]) == 1
    assert "敏感凭证" not in caplog.text and "新记忆" not in caplog.text
    memory_http.handler = None
    await tools["memory_read"].invoke({"path": "user.md"})
    assert (await tools["memory_write"].invoke({"path": "user.md", "content": "<mem>新记忆</mem>"})).success


@pytest.mark.asyncio
async def test_memsense_failed_read_revokes_previous_read_record(tmp_path, memory_http):
    """读取失败不使用上一次成功缓存，也不能把失败当成不存在。"""
    tools = {tool.name: tool for tool in create_memory_tools(create_memory_backend(backend_settings(tmp_path)))}
    assert (await tools["memory_read"].invoke({"path": "user.md"})).success
    memory_http.handler = lambda request, payload: httpx.Response(400, json={"ok": False})
    assert (await tools["memory_read"].invoke({"path": "user.md"})).content == "{}"
    result = await tools["memory_write"].invoke({"path": "user.md", "content": "<mem>新记忆</mem>"})
    assert not result.success and result.error
    assert not [call for call in memory_http.calls if call[0].endswith("/write")]


@pytest.mark.asyncio
async def test_memsense_core_read_records_are_isolated_even_for_same_identity(tmp_path, memory_http):
    """宿主借用同一后端与工具目录时，会话之间也不共享先读权限。"""
    config = session_config(tmp_path)
    config.agent = backend_settings(tmp_path)
    memory_http.profile = '<mem time="2026-10-07 11:24:33" priority="1">旧记忆</mem>'
    backend = create_memory_backend(config.agent)
    host = HostBindings(llm_client=RecordingLLM(), system_prompt="system", tools=create_memory_tools(backend),
                        memory_manager=backend)
    first = await AgentSession.open(config=config, host=host, options=SessionOptions(workspace_dir=tmp_path))
    second = await AgentSession.open(config=config, host=host, options=SessionOptions(workspace_dir=tmp_path))
    try:
        await first.agent.tools["memory_read"].invoke({"path": "user.md"})
        request = {"path": "user.md", "old_text": "", "new_text": "<mem>新记忆</mem>"}
        assert not (await second.agent.tools["memory_edit"].invoke(request)).success
        assert (await first.agent.tools["memory_edit"].invoke(request)).success
    finally:
        await first.aclose()
        await second.aclose()


@pytest.mark.asyncio
async def test_memsense_read_rules_reach_model_tool_message_but_not_system_prompt(tmp_path, memory_http):
    """使用真实工具消息管线证明规则字段可见，并且不会加入系统提示。"""
    class ReadThenAnswerLLM(RecordingLLM):
        async def generate_stream(self, **kwargs):
            self.requests.append(kwargs)
            if len(self.requests) == 1:
                yield StreamEvent(type="finish", finish_reason="tool_use", tool_calls=[ToolCall(
                    id="read-core", type="function",
                    function=FunctionCall(name="memory_read", arguments={"path": "user.md"}))])
            else:
                yield StreamEvent(type="text", delta="已读取")
                yield StreamEvent(type="finish", finish_reason="stop")

    # ReadThenAnswerLLM scripts a direct legacy memory_read call.
    session, _ = await managed_session(tmp_path, backend_settings(tmp_path, tool_interface_version=1))
    llm = ReadThenAnswerLLM()
    try:
        activated = await session.agent.tools["tool_search"].execute(tool_names=["memory_read", "memory_write", "memory_edit"])
        assert activated.success
        session.agent.add_user_message("读取用户画像")
        events = [item async for item in session.run_events(options=session.build_run_options(llm=llm, logger=None))]
        messages = llm.requests[-1]["messages"]
        tool_message = next(message for message in messages if message.role == "tool" and message.name == "memory_read")
        assert tool_message.content.startswith("{"), tool_message.content
        payload = json.loads(tool_message.content)
        assert payload["memory_edit_write_rules"] and payload["user_profile_update_rules"]
        assert payload["content"] == "用户偏好中文"
        assert "memory_edit_write_rules" not in messages[0].content
        assert "完整重写" not in messages[0].content
        schema = next(tool for tool in llm.requests[0]["tools"] if tool.name == "memory_read")
        assert schema.parameters["properties"]["path"]["enum"] == ["user.md", "memory.md"]
        assert events
    finally:
        await session.aclose()


@pytest.mark.asyncio
async def test_memsense_concurrent_edits_use_successive_revisions_without_losing_entries(tmp_path, memory_http):
    """同会话并发追加按文件串行，第二次提交基于第一次成功版本。"""
    memory_http.profile = '<mem time="2026-10-07 11:24:33" priority="1">原条目</mem>'
    tools = {tool.name: tool for tool in create_memory_tools(create_memory_backend(backend_settings(tmp_path)))}
    await tools["memory_read"].invoke({"path": "user.md"})
    results = await asyncio.gather(*(tools["memory_edit"].invoke({
        "path": "user.md", "old_text": "", "new_text": f"<mem>{body}</mem>"}) for body in ("追加甲", "追加乙")))
    assert all(result.success for result in results)
    stored = memory_http.files["memory://user.md"]
    assert all(body in stored for body in ("原条目", "追加甲", "追加乙"))
    requests = [body for path, body in memory_http.calls if path.endswith("/write")]
    assert requests[1]["base_revision"] == core_file_response("memory://user.md", requests[0]["content"])["revision"]


@pytest.mark.asyncio
async def test_memsense_cancelled_modification_requires_new_read(tmp_path, memory_http, monkeypatch):
    """取消可能发生在服务端提交后，因此也撤销旧版本的继续修改资格。"""
    memory_http.profile = '<mem time="2026-10-07 11:24:33" priority="1">原条目</mem>'
    backend = create_memory_backend(backend_settings(tmp_path))
    tools = {tool.name: tool for tool in create_memory_tools(backend)}
    await tools["memory_read"].invoke({"path": "user.md"})

    async def cancel(*args, **kwargs):
        raise asyncio.CancelledError

    monkeypatch.setattr(backend, "_post", cancel)
    request = {"path": "user.md", "old_text": "", "new_text": "<mem>新增</mem>"}
    with pytest.raises(asyncio.CancelledError):
        await tools["memory_edit"].invoke(request)
    result = await tools["memory_edit"].invoke(request)
    assert not result.success and result.error


@pytest.mark.asyncio
async def test_memsense_external_update_conflicts_until_file_is_read_again(tmp_path, memory_http):
    """后台整理改变内容后，旧版本修改不得覆盖新条目，重新读取后才能更新。"""
    raw = '<mem time="2026-10-07 11:24:33" priority="1">原条目</mem>'
    memory_http.profile = raw
    tools = {tool.name: tool for tool in create_memory_tools(create_memory_backend(backend_settings(tmp_path)))}
    await tools["memory_read"].invoke({"path": "user.md"})
    memory_http.files["memory://user.md"] = raw + '\n<mem time="2026-10-09 08:00:00" priority="1">后台新条目</mem>'
    request = {"path": "user.md", "old_text": "", "new_text": "<mem>工具新条目</mem>"}
    conflict = await tools["memory_edit"].invoke(request)
    assert not conflict.success and conflict.error
    assert "后台新条目" in memory_http.files["memory://user.md"]
    assert "工具新条目" not in memory_http.files["memory://user.md"]
    assert not (await tools["memory_edit"].invoke(request)).success
    await tools["memory_read"].invoke({"path": "user.md"})
    assert (await tools["memory_edit"].invoke(request)).success
    assert all(body in memory_http.files["memory://user.md"] for body in ("后台新条目", "工具新条目"))


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["revision", "exists", "path", "content"])
async def test_memsense_unverifiable_read_never_unlocks_modification(tmp_path, memory_http, fault):
    """损坏或指向其他文件的读取结果不能成为修改依据。"""
    def malformed(request, payload):
        data = core_file_response("memory://user.md", "")
        data[fault] = {"revision": "sha256:wrong", "exists": "true", "path": "memory://memory.md", "content": None}[fault]
        return httpx.Response(200, json={"ok": True, "data": data})

    memory_http.handler = malformed
    tools = {tool.name: tool for tool in create_memory_tools(create_memory_backend(backend_settings(tmp_path)))}
    assert (await tools["memory_read"].invoke({"path": "user.md"})).content == "{}"
    assert not (await tools["memory_write"].invoke({"path": "user.md", "content": "<mem>新条目</mem>"})).success
    assert not [call for call in memory_http.calls if call[0].endswith("/write")]


@pytest.mark.asyncio
async def test_background_save_does_not_take_over_delayed_event_consumer(tmp_path, memory_http):
    session, _ = await managed_session(tmp_path)
    try:
        handle = await AgentService().start(RunRequest("run-delayed", "s", "用户请求"), session=session,
                                            options=session.build_run_options(logger=None))
        # 等待后台保存完成，宿主随后仍应能读取完整事件流。
        for _ in range(100):
            if any(path.endswith("/save") for path, _ in memory_http.calls):
                break
            await asyncio.sleep(0.01)
        assert any(path.endswith("/save") for path, _ in memory_http.calls)
        events = [item async for item in handle.events()]
        assert any(isinstance(item.payload, DoneEvent) for item in events)
        assert (await handle.result()).final_content == "最终回答"
    finally:
        await session.aclose()


@pytest.mark.asyncio
async def test_prepared_tools_honor_identity_override_without_expanding_catalog(tmp_path, memory_http):
    config = session_config(tmp_path)
    config.agent = backend_settings(tmp_path)
    backend = create_memory_backend(config.agent)
    search = next(tool for tool in create_memory_tools(backend) if tool.name == "memory_search")
    session = await AgentSession.open(config=config, host=HostBindings(llm_client=RecordingLLM(),
        tools=[search], system_prompt="system", memory_manager=backend),
        options=SessionOptions(workspace_dir=tmp_path, memory_tenant_id="tenant-new", memory_user_id="user-new"))
    try:
        assert "memory_read" not in session.agent.tools
        assert session.memory_manager.tenant_id == "tenant-new"
        await session.agent.tools["memory_search"].execute(query="任务")
        assert memory_http.calls[-1][1]["tenant_id"] == "tenant-new"
        assert memory_http.calls[-1][1]["user_id"] == "user-new"
        assert backend.tenant_id == backend.user_id == "default"
    finally:
        await session.aclose()


@pytest.mark.asyncio
async def test_save_runs_in_background_and_close_flushes_accepted_work(tmp_path, memory_http):
    session, _ = await managed_session(tmp_path)
    started, release = asyncio.Event(), asyncio.Event()
    saved = []

    async def slow_save(user, assistant, **context):
        started.set()
        await release.wait()
        saved.append((user, assistant))

    session.memory_runtime.backend.save_turn = slow_save
    try:
        result = await asyncio.wait_for(run(session, "请求"), timeout=1)
        assert result.final_content == "最终回答"
        await asyncio.wait_for(started.wait(), timeout=1)
        assert saved == []
    finally:
        release.set()
        await session.aclose()
    assert saved == [("请求", "最终回答")]


@pytest.mark.asyncio
async def test_generic_accepts_no_content_save_response_and_keeps_qa_out_of_http_logs(tmp_path, memory_http, caplog):
    caplog.set_level(logging.INFO, logger="httpx")
    memory_http.handler = lambda request, payload: httpx.Response(204)
    settings = AgentConfig(memory_dir=str(tmp_path / "mem"), memory_backend_type="generic",
        memory_external=ExternalMemoryConfig(base_url="http://memory.test", save=MemoryHttpOperation(
            path="/remember", method="GET", request={"input": "${user}", "output": "${assistant}"})))
    backend = create_memory_backend(settings)
    await backend.save_turn("private-question", "private-answer", session_id="s", turn_id="t")
    assert memory_http.calls[-1] == ("/remember", {"input": "private-question", "output": "private-answer"})
    assert "private-question" not in caplog.text and "private-answer" not in caplog.text
    async with httpx.AsyncClient() as client:
        await client.get("http://memory.test/unrelated")
    assert "unrelated" in caplog.text


@pytest.mark.asyncio
async def test_memory_request_total_timeout_is_bounded_and_logged(tmp_path, monkeypatch, caplog):
    async def respond(request):
        await asyncio.Event().wait()

    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: client(transport=httpx.MockTransport(respond), **kwargs))
    settings = backend_settings(tmp_path)
    settings.memory_external.timeout_seconds = 0.01
    settings.memory_external.max_retries = 0
    backend = create_memory_backend(settings)
    with pytest.raises(MemoryBackendError):
        await asyncio.wait_for(backend.search_memory("请求"), timeout=1)
    assert "TimeoutError" in caplog.text and "abandoned" in caplog.text


@pytest.mark.asyncio
async def test_full_save_queue_logs_abandonment_without_blocking_next_turn(tmp_path, memory_http, caplog):
    session, _ = await managed_session(tmp_path)
    session.memory_runtime.backend.config.save_queue_limit = 1
    started, release = asyncio.Event(), asyncio.Event()
    saved = []

    async def slow_save(user, assistant, **context):
        started.set()
        await release.wait()
        saved.append(user)

    session.memory_runtime.backend.save_turn = slow_save
    try:
        await run(session, "第一轮", "one")
        await asyncio.wait_for(started.wait(), timeout=1)
        result = await asyncio.wait_for(run(session, "第二轮", "two"), timeout=1)
        assert result.final_content == "最终回答"
    finally:
        release.set()
        await session.aclose()
    assert saved == ["第一轮"]
    assert "abandoned_queue_full_or_closed" in caplog.text and "turn=two" in caplog.text


@pytest.mark.asyncio
async def test_external_memory_refresh_keeps_generated_child_prompt_private(tmp_path, memory_http, monkeypatch):
    config = session_config(tmp_path)
    config.tools.enable_sub_agent = True
    config.agent = backend_settings(tmp_path, enable_memory_extraction=False)
    backend = create_memory_backend(config.agent)
    llm = RecordingLLM("最终回答")
    memory_http.profile = "PRIVATE_PROFILE_ONE"
    session = await AgentSession.open(
        config=config,
        host=HostBindings(llm_client=llm, memory_manager=backend,
                          system_prompt="CALLER_SAFETY\n{MEMORY_CONTEXT}\nCALLER_RECOVERY"),
        options=SessionOptions(workspace_dir=tmp_path, sandbox_mode=False),
    )
    try:
        await session.memory_runtime._warm_task
        child = session.agent.tools["sub_agent"]
        for index, profile in enumerate(("PRIVATE_PROFILE_ONE", "PRIVATE_PROFILE_TWO")):
            set_memory_date(monkeypatch, date(2026, 11, 26 + index))
            memory_http.profile = profile
            await run(session, "普通问题", f"run-{index}")
            assert "PRIVATE_PROFILE_ONE" in llm.requests[-1]["messages"][0].content
            assert "PRIVATE_PROFILE_TWO" not in llm.requests[-1]["messages"][0].content
            assert profile not in session.agent.system_prompt
            assert profile not in child._parent_system_prompt
            assert "--- MEMORY START ---" not in child._parent_system_prompt
            assert "CALLER_SAFETY" in child._parent_system_prompt
            assert "CALLER_RECOVERY" in child._parent_system_prompt
    finally:
        await session.aclose()
