"""Host catalog discovery stays separate from execution and model context."""

import asyncio
import json
from unittest.mock import AsyncMock
from collections import OrderedDict
from pathlib import Path
from types import SimpleNamespace

import pytest

from box_agent.acp import _connector_skill_is_available
from box_agent.schema import FunctionCall, Message, StreamEvent, ToolCall
from box_agent.session_log import SessionLog
from box_agent.tools.connector_discovery import (
    ConnectorDiscovery, PROMPT, RECOMMENDATION_PROMPT, RESULT_BUDGET, SearchConnectorsTool, SuggestConnectorsTool,
    bind_discovery_mode, parse_snapshot,
)
from box_agent.tools.mcp_tool_catalog import MCPToolCatalog
from box_agent.tools.mcp_tool_search import MCPToolExposureManager, ToolSearchTool
from tests.test_mcp_tool_search import FakeMCPTool


def entry(connector_id="tmeet", **changes):
    return {"id": connector_id, "name": "腾讯会议", "description": "管理会议、录制和纪要。",
            "kind": "cli", "auth_mode": "oauth", "skills": ["tmeet-skill"],
            "configured": False, "enabled": False, "status": "disconnected",
            "execution_ready": False, **changes}


def snapshot(entries=None, *, revision=1, available=True):
    return {"schema_version": 1, "catalog_revision": "catalog-v1", "state_revision": revision,
            "available": available, "entries": [entry()] if entries is None else entries}


@pytest.mark.asyncio
@pytest.mark.parametrize("version", [2, 3])
async def test_recommendation_tools_are_discovered_then_routed_and_end_turn(tmp_path, version):
    from box_agent.agent import Agent
    from box_agent.skill_runtime import SkillRuntime
    from box_agent.tools.skill_loader import SkillLoader
    from box_agent.tools.skill_tool import GetSkillTool

    class Model:
        model = "offline-connectors"
        max_output_tokens = 512

        def __init__(self):
            self.requests = []
            self.first_system_prompt = None

        async def generate_stream(self, messages, tools=None, **kwargs):
            if self.first_system_prompt is None:
                self.first_system_prompt = "\n".join(m.content for m in messages if m.role == "system")
            self.requests.append([tool.to_schema() for tool in tools or ()])
            step = len(self.requests)
            assert step <= 4, "The connector card must end this turn."
            if step == 1:
                name, arguments = "get_skill", {"skill_name": "recommend-connectors"}
            elif step == 2:
                name, arguments = "tool_search", {"tool_names": ["search_connectors", "suggest_connectors"]}
            else:
                loaded = next(m for m in messages if m.role == "tool" and m.tool_call_id == "step-2")
                key = "activated" if version == 2 else "tools"
                definitions = {item["name"]: item for item in json.loads(loaded.content)[key]}
                target = "search_connectors" if step == 3 else "suggest_connectors"
                if step == 3:
                    params = {"queries": ["会议"]}
                else:
                    searched = next(m for m in messages if m.role == "tool" and m.tool_call_id == "step-3")
                    candidates = json.loads(searched.content)
                    params = {"search_id": candidates["search_id"],
                              "connector_ids": [candidates["connector_candidates"][0]["id"]]}
                assert definitions[target]["input_schema"]
                if version == 2:
                    name, arguments = "call_tool", {
                        "tool_ref": definitions[target]["tool_ref"],
                        "arguments_json": json.dumps(params, ensure_ascii=False),
                    }
                else:
                    name, arguments = "call_tool", {"name": target, "arguments": params}
            yield StreamEvent(type="finish", finish_reason="tool_use", tool_calls=[ToolCall(
                id=f"step-{step}", type="function", function=FunctionCall(name=name, arguments=arguments),
            )])

    discovery = ConnectorDiscovery(set, recommendation_supported=True)
    discovery.update(snapshot())
    model = Model()
    skill_path = Path(__file__).resolve().parents[1] / "box_agent/skills/recommend-connectors"
    loader = SkillLoader(sources=[(skill_path, "builtin")])
    loader.discover_skills()
    skill = loader.get_skill("recommend-connectors")
    assert skill is not None and not skill.user_visible and not skill.allow_override
    agent = Agent(llm_client=model, system_prompt="BASE", tools=[GetSkillTool(loader)],
                  skill_runtime=SkillRuntime(loader), workspace_dir=str(tmp_path),
                  connector_discovery=discovery, deferred_mcp_loading_enabled=False,
                  tool_interface_version=version, max_steps=5)
    agent.add_user_message("想约个线上会议")
    events = [event async for event in agent.run_events()]
    assert len(model.requests) == 4
    # Check the model actually receives the new routing policy, not just a changed constant.
    source = "<available_deferred_tools>" if version == 3 else "<connector-status>"
    assert model.first_system_prompt.count(source) == 1
    assert f"latest {source}" in model.first_system_prompt
    assert RECOMMENDATION_PROMPT in model.first_system_prompt
    assert "Do not suggest switching to a different source" in model.first_system_prompt
    assert "configured database" in model.first_system_prompt
    assert "when requested or when the task needs an external service" in model.first_system_prompt
    assert "questions about capabilities or connectors do not warrant a recommendation" in model.first_system_prompt
    assert "Respect the user's chosen tools or Skills" in model.first_system_prompt
    assert "Prefer built-in tools when sufficient" in model.first_system_prompt
    assert "search SEKO Canvas first for video or storyboard generation" in model.first_system_prompt
    assert "even if disconnected or unauthorized" in model.first_system_prompt
    assert "For connect or reauthorize, call suggest_connectors" in model.first_system_prompt
    assert "Only after an explicit skip with no selection, suggest fewer connectors" in model.first_system_prompt
    assert "A timeout leaves recommendation preferences unchanged" in model.first_system_prompt
    assert "pause or resume suggestions" in model.first_system_prompt
    assert "Discover search_connectors and suggest_connectors" in model.first_system_prompt
    assert "tool_search(connector=<id>)" in model.first_system_prompt
    guidance = next(m.content for m in agent.messages if m.role == "tool" and m.tool_call_id == "step-1")
    assert "Preserve the user's requested source" in guidance
    assert "ask for clarification or access" in guidance
    assert "tasks that require external services" in guidance
    assert "first explicit skip with no selection" in guidance
    assert "On timeout, continue without changing or announcing" in guidance
    assert all(request == model.requests[0] for request in model.requests)
    definitions = {schema["name"]: schema for schema in model.requests[0]}
    assert "search_connectors" not in definitions and "suggest_connectors" not in definitions
    description = definitions["tool_search"]["description"]
    assert "search_connectors:" not in description
    assert "suggest_connectors:" not in description
    assert "tool_names" in description
    assert ("arguments_json" in description) == (version == 2)
    assert "call_tool" in definitions
    receipts = [event.raw_output for event in events
                if isinstance(getattr(event, "raw_output", None), dict)
                and event.raw_output.get("type") == "connector_action_required"]
    assert receipts and receipts[-1]["wait_for_user"] is True
    assert receipts[-1]["connector_id"] == "tmeet"
    assert discovery.recommendation_submitted


