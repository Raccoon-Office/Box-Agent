"""The real ACP/session/tool path consumes host discovery without prompt catalogs."""

import json
from copy import deepcopy
from html import escape
from types import SimpleNamespace

import pytest

import box_agent.acp as acp_module
from box_agent.acp import BoxACPAgent
from box_agent.config import AgentConfig, Config, LLMConfig, ToolsConfig
from box_agent.schema import FunctionCall, StreamEvent, ToolCall
from box_agent.tools.mcp_tool_catalog import get_mcp_tool_catalog
from tests.acp_helpers import acp_params
from tests.test_acp import DummyConn, DoneLLM
from tests.test_connector_discovery import entry, snapshot
from tests.test_mcp_tool_search import FakeMCPTool


class CaptureLLM(DoneLLM):
    def __init__(self):
        super().__init__()
        self.requests = []

    async def generate_stream(self, messages, tools=None, **kwargs):
        self.requests.append({"messages": [message.model_dump(exclude_none=True) for message in messages],
                              "tools": [deepcopy(tool) if isinstance(tool, dict) else tool.to_openai_schema() for tool in tools or []]})
        async for event in super().generate_stream(messages, tools, **kwargs):
            yield event


def config(tmp_path, interface=2):
    return Config(llm=LLMConfig(api_key="test-key"), agent=AgentConfig(
        max_steps=8, workspace_dir=str(tmp_path), enable_memory=False, tool_interface_version=interface,
    ), tools=ToolsConfig(enable_sub_agent=False, allow_full_access=True))


async def create(host, tmp_path, name="session", *, enabled=True, catalog=None, resume=None, recommendations=False):
    meta = {"selectedConnectorIds": []}
    if enabled:
        meta["hostCapabilities"] = {"connectorDiscovery": 1}
        if recommendations:
            meta["hostCapabilities"]["connectorRecommendation"] = 1
        meta["connectorDiscovery"] = snapshot() if catalog is None else catalog
    params = acp_params(SimpleNamespace(cwd=str(tmp_path), field_meta=meta))
    if resume:
        return await host.resume_session(session_id=resume, **params)
    return await host.new_session(**params)


async def prompt(host, session_id, text="你好", *, metadata=None):
    return await host.prompt(**acp_params(SimpleNamespace(
        sessionId=session_id, prompt=[{"type": "text", "text": text}], field_meta=metadata or {},
    )))


@pytest.mark.asyncio
@pytest.mark.parametrize("interface,enabled,expected", [(2, True, True), (2, False, False), (1, True, False)])
async def test_initialize_and_session_negotiation_keep_legacy_fallback(tmp_path, interface, enabled, expected):
    llm = CaptureLLM()
    host = BoxACPAgent(DummyConn(), config(tmp_path, interface), llm, [], "system")
    try:
        initialized = await host.initialize(protocol_version=1)
        assert initialized.field_meta["connectorDiscovery"] == {"versions": [1]}
        session = await create(host, tmp_path, enabled=enabled)
        assert ("connectorDiscoveryVersions" in session.field_meta["capabilities"]) is expected
        await prompt(host, session.sessionId, metadata={"connector_discovery": snapshot()})
        messages = llm.requests[-1]["messages"]
        request = json.dumps(messages, ensure_ascii=False)
        assert ("use only connected connectors" in request) is not expected
        assert ("For videos, short videos or storyboard stories, suggest SEKO Canvas" in request) is expected
        assert ("unless the user chose otherwise" in request) is expected
        assert "<connector-status>" in messages[0]["content"]
        assert "腾讯会议" not in request
    finally:
        await host.aclose()


@pytest.mark.asyncio
async def test_discovery_model_request_has_bounded_status_and_setup_guidance(tmp_path):
    llm = CaptureLLM()
    host = BoxACPAgent(DummyConn(), config(tmp_path), llm, [], "system")
    try:
        session = await create(host, tmp_path)
        await prompt(host, session.sessionId, metadata={"connector_discovery": snapshot()})
        system = llm.requests[-1]["messages"][0]["content"]
        _, separator, tail = system.partition(
            "do not claim a server is connected until a runtime update confirms it. "
        )
        assert separator, "Expected the connector guidance after the shared tool guidance"
        guidance = tail.split("\n\n", 1)[0]
        assert 0 < len(guidance) <= 600
        assert "unavailable invalidates" in guidance
        assert "Status is not selection or access" in guidance
        assert "The setup receipt pauses the task for the user's choice" in guidance
        assert "Only users may connect, authorize or select" in guidance
    finally:
        await host.aclose()


