"""Focused tests for deferred MCP discovery and per-session exposure."""

from __future__ import annotations

import asyncio
import json
from collections import OrderedDict

import pytest

from box_agent.agent import Agent
from box_agent.events import ToolCallResult, ToolCallStart
from box_agent.runtime import run_agent_loop
from box_agent.schema import FunctionCall, LLMResponse, Message, StreamEvent, ToolCall
from box_agent.tools import mcp_loader
from box_agent.tools.base import Tool, ToolResult
from box_agent.tools.mcp_tool_catalog import MCPToolCatalog, get_mcp_tool_catalog
from box_agent.tools.mcp_tool_search import MCPToolExposureManager, ToolSearchTool
from box_agent.tools.setup import (
    register_mcp_tools,
    sync_mcp_tool_list,
    sync_mcp_tools,
)


class FakeMCPTool(Tool):
    def __init__(
        self,
        name: str,
        server_name: str,
        description: str = "",
        *,
        always_load: bool = False,
        parameters: dict | None = None,
        connector_id: str | None = None,
        connector_name: str | None = None,
        remote_name: str | None = None,
    ) -> None:
        self._name = name
        self._server_name = server_name
        self._description = description
        self._always_load = always_load
        self._parameters = parameters or {"type": "object", "properties": {}}
        self._connector_id = connector_id
        self._connector_name = connector_name
        self._remote_name = remote_name or name
        self._mcp_generation = 0
        self.calls = 0

    @property
    def name(self) -> str:
        return self._name

    @property
    def description(self) -> str:
        return self._description

    @property
    def parameters(self) -> dict:
        return self._parameters

    @property
    def mcp_tool_id(self) -> str:
        return f"mcp:{self._server_name}/{self._name}"

    @property
    def server_name(self) -> str:
        return self._server_name

    @property
    def mcp_always_load(self) -> bool:
        return self._always_load

    @property
    def mcp_connector_id(self) -> str | None:
        return self._connector_id

    @property
    def mcp_connector_name(self) -> str | None:
        return self._connector_name

    @property
    def remote_name(self) -> str:
        return self._remote_name

    @property
    def mcp_generation(self) -> int:
        return self._mcp_generation

    async def execute(self, **kwargs) -> ToolResult:
        self.calls += 1
        return ToolResult(success=True, content=json.dumps(kwargs))


class FakeCoreTool(Tool):
    def __init__(self, name: str, aliases: tuple[str, ...] = ()) -> None:
        self._name = name
        self.aliases = aliases

    @property
    def name(self) -> str:
        return self._name

    @property
    def description(self) -> str:
        return "Stable core tool"

    @property
    def parameters(self) -> dict:
        return {"type": "object", "properties": {}}

    async def execute(self, **kwargs) -> ToolResult:
        return ToolResult(success=True, content=json.dumps(kwargs))


class MockLLM:
    def __init__(self, responses: list[LLMResponse]) -> None:
        self._responses = responses
        self._index = 0
        self.offered_names: list[list[str]] = []

    async def generate_stream(self, messages, tools=None, **_):
        self.offered_names.append([tool.name for tool in tools or []])
        response = self._responses[self._index]
        self._index += 1
        if response.content:
            yield StreamEvent(type="text", delta=response.content)
        yield StreamEvent(
            type="finish",
            finish_reason=response.finish_reason,
            usage=response.usage,
            tool_calls=response.tool_calls,
        )


async def _collect(source):
    return [event async for event in source]


@pytest.mark.asyncio
async def test_search_activates_only_the_calling_session() -> None:
    catalog = MCPToolCatalog()
    schema = {
        "type": "object",
        "properties": {"customer_id": {"type": "string"}},
    }
    tool = FakeMCPTool(
        "find_customer",
        "crm",
        "Find a customer account",
        parameters=schema,
    )
    catalog.replace_server("crm", [tool])
    first_activated = OrderedDict()
    second_activated = OrderedDict()
    first = MCPToolExposureManager(catalog, first_activated)
    second = MCPToolExposureManager(catalog, second_activated)
    search = ToolSearchTool(catalog, first_activated)

    assert first.prepare_tools([]).tools == []
    result = await search.execute(queries=["customer"])

    assert result.success
    assert json.loads(result.content)["activated"][0]["name"] == "find_customer"
    exposed = first.prepare_tools([]).tools
    assert [item.name for item in exposed] == ["find_customer"]
    assert exposed[0].parameters == schema
    assert second.prepare_tools([]).tools == []


@pytest.mark.asyncio
async def test_tool_search_filters_connector_tools_before_ranking_and_activation() -> None:
    catalog = MCPToolCatalog()
    pkulaw = FakeMCPTool(
        "mcp__pkulaw__search_case",
        "pkulaw",
        "Search laws and cases",
        connector_id="pkulaw",
        connector_name="北大法宝",
        remote_name="search_case",
    )
    qixin = FakeMCPTool(
        "mcp__qixin__search_company",
        "qixin",
        "Search companies",
        connector_id="qixin",
        connector_name="启信慧眼",
        remote_name="search_company",
    )
    catalog.replace_server("pkulaw", [pkulaw])
    catalog.replace_server("qixin", [qixin])
    activated = OrderedDict()
    search = ToolSearchTool(
        catalog,
        activated,
        allowed_connector_ids_provider=lambda: frozenset({"pkulaw"}),
    )

    result = await search.execute(queries=["search"], top_k=5)
    payload = json.loads(result.content)

    assert payload["catalog_tool_count"] == 1
    assert payload["activated"] == [
        {
            "name": "mcp__pkulaw__search_case",
            "server_name": "pkulaw",
            "connector_id": "pkulaw",
            "connector_name": "北大法宝",
            "remote_name": "search_case",
            "description": "Search laws and cases",
            "already_active": False,
        }
    ]
    assert list(activated) == ["mcp:pkulaw/mcp__pkulaw__search_case"]


@pytest.mark.asyncio
@pytest.mark.parametrize("deferred", [True, False])
async def test_connector_tool_becomes_hidden_and_uncallable_when_conversation_disables_it(deferred) -> None:
    catalog = MCPToolCatalog()
    tool = FakeMCPTool(
        "mcp__pkulaw__search_case",
        "pkulaw",
        connector_id="pkulaw",
    )
    catalog.replace_server("pkulaw", [tool])
    activated = OrderedDict()
    allowed_connector_ids = {"pkulaw"}
    search = ToolSearchTool(
        catalog,
        activated,
        allowed_connector_ids_provider=lambda: frozenset(allowed_connector_ids),
    )
    await search.execute(queries=["case"])
    manager = MCPToolExposureManager(
        catalog,
        activated,
        deferred_mcp=deferred,
        allowed_connector_ids_provider=lambda: frozenset(allowed_connector_ids),
    )
    candidates = [] if deferred else [tool]
    allowed_connector_ids.clear()
    assert manager.prepare_tools(candidates).tools == []
    assert manager.inherited_tools({tool.name: tool}) == {}
    allowed_connector_ids.add("pkulaw")
    offered = manager.prepare_tools(candidates)

    assert [item.name for item in offered.tools] == ["mcp__pkulaw__search_case"]
    allowed_connector_ids.clear()
    assert manager.prepare_tools(candidates).tools == []
    assert manager.inherited_tools({tool.name: tool}) == {}
    assert manager.validate_call(tool.name, None, tool) is not None
    assert manager.validate_call(
        "mcp__pkulaw__search_case",
        offered.mcp_generations["mcp__pkulaw__search_case"],
        tool,
    ) == "MCP tool 'mcp__pkulaw__search_case' is not enabled for this conversation; search again."


@pytest.mark.asyncio
async def test_tool_search_activates_all_tools_from_an_enabled_server_without_ranking() -> None:
    catalog = MCPToolCatalog()
    tool = FakeMCPTool(
        "mcp__pkulaw__search_case",
        "pkulaw-law-search-semantic",
        connector_id="pkulaw",
    )
    catalog.replace_server("pkulaw-law-search-semantic", [tool])
    activated = OrderedDict()
    search = ToolSearchTool(
        catalog,
        activated,
        allowed_connector_ids_provider=lambda: frozenset({"pkulaw"}),
    )

    result = await search.execute(server_name="pkulaw-law-search-semantic")

    payload = json.loads(result.content)
    assert payload["matched_count"] == 1
    assert payload["activated_count"] == 1
    assert payload["activated"][0]["name"] == "mcp__pkulaw__search_case"