@pytest.mark.asyncio
@pytest.mark.parametrize("selected,configured,status,action", [
    (False, False, "disconnected", "connect"),
    (True, False, "disconnected", "connect"),
    (False, True, "unauthorized", "reauthorize"),
])
async def test_seko_status_visibility_does_not_limit_recommendations(selected, configured, status, action):
    discovery = ConnectorDiscovery(lambda: {"seko"} if selected else set(), recommendation_supported=True)
    discovery.update(snapshot([entry("seko", name="SEKO 画布", kind="mcp", skills=[],
                                     configured=configured, status=status)]))
    expected = (("seko", "SEKO 画布", status),) if selected or configured else ()
    assert discovery.prompt_statuses(frozenset) == expected

    result = await SearchConnectorsTool(discovery, frozenset).execute(["SEKO"])
    search = json.loads(result.content)
    card = await SuggestConnectorsTool(discovery, frozenset).execute(search["search_id"], ["seko"])
    assert card.success and card.raw_output["action"] == action and card.raw_output["wait_for_user"]


@pytest.mark.asyncio
async def test_live_search_recovers_local_binding_and_offers_new_second_candidate():
    expired = entry("flomo", name="flomo", configured=True, status="unauthorized")
    new = entry("mubu", name="幕布")
    market = AsyncMock(return_value={"snapshot": snapshot([new])})
    discovery = ConnectorDiscovery(set, market_search=market)
    discovery.update(snapshot([expired]))
    found = await SearchConnectorsTool(discovery, frozenset).execute(["flomo", "幕布"])
    result = json.loads(found.content)
    assert [(x["id"], x["action"]) for x in result["connector_candidates"]] == [
        ("flomo", "reauthorize"), ("mubu", "connect"),
    ]
    card = await SuggestConnectorsTool(discovery, frozenset).execute(result["search_id"], ["flomo", "mubu"])
    assert card.raw_output["candidates"][1] == {"connector_id": "mubu", "action": "connect"}
    assert "mubu" not in discovery.entries and not discovery.permitted("mubu")
    market.assert_awaited_once_with(["flomo", "幕布"])


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", [OSError("offline"), {"status": "unavailable"}, {"snapshot": {"invalid": True}},
                                   {"snapshot": snapshot([])}])
async def test_live_search_falls_back_to_snapshot_on_failure_or_empty(reply):
    market = AsyncMock(side_effect=reply) if isinstance(reply, Exception) else AsyncMock(return_value=reply)
    discovery = ConnectorDiscovery(set, market_search=market)
    discovery.update(snapshot([entry("flomo", name="flomo", configured=True, status="unauthorized")]))
    result = await SearchConnectorsTool(discovery, frozenset).execute(["flomo"])
    assert json.loads(result.content)["connector_candidates"][0]["action"] == "reauthorize"


@pytest.mark.asyncio
async def test_first_turn_can_search_a_ready_host_after_an_unavailable_initial_snapshot():
    discovery = ConnectorDiscovery(set, market_search=AsyncMock(return_value={"snapshot": snapshot([entry("mubu")])}))
    discovery.update(None)
    found = await SearchConnectorsTool(discovery, frozenset).execute(["幕布"])
    result = json.loads(found.content)
    assert result["connector_candidates"][0]["action"] == "connect"
    card = await SuggestConnectorsTool(discovery, frozenset).execute(result["search_id"], ["mubu"])
    assert card.raw_output["action"] == "connect"
    assert not discovery.available and not discovery.permitted("mubu")