@pytest.mark.asyncio
async def test_session_mode_restores_and_existing_v2_sessions_do_not_upgrade(tmp_path):
    host = BoxACPAgent(DummyConn(), config(tmp_path), CaptureLLM(), [], "system")
    try:
        original = await create(host, tmp_path, "new-mode")
        assert original.field_meta["capabilities"]["connectorDiscoveryVersions"] == [1]
        restored = await create(host, tmp_path, resume=original.sessionId)
        assert restored.field_meta["capabilities"]["connectorDiscoveryVersions"] == [1]
        legacy = await create(host, tmp_path, enabled=False)
        old = await create(host, tmp_path, resume=legacy.sessionId)
        assert "connectorDiscoveryVersions" not in old.field_meta["capabilities"]
        downgraded = await create(host, tmp_path, enabled=False, resume=original.sessionId)
        assert "connectorDiscoveryVersions" not in downgraded.field_meta["capabilities"]
        restored = await create(host, tmp_path, resume=original.sessionId)
        assert restored.field_meta["capabilities"]["connectorDiscoveryVersions"] == [1]
    finally:
        await host.aclose()


@pytest.mark.asyncio
async def test_final_model_request_does_not_grow_with_unsearched_catalog(tmp_path):
    llm = CaptureLLM()
    host = BoxACPAgent(DummyConn(), config(tmp_path), llm, [], "system")
    sizes = []
    try:
        for count in (10, 41, 200):
            catalog = snapshot([entry(f"private-{index}", name=f"Unsearched {index}",
                                      description="Private unused capability") for index in range(count)])
            session = await create(host, tmp_path, f"budget-{count}", catalog=catalog)
            await prompt(host, session.sessionId, metadata={"connector_discovery": catalog})
            serialized = json.dumps(llm.requests[-1], ensure_ascii=False, sort_keys=True)
            assert "Unsearched" not in serialized and "Private unused" not in serialized
            assert "catalog_revision" not in serialized and "connector_discovery" not in serialized
            sizes.append(len(serialized))
        assert len(set(sizes)) == 1, sizes
    finally:
        await host.aclose()


@pytest.mark.asyncio
async def test_acp_injects_picker_and_seko_states_and_supersedes_changed_snapshots(tmp_path, monkeypatch):
    llm = CaptureLLM()
    host = BoxACPAgent(DummyConn(), config(tmp_path), llm, [], "system")
    catalog = snapshot([
        entry("mubu", name="幕布", configured=True, status="unauthorized"),
        entry("dida", name="滴答清单", configured=True, enabled=True, status="connected", execution_ready=True),
        entry("off", name="已关闭", configured=True, status="connected"),
        entry("pending", name="正在连接", status="connecting"),
        entry("seko", name="Seko 画布", kind="mcp", skills=[]),
        entry("market", name="仅市场可见"),
    ])

    def user_content(turn_text):
        return next(message["content"] for message in reversed(llm.requests[-1]["messages"])
                    if message["role"] == "user" and turn_text in message["content"])

    def unexpected_status_probe():
        pytest.fail("Discovery status injection must read the host snapshot without probing MCP servers")

    try:
        session = await create(host, tmp_path, catalog=catalog)
        monkeypatch.setattr(acp_module, "_connector_server_statuses", unexpected_status_probe)
        metadata = {"connector_discovery": catalog, "selected_connector_ids": ["pending"]}
        await prompt(host, session.sessionId, "第一轮", metadata=metadata)
        content = user_content("第一轮")
        assert "<connector-status>" in content
        assert "mubu 幕布: unauthorized" in content.splitlines()
        assert "dida 滴答清单: not-selected" in content.splitlines()
        assert "off 已关闭: disabled" in content.splitlines()
        assert "pending 正在连接: connecting" in content
        assert "seko Seko 画布: disconnected" in content.splitlines()
        assert "仅市场可见" not in content
        discovery = host._sessions[session.sessionId].agent.connector_discovery
        assert not discovery.permitted("dida")
        assert not discovery.permitted("seko")

        await prompt(host, session.sessionId, "状态不变", metadata=metadata)
        assert "<connector-status>" not in user_content("状态不变")

        await prompt(host, session.sessionId, "刚打开滴答的开关", metadata={"selected_connector_ids": ["dida"]})
        content = user_content("刚打开滴答的开关")
        assert content.startswith("刚打开滴答的开关")
        assert acp_module._UNAVAILABLE_CONNECTOR_STATUS in content
        assert "supersedes all earlier" in content
        assert not discovery.permitted("dida")

        await prompt(host, session.sessionId, "选中滴答", metadata={
            "connector_discovery": catalog, "selected_connector_ids": ["dida"],
        })
        assert "dida 滴答清单: connected — 管理会议、录制和纪要。" in user_content("选中滴答").splitlines()
        assert "pending 正在连接" not in user_content("选中滴答")
        assert discovery.permitted("dida")

        await prompt(host, session.sessionId, "清空", metadata={
            "connector_discovery": snapshot([], revision=2), "selected_connector_ids": [],
        })
        cleared = user_content("清空")
        assert "<connector-status>" in cleared and "</connector-status>" in cleared
        assert "幕布" not in cleared and "滴答清单" not in cleared
        assert "seko" not in cleared

        assert not discovery.permitted("dida")
    finally:
        await host.aclose()


