"""Prepare model, discovery and prompt resources independently of tool execution."""

import asyncio
from pathlib import Path

import yaml
from starlette.exceptions import HTTPException

from ..config import AgentConfig, Config, LLMConfig, ToolsConfig
from ..tools.base import Tool, ToolResult
from ..tools.sub_agent_capabilities import DEFAULT_READ_TOOL_NAMES
from . import model
from .execution import PreparedTurn, Session
from .prompt import build_browser_prompt, desktop_path


def config_for(auth: Path | None, name: str) -> Config:
    """Use only tool preferences from the explicitly selected test profile."""
    settings = {}
    if auth and auth.with_name("config.yaml").exists():
        raw = yaml.safe_load(auth.with_name("config.yaml").read_text(encoding="utf-8-sig"))
        if not isinstance(raw, dict) or str(raw.get("api_base", "")).rstrip("/") != model.TEST_GATEWAY:
            raise ValueError("需要专用的测试环境配置。")
        source = raw.get("tools") or {}
        settings = {key: source[key] for key in (
            "enable_file_tools", "enable_bash", "enable_todo", "enable_sub_agent",
            "enable_skills", "enable_mcp", "bash_default_timeout_seconds", "bash_max_timeout_seconds",
        ) if key in source}
    return Config(
        llm=LLMConfig(provider="openai", model=name, api_base=model.TEST_GATEWAY),
        agent=AgentConfig(enable_memory=False, enable_memory_extraction=False),
        tools=ToolsConfig(**settings),
    )


class BrowserSubAgent(Tool):
    """Schema shared by the model and the Worker's foreground-only dispatcher."""

    name = "sub_agent"
    description = (
        "Delegate one self-contained foreground task to an isolated child. "
        "The parent is responsible for verification, synthesis and final delivery."
    )

    def __init__(self, native: Tool, tools: dict[str, Tool]):
        props = native.parameters["properties"]
        visible = sorted((DEFAULT_READ_TOOL_NAMES | {"bash", "inspect_images"}).intersection(
            name for name, tool in tools.items() if not getattr(tool, "mcp_tool_id", None)
        ))
        self._fields = {key: props[key] for key in ("title", "task", "budget", "files", "required_tools")}
        self._fields["files"]["description"] = "Known local text files to read. Requires read_file."
        self._fields["required_tools"]["description"] = (
            "Exact tool names. Defaults to available read/search tools. "
            "Bash and image inspection require explicit selection."
        )
        self._fields["required_tools"]["items"] = {"type": "string", **({"enum": visible} if visible else {})}

    @property
    def parameters(self) -> dict:
        return {"type": "object", "required": ["task"], "properties": self._fields,
                "additionalProperties": False}

    async def execute(self, **kwargs) -> ToolResult:
        return ToolResult(success=False, error="子任务只能由浏览器调度。")


def describe(tools: dict[str, Tool], config: Config, runtime) -> dict:
    if "sub_agent" in tools:
        tools["sub_agent"] = BrowserSubAgent(tools["sub_agent"], tools)
    return {
        "tools": [
            {"name": t.name, "description": t.description, "parameters": t.parameters,
             "aliases": list(t.aliases), "endsTurnOnSuccess": bool(t.ends_turn_on_success),
             **({"isMcp": True} if getattr(t, "mcp_tool_id", None) else {})}
            for t in tools.values()
        ],
        "systemPrompt": build_browser_prompt(tools, config, runtime=runtime),
        "home": str(Path.home()), "desktop": str(desktop_path()),
    }


class BrowserBackend:
    def __init__(self, auth: Path | None, fallback: str, bash: Path | None, web: Path):
        self.auth = auth
        self.fallback = fallback
        self.bash = bash
        self.protected = (web, auth.parent) if auth else (web,)
        self.sessions: dict[tuple[Path, str], Session] = {}
        self.current: PreparedTurn | None = None
        self.caps = None

    async def prepare(self, root: Path, data: dict) -> dict:
        from .capabilities import prepare_capabilities

        session = self.sessions.get((root, data["sessionId"]))
        if session and data["turnId"] in session.turns:
            raise HTTPException(409, "同一轮次不能重复准备。")
        selection = await model.validate_selection(self.auth, self.fallback, data)
        config = await asyncio.to_thread(config_for, self.auth, selection["model"])
        await self.finish()
        if self.caps is None:
            self.caps = await prepare_capabilities(root, config)
        if session is None:
            session = self.sessions[root, data["sessionId"]] = Session()
        turn = PreparedTurn(root, session, data, selection)
        try:
            if self.auth:
                turn.client = model.create_client(self.auth, selection)
            runtime = await asyncio.to_thread(turn.register, config, self.caps, self.bash, self.protected)
            result = await asyncio.to_thread(describe, turn.tools, config, runtime)
        except BaseException:
            await turn.close()
            raise
        self.current = turn
        session.turns.append(turn.turn_id)
        return result

    def resolve(self, data: dict) -> PreparedTurn:
        if not self.current or not self.current.matches(data):
            raise HTTPException(409, "当前请求与已准备的会话或模型不一致。")
        return self.current

    async def finish(self) -> None:
        if self.current:
            turn, self.current = self.current, None
            await turn.close()

    async def release(self, root: Path, sid: str) -> None:
        if self.current and self.current.session_id == sid:
            await self.finish()
        session = self.sessions.pop((root, sid), None)
        if session:
            await session.close()

    async def close(self) -> None:
        await self.finish()
        for root, sid in list(self.sessions):
            await self.release(root, sid)
        if self.caps:
            caps, self.caps = self.caps, None
            await caps.close()
