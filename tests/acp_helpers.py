"""Expand state-test fixtures into the SDK's keyword-based adapter API.

Wire tests use actual JSON-RPC and schema validation; this helper only keeps
the existing reusable namespace fixtures useful for business-state assertions.
"""

from types import SimpleNamespace

from acp.schema import ClientCapabilities
from pydantic import BaseModel

from box_agent.acp.wire_fields import _translate


async def initialize_display_host(agent):
    """Opt in before exercising the extended desktop event contract."""
    await agent.initialize(1, client_capabilities=ClientCapabilities(
        field_meta={"boxAgentDisplayUpdates": {"version": 1}},
    ))


def acp_params(params):
    values = params.model_dump() if isinstance(params, BaseModel) else vars(params).copy()
    meta = dict(values.pop("field_meta", None) or {})
    meta.pop("session_id", None)
    if "prompt" in values:
        # Old unit fixtures used bare text dictionaries / namespace blocks.
        # Public methods now receive schema-validated ContentBlocks from SDK.
        blocks = [vars(block) if isinstance(block, SimpleNamespace) else block
                  for block in values["prompt"]]
        values["prompt"] = [dict(block, type="text")
                            if isinstance(block, dict) and "type" not in block and "text" in block
                            else block for block in blocks]
    names = {
        "sessionId": "session_id", "protocolVersion": "protocol_version",
        "mcpServers": "mcp_servers", "clientCapabilities": "client_capabilities",
        "clientInfo": "client_info",
    }
    return {names.get(key, key): value for key, value in values.items()} | _translate(meta, "request", encode=True)


async def resume_created_session(host, handle, **params):
    """Resume a saved handle and expose it alongside the returned binding metadata."""
    from acp.schema import NewSessionResponse

    response = await host.resume_session(session_id=handle, **params)
    return NewSessionResponse(session_id=handle, **response.model_dump(exclude_none=True))
