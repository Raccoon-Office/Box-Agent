"""Expose execution resources and test-profile facts to the browser."""

import asyncio
import platform
from pathlib import Path

import yaml
from starlette.exceptions import HTTPException

from ..config import AgentConfig, Config, LLMConfig, ToolsConfig
from ..tools.base import Tool
from . import model
from .execution import PreparedTurn, Session
from .workspace import desktop_path


def config_for(auth: Path | None, name: str) -> Config:
    """Use only tool preferences from the explicitly selected test profile."""
    if not auth or not model.authenticated(auth):
        raise ValueError("需要专用的测试环境配置。")
    raw = yaml.safe_load(auth.with_name("config.yaml").read_text(encoding="utf-8-sig"))
    if not isinstance(raw, dict) or str(raw.get("api_base", "")).rstrip("/") != model.TEST_GATEWAY:
        raise ValueError("需要专用的测试环境配置。")
    source = raw.get("tools") or {}
    if not isinstance(source, dict):
        raise ValueError("工具配置无效。")
    limits = raw.get("tool_limits", {})
    if isinstance(limits, dict) and isinstance(limits.get("general"), dict):
        for key in ("max_tool_calls", "final_summary_after_calls"):
            limits["general"].pop(key, None)
    return Config(
        llm=LLMConfig(provider="openai", model=name, api_base=model.TEST_GATEWAY, **{
            key: raw[key] for key in ("context_window", "max_output_tokens") if key in raw
        }),
        agent=AgentConfig(**{key: raw[key] for key in (
            "enable_memory", "enable_memory_extraction", "tool_interface_version", "sub_agent_token_limit",
        ) if key in raw}),
        tools=ToolsConfig(**{key: source[key] for key in (
            "enable_file_tools", "enable_bash", "enable_todo", "enable_sub_agent",
            "enable_skills", "enable_mcp", "bash_default_timeout_seconds", "bash_max_timeout_seconds",
            "on_demand_tool_exposure", "mcp",
        ) if key in source}),
        tool_limits=limits,
    )


def describe(tools: dict[str, Tool], config: Config, loader) -> dict:
    """Only export enabled Skill instructions, public tool schemas and runtime facts."""
    skills = None
    if loader is not None:
        skills = [
            {**{key: getattr(skill, key) for key in (
                "name", "description", "content", "version", "source", "owner_id", "allowed_tools",
                "keywords", "required_skills", "related_skills", "capabilities", "broken", "broken_reason",
            )}, "skill_path": str(skill.skill_path) if skill.skill_path else None,
             "metadata": {"user_visible": skill.user_visible, "allow_override": skill.allow_override}}
            for skill in loader.loaded_skills.values()
        ]
    return {
        "tools": [
            {"name": t.name, "description": t.description, "parameters": t.parameters,
             "aliases": list(t.aliases), "endsTurnOnSuccess": bool(t.ends_turn_on_success),
             **({"isMcp": True, "serverName": t.server_name, "mcpToolId": t.mcp_tool_id,
                 "mcp": {key: getattr(t, key) for key in (
                     "remote_name", "mcp_connector_id", "mcp_connector_name", "mcp_always_load", "mcp_search_description",
                 ) if hasattr(t, key)}}
                if getattr(t, "mcp_tool_id", None) else {})}
            for t in tools.values()
        ],
        "skills": skills,
        "platform": platform.system(), "shellName": getattr(tools.get("bash"), "shell_name", None),
        "home": str(Path.home()), "desktop": str(desktop_path()),
        "contextWindow": config.llm.context_window, "maxOutputTokens": config.llm.max_output_tokens,
        "enableMemory": config.agent.enable_memory, "enableMemoryExtraction": config.agent.enable_memory_extraction,
        "toolInterfaceVersion": config.agent.tool_interface_version,
        "subAgentTokenLimit": config.agent.sub_agent_token_limit,
        "enableMcp": config.tools.enable_mcp,
        "deferredMcpLoadingEnabled": config.tools.mcp.deferred_loading_enabled,
        "enableSubAgent": config.tools.enable_sub_agent, "enableTodo": config.tools.enable_todo,
        "onDemandToolExposure": config.tools.on_demand_tool_exposure,
        "toolLimits": config.tool_limits.model_dump(mode="json"),
    }


class BrowserBackend:
    def __init__(self, auth: Path | None, fallback: str, bash: Path | None, web: Path):
        self.auth = auth
        self.fallback = fallback
        self.bash = bash
        self.protected = (web, auth.parent) if auth else (web,)
        self.sessions: dict[tuple[Path, str], Session] = {}
        self.prepared: dict[str, PreparedTurn] = {}
        self._capability_lock = asyncio.Lock()
        self.caps = None

    async def prepare(self, root: Path, data: dict) -> dict:
        from .capabilities import prepare_capabilities

        session = self.sessions.get((root, data["sessionId"]))
        if session and data["turnId"] in session.turns:
            raise HTTPException(409, "同一轮次不能重复准备。")
        selection = await model.validate_selection(self.auth, self.fallback, data)
        config = await asyncio.to_thread(config_for, self.auth, selection["model"])
        # A disconnected page can leave a prepared turn behind. BrowserHost
        # only admits replacement once this session's operations have drained.
        await self.finish(data["sessionId"])
        async with self._capability_lock:
            if self.caps is None:
                self.caps = await prepare_capabilities(root, config)
        if session is None:
            session = self.sessions[root, data["sessionId"]] = Session()
        turn = PreparedTurn(root, session, data, selection)
        try:
            if self.auth:
                turn.client = model.create_client(self.auth, selection)
            runtime = await asyncio.to_thread(turn.register, config, self.caps, self.bash, self.protected)
            result = await asyncio.to_thread(describe, turn.tools, config, self.caps.skill_loader)
            result["runtimeFacts"] = {
                name: {"status": item.status, "provider": item.provider}
                for name, item in runtime.runtimes.items() if name in ("python", "node")
            }
        except BaseException:
            await turn.close()
            raise
        self.prepared[turn.session_id] = turn
        session.turns.append(turn.turn_id)
        return result

    def resolve(self, data: dict) -> PreparedTurn:
        turn = self.prepared.get(data["sessionId"])
        if not turn or not turn.matches(data):
            raise HTTPException(409, "当前请求与已准备的会话或模型不一致。")
        return turn

    async def finish(self, sid: str, turn_id: str | None = None) -> None:
        turn = self.prepared.get(sid)
        if turn and (turn_id is None or turn.turn_id == turn_id):
            del self.prepared[sid]
            await turn.close()

    async def release(self, root: Path, sid: str) -> None:
        await self.finish(sid)
        session = self.sessions.pop((root, sid), None)
        if session:
            await session.close()

    async def close(self) -> None:
        for root, sid in list(self.sessions):
            await self.release(root, sid)
        if self.caps:
            caps, self.caps = self.caps, None
            await caps.close()