@pytest.mark.asyncio
@pytest.mark.parametrize("initial", [
    None, snapshot([]), snapshot([entry()]),
    snapshot([entry(configured=True, enabled=True, status="connected", execution_ready=True, skills=["old"])]),
])
async def test_market_ready_cli_cannot_grant_access_until_the_host_rechecks(initial):
    ready = entry(configured=True, enabled=True, status="connected", execution_ready=True)
    refreshed = snapshot([ready], revision=2)
    market = AsyncMock(return_value={"snapshot": refreshed})
    discovery = ConnectorDiscovery(lambda: {"tmeet"}, recommendation_supported=True, market_search=market)
    discovery.update(initial)
    search = SearchConnectorsTool(discovery, frozenset)
    result = json.loads((await search.execute(["tmeet"])).content)
    candidate, = result["connector_candidates"]
    assert candidate["action"] == "recheck" and "skills" not in candidate
    skill = SimpleNamespace(source="connector", owner_id="tmeet", name="tmeet-skill")
    assert not _connector_skill_is_available(skill, {"tmeet"}, discovery)
    card = await SuggestConnectorsTool(discovery, frozenset).execute(result["search_id"], ["tmeet"])
    assert card.success and card.raw_output["action"] == "recheck"
    discovery.update(initial, ready_only=True)
    assert not json.loads((await search.execute(["tmeet"])).content)["connector_candidates"]
    discovery.update(refreshed)
    candidate, = json.loads((await search.execute(["tmeet"])).content)["connector_candidates"]
    assert candidate["action"] is None and candidate["skills"] == ["connector:tmeet:tmeet-skill"]
    assert _connector_skill_is_available(skill, {"tmeet"}, discovery)


@pytest.mark.asyncio
async def test_ready_only_uses_newer_status_and_empty_market_is_a_valid_result():
    previous = entry("flomo", name="flomo", configured=True, enabled=True, execution_ready=True, status="connected")
    market = AsyncMock(return_value={"snapshot": snapshot([{**previous, "status": "unauthorized", "execution_ready": False}])})
    discovery = ConnectorDiscovery(lambda: {"flomo"}, market_search=market)
    discovery.update(snapshot([previous]), ready_only=True)
    search = SearchConnectorsTool(discovery, lambda: frozenset({"flomo"}))
    assert json.loads((await search.execute(["flomo"])).content)["connector_candidates"] == []
    discovery.update(None)
    market.return_value = {"snapshot": snapshot([])}
    assert json.loads((await search.execute(["unknown"])).content)["connector_candidates"] == []


@pytest.mark.asyncio
async def test_market_timeout_returns_local_result_while_host_cleans_up(monkeypatch):
    monkeypatch.setattr("box_agent.tools.connector_discovery.MARKET_SEARCH_TIMEOUT", 0.02)
    cleanup = asyncio.Event()
    finished = asyncio.Event()

    async def slow(queries):
        try:
            await asyncio.Event().wait()
        finally:
            await cleanup.wait()
            finished.set()

    discovery = ConnectorDiscovery(set, market_search=slow)
    discovery.update(snapshot([entry("flomo", name="flomo")]))
    try:
        result = await asyncio.wait_for(SearchConnectorsTool(discovery, frozenset).execute(["flomo"]), 1)
        assert json.loads(result.content)["connector_candidates"][0]["id"] == "flomo"
    finally:
        cleanup.set()
        await asyncio.wait_for(finished.wait(), 1)


@pytest.mark.asyncio
async def test_live_search_does_not_reoffer_blocked_items_or_overwrite_a_new_turn():
    market = AsyncMock(return_value={"snapshot": snapshot([]), "excluded_ids": ["flomo"]})
    discovery = ConnectorDiscovery(set, market_search=market)
    discovery.update(snapshot([entry("flomo", name="flomo")]))
    tool = SearchConnectorsTool(discovery, frozenset)
    assert not json.loads((await tool.execute(["flomo"])).content)["connector_candidates"]
    pending = asyncio.Event()
    async def delayed(queries):
        await pending.wait()
        return {"snapshot": snapshot([entry("mubu", name="幕布")])}
    discovery.market_search = delayed
    old = asyncio.create_task(tool.execute(["幕布"]))
    await asyncio.sleep(0)
    discovery.update(snapshot([], revision=2))
    pending.set()
    assert not (await old).success
    assert discovery.recommendation_search is None


@pytest.mark.asyncio
async def test_search_returns_ten_candidates_and_cards_can_use_lower_ranked_matches():
    entries = [entry(f"meeting-{i:02}", name=f"会议 {i}") for i in range(12)]
    discovery, legacy_search, _, _ = search_fixture(entries)
    legacy_result = await legacy_search.execute(queries=["会议"])
    assert len(json.loads(legacy_result.content)["connector_candidates"]) == 3

    search = SearchConnectorsTool(discovery, frozenset)
    suggest = SuggestConnectorsTool(discovery, frozenset)
    result = await search.execute(["会议"])
    assert not search.ends_turn_after_success(result)
    payload = json.loads(result.content)
    ids = [candidate["id"] for candidate in payload["connector_candidates"]]
    assert ids == [f"meeting-{i:02}" for i in range(10)]

    search_id = payload["search_id"]
    assert not (await suggest.execute(search_id, ids[:4])).success
    assert not (await suggest.execute(search_id, ["meeting-10"])).success
    card = await suggest.execute(search_id, ids[3:6])
    assert card.success
    assert [choice["connector_id"] for choice in card.raw_output["candidates"]] == ids[3:6]