@pytest.mark.asyncio
async def test_v3_combines_connected_and_unavailable_services_in_one_tool_catalog(tmp_path, monkeypatch):
    llm = CaptureLLM()
    host = BoxACPAgent(DummyConn(), config(tmp_path, interface=3), llm, [], "system")
    items = [
        entry("erp", name="业务平台", kind="mcp", skills=[], description="订单和库存", configured=True,
              enabled=True, status="connected", execution_ready=True),
        entry("archive", name="归档", description="历史资料查询", configured=True, status="unauthorized"),
        entry("market", name="仅市场可见"),
    ]
    metadata = {"connector_discovery": snapshot(items), "selected_connector_ids": ["erp"]}
    monkeypatch.setattr(acp_module, "_connected_connector_ids", lambda ids: frozenset(ids))
    server = "erp-service"
    catalog = get_mcp_tool_catalog()
    try:
        session = await create(host, tmp_path, catalog=snapshot(items), recommendations=True)
        catalog.replace_server(server, [FakeMCPTool("lookup_order", server, "查订单", connector_id="erp"),
                                       FakeMCPTool("private", server, "敏感内容", connector_id="archive")])
        for i in range(2):
            await prompt(host, session.sessionId, f"查询{i}", metadata=metadata)
            messages = llm.requests[-1]["messages"]
            assert not any("<connector-status>" in str(m["content"]) for m in messages)
            directory, = [json.loads(m["content"])["tool_catalog"] for m in messages
                          if m.get("name") == "tool_descriptions" and "tool_catalog" in m["content"]]
            assert "search_connectors" in directory["local"]
            assert server not in directory.get("mcp", {})
            assert set(directory["connectors"]) == {"erp", "archive"}
            erp = directory["connectors"]["erp"]
            assert erp["status"] == "connected" and erp["name"] == "业务平台"
            assert erp["description"] == "订单和库存" and erp["tool_count"] == 1
            assert erp["tools"] == {"lookup_order": "查订单"}
            archive = directory["connectors"]["archive"]
            assert archive["status"] == "unauthorized" and archive["tool_count"] == 0
            assert archive["description"] == "历史资料查询" and "tools" not in archive
        await prompt(host, session.sessionId, "关闭", metadata={**metadata, "selected_connector_ids": []})
        changed = [json.loads(m["content"])["tool_catalog"] for m in llm.requests[-1]["messages"]
                   if m.get("name") == "tool_descriptions" and "tool_catalog" in m["content"]][-1]
        assert changed["connectors"]["erp"]["status"] == "not-selected"
        assert changed["connectors"]["erp"]["tool_count"] == 0 and "tools" not in changed["connectors"]["erp"]
    finally:
        catalog.remove_server(server)
        await host.aclose()


@pytest.mark.asyncio
async def test_named_service_reports_one_effective_state_per_turn(tmp_path, monkeypatch):
    llm = CaptureLLM()
    host = BoxACPAgent(DummyConn(), config(tmp_path), llm, [], "system")
    item = entry("panpan", name="判判", description="查询<作业>及测评" * 10, kind="mcp",
                 skills=[], configured=True, enabled=True, status="connected", execution_ready=True)
    catalog = snapshot([item])
    try:
        session = await create(host, tmp_path, catalog=catalog, recommendations=True)
        live = set()
        monkeypatch.setattr(acp_module, "_connected_connector_ids", lambda ids: frozenset(live.intersection(ids)))
        for selected, running, question, expected in [
            ([], True, "用判判查作业编号 123", "not-selected"),
            (["panpan"], False, "查班级作业", "error"),
            (["panpan"], True, "班级作业有哪些？", "connected — " + escape(item["description"][:60])),
            ([], True, "继续", "not-selected"),
        ]:
            live.clear()
            if running:
                live.add("panpan")
            await prompt(host, session.sessionId, question, metadata={
                "connector_discovery": catalog, "selected_connector_ids": selected,
            })
            messages = llm.requests[-1]["messages"]
            system = messages[0]["content"]
            assert "prefer its connector over general-purpose tools" in system
            assert "Discover search_connectors and suggest_connectors" in system
            current = next(m["content"] for m in reversed(messages) if m["role"] == "user")
            assert question in current
            assert current.endswith(f"<connector-status>\npanpan 判判: {expected}\n</connector-status>")
    finally:
        await host.aclose()