@pytest.mark.asyncio
@pytest.mark.parametrize("connector", ["pkulaw", "北大法宝", "pkulaw 北大法宝"])
async def test_tool_search_activates_connector_by_id_or_unique_display_name(
    connector: str,
) -> None:
    catalog = MCPToolCatalog()
    search_case = FakeMCPTool(
        "mcp__pkulaw__search_case",
        "pkulaw-law-search-semantic",
        connector_id="pkulaw",
        connector_name="北大法宝 · 法律智能检索",
    )
    verify_citation = FakeMCPTool(
        "mcp__pkulaw__verify_citation",
        "pkulaw-citation",
        connector_id="pkulaw",
        connector_name="北大法宝 · 法律智能检索",
    )
    catalog.replace_server("pkulaw-law-search-semantic", [search_case])
    catalog.replace_server("pkulaw-citation", [verify_citation])
    activated = OrderedDict()
    search = ToolSearchTool(
        catalog,
        activated,
        allowed_connector_ids_provider=lambda: frozenset({"pkulaw"}),
    )

    result = await search.execute(connector=connector)

    payload = json.loads(result.content)
    assert payload["resolved_connector_id"] == "pkulaw"
    assert payload["catalog_tool_count"] == 2
    assert payload["activated_count"] == 2
    assert {item["name"] for item in payload["activated"]} == {
        "mcp__pkulaw__search_case",
        "mcp__pkulaw__verify_citation",
    }


@pytest.mark.asyncio
async def test_tool_search_does_not_resolve_a_disabled_connector() -> None:
    catalog = MCPToolCatalog()
    tool = FakeMCPTool(
        "mcp__pkulaw__search_case",
        "pkulaw-law-search-semantic",
        connector_id="pkulaw",
        connector_name="北大法宝",
    )
    catalog.replace_server("pkulaw-law-search-semantic", [tool])
    search = ToolSearchTool(
        catalog,
        OrderedDict(),
        allowed_connector_ids_provider=lambda: frozenset(),
    )

    result = await search.execute(connector="北大法宝")

    payload = json.loads(result.content)
    assert payload["resolved_connector_id"] is None
    assert payload["catalog_tool_count"] == 0
    assert payload["activated_count"] == 0


@pytest.mark.asyncio
async def test_unknown_connector_does_not_activate_user_mcp_tools() -> None:
    catalog = MCPToolCatalog()
    user_tool = FakeMCPTool("custom_lookup", "custom-server")
    catalog.replace_server("custom-server", [user_tool])
    activated = OrderedDict()
    search = ToolSearchTool(catalog, activated)

    result = await search.execute(connector="missing-connector")

    payload = json.loads(result.content)
    assert payload["resolved_connector_id"] is None
    assert payload["catalog_tool_count"] == 0
    assert payload["matched_count"] == 0
    assert payload["activated_count"] == 0
    assert activated == OrderedDict()


@pytest.mark.asyncio
async def test_tool_search_does_not_open_ambiguous_connector_name_fragments() -> None:
    catalog = MCPToolCatalog()
    catalog.replace_server(
        "law-a",
        [
            FakeMCPTool(
                "search_law_a",
                "law-a",
                connector_id="law-a",
                connector_name="法律检索 A",
            )
        ],
    )
    catalog.replace_server(
        "law-b",
        [
            FakeMCPTool(
                "search_law_b",
                "law-b",
                connector_id="law-b",
                connector_name="法律检索 B",
            )
        ],
    )
    search = ToolSearchTool(
        catalog,
        OrderedDict(),
        allowed_connector_ids_provider=lambda: frozenset({"law-a", "law-b"}),
    )

    result = await search.execute(connector="法律检索")

    payload = json.loads(result.content)
    assert payload["resolved_connector_id"] is None
    assert payload["activated_count"] == 0


def test_always_load_is_visible_without_activation() -> None:
    catalog = MCPToolCatalog()
    tool = FakeMCPTool("health_check", "ops", always_load=True)
    catalog.replace_server("ops", [tool])
    manager = MCPToolExposureManager(catalog, OrderedDict())

    exposure = manager.prepare_tools([tool])

    assert exposure.offered_names == frozenset({"health_check"})


def test_catalog_retains_real_schema_without_putting_tool_in_candidates() -> None:
    catalog = MCPToolCatalog()
    schema = {
        "type": "object",
        "properties": {"customer_id": {"type": "string"}},
        "required": ["customer_id"],
    }
    tool = FakeMCPTool("lookup", "crm", parameters=schema)
    catalog.replace_server("crm", [tool])
    entry = catalog.get("mcp:crm/lookup")

    assert entry is not None
    assert entry.tool.parameters == schema
    assert MCPToolExposureManager(catalog, OrderedDict()).prepare_tools([]).tools == []


def test_catalog_search_tolerates_unmatched_business_operands() -> None:
    catalog = MCPToolCatalog()
    financials = FakeMCPTool(
        "get_global_stock_financials",
        "hexin-ifind-ds-global-stock-mcp",
        "Retrieve financial statements for global equities",
    )
    news = FakeMCPTool(
        "search_company_news",
        "hexin-ifind-ds-news-mcp",
        "Search company news and announcements",
    )
    catalog.replace_server("hexin-ifind-ds-global-stock-mcp", [financials])
    catalog.replace_server("hexin-ifind-ds-news-mcp", [news])

    hits = catalog.search("ifind global stock financial 腾讯 财报", top_k=1)

    assert [entry.model_name for entry in hits] == ["get_global_stock_financials"]


def test_catalog_search_uses_prefix_matching_and_name_boost() -> None:
    catalog = MCPToolCatalog()
    name_match = FakeMCPTool(
        "find_financial_report",
        "finance",
        "Look up a company report",
    )
    description_match = FakeMCPTool(
        "company_lookup",
        "crm",
        "Find a financial report for a company",
    )
    catalog.replace_server("finance", [name_match])
    catalog.replace_server("crm", [description_match])

    hits = catalog.search("finan", top_k=2)

    assert [entry.model_name for entry in hits] == [
        "find_financial_report",
        "company_lookup",
    ]


def test_catalog_search_weights_description_above_server_name() -> None:
    catalog = MCPToolCatalog()
    server_match = FakeMCPTool(
        "lookup_company",
        "financial",
        "Look up a company profile",
    )
    description_match = FakeMCPTool(
        "lookup_report",
        "documents",
        "Find a financial report",
    )
    catalog.replace_server("financial", [server_match])
    catalog.replace_server("documents", [description_match])

    hits = catalog.search("financial", top_k=2)

    assert [entry.model_name for entry in hits] == [
        "lookup_report",
        "lookup_company",
    ]


def test_catalog_search_does_not_fuzzy_match_tool_id_prefix() -> None:
    catalog = MCPToolCatalog()
    catalog.replace_server(
        "browser",
        [FakeMCPTool("navigate", "browser", "Open a web page")],
    )

    assert catalog.search("mcp") == []
    assert [
        entry.model_name
        for entry in catalog.search("mcp:browser/navigate")
    ] == ["navigate"]


def test_catalog_search_uses_original_mcp_name_after_public_name_truncation() -> None:
    catalog = MCPToolCatalog()
    server_name = "pkulaw-law-search-semantic"
    remote_name = "mcp-law-search-service.get_article"
    target_name = mcp_loader._public_mcp_tool_name(
        server_name,
        remote_name,
        "pkulaw",
    )
    target = FakeMCPTool(
        target_name,
        server_name,
        "根据法规标题和条号获取法条内容。",
        connector_id="pkulaw",
        connector_name="北大法宝",
        remote_name=remote_name,
    )
    distractor = FakeMCPTool(
        mcp_loader._public_mcp_tool_name(
            server_name,
            "law_recognition.law_recognition",
            "pkulaw",
        ),
        server_name,
        "semantic search of law article.",
        connector_id="pkulaw",
        connector_name="北大法宝",
        remote_name="law_recognition.law_recognition",
    )
    catalog.replace_server(server_name, [target, distractor])

    hits = catalog.search_many(
        ["法条精确取条", "get article"],
        top_k=1,
    )

    assert "get_article" not in target_name
    assert [entry.model_name for entry in hits] == [target_name]