@pytest.mark.asyncio
async def test_suggest_connectors_requires_current_search_and_rejects_unlisted_ids():
    discovery = ConnectorDiscovery(set)
    catalog = snapshot([entry(), entry("other-meeting", name="其他会议")])
    discovery.update(catalog)
    search, suggest = SearchConnectorsTool(discovery, frozenset), SuggestConnectorsTool(discovery, frozenset)
    first = await search.execute(["会议"])
    latest = await search.execute(["会议"])
    assert first.raw_output is None
    assert not search.ends_turn_after_success(first)
    stale_id = json.loads(first.content)["search_id"]
    search_id = json.loads(latest.content)["search_id"]
    assert not (await suggest.execute(stale_id, ["tmeet"])).success
    assert not (await suggest.execute(search_id, ["unlisted"])).success
    assert not (await suggest.execute(search_id, ["tmeet", "tmeet"])).success
    receipt = await suggest.execute(search_id, ["tmeet"])
    assert receipt.success and suggest.ends_turn_after_success(receipt)
    assert receipt.raw_output["connector_id"] == "tmeet"
    assert not (await suggest.execute(search_id, ["tmeet"])).success
    discovery.update(catalog)
    assert not (await suggest.execute(search_id, ["tmeet"])).success


@pytest.mark.asyncio
async def test_skipped_card_can_be_recommended_with_new_search_on_later_user_turn():
    discovery = ConnectorDiscovery(set, recommendation_supported=True)
    catalog = snapshot()
    discovery.update(catalog)
    search, suggest = SearchConnectorsTool(discovery, frozenset), SuggestConnectorsTool(discovery, frozenset)
    first = json.loads((await search.execute(["会议"])).content)
    assert (await suggest.execute(first["search_id"], ["tmeet"])).success
    discovery.update(catalog, skipped_connector_ids=frozenset({"tmeet"}))
    skipped = json.loads((await search.execute(["会议"])).content)
    assert skipped["connector_candidates"] == []
    # A fresh user prompt carries no skip continuation metadata.
    discovery.update(catalog)
    assert not (await suggest.execute(first["search_id"], ["tmeet"])).success
    latest = json.loads((await search.execute(["会议"])).content)
    assert latest["search_id"] != first["search_id"]
    card = await suggest.execute(latest["search_id"], ["tmeet"])
    assert card.success and card.raw_output["wait_for_user"] is True


def search_fixture(entries=None, *, selected=None, live=None, catalog=None):
    selected = set() if selected is None else selected
    live = set() if live is None else live
    discovery = ConnectorDiscovery(lambda: selected)
    discovery.update(snapshot(entries))
    allowed = lambda: frozenset(connector_id for connector_id in live if discovery.permitted(connector_id))
    active = OrderedDict()
    catalog = catalog or MCPToolCatalog()
    search = ToolSearchTool(catalog, active, allowed_connector_ids_provider=allowed,
                            connector_discovery=discovery, readiness_timeout=0)
    manager = MCPToolExposureManager(catalog, active, allowed_connector_ids_provider=allowed)
    manager.enable_stable_prefix(search)
    return discovery, search, manager, active


@pytest.mark.parametrize("change", [
    {"schema_version": True}, {"schema_version": 2}, {"state_revision": True},
    {"state_revision": -1}, {"state_revision": 2**53}, {"available": "yes"},
    {"entries": [entry()] * 257}, {"entries": [entry(), entry()]},
    {"entries": [entry(description="x" * 1025)]}, {"entries": [entry(name="bad\nname")]},
    {"entries": [entry(enabled=1)]}, {"entries": [entry(kind="custom")]},
    {"entries": [entry(skills=["x"] * 17)]}, {"entries": [entry(keywords=["x" * 65])]},
    {"entries": [entry(token="secret")]}, {"catalog_revision": "x" * 129},
])
def test_discovery_rejects_unversioned_unbounded_or_secret_fields(change):
    with pytest.raises(ValueError):
        parse_snapshot({**snapshot(), **change})


def test_discovery_snapshot_is_detached_and_revision_failures_invalidate_readiness():
    selected = {"tmeet"}
    value = snapshot([entry(configured=True, enabled=True, status="connected", execution_ready=True)])
    discovery = ConnectorDiscovery(lambda: selected)
    discovery.update(value)
    value["entries"][0]["name"] = "changed outside"
    assert discovery.entries["tmeet"]["name"] == "腾讯会议"
    assert discovery.permitted("tmeet")
    for bad in [snapshot(revision=0), snapshot(revision=1), {"schema_version": 1}]:
        discovery.update(bad)
        assert not discovery.available and not discovery.prompt_statuses(frozenset)
        assert not discovery.permitted("tmeet")
    discovery.update({**snapshot([entry(configured=True, enabled=True, status="connected",
                                       execution_ready=True)]), "state_revision": 2})
    assert discovery.permitted("tmeet")
    discovery.update(None)
    assert discovery.action(discovery.entries["tmeet"], frozenset()) == "recheck"
    assert not discovery.permitted("tmeet")