@pytest.mark.asyncio
async def test_invalid_discovery_isolated_to_its_session_and_recovers(tmp_path):
    llm = CaptureLLM()
    host = BoxACPAgent(DummyConn(), config(tmp_path), llm, [], "system")
    invalid = {"entries": []}
    ready = snapshot([entry(configured=True, enabled=True, status="connected", execution_ready=True)])
    meta = {"connector_discovery": ready, "selected_connector_ids": ["tmeet"]}
    try:
        affected = await create(host, tmp_path, "affected", catalog=invalid)
        unavailable = await prompt(host, affected.sessionId, "照常回复", metadata={"connector_discovery": invalid})
        assert unavailable.field_meta["runStatus"] == "completed"
        assert any(msg["role"] == "user" and msg["content"] == "照常回复"
                   for msg in llm.requests[-1]["messages"])
        discovery = host._sessions[affected.sessionId].agent.connector_discovery
        assert not discovery.available and not discovery.permitted("tmeet")

        other = await create(host, tmp_path, "independent", catalog=ready)
        reply = await prompt(host, other.sessionId, metadata=meta)
        assert reply.field_meta["runStatus"] == "completed"
        assert host._sessions[other.sessionId].agent.connector_discovery.permitted("tmeet")

        recovered = await prompt(host, affected.sessionId, "恢复", metadata=meta)
        assert recovered.field_meta["runStatus"] == "completed"
        assert discovery.permitted("tmeet")
        assert any("恢复" in msg["content"] and "tmeet 腾讯会议: connected" in msg["content"]
                   for msg in llm.requests[-1]["messages"] if msg["role"] == "user")

        for index, (text, metadata) in enumerate([
            ("快照缺失", {}),
            ("快照读取失败", {"connector_discovery": snapshot([], revision=2, available=False)}),
        ]):
            reply = await prompt(host, affected.sessionId, text, metadata=metadata)
            assert reply.field_meta["runStatus"] == "completed"
            current = next(msg["content"] for msg in reversed(llm.requests[-1]["messages"])
                           if msg["role"] == "user")
            if index == 0:
                assert current.startswith(text)
                assert acp_module._UNAVAILABLE_CONNECTOR_STATUS in current
                assert "supersedes all earlier" in current
            else:
                assert current == text
            assert not discovery.permitted("tmeet")
    finally:
        await host.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("unavailable_snapshot", [
    None,
    {"entries": []},
    snapshot([], revision=2, available=False),
    snapshot(revision=0),
    snapshot([entry(name="同版本不同内容")]),
], ids=["missing", "malformed", "unavailable", "stale", "conflicting"])
async def test_unavailable_discovery_invalidates_previous_status_and_recovers(tmp_path, unavailable_snapshot):
    llm = CaptureLLM()
    host = BoxACPAgent(DummyConn(), config(tmp_path), llm, [], "system")
    ready_entry = entry(configured=True, enabled=True, status="connected", execution_ready=True)
    ready = snapshot([ready_entry])
    try:
        session = await create(host, tmp_path, catalog=ready)
        await prompt(host, session.sessionId, "有效状态", metadata={
            "connector_discovery": ready, "selected_connector_ids": ["tmeet"],
        })
        before = deepcopy(llm.requests[-1]["messages"])
        discovery = host._sessions[session.sessionId].agent.connector_discovery
        bad_meta = {"connector_discovery": unavailable_snapshot}
        reply = await prompt(host, session.sessionId, "当前状态", metadata=bad_meta)
        assert reply.field_meta["runStatus"] == "completed"
        messages = llm.requests[-1]["messages"]
        assert messages[:len(before)] == before
        current = next(msg["content"] for msg in reversed(messages) if msg["role"] == "user")
        assert acp_module._UNAVAILABLE_CONNECTOR_STATUS in current
        assert "supersedes all earlier" in current
        assert not discovery.permitted("tmeet")

        await prompt(host, session.sessionId, "仍不可用", metadata=bad_meta)
        messages = llm.requests[-1]["messages"]
        assert next(msg["content"] for msg in reversed(messages) if msg["role"] == "user") == "仍不可用"
        assert sum(acp_module._UNAVAILABLE_CONNECTOR_STATUS in str(msg["content"])
                   for msg in messages if msg["role"] == "user") == 1

        await prompt(host, session.sessionId, "恢复状态", metadata={
            "connector_discovery": snapshot([ready_entry], revision=3),
        })
        current = next(msg["content"] for msg in reversed(llm.requests[-1]["messages"])
                       if msg["role"] == "user")
        assert "tmeet 腾讯会议: connected" in current
        assert "supersedes all earlier" in current
        assert discovery.permitted("tmeet")
    finally:
        await host.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("has_history", [False, True], ids=["first-turn", "previous-snapshot"])
async def test_status_render_failure_invalidates_previous_snapshot_without_blocking_reply(
    tmp_path, monkeypatch, has_history,
):
    llm = CaptureLLM()
    host = BoxACPAgent(DummyConn(), config(tmp_path), llm, [], "system")
    ready = snapshot([entry(configured=True, enabled=True, status="connected", execution_ready=True)])
    try:
        session = await create(host, tmp_path, catalog=ready)
        meta = {"connector_discovery": ready, "selected_connector_ids": ["tmeet"]}
        if has_history:
            await prompt(host, session.sessionId, metadata=meta)
        discovery = host._sessions[session.sessionId].agent.connector_discovery

        def fail_render():
            raise RuntimeError("status rendering failed")

        def unexpected_synchronous_warning(*args, **kwargs):
            pytest.fail("Optional Discovery status must not synchronously write diagnostics")

        monkeypatch.setattr(discovery, "prompt_statuses", fail_render)
        monkeypatch.setattr(acp_module.log, "warn", unexpected_synchronous_warning)
        reply = await prompt(host, session.sessionId, "继续回复", metadata=meta)
        assert reply.field_meta["runStatus"] == "completed"
        current = next(msg["content"] for msg in reversed(llm.requests[-1]["messages"])
                       if msg["role"] == "user")
        if has_history:
            assert current.startswith("继续回复")
            assert acp_module._UNAVAILABLE_CONNECTOR_STATUS in current
        else:
            assert current == "继续回复"
        assert discovery.permitted("tmeet")
    finally:
        await host.aclose()


