"""Opt-in deterministic ACP server for a development desktop, never a release entry."""

from tests.acp_helpers import acp_params
from acp.schema import SessionNotification

import asyncio
from contextvars import ContextVar
import json
from importlib.metadata import version
import os
from pathlib import Path
import re

from box_agent.agent_service import AgentService
from box_agent.api import RunDeliveryOptions
from box_agent.config import AgentConfig, Config, LLMConfig, ToolsConfig
from box_agent.llm.token_meter import record_usage
from box_agent.schema import FunctionCall, LLMResponse, StreamEvent, TokenUsage, ToolCall
from box_agent.tools.base import Tool, ToolResult
from box_agent.tools.delegated_budget import DelegatedBudget, bind_budgets, current_budgets
from box_agent.tools.engine.execution import invoke_tool_once
from box_agent.tools.jobs import default_job_registry


scenario = ContextVar("desktop_test_scenario", default="normal")
executions = ContextVar("desktop_test_executions", default=None)


def record_lifecycle(event, **details):
    root = Path(os.environ["BOX_AGENT_DESKTOP_TEST_ROOT"])
    with (root / "lifecycle.jsonl").open("a", encoding="utf-8") as output:
        output.write(json.dumps({"event": event, **details}) + "\n")


class CountTool(Tool):
    name = "fixture_count"
    description = "Record a synthetic test execution; no external side effects."
    parallel_safe = True
    parameters = {"type": "object", "properties": {"n": {"type": "integer"}}, "required": ["n"]}

    async def execute(self, n):
        executions.get().append({"tool": self.name, "n": n})
        await asyncio.sleep(0)
        return ToolResult(success=True, content=f"counted {n}")


class NestedTool(CountTool):
    name = "fixture_nested"

    async def execute(self, n):
        await super().execute(n)
        inner = DelegatedBudget(1)
        with bind_budgets((*current_budgets(), inner)):
            results = [await invoke_tool_once(CountTool(), {"n": n * 10 + index}) for index in range(3)]
        return ToolResult(success=True, content=json.dumps({"inner_used": inner.used,
                                                          "executed": sum(r.success for r in results)}))


class SlowCleanupTool(CountTool):
    name = "fixture_slow_cleanup"

    async def execute(self, n):
        root = Path(os.environ["BOX_AGENT_DESKTOP_TEST_ROOT"])
        (root / "tool-started").touch()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            (root / "tool-stopping").touch()
            while not (root / "release-tool").exists():
                await asyncio.sleep(0.02)
            (root / "tool-exited").touch()
            raise


class PermissionTool(Tool):
    name = "fixture_permission"
    description = "Request host approval for a synthetic test operation."
    parameters = {"type": "object", "properties": {}}
    approved = False

    def approve_permission_request(self, request):
        self.approved = True

    async def execute(self):
        if not self.approved:
            return ToolResult(success=False, permission_request={
                "scope": "safety", "requested_scope": "dangerous_command",
                "command": "fixture-permission", "reason": "Desktop regression: no real command executes",
                "temporary_supported": True, "persistent_supported": False,
            })
        executions.get().append({"tool": self.name})
        self.approved = False
        return ToolResult(success=True, content="fixture approved")


def call(name, arguments, index):
    return ToolCall(id=f"fixture-{name}-{index}", type="function",
                    function=FunctionCall(name=name, arguments=arguments))