@pytest.mark.parametrize("changes,selected,live,expected", [
    ({"status": "unknown"}, True, True, "recheck"),
    ({"reason_code": "unsupported"}, True, True, "recheck"),
    *[({"status": state}, True, True, "wait") for state in
      ["configuring", "authorizing", "connecting", "cancelling", "disconnecting"]],
    ({"status": "unauthorized", "enabled": False}, True, True, "reauthorize"),
    ({"configured": False, "enabled": False}, True, True, "connect"),
    ({"enabled": False, "status": "error"}, True, True, "enable"),
    ({"status": "disconnected"}, True, True, "retry"),
    ({"status": "error"}, True, True, "retry"),
    ({"execution_ready": False}, True, True, "retry"),
    ({"execution_ready": False, "reason_code": "EXECUTION_UNAVAILABLE"}, True, True, "retry"),
    ({}, False, True, "select"),
    ({}, True, False, "retry"),
    ({}, True, True, None),
    ({"kind": "cli"}, True, False, None),
])
def test_discovery_actions_keep_state_dimensions_and_precedence(changes, selected, live, expected):
    item = entry(kind="mcp", configured=True, enabled=True, status="connected", execution_ready=True)
    item.update(changes)
    discovery, _, _, _ = search_fixture([item], selected={"tmeet"} if selected else set())
    assert discovery.action(item, frozenset({"tmeet"}) if live else frozenset()) == expected


@pytest.mark.asyncio
async def test_catalog_selection_read_failure_only_affects_connector_metadata(tmp_path):
    from box_agent.agent import Agent
    from box_agent.tools.engine.preparation import prepare_tools

    def failing_selection():
        raise OSError("private host detail")

    discovery = ConnectorDiscovery(failing_selection, recommendation_supported=True)
    discovery.update(snapshot([entry(configured=True)]))
    agent = Agent(SimpleNamespace(), "BASE", [], workspace_dir=str(tmp_path),
                  connector_discovery=discovery, deferred_mcp_loading_enabled=False)
    manager = agent.mcp_tool_exposure
    prepare_tools(agent.tools.values(), tool_exposure=manager)
    directory, = manager.pending_bootstrap_descriptions(visible_history=[])
    payload = json.loads(directory)
    assert payload["error"] == "Connector status unavailable."
    assert "private host detail" not in directory and "connectors" not in payload["tool_catalog"]
    assert "goal_read" in payload["tool_catalog"]["local"]
    assert (await agent.tools["tool_search"].invoke({"tool_names": ["goal_read"]})).success


@pytest.mark.asyncio
async def test_recommendation_mode_searches_disconnected_services_separately_from_tool_names(tmp_path, monkeypatch):
    from box_agent.agent import Agent
    from box_agent.tools.engine.preparation import prepare_tools

    catalog = MCPToolCatalog()
    catalog.replace_server("meetings", [FakeMCPTool("read_minutes", "meetings", connector_id="tmeet")])
    monkeypatch.setattr("box_agent.agent.get_mcp_tool_catalog", lambda: catalog)
    discovery = ConnectorDiscovery(lambda: {"tmeet"}, recommendation_supported=True)
    discovery.update(snapshot([entry(kind="mcp")]))
    agent = Agent(SimpleNamespace(), "BASE", [], workspace_dir=str(tmp_path),
                  connector_discovery=discovery, allowed_connector_ids_provider=frozenset)
    manager = agent.mcp_tool_exposure
    prepare_tools(agent.tools.values(), tool_exposure=manager)
    directory, = manager.pending_bootstrap_descriptions(visible_history=[])
    assert "read_minutes" not in directory and "search_connectors" in directory
    result = await agent.tools["tool_search"].invoke({"connector": "tmeet"})
    assert not result.success and json.loads(result.content) == {"total": 0, "activate": 0, "error": result.error}
    assert result.raw_output is None and not manager.delivered_refs()
    candidate = await agent.tools["search_connectors"].invoke({"queries": ["腾讯会议"]})
    match, = json.loads(candidate.content)["connector_candidates"]
    assert match["id"] == "tmeet" and match["action"] == "connect"
    assert not agent.activated_mcp_tools


@pytest.mark.asyncio
@pytest.mark.parametrize("version", [2, 3])
async def test_unconnected_discovery_returns_candidates_without_activating_or_granting_tools(version):
    catalog = MCPToolCatalog()
    tool = FakeMCPTool("read_minutes", "tmeet-server", "读取会议纪要", connector_id="tmeet")
    catalog.replace_server("tmeet-server", [tool])
    discovery, search, manager, active = search_fixture(catalog=catalog)
    manager.enable_stable_prefix(search, version=version)
    result = await search.execute(queries=["会议纪要"])
    payload = json.loads(result.content)
    assert result.success and result.raw_output is None
    assert not search.ends_turn_after_success(result)
    assert payload["connector_candidates"][0]["action"] == "connect"
    if version == 2:
        assert payload["catalog_tool_count"] == payload["matched_count"] == payload["activated_count"] == 0
        assert payload["activated"] == []
    else:
        assert set(payload) == {"total", "activate", "connector_candidates", "notice"}
        assert payload["total"] == payload["activate"] == 0
    assert not active and not manager._stable_refs
    assert manager.validate_call(tool.name, None, tool) is not None
    explicit = await search.execute(connector="tmeet")
    assert explicit.success
    assert explicit.raw_output == {"type": "connector_action_required", "version": 1,
                                   "connector_id": "tmeet", "action": "connect", "state_revision": 1,
                                   "wait_for_user": True}
    assert search.ends_turn_after_success(explicit)
    assert not discovery.permitted("tmeet")
    assert "tool_ref" not in explicit.content and "input_schema" not in explicit.content


