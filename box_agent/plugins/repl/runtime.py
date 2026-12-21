"""Session-owned shared REPL; the Node worker never receives host credentials."""
from __future__ import annotations

import asyncio
import contextvars
from contextlib import ExitStack
from dataclasses import dataclass, field
import json
from pathlib import Path
import os
import shutil
import socket
import struct
import sys
import tempfile
import threading
import time
from typing import Any

from anyio import fail_after, move_on_after

from box_agent.tools.base import ToolInvocationContext, ToolResult, check_tool_cancellation
from box_agent.tools.browser_intent import (
    BrowserToolIntentPolicy, bind_browser_intent, current_browser_intent,
)
from box_agent.tools.browser_runtime_scope import (
    current_browser_host_binding, set_browser_page_identity, reset_browser_page_identity,
)
from box_agent.tools.engine.execution import invoke_tool_once
from .browser import BrowserBackend, active_tab_url, managed_screenshot


def native_window_command() -> list[str]:
    """Use the dedicated entry in frozen builds, preserving bounded subprocess IO."""
    from box_agent.acp.runtime_entry import CUA_NATIVE_ARG

    if getattr(sys, "frozen", False):
        return [sys.executable, CUA_NATIVE_ARG]
    return [sys.executable, "-m", "box_agent.acp.runtime_entry", CUA_NATIVE_ARG]


@dataclass
class Realm:
    service: Any = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    cell: Any = None