class FixtureLLM:
    model = "desktop-fixture"

    def __init__(self, **kwargs):
        pass

    def for_model(self, *args, **kwargs):
        return self

    async def generate(self, *args, **kwargs):
        return LLMResponse(content='{"continue": false}', finish_reason="stop")

    async def aclose(self):
        record_lifecycle("llm_closed")

    async def generate_stream(self, messages, tools=None, **kwargs):
        users = "\n".join(message.content if isinstance(message.content, str) else "\n".join(
            block.get("text", "") for block in message.content if block.get("type") == "text")
            for message in messages if message.role == "user")
        results = [message for message in messages if message.role == "tool"]
        has_results = bool(results)
        mode = scenario.get()
        if mode == "named_discovery":
            offered = {tool.name for tool in tools}
            assert "query_jsonl" not in offered and "call_tool" in offered
            search = next(tool for tool in tools if tool.name == "tool_search")
            assert "query" not in search.parameters["properties"]
            assert any("query_jsonl" in json.loads(m.content).get("tool_catalog", {}).get("local", [])
                       for m in messages if m.name == "tool_descriptions")
            if not results:
                # Force one rejection before discovery and verify the turn recovers.
                invocation = call("query_jsonl", {"path": "orders.jsonl"}, 0)
            elif len(results) == 1:
                assert "not offered" in results[-1].content
                invocation = call("tool_search", {"queries": ["query_jsonl"]}, 1)
            elif len(results) == 2:
                payload = json.loads(results[-1].content)
                descriptor, = payload["tools"]
                assert set(payload) == {"total", "activate", "tools"}
                assert payload["total"] >= payload["activate"] == 1
                assert descriptor["name"] == "query_jsonl" and "tool_ref" not in descriptor
                arguments = {"path": "orders.jsonl", "where": {"/id": 42}}
                invocation = call("call_tool", {"name": "query_jsonl", "arguments": arguments}, 2)
            else:
                assert "ORDER-42" in results[-1].content and "ORDER-41" not in results[-1].content
                yield StreamEvent(type="text", delta="verified ORDER-42")
                yield StreamEvent(type="finish", finish_reason="stop")
                return
            yield StreamEvent(type="finish", finish_reason="tool_use", tool_calls=[invocation])
            return
        if mode in {"decision_defaults", "decision_manual", "decision_cancel"}:
            completed = {message.tool_call_id for message in results}
            if ("fixture-request_user_decision-0" not in completed
                    or "fixture-request_user_decision-1" not in completed):
                outline = "fixture-request_user_decision-0" in completed
                default = "approve" if outline else "design"
                arguments = {
                    "question": "Continue with the outline?" if outline else "Select a mode",
                    "decision_kind": "outline_confirmation" if outline else "presentation_mode",
                    "options": [{"id": default, "label": default},
                                {"id": "revise" if outline else "fast", "label": "alternative"}],
                    "default_option_id": default,
                    "requested_auto_submit_seconds": 60 if outline else 30,
                    "risk_level": "low", "reversible": True, "preserves_user_intent": True,
                }
                if outline and mode == "decision_manual":
                    for key in ("default_option_id", "requested_auto_submit_seconds",
                                "risk_level", "reversible", "preserves_user_intent"):
                        arguments.pop(key)
                invocation = call("request_user_decision", arguments, int(outline))
            elif "fixture-fixture_count-2" not in completed:
                if mode == "decision_cancel":
                    root = Path(os.environ["BOX_AGENT_DESKTOP_TEST_ROOT"])
                    (root / "decision-ready").touch()
                    await asyncio.Event().wait()
                invocation = call("fixture_count", {"n": 2}, 2)
            else:
                yield StreamEvent(type="text", delta="DECISION_WORKFLOW_COMPLETED")
                yield StreamEvent(type="finish", finish_reason="stop")
                return
            yield StreamEvent(type="finish", finish_reason="tool_use", tool_calls=[invocation])
            return
        if mode == "cancel_stuck_provider":
            root = Path(os.environ["BOX_AGENT_DESKTOP_TEST_ROOT"])
            (root / "provider-started").touch()
            try:
                await asyncio.Event().wait()
            finally:
                (root / "provider-stopping").touch()
                while not (root / "release-provider").exists():
                    try:
                        await asyncio.sleep(0.02)
                    except asyncio.CancelledError:
                        pass
                (root / "provider-exited").touch()
            return
        if mode in {"shell_exit", "shell_wait", "relative_parent"}:
            if not has_results:
                command = {
                    "shell_exit": "exit 23", "shell_wait": "python timer.py",
                    "relative_parent": "ls -la ..",
                }[mode]
                invocation = call("bash", {"command": command}, 0)
                yield StreamEvent(type="finish", finish_reason="tool_use", tool_calls=[invocation])
            else:
                result = next(message for message in messages if message.role == "tool")
                yield StreamEvent(type="text", delta=str(result.content))
                yield StreamEvent(type="finish", finish_reason="stop")
            return
        if mode == "file_inputs":
            record_lifecycle("file_model_input", messages=[message.model_dump(mode="json") for message in messages])
            files = {}
            for line in users.splitlines():
                if line.startswith('{"files":'):
                    files.update({item["path"]: item for item in json.loads(line)["files"]})
            completed = {message.tool_call_id for message in messages if message.role == "tool"}
            read_paths = {
                call.function.arguments["path"]
                for message in messages for call in (message.tool_calls or [])
                if call.function.name == "read_file" and call.id in completed
            }
            pending = [path for path in files if path not in read_paths]
            if pending:
                if not read_paths:
                    yield StreamEvent(type="text", delta="FILES_READY")
                    await asyncio.sleep(0.5)
                yield StreamEvent(type="finish", finish_reason="tool_use", tool_calls=[
                    call("read_file", {"path": path}, len(read_paths) + index)
                    for index, path in enumerate(pending)
                ])
                return
            contents = "\n".join(str(message.content) for message in messages if message.role == "tool")
            result = {"readCount": len(read_paths), "tokens": re.findall(r"TOKEN=([a-zA-Z0-9-]+)", contents),
                      "sum": sum(int(value) for value in re.findall(r"VALUE=(\d+)", contents))}
            record_lifecycle("file_read_result", **result)
            yield StreamEvent(type="text", delta=json.dumps(result))
            yield StreamEvent(type="finish", finish_reason="stop")
            return
        if mode == "input_context":
            record_lifecycle("model_input", messages=[message.model_dump(mode="json") for message in messages])
            if not has_results:
                yield StreamEvent(type="text", delta="CONTEXT_READY")
                await asyncio.sleep(0.5)
                yield StreamEvent(type="finish", finish_reason="tool_use",
                                  tool_calls=[call("fixture_count", {"n": 1}, 0)])
                return
        if mode == "stop_tree" and "fixture-leaf" in users:
            root = Path(os.environ["BOX_AGENT_DESKTOP_TEST_ROOT"])
            if "fixture-leaf 0" in users:
                (root / "model-started").touch()
                try:
                    await asyncio.Event().wait()
                finally:
                    (root / "model-exited").touch()
            elif not has_results:
                yield StreamEvent(type="finish", finish_reason="tool_use",
                                  tool_calls=[call("fixture_slow_cleanup", {"n": 1}, 0)])
            return
        if "fixture-leaf" in users and not has_results:
            name = "fixture_nested" if mode == "nested" else "fixture_count"
            leaf = int(re.search(r"fixture-leaf (\d+)", users)[1])
            yield StreamEvent(type="finish", finish_reason="tool_use", tool_calls=[
                call(name, {"n": leaf * 10 + index}, index)
                for index in range(1 if mode == "nested" else 4)
            ])
            return
        if mode in {"budget", "nested", "stop_tree"} and not has_results:
            yield StreamEvent(type="finish", finish_reason="tool_use", tool_calls=[
                call("tool_search", {"tool_names": ["sub_agent"]}, 0)
            ])
            return
        if mode in {"budget", "nested", "stop_tree"} and results[-1].name == "tool_search":
            descriptor, = json.loads(results[-1].content)["tools"]
            assert descriptor["name"] == "sub_agent"
            required = {"nested": "fixture_nested", "stop_tree": "fixture_slow_cleanup"}.get(mode, "fixture_count")
            yield StreamEvent(type="finish", finish_reason="tool_use", tool_calls=[
                call("call_tool", {
                    "name": descriptor["name"],
                    "arguments": {"task": f"fixture-leaf {index}", "required_tools": [required]},
                }, index)
                for index in range(2)
            ])
            return
        if not has_results and mode.startswith("permission"):
            yield StreamEvent(type="finish", finish_reason="tool_use",
                              tool_calls=[call("fixture_permission", {}, 0)])
            return
        if mode in {"progress_wait", "progress_pipe", "progress_normal"}:
            usage = TokenUsage(prompt_tokens=12, completion_tokens=6, total_tokens=18)
            record_usage(usage)
            if not has_results:
                yield StreamEvent(type="finish", finish_reason="tool_use", usage=usage,
                                  tool_calls=[call("fixture_count", {"n": 7}, 0)])
            else:
                yield StreamEvent(type="text", delta="PROGRESS_FIXTURE_COMPLETED")
                yield StreamEvent(type="finish", finish_reason="stop", usage=usage)
            return
        if mode == "stream_wait":
            try:
                yield StreamEvent(type="text", delta="STREAM_WAIT_READY")
                await asyncio.Event().wait()
            finally:
                record_lifecycle("stream_closed")
            return
        if mode == "oversize":
            yield StreamEvent(type="text", delta="x" * 70000)
        elif mode == "stdout_pressure":
            yield StreamEvent(type="text", delta="x" * (512 * 1024))
        elif mode in {"slow", "timeout", "required_pipe"}:
            for index in range(40):
                yield StreamEvent(type="text", delta=f"piece-{index};")
        else:
            yield StreamEvent(type="text", delta=json.dumps({"fixture": mode, "executions": executions.get()}))
        yield StreamEvent(type="finish", finish_reason="stop")