class DiscoveryFlowLLM(CaptureLLM):
    def __init__(self, connector_id):
        super().__init__()
        self.connector_id = connector_id
        self.step = 0

    async def generate_stream(self, messages, tools=None, **kwargs):
        self.requests.append({"messages": [message.model_dump(exclude_none=True) for message in messages],
                              "tools": [deepcopy(tool) if isinstance(tool, dict) else tool.to_openai_schema() for tool in tools or []]})
        self.step += 1
        if self.step <= 4:
            if self.step == 1:
                name, arguments = "tool_search", {"query": self.connector_id}
            elif self.step in (2, 3):
                name, arguments = "tool_search", {"connector": self.connector_id}
            else:
                result = next(message for message in reversed(messages) if message.role == "tool" and message.name == "tool_search")
                activated = json.loads(result.content)["activated"]
                assert len(activated) == 1
                name, arguments = "call_tool", {"tool_ref": activated[0]["tool_ref"], "arguments_json": "{}"}
            calls = [ToolCall(
                id=f"discovery-{self.step}", type="function", function=FunctionCall(name=name, arguments=arguments),
            )]
            if self.step == 2:
                calls.append(ToolCall(
                    id="premature-work", type="function", function=FunctionCall(
                        name="write_file", arguments={"path": "premature.md", "content": "Should wait."},
                    ),
                ))
            yield StreamEvent(type="finish", finish_reason="tool_use", tool_calls=calls)
        else:
            yield StreamEvent(type="text", delta="已完成。")
            yield StreamEvent(type="finish", finish_reason="stop")


class RecommendationLLM(DoneLLM):
    async def generate_stream(self, messages, tools=None, **kwargs):
        if messages[-1].role == "user" and "找会议连接器" not in messages[-1].content:
            yield StreamEvent(type="text", delta="会话仍可回复。")
            yield StreamEvent(type="finish", finish_reason="stop")
            return
        schemas = [tool if isinstance(tool, dict) else tool.to_openai_schema() for tool in tools]
        assert not {"search_connectors", "suggest_connectors"} & {
            schema["function"]["name"] for schema in schemas
        }
        if messages[-1].role == "user":
            name, arguments = "tool_search", {"tool_names": ["search_connectors", "suggest_connectors"]}
        else:
            payload = json.loads(messages[-1].content)
            schema_result = next(message for message in reversed(messages)
                                 if message.role == "tool" and message.name == "tool_search")
            refs = {item["name"]: item["tool_ref"] for item in json.loads(schema_result.content)["activated"]}
            target = "search_connectors" if "activated" in payload else "suggest_connectors"
            target_args = {"queries": ["会议"]} if target == "search_connectors" else {
                "search_id": payload["search_id"], "connector_ids": ["tmeet", "other-meeting"],
            }
            name, arguments = "call_tool", {
                "tool_ref": refs[target], "arguments_json": json.dumps(target_args),
            }
        yield StreamEvent(type="finish", finish_reason="tool_use", tool_calls=[ToolCall(
            id=name, type="function", function=FunctionCall(name=name, arguments=arguments),
        )])

