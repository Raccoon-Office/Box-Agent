"""ACP v1 session management support missing from the pinned 0.12.1 SDK."""

from typing import Any

from acp import InitializeResponse
from acp.agent.connection import AgentSideConnection
from acp.router import Route
from acp.schema import AgentCapabilities, DeleteSessionRequest, SessionCapabilities
from pydantic import BaseModel, Field


# Pydantic serializes nested models according to their annotated types.
class TitleSessionCapabilities(SessionCapabilities):
    title: dict[str, Any]


class TitleAgentCapabilities(AgentCapabilities):
    session_capabilities: TitleSessionCapabilities = Field(alias="sessionCapabilities")


class TitleInitializeResponse(InitializeResponse):
    agent_capabilities: TitleAgentCapabilities = Field(alias="agentCapabilities")


class SetSessionTitleRequest(BaseModel):
    session_id: str = Field(alias="sessionId")
    title: str


def register_session_routes(connection: AgentSideConnection, agent) -> None:
    async def set_title(params):
        # Do not flatten untrusted _meta onto the standard sessionId/title.
        request = SetSessionTitleRequest.model_validate(params)
        return await agent.set_session_title(request.session_id, request.title)

    async def delete(params):
        request = DeleteSessionRequest.model_validate(params)
        return await agent.delete_session(request.session_id)

    # on_connect runs before the receive loop starts. Keep this hook local to
    # this connection, like request_state.release_received_frames.
    router = connection._conn._handler
    router.add_route(Route(method="session/set_title", func=set_title, kind="request"))
    router.add_route(Route(method="session/delete", func=delete, kind="request"))