class SmallService(AgentService):
    async def start(self, *args, **kwargs):
        kwargs["delivery_options"] = (
            RunDeliveryOptions() if scenario.get() in {"stdout_pressure", "progress_wait", "progress_pipe", "required_pipe"}
            else RunDeliveryOptions(max_events=2, max_bytes=65536, congestion_timeout_seconds=0.25)
        )
        return await super().start(*args, **kwargs)


def install_fixture(acp, root):
    from box_agent.acp import stdio_compat
    from box_agent.session_log import SessionLog
    from box_agent.tools.sub_agent_capabilities import BUILTIN_TOOL_CAPABILITIES, ToolCapabilityMetadata
    from time import sleep

    history_messages = SessionLog.history_messages
    replay_gate = root / "replay-gate"
    replaying_history = ContextVar("desktop_test_replaying_history", default=False)

    def gated_history_messages(log, *, events=None, checkpoint=None):
        if replaying_history.get() and replay_gate.exists() and replay_gate.read_text() == log.header["id"]:
            (root / "replay-preparing").touch()
            while replay_gate.exists():
                if checkpoint is not None:
                    checkpoint()
                sleep(0.01)
        return history_messages(log, events=events, checkpoint=checkpoint)

    SessionLog.history_messages = gated_history_messages

    binding_phase = os.environ.get("BOX_AGENT_DESKTOP_TEST_BINDING_PHASE", "")
    block_binding = ContextVar("desktop_test_block_binding", default=False)
    binding_waited = False

    async def wait_for_binding_shutdown():
        nonlocal binding_waited
        if binding_waited:
            return
        binding_waited = True
        (root / "binding-waiting").touch()
        try:
            await asyncio.wait_for(asyncio.Event().wait(), 30)
        finally:
            record_lifecycle("binding_wait_closed")

    if binding_phase == "initialization":
        import box_agent.session_assembly as assembly
        original_finish = assembly.finish_session

        async def finish(*args, **kwargs):
            if block_binding.get():
                await wait_for_binding_shutdown()
            return await original_finish(*args, **kwargs)

        assembly.finish_session = finish
    elif binding_phase == "browser":
        original_browser_close = acp.close_browser_session

        async def close_browser(*args, **kwargs):
            if block_binding.get():
                await wait_for_binding_shutdown()
            return await original_browser_close(*args, **kwargs)

        acp.close_browser_session = close_browser

    class WriteProtocol(stdio_compat._WritePipeProtocol):
        def pause_writing(self):
            super().pause_writing()
            (root / "stdout-paused").touch()

    stdio_compat._WritePipeProtocol = WriteProtocol
    if os.environ.get("BOX_AGENT_DESKTOP_TEST_WINDOWS_STDOUT") == "1":
        async def windows_streams(*, on_eof=None):
            return await stdio_compat._windows_stdio_streams(asyncio.get_running_loop(), on_eof)

        acp.stdio_streams_largebuf = windows_streams

    for name in ("fixture_count", "fixture_nested", "fixture_slow_cleanup"):
        BUILTIN_TOOL_CAPABILITIES[name] = ToolCapabilityMetadata(read=True)

    class Connection:
        def __init__(self, wrapped):
            self.wrapped = wrapped

        def __getattr__(self, name):
            return getattr(self.wrapped, name)

        async def session_update(self, session_id, update, **meta):
            payload = SessionNotification(session_id=session_id, update=update, field_meta=meta or None)
            mode = scenario.get()
            raw = getattr(payload.update, "raw_output", None)
            if mode in {"progress_wait", "progress_pipe"} and isinstance(raw, dict) and raw.get("type") == "turn_usage":
                record_lifecycle("progress_send_started", session_id=session_id)
                (root / "progress-send-started").touch()
                try:
                    if mode == "progress_wait":
                        await asyncio.Event().wait()
                    else:
                        raw["fixture_padding"] = "x" * (512 * 1024)
                        return await self.wrapped.session_update(**acp_params(payload))
                except asyncio.CancelledError:
                    (root / "progress-send-cancelled").touch()
                    raise
            if getattr(payload.update, "sessionUpdate", "") == "agent_message_chunk":
                if mode == "required_pipe" and payload.update.content.text == "piece-0;":
                    payload.update.field_meta = {
                        **(payload.update.field_meta or {}), "fixture_padding": "x" * (512 * 1024),
                    }
                await asyncio.sleep({"slow": 0.01, "timeout": 1}.get(mode, 0))
            return await self.wrapped.session_update(**acp_params(payload))

    original = acp.BoxACPAgent

    class Adapter(original):
        def __init__(self, conn, *args, **kwargs):
            super().__init__(Connection(conn), *args, **kwargs)

        async def load_session(self, *args, **kwargs):
            # Stall only load/replay, not the source facts needed by a plain resume.
            token = replaying_history.set(True)
            try:
                return await super().load_session(*args, **kwargs)
            finally:
                replaying_history.reset(token)

        def _llm_for_binding(self, binding):
            # Host bindings are retained on the session, but this opt-in test
            # process never loads credentials or contacts a real provider.
            return self._llm

        async def _prompt_for_session(self, *args, **kwargs):
            result = await super()._prompt_for_session(*args, **kwargs)
            if scenario.get() == "cancel_stuck_provider":
                # Fault injection: hold the original result after cancellation,
                # so the ACP five-second fallback must finish the RPC itself.
                (root / "prompt-result-held").touch()
                while not (root / "release-provider").exists():
                    try:
                        await asyncio.sleep(0.02)
                    except asyncio.CancelledError:
                        pass
            return result

        async def ext_method(self, method, params):
            if method == "fixture_console_interrupt" and os.name == "nt":
                # Broadcast to every process on this console, as a tool would.
                import ctypes
                import signal
                kernel = ctypes.windll.kernel32
                sent = [bool(kernel.GenerateConsoleCtrlEvent(event, 0))
                        for event in (signal.CTRL_C_EVENT, signal.CTRL_BREAK_EVENT)]
                await asyncio.sleep(1)  # Console handlers run on their own thread.
                return {"sent": sent}
            if method == "fixture_host_request":
                return await self._conn.ext_method(params["method"], params["params"])
            if method == "fixture_start_jobs":
                def start(registry, label):
                    async def cancel(reason, preserve_output):
                        record_lifecycle("job_cancelled", label=label, cause=job.cancel_cause)

                    job = registry.register_job(kind="service", label=label, lifetime="runtime", cancel_fn=cancel)

                start(self._sessions[params["sessionId"]].job_registry, "session")
                start(default_job_registry(), "default")
                return {}
            if method == "fixture_rpc_state":
                connection = self._conn._conn
                return {
                    "sdk_version": version("agent-client-protocol"),
                    "host_client_name": self._client_info.name if self._client_info else None,
                    "outgoing_requests": len(connection._pending),
                    "sessions": {state.upstream_session_id: {
                        "handle": handle,
                        "users": [str(message.content) for message in state.agent.messages
                                  if message.role == "user"],
                    } for handle, state in self._sessions.items()},
                }
            return await super().ext_method(method, params)

        async def _new_session_with_binding(self, params, *, session_id, stored_id=None):
            should_block = bool(binding_phase and (params.field_meta or {}).get("fixture_block_binding"))
            if should_block and binding_phase == "close":
                state = self._sessions[session_id]
                original_close = state.plugin_session.aclose

                async def close():
                    await wait_for_binding_shutdown()
                    return await original_close()

                state.plugin_session.aclose = close
            token = block_binding.set(should_block)
            try:
                return await super()._new_session_with_binding(params, session_id=session_id, stored_id=stored_id)
            finally:
                block_binding.reset(token)

        async def aclose(self):
            if os.environ.get("BOX_AGENT_DESKTOP_TEST_HOLD_SHUTDOWN") == "1":
                # Keep the real server's signal handlers installed until the
                # transport test has delivered its concurrent shutdown signal.
                (root / "shutdown-waiting").touch()

                async def wait_for_release():
                    while not (root / "shutdown-release").exists():
                        await asyncio.sleep(0.01)

                await asyncio.wait_for(wait_for_release(), 10)
            states = list(self._sessions.values())
            await super().aclose()
            record_lifecycle("adapter_closed", remaining_sessions=len(self._sessions),
                             closed_sessions=all(state._closed for state in states),
                             active_runs=sum(state.run_handle.is_active for state in states))
            if binding_phase:
                record_lifecycle("binding_shutdown",
                    creating=len(self._session_creation_tasks),
                    binding=len(self._session_bindings_in_progress),
                    opening=len(self._plugin_runtime._opening),
                    plugin_sessions=len(self._plugin_runtime._sessions))

        async def prompt(self, session_id, prompt, **meta):
            text = " ".join(str(getattr(block, "text", block.get("text", "") if isinstance(block, dict) else ""))
                            for block in prompt)
            match = re.search(r"fixture:(\w+)", text)
            mode = match[1] if match else "normal"
            token = scenario.set(mode)
            calls_token = executions.set([])
            previous_handle = getattr(self._sessions.get(session_id), "_run_handle", None)
            try:
                return await super().prompt(session_id=session_id, prompt=prompt, **meta)
            finally:
                state = self._sessions.get(session_id)
                handle = getattr(state, "_run_handle", None)
                if handle is not None and handle is not previous_handle and not handle.is_active:
                    result = await handle.result()
                    record = {"scenario": mode, "session_id": session_id,
                              "status": result.status.value, "stop_reason": result.stop_reason,
                              "error": dict(result.error) if result.error else None,
                              "executions": executions.get()}
                    with (root / "results.jsonl").open("a", encoding="utf-8") as output:
                        output.write(json.dumps(record, ensure_ascii=False) + "\n")
                scenario.reset(token)
                executions.reset(calls_token)

    async def tools(*args, **kwargs):
        return [CountTool(), NestedTool(), SlowCleanupTool(), PermissionTool()], None, None, None

    acp.LLMClient = FixtureLLM
    acp.initialize_base_tools = tools
    acp.AgentService = SmallService
    if timeout := os.environ.get("BOX_AGENT_DESKTOP_TEST_UPDATE_TIMEOUT"):
        Adapter._SESSION_UPDATE_TIMEOUT_SECONDS = float(timeout)
    acp.BoxACPAgent = Adapter


