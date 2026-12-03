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
            "Computer Use REPL and Browser REPL tools are unavailable in this session because "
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
    recovery_only = (cua_service is not None and not cua_service.config.enabled
                     and os.environ.get("BOX_AGENT_CUA_RECOVERY_AVAILABLE") == "1")
    if cua_service is not None and cua_service.config.enabled:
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
        self._agent = None
        self._original_run_events = None
        self._had_run_events = False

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
        # Bind at the run boundary, not on shared MCPTool instances. New tasks
        # inherit the policy without leaking it into another session or turn.
        if self._agent is None and callable(getattr(agent, "run_events", None)):
            from box_agent.tools.browser_intent import BrowserToolIntentPolicy
            original = agent.run_events
            self._had_run_events = "run_events" in vars(agent)
            self._original_run_events = vars(agent).get("run_events")
            self._agent = agent

            def bound_run_events(*args, **kwargs):
                policy = BrowserToolIntentPolicy.for_turn(
                    current_turn_text=self.run.options.current_turn_text, messages=agent.messages,
                )
                return _BrowserIntentEvents(original(*args, **kwargs), policy)

            agent.run_events = bound_run_events

    def close(self):
        if self._agent is not None:
            if self._had_run_events:
                self._agent.run_events = self._original_run_events
            else:
                del self._agent.run_events
            self._agent = None
        for runtime in self.runtimes:
            runtime.agent = None
            runtime.turn_text = None
        self.runtimes.clear()


class _BrowserIntentEvents:
    """Bind per pull so anext and aclose can safely run in different tasks."""

    def __init__(self, events, policy):
        self.events = events.__aiter__()
        self.policy = policy

    def __aiter__(self):
        return self

    async def __anext__(self):
        from box_agent.tools.browser_intent import bind_browser_intent
        with bind_browser_intent(self.policy):
            return await self.events.__anext__()

    async def aclose(self):
        from box_agent.tools.browser_intent import bind_browser_intent
        if close := getattr(self.events, "aclose", None):
            with bind_browser_intent(self.policy):
                await close()


def plugin_descriptors():
    return (PluginDescriptor(
        "run.repl", "1.0.0", (AgentRunBindingPort,), scope=PluginScope.RUN,
        dependencies=("run.services",), context_factory=lambda ctx: RunBinding(ctx.context),
        disposer=lambda binding: binding.close(),
    ),)
