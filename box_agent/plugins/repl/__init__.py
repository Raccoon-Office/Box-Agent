"""Optional session-owned REPL with a lightweight run context binding."""
from __future__ import annotations

import os
import sys

from box_agent.plugins.builtins import AgentRunBindingPort
from box_agent.plugins.descriptors import PluginDescriptor, PluginScope
from .config import ReplConfig


def prepare_repl(resources, *, permission_mode: str | None, cua_service=None, require_browser_repl: bool = False):
    config = ReplConfig.model_validate(resources.context.config.plugins.get("repl", {}))
    if sys.platform != "darwin" or not config.trusted_local_code:
        return
    if require_browser_repl:
        resources.state["require_browser_repl"] = True
    from .worker_sandbox import sandbox_available
    from .runtime import ReplRuntime, resolve_node
    from .tools import create_tools

    try:
        node = resolve_node(config.node_path)
    except (ValueError, OSError) as exc:
        resources.context.emit("repl.unavailable", reason="node_unavailable", detail=str(exc))
        resources.state["repl_unavailable_notice"] = (
            "Computer Use and Browser REPL tools are unavailable in this session because "
            "a usable Node.js executable could not be found. Check the host's Node runtime configuration."
        )
        return

    sandboxed = permission_mode != "full_access"
    if sandboxed and not sandbox_available():
        resources.context.emit("repl.unavailable", reason="sandbox_unavailable")
        resources.state["repl_unavailable_notice"] = (
            "GUI REPL tools are unavailable in this session because the macOS worker sandbox is missing."
        )
        return

    capabilities = ["browser"]
    cua_permitted = permission_mode in {"unrestricted_filesystem", "full_access"}
    recovery_only = (cua_permitted and cua_service is not None and not cua_service.config.enabled
                     and os.environ.get("BOX_AGENT_CUA_RECOVERY_AVAILABLE") == "1")
    if cua_permitted and cua_service is not None and cua_service.config.enabled:
        capabilities.append("cua")
    else:
        cua_service = None
    runtime = ReplRuntime(node=node, workspace=resources.context.workspace,
                          cua_service=cua_service, sandboxed=sandboxed)
    resources.tools.extend(create_tools(runtime, capabilities=capabilities))
    if recovery_only:
        from .tools import ReplTool
        resources.tools.append(ReplTool(runtime, "cua"))
    resources.cleanup.push_async_callback(runtime.close)


class RunBinding:
    def __init__(self, run):
        self.run = run
        self.runtimes = []

    def install_agent(self, agent):
        from .tools import ReplTool
        from .policy import model_tool_filter
        for tool in agent.tools.values():
            if isinstance(tool, ReplTool) and tool.runtime not in self.runtimes:
                runtime = tool.runtime
                runtime.agent, runtime.turn_text = agent, self.run.options.current_turn_text
                self.runtimes.append(runtime)
        # Prepared calls and restored refs must follow the current session's entrypoint.
        plugins = self.run.session.config.plugins
        server = (plugins.get("cua") or {}).get("server_name", "computer-use")
        allowed = model_tool_filter(
            agent.tools.values(), cua_server=server,
            require_browser_repl=getattr(agent, "require_browser_repl", False),
        )
        exposure = getattr(agent, "mcp_tool_exposure", None)
        if exposure is not None:
            exposure.model_tool_filter = allowed
        search = agent.tools.get("tool_search")
        if search is not None:
            search.model_tool_filter = allowed

    def close(self):
        for runtime in self.runtimes:
            runtime.agent = None
            runtime.turn_text = None
        self.runtimes.clear()


def plugin_descriptors():
    return (PluginDescriptor(
        "run.repl", "1.0.0", (AgentRunBindingPort,), scope=PluginScope.RUN,
        dependencies=("run.services",), context_factory=lambda ctx: RunBinding(ctx.context),
        disposer=lambda binding: binding.close(),
    ),)