def main():
    raw = os.environ.get("BOX_AGENT_DESKTOP_TEST_ROOT")
    if not raw:
        raise RuntimeError("This test entry requires BOX_AGENT_DESKTOP_TEST_ROOT")
    root = Path(raw).resolve()
    workspace = Path(__file__).resolve().parents[1] / "workspace"
    if not root.is_relative_to(workspace.resolve()):
        raise RuntimeError("Desktop test state must stay inside repository workspace")
    root.mkdir(parents=True, exist_ok=True)
    os.environ["BOX_AGENT_HOME"] = str(root / "profile")
    os.environ["BOX_AGENT_LOG_FILE"] = str(root / "profile/log/box-agent.log")
    os.environ["PLAYWRIGHT_BROWSERS_PATH"] = str(root / "profile/browsers")
    os.environ["BOX_AGENT_SESSION_TRACE_ENABLED"] = "0"
    import box_agent.acp as acp

    install_fixture(acp, root)
    config = Config(
        # Protocol fixtures include complete large snapshots plus supplements.
        # Declare a model window that fits them; production budget checks stay on.
        llm=LLMConfig(api_key="synthetic-test-key", model="desktop-fixture", context_window=1_000_000),
        agent=AgentConfig(workspace_dir=str(root / "profile/workspaces"), max_steps=5,
                          enable_memory=False, enable_memory_extraction=False,
                          memory_maintainer_enabled=False, memory_promotion_proposal_enabled=False),
        tools=ToolsConfig(enable_file_tools=os.environ.get("BOX_AGENT_DESKTOP_TEST_FILE_INPUTS") == "1",
                          enable_bash=os.environ.get("BOX_AGENT_DESKTOP_TEST_SHELL_EXIT") == "1", enable_todo=False,
                          enable_sub_agent=True, enable_skills=False, enable_mcp=False),
    )
    config.tool_limits.general.max_delegated_tool_calls = 3
    asyncio.run(acp.run_acp_server(config))


if __name__ == "__main__":
    main()