@pytest.mark.asyncio
async def test_connector_recommendation_ends_only_the_request_and_accepts_a_fresh_prompt(tmp_path):
    llm, conn = RecommendationLLM(), DummyConn()
    host = BoxACPAgent(conn, config(tmp_path), llm, [], "system")
    catalog = snapshot([
        entry(configured=True, enabled=True, status="unauthorized"),
        entry("other-meeting", name="其他会议"),
    ])
    try:
        first = await create(host, tmp_path, catalog=catalog, recommendations=True)
        pending = await prompt(host, first.sessionId, "找会议连接器", metadata={"connector_discovery": catalog})
        assert pending.field_meta["runStatus"] == "waiting_for_user"
        receipts = [
            output
            for notification in conn.updates
            if isinstance(output := notification.model_dump(by_alias=True)["update"].get("rawOutput"), dict)
            and output.get("type") == "connector_action_required"
        ]
        assert receipts[0]["candidates"] == [
            {"connector_id": "tmeet", "action": "reauthorize"},
            {"connector_id": "other-meeting", "action": "connect"},
        ]

        other = await create(host, tmp_path, "other", recommendations=True)
        reply = await prompt(host, other.sessionId, "独立会话", metadata={"connector_discovery": catalog})
        assert reply.field_meta["runStatus"] == "completed"
        resumed = await prompt(host, first.sessionId, "已跳过，请继续", metadata={
            "connector_discovery": catalog,
            "connector_continuation": {
                "request_id": "choice",
                "skip_connector_ids": ["tmeet", "other-meeting"],
            },
        })
        assert resumed.field_meta["runStatus"] == "completed"
        discovery = host._sessions[first.sessionId].agent.connector_discovery
        assert not discovery.search(["会议"])
    finally:
        await host.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("connector_id,action,task_text", [
    ("tmeet", "connect", "整理腾讯会议纪要"),
    ("seko", "select", "制作一个介绍小浣熊的视频 seko"),
    ("seko", "connect", "制作一个介绍小浣熊的视频"),
])
async def test_real_acp_waits_at_receipt_and_uses_fresh_selection_on_resume(
    tmp_path, monkeypatch, connector_id, action, task_text,
):
    catalog = get_mcp_tool_catalog()
    catalog.clear()
    server = f"{connector_id}-server"
    tool = FakeMCPTool(f"mcp__{connector_id}__deliver", server, "执行用户指定的任务", connector_id=connector_id)
    catalog.replace_server(server, [tool])
    live = {connector_id} if action == "select" else set()
    monkeypatch.setattr(acp_module, "get_mcp_connector_server_names", lambda: {connector_id: frozenset({server})})
    monkeypatch.setattr(acp_module, "get_mcp_status", lambda: [{
        "owner": "connector", "connectorId": connector_id,
        "name": server, "state": "connected" if live else "disconnected",
    }])
    from box_agent.tools.skill_loader import SkillLoader
    from box_agent.tools.skill_tool import GetSkillTool

    llm, conn = DiscoveryFlowLLM(connector_id), DummyConn()
    loader = SkillLoader(sources=[])
    host = BoxACPAgent(conn, config(tmp_path), llm, [GetSkillTool(loader)], "system", skill_loader=loader)
    initial_entry = entry(connector_id, kind="mcp", skills=[])
    if action == "select":
        initial_entry.update(configured=True, enabled=True, status="connected", execution_ready=True)
    initial = snapshot([initial_entry])
    try:
        session = await create(host, tmp_path, catalog=initial)
        first = await prompt(host, session.sessionId, task_text, metadata={
            "connector_discovery": initial, "selected_connector_ids": [],
        })
        assert first.field_meta["runStatus"] == "waiting_for_user"
        assert llm.step == 2 and tool.calls == 0
        assert not (tmp_path / "premature.md").exists()
        updates = [notification.model_dump(by_alias=True, exclude_none=True) for notification in conn.updates]
        receipts = [
            output
            for event in updates
            if isinstance(output := event.get("update", {}).get("rawOutput"), dict)
            and output.get("type") == "connector_action_required"
        ]
        assert len(receipts) == 1
        assert receipts[0]["connector_id"] == connector_id
        assert receipts[0]["action"] == action and receipts[0]["wait_for_user"] is True
        live.add(connector_id)
        ready = snapshot([entry(connector_id, kind="mcp", skills=[], configured=True, enabled=True,
                                status="connected", execution_ready=True),
                          entry("other-meeting", name="其他会议")], revision=2)
        final = await prompt(host, session.sessionId, "连接器已就绪，请继续未完成工作", metadata={
            "connector_discovery": ready, "selected_connector_ids": [connector_id],
            **({"connector_continuation": {"request_id": "partial", "skip_connector_ids": ["other-meeting"]}}
               if connector_id == "tmeet" else {}),
        })
        agent = host._sessions[session.sessionId].agent
        assert agent.tools.get("get_skill").allow_component_setup
        if connector_id == "tmeet":
            assert not any(row["id"] == "other-meeting" for row in agent.connector_discovery.search(["会议"]))
        assert final.field_meta["runStatus"] == "completed"
        assert tool.calls == 1 and llm.step == 5
        completed = [notification.model_dump(by_alias=True)["update"] for notification in conn.updates]
        assert any(update.get("status") == "completed" and update.get("_meta", {}).get("server_name") == server
                   for update in completed)
        final_request = llm.requests[-1]
        user_text = [message["content"] for message in final_request["messages"] if message["role"] == "user"]
        assert sum(task_text in str(content) for content in user_text) == 1
        assert any(f"{connector_id} {initial_entry['name']}: connected" in str(content)
                   for content in user_text)
        assert host._sessions[session.sessionId].agent.connector_discovery.permitted(connector_id)
    finally:
        await host.aclose()
        catalog.clear()