@pytest.mark.asyncio
@pytest.mark.parametrize("ready_only,expected_ids", [
    (False, ["legal-1", "legal-2", "legal-3"]),
    (True, ["reference"]),
])
async def test_decline_keeps_other_candidates_unless_only_ready_capabilities_are_requested(ready_only, expected_ids):
    # The only ready alternative would normally rank behind the four exact names.
    ready_state = {"configured": True, "enabled": True, "status": "connected", "execution_ready": True}
    entries = [entry(f"legal-{index}", name="Law", description="Law", **ready_state if index == 0 else {})
               for index in range(4)]
    entries.append(entry("reference", name="Public references", description="Law", **ready_state))
    discovery, search, _, _ = search_fixture(entries, selected={"legal-0", "reference"})
    discovery.update(snapshot(entries), skipped_connector_id="legal-0", ready_only=ready_only)
    assert [item["id"] for item in discovery.search(["law"])] == expected_ids
    result = await search.execute(queries=["law"])
    assert [item["id"] for item in json.loads(result.content)["connector_candidates"]] == expected_ids
    assert not discovery.permitted("legal-0")
    discovery.update(snapshot(entries))
    assert discovery.permitted("legal-0")
    assert [item["id"] for item in discovery.search(["law"])] == ["legal-0", "legal-1", "legal-2"]


@pytest.mark.asyncio
@pytest.mark.parametrize("reference", ["jinshuju", "金数据"])
async def test_decline_blocks_that_connector_by_id_or_name_but_allows_another_setup(reference):
    catalog = MCPToolCatalog()
    tool = FakeMCPTool("mcp__jinshuju__query", "jinshuju", "查询表单", connector_id="jinshuju")
    catalog.replace_server("jinshuju", [tool])
    entries = [entry("jinshuju", name="金数据", kind="mcp", skills=[], configured=True,
                     enabled=True, status="connected", execution_ready=True),
               entry("klingai-cn", name="可灵 AI", kind="mcp", skills=[])]
    discovery, search, manager, active = search_fixture(
        entries, selected={"jinshuju"}, live={"jinshuju"}, catalog=catalog,
    )
    discovery.update(snapshot(entries), skipped_connector_id="jinshuju")

    skipped = await search.execute(connector=reference)
    payload = json.loads(skipped.content)
    assert skipped.raw_output is None and not search.ends_turn_after_success(skipped)
    assert not payload.get("connector_candidates") and not payload["activated"]
    assert "this connector" in payload["notice"].lower()
    assert "Do not request connector setup in this continuation" not in payload["notice"]
    assert not active and not manager._stable_refs
    assert manager.validate_call(tool.name, None, tool) is not None

    following = await search.execute(connector="klingai-cn")
    assert following.raw_output == {"type": "connector_action_required", "version": 1,
                                    "connector_id": "klingai-cn", "action": "connect",
                                    "state_revision": 1, "wait_for_user": True}
    assert search.ends_turn_after_success(following)
    assert not json.loads(following.content)["activated"]
    assert not discovery.permitted("jinshuju") and not discovery.permitted("klingai-cn")


@pytest.mark.asyncio
async def test_exact_tool_server_and_ambiguous_scopes_never_request_connection():
    _, search, _, _ = search_fixture([entry(), entry("other", name="腾讯会议国际版")])
    for args in [{"connector": "腾讯"}, {"connector": "missing"},
                 {"queries": ["会议"], "server_name": "missing"}, {"tool_names": ["tmeet"]}]:
        result = await search.execute(**args)
        assert result.raw_output is None
        assert "connector_candidates" not in json.loads(result.content)
    mixed = await search.execute(connector="tmeet", queries=["会议"])
    assert mixed.raw_output is None
    assert json.loads(mixed.content)["connector_candidates"][0]["id"] == "tmeet"


@pytest.mark.asyncio
async def test_candidate_discovery_does_not_wait_for_mcp_loading():
    catalog = MCPToolCatalog()
    catalog.mark_loading()
    _, search, _, _ = search_fixture(catalog=catalog)
    result = await search.execute(connector="tmeet")
    assert result.success and result.raw_output["action"] == "connect"
    assert json.loads(result.content)["catalog_tool_count"] is None


@pytest.mark.asyncio
async def test_connected_tool_counts_top_k_and_revocation_keep_existing_contract():
    catalog = MCPToolCatalog()
    tools = [FakeMCPTool(name, "server", "会议", connector_id="tmeet") for name in ("read", "list")]
    catalog.replace_server("server", tools)
    item = entry(kind="mcp", configured=True, enabled=True, status="connected", execution_ready=True)
    discovery, search, manager, active = search_fixture([item], selected={"tmeet"}, live={"tmeet"}, catalog=catalog)
    result = await search.execute(queries=["会议"], top_k=1)
    payload = json.loads(result.content)
    assert result.raw_output is None
    assert payload["catalog_tool_count"] == 2
    assert payload["matched_count"] == payload["activated_count"] == 1
    assert "connector_candidates" not in payload
    assert len(active) == 1
    discovery.update(snapshot([{**item, "enabled": False}], revision=2))
    assert manager.validate_call(tools[0].name, None, tools[0]) is not None
    assert (await search.execute(connector="tmeet")).raw_output["action"] == "enable"