class ReplRuntime:
    def __init__(self, *, node: str, workspace: Path, cua_service=None, sandboxed: bool = False):
        self.node, self.workspace, self.cua_service = node, workspace, cua_service
        self.sandboxed = sandboxed
        self.realms: dict[str, Realm] = {}
        self.agent = None
        self.turn_text = None
        self.closed = False
        self.uploads = ExitStack()
        # Serializes current-page operations across both modes in this session.
        self.operation_lock = asyncio.Lock()

    def invalidate_user_target(self) -> None:
        realm = self.realms.get("user")
        if realm is not None and realm.service is not None and realm.service.browser is not None:
            # Clear facade handles and refs only; leave the user's real tabs open.
            realm.service.browser.close()

    def _resolve(self, name):
        if self.agent is None:
            raise ValueError("REPL requires an active owning Agent run")
        exposure = getattr(self.agent, "mcp_tool_exposure", None)
        if exposure is not None:
            server = "playwright" if name.startswith("managed_browser_") else "browser-gateway"
            target = exposure.resolve_internal_mcp(name, server)
            if target is None:
                raise ValueError(f"CapabilityDenied: backend {name} is unavailable in this session")
            tool, generation = target
            return tool, (server, generation)
        tool = self.agent.tools.get(name)
        if tool is None:
            raise ValueError(f"CapabilityDenied: backend {name} is unavailable")
        return tool, (name.split('_browser_')[0], getattr(tool, "mcp_generation", None))

    def _stage_upload(self, paths: list[str]) -> list[str]:
        if current_browser_host_binding() is None:
            return paths
        # Desktop Playwright runs from the host temp directory. Keep copies alive
        # until session close because a selected File can be read much later.
        with ExitStack() as staging:
            root = Path(staging.enter_context(tempfile.TemporaryDirectory(prefix="box-repl-upload-"))).resolve()
            staged = []
            for index, path in enumerate(paths):
                parent = root / str(index)
                parent.mkdir()
                target = parent / Path(path).name
                shutil.copyfile(path, target)
                staged.append(str(target))
            self.uploads.enter_context(staging.pop_all())
        return staged

    async def _managed_page_url(self, context, deadline):
        """Optional accounting must leave time for the requested operation."""
        try:
            tool, _ = self._resolve("managed_browser_tabs")
        except ValueError:
            return None
        with move_on_after(min(1.0, max(0.0, deadline - time.monotonic()) / 4)):
            result = await invoke_tool_once(tool, {"action": "list"}, context)
            return active_tab_url(result)
        return None

    async def _invoke(self, realm, name, args, deadline, expected, *, expected_page=None, expected_user_tab=None):
        cell = realm.cell
        async with self.operation_lock:
            if cell is None or cell["cancelled"].is_set() or time.monotonic() >= deadline:
                raise ValueError("CellEnded: operation was not dispatched")
            check_tool_cancellation()
            tool, generation = self._resolve(name)
            if expected is not None and expected != generation:
                raise ValueError("StaleObservation: backend reconnected; observe again")
            if name in {"managed_browser_click", "managed_browser_type", "managed_browser_hover",
                        "managed_browser_select_option"}:
                properties = tool.parameters.get("properties", {})
                if "ref" in properties and "target" not in properties:
                    args = {**args}
                    args["ref"] = args.pop("target")
            policy = cell["browser_policy"]
            if name.startswith("user_browser_"):
                await policy.load_target()
                policy.add_target_invalidator(self.invalidate_user_target)
            if expected_user_tab is not None and policy.continued_tab != expected_user_tab:
                raise ValueError("BROWSER_TARGET_MISMATCH: this Tab belongs to the previous user-browser target. "
                                 "Bind the selected page again and use a fresh observation.")
            gateway_managed = getattr(tool, "server_name", None) == "browser-gateway"
            expected_tab = None
            if not gateway_managed:
                args, expected_tab = policy.prepare_call(name, args, tool.parameters)
            # No recursive call_tool, no raw MCP client: retain tool validation,
            # capability gates, leases, cancellation and private host binding.
            with fail_after(max(0.001, deadline - time.monotonic())):
                budget = cell["context"].browser_qa_budget
                track = (budget is not None and budget.deliverable_verified_since_write and name in {
                    "managed_browser_snapshot", "managed_browser_evaluate",
                    "managed_browser_navigate", "managed_browser_take_screenshot",
                })
                url = None
                if track and name == "managed_browser_take_screenshot":
                    url = await self._managed_page_url(cell["context"], deadline)
                token = set_browser_page_identity(expected_page)
                try:
                    with bind_browser_intent(policy):
                        result = await invoke_tool_once(tool, args, cell["context"])
                finally:
                    reset_browser_page_identity(token)
                if result.success and not result.permission_request:
                    if name == "managed_browser_take_screenshot":
                        result.image_content = [await asyncio.to_thread(managed_screenshot, result)]
                    if track:
                        if name != "managed_browser_take_screenshot":
                            url = await self._managed_page_url(cell["context"], deadline)
                        budget.observe_browser_repl_operation(name, url, result, workspace_dir=str(self.workspace))
            if name.startswith("user_browser_") and result.success and not result.permission_request:
                binding = (result._user_browser_tab if gateway_managed
                           else policy.record_result(result, name, args, expected_tab))
                if binding is not None:
                    cell["user_tab"] = binding
            cell["receipts"].append({"tool": name, "success": result.success})
            if receipt := cell["context"].interruption_receipt:
                receipt.result = ToolResult(success=False, raw_output={"operations": cell["receipts"]})
                receipt.result._user_browser_tab = cell.get("user_tab")
            return result, generation

    def _service(self, capability, mode, realm):
        from box_agent._vendor.mac_cua.cua_adapter import cua_adapter as native
        from box_agent._vendor.mac_cua.cua_adapter.cua_service import ReplService
        from .documentation import manual
        from .worker_sandbox import sandbox_command

        def invoke(name, args, deadline, expected, *, expected_page=None, expected_user_tab=None):
            cell = realm.cell
            if cell is None or cell["cancelled"].is_set():
                raise ValueError("CellEnded: operation was not dispatched")
            # Submission occurs with the current cell's context, never the
            # context from the first persistent REPL call.
            future = cell["contextvars"].copy().run(
                asyncio.run_coroutine_threadsafe,
                self._invoke(realm, name, args, deadline, expected,
                             expected_page=expected_page, expected_user_tab=expected_user_tab), cell["loop"],
            )
            try:
                return future.result(timeout=max(0.001, deadline - time.monotonic()))
            except TimeoutError:
                future.cancel()
                raise ValueError("ActionOutcomeUnknown: backend timed out; observe before retrying")

        def driver(timeout):
            if self.cua_service is None:
                raise ValueError("CUA runtime is not configured")
            deadline = realm.cell["deadline"]
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("JS timed out before Driver setup; session reset; do not replay.")
            client = native.McpClient(self.cua_service.driver_command(), timeout=min(timeout, remaining))
            # Handshake and Adapter construction share the owning cell budget.
            client.deadline = deadline
            return client

        def check(method, handle, args):
            cell = realm.cell
            if cell is None or cell["cancelled"].is_set() or self.agent is None:
                raise ValueError("CellEnded: operation was not dispatched")
            if capability == "cua":
                self.cua_service.check_mcp_policy()
            try:
                check_tool_cancellation()
            except RuntimeError as exc:
                raise ValueError(str(exc)) from exc

        # The host can opt into the upstream per-cell Driver trace for this
        # launch. Keep raw AX and screenshot evidence in the owning session.
        evidence_dir = None
        if capability == "cua" and os.environ.get("BOX_AGENT_CUA_TRACE") == "1":
            log_path = getattr(getattr(self.agent, "session_log", None), "path", None)
            if log_path is not None:
                evidence_dir = Path(log_path).parent / "cua-evidence"

        script = Path(native.__file__).with_name("cua_repl.mjs")
        env_keys = ("LANG",) if self.sandboxed else ("PATH", "LANG", "TMPDIR")

        class BoundedReplService(ReplService):
            def send(self, value):
                # Bound every worker frame by the owning cell, including replies
                # to JS that dispatched a call and then stopped reading.
                cell = realm.cell
                pending = memoryview((json.dumps(value, ensure_ascii=False) + "\n").encode())
                while pending:
                    if cell is None or cell["cancelled"].is_set() or self.cancelled.is_set():
                        raise RuntimeError("Cell cancelled; dispatched effects may be unknown. Observe before retrying.")
                    remaining = cell["deadline"] - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError("JS reply delivery timed out; already dispatched effects may be unknown. Session reset; do not replay.")
                    try:
                        # A kernel send timeout bounds even large AF_UNIX writes
                        # without changing the reader's blocking makefile mode.
                        micros = max(1, min(100_000, int(remaining * 1_000_000)))
                        self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_SNDTIMEO,
                                                   struct.pack("ll", 0, micros))
                        sent = self.connection.send(pending)
                    except (BlockingIOError, InterruptedError):
                        continue
                    if not sent:
                        raise EOFError("JS worker closed")
                    pending = pending[sent:]

        return BoundedReplService(
            driver, self.node, script,
            worker_command=sandbox_command(self.node, script) if self.sandboxed else None,
            evidence_dir=evidence_dir,
            capability=capability, documentation=manual(capability, mode),
            browser_backend_factory=(lambda: BrowserBackend(
                mode, invoke, workspace=self.workspace, stage_upload=self._stage_upload,
            )) if mode else None,
            dispatch_check=check, worker_cwd="/" if self.sandboxed else str(self.workspace),
            worker_env={key: os.environ[key] for key in env_keys if key in os.environ},
            adapter_factory=lambda *args, **kwargs: native.Adapter(
                *args, native_command=native_window_command(), **kwargs),
            action_error=native.ActionError, result_data=native.data,
            evidence_contract=native.evidence_contract, mcp_client=native.McpClient,
            driver_timeout_seconds=native.DRIVER_TIMEOUT_SECONDS,
        )

    async def execute(self, capability, mode, code, title, timeout_ms, context):
        if self.closed or self.agent is None:
            return ToolResult(success=False, error="REPL has no active owning session")
        realm = self.realms.setdefault(mode or capability, Realm())
        async with realm.lock:
            if capability == "cua":
                from box_agent.plugins.cua.ready_tool import CuaDisabledByMcp
                try:
                    if self.cua_service is None:
                        raise RuntimeError("Desktop control is disabled or unavailable")
                    await self.cua_service.prepare()
                except CuaDisabledByMcp as exc:
                    return ToolResult(success=False, error=str(exc))
                except (ValueError, RuntimeError, OSError, asyncio.TimeoutError) as exc:
                    from box_agent.tools.runtime_components import runtime_component_required
                    return runtime_component_required(
                        "computer-use", code="CUA_SETUP_REQUIRED", message=str(exc),
                        guidance="Check Desktop Control installation, permissions and service status before retrying.",
                    )
            if realm.service is None:
                realm.service = self._service(capability, mode, realm)
            if mode and realm.service.browser is not None:
                realm.service.browser.retain_dom_baseline(self.agent.messages)
            realm.cell = {"loop": asyncio.get_running_loop(), "contextvars": contextvars.copy_context(),
                          "context": context or ToolInvocationContext(), "cancelled": threading.Event(),
                          "deadline": time.monotonic() + timeout_ms / 1000,
                          "receipts": [],
                          "browser_policy": current_browser_intent() or BrowserToolIntentPolicy.for_turn(
                              current_turn_text=self.turn_text, messages=self.agent.messages,
                              session_store=getattr(self.agent, "session_log", None),
                          )}
            task = asyncio.create_task(asyncio.to_thread(realm.service.execute, code, title, timeout_ms))
            try:
                output = await asyncio.shield(task)
                from box_agent.plugins.cua.image_encoding import encode_canonical_cua_image
                parts = output.get("content", [])
                text = "\n".join(part["text"] for part in parts if part.get("type") == "text")
                success = not output.get("isError", False)
                result = ToolResult(success=success, content=text, error=None if success else text,
                                    raw_output={"operations": realm.cell["receipts"]})
                result._user_browser_tab = realm.cell.get("user_tab")
                images = [part for part in parts if part.get("type") == "image"]
                if images and capability == "cua":
                    from box_agent.plugins.cua.wiring import adapt_repl_screenshots
                    adapt_repl_screenshots(result, self.cua_service.name, images)
                elif images:
                    result.image_content = [
                        image for part in images
                        if (image := encode_canonical_cua_image(part["data"], part["mimeType"],
                                                               preserve_geometry=True))
                    ] or None
                    result.image_source = capability
                if not success and result.content:
                    # The worker returns the exception and any prior output as one transcript.
                    result.model_context = result.content
                return result
            except asyncio.CancelledError:
                realm.cell["cancelled"].set()
                realm.service.abort()
                # Join before reuse/disposal; cancelling to_thread cannot stop
                # an already dispatched native operation.
                async def finish():
                    try:
                        await task
                    finally:
                        await asyncio.to_thread(realm.service.close)
                        realm.service = None
                cleanup = asyncio.create_task(finish())
                while not cleanup.done():
                    try:
                        await asyncio.shield(cleanup)
                    except asyncio.CancelledError:
                        continue
                    except Exception:
                        break
                # Retrieve exceptions from the worker, preserving cancellation
                # as the outer outcome after its resources have been released.
                if not cleanup.cancelled():
                    cleanup.exception()
                raise
            finally:
                realm.cell["cancelled"].set()
                realm.cell = None

    async def reset(self, key):
        realm = self.realms.get(key)
        if realm is not None:
            async with realm.lock:
                if realm.service is not None:
                    await asyncio.to_thread(realm.service.close)
                realm.service = None

    async def close(self):
        self.closed = True
        for realm in self.realms.values():
            if realm.cell is not None:
                realm.cell["cancelled"].set()
                realm.service.abort()
        try:
            for key in list(self.realms):
                await self.reset(key)
        finally:
            await asyncio.to_thread(self.uploads.close)


def resolve_node(configured: str | None) -> str:
    configured = configured or os.environ.get("BOX_AGENT_NODE")
    if configured:
        node = os.path.expanduser(configured)
    else:
        from box_agent.tools.runtime import NodeRuntimeManager
        runtime = NodeRuntimeManager().discover()
        node = runtime.executable_path if runtime.available else shutil.which("node")
    if not node or not Path(node).is_file():
        raise ValueError("Node runtime missing; configure plugins.repl.node_path (no automatic download)")
    if not os.access(node, os.X_OK):
        raise ValueError("Node runtime is not executable; check the configured executable's permissions")
    return str(node)