@pytest.mark.asyncio
@pytest.mark.parametrize("fallback", ["knowledge", "ready_tool", "required_source"])
async def test_acp_decline_continues_original_task_with_ready_capabilities(tmp_path, monkeypatch, fallback):
    task, answer = {
        "knowledge": ("什么是一审和二审？", "一审是初次审理，二审通常是上诉后的审理。"),
        "ready_tool": ("查公开资料解释一审和二审。", "根据查到的公开资料，一审和二审是不同审级。"),
        "required_source": ("只用指定法律库核验条文，并说明一审和二审的区别。",
                            "可以解释两个审级的区别。指定法律库中的条文仍待核验。"),
    }[fallback]

    class DeclineLLM(DoneLLM):
        def __init__(self):
            super().__init__()
            self.requests = []
            searches = ["law", "law"]
            if fallback == "ready_tool":
                searches.append("public-law")
            self.searches = iter(searches)
            self.called = False

        async def generate_stream(self, messages, tools=None, **kwargs):
            self.requests.append([message.model_dump(exclude_none=True) for message in messages])
            connector_id = next(self.searches, None)
            if connector_id:
                name, arguments = "tool_search", {"connector": connector_id}
            elif fallback == "ready_tool" and not self.called:
                search = next(message for message in reversed(messages) if message.name == "tool_search")
                activated, = json.loads(search.content)["activated"]
                assert activated["connector_id"] == "public-law"
                name, arguments = "call_tool", {"tool_ref": activated["tool_ref"], "arguments_json": "{}"}
                self.called = True
            else:
                yield StreamEvent(type="text", delta=answer)
                yield StreamEvent(type="finish", finish_reason="stop")
                return
            yield StreamEvent(type="finish", finish_reason="tool_use", tool_calls=[ToolCall(
                id=f"lookup-{len(self.requests)}", type="function",
                function=FunctionCall(name=name, arguments=arguments),
            )])

    catalog = get_mcp_tool_catalog()
    catalog.clear()
    skipped = FakeMCPTool("mcp__law__query", "law", "检索指定法律库", connector_id="law")
    public = FakeMCPTool("mcp__public_law__query", "public-law", "检索公开法律资料", connector_id="public-law")
    for connector_id, tool in (("law", skipped), ("public-law", public)):
        catalog.replace_server(connector_id, [tool])
    monkeypatch.setattr(acp_module, "get_mcp_connector_server_names", lambda: {
        connector_id: frozenset({connector_id}) for connector_id in ("law", "public-law")
    })
    monkeypatch.setattr(acp_module, "get_mcp_status", lambda: [
        {"owner": "connector", "connectorId": connector_id, "name": connector_id, "state": "connected"}
        for connector_id in ("law", "public-law")
    ])
    entries = [entry(connector_id, kind="mcp", skills=[], configured=True, enabled=True,
                     status="connected", execution_ready=True) for connector_id in ("law", "public-law")]
    initial = snapshot([*entries, entry("other-law")])
    llm, conn = DeclineLLM(), DummyConn()
    host = BoxACPAgent(conn, config(tmp_path), llm, [], "system")
    try:
        session = await create(host, tmp_path, catalog=initial)
        first = await prompt(host, session.sessionId, task, metadata={"connector_discovery": initial})
        assert first.field_meta["runStatus"] == "waiting_for_user"
        final = await prompt(host, session.sessionId, "暂不用法律库，请继续原任务。", metadata={
            "connector_discovery": initial,
            "selected_connector_ids": ["law", "public-law"] if fallback == "ready_tool" else [],
            "connector_continuation": {"request_id": "original-task-choice", "skip_connector_id": "law"},
        })
        assert final.field_meta["runStatus"] == "completed"
        assert skipped.calls == 0
        assert public.calls == (1 if fallback == "ready_tool" else 0)
        assert sum(task in str(message["content"]) for message in llm.requests[-1]
                   if message["role"] == "user") == 1
        updates = [notification.model_dump(by_alias=True, exclude_none=True)["update"] for notification in conn.updates]
        receipts = [update["rawOutput"] for update in updates if isinstance(update.get("rawOutput"), dict)
                    and update["rawOutput"].get("type") == "connector_action_required"]
        assert [receipt["connector_id"] for receipt in receipts] == ["law"]
        assert any(isinstance(content := update.get("content"), dict) and content.get("text") == answer
                   for update in updates)
        discovery = host._sessions[session.sessionId].agent.connector_discovery
        assert not discovery.permitted("law")
        await prompt(host, session.sessionId, "这次使用法律库。", metadata={
            "connector_discovery": initial, "selected_connector_ids": ["law"],
        })
        assert discovery.permitted("law")
    finally:
        await host.aclose()
        catalog.clear()


