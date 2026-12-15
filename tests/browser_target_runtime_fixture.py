"""Opt-in ACP process with a deterministic model and no real browser or network."""
import asyncio
import json

from mcp.types import CallToolResult, TextContent

from box_agent.schema import StreamEvent
from box_agent.tools.mcp_loader import MCPTool
from tests import desktop_runtime_fixture as desktop


TAB = "dddddddd-aaaa-4444-9999-000000000001:17"
install_base_fixture = desktop.install_fixture


def install_fixture(acp, root):
    install_base_fixture(acp, root)

    class Gateway:
        async def call_tool(self, name, arguments, **kwargs):
            mode = desktop.scenario.get()
            desktop.record_lifecycle("browser_dispatch", scenario=mode, arguments=arguments)
            if mode == "browser_stall":
                (root / "browser-started").touch()
                while not (root / "release-browser").exists():
                    await asyncio.sleep(0.01)
            if mode == "browser_reject":
                return CallToolResult(isError=True, content=[TextContent(type="text", text="tab_mismatch")])
            return CallToolResult(content=[TextContent(type="text", text=json.dumps({
                "ok": True, "source": "browser_connector",
                "data": {"tabBinding": TAB, "elements": []},
            }))])

    class BrowserLLM(desktop.FixtureLLM):
        async def generate_stream(self, messages, tools=None, **kwargs):
            mode = desktop.scenario.get()
            last_user = max(i for i, message in enumerate(messages)
                            if message.role == "user" and message.source == "user")
            results = [m for m in messages[last_user + 1:] if m.role == "tool"]
            if mode in {"browser_seed", "browser_stall", "browser_reject"} and not results:
                yield StreamEvent(type="finish", finish_reason="tool_use", tool_calls=[
                    desktop.call("user_browser_snapshot", {}, len(messages)),
                ])
            else:
                outcome = "tab_mismatch" if any("tab_mismatch" in str(m.content) for m in results) else "reply"
                yield StreamEvent(type="text", delta=f"browser-fixture:{mode}:{outcome}")
                yield StreamEvent(type="finish", finish_reason="stop")

    async def tools(*args, **kwargs):
        snapshot = MCPTool("user_browser_snapshot", "Synthetic current-page snapshot", {
            "type": "object", "properties": {"expected_tab": {"type": "string"}},
            "additionalProperties": False,
        }, Gateway(), server_name="browser-gateway", always_load=True, execute_timeout=30)
        return [snapshot], None, None, None

    acp.LLMClient = BrowserLLM
    acp.initialize_base_tools = tools


def main():
    desktop.install_fixture = install_fixture
    agent_config = desktop.AgentConfig

    def config(*args, **kwargs):
        return agent_config(*args, **kwargs, tool_interface_version=1)

    desktop.AgentConfig = config
    desktop.main()


if __name__ == "__main__":
    main()