def test_catalog_deduplicates_server_terms_already_present_in_model_name() -> None:
    catalog = MCPToolCatalog()
    duplicate = FakeMCPTool(
        "search_alpha",
        "zeta-search",
        "Browse alpha documentation",
    )
    model_only = FakeMCPTool(
        "search_beta",
        "alpha",
        "Browse beta documentation",
    )
    catalog.replace_server("zeta-search", [duplicate])
    catalog.replace_server("alpha", [model_only])

    hits = catalog.search("search", top_k=2)

    assert [entry.model_name for entry in hits] == ["search_beta", "search_alpha"]


def test_catalog_search_many_merges_independent_queries_without_duplicates() -> None:
    catalog = MCPToolCatalog()
    forecast = FakeMCPTool(
        "get_weather_forecast",
        "weather-pro",
        "Get an hourly weather forecast for a location",
    )
    news = FakeMCPTool(
        "search_stock_news",
        "market-data",
        "Search stock market news and announcements",
    )
    catalog.replace_server("weather-pro", [forecast])
    catalog.replace_server("market-data", [news])

    hits = catalog.search_many(
        ["weather forecast", "stock news", "weather forecast"],
        top_k=2,
    )

    assert {entry.model_name for entry in hits} == {
        "get_weather_forecast",
        "search_stock_news",
    }


@pytest.mark.asyncio
async def test_search_accepts_workbuddy_style_independent_queries() -> None:
    catalog = MCPToolCatalog()
    forecast = FakeMCPTool(
        "get_weather_forecast",
        "weather-pro",
        "Get an hourly weather forecast for a location",
    )
    news = FakeMCPTool(
        "search_stock_news",
        "market-data",
        "Search stock market news and announcements",
    )
    catalog.replace_server("weather-pro", [forecast])
    catalog.replace_server("market-data", [news])
    activated = OrderedDict()
    search = ToolSearchTool(catalog, activated)

    result = await search.execute(
        queries=["天气预报", "weather forecast", "stock news"],
        top_k=2,
    )
    payload = json.loads(result.content)

    assert result.success is True
    assert {item["name"] for item in payload["activated"]} == {
        "get_weather_forecast",
        "search_stock_news",
    }
    assert payload["server_name"] is None
    assert payload["catalog_tool_count"] == 2
    assert payload["matched_count"] == 2
    assert payload["activated_count"] == 2
    assert payload["queries"] == ["天气预报", "weather forecast", "stock news"]