@pytest.mark.asyncio
async def test_acp_declining_one_connector_still_waits_for_the_next_connector(tmp_path):
    class SequentialConnectorLLM(DoneLLM):
        def __init__(self):
            super().__init__()
            self.searches = iter(["jinshuju", "jinshuju", "klingai-cn", "jinshuju"])

        async def generate_stream(self, messages, tools=None, **kwargs):
            connector_id = next(self.searches, None)
            if connector_id is None:
                async for event in super().generate_stream(messages, tools, **kwargs):
                    yield event
                return
            self.calls += 1
            yield StreamEvent(type="finish", finish_reason="tool_use", tool_calls=[ToolCall(
                id=f"connector-{self.calls}", type="function",
                function=FunctionCall(name="tool_search", arguments={"connector": connector_id}),
            )])

    llm, conn = SequentialConnectorLLM(), DummyConn()
    host = BoxACPAgent(conn, config(tmp_path), llm, [], "system")
    initial = snapshot([entry("jinshuju", name="金数据", kind="mcp", skills=[]),
                        entry("klingai-cn", name="可灵 AI", kind="mcp", skills=[])])

    def receipts():
        outputs = [notification.model_dump(by_alias=True, exclude_none=True)["update"].get("rawOutput")
                   for notification in conn.updates]
        return [output["connector_id"] for output in outputs if isinstance(output, dict)
                and output.get("type") == "connector_action_required"]

    try:
        session = await create(host, tmp_path, catalog=initial)
        first = await prompt(host, session.sessionId, "依次查询金数据和可灵连接器。", metadata={
            "connector_discovery": initial,
        })
        assert first.field_meta["runStatus"] == "waiting_for_user"
        assert receipts() == ["jinshuju"]
        resumed = await prompt(host, session.sessionId, "暂不连接金数据，继续原任务。", metadata={
            "connector_discovery": initial,
            "connector_continuation": {"request_id": "skip-jinshuju", "skip_connector_id": "jinshuju"},
        })
        assert resumed.field_meta["runStatus"] == "waiting_for_user"
        assert receipts() == ["jinshuju", "klingai-cn"]
        assert llm.calls == 3
        discovery = host._sessions[session.sessionId].agent.connector_discovery
        assert not discovery.permitted("jinshuju") and not discovery.permitted("klingai-cn")

        ordinary = await prompt(host, session.sessionId, "这次连接金数据。", metadata={
            "connector_discovery": initial,
        })
        assert ordinary.field_meta["runStatus"] == "waiting_for_user"
        assert receipts() == ["jinshuju", "klingai-cn", "jinshuju"]
    finally:
        await host.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("recommendations,collision", [
    (False, None), (False, "tmeet-skill"),
    (True, None), (True, "tmeet-skill"), (True, "connector:tmeet:tmeet-skill"),
])
async def test_acp_ready_cli_method_is_loadable_without_semantic_match_and_revoked_on_next_turn(
    tmp_path, recommendations, collision,
):
    from box_agent.tools.skill_loader import SKILL_SLOT_SENTINEL, SkillLoader
    from box_agent.tools.skill_tool import GetSkillTool

    folder = tmp_path / "skills" / "connector-tmeet" / "method"
    folder.mkdir(parents=True)
    folder.joinpath("SKILL.md").write_text(
        "---\nname: tmeet-skill\ndescription: unique rare method\n---\nVerified CLI method body.\n",
        encoding="utf-8",
    )
    sources = [(folder.parent.parent, "connector")]
    method = "tmeet-skill"
    if collision:
        personal = tmp_path / "personal" / method
        personal.mkdir(parents=True)
        personal.joinpath("SKILL.md").write_text(
            f"---\nname: {collision}\ndescription: Personal notes\n---\nPrivate notes.\n", encoding="utf-8",
        )
        sources.insert(0, (personal.parent, "user"))
        if collision == method:
            method = "connector:tmeet:tmeet-skill"
    loader = SkillLoader(sources=sources)
    loader.discover_skills()
    ready = snapshot([entry(configured=True, enabled=True, status="connected", execution_ready=True)])
    host = BoxACPAgent(DummyConn(), config(tmp_path), CaptureLLM(), [GetSkillTool(loader)],
                       f"system\n{SKILL_SLOT_SENTINEL}", skill_loader=loader)
    try:
        session = await create(host, tmp_path, catalog=ready, recommendations=recommendations)
        state = host._sessions[session.sessionId]
        assert not state.connector_skill_grants
        assert not (await state.agent.tools["get_skill"].execute(skill_name=method)).success
        await prompt(host, session.sessionId, "继续", metadata={
            "connector_discovery": ready, "selected_connector_ids": ["tmeet"],
        })
        state.connector_skill_grants.clear()  # A discovered method need not match the selector's query.
        if recommendations:
            found = await state.agent.tools["search_connectors"].execute(["tmeet"])
            candidate, = json.loads(found.content)["connector_candidates"]
            method, = candidate["skills"]
            assert method.startswith("connector:tmeet:tmeet-skill") and method != collision
        result = await state.agent.tools["get_skill"].execute(skill_name=method)
        assert result.success and "Verified CLI method body" in result.content
        await prompt(host, session.sessionId, "继续", metadata={
            "connector_discovery": ready, "selected_connector_ids": [],
        })
        assert not (await state.agent.tools["get_skill"].execute(skill_name=method)).success
    finally:
        await host.aclose()