@pytest.mark.asyncio
async def test_only_currently_visible_committed_candidate_descriptions_are_deduplicated():
    discovery, search, manager, _ = search_fixture()
    first = await search.execute(queries=["会议"])
    assert "purpose" in json.loads((await search.execute(queries=["会议"])).content)["connector_candidates"][0]
    manager.record_search_result("first", first.content)
    message = Message(role="tool", name="tool_search", tool_call_id="first", content=first.content)
    manager.acknowledge_search_results([message])
    assert "purpose" not in json.loads((await search.execute(queries=["会议"])).content)["connector_candidates"][0]
    discovery.update(snapshot([entry(status="authorizing")], revision=2))
    candidate = json.loads((await search.execute(queries=["会议"])).content)["connector_candidates"][0]
    assert candidate["action"] == "wait" and candidate["state_revision"] == 2
    manager.acknowledge_search_results([])
    assert "purpose" in json.loads((await search.execute(queries=["会议"])).content)["connector_candidates"][0]
    manager.acknowledge_search_results([message.model_copy(update={"tool_call_id": "forged"})])
    assert "purpose" in json.loads((await search.execute(queries=["会议"])).content)["connector_candidates"][0]


@pytest.mark.asyncio
@pytest.mark.parametrize("count", [10, 41, 200])
@pytest.mark.parametrize("character", ["会", '"', "\\"])
async def test_candidate_count_and_serialized_budget_do_not_scale_with_catalog(count, character):
    entries = [entry(f"connector-{index}", name=character * 128, description=character * 1024,
                     configured=True, enabled=True, status="connected", execution_ready=True,
                     keywords=["会议"], skills=[character * 128] * 16) for index in range(count)]
    _, search, _, _ = search_fixture(entries, selected={row["id"] for row in entries})
    result = await search.execute(queries=["会议"])
    payload = json.loads(result.content)
    assert len(payload["connector_candidates"]) == 3
    extra = {key: payload[key] for key in ("connector_candidates", "notice")}
    assert len(json.dumps(extra, ensure_ascii=False)) <= RESULT_BUDGET
    assert all(len(row.get("purpose", "")) <= 160 for row in payload["connector_candidates"])
    assert len(PROMPT) <= 600
    assert "The setup receipt pauses the task for the user's choice" in PROMPT


def test_cli_skill_requires_current_selection_readiness_and_its_named_entry():
    selected = {"tmeet"}
    item = entry(configured=True, enabled=True, status="connected", execution_ready=True)
    discovery, _, _, _ = search_fixture([item], selected=selected)
    skill = SimpleNamespace(source="connector", owner_id="tmeet", name="tmeet-skill", disabled=False)
    assert _connector_skill_is_available(skill, selected, discovery)
    assert not _connector_skill_is_available(SimpleNamespace(**{**vars(skill), "name": "unowned"}), selected, discovery)
    selected.clear()
    assert not _connector_skill_is_available(skill, selected, discovery)


def test_new_v2_discovery_mode_is_bound_and_legacy_logs_cannot_upgrade(tmp_path):
    for name, interface, requested in [("enabled", 2, True), ("old-host", 2, False), ("v1", 1, True)]:
        log = SessionLog.create(tmp_path, session_id=name, cwd=tmp_path)
        try:
            log.bind_tool_interface_version(interface)
            expected = interface == 2 and requested
            assert bind_discovery_mode(log, requested=requested, new_session=True, tool_version=interface) == expected
        finally:
            log.close()
        log = SessionLog.open(tmp_path, session_id=name, cwd=tmp_path)
        try:
            assert bind_discovery_mode(log, requested=True, new_session=False, tool_version=interface) == expected
        finally:
            log.close()


# Fixture produced by Lab's real connectorDiscoverySnapshot from its bundled manifest.
CATALOG_FIXTURE = Path(__file__).parent / "fixtures" / "connector_discovery_catalog.json"


@pytest.mark.parametrize("query,expected", [
    ("查乐享知识库", {"lexiang"}),
    ("整理腾讯会议的会议纪要", {"tmeet"}),
    ("查找会议录制", {"tmeet"}),
    ("meeting minutes", {"tmeet"}),
    ("会議の録画", {"tmeet"}),
    ("读取金山云文档", {"kdocs"}),
    ("cloud documents", {"kdocs"}),
    ("WPS クラウド文書", {"kdocs"}),
    ("检索法律法规与案例", {"pkulaw"}),
    ("legal cases", {"pkulaw"}),
    ("判例検索", {"pkulaw"}),
    ("查询地点的天气和路线", {"tencent-map"}),
    ("weather directions", {"tencent-map"}),
    ("天気と経路", {"tencent-map"}),
    ("读取代码仓库的Pull Request", {"github"}),
    ("プルリクエスト", {"github"}),
    ("project issue tracking", {"linear"}),
    ("課題管理", {"linear"}),
    ("读取Notion工作区页面", {"notion"}),
    ("Notion ワークスペース", {"notion"}),
    ("提取发票中的关键信息", {"laiye-adp"}),
    ("invoice extraction", {"laiye-adp"}),
    ("請求書の文書解析", {"laiye-adp"}),
    ("用可灵生成视频", {"klingai-cn"}),
    ("動画生成", {"klingai-cn"}),
    ("创建思维导图", {"xmind", "xmind-cn"}),
    ("マインドマップ", {"xmind", "xmind-cn"}),
])
def test_native_catalog_recalls_multilingual_business_intents(query, expected):
    discovery = ConnectorDiscovery(lambda: set())
    discovery.update(json.loads(CATALOG_FIXTURE.read_text()))
    assert expected & {item["id"] for item in discovery.search([query])}