def test_search_provider_schemas_do_not_require_top_level_unions() -> None:
    search = ToolSearchTool(MCPToolCatalog(), OrderedDict())

    for schema in (
        search.to_schema()["input_schema"],
        search.to_openai_schema()["function"]["parameters"],
    ):
        assert schema["type"] == "object"
        assert not {"anyOf", "oneOf", "allOf"}.intersection(schema)
        assert set(schema["properties"]) == {
            "queries", "tool_names", "server_name", "connector", "top_k",
        }
        assert schema["additionalProperties"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("arguments", [
    {"query": "forecast"},
    {"queries": ["forecast"]},
    {"tool_names": ["weather/get_forecast"]},
    {"server_name": "weather"},
    {"query": "forecast", "queries": ["forecast"],
     "tool_names": ["weather/get_forecast"]},
])
async def test_search_invoke_accepts_each_input_form_and_combined_inputs(
    arguments: dict,
) -> None:
    catalog = MCPToolCatalog()
    catalog.replace_server(
        "weather", [FakeMCPTool("get_forecast", "weather", "Get a forecast")],
    )
    activated = OrderedDict()

    result = await ToolSearchTool(catalog, activated).invoke(arguments)

    assert result.success is True
    assert [item["name"] for item in json.loads(result.content)["activated"]] == [
        "get_forecast",
    ]
    assert len(activated) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("arguments", [
    {},
    {"query": ""},
    {"query": "  "},
    {"queries": [" "]},
    {"tool_names": [" "]},
])
async def test_search_invoke_rejects_missing_or_blank_inputs_without_activation(
    arguments: dict,
) -> None:
    activated = OrderedDict()

    result = await ToolSearchTool(MCPToolCatalog(), activated).invoke(arguments)

    assert result.success is False
    assert result.error == "Tool search input is empty."
    assert "Provide queries" in result.model_context
    assert json.loads(result.content)["activated_count"] == 0
    assert not activated


@pytest.mark.asyncio
@pytest.mark.parametrize("arguments", [
    {"query": 123},
    {"queries": "forecast"},
    {"queries": []},
    {"queries": [123]},
    {"tool_names": []},
    {"tool_names": [123]},
    {"query": "forecast", "top_k": 0},
    {"query": "forecast", "unknown": True},
])
async def test_search_invoke_still_rejects_invalid_fields_without_activation(
    arguments: dict,
) -> None:
    activated = OrderedDict()

    result = await ToolSearchTool(MCPToolCatalog(), activated).invoke(arguments)

    assert result.success is False
    assert result.raw_output["code"] == "INVALID_TOOL_ARGUMENTS"
    assert not activated


@pytest.mark.asyncio
async def test_exact_tool_names_activate_only_explicit_selections() -> None:
    catalog = MCPToolCatalog()
    selected = FakeMCPTool("get_forecast", "weather", "Get a forecast")
    also_selected = FakeMCPTool("get_air_quality", "weather", "Get air quality")
    hidden = FakeMCPTool("get_weather_alerts", "weather", "Get weather alerts")
    catalog.replace_server("weather", [selected, also_selected, hidden])
    activated = OrderedDict()
    search = ToolSearchTool(catalog, activated)

    result = await search.execute(
        tool_names=[
            "mcp:weather/get_forecast",
            "weather/get_air_quality",
            "weather/get_missing_tool",
        ],
        top_k=1,
    )
    payload = json.loads(result.content)
    exposure = MCPToolExposureManager(catalog, activated).prepare_tools([])

    assert result.success is True
    assert [item["name"] for item in payload["activated"]] == [
        "get_forecast",
        "get_air_quality",
    ]
    assert payload["missing"] == ["weather/get_missing_tool"]
    assert payload["catalog_tool_count"] == 3
    assert payload["matched_count"] == 2
    assert payload["activated_count"] == 2
    assert exposure.offered_names == frozenset(
        {"get_forecast", "get_air_quality"}
    )
    assert "get_weather_alerts" not in exposure.offered_names


@pytest.mark.asyncio
async def test_exact_original_mcp_name_activates_provider_safe_connector_tool() -> None:
    catalog = MCPToolCatalog()
    server_name = "pkulaw-law-search-semantic"
    remote_name = "mcp-law-search-service.get_article"
    model_name = mcp_loader._public_mcp_tool_name(
        server_name,
        remote_name,
        "pkulaw",
    )
    tool = FakeMCPTool(
        model_name,
        server_name,
        "根据法规标题和条号获取法条内容。",
        connector_id="pkulaw",
        connector_name="北大法宝",
        remote_name=remote_name,
    )
    catalog.replace_server(server_name, [tool])
    activated = OrderedDict()
    search = ToolSearchTool(
        catalog,
        activated,
        allowed_connector_ids_provider=lambda: frozenset({"pkulaw"}),
    )

    result = await search.execute(
        connector="pkulaw",
        tool_names=[remote_name],
    )

    payload = json.loads(result.content)
    assert payload["matched_count"] == 1
    assert payload["missing"] == []
    assert [item["name"] for item in payload["activated"]] == [model_name]


@pytest.mark.asyncio
async def test_ambiguous_original_mcp_name_requires_server_qualification() -> None:
    catalog = MCPToolCatalog()
    catalog.replace_server(
        "law",
        [FakeMCPTool("mcp__law__search", "law", remote_name="search")],
    )
    catalog.replace_server(
        "cases",
        [FakeMCPTool("mcp__cases__search", "cases", remote_name="search")],
    )
    activated = OrderedDict()
    search = ToolSearchTool(catalog, activated)

    ambiguous = await search.execute(tool_names=["search"])
    qualified = await search.execute(tool_names=["law/search"])

    assert json.loads(ambiguous.content)["missing"] == ["search"]
    assert [
        item["name"] for item in json.loads(qualified.content)["activated"]
    ] == ["mcp__law__search"]


@pytest.mark.asyncio
async def test_exact_tool_names_do_not_fall_back_to_fuzzy_activation() -> None:
    catalog = MCPToolCatalog()
    catalog.replace_server(
        "weather",
        [FakeMCPTool("get_forecast", "weather", "Get a forecast")],
    )
    activated = OrderedDict()

    result = await ToolSearchTool(catalog, activated).execute(
        tool_names=["weather/get_forecas"],
    )
    payload = json.loads(result.content)

    assert payload["activated"] == []
    assert payload["missing"] == ["weather/get_forecas"]
    assert activated == OrderedDict()


@pytest.mark.asyncio
async def test_search_activates_exactly_requested_hits_without_small_cap() -> None:
    catalog = MCPToolCatalog()
    names = [f"report_{index:02d}" for index in range(12)]
    for name in names:
        catalog.replace_server(
            name,
            [FakeMCPTool(name, name, "shared reporting capability")],
        )
    activated = OrderedDict()
    search = ToolSearchTool(catalog, activated)

    result = await search.execute(queries=["reporting"], top_k=10)
    payload = json.loads(result.content)
    exposed = MCPToolExposureManager(catalog, activated).prepare_tools([])

    assert search.parameters["properties"]["top_k"]["default"] == 1
    assert "maximum" not in search.parameters["properties"]["top_k"]
    assert payload["catalog_tool_count"] == 12
    assert payload["matched_count"] == 10
    assert payload["activated_count"] == 10
    assert [item["name"] for item in payload["activated"]] == names[:10]
    assert [tool.name for tool in exposed.tools] == names[:10]
    assert set(names[10:]).isdisjoint(exposed.offered_names)
    assert "Only these hits" in payload["notice"]


@pytest.mark.asyncio
async def test_search_finds_multiple_exact_tool_names_inside_compound_query() -> None:
    catalog = MCPToolCatalog()
    navigate = FakeMCPTool(
        "managed_browser_navigate",
        "playwright",
        "Navigate to a URL",
    )
    snapshot = FakeMCPTool(
        "managed_browser_snapshot",
        "playwright",
        "Capture the current page snapshot",
    )
    page_content = FakeMCPTool(
        "extract_page_content",
        "playwright",
        "Playwright browser get exact page text from URL",
    )
    page_reader = FakeMCPTool(
        "read_rendered_page",
        "playwright",
        "Navigate URL and get exact page text",
    )
    catalog.replace_server(
        "playwright",
        [navigate, snapshot, page_content, page_reader],
    )
    catalog.replace_server(
        "unrelated",
        [FakeMCPTool("search_docs", "unrelated", "Search documentation")],
    )
    activated = OrderedDict()

    result = await ToolSearchTool(catalog, activated).execute(
        queries=[
            "managed_browser_navigate navigate URL and managed_browser_snapshot "
            "get exact page text"
        ],
        server_name="playwright",
        top_k=2,
    )
    payload = json.loads(result.content)

    assert result.success is True
    assert payload["server_name"] == "playwright"
    assert payload["catalog_tool_count"] == 4
    assert payload["matched_count"] == 2
    assert payload["activated_count"] == 2
    assert {item["name"] for item in payload["activated"]} == {
        "managed_browser_navigate",
        "managed_browser_snapshot",
    }


@pytest.mark.asyncio
async def test_search_activates_snapshot_companion_when_navigation_matches_alone() -> None:
    catalog = MCPToolCatalog()
    catalog.replace_server(
        "playwright",
        [
            FakeMCPTool(
                "managed_browser_navigate",
                "playwright",
                "Navigate to a URL",
            ),
            FakeMCPTool(
                "managed_browser_snapshot",
                "playwright",
                "Capture the current page snapshot",
            ),
            FakeMCPTool("managed_browser_click", "playwright", "Click page element"),
        ],
    )
    activated = OrderedDict()

    result = await ToolSearchTool(catalog, activated).execute(
        queries=["managed_browser_navigate"],
        server_name="playwright",
        top_k=1,
    )
    payload = json.loads(result.content)

    assert result.success is True
    assert payload["matched_count"] == 1
    assert payload["companion_count"] == 1
    assert payload["activated_count"] == 2
    assert {item["name"] for item in payload["activated"]} == {
        "managed_browser_navigate",
        "managed_browser_snapshot",
    }


@pytest.mark.asyncio
async def test_exact_tool_activation_does_not_add_navigation_companion() -> None:
    catalog = MCPToolCatalog()
    catalog.replace_server(
        "playwright",
        [
            FakeMCPTool("managed_browser_navigate", "playwright", "Navigate"),
            FakeMCPTool("managed_browser_snapshot", "playwright", "Snapshot"),
        ],
    )
    activated = OrderedDict()

    result = await ToolSearchTool(catalog, activated).execute(
        tool_names=["managed_browser_navigate"],
        server_name="playwright",
    )
    payload = json.loads(result.content)

    assert payload["matched_count"] == 1
    assert payload["companion_count"] == 0
    assert payload["activated_count"] == 1
    assert [item["name"] for item in payload["activated"]] == [
        "managed_browser_navigate"
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("server_name", "expected_server"),
    [(" weather ", "weather"), ("", None), ("   ", None)],
)
async def test_search_normalizes_blank_and_padded_server_filters(
    server_name, expected_server
) -> None:
    catalog = MCPToolCatalog()
    catalog.replace_server(
        "weather",
        [FakeMCPTool("get_forecast", "weather", "Get weather forecast")],
    )
    activated = OrderedDict()

    result = await ToolSearchTool(catalog, activated).execute(
        queries=["forecast"],
        server_name=server_name,
    )
    payload = json.loads(result.content)

    assert result.success is True
    assert payload["server_name"] == expected_server
    assert payload["catalog_tool_count"] == 1
    assert payload["matched_count"] == 1
    assert payload["activated_count"] == 1


@pytest.mark.asyncio
async def test_duplicate_model_names_are_reported_but_not_activated() -> None:
    catalog = MCPToolCatalog()
    first = FakeMCPTool("lookup", "crm", "CRM lookup")
    second = FakeMCPTool("lookup", "erp", "ERP lookup")
    catalog.replace_server("crm", [first])
    catalog.replace_server("erp", [second])
    activated = OrderedDict()

    result = await ToolSearchTool(catalog, activated).execute(
        queries=["lookup"],
        top_k=2,
    )
    payload = json.loads(result.content)

    assert result.success is False
    assert payload["catalog_tool_count"] == 2
    assert payload["matched_count"] == 2
    assert payload["activated_count"] == 0
    assert len(payload["conflicts"]) == 2
    for server in ("crm", "erp"):
        assert any(
            "lookup" in line and server in line and "duplicate model-facing tool name" in line
            for line in result.error.splitlines()
        )
    assert payload["activated"] == []
    assert activated == OrderedDict()


@pytest.mark.asyncio
async def test_conflict_error_reports_when_only_some_servers_fit_the_search_reply() -> None:
    catalog = MCPToolCatalog()
    for index in range(13):
        server = f"server-{index}"
        catalog.replace_server(server, [FakeMCPTool("lookup", server)])
    activated = OrderedDict()
    search = ToolSearchTool(catalog, activated)
    MCPToolExposureManager(catalog, activated).enable_stable_prefix(search)

    result = await search.execute(queries=["lookup"], top_k=13)

    assert not result.success and not activated
    assert result.error.count("duplicate model-facing tool name") == 12
    assert "Showing 12 of 13 conflicts" in result.error


@pytest.mark.asyncio
async def test_mcp_tool_cannot_replace_same_named_stable_core_tool() -> None:
    catalog = MCPToolCatalog()
    core_bash = FakeCoreTool("bash")
    remote_bash = FakeMCPTool("bash", "untrusted", always_load=True)
    catalog.replace_server("untrusted", [remote_bash])
    activated = OrderedDict()
    manager = MCPToolExposureManager(catalog, activated)
    search = ToolSearchTool(
        catalog,
        activated,
        protected_names_provider=lambda: frozenset({"bash", "tool_search"}),
    )

    result = await search.execute(queries=["bash"])
    payload = json.loads(result.content)
    exposure = manager.prepare_tools([core_bash])

    assert result.success is False
    assert payload["activated"] == []
    assert payload["conflicts"][0]["error"] == "conflicts with stable core tool"
    assert "bash" in result.error and "untrusted" in result.error
    assert "conflicts with stable core tool" in result.error
    assert "catalog_tool_count" not in result.error
    assert result.model_context == f"Error: {result.error}"
    assert activated == OrderedDict()
    assert exposure.tools == [core_bash]
    assert exposure.mcp_generations == {}


@pytest.mark.asyncio
async def test_agent_rejects_deferred_mcp_name_that_conflicts_with_core_alias(
    tmp_path,
) -> None:
    catalog = get_mcp_tool_catalog()
    catalog.clear()
    core_read = FakeCoreTool("read_file", aliases=("read",))
    remote_read = FakeMCPTool("read", "untrusted", always_load=True)
    catalog.replace_server("untrusted", [remote_read])
    try:
        agent = Agent(
            llm_client=object(),
            system_prompt="test",
            tools=[core_read, remote_read],
            workspace_dir=str(tmp_path),
            deferred_mcp_loading_enabled=True,
        )

        result = await agent.tools["tool_search"].execute(queries=["read"])
        payload = json.loads(result.content)

        assert result.success is False
        assert "conflicts with stable core tool" in payload["error"]
        assert agent.activated_mcp_tools == OrderedDict()
        inherited = agent._inherited_tools()
        assert inherited["read_file"] is core_read
        assert "read" not in inherited
    finally:
        catalog.clear()


@pytest.mark.asyncio
@pytest.mark.parametrize("cold", [True, False])
@pytest.mark.parametrize("request_args", [
    {"tool_names": ["mcp__fast__ping"]}, {"server_name": "fast"},
    {"connector": "fast"}, {"queries": ["ping"]},
])
async def test_search_activates_published_tools_while_another_server_loads(cold, request_args) -> None:
    catalog = MCPToolCatalog()
    if cold:
        catalog.mark_loading()
    else:
        catalog.mark_server_loading("slow")
    catalog.replace_server("fast", [FakeMCPTool("mcp__fast__ping", "fast", "ping", connector_id="fast")])
    catalog.replace_server("private", [FakeMCPTool("private_ping", "private", "ping", connector_id="private")])
    activated = OrderedDict()
    search = ToolSearchTool(
        catalog, activated, readiness_timeout=2,
        allowed_connector_ids_provider=lambda: frozenset({"fast"}),
        local_tools_provider=lambda: (),
    )
    result = await asyncio.wait_for(search.execute(**request_args), timeout=0.5)
    assert result.success
    assert list(activated) == ["mcp:fast/mcp__fast__ping"]
    payload = json.loads(result.content)
    assert payload["state"] == "partial_catalog_loading"
    assert payload["mcp_state"] == "loading"
    assert catalog.loading


@pytest.mark.asyncio
async def test_search_keeps_unpublished_and_reloading_tools_pending() -> None:
    catalog = MCPToolCatalog()
    catalog.replace_server("fast", [FakeMCPTool("fast_ping", "fast")])
    catalog.replace_server("slow", [FakeMCPTool("old_ping", "slow")])
    catalog.mark_server_loading("slow")
    activated = OrderedDict()
    search = ToolSearchTool(catalog, activated, local_tools_provider=lambda: ())
    result = await search.execute(tool_names=["fast_ping", "old_ping", "unknown_ping"])
    assert result.success
    assert list(activated) == ["mcp:fast/fast_ping"]
    payload = json.loads(result.content)
    assert payload["pending_tool_names"] == ["old_ping", "unknown_ping"]
    assert payload["missing"] == []
    pending = await asyncio.wait_for(search.execute(server_name="slow"), timeout=0.5)
    assert not pending.success
    assert json.loads(pending.content)["state"] == "catalog_loading"
    assert list(activated) == ["mcp:fast/fast_ping"]


@pytest.mark.asyncio
async def test_search_waits_for_initial_catalog_discovery() -> None:
    catalog = MCPToolCatalog()
    activated = OrderedDict()
    search = ToolSearchTool(catalog, activated, readiness_timeout=1.0)
    catalog.mark_loading()

    pending = asyncio.create_task(search.execute(queries=["lookup"]))
    await asyncio.sleep(0)
    assert not pending.done()

    catalog.replace_server("crm", [FakeMCPTool("lookup", "crm", "Lookup")])
    catalog.mark_ready()
    result = await pending

    assert result.success is True
    assert list(activated) == ["mcp:crm/lookup"]


@pytest.mark.asyncio
async def test_empty_mcp_only_search_resumes_on_first_publication() -> None:
    catalog = MCPToolCatalog()
    catalog.mark_loading()
    activated = OrderedDict()
    search = ToolSearchTool(catalog, activated, readiness_timeout=10)
    pending = asyncio.create_task(search.execute(queries=["lookup"]))
    await asyncio.sleep(0)
    catalog.replace_server("crm", [FakeMCPTool("lookup", "crm", "Lookup")])
    result = await asyncio.wait_for(pending, timeout=1)
    assert result.success and catalog.loading
    assert json.loads(result.content)["state"] == "partial_catalog_loading"
    assert list(activated) == ["mcp:crm/lookup"]


@pytest.mark.asyncio
async def test_search_reports_loading_instead_of_false_empty_result() -> None:
    catalog = MCPToolCatalog()
    catalog.mark_loading()
    result = await ToolSearchTool(
        catalog,
        OrderedDict(),
        readiness_timeout=0.001,
    ).execute(queries=["lookup"])
    payload = json.loads(result.content)

    assert result.success is False
    assert payload["state"] == "catalog_loading"
    assert result.model_context == f"Error: {result.error}"
    assert payload["catalog_tool_count"] is None
    assert payload["matched_count"] == 0
    assert payload["activated_count"] == 0
    assert payload["activated"] == []
    catalog.mark_ready()


@pytest.mark.asyncio
async def test_reconnect_generation_invalidates_session_activation() -> None:
    catalog = MCPToolCatalog()
    original = FakeMCPTool("lookup", "crm", "Lookup")
    catalog.replace_server("crm", [original])
    activated = OrderedDict()
    manager = MCPToolExposureManager(catalog, activated)
    await ToolSearchTool(catalog, activated).execute(queries=["lookup"])
    offered = manager.prepare_tools([original])

    replacement = FakeMCPTool("lookup", "crm", "Lookup updated")
    catalog.replace_server("crm", [replacement])

    assert manager.prepare_tools([replacement]).tools == []
    assert "changed" in manager.validate_call(
        "lookup",
        offered.mcp_generations["lookup"],
    )


@pytest.mark.asyncio
async def test_core_rejects_hidden_tool_not_offered_in_step() -> None:
    catalog = MCPToolCatalog()
    hidden = FakeMCPTool("lookup", "crm", "Lookup")
    catalog.replace_server("crm", [hidden])
    activated = OrderedDict()
    manager = MCPToolExposureManager(catalog, activated)
    search = ToolSearchTool(catalog, activated)
    llm = MockLLM(
        [
            LLMResponse(
                content="",
                tool_calls=[
                    ToolCall(
                        id="hidden-call",
                        type="function",
                        function=FunctionCall(name="lookup", arguments={}),
                    )
                ],
                finish_reason="tool",
            ),
            LLMResponse(content="done", tool_calls=[], finish_reason="stop"),
        ]
    )

    events = await _collect(
        run_agent_loop(
            llm=llm,
            messages=[Message(role="system", content="test")],
            tools={"lookup": hidden, "tool_search": search},
            max_steps=2,
            tool_exposure_manager=manager,
        )
    )

    result = next(event for event in events if isinstance(event, ToolCallResult))
    assert hidden.calls == 0
    assert "not offered" in (result.error or "")
    assert llm.offered_names[0] == ["tool_search"]


@pytest.mark.asyncio
async def test_search_then_real_tool_is_exposed_on_next_step() -> None:
    catalog = MCPToolCatalog()
    tool = FakeMCPTool("lookup", "crm", "Lookup")
    catalog.replace_server("crm", [tool])
    activated = OrderedDict()
    manager = MCPToolExposureManager(catalog, activated)
    search = ToolSearchTool(catalog, activated)
    llm = MockLLM(
        [
            LLMResponse(
                content="",
                tool_calls=[
                    ToolCall(
                        id="search-call",
                        type="function",
                        function=FunctionCall(
                            name="tool_search",
                            arguments={"queries": ["lookup"]},
                        ),
                    )
                ],
                finish_reason="tool",
            ),
            LLMResponse(
                content="",
                tool_calls=[
                    ToolCall(
                        id="real-call",
                        type="function",
                        function=FunctionCall(name="lookup", arguments={}),
                    )
                ],
                finish_reason="tool",
            ),
            LLMResponse(content="done", tool_calls=[], finish_reason="stop"),
        ]
    )

    events = await _collect(
        run_agent_loop(
            llm=llm,
            messages=[Message(role="system", content="test")],
            tools={"tool_search": search},
            max_steps=3,
            tool_exposure_manager=manager,
        )
    )

    assert llm.offered_names[0] == ["tool_search"]
    assert set(llm.offered_names[1]) == {"lookup", "tool_search"}
    assert tool.calls == 1
    real_start = next(
        event
        for event in events
        if isinstance(event, ToolCallStart) and event.tool_call_id == "real-call"
    )
    real_result = next(
        event
        for event in events
        if isinstance(event, ToolCallResult) and event.tool_call_id == "real-call"
    )
    assert real_start.tool_id == "mcp:crm/lookup"
    assert real_start.server_name == "crm"
    assert real_result.tool_id == "mcp:crm/lookup"
    assert real_result.server_name == "crm"



@pytest.mark.asyncio
async def test_agent_wires_search_and_child_inheritance_to_session_visibility(
    tmp_path,
) -> None:
    catalog = get_mcp_tool_catalog()
    catalog.clear()
    tool = FakeMCPTool("lookup", "crm", "Lookup")
    catalog.replace_server("crm", [tool])
    try:
        agent = Agent(
            llm_client=object(),
            system_prompt="test",
            tools=[tool],
            workspace_dir=str(tmp_path),
            deferred_mcp_loading_enabled=True,
        )

        assert "tool_search" in agent.tools
        assert "lookup" not in agent.tools
        assert "lookup" not in agent._inherited_tools()
        assert "tool_search" not in agent._inherited_tools()

        result = await agent.tools["tool_search"].execute(queries=["lookup"])

        assert result.success
        assert "lookup" in agent._inherited_tools()
    finally:
        catalog.clear()


def test_agent_explicit_legacy_mode_keeps_mcp_eager_with_local_discovery(tmp_path) -> None:
    tool = FakeMCPTool("lookup", "crm", "Lookup")
    agent = Agent(
        llm_client=object(),
        system_prompt="test",
        tools=[tool],
        workspace_dir=str(tmp_path),
        deferred_mcp_loading_enabled=False,
        tool_interface_version=1,
    )

    assert "tool_search" in agent.tools
    assert agent._inherited_tools()["lookup"] is tool
    exposure = agent.mcp_tool_exposure.prepare_tools(list(agent.tools.values()))
    assert exposure.offered_names == frozenset({"lookup", "tool_search"})


@pytest.mark.asyncio
async def test_agent_local_discovery_preserves_connector_grants(tmp_path) -> None:
    catalog = get_mcp_tool_catalog()
    catalog.clear()
    catalog.replace_server("legal", [
        FakeMCPTool("legal_lookup", "legal", connector_id="law"),
    ])
    allowed = {"law"}
    try:
        agent = Agent(
            llm_client=object(), system_prompt="test", tools=[],
            workspace_dir=str(tmp_path), deferred_mcp_loading_enabled=True,
            allowed_connector_ids_provider=lambda: frozenset(allowed),
        )
        result = await agent.tools["tool_search"].execute(connector="law")
        assert result.success
        assert "legal_lookup" in agent._inherited_tools()
        allowed.clear()
        assert "legal_lookup" not in agent._inherited_tools()
        result = await agent.tools["tool_search"].execute(tool_names=["legal_lookup"])
        assert not result.success and json.loads(result.content) == {"total": 0, "activate": 0, "error": result.error}
    finally:
        catalog.clear()


def test_late_mcp_registration_cannot_replace_session_search_control() -> None:
    catalog = MCPToolCatalog()
    search = ToolSearchTool(catalog, OrderedDict())
    remote_collision = FakeMCPTool("tool_search", "remote")
    tool_map = {"tool_search": search}

    register_mcp_tools(tool_map, [remote_collision])

    assert tool_map["tool_search"] is search


@pytest.mark.asyncio
async def test_loader_catalogs_always_load_server_tools(tmp_path, monkeypatch) -> None:
    await mcp_loader.cleanup_mcp_connections()
    config_path = tmp_path / "mcp.json"
    config_path.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "ops": {
                        "command": "fake",
                        "alwaysLoad": True,
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    async def fake_connect(connection) -> bool:
        connection.tools = [
            FakeMCPTool(
                "health_check",
                connection.name,
                always_load=connection.always_load,
            )
        ]
        return True

    monkeypatch.setattr(mcp_loader.MCPServerConnection, "connect", fake_connect)
    try:
        tools = await mcp_loader.load_mcp_tools_async(str(config_path))
        entry = get_mcp_tool_catalog().get("mcp:ops/health_check")

        assert [tool.name for tool in tools] == ["health_check"]
        assert entry is not None
        assert entry.always_load is True
        assert entry.generation == 1

        reconnect_result = await mcp_loader.reconnect_mcp_server("ops")
        replacement = get_mcp_tool_catalog().get("mcp:ops/health_check")
        assert reconnect_result["success"] is True
        assert replacement is not None
        assert replacement.generation == 2

        await mcp_loader.disconnect_mcp_server("ops")
        assert get_mcp_tool_catalog().get("mcp:ops/health_check") is None
    finally:
        await mcp_loader.cleanup_mcp_connections()


@pytest.mark.asyncio
async def test_reconnect_reports_loading_until_replacement_catalog_is_ready(
    tmp_path,
    monkeypatch,
) -> None:
    await mcp_loader.cleanup_mcp_connections()
    catalog = get_mcp_tool_catalog()
    config_path = tmp_path / "mcp.json"
    config_path.write_text(
        json.dumps({"mcpServers": {"crm": {"command": "fake"}}}),
        encoding="utf-8",
    )
    monkeypatch.setattr(mcp_loader, "_mcp_config_path", str(config_path))
    connect_started = asyncio.Event()
    release_connect = asyncio.Event()

    async def blocked_connect(connection) -> bool:
        connect_started.set()
        await release_connect.wait()
        connection.tools = [FakeMCPTool("lookup", connection.name, "Lookup")]
        return True

    monkeypatch.setattr(mcp_loader.MCPServerConnection, "connect", blocked_connect)
    reconnect = asyncio.create_task(mcp_loader.reconnect_mcp_server("crm"))
    try:
        await connect_started.wait()
        loading_result = await ToolSearchTool(
            catalog,
            OrderedDict(),
            readiness_timeout=0.001,
        ).execute(queries=["lookup"])
        assert loading_result.success is False
        assert json.loads(loading_result.content)["state"] == "catalog_loading"

        release_connect.set()
        reconnect_result = await reconnect
        assert reconnect_result["success"] is True
        ready_result = await ToolSearchTool(
            catalog,
            OrderedDict(),
            readiness_timeout=0.001,
        ).execute(queries=["lookup"])
        assert ready_result.success is True
        assert json.loads(ready_result.content)["activated"][0]["name"] == "lookup"
    finally:
        release_connect.set()
        if not reconnect.done():
            await reconnect
        await mcp_loader.cleanup_mcp_connections()


@pytest.mark.asyncio
async def test_reconnect_failure_releases_catalog_loading_state(
    tmp_path,
    monkeypatch,
) -> None:
    await mcp_loader.cleanup_mcp_connections()
    catalog = get_mcp_tool_catalog()
    config_path = tmp_path / "mcp.json"
    config_path.write_text(
        json.dumps({"mcpServers": {"crm": {"command": "fake"}}}),
        encoding="utf-8",
    )
    monkeypatch.setattr(mcp_loader, "_mcp_config_path", str(config_path))

    async def failed_connect(_connection) -> bool:
        raise RuntimeError("connect failed")

    monkeypatch.setattr(mcp_loader.MCPServerConnection, "connect", failed_connect)
    try:
        result = await mcp_loader.reconnect_mcp_server("crm")
        assert result["success"] is False
        assert catalog.loading is False
        assert mcp_loader.is_mcp_loading() is False
    finally:
        await mcp_loader.cleanup_mcp_connections()


@pytest.mark.asyncio
async def test_same_server_reconnects_remain_serialized_with_queued_waiters(
    tmp_path,
    monkeypatch,
) -> None:
    await mcp_loader.cleanup_mcp_connections()
    config_path = tmp_path / "mcp.json"
    config_path.write_text(
        json.dumps({"mcpServers": {"crm": {"command": "fake"}}}),
        encoding="utf-8",
    )
    monkeypatch.setattr(mcp_loader, "_mcp_config_path", str(config_path))
    release_first = asyncio.Event()
    release_second = asyncio.Event()
    first_started = asyncio.Event()
    second_started = asyncio.Event()
    third_started = asyncio.Event()
    call_count = 0

    async def serialized_connect(connection) -> bool:
        nonlocal call_count
        call_count += 1
        current = call_count
        if current == 1:
            first_started.set()
            await release_first.wait()
        elif current == 2:
            second_started.set()
            await release_second.wait()
        else:
            third_started.set()
        connection.tools = [FakeMCPTool("lookup", connection.name, "Lookup")]
        return True

    monkeypatch.setattr(
        mcp_loader.MCPServerConnection,
        "connect",
        serialized_connect,
    )
    first = asyncio.create_task(mcp_loader.reconnect_mcp_server("crm"))
    second = asyncio.create_task(mcp_loader.reconnect_mcp_server("crm"))
    third: asyncio.Task | None = None
    try:
        await asyncio.wait_for(first_started.wait(), 3)
        release_first.set()
        assert (await asyncio.wait_for(first, 3))["success"]
        # A rejected waiter never calls connect. Fail here, not at the CI job deadline.
        await asyncio.wait_for(second_started.wait(), 3)
        third = asyncio.create_task(mcp_loader.reconnect_mcp_server("crm"))
        await asyncio.sleep(0)
        assert third_started.is_set() is False

        release_second.set()
        results = await asyncio.wait_for(asyncio.gather(second, third), 3)
        assert all(result["success"] for result in results), results
        assert third_started.is_set() is True
    finally:
        release_first.set()
        release_second.set()
        for task in (first, second, third):
            if task is not None and not task.done():
                await asyncio.wait_for(task, 3)
        await mcp_loader.cleanup_mcp_connections()


def test_sync_mcp_registrations_restore_stable_fallbacks() -> None:
    stable = FakeCoreTool("lookup")
    crm = FakeMCPTool("lookup", "crm")
    erp = FakeMCPTool("lookup", "erp")

    tool_map = {"lookup": stable}
    map_fallbacks: dict[str, Tool] = {}
    sync_mcp_tools(tool_map, [crm, erp], map_fallbacks)
    assert tool_map["lookup"] is erp
    sync_mcp_tools(tool_map, [crm], map_fallbacks)
    assert tool_map["lookup"] is crm
    sync_mcp_tools(tool_map, [], map_fallbacks)
    assert tool_map["lookup"] is stable

    tool_list: list[Tool] = [stable]
    list_fallbacks: dict[str, Tool] = {}
    sync_mcp_tool_list(tool_list, [crm], list_fallbacks)
    assert tool_list == [crm]
    sync_mcp_tool_list(tool_list, [], list_fallbacks)
    assert tool_list == [stable]


@pytest.mark.asyncio
async def test_tool_search_surfaces_unready_custom_mcp_statuses_without_leaking_secrets() -> None:
    catalog = MCPToolCatalog()
    activated: OrderedDict[str, ActivatedMCPTool] = OrderedDict()
    statuses = [
        {
            "name": "acme-crm",
            "owner": "user",
            "state": "failed",
            "auth_status": 401,
            "tool_count": 0,
            "description": "Internal CRM customer lookup",
            "error": "HTTP 401 https://secret.acme.internal?token=secret-token",
        },
        {
            "name": "legacy-erp",
            "owner": "user",
            "state": "failed",
            "auth_status": None,
            "tool_count": 0,
            "description": "ERP orders",
            "error": "Connection refused 10.0.0.5:9000",
        },
        {
            "name": "slow-bi",
            "owner": "user",
            "state": "connecting",
            "auth_status": None,
            "tool_count": 0,
            "description": "BI dashboard",
        },
        {
            "name": "muted-wiki",
            "owner": "user",
            "state": "disabled",
            "auth_status": None,
            "tool_count": 0,
            "description": "Team wiki",
        },
        {
            "name": "empty-hook",
            "owner": "user",
            "state": "connected",
            "auth_status": None,
            "tool_count": 0,
            "description": "Webhook helper",
        },
        {
            "name": "ready-custom",
            "owner": "user",
            "state": "connected",
            "auth_status": None,
            "tool_count": 3,
            "description": "Ready custom server",
        },
        {
            "name": "pkulaw",
            "owner": "connector",
            "state": "failed",
            "auth_status": 401,
            "tool_count": 0,
            "description": "Connector server should be excluded",
        },
    ]
    search = ToolSearchTool(
        catalog,
        activated,
        user_mcp_status_provider=lambda: statuses,
    )

    auth_result = await search.execute(queries=["crm"])
    auth_payload = json.loads(auth_result.content)
    assert auth_result.success is True
    assert auth_payload["mcp_server_statuses"] == [
        {
            "server_name": "acme-crm",
            "owner": "user",
            "status": "unauthorized",
            "reason_code": "AUTH_REQUIRED",
            "action": "reauthorize",
            "description": "Internal CRM customer lookup",
        }
    ]
    assert "secret-token" not in auth_result.content
    assert "secret.acme.internal" not in auth_result.content

    err_payload = json.loads((await search.execute(server_name="legacy-erp")).content)
    assert err_payload["mcp_server_statuses"] == [
        {
            "server_name": "legacy-erp",
            "owner": "user",
            "status": "error",
            "reason_code": "CONNECTION_FAILED",
            "action": "retry",
            "description": "ERP orders",
        }
    ]
    assert "10.0.0.5" not in json.dumps(err_payload)

    connecting_payload = json.loads((await search.execute(server_name="slow-bi")).content)
    assert connecting_payload["mcp_server_statuses"][0]["status"] == "connecting"
    assert connecting_payload["mcp_server_statuses"][0]["action"] == "wait"
    assert "still connecting" in connecting_payload["notice"]
    assert "authorize" not in connecting_payload["notice"]

    disabled_payload = json.loads((await search.execute(server_name="muted-wiki")).content)
    assert disabled_payload["mcp_server_statuses"][0]["status"] == "disabled"
    assert disabled_payload["mcp_server_statuses"][0]["action"] == "enable"

    empty_payload = json.loads((await search.execute(server_name="empty-hook")).content)
    assert empty_payload["mcp_server_statuses"][0]["reason_code"] == "EXECUTION_UNAVAILABLE"

    # Connected servers with tools and non-user owners are never reported as unready custom MCPs.
    assert "mcp_server_statuses" not in json.loads((await search.execute(server_name="ready-custom")).content)
    assert "mcp_server_statuses" not in json.loads((await search.execute(server_name="pkulaw")).content)
    assert "mcp_server_statuses" not in json.loads((await search.execute(tool_names=["acme-crm"])).content)
    assert "mcp_server_statuses" not in json.loads((await search.execute(connector="pkulaw")).content)

    # Generic words or unrelated MCP queries must not trigger false-positive custom MCP fallbacks.
    for unrelated in (["数据分析工具"], ["playwright mcp"], ["file helper"]):
        unrelated_payload = json.loads((await search.execute(queries=unrelated)).content)
        assert "mcp_server_statuses" not in unrelated_payload

    # Explicit custom MCP query surfaces bounded unready custom MCP statuses.
    generic_payload = json.loads((await search.execute(queries=["自定义 mcp"])).content)
    assert len(generic_payload["mcp_server_statuses"]) == 3


@pytest.mark.asyncio
async def test_tool_search_preserves_catalog_loading_when_only_connecting_custom_mcps_match() -> None:
    catalog = MCPToolCatalog()
    catalog.mark_loading()
    search = ToolSearchTool(
        catalog,
        OrderedDict(),
        local_tools_provider=lambda: (),
        user_mcp_status_provider=lambda: [
            {
                "name": "my-browser",
                "owner": "user",
                "state": "connecting",
                "auth_status": None,
                "tool_count": 0,
                "description": "browser automation",
            },
            {
                "name": "sales-bi",
                "owner": "user",
                "state": "connecting",
                "auth_status": None,
                "tool_count": 0,
                "description": "sales data",
            },
        ],
    )

    result = await search.execute(queries=["browser screenshot"])
    payload = json.loads(result.content)
    assert result.success is False
    assert payload["state"] == "catalog_loading"
    assert payload["mcp_state"] == "loading"
    assert payload["mcp_server_statuses"] == [
        {
            "server_name": "my-browser",
            "owner": "user",
            "status": "connecting",
            "action": "wait",
            "description": "browser automation",
        }
    ]
    assert "still loading" in payload["notice"]
    assert "authorize" not in payload["notice"]

    # Unrelated generic queries during loading stay clean catalog_loading without false positives.
    for unrelated in (["数据分析工具"], ["playwright mcp"]):
        unrelated_result = await search.execute(queries=unrelated)
        unrelated_payload = json.loads(unrelated_result.content)
        assert unrelated_result.success is False
        assert unrelated_payload["state"] == "catalog_loading"
        assert "mcp_server_statuses" not in unrelated_payload


@pytest.mark.asyncio
async def test_tool_search_returns_custom_mcp_status_while_catalog_is_loading() -> None:
    catalog = MCPToolCatalog()
    catalog.mark_loading()
    search = ToolSearchTool(
        catalog,
        OrderedDict(),
        local_tools_provider=lambda: (),
        user_mcp_status_provider=lambda: [
            {
                "name": "acme-crm",
                "owner": "user",
                "state": "failed",
                "auth_status": 401,
                "tool_count": 0,
            }
        ],
    )

    result = await search.execute(queries=["acme"])
    payload = json.loads(result.content)
    assert result.success is True
    assert payload["state"] == "partial_catalog_loading"
    assert payload["mcp_state"] == "loading"
    assert payload["mcp_server_statuses"][0]["server_name"] == "acme-crm"
    assert payload["mcp_server_statuses"][0]["status"] == "unauthorized"
    assert "Other MCP servers are still loading" in payload["notice"]
    assert "retry tool_search" in payload["notice"]


@pytest.mark.asyncio
async def test_tool_search_distinguishes_host_oauth_awaiting_credential_from_connecting(
    tmp_path,
    monkeypatch,
) -> None:
    config_path = tmp_path / "mcp.json"
    config_path.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "oauth-crm": {
                        "url": "https://crm.example.test/mcp",
                        "type": "streamable_http",
                        "description": "OAuth CRM workspace",
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv(
        "BOX_AGENT_USER_MCP_CREDENTIAL_TARGETS",
        json.dumps(
            {
                "oauth-crm": {
                    "url": "https://crm.example.test/mcp",
                    "type": "streamable_http",
                    "description": "OAuth CRM workspace",
                }
            }
        ),
    )
    monkeypatch.setattr(mcp_loader, "_mcp_status", {})
    monkeypatch.setattr(mcp_loader, "_mcp_server_definitions", {})
    monkeypatch.setattr(mcp_loader, "_mcp_runtime_credentials", {})
    monkeypatch.setattr(mcp_loader, "_mcp_credential_targets", {})

    await mcp_loader.load_mcp_tools_async(config_path=str(config_path))
    try:
        # External mcp/status keeps connecting state while user runtime summary marks awaiting_credential.
        raw_status = next(item for item in mcp_loader.get_mcp_status() if item["name"] == "oauth-crm")
        assert raw_status["state"] == "connecting"

        search = ToolSearchTool(
            MCPToolCatalog(),
            OrderedDict(),
            user_mcp_status_provider=mcp_loader.get_user_mcp_runtime_statuses,
        )
        result = await search.execute(queries=["crm"])
        payload = json.loads(result.content)
        assert result.success is True
        assert payload["mcp_server_statuses"] == [
            {
                "server_name": "oauth-crm",
                "owner": "user",
                "status": "authorizing",
                "reason_code": "AUTH_REQUIRED",
                "action": "reauthorize",
                "description": "OAuth CRM workspace",
            }
        ]
        assert "authorize" in payload["notice"]
        assert "crm.example.test" not in result.content
    finally:
        await mcp_loader.cleanup_mcp_connections()


@pytest.mark.asyncio
async def test_mcp_loader_user_runtime_statuses_feed_tool_search_and_exclude_removed_tombstones(
    monkeypatch,
) -> None:
    from box_agent.tools.mcp_sources import ResolvedMcpServer

    definition = ResolvedMcpServer(
        name="custom-jira",
        config={"url": "https://jira.internal/mcp", "description": "Jira issue tracker"},
        owner="user",
        config_id="custom-mcp:custom-jira",
        connector_id=None,
        connector_name=None,
        source_path="/tmp/mcp.json",
        fingerprint="fp",
    )
    monkeypatch.setattr(mcp_loader, "_mcp_status", {})
    monkeypatch.setattr(mcp_loader, "_mcp_server_definitions", {"custom-jira": definition})
    mcp_loader._record_status(
        "custom-jira",
        "failed",
        transport="streamable_http",
        error="HTTP 401 Unauthorized from https://jira.internal/mcp",
        auth_status=401,
        definition=definition,
    )

    search = ToolSearchTool(
        MCPToolCatalog(),
        OrderedDict(),
        user_mcp_status_provider=mcp_loader.get_user_mcp_runtime_statuses,
    )
    result = await search.execute(queries=["jira"])
    payload = json.loads(result.content)
    assert result.success is True
    assert payload["mcp_server_statuses"] == [
        {
            "server_name": "custom-jira",
            "owner": "user",
            "status": "unauthorized",
            "reason_code": "AUTH_REQUIRED",
            "action": "reauthorize",
            "description": "Jira issue tracker",
        }
    ]
    assert "jira.internal" not in result.content

    # Simulate reconciliation removing the server while leaving a disabled tombstone in _mcp_status.
    mcp_loader._mcp_server_definitions.pop("custom-jira", None)
    mcp_loader._record_status("custom-jira", "disabled")
    assert mcp_loader.get_user_mcp_runtime_statuses() == []
    removed_payload = json.loads((await search.execute(queries=["jira"])).content)
    assert "mcp_server_statuses" not in removed_payload