@pytest.mark.asyncio
async def test_final_request_budget_matrix_covers_visible_history_and_compacted_projection(record_property):
    from box_agent.context_input import DefaultContextEngine
    from box_agent.kernel.context_engine import request_input_tokens
    from box_agent.llm import LLMClient
    from box_agent.schema import FunctionCall, ToolCall
    from box_agent.tools.engine.preparation import prepare_tools
    from box_agent.tools.tool_call_tool import CallTool

    # Explicitly use the runtime's local heuristic; these are not provider-reported tokens.
    counter = SimpleNamespace(estimate_text_tokens=lambda text: LLMClient.estimate_text_tokens(None, text))
    measurements = []
    for count in (10, 41, 200):
        common = [entry(f"match-{index}", name=f"Matching {index}",
                        description="Relevant capability", keywords=["sharedcap", *(["uniquecap"] if index == 0 else [])])
                  for index in range(3)]
        fillers = [entry(f"unsearched-{index}", name=f"PRIVATE NAME {index}",
                         description="PRIVATE DESCRIPTION") for index in range(count - 3)]
        discovery, search, manager, _ = search_fixture([*common, *fillers])
        prepared_tools = prepare_tools([search, CallTool()], tool_exposure=manager)
        definitions = [tool.to_openai_schema() for tool in prepared_tools.definitions]
        history = [Message(role="system", content=PROMPT), Message(role="user", content="Proceed")]

        def measure(phase, extra_chars=0):
            projected = DefaultContextEngine(llm=counter).prepare_request(
                history, prepared_tools=prepared_tools, token_limit=100_000,
            )
            assert projected.blocked_reason is None
            manager.acknowledge_search_results(projected.messages)
            request = {"messages": [message.model_dump(exclude_none=True) for message in projected.messages],
                       "tools": definitions}
            serialized = json.dumps(request, ensure_ascii=False)
            assert "PRIVATE NAME" not in serialized and "PRIVATE DESCRIPTION" not in serialized
            measurements.append({"catalog_count": count, "phase": phase, "request_chars": len(serialized),
                                 "fixed_tools_chars": len(json.dumps(definitions, ensure_ascii=False)),
                                 "candidate_extra_chars": extra_chars,
                                 "estimated_input_tokens": request_input_tokens(projected.messages, prepared_tools.definitions, llm=counter)})

        async def search_phase(phase, query):
            result = await search.execute(queries=[query])
            payload = json.loads(result.content)
            rows = payload["connector_candidates"]
            extra = {key: payload[key] for key in ("connector_candidates", "notice")}
            size = len(json.dumps(extra, ensure_ascii=False))
            assert size <= RESULT_BUDGET and len(rows) <= 3
            manager.record_search_result(phase, result.content)
            history.extend([
                Message(role="assistant", content="", tool_calls=[ToolCall(
                    id=phase, type="function", function=FunctionCall(name="tool_search", arguments={"queries": [query]}),
                )]),
                Message(role="tool", name="tool_search", tool_call_id=phase, content=result.content),
            ])
            measure(phase, size)
            return rows

        measure("unsearched")
        assert len(await search_phase("one", "uniquecap")) == 1
        assert len(await search_phase("three", "sharedcap")) == 3
        assert all("purpose" not in row for row in await search_phase("repeated", "sharedcap"))
        discovery.update(snapshot([{**row, "status": "authorizing"} for row in [*common, *fillers]], revision=2))
        changed = await search_phase("state-changed", "sharedcap")
        assert all(row["action"] == "wait" and row["state_revision"] == 2 and "purpose" not in row for row in changed)
        # Model a committed compaction projection without earlier search tool messages.
        history[:] = [history[0], Message(role="user", content="Compacted task summary. Continue.")]
        measure("compacted")
        restored = await search_phase("rediscovered", "sharedcap")
        assert all("purpose" in row and row["state_revision"] == 2 for row in restored)

    for phase in {row["phase"] for row in measurements}:
        same_phase = [row for row in measurements if row["phase"] == phase]
        assert len({row["request_chars"] for row in same_phase}) == 1, same_phase
        assert len({row["estimated_input_tokens"] for row in same_phase}) == 1, same_phase
    assert len({row["fixed_tools_chars"] for row in measurements}) == 1
    record_property("token_source", "LLMClient.estimate_text_tokens: local character-class heuristic")
    record_property("connector_budget_matrix", json.dumps(measurements))
