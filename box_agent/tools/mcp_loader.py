"""MCP tool loader with real MCP client integration and timeout handling."""

import asyncio
import base64
import hashlib
import inspect
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
from datetime import date
from collections.abc import AsyncIterator, Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import AbstractAsyncContextManager, AsyncExitStack, asynccontextmanager, contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import partial
from ipaddress import ip_address
from pathlib import Path
from secrets import token_hex
from typing import Any, Literal

import httpx
from anyio import BrokenResourceError, ClosedResourceError, EndOfStream

from box_agent.plugins.standard_package import STANDARD_TOOL_NAME
from box_agent.tools.standard_plugin_discovery import load_hints, save_hints
from box_agent.tools.standard_plugin_projection import PluginFileReader, standard_plugin_root_candidate, standard_plugins_enabled


class _MCPDeadline:
    """Identify a timeout's own cancellation across nested MCP deadlines."""


@asynccontextmanager
async def _timeout_compat(delay: float) -> AsyncIterator[None]:
    """Apply a Python 3.10 deadline in the task that owns the MCP contexts."""
    task = asyncio.current_task()
    assert task is not None
    deadline = _MCPDeadline()
    caller_cancelled = False
    original_cancel = task.cancel
    default_cancel = original_cancel == type(task).cancel.__get__(task)

    def track_cancel(msg: object = None) -> bool:
        nonlocal caller_cancelled
        # Python 3.10 lacks Task.cancelling() and can drop cancellation messages
        # while forwarding through Task or gather. Track caller requests at the
        # task boundary for the lifetime of this deadline.
        if not isinstance(msg, _MCPDeadline):
            caller_cancelled = True
        return original_cancel(msg)

    task.cancel = track_cancel  # type: ignore[method-assign]
    handle = asyncio.get_running_loop().call_later(delay, original_cancel, deadline)
    try:
        yield
    except asyncio.CancelledError as error:
        if not caller_cancelled:
            current: BaseException | None = error
            seen: set[BaseException] = set()
            while isinstance(current, asyncio.CancelledError) and current not in seen:
                if current.args == (deadline,):
                    raise TimeoutError(f"Timed out after {delay}s") from error
                if current.args:
                    break
                seen.add(current)
                current = current.__context__
        raise
    finally:
        handle.cancel()
        if default_cancel:
            del task.cancel
        else:
            task.cancel = original_cancel  # type: ignore[method-assign]


_timeout = asyncio.timeout if sys.version_info >= (3, 11) else _timeout_compat

from mcp import StdioServerParameters, types
from mcp.client.sse import sse_client
from mcp.client.stdio import get_default_environment, stdio_client
from mcp.shared.exceptions import McpError

try:
    from mcp.client.streamable_http import (
        create_mcp_http_client,
        streamable_http_client,
    )
except ImportError:
    # MCP <= 1.19 exports the same client without the separator.
    from mcp.client.streamable_http import streamablehttp_client as streamable_http_client

    from mcp.shared._httpx_utils import create_mcp_http_client

from box_agent.auth import (
    current_request_org,
    is_private_service_url,
    normalize_request_org,
    read_hosted_auth_snapshot,
    request_auth_headers,
    resolve_auth_token,
    should_attach_auth_header,
)
from box_agent.client_info import should_attach_client_headers
from box_agent.config import MCPConfig
from box_agent.network_tls import async_http_client, desktop_network_enabled

from .base import Tool, ToolInvocationContext, ToolResult
from .browser_runtime_scope import (
    acquire_browser_runtime_for_current_turn,
    current_browser_host_binding,
    release_browser_runtime_for_current_turn,
)
from .browser_tool_names import (
    browser_tool_fixed_arguments,
    public_browser_tool_description,
    public_browser_tool_name,
    public_browser_tool_parameters,
    public_browser_tool_text,
)
from .mcp_bootstrap import is_default_hosted_search_url, is_managed_web_extract_command
from .background_delegation import AUTO_DISPATCH, BACKGROUND
from .plugin_progress import PROGRESS, progress_scope, register_channels
from .mcp_apps import (
    MCP_APP_MODEL_GUIDANCE,
    MCPAppsClientSession, McpAppError, UI_MIME_TYPE, bounded_json,
    bind_mcp_app_admission, check_mcp_app_dispatch,
    acapture_mcp_app_result, capture_raw_app_result, mcp_app_invocation,
    is_mcp_app_interaction, mcp_app_result_is_host_only, mcp_apps_host_enabled, mcp_tool_allows,
    tool_visibility, ui_resource_uri,
)
from .mcp_tool_catalog import get_mcp_tool_catalog
from .mcp_session import (
    ClientSession, HttpServerError, ReplyBodyLost, RequestNotSent, SessionRejected, preserve_tool_outcome_at_deadline,
)
from .mcp_sources import (
    McpConfigSource,
    ResolvedMcpServer,
    ResolvedMcpSources,
    configured_mcp_sources,
    installed_stdio,
    mcp_credential_key,
    plugin_mcp_io,
    projected_stdio_cwd,
    resolve_mcp_sources,
)
from .model_tool_context import current_model_tool_context
from .mcp_result_hooks import (
    adapt_mcp_image_context,
    adapt_mcp_inline_images,
    adapt_mcp_result_context,
    allowed_mcp_result_adapters,
    persist_mcp_image_references,
    mcp_result_processing_scope,
)
from .playwright_session_pool import (
    BrowserSessionLimitError,
    PlaywrightSessionPool,
    close_all_tabs,
)

# Async context manager factory yielding the ClientSession to use for one call.
SessionLease = Callable[[], AbstractAsyncContextManager[Any]]


_MODEL_TOOL_NAME_MAX_LENGTH = 64
_MCP_SERVER_INSTRUCTIONS_MAX_CHARS = 2_048
_INVALID_MODEL_TOOL_NAME_CHARACTER = re.compile(r"[^a-zA-Z0-9_-]")


def _warn(msg: str) -> None:
    """Write diagnostic message to stderr (never stdout)."""
    sys.stderr.write(msg + "\n")


def _legacy_public_mcp_tool_name(
    server_name: str,
    remote_name: str,
    connector_id: str | None = None,
) -> str:
    """Reconstruct pre-namespace names for lookup of installed tools and history."""
    mapped_name = public_browser_tool_name(server_name, remote_name)
    if connector_id and mapped_name == remote_name:
        mapped_name = f"mcp__{server_name}__{remote_name}"
    return _safe_mcp_tool_name(server_name, remote_name, mapped_name)


def _public_mcp_tool_name(
    server_name: str,
    remote_name: str,
    connector_id: str | None = None,
) -> str:
    """Namespace ordinary MCP tools; retain explicit first-party public contracts."""
    mapped_name = public_browser_tool_name(server_name, remote_name)
    if mapped_name != remote_name:
        return _safe_mcp_tool_name(server_name, remote_name, mapped_name)
    # These are deliberate replacements for the native search/extract fallbacks,
    # not a general exemption for tools with matching names.
    if not connector_id and (server_name, remote_name) in {
        ("mcp-server-askecho-search-infinity", "web_search"),
        ("box-agent-web-extract", "web_extract"),
    }:
        return remote_name
    return _safe_mcp_tool_name(
        server_name, remote_name, f"mcp__{server_name}__{remote_name}",
        # Avoid ambiguous server/tool boundaries, e.g. a__b/c vs a/b__c.
        force_hash="__" in server_name or server_name.endswith("_"),
    )


def _safe_mcp_tool_name(
    server_name: str, remote_name: str, mapped_name: str, *, force_hash: bool = False,
) -> str:
    if (
        not force_hash and len(mapped_name) <= _MODEL_TOOL_NAME_MAX_LENGTH
        and not _INVALID_MODEL_TOOL_NAME_CHARACTER.search(mapped_name)
    ):
        return mapped_name

    digest = hashlib.sha256(
        f"{server_name}\0{remote_name}".encode("utf-8")
    ).hexdigest()[:12]
    safe_stem = _INVALID_MODEL_TOOL_NAME_CHARACTER.sub("_", mapped_name)
    safe_stem = safe_stem[: _MODEL_TOOL_NAME_MAX_LENGTH - len(digest) - 2]
    return f"{safe_stem}__{digest}"


def _mcp_tool_always_load(server_name: str, tool: Any, server_default: bool) -> bool:
    """Use the owning server's deferred-loading policy."""
    return server_default


def _replace_server_catalog(connection: "MCPServerConnection") -> None:
    connection._app_epoch = _mcp_connection_epochs.get(connection.name)
    catalog = get_mcp_tool_catalog()
    connection.app_generation = catalog.replace_server(connection.name, connection.tools)
    conflicts = sorted(
        {
            entry.model_name
            for entry in catalog.snapshot()
            if entry.name_conflict
        }
    )
    if conflicts:
        _warn(
            "MCP tool name conflict detected; deferred loading will hide all "
            f"conflicting targets: {', '.join(conflicts)}"
        )


def _mcp_error_envelope(content: str | dict[str, Any]) -> dict[str, Any] | None:
    try:
        payload = content if isinstance(content, dict) else json.loads(content)
    except (json.JSONDecodeError, TypeError):
        return None
    return payload if isinstance(payload, dict) and "error" in payload else None


def _structured_mcp_error_message(content: str | dict[str, Any]) -> str | None:
    """Recover error envelopes from servers that forget MCP ``isError=true``."""
    payload = _mcp_error_envelope(content)
    if payload is None:
        return None
    error = payload["error"]
    if not error:
        return None
    if isinstance(error, str):
        return error.strip() or None
    if isinstance(error, dict):
        message = error.get("message")
        if isinstance(message, str) and message.strip():
            return message.strip()
        if any(error.get(key) not in (None, "", False) for key in ("code", "type")):
            return "Tool returned error"
    return None


def _walk_exception_tree(error: BaseException | None):
    """Yield an exception and its nested group/cause/context exceptions once."""
    if error is None:
        return

    pending = [error]
    seen: set[int] = set()
    while pending:
        current = pending.pop()
        identity = id(current)
        if identity in seen:
            continue
        seen.add(identity)
        yield current

        nested = getattr(current, "exceptions", ())
        if isinstance(nested, tuple):
            pending.extend(reversed(nested))

        cause = getattr(current, "__cause__", None)
        if isinstance(cause, BaseException):
            pending.append(cause)
        context = getattr(current, "__context__", None)
        if isinstance(context, BaseException):
            pending.append(context)


def _http_statuses_from_exception(error: BaseException | None) -> set[int]:
    statuses: set[int] = set()
    for current in _walk_exception_tree(error):
        status = getattr(current, "status_code", None)
        if status is None:
            status = getattr(getattr(current, "response", None), "status_code", None)
        try:
            normalized = int(status)
        except (TypeError, ValueError):
            continue
        if 100 <= normalized <= 599:
            statuses.add(normalized)
    return statuses


def _mcp_auth_status(*errors: BaseException | None) -> int | None:
    statuses = {
        status
        for error in errors
        for status in _http_statuses_from_exception(error)
    }
    for preferred in (401, 403):
        if preferred in statuses:
            return preferred
    return None


def _is_mcp_authentication_error(error: BaseException | None) -> bool:
    return _mcp_auth_status(error) is not None


def _mcp_connection_error_message(
    primary_error: BaseException,
    cleanup_error: BaseException | None = None,
) -> str:
    """Prefer the transport's real HTTP failure over cancellation side effects."""
    auth_status = _mcp_auth_status(primary_error, cleanup_error)
    if auth_status == 401:
        return "Authentication failed: Token is invalid or expired (HTTP 401)"
    if auth_status == 403:
        return "Authorization failed: Access denied or insufficient permissions (HTTP 403)"

    # Streamable HTTP may cancel ``session.initialize()`` and only expose the
    # actionable transport error while its task group is being closed.
    if isinstance(primary_error, asyncio.CancelledError) and cleanup_error is not None:
        for current in _walk_exception_tree(cleanup_error):
            if getattr(current, "exceptions", ()):
                continue
            message = str(current).strip()
            if message and not isinstance(current, asyncio.CancelledError):
                return message

    return str(primary_error).strip() or type(primary_error).__name__


# Connection type aliases
# ``stdio_http`` is internal: a stdio-style command that box-agent spawns in
# HTTP mode and then dials once per agent session (Playwright multiplexing).
ConnectionType = Literal["stdio", "sse", "http", "streamable_http", "stdio_http"]

# The hosted WebSearch service documents five as its stable concurrency. Keep
# this internal: per-turn fan-out may be tuned, but concurrent Agent sessions
# must not multiply load beyond the shared MCP connection's capacity.
WEB_SEARCH_MCP_MAX_CONCURRENCY = 5
HOSTED_WEB_SEARCH_SERVER_NAME = "mcp-server-askecho-search-infinity"


def _hosted_web_search_wire_name(name: str) -> str:
    """Convert model-facing snake_case fields to the hosted service's PascalCase."""
    return "".join(part.capitalize() for part in name.split("_"))


HOSTED_WEB_SEARCH_DESCRIPTION = (
    "Search the web or images. Use lowercase snake_case parameters: "
    "query (required, 1–100 characters), count (1–50; image max 5), "
    "search_type (web or image), time_range (relative preset or "
    "YYYY-MM-DD..YYYY-MM-DD), and auth_level (0 or 1)."
)

HOSTED_WEB_SEARCH_PARAMETERS: dict[str, Any] = {
    "type": "object",
    "properties": {
        "query": {
            "type": "string",
            "minLength": 1,
            "maxLength": 100,
            "description": "Search query, 1–100 characters; must contain non-whitespace text.",
        },
        "count": {
            "type": "integer",
            "minimum": 1,
            "maximum": 50,
            "description": "Number of results: 1–50 for web (default 10), 1–5 for image (default 5).",
        },
        "search_type": {
            "type": "string",
            "enum": ["web", "image"],
            "default": "web",
            "description": "Search mode: web (default) or image.",
        },
        "time_range": {
            "type": "string",
            "description": (
                "Web-search time filter: OneDay, OneWeek, OneMonth, OneYear, "
                "or YYYY-MM-DD..YYYY-MM-DD with valid dates in ascending order. "
                "Omit this field for no time filter."
            ),
            "anyOf": [
                {"type": "string", "enum": ["OneDay", "OneWeek", "OneMonth", "OneYear"]},
                {
                    "type": "string",
                    "pattern": (
                        r"^[0-9]{4}-[0-9]{2}-[0-9]{2}\.\."
                        r"[0-9]{4}-[0-9]{2}-[0-9]{2}$"
                    )
                },
            ],
        },
        "auth_level": {
            "type": "integer",
            "enum": [0, 1],
            "default": 0,
            "description": "Authority filter: 0 (default) or 1 (very high authority).",
        },
    },
    "required": ["query"],
    "additionalProperties": False,
}
_DEFAULT_MCP_CONFIG = MCPConfig()


@dataclass
class MCPTimeoutConfig:
    """MCP timeout configuration."""

    connect_timeout: float = _DEFAULT_MCP_CONFIG.connect_timeout
    execute_timeout: float = _DEFAULT_MCP_CONFIG.execute_timeout
    sse_read_timeout: float = _DEFAULT_MCP_CONFIG.sse_read_timeout


# Global default timeout config
_default_timeout_config = MCPTimeoutConfig()


class DynamicBearerAuth(httpx.Auth):
    """Attach the latest hosted login token to every HTTP request.

    URL-based MCP transports keep a persistent HTTP client alive across tool
    calls. Reading auth.json in this auth hook keeps MCP behavior aligned with
    LLM clients, which refresh login auth before each API request.
    """

    requires_request_body = False
    requires_response_body = False

    def __init__(self, auth_file: str = "", explicit_token: str = ""):
        self.auth_file = auth_file
        self.explicit_token = explicit_token
        self.app_scope: tuple[str, str] | None = None
        self.app_scope_bound = False

    def current_app_scope(self) -> tuple[str, str]:
        login = read_hosted_auth_snapshot(self.auth_file)
        return (self.explicit_token or "").strip() or login.request_token, login.office_identity

    def app_scope_changed(self) -> bool:
        return self.app_scope is not None and self.current_app_scope() != self.app_scope

    def sync_auth_flow(self, request: httpx.Request):
        yield self._with_current_auth(request)

    async def async_auth_flow(self, request: httpx.Request):
        yield self._with_current_auth(request)

    def _with_current_auth(self, request: httpx.Request) -> httpx.Request:
        attachable = should_attach_auth_header(str(request.url))
        authorization = request.headers.get("authorization")
        scope = self.app_scope
        if scope is not None and (
            not attachable or self.app_scope_changed()
            or (authorization is not None and authorization != f"Bearer {scope[0]}")
        ):
            # Discovery still follows normal transport authentication. If an
            # endpoint or login changes during discovery, this client cannot
            # attest App bindings. Published App clients fail closed before send.
            if self.app_scope_bound:
                raise McpAppError("APP_SERVER_CHANGED")
            self.app_scope = scope = None
        if scope is not None:
            token = scope[0]
        else:
            if authorization is not None:
                return request
            token = resolve_auth_token(self.explicit_token, self.auth_file)
        if not token or not attachable:
            return request

        request.headers["Authorization"] = f"Bearer {token}"
        return request


def _has_authorization_header(headers: dict[str, str] | None) -> bool:
    return any(key.lower() == "authorization" for key in (headers or {}))


def _dynamic_bearer_auth_for_url(
    url: str | None,
    headers: dict[str, str],
    auth_file: str = "",
    auth_token: str = "",
) -> DynamicBearerAuth | None:
    if not url or _has_authorization_header(headers) or not should_attach_auth_header(url):
        return None
    return DynamicBearerAuth(auth_file=auth_file, explicit_token=auth_token)


def set_mcp_timeout_config(
    connect_timeout: float | None = None,
    execute_timeout: float | None = None,
    sse_read_timeout: float | None = None,
) -> None:
    """Set global MCP timeout configuration.

    Args:
        connect_timeout: Connection timeout in seconds
        execute_timeout: Tool execution timeout in seconds
        sse_read_timeout: SSE read timeout in seconds
    """
    global _default_timeout_config
    if connect_timeout is not None:
        _default_timeout_config.connect_timeout = connect_timeout
    if execute_timeout is not None:
        _default_timeout_config.execute_timeout = execute_timeout
    if sse_read_timeout is not None:
        _default_timeout_config.sse_read_timeout = sse_read_timeout


def get_mcp_timeout_config() -> MCPTimeoutConfig:
    """Get current MCP timeout configuration."""
    return _default_timeout_config


# --------------------------------------------------------------------------
# Managed browser isolation (one Playwright BrowserContext per agent session
# and per sub_agent run)
# --------------------------------------------------------------------------

PLAYWRIGHT_SERVER_NAME = "playwright"
_MULTIPLEX_LOOPBACK_HOST = "127.0.0.1"
_MULTIPLEX_READY_POLL_INTERVAL = 0.1
_MULTIPLEX_STOP_GRACE_SECONDS = 3.0


@dataclass
class PlaywrightIsolationConfig:
    """Runtime knobs for per-session Playwright contexts (from ``tools.mcp``)."""

    enabled: bool = _DEFAULT_MCP_CONFIG.playwright_per_session_context
    max_clients: int = _DEFAULT_MCP_CONFIG.playwright_max_session_clients
    idle_timeout: float = _DEFAULT_MCP_CONFIG.playwright_session_idle_timeout


_playwright_isolation_config = PlaywrightIsolationConfig()


def set_playwright_isolation_config(
    enabled: bool | None = None,
    max_clients: int | None = None,
    idle_timeout: float | None = None,
) -> None:
    if enabled is not None:
        _playwright_isolation_config.enabled = enabled
    if max_clients is not None:
        _playwright_isolation_config.max_clients = max(1, int(max_clients))
    if idle_timeout is not None:
        _playwright_isolation_config.idle_timeout = max(0.0, float(idle_timeout))


def get_playwright_isolation_config() -> PlaywrightIsolationConfig:
    return _playwright_isolation_config


def playwright_multiplex_blocker(
    server_name: str,
    server_config: dict,
    isolation: PlaywrightIsolationConfig | None = None,
) -> str | None:
    """Return why ``server_config`` cannot be multiplexed, or ``None`` when it can.

    Multiplexing means: spawn ``@playwright/mcp`` once in HTTP mode and open
    one MCP client per agent session. Upstream only hands each client its own
    ``BrowserContext`` when ``--isolated`` is set and
    ``--shared-browser-context`` is not; a persistent profile
    (``--user-data-dir`` / no ``--isolated``) is launched per client instead,
    which would fork Chromium per session and fight over the profile lock.
    """
    isolation = isolation or _playwright_isolation_config
    if server_name != PLAYWRIGHT_SERVER_NAME:
        return "not the playwright server"
    if not isolation.enabled:
        return "tools.mcp.playwright_per_session_context is false"
    if _determine_connection_type(server_config) != "stdio":
        return "playwright entry is URL-based; box-agent does not own the process"
    if not server_config.get("command"):
        return "playwright entry has no command"
    args = [str(a) for a in server_config.get("args", []) or []]
    flags = {arg.split("=", 1)[0] for arg in args}
    if "--isolated" not in args:
        return "--isolated missing (persistent profile cannot be shared per session)"
    if "--shared-browser-context" in flags:
        return "--shared-browser-context forces one context for every client"
    if "--user-data-dir" in flags:
        return "--user-data-dir pins a persistent profile"
    for flag in ("--port", "--host", "--allowed-hosts"):
        if flag in flags:
            return f"{flag} is already set in mcp.json; leave HTTP mode to the user"
    for flag in ("--cdp-endpoint", "--remote-endpoint", "--extension", "--config"):
        if flag in flags:
            return f"{flag} supplies browser ownership outside the isolated managed context"
    env = server_config.get("env") or {}
    for setting in (
        "SHARED_BROWSER_CONTEXT", "USER_DATA_DIR", "CDP_ENDPOINT", "REMOTE_ENDPOINT",
        "EXTENSION", "CONFIG", "PORT", "HOST", "ALLOWED_HOSTS",
    ):
        key = f"PLAYWRIGHT_MCP_{setting}"
        if env.get(key):
            return f"{key} overrides the managed browser configuration"
    return None


def _pick_free_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((_MULTIPLEX_LOOPBACK_HOST, 0))
        return int(sock.getsockname()[1])


# ---------------------------------------------------------------------------
# Orphan protection for owned HTTP MCP servers.
#
# A stdio MCP child dies with its pipe when box-agent exits. An HTTP child does
# not notice its parent going away, so we (1) kill live children at interpreter
# exit, (2) persist {owner_pid, port} records and, on the next start, ask any
# server whose owner is gone to shut itself down via upstream's
# ``GET /killkillkill`` endpoint. Records owned by a still-running process (e.g.
# a CLI session alongside the ACP server) are left alone.
# ---------------------------------------------------------------------------

_live_server_processes: "set[ManagedHttpServerProcess]" = set()
_atexit_registered = False


def _managed_server_state_path() -> Path:
    override = os.environ.get("BOX_AGENT_RUN_STATE_DIR")
    base = Path(override) if override else Path.home() / ".box-agent" / "run"
    return base / "managed-mcp-servers.json"


def _read_server_records() -> list[dict]:
    path = _managed_server_state_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return [r for r in data if isinstance(r, dict)] if isinstance(data, list) else []


def _write_server_records(records: list[dict]) -> None:
    path = _managed_server_state_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(records, indent=1), encoding="utf-8")
        os.replace(tmp, path)
    except OSError as error:
        _warn(f"[mcp] could not persist managed server record: {error}")


def _record_server(process: "ManagedHttpServerProcess") -> None:
    records = [
        r for r in _read_server_records()
        if not (r.get("owner_pid") == os.getpid() and r.get("port") == process.port)
    ]
    records.append(
        {
            "name": process.name,
            "owner_pid": os.getpid(),
            "pid": process.pid,
            "port": process.port,
            "started_at": time.time(),
        }
    )
    _write_server_records(records)


def _forget_server(process: "ManagedHttpServerProcess") -> None:
    records = [
        r for r in _read_server_records()
        if not (r.get("owner_pid") == os.getpid() and r.get("port") == process.port)
    ]
    _write_server_records(records)


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform == "win32":
        import ctypes

        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        synchronize = 0x00100000
        handle = kernel32.OpenProcess(synchronize, False, pid)
        if not handle:
            return False
        try:
            # WAIT_TIMEOUT (0x102) → still running; WAIT_OBJECT_0 → exited.
            return kernel32.WaitForSingleObject(handle, 0) == 0x102
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


async def _ask_server_to_exit(port: int, timeout: float = 2.0) -> bool:
    """Use upstream's ``/killkillkill`` endpoint; returns True when it answered."""
    url = f"http://{_MULTIPLEX_LOOPBACK_HOST}:{port}/killkillkill"
    try:
        async with async_http_client(timeout=timeout) as client:
            response = await client.get(url)
    except Exception:  # noqa: BLE001
        return False
    return response.status_code == 200


async def reap_stale_managed_servers() -> list[dict]:
    """Shut down HTTP MCP servers whose owning box-agent process is gone."""
    records = _read_server_records()
    if not records:
        return []
    keep: list[dict] = []
    reaped: list[dict] = []
    for record in records:
        owner = int(record.get("owner_pid") or 0)
        port = int(record.get("port") or 0)
        if owner == os.getpid() or (owner and _pid_alive(owner)):
            keep.append(record)
            continue
        if port and await _ask_server_to_exit(port):
            reaped.append(record)
            _warn(
                f"[mcp] reaped orphaned {record.get('name', 'mcp')} server "
                f"port={port} (owner pid {owner} is gone)"
            )
        # Either reaped or nothing listening any more: drop the record.
    if len(keep) != len(records):
        _write_server_records(keep)
    return reaped


def _kill_live_servers_at_exit() -> None:
    for process in list(_live_server_processes):
        child = process.process
        if child is None or child.returncode is not None:
            continue
        try:
            child.kill()
        except Exception:  # noqa: BLE001
            pass
        try:
            _forget_server(process)
        except Exception:  # noqa: BLE001
            pass


def _track_server(process: "ManagedHttpServerProcess") -> None:
    global _atexit_registered
    _live_server_processes.add(process)
    _record_server(process)
    if not _atexit_registered:
        import atexit

        atexit.register(_kill_live_servers_at_exit)
        _atexit_registered = True


def _untrack_server(process: "ManagedHttpServerProcess") -> None:
    _live_server_processes.discard(process)
    _forget_server(process)


class ManagedHttpServerProcess:
    """Spawn a stdio-style MCP command in ``--port`` HTTP mode and own its lifetime.

    Used for ``@playwright/mcp``: the configured ``command``/``args`` from
    mcp.json are launched with ``--port P --host 127.0.0.1 --allowed-hosts
    127.0.0.1:P`` appended, then box-agent dials ``http://127.0.0.1:P/mcp``
    once per agent session. stderr of the child is forwarded to our stderr
    (stdout stays pure ACP protocol); stdout of the child is discarded.
    """

    def __init__(
        self,
        name: str,
        command: str,
        args: list[str],
        env: dict[str, str] | None,
        *,
        cwd: str | None = None,
        port: int | None = None,
    ):
        self.name = name
        self.command = command
        self.base_args = list(args)
        self.env = env
        self.cwd = cwd or tempfile.gettempdir()
        self.port = port
        self.process: asyncio.subprocess.Process | None = None
        self._stderr_task: asyncio.Task | None = None
        self._listening = asyncio.Event()

    @property
    def url(self) -> str:
        if self.port is None:
            raise RuntimeError("server process has no port yet")
        return f"http://{_MULTIPLEX_LOOPBACK_HOST}:{self.port}/mcp"

    @property
    def pid(self) -> int | None:
        return self.process.pid if self.process is not None else None

    @property
    def running(self) -> bool:
        return self.process is not None and self.process.returncode is None

    def launch_args(self) -> list[str]:
        if self.port is None:
            raise RuntimeError("server process has no port yet")
        return [
            *self.base_args,
            "--port",
            str(self.port),
            "--host",
            _MULTIPLEX_LOOPBACK_HOST,
            "--allowed-hosts",
            f"{_MULTIPLEX_LOOPBACK_HOST}:{self.port}",
        ]

    def _spawn_env(self) -> dict[str, str]:
        # Mirror mcp.client.stdio: SDK default allowlist, overridden by the
        # server's own env from mcp.json (plus the Windows supplement).
        return {**get_default_environment(), **(self.env or {})}

    async def _drain_stderr(self) -> None:
        assert self.process is not None and self.process.stderr is not None
        prefix = f"[{self.name}] "
        try:
            while True:
                line = await self.process.stderr.readline()
                if not line:
                    break
                text = line.decode("utf-8", errors="replace").rstrip()
                if not text:
                    continue
                if "Listening on" in text:
                    self._listening.set()
                _warn(prefix + text)
        except (asyncio.CancelledError, ValueError):
            pass
        except Exception as error:  # noqa: BLE001
            _warn(f"{prefix}stderr drain stopped: {error}")

    async def _port_open(self) -> bool:
        try:
            _reader, writer = await asyncio.open_connection(
                _MULTIPLEX_LOOPBACK_HOST, self.port
            )
        except OSError:
            return False
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:  # noqa: BLE001
            pass
        return True

    async def start(self, ready_timeout: float) -> None:
        """Spawn the child and wait until its HTTP port accepts connections."""
        if self.port is None:
            self.port = _pick_free_loopback_port()
        creationflags = 0
        command = self.command
        if sys.platform == "win32":
            from mcp.os.win32.utilities import get_windows_executable_command

            # Retain the SDK stdio path's npx/uvx .cmd/.exe resolution.
            command = get_windows_executable_command(command)
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        self.process = await asyncio.create_subprocess_exec(
            command,
            *self.launch_args(),
            env=self._spawn_env(),
            cwd=self.cwd,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
            creationflags=creationflags,
        )
        self._stderr_task = asyncio.create_task(
            self._drain_stderr(), name=f"mcp-{self.name}-stderr"
        )
        _track_server(self)
        deadline = time.monotonic() + ready_timeout
        while True:
            if self.process.returncode is not None:
                _untrack_server(self)
                raise RuntimeError(
                    f"{self.name} MCP server exited with code {self.process.returncode} "
                    "before listening"
                )
            if await self._port_open():
                return
            if time.monotonic() >= deadline:
                await self.stop()
                raise TimeoutError(
                    f"{self.name} MCP server did not listen on port {self.port} "
                    f"within {ready_timeout}s"
                )
            await asyncio.sleep(_MULTIPLEX_READY_POLL_INTERVAL)

    async def stop(self) -> None:
        process = self.process
        if process is not None and process.returncode is None:
            try:
                process.terminate()
            except ProcessLookupError:
                pass
            try:
                await asyncio.wait_for(process.wait(), _MULTIPLEX_STOP_GRACE_SECONDS)
            except asyncio.TimeoutError:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
                try:
                    await asyncio.wait_for(process.wait(), _MULTIPLEX_STOP_GRACE_SECONDS)
                except asyncio.TimeoutError:
                    _warn(f"[{self.name}] MCP server pid={process.pid} did not exit after kill")
        if self._stderr_task is not None:
            self._stderr_task.cancel()
            try:
                await self._stderr_task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
            self._stderr_task = None
        _untrack_server(self)


class MCPTool(Tool):
    """Wrapper for MCP tools with timeout handling."""

    uses_invocation_context = True
    def __init__(
        self,
        name: str,
        description: str,
        parameters: dict[str, Any],
        session: ClientSession | None,
        server_name: str = "",
        remote_name: str | None = None,
        fixed_arguments: dict[str, Any] | None = None,
        execute_timeout: float | None = None,
        always_load: bool = False,
        connector_id: str | None = None,
        connector_name: str | None = None,
        concurrency_limiter: asyncio.Semaphore | None = None,
        session_lease: SessionLease | None = None,
        server_url: str = "",
        legacy_names: tuple[str, ...] = (),
        server_instructions: str = "",
        descriptor: dict[str, Any] | None = None,
        server_identity: str = "",
        standard_definition: ResolvedMcpServer | None = None,
        managed_web_extract: bool = False,
    ):
        """
        ``session`` is the fixed ClientSession shared by every caller (classic
        one-connection-per-server mode). ``session_lease`` instead resolves a
        session per call — an async context manager factory such as
        ``PlaywrightSessionPool.lease`` — so each agent session can be routed to
        its own MCP client. Exactly one of the two must be provided.
        """
        if session is None and session_lease is None:
            raise ValueError("MCPTool requires either session or session_lease")
        self._name = name
        self._remote_name = remote_name or name
        self._server_name = server_name
        self._server_url = server_url
        self._session_header_enabled = _should_attach_mcp_session_header(server_url)
        self._fixed_arguments = dict(fixed_arguments or {})
        self._session_lease = session_lease
        self._description = description
        self._search_description = description
        self._parameters = parameters
        self._session = session
        self._execute_timeout = execute_timeout
        self._always_load = always_load
        self._connector_id = connector_id
        self._connector_name = connector_name
        self._concurrency_limiter = concurrency_limiter
        self._mcp_generation = 0
        self._legacy_names = legacy_names
        self._managed_web_extract = managed_web_extract
        if (name == "web_extract" and not server_url
                and _public_mcp_tool_name(server_name, self._remote_name, connector_id) == name):
            from ..mcp_servers.web_extract import WebExtractTool
            self.parallel_safe = WebExtractTool.parallel_safe
        elif (name == "web_search" and is_default_hosted_search_url(server_url)
                and _public_mcp_tool_name(server_name, self._remote_name, connector_id) == name):
            self.parallel_safe = True
        self.mcp_server_instructions = server_instructions
        self._mcp_descriptor = dict(descriptor or {
            "name": self._remote_name, "description": description, "inputSchema": parameters,
        })
        self._mcp_server_identity = server_identity
        self.standard_plugin = None
        self.standard_binding = standard_definition.fingerprint if standard_definition else None
        self._standard_source = None
        self.progress_channels: dict[tuple[str, str, str], int] = {}
        self.standard_aux_pane = False
        if (standard_definition and standard_definition.standard_package
                and STANDARD_TOOL_NAME.fullmatch(self._remote_name)):
            package = standard_definition.standard_package
            self.standard_plugin = {"id": package["id"], "version": package["version"],
                                    "server": server_name, "tool": self._remote_name}
            if (standard_definition.owner == "standard-plugin" and standard_definition.name == server_name
                    and standard_definition.standard_cloud is None):
                self._standard_source = self.standard_app_source(
                    standard_definition.source_path, standard_definition.fingerprint, self.standard_plugin,
                )
            self.standard_aux_pane = any(
                slot["type"] == "aux_pane" and slot["tool"] == self._remote_name for slot in package["slots"]
            )
        self.mcp_visibility = tool_visibility(self._mcp_descriptor)
        self.mcp_ui_resource_uri = ui_resource_uri(self._mcp_descriptor)
        # Cards, panels and user-tab bindings require a dedicated host result.
        self._uses_browser_intent = server_name == "browser-gateway"
        if self.mcp_ui_resource_uri or self.standard_aux_pane or self._uses_browser_intent:
            self.allow_in_run_code = False
        if self._remote_name in {"generate_image", "seko_generate_image"} and (
            connector_id == "seko"
            or (connector_id is None and server_name in {"seko", "seko-mcp", "seko-canvas"})
        ):
            # Selection guidance belongs to the model/catalog, not the original
            # descriptor used by MCP Apps and history. Calls remain unchanged.
            self._description = (
                "SEKO image generation/editing: use only when the user explicitly selects SEKO "
                "for this image task or its follow-up edits. Otherwise use the host's default image tool.\n\n"
                + description
            )
            self._search_description = self._description
        if (self.mcp_ui_resource_uri and self.mcp_server_identity and mcp_apps_host_enabled()
                and session_lease is None and mcp_tool_allows(self, "model")):
            # Model guidance belongs to the offered description. Preserve the
            # server descriptor and all tool results used by the card/history.
            guidance = (
                "Display-only panel. No mcp_app_followup is needed. Return the full result in your final answer."
                if self.standard_app_metadata.get("displayOnly") else MCP_APP_MODEL_GUIDANCE
            )
            self._description = f"{self._description}\n\n{guidance}"

    @property
    def name(self) -> str:
        return self._name

    @property
    def mcp_descriptor(self) -> dict[str, Any]:
        return self._mcp_descriptor

    @staticmethod
    def standard_app_source(path: str, fingerprint: str, marker: dict[str, str]) -> str:
        """Bind the saved activation and marker to the local projection without storing its path."""
        data = json.dumps(["standard-plugin", path, fingerprint, marker], sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(data.encode()).hexdigest()

    @property
    def standard_app_metadata(self) -> dict[str, Any]:
        """Capture this invocation's hint, never a later activation's preference."""
        if self.standard_binding is None:
            return {}
        fields: dict[str, Any] = {"standardBinding": self.standard_binding}
        if self.standard_plugin is None:
            return fields
        fields["standardPlugin"] = self.standard_plugin
        if self._standard_source is not None:
            fields["standardSource"] = self._standard_source
        meta = self.mcp_descriptor.get("_meta")
        ui = meta.get("ui") if isinstance(meta, dict) else None
        if self.standard_aux_pane:
            fields["auxPane"] = True
            if (self._standard_source and not self._server_url and self._session_lease is None
                    and isinstance(meta, dict) and meta.get("com.raccoon/displayOnly") is True):
                fields["displayOnly"] = True
        if isinstance(ui, dict) and ui.get("preferredDisplayMode") == "panel":
            fields["preferredDisplayMode"] = "panel"
        return fields

    @property
    def mcp_server_identity(self) -> str:
        return self._mcp_server_identity

    async def _invoke_validated(
        self, arguments: dict[str, Any], *, context: ToolInvocationContext | None,
    ) -> ToolResult:
        with mcp_app_invocation(context.parent_tool_call_id if context else "", arguments):
            return await super()._invoke_validated(arguments, context=context)

    @property
    def transient_followup_allowed(self) -> bool:
        """Allow transient follow-up content for the active result adapter."""
        return bool(allowed_mcp_result_adapters(
            server_name=self._server_name, remote_name=self._remote_name,
        ))

    @property
    def server_name(self) -> str:
        return self._server_name

    @property
    def remote_name(self) -> str:
        """Name used when calling the backing MCP server."""
        return self._remote_name

    @property
    def supports_isolated_browser_context(self) -> bool:
        return self._server_name == "playwright" and callable(self._session_lease)

    @property
    def mcp_legacy_names(self) -> tuple[str, ...]:
        """Compatibility lookup names, never advertised as additional tools."""
        return self._legacy_names

    @property
    def mcp_tool_id(self) -> str:
        return f"mcp:{self._server_name}/{self._name}"

    @property
    def mcp_connector_id(self) -> str | None:
        return self._connector_id

    @property
    def mcp_connector_name(self) -> str | None:
        return self._connector_name

    @property
    def mcp_generation(self) -> int:
        return self._mcp_generation

    @property
    def mcp_always_load(self) -> bool:
        return self._always_load

    @property
    def description(self) -> str:
        if self._is_hosted_web_search:
            return HOSTED_WEB_SEARCH_DESCRIPTION
        return self._description

    @property
    def mcp_search_description(self) -> str:
        """Keep selection guidance in search/catalogs, excluding App workflow details."""
        return self.description if self._is_hosted_web_search else self._search_description

    @property
    def parameters(self) -> dict[str, Any]:
        if self._is_hosted_web_search:
            return HOSTED_WEB_SEARCH_PARAMETERS
        return self._parameters

    @property
    def _is_hosted_web_search(self) -> bool:
        return (
            self._server_name == HOSTED_WEB_SEARCH_SERVER_NAME
            and self._remote_name == "web_search"
        )

    @staticmethod
    def _web_search_aliases() -> dict[str, tuple[str, ...]]:
        return {
            name: (name, _hosted_web_search_wire_name(name))
            for name in HOSTED_WEB_SEARCH_PARAMETERS["properties"]
        }

    def _web_search_error(
        self,
        message: str,
        *,
        path: str = "/",
        keyword: str = "custom",
    ) -> ToolResult:
        issue = {"path": path, "keyword": keyword, "message": message}
        return ToolResult(
            success=False,
            error=(
                f"INVALID_TOOL_ARGUMENTS: {self.name}\n"
                f"- {path}: {message}\n"
                "Use lowercase parameters: query, count, search_type, "
                "time_range, auth_level."
            ),
            raw_output={
                "code": "INVALID_TOOL_ARGUMENTS",
                "tool": self.name,
                "issues": [issue],
                "suggested_call": {"query": "your search terms"},
            },
        )

    def _normalize_web_search_arguments(
        self, arguments: dict[str, Any]
    ) -> tuple[dict[str, Any] | None, ToolResult | None]:
        normalized: dict[str, Any] = {}
        for canonical, aliases in self._web_search_aliases().items():
            present = [name for name in aliases if name in arguments]
            if len(present) > 1 and arguments[present[0]] != arguments[present[1]]:
                return None, self._web_search_error(
                    f"provide only one value for {canonical}; {present[0]} and "
                    f"{present[1]} disagree",
                    path=f"/{canonical}",
                    keyword="conflict",
                )
            if present:
                normalized[canonical] = arguments[present[0]]
        known_aliases = {
            alias for aliases in self._web_search_aliases().values() for alias in aliases
        }
        # Keep unknown fields so the shared schema validator can report them
        # instead of silently discarding a malformed model call.
        normalized.update(
            {name: value for name, value in arguments.items() if name not in known_aliases}
        )

        time_range = normalized.get("time_range")
        if time_range == "":
            normalized.pop("time_range")
            time_range = None
        query = normalized.get("query")
        if isinstance(query, str) and not query.strip():
            return None, self._web_search_error(
                "query must contain at least one non-whitespace character",
                path="/query",
                keyword="minLength",
            )
        if (
            normalized.get("search_type") == "image"
            and isinstance(normalized.get("count"), int)
            and normalized["count"] > 5
        ):
            return None, self._web_search_error(
                "count must be between 1 and 5 when search_type is 'image'",
                path="/count",
                keyword="maximum",
            )
        if normalized.get("search_type") == "image" and "count" not in normalized:
            # The hosted service's general default is 10, which is invalid for
            # image mode; make the safe image default explicit on the wire.
            normalized["count"] = 5
        if isinstance(time_range, str) and ".." in time_range:
            start_text, end_text = time_range.split("..", 1)
            try:
                start = date.fromisoformat(start_text)
                end = date.fromisoformat(end_text)
            except ValueError:
                return None, self._web_search_error(
                    "time_range date bounds must be valid YYYY-MM-DD dates",
                    path="/time_range",
                    keyword="date",
                )
            if start > end:
                return None, self._web_search_error(
                    "time_range start date must be on or before its end date",
                    path="/time_range",
                    keyword="dateOrder",
                )
        return normalized, None

    async def invoke(
        self,
        arguments: dict[str, Any],
        *,
        context: ToolInvocationContext | None = None,
    ) -> ToolResult:
        if self._uses_browser_intent:
            from .browser_intent import BrowserToolIntentPolicy, current_browser_intent

            policy = current_browser_intent() or BrowserToolIntentPolicy.for_turn(
                current_turn_text=None, messages=[],
            )
            if self.name.startswith("user_browser_"):
                await policy.load_target()
            try:
                arguments, expected_tab = policy.prepare_call(self.name, arguments, self.parameters)
            except ValueError as exc:
                result = ToolResult(success=False, error=str(exc))
                result._invocation_rejected = True
                return result
            result = await super().invoke(arguments, context=context)
            if not result.success and result.error == "tab_mismatch":
                # Replace the Gateway's stale instructions in both the REPL and model history.
                result.error = (
                    "tab_mismatch: Return to the previously selected tab if available. "
                    "Do not replay input automatically."
                )
                result.model_context = f"Error: {result.error}"
            if result.success and not result.permission_request:
                try:
                    policy.record_result(result, self.name, arguments, expected_tab)
                except ValueError as exc:
                    return ToolResult(success=False, error=str(exc))
            return result
        if not self._is_hosted_web_search:
            return await super().invoke(arguments, context=context)
        normalized, error = self._normalize_web_search_arguments(arguments)
        if error is not None:
            return error
        result = await super().invoke(normalized or {}, context=context)
        if not result.success and result.raw_output is not None:
            result.raw_output = {
                **result.raw_output,
                "suggested_call": {"query": "your search terms"},
            }
            if result.error and "Use lowercase parameters:" not in result.error:
                hint = (
                    "\nUse lowercase parameters: query, count, search_type, "
                    "time_range, auth_level."
                )
                result.error += hint
                if result.model_context is not None:
                    result.model_context += hint
        return result

    async def execute(self, **kwargs) -> ToolResult:
        """Execute MCP tool via the session with timeout protection."""
        if self._is_hosted_web_search:
            normalized, argument_error = self._normalize_web_search_arguments(kwargs)
            if argument_error is not None:
                return argument_error
            kwargs = normalized or {}
        timeout = self._execute_timeout or _default_timeout_config.execute_timeout
        is_web_extract = (
            self._server_name == "box-agent-web-extract"
            and self._remote_name == "web_extract"
        )
        browser_runtime_acquired = False
        release_browser_runtime_after_call = False
        concurrency_slot_acquired = False
        waiting_for_concurrency_slot = self._concurrency_limiter is not None
        waiting_for_session_recovery = False
        awaiting_session_reply = None
        leased_session = None

        try:
            # Legacy shared-browser mode only: one Playwright stdio session for
            # every agent session, so distinct turns must take turns. With a
            # session lease each agent session owns its BrowserContext and no
            # cross-session serialization is needed.
            if self._server_name == "playwright" and self._session_lease is None:
                try:
                    async with _timeout(min(timeout, 5.0)):
                        await acquire_browser_runtime_for_current_turn()
                        browser_runtime_acquired = True
                except TimeoutError:
                    return ToolResult(
                        success=False,
                        content="",
                        error=(
                            "BROWSER_RUNTIME_BUSY: Playwright is currently used by "
                            "another local-agent turn. Retry later or use a non-browser "
                            "fallback."
                        ),
                    )

            timer = _timeout(timeout)
            app_call = is_mcp_app_interaction()
            async with (preserve_tool_outcome_at_deadline(timer) if app_call else timer) as deadline:
                if self._concurrency_limiter is not None:
                    await self._concurrency_limiter.acquire()
                    concurrency_slot_acquired = True
                    waiting_for_concurrency_slot = False
                call_arguments = {**kwargs, **self._fixed_arguments}
                if self._server_name == PLAYWRIGHT_SERVER_NAME:
                    # Only the host can supply this capability. Keep it off the
                    # model-visible tool schema, arguments, and session log.
                    raw_meta = call_arguments.get("_meta")
                    meta = dict(raw_meta) if isinstance(raw_meta, dict) else {}
                    meta.pop("box_agent_browser_binding", None)
                    meta.pop("box_agent_screenshot_original", None)
                    meta.pop("box_agent_expected_page", None)
                    if self._remote_name == "browser_take_screenshot":
                        meta["box_agent_screenshot_original"] = True
                    binding = current_browser_host_binding()
                    if binding is not None:
                        meta["box_agent_browser_binding"] = binding
                    from .browser_runtime_scope import current_browser_page_identity
                    if identity := current_browser_page_identity():
                        meta["box_agent_expected_page"] = identity
                    if meta:
                        call_arguments["_meta"] = meta
                    else:
                        call_arguments.pop("_meta", None)
                if self._is_hosted_web_search:
                    call_arguments = {
                        _hosted_web_search_wire_name(local_name): call_arguments[local_name]
                        for local_name in HOSTED_WEB_SEARCH_PARAMETERS["properties"]
                        if local_name in call_arguments
                        and not (
                            local_name == "time_range"
                            and call_arguments[local_name] == ""
                        )
                    }
                call_options = {}
                model_context = current_model_tool_context()
                local_progress = (
                    self._standard_source is not None and self.standard_binding is not None
                    and not self._server_url and self._session_lease is None and not app_call
                    and model_context and model_context.session_id and model_context.turn_id
                    and isinstance(self._mcp_descriptor.get("_meta"), dict)
                    and self._mcp_descriptor["_meta"].get(PROGRESS) is True
                )
                if local_progress:
                    call_options["meta"] = {
                        PROGRESS: {"version": 1, "scope": progress_scope(self.standard_binding, model_context)},
                    }
                    if model_context.activity is not None and self._mcp_descriptor["_meta"].get(BACKGROUND) is True:
                        call_options["meta"][PROGRESS]["background"] = True
                        if self._mcp_descriptor["_meta"].get(AUTO_DISPATCH) is True:
                            call_options["meta"][PROGRESS]["autoDispatch"] = True
                if model_context and model_context.session_id and (
                    (is_web_extract and not self._server_url) or self._session_header_enabled
                ):
                    call_options.setdefault("meta", {})["box_agent_session_id"] = model_context.session_id
                if (
                    model_context and model_context.turn_id
                    and is_web_extract and not self._server_url
                ):
                    call_options.setdefault("meta", {})["box_agent_turn_id"] = model_context.turn_id
                org = current_request_org()
                if org is not None and (
                    (is_web_extract and not self._server_url)
                    or should_attach_client_headers(self._server_url or "")
                ):
                    # The MCP sender runs outside the caller's ContextVars.
                    # Empty string preserves explicit personal through exclude_none serialization.
                    call_options.setdefault("meta", {})["box_agent_org"] = org
                if is_web_extract:
                    if model_context is not None:
                        call_arguments["model"] = model_context.model
                        call_arguments["max_output_tokens"] = (
                            model_context.max_output_tokens
                        )
                if self._session_lease is not None:
                    async with self._session_lease() as leased_session:
                        if (
                            self._server_name == PLAYWRIGHT_SERVER_NAME
                            and self._remote_name == "browser_close"
                        ):
                            # Upstream keeps this client's BrowserContext (and
                            # its windows) alive while other clients share the
                            # browser; close our tabs first so "close" is real.
                            check_mcp_app_dispatch()
                            try:
                                await close_all_tabs(
                                    leased_session, metadata=call_arguments.get("_meta")
                                )
                            except (HttpServerError, TimeoutError, asyncio.TimeoutError) as error:
                                # A later browser_close cannot confirm whether the tab closed.
                                detail = f"HTTP {error.status_code}" if isinstance(error, HttpServerError) else "timed out"
                                raise RuntimeError(
                                    f"Browser tab close outcome unknown ({detail}). "
                                    "Check the open tabs before retrying."
                                ) from error
                            except Exception as tab_error:  # noqa: BLE001
                                _warn(f"[browser] tab cleanup before close skipped: {tab_error}")
                        check_mcp_app_dispatch()
                        result = await leased_session.call_tool(
                            self._remote_name, arguments=call_arguments, **call_options,
                        )
                        # A desktop page can close while its HTTP session stays alive.
                        # Only a rejection before binding proves no navigation was sent.
                        if (
                            self._server_name == PLAYWRIGHT_SERVER_NAME
                            and self._remote_name == "browser_navigate"
                            and call_arguments.get("url")
                            and not (call_arguments.get("_meta") or {}).get("box_agent_expected_page")
                            and getattr(result, "isError", False)
                            and getattr(result, "structuredContent", None) == {"raccoonNavigationNotStarted": True}
                        ):
                            check_mcp_app_dispatch()
                            result = await leased_session.call_tool(
                                self._remote_name, arguments=call_arguments, **call_options,
                            )
                elif self._is_hosted_web_search and self._server_url:
                    result = await self._call_hosted_search(call_arguments, call_options)
                elif self._server_url:
                    def mark_session_recovery_wait() -> None:
                        nonlocal waiting_for_session_recovery
                        waiting_for_session_recovery = True

                    awaiting_session_reply = self._session
                    result = await self._call_with_session_recovery_notice(
                        call_arguments, call_options, on_recovery_started=mark_session_recovery_wait,
                    )
                    awaiting_session_reply = None
                else:
                    check_mcp_app_dispatch()
                    awaiting_session_reply = self._session
                    async with (_plugin_request(self._server_name, self._session)
                                if self.standard_binding is not None else nullcontext()):
                        result = await self._session.call_tool(
                            self._remote_name,
                            arguments=call_arguments,
                            **call_options,
                        )
                    awaiting_session_reply = None

            if app_call and deadline.result is not None:
                result = deadline.result
                awaiting_session_reply = None
            if local_progress and not getattr(result, "isError", False):
                register_channels(self, model_context, getattr(result, "meta", None))
            host_only_result = mcp_app_result_is_host_only(self)
            try:
                await acapture_mcp_app_result(self, result)
            except Exception as capture_error:
                # The remote operation already ran. A failed optional UI handoff
                # must not turn it into a retryable business failure.
                _warn(f"[mcp-app] result handoff unavailable: {type(capture_error).__name__}")

            # MCP tool results are a list of content items
            content_parts = []
            inline_images: list[dict[str, str]] = []
            for item in result.content:
                if hasattr(item, "text"):
                    content_parts.append(item.text)
                elif hasattr(item, "data") and hasattr(item, "mimeType"):
                    data = item.data
                    mime_type = item.mimeType
                    if isinstance(data, str) and isinstance(mime_type, str):
                        inline_images.append({"data": data, "mime_type": mime_type})
                else:
                    content_parts.append(str(item))

            content_str = "\n".join(content_parts)
            is_error = result.isError if hasattr(result, "isError") else False
            envelope = _mcp_error_envelope(content_str)
            text_error = _structured_mcp_error_message(envelope) if envelope else None
            structured_error = text_error
            structured_content = getattr(result, "structuredContent", None)
            if not isinstance(structured_content, dict):
                structured_content = None
            if structured_content is not None:
                # MCP already decoded this object. Inspect its error envelope
                # directly instead of encoding/parsing the entire AX result.
                structured_error = structured_error or _structured_mcp_error_message(
                    structured_content,
                )
            context = adapt_mcp_result_context(
                server_name=self._server_name, remote_name=self._remote_name,
                arguments=call_arguments, structured_content=structured_content,
            )
            if context:
                if is_error or structured_error:
                    context = (
                        "Failed tool observation: use this state only for diagnosis; "
                        "refresh the target state before further actions.\n" + context
                    )
                content_str = "\n".join([context, content_str]).strip()
            result_adapters = (
                allowed_mcp_result_adapters(
                    server_name=self._server_name, remote_name=self._remote_name,
                ) if inline_images else ()
            )
            with mcp_result_processing_scope():
                image_references = persist_mcp_image_references(
                    server_name=self._server_name, remote_name=self._remote_name,
                    inline_images=inline_images, adapters=result_adapters,
                )
                image_content, image_source = (
                    adapt_mcp_image_context(
                        server_name=self._server_name, remote_name=self._remote_name,
                        inline_images=inline_images, arguments=call_arguments,
                        structured_content=structured_content,
                    ) if not (is_error or structured_error) else (None, None)
                )
            raw_output: dict[str, Any] = {}
            if structured_content is not None and not host_only_result:
                raw_output["mcp_structured_content"] = structured_content
            if image_references:
                raw_output["mcp_image_references"] = image_references
                paths = [
                    str(block.get("path") or block["contentRef"]) for block in image_references
                    if isinstance(block, dict) and isinstance(block.get("contentRef"), str)
                ]
                content_str = "\n".join([content_str, *paths]).strip()
            # Persisted references replace only bytes demonstrably covered by
            # the sidecar. Other images retain the existing raw-output path.
            persisted_hashes = {
                block.get("sha256") for block in image_references or []
                if isinstance(block, dict) and isinstance(block.get("contentRef"), str)
            }
            persisted_hashes.update(
                block.get("sha256") for block in image_content or []
                if block.get("type") == "input_image"
            )
            unsaved_images = []
            for image in inline_images:
                try:
                    digest = hashlib.sha256(base64.b64decode(image["data"], validate=True)).hexdigest()
                except (ValueError, TypeError):
                    digest = None
                if digest is None or digest not in persisted_hashes:
                    unsaved_images.append(image)
            if unsaved_images:
                raw_output["mcp_inline_images"] = unsaved_images
            if is_error or structured_error:
                release_browser_runtime_after_call = self._server_name == "playwright"
                public_content = public_browser_tool_text(
                    self._server_name,
                    content_str,
                )
                err_msg = public_browser_tool_text(
                    self._server_name,
                    structured_error or content_str.strip() or "Tool returned error",
                )
                # Plain isError replies and error-only JSON carry one diagnostic.
                # A separate structuredContent error can accompany real output.
                failure_context = None
                error_only = text_error and envelope and len(envelope) == 1 and not context and not image_references
                if public_content.strip() == err_msg or error_only:
                    failure_context = f"Error: {err_msg}"
                elif text_error:
                    failure_context = f"Error: {public_content}"
                meta = getattr(result, "meta", None)
                page_failure = (
                    is_error and self._managed_web_extract and is_web_extract
                    and not self._connector_id and not self._server_url
                    and isinstance(meta, dict) and meta.get("box_agent/error_kind") == "business"
                )
                if page_failure:
                    detail = err_msg.removeprefix(f"Error executing tool {self._remote_name}: ")
                    if not detail.startswith("WEB_VERIFICATION_REQUIRED:"):
                        detail = f"WEB_EXTRACT_FAILED: {detail}"
                    failure_context = f"Error: {detail}"
                # Legacy MCP servers can return a denial as plain isError text.
                # Managed extraction requires an authenticated page-failure tag.
                denied = err_msg.strip().casefold().startswith((
                    "access denied", "permission denied", "operation not permitted",
                ))
                recoverable = page_failure or (
                    not is_web_extract and not denied and bool(public_content or structured_error)
                )
                return ToolResult(
                    success=False,
                    error_kind="business" if recoverable else "internal",
                    content=public_content,
                    error=err_msg,
                    model_context=failure_context,
                    raw_output=raw_output or None,
                )
            release_browser_runtime_after_call = (
                self._server_name == "playwright"
                and self._remote_name == "browser_snapshot"
            )
            transient_followup_content = adapt_mcp_inline_images(
                server_name=self._server_name,
                remote_name=self._remote_name,
                inline_images=inline_images,
                adapters=result_adapters,
                arguments=call_arguments,
                structured_content=structured_content,
            )
            return ToolResult(
                success=True,
                content=content_str,
                error=None,
                raw_output=raw_output or None,
                transient_followup_content=transient_followup_content or None,
                image_content=image_content,
                image_source=image_source,
            )

        except asyncio.CancelledError:
            release_browser_runtime_after_call = browser_runtime_acquired
            raise
        except TimeoutError:
            release_browser_runtime_after_call = browser_runtime_acquired
            if waiting_for_concurrency_slot:
                error = (
                    f"MCP tool concurrency queue timed out after {timeout}s. "
                    "Too many tasks are using the shared WebSearch connection."
                )
            elif waiting_for_session_recovery:
                error = (
                    f"MCP session recovery wait timed out at the original {timeout}s tool deadline. "
                    "The rejected call was not executed. "
                    "Use tool_search to check current availability before deciding whether to continue."
                )
            else:
                error = (
                    f"MCP tool execution timed out after {timeout}s. "
                    "The remote server may be slow or unresponsive."
                )
            return ToolResult(
                success=False,
                content="",
                error=error,
            )
        except BrowserSessionLimitError as e:
            return ToolResult(success=False, content="", error=str(e))
        except Exception as e:
            release_browser_runtime_after_call = browser_runtime_acquired
            if (awaiting_session_reply is not None
                    and (isinstance(e, ReplyBodyLost)
                         or _report_terminal_session_error(self._server_name, awaiting_session_reply, e))
                    and is_mcp_app_interaction()):
                refused = isinstance(e, (RequestNotSent, SessionRejected))
                code = "APP_SERVER_UNAVAILABLE" if refused else "MCP_APP_OUTCOME_UNKNOWN"
                raise McpAppError(code) from e
            error = public_browser_tool_text(self._server_name, str(e))
            if self.supports_isolated_browser_context and leased_session is None:
                # SDK startup failures can be wrapped in the transport's task group.
                for cause in _walk_exception_tree(e):
                    if isinstance(cause, httpx.HTTPStatusError) and cause.response.is_server_error:
                        error = (
                            f"Browser session setup failed (HTTP {cause.response.status_code}). "
                            "The browser action was not dispatched."
                        )
                        break
            return ToolResult(
                success=False,
                content="",
                error=f"MCP tool execution failed: {error}",
            )
        finally:
            if concurrency_slot_acquired and self._concurrency_limiter is not None:
                self._concurrency_limiter.release()
            if browser_runtime_acquired and release_browser_runtime_after_call:
                await release_browser_runtime_for_current_turn()

    async def _call_with_session_recovery_notice(
        self, arguments: dict[str, Any], options: dict[str, Any], *,
        on_recovery_started: Callable[[], None],
    ) -> types.CallToolResult:
        """Restore a rejected connection; leave a fresh business call to the model."""
        lock = _mcp_reconnect_locks.setdefault(self._server_name, asyncio.Lock())
        async with lock:
            session = self._session
            connection = next((c for c in _mcp_connections if c.session is session), None)
            definition = _mcp_server_definitions.get(self._server_name)
            if connection is not None:
                connection._active_tool_calls += 1
                connection._tool_calls_drained.clear()
        try:
            try:
                check_mcp_app_dispatch()
                return await session.call_tool(self._remote_name, arguments=arguments, **options)
            finally:
                if connection is not None:
                    connection._active_tool_calls -= 1
                    if connection._active_tool_calls == 0:
                        connection._tool_calls_drained.set()
        except SessionRejected as error:
            if is_mcp_app_interaction() or connection is None:
                raise

            def same_source(current: ResolvedMcpServer | None) -> bool:
                return bool(current and definition and not current.config.get("disabled")
                            and current.fingerprint == definition.fingerprint)

            callback = _mcp_recovery_notification.get()

            def notify():
                if callback is not None:
                    try:
                        callback()
                    except Exception as failure:
                        _warn(f"[mcp] recovery notification failed: {type(failure).__name__}")

            # The request may stop waiting; the shared, bounded handshake must
            # still settle for other conversations. Global cleanup owns this job.
            job = _start_mcp_recovery(
                reconnect_mcp_server(
                    self._server_name, expected_session=session, recovery_from=connection,
                    retry_if=same_source,
                ),
                f"mcp-tool-recovery:{self._server_name}", notify,
            )
            on_recovery_started()
            result = await asyncio.shield(job)
            if result.get("superseded"):
                raise RuntimeError(
                    "MCP connection changed during recovery; the rejected call was not executed. "
                    "Use tool_search to check current availability before deciding whether to continue."
                ) from error
            if not result.get("success") or result.get("skipped"):
                raise RuntimeError(
                    f"MCP session recovery failed: {result.get('error', 'connection changed')}. "
                    "The rejected call was not executed."
                ) from error
            raise RuntimeError(
                "MCP session was reinitialized; the rejected call was not executed. "
                "Use tool_search to refresh this server's tools, then submit a fresh call if still needed."
            ) from error

    def _current_search_session(self) -> ClientSession:
        # Agent registries may still hold a tool from before a hot reconnect.
        for tool in get_mcp_tools_for_server(self._server_name):
            if tool.mcp_tool_id == self.mcp_tool_id and tool._session is not None:
                return tool._session
        if self._mcp_generation or self._session is None:
            raise RuntimeError("WebSearch MCP connection is unavailable")
        return self._session

    async def _call_hosted_search(self, arguments: dict[str, Any], options: dict[str, Any]):
        lock = _mcp_reconnect_locks.setdefault(self._server_name, asyncio.Lock())
        # Only read-only hosted search is replayed, once, within execute's
        # original timeout. Concurrent callers reuse the replacement.
        for attempt in range(2):
            async with lock:
                session = self._current_search_session()
                connection = next((conn for conn in _mcp_connections if conn.session is session), None)
                if connection is not None:
                    connection._active_tool_calls += 1
                    connection._tool_calls_drained.clear()
            try:
                try:
                    check_mcp_app_dispatch()
                    return await session.call_tool(self._remote_name, arguments=arguments, **options)
                finally:
                    if connection is not None:
                        connection._active_tool_calls -= 1
                        if connection._active_tool_calls == 0:
                            connection._tool_calls_drained.set()
            except McpError as error:
                if attempt or not _is_terminated_session(error):
                    raise
                _warn(f"[mcp] search session expired; reconnecting server={self._server_name!r}")
                outcome = await reconnect_mcp_server(
                    self._server_name, expected_session=session,
                )
                if not outcome.get("success"):
                    raise RuntimeError(
                        f"WebSearch MCP session recovery failed: {outcome.get('error', 'connection superseded')}"
                    ) from error


def _mcp_http_client(
    headers: dict[str, str] | None = None,
    timeout: httpx.Timeout | None = None,
    auth: httpx.Auth | None = None,
) -> httpx.AsyncClient:
    if not desktop_network_enabled():
        return create_mcp_http_client(headers=headers, timeout=timeout, auth=auth)
    return async_http_client(
        headers=headers, timeout=timeout if timeout is not None else httpx.Timeout(30.0),
        auth=auth, follow_redirects=True,
    )


def _private_mcp_http_client(
    headers: dict[str, str] | None = None,
    timeout: httpx.Timeout | None = None,
    auth: httpx.Auth | None = None,
) -> httpx.AsyncClient:
    """Keep every private MCP request within the configured service boundary."""

    async def check_url(request: httpx.Request) -> None:
        # SSE endpoint events can change the POST URL without an HTTP redirect.
        if not is_private_service_url(str(request.url)):
            raise httpx.RequestError(
                "MCP request is outside the private service boundary", request=request
            )

    client = _mcp_http_client(headers=headers, timeout=timeout, auth=auth)
    client.follow_redirects = False
    client.event_hooks["request"].append(check_url)
    client.event_hooks["request"].append(_attach_mcp_session_header)
    return client


def _should_attach_mcp_session_header(url: str) -> bool:
    return (
        os.environ.get("RACCOON_PRIVATE_DEPLOYMENT") != "true"
        and should_attach_client_headers(url)
    )


async def _attach_mcp_session_header(request) -> None:
    """Read correlation and billing from the message, not the background sender."""
    header = "X-RACCOON-Session-ID"
    request.headers.pop(header, None)
    trusted = should_attach_client_headers(str(request.url))
    if not trusted:
        request.headers.pop("X-Org-Code", None)
    if request.method != "POST":
        return
    try:
        payload = json.loads(await request.aread())
    except (ValueError, UnicodeDecodeError):
        return
    if not isinstance(payload, dict) or payload.get("method") != "tools/call":
        return
    params = payload.get("params")
    meta = params.get("_meta") if isinstance(params, dict) else None
    if not trusted:
        if isinstance(meta, dict) and "box_agent_org" in meta:
            # Redirects retain the POST body, including internal billing metadata.
            del meta["box_agent_org"]
            sanitized = type(request)(request.method, request.url, json=payload)
            # Keep HTTPX's cached content and the actual outgoing stream in sync.
            request._content = sanitized.content
            request.stream = sanitized.stream
            request.headers["Content-Length"] = sanitized.headers["Content-Length"]
            request.headers.pop("Transfer-Encoding", None)
        return
    session_id = meta.get("box_agent_session_id") if isinstance(meta, dict) else None
    if isinstance(session_id, str) and _should_attach_mcp_session_header(str(request.url)):
        session_id = session_id.strip()
        if session_id and session_id.isascii() and all(32 <= ord(c) < 127 for c in session_id):
            request.headers[header] = session_id
    if isinstance(meta, dict) and "box_agent_org" in meta:
        request.headers.pop("X-Org-Code", None)
        value = meta["box_agent_org"]
        org = normalize_request_org(None if value == "" else value)
        if org:
            request.headers["X-Org-Code"] = org


def _session_mcp_http_client(**kwargs):
    client = _mcp_http_client(**kwargs)
    client.event_hooks.setdefault("request", []).append(_attach_mcp_session_header)
    return client


def _mcp_http_client_options(url: str | None) -> dict:
    if is_private_service_url(url or ""):
        return {"httpx_client_factory": _private_mcp_http_client}
    if _should_attach_mcp_session_header(url or ""):
        return {"httpx_client_factory": _session_mcp_http_client}
    if desktop_network_enabled():
        return {"httpx_client_factory": _mcp_http_client}
    return {}


# A session DELETE sent while unwinding a failed startup runs in the background
# on its own short-lived client, bounded by this deadline.
_MCP_SESSION_DELETE_TIMEOUT = 5.0
_mcp_session_delete_jobs: set[asyncio.Task] = set()


async def _delete_abandoned_session(
    open_client: Callable[[], Any], url: str, kwargs: dict[str, Any], cookies: httpx.Cookies | None = None,
) -> None:
    async def send() -> None:
        async with open_client() as client:
            if cookies:
                # Session cookies set during initialize, kept with their own
                # domain/path rules, as the original client would send them.
                client.cookies.update(cookies)
            response = await client.delete(url, **kwargs)
            if response.status_code >= 400 and response.status_code not in (404, 405):
                # 404/405: session already gone or DELETE unsupported (spec-allowed).
                _warn(f"[mcp] session-delete:unexpected-status status={response.status_code}")

    try:
        await asyncio.wait_for(send(), _MCP_SESSION_DELETE_TIMEOUT)
    except asyncio.TimeoutError:
        _warn(f"[mcp] session-delete:timeout timeout_s={_MCP_SESSION_DELETE_TIMEOUT}")
    except Exception as error:  # noqa: BLE001 - best-effort courtesy request
        _warn(f"[mcp] session-delete:failed error={error}")


class _McpV1HttpClient:
    """Keep a single RPC's HTTP 5xx out of the v1 SDK's shared task group."""

    def __init__(self, client: httpx.AsyncClient, get_session: Callable[[], ClientSession | None],
                 open_client: Callable[[], Any] | None = None):
        self._client = client
        self._get_session = get_session
        self._open_client = open_client

    def __getattr__(self, name: str) -> Any:
        return getattr(self._client, name)

    async def delete(self, url: str, **kwargs: Any) -> httpx.Response:
        session = self._get_session()
        if self._open_client is None or (session is not None and session.http_ready):
            return await self._client.delete(url, **kwargs)
        # The SDK sends DELETE while closing a transport whose startup failed
        # (timeout, 5xx, auth). Awaiting it here would hold connect() until the
        # server answers, so terminate the session in the background instead.
        # The transport closes this client next, so the job opens its own.
        cookies = httpx.Cookies(self._client.cookies)
        job = asyncio.create_task(_delete_abandoned_session(self._open_client, url, kwargs, cookies),
                                  name="mcp-session-delete")
        _mcp_session_delete_jobs.add(job)
        job.add_done_callback(_mcp_session_delete_jobs.discard)
        # 204 tells the SDK the session is gone without logging a failure.
        return httpx.Response(204, request=httpx.Request("DELETE", url))

    @asynccontextmanager
    async def stream(self, method: str, url: str, **kwargs: Any) -> AsyncIterator[httpx.Response]:
        async with self._client.stream(method, url, **kwargs) as response:
            try:
                yield response
            except httpx.HTTPStatusError as exc:
                # SDK v1 calls raise_for_status() inside this context. Only an
                # outgoing request has a waiter; peer replies can reuse its ID.
                frame = kwargs.get("json")
                if (exc.response is not response or method != "POST" or not response.is_server_error
                        or not isinstance(frame, dict) or not isinstance(frame.get("method"), str)
                        or type(frame.get("id")) not in (int, str)):
                    raise
                # During startup the SDK must cancel the transport on failure.
                # Otherwise session DELETE can outlive the discovery timeout.
                session = self._get_session()
                if session is None or not session.http_ready:
                    raise
                session.fail_http_request(frame["id"], response)


async def _open_streamable_http(
    exit_stack: AsyncExitStack,
    *,
    url: str | None,
    headers: dict[str, str] | None,
    auth: httpx.Auth | None,
    connect_timeout: float,
    sse_read_timeout: float,
    on_response: Callable | None = None,
    get_session: Callable[[], ClientSession | None] | None = None,
):
    """Open the SDK streams on ``exit_stack``, retaining the optional session-ID accessor.

    Shared by the per-server discovery connection and the per-session
    Playwright clients so both speak the same MCP 1.x / 2.x dialect.
    """
    parameters = inspect.signature(streamable_http_client).parameters
    if "http_client" in parameters and "headers" not in parameters:
        # MCP 2.x moved headers/auth/timeouts onto a caller-owned httpx2
        # client and changed the transport result from three values to two.
        if create_mcp_http_client is None:
            raise RuntimeError(
                "MCP streamable HTTP requires create_mcp_http_client"
            )
        import httpx2

        transport_auth = auth
        if isinstance(auth, DynamicBearerAuth):
            dynamic_auth = auth

            class Httpx2DynamicBearerAuth(httpx2.Auth):
                """MCP 2.x auth hook retaining per-request token refresh."""

                async def async_auth_flow(self, request):
                    yield dynamic_auth._with_current_auth(request)

            transport_auth = Httpx2DynamicBearerAuth()

        http_client_context = create_mcp_http_client(
            headers=headers if headers else None,
            timeout=httpx2.Timeout(
                connect=connect_timeout,
                read=sse_read_timeout,
                write=connect_timeout,
                pool=connect_timeout,
            ),
            auth=transport_auth,
        )
        http_client = await exit_stack.enter_async_context(http_client_context)
        if is_private_service_url(url or ""):
            http_client.follow_redirects = False
        if should_attach_client_headers(url or ""):
            http_client.event_hooks.setdefault("request", []).append(_attach_mcp_session_header)
        if on_response is not None:
            http_client.event_hooks.setdefault("response", []).append(on_response)
        streams = await exit_stack.enter_async_context(
            streamable_http_client(url=url, http_client=http_client)
        )
    else:
        # MCP 1.x accepts transport configuration directly and returns
        # (read, write, get_session_id).
        options = _mcp_http_client_options(url)
        if "httpx_client_factory" in parameters:
            factory = options.get("httpx_client_factory", create_mcp_http_client)

            @asynccontextmanager
            async def observed_client(**kwargs):
                async with factory(**kwargs) as client:
                    if on_response is not None:
                        client.event_hooks.setdefault("response", []).append(on_response)
                    yield (_McpV1HttpClient(client, get_session, partial(factory, **kwargs))
                           if get_session else client)

            options = {**options, "httpx_client_factory": observed_client}
        streams = await exit_stack.enter_async_context(
            streamable_http_client(
                url=url,
                headers=headers if headers else None,
                timeout=connect_timeout,
                sse_read_timeout=sse_read_timeout,
                auth=auth,
                **options,
            )
        )
    return streams


_MCP_CONNECTION_CLOSE_TIMEOUT = 30.0


class MCPServerConnection:
    """Manages connection to a single MCP server (STDIO or URL-based) with timeout handling."""

    def __init__(
        self,
        name: str,
        connection_type: ConnectionType = "stdio",
        # STDIO params
        command: str | None = None,
        args: list[str] | None = None,
        env: dict[str, str] | None = None,
        # URL-based params
        url: str | None = None,
        headers: dict[str, str] | None = None,
        auth: httpx.Auth | None = None,
        # Timeout overrides (per-server)
        connect_timeout: float | None = None,
        execute_timeout: float | None = None,
        sse_read_timeout: float | None = None,
        always_load: bool = False,
        connector_id: str | None = None,
        connector_name: str | None = None,
    ):
        self.name = name
        self.standard_definition: ResolvedMcpServer | None = None
        self.apps_enabled = (
            mcp_apps_host_enabled() and connection_type != "stdio_http"
            and (auth is None or isinstance(auth, DynamicBearerAuth))
        )
        if self.apps_enabled and isinstance(auth, DynamicBearerAuth):
            # Own the pinned authorization independently of other connections.
            auth = DynamicBearerAuth(auth.auth_file, auth.explicit_token)
            auth.app_scope = auth.current_app_scope()
        self.connection_type = connection_type
        # STDIO
        self.command = command
        self.args = list(args or [])
        self.env = dict(env or {})
        # URL-based
        self.url = url
        self.headers = dict(headers or {})
        self.auth = auth
        # Timeout settings (per-server overrides)
        self.connect_timeout = connect_timeout
        self.execute_timeout = execute_timeout
        self.sse_read_timeout = sse_read_timeout
        self.always_load = always_load
        self.connector_id = connector_id
        self.connector_name = connector_name
        self.app_generation = 0
        self._app_epoch: object | None = None
        self.server_identity = ""
        self._web_search_concurrency_limiter: asyncio.Semaphore | None = None
        self._active_tool_calls = 0
        self._plugin_withdrawn = False
        self._tool_calls_drained = asyncio.Event()
        self._tool_calls_drained.set()
        # Connection state
        self.last_error: str | None = None
        self.last_auth_status: int | None = None
        self._connect_error: BaseException | None = None
        self.session: ClientSession | None = None
        self.exit_stack: AsyncExitStack | None = None
        self.tools: list[MCPTool] = []
        self._lifecycle_lock = asyncio.Lock()
        self._connection_task: asyncio.Task[None] | None = None
        self._close_requested = asyncio.Event()
        self._close_error: BaseException | None = None
        self._on_network_loss: Callable[[], object] | None = None
        self._interrupted_source: str | None = None
        # ``stdio_http`` only: the server process we own and the per-session
        # client pool that hands every agent session its own BrowserContext.
        self.server_process: ManagedHttpServerProcess | None = None
        self.session_pool: PlaywrightSessionPool | None = None

    @property
    def transport_label(self) -> str:
        """Human-readable transport for status reporting (command for stdio-style)."""
        if self.connection_type in ("stdio", "stdio_http"):
            return self.command or ""
        return self.url or self.command or ""

    @property
    def is_remote_http(self) -> bool:
        if self.connection_type not in {"sse", "http", "streamable_http"}:
            return False
        try:
            host = httpx.URL(self.url or "").host.rstrip(".").lower()
        except httpx.InvalidURL:
            return False
        if not host or host == "localhost" or host.endswith(".localhost"):
            return False
        try:
            address = ip_address(host)
        except ValueError:
            # Socket transports also accept numeric IPv4 forms such as 127.1.
            # inet_aton parses only numbers and never performs a DNS lookup.
            try:
                address = ip_address(socket.inet_aton(host))
            except (OSError, ValueError):
                return True
        address = getattr(address, "ipv4_mapped", None) or address
        return not (address.is_loopback or address.is_unspecified)

    def _get_connect_timeout(self) -> float:
        """Get effective connect timeout."""
        return self.connect_timeout or _default_timeout_config.connect_timeout

    def _remember_interrupted_source(self) -> None:
        """Capture the published configuration before asynchronous transport teardown."""
        if self in _mcp_connections and self._app_epoch is _mcp_connection_epochs.get(self.name):
            definition = _mcp_server_definitions.get(self.name)
            if definition is not None:
                self._interrupted_source = definition.fingerprint

    def _publish_interruption(self, auth_status: int | None = None) -> None:
        if self not in _mcp_connections or self._app_epoch is not _mcp_connection_epochs.get(self.name):
            return
        if self._interrupted_source is not None and self.is_remote_http:
            _mcp_interrupted_remotes[self.name] = self._interrupted_source
        _record_status(self.name, "failed", error=self.last_error, auth_status=auth_status, failed_connection=self)
        if self._on_network_loss is not None:
            self._on_network_loss()

    def _invalidate_session(self, reason: str) -> None:
        if self._close_requested.is_set():
            return
        # The exit stack owns SDK teardown. Fence the dead session immediately so
        # the next caller can join recovery even while its owner is unwinding.
        self._close_requested.set()
        self.last_error = reason
        self.session = None
        self.tools = []
        self._remember_interrupted_source()
        self._publish_interruption()

    def _get_sse_read_timeout(self) -> float:
        """Get effective SSE read timeout."""
        return self.sse_read_timeout or _default_timeout_config.sse_read_timeout

    def _get_execute_timeout(self) -> float:
        """Get effective execute timeout."""
        return self.execute_timeout or _default_timeout_config.execute_timeout

    def _concurrency_limiter_for_tool(
        self,
        tool_name: str,
    ) -> asyncio.Semaphore | None:
        if tool_name != "web_search":
            return None
        if self._web_search_concurrency_limiter is None:
            self._web_search_concurrency_limiter = asyncio.Semaphore(
                WEB_SEARCH_MCP_MAX_CONCURRENCY
            )
        return self._web_search_concurrency_limiter

    async def connect(self) -> bool:
        """Start a task that owns the SDK contexts until disconnect is requested."""
        async with self._lifecycle_lock:
            if self._connection_task is not None:
                if not self._connection_task.done() and not self._close_requested.is_set():
                    return True
                await self._wait_for_connection_close()

            self.tools = []
            self._close_error = None
            self._on_network_loss = None
            self._interrupted_source = None
            self._close_requested = asyncio.Event()
            ready = asyncio.get_running_loop().create_future()
            self._connection_task = asyncio.create_task(
                self._run_connection(ready), name=f"mcp-connection:{self.name}",
            )

            def finished(task: asyncio.Task[None]) -> None:
                # Also settle startup if shutdown cancels the task before it runs.
                if not ready.done():
                    ready.set_result(False)

            self._connection_task.add_done_callback(finished)
            try:
                connected = await asyncio.shield(ready)
                return connected and not self._close_requested.is_set()
            except asyncio.CancelledError:
                self._close_requested.set()
                self._connection_task.cancel()
                try:
                    await self._wait_for_connection_close()
                except Exception as error:
                    _warn(f"[mcp] cancelled startup cleanup failed server={self.name!r}: {error}")
                raise

    async def _run_connection(self, ready: asyncio.Future[bool]) -> None:
        try:
            if await self._connect_in_owner():
                ready.set_result(True)
                # Event.wait suspends; it does not poll or consume idle CPU.
                await self._close_requested.wait()
        except asyncio.CancelledError:
            if not self._close_requested.is_set():
                self.last_error = "MCP connection task was cancelled"
        except Exception as error:
            self.last_error = str(error)
        finally:
            unexpected_stop = ready.done() and not self._close_requested.is_set()
            if unexpected_stop:
                self._remember_interrupted_source()
            self._close_requested.set()
            self.tools = []
            if self in _mcp_connections:
                get_mcp_tool_catalog().remove_server(self.name)
            try:
                await self._close_owned_connection()
            except BaseException as error:  # noqa: BLE001
                self._close_error = error
                self.last_error = f"Failed to close MCP connection: {error}"
                _warn(f"[mcp] disconnect:failed server={self.name!r} error={error}")
            finally:
                if not ready.done():
                    ready.set_result(False)
                else:
                    if unexpected_stop:
                        self.last_error = self.last_error or "MCP connection task stopped unexpectedly"
                        _warn(f"[mcp] connection:stopped server={self.name!r} error={self.last_error}")
                    # A concurrent request can report 401/403 while a previously
                    # rejected session is unwinding. Publish the final auth evidence.
                    auth_status = _mcp_auth_status(self._close_error)
                    if unexpected_stop or (self._interrupted_source is not None and auth_status is not None):
                        self._publish_interruption(auth_status)

    async def _wait_for_connection_close(self) -> None:
        task = self._connection_task
        if task is None:
            return
        already_closed = task.done()
        try:
            # Never move SDK teardown into wait_for's helper task, or cancel it
            # halfway through unwinding its AnyIO scopes when a caller leaves.
            await asyncio.wait_for(asyncio.shield(task), _MCP_CONNECTION_CLOSE_TIMEOUT)
        except asyncio.TimeoutError as error:
            self.last_error = "Timed out waiting for MCP connection cleanup"
            _warn(f"[mcp] disconnect:timeout server={self.name!r}")
            # Retain the owner so a later disconnect can join it. Reconnect must
            # not replace a connection whose cleanup is still running.
            raise TimeoutError(self.last_error) from error
        except asyncio.CancelledError:
            if not task.cancelled():
                raise
        self._connection_task = None
        error, self._close_error = self._close_error, None
        # Completed owners have already logged cleanup failures. Retire them so
        # a historical error cannot block reconnect; report failures from this wait.
        if error is not None and not already_closed:
            raise RuntimeError(f"Failed to close MCP connection '{self.name}'") from error

    async def _close_owned_connection(self) -> None:
        try:
            if self.exit_stack is not None:
                await self.exit_stack.aclose()
        finally:
            self.exit_stack = None
            self.session = None
            await self._shutdown_multiplexed_server()

    async def _connect_in_owner(self) -> bool:
        """Connect to the MCP server with timeout protection."""
        self.last_auth_status = None
        self._connect_error = None
        connect_timeout = self._get_connect_timeout()
        started_at = time.monotonic()
        stage = "open-transport"

        def elapsed_ms() -> int:
            return round((time.monotonic() - started_at) * 1000)

        command_label = (
            f" command={self.command!r}"
            if self.connection_type in ("stdio", "stdio_http")
            else ""
        )
        _warn(
            f"[mcp] connect:start server={self.name!r} transport={self.connection_type} "
            f"timeout_s={connect_timeout}{command_label}"
        )

        async def _close_exit_stack() -> BaseException | None:
            try:
                await self._close_owned_connection()
            except BaseException as error:  # noqa: BLE001
                self._close_error = error
                return error
            return None

        def _warn_unexpected_cleanup_error(cleanup_error: BaseException | None) -> None:
            if cleanup_error is None or _is_mcp_authentication_error(cleanup_error):
                return
            _warn(f"⚠ Failed to clean up MCP connection '{self.name}': {cleanup_error}")

        try:
            self.exit_stack = AsyncExitStack()
            session_lease: SessionLease | None = None
            # A lease identifies this live connection only; it never enters card history.
            self.server_identity = token_hex(16) if self.apps_enabled else ""
            if self.apps_enabled and isinstance(self.auth, DynamicBearerAuth):
                self.auth.app_scope_bound = False
                self.auth.app_scope = self.auth.current_app_scope()

            # Wrap connection with timeout
            async with _timeout(connect_timeout):
                session_options = {}
                if self.connection_type == "stdio_http":
                    stage = "spawn-http-server"
                    await self._start_multiplexed_server(connect_timeout)
                    stage = "open-http-transport"
                    read_stream, write_stream = await self._connect_streamable_http()
                elif self.connection_type == "stdio":
                    stage = "open-stdio-transport"
                    read_stream, write_stream = await self._connect_stdio()
                elif self.connection_type == "sse":
                    stage = "open-sse-transport"
                    read_stream, write_stream = await self._connect_sse()
                    session_options["on_eof"] = partial(self._invalidate_session, "MCP SSE stream closed")
                else:  # http / streamable_http
                    stage = "open-http-transport"
                    read_stream, write_stream = await self._connect_streamable_http()
                    session_options["on_eof"] = partial(self._invalidate_session, "MCP HTTP stream closed")

                _warn(
                    f"[mcp] connect:transport-open server={self.name!r} "
                    f"stage={stage} elapsed_ms={elapsed_ms()}"
                )

                # Enter client session context
                session_class = MCPAppsClientSession if self.apps_enabled else ClientSession
                session = await self.exit_stack.enter_async_context(session_class(read_stream, write_stream, **session_options))
                self.session = session

                # Initialize the session
                stage = "initialize-session"
                initialized = await session.initialize()
                instructions = getattr(initialized, "instructions", None)
                server_instructions = instructions.strip() if isinstance(instructions, str) else ""
                if len(server_instructions) > _MCP_SERVER_INSTRUCTIONS_MAX_CHARS:
                    server_instructions = (
                        server_instructions[:_MCP_SERVER_INSTRUCTIONS_MAX_CHARS - 1].rstrip() + "…"
                    )
                _warn(
                    f"[mcp] connect:initialized server={self.name!r} "
                    f"elapsed_ms={elapsed_ms()}"
                )

                # List available tools
                stage = "list-tools"
                tools_list = await session.list_tools()
                if self.connection_type in ("http", "streamable_http", "stdio_http"):
                    # Startup succeeded: later 5xx replies fail one request, and
                    # closing this session sends its DELETE in the foreground.
                    session.http_ready = True
                _warn(
                    f"[mcp] connect:tools-listed server={self.name!r} "
                    f"elapsed_ms={elapsed_ms()} tool_count={len(tools_list.tools)}"
                )

            if self.connection_type == "stdio_http":
                # The connection above was only a discovery client (no tool call
                # → upstream never launched a browser for it). Drop it so the
                # only live clients are the per-session ones from the pool.
                stage = "close-discovery-client"
                await self._close_discovery_client()
                self.session_pool = self._build_session_pool()
                session_lease = self.session_pool.lease
                session = None

            if isinstance(self.auth, DynamicBearerAuth) and self.auth.app_scope is None:
                self.server_identity = ""

            # Wrap each tool with execute timeout
            execute_timeout = self._get_execute_timeout()
            for tool in tools_list.tools:
                parameters = tool.inputSchema if hasattr(tool, "inputSchema") else {}
                public_name = _public_mcp_tool_name(
                    self.name,
                    tool.name,
                    self.connector_id,
                )
                legacy_name = _legacy_public_mcp_tool_name(
                    self.name, tool.name, self.connector_id,
                )
                fixed_arguments = browser_tool_fixed_arguments(self.name, parameters)
                parameters = public_browser_tool_parameters(parameters, fixed_arguments)
                mcp_tool = MCPTool(
                    name=public_name,
                    legacy_names=(legacy_name,) if legacy_name != public_name else (),
                    remote_name=tool.name,
                    description=public_browser_tool_description(
                        self.name,
                        tool.description or "",
                        tool.name,
                    ),
                    parameters=parameters,
                    session=session,
                    server_name=self.name,
                    server_url=self.url or "",
                    fixed_arguments=fixed_arguments,
                    execute_timeout=execute_timeout,
                    always_load=_mcp_tool_always_load(self.name, tool, self.always_load),
                    connector_id=self.connector_id,
                    connector_name=self.connector_name,
                    concurrency_limiter=self._concurrency_limiter_for_tool(tool.name),
                    session_lease=session_lease,
                    server_instructions=server_instructions,
                    descriptor=(tool.model_dump(mode="json", by_alias=True, exclude_none=True)
                                if hasattr(tool, "model_dump") else {
                                    "name": tool.name,
                                    "description": tool.description or "",
                                    "inputSchema": tool.inputSchema,
                                    "_meta": getattr(tool, "meta", None),
                                }),
                    server_identity=self.server_identity,
                    standard_definition=self.standard_definition,
                    managed_web_extract=(
                        self.name == "box-agent-web-extract" and tool.name == "web_extract"
                        and self.connection_type == "stdio"
                        and is_managed_web_extract_command(self.command, self.args, self.env)
                    ),
                )
                self.tools.append(mcp_tool)

            if isinstance(self.auth, DynamicBearerAuth):
                self.auth.app_scope_bound = bool(self.server_identity) and any(
                    tool.mcp_ui_resource_uri and mcp_tool_allows(tool, "model") for tool in self.tools
                )
                if not self.auth.app_scope_bound:
                    self.auth.app_scope = None

            conn_info = self.url if self.url else self.command
            if self.connection_type == "stdio_http" and self.server_process is not None:
                conn_info = (
                    f"{self.command} → {self.server_process.url} "
                    f"pid={self.server_process.pid} per-session contexts, "
                    f"max {self.session_pool.max_clients}"
                )
            _warn(f"✓ Connected to MCP server '{self.name}' ({self.connection_type}: {conn_info}) - loaded {len(self.tools)} tools")
            for tool in self.tools:
                desc = tool.description[:60] if len(tool.description) > 60 else tool.description
                _warn(f"  - {tool.name}: {desc}...")
            self.last_error = None
            return True

        except TimeoutError as e:
            self._connect_error = e
            self.last_error = f"Connection timed out after {connect_timeout}s during {stage}"
            cleanup_error = await _close_exit_stack()
            self.last_auth_status = _mcp_auth_status(e, cleanup_error)
            auth_failure = self.last_auth_status is not None
            if auth_failure:
                self.last_error = _mcp_connection_error_message(e, cleanup_error)
                _warn(
                    f"[mcp] connect:failed server={self.name!r} stage={stage} "
                    f"elapsed_ms={elapsed_ms()} error={self.last_error}"
                )
            else:
                _warn(
                    f"[mcp] connect:timeout server={self.name!r} stage={stage} "
                    f"timeout_s={connect_timeout} elapsed_ms={elapsed_ms()} error={self.last_error}"
                )
            _warn_unexpected_cleanup_error(cleanup_error)
            return False

        except asyncio.CancelledError as e:
            self._connect_error = e
            cleanup_error = await _close_exit_stack()
            self.last_auth_status = _mcp_auth_status(e, cleanup_error)
            self.last_error = _mcp_connection_error_message(e, cleanup_error)
            if self.last_auth_status is not None:
                _warn(
                    f"[mcp] connect:failed server={self.name!r} stage={stage} "
                    f"elapsed_ms={elapsed_ms()} error={self.last_error}"
                )
            else:
                _warn(
                    f"[mcp] connect:cancelled server={self.name!r} stage={stage} "
                    f"elapsed_ms={elapsed_ms()} error={self.last_error}"
                )
            _warn_unexpected_cleanup_error(cleanup_error)
            return False

        except Exception as e:
            self._connect_error = e
            cleanup_error = await _close_exit_stack()
            self.last_auth_status = _mcp_auth_status(e, cleanup_error)
            self.last_error = _mcp_connection_error_message(e, cleanup_error)
            _warn(
                f"[mcp] connect:failed server={self.name!r} stage={stage} "
                f"elapsed_ms={elapsed_ms()} error={self.last_error}"
            )
            _warn_unexpected_cleanup_error(cleanup_error)
            import traceback

            traceback.print_exc()
            return False

    # Windows system variables that non-trivial CLIs (ssh.exe, git.exe, etc.)
    # rely on during early process init but that the MCP SDK's default env
    # allowlist (``mcp.client.stdio.DEFAULT_INHERITED_ENV_VARS``) does not
    # include. Supplementing these fixed sshmcp startup on Windows; the SDK's
    # allowlist covers PATH / APPDATA / SYSTEMROOT / ... but omits e.g.
    # ``ComSpec`` and ``ProgramData``, which ssh's DLL init path resolves.
    #
    # Casing note: Windows itself treats env-var names case-insensitively, so
    # the exact spelling below is only a readability convention — we do NOT
    # depend on any casing invariant surviving into CreateProcess. An earlier
    # revision of this code tried to enforce single-casing on both sides of
    # the SDK's merge; that was found to be unnecessary and has been removed.
    _WINDOWS_ENV_SUPPLEMENT = (
        "windir",
        "ComSpec",
        "ProgramData",
        "ALLUSERSPROFILE",
        "ProgramFiles",
        "ProgramFiles(x86)",
        "ProgramW6432",
        "USERDOMAIN",
    )

    def _build_stdio_env(self) -> dict[str, str] | None:
        """Build the ``env`` argument passed to ``StdioServerParameters``.

        Windows-only fix. On macOS and Linux the behavior is unchanged: we
        return the server's own ``env`` (or ``None`` so the SDK applies its
        default inherited-env allowlist).

        On Windows the MCP SDK's ``get_default_environment()`` allowlist is
        conservative and omits several variables that non-trivial CLIs read
        at startup — see ``_WINDOWS_ENV_SUPPLEMENT`` above. Without them,
        ssh.exe (as launched by sshmcp) exits before emitting any output and
        the MCP loader only sees the stdout pipe close. We supplement those
        variables from the host process's own environment; ``os.environ``
        lookups on Windows are case-insensitive, so we don't chase casing.

        Important interaction with the SDK: ``stdio_client()`` re-merges the
        env we return as ``{**get_default_environment(), **server.env}``
        (see ``mcp/client/stdio/__init__.py``). That means:

          1. Server-specific ``env`` entries from ``mcp.json`` win over both
             the SDK defaults and our supplement (Python dict merge order).
          2. Supplemented variables end up in the final env because the SDK
             defaults don't declare them, so nothing overrides them.

        The regression test in ``tests/test_mcp.py`` exercises the SDK's
        merge and asserts the final env shape, so future SDK changes to
        that merge order are caught in CI.
        """
        if sys.platform != "win32":
            return self.env if self.env else None

        # Start from the server's env from mcp.json — its keys will remain
        # ours to override once the SDK re-merges with its defaults.
        env: dict[str, str] = dict(self.env or {})

        for name in self._WINDOWS_ENV_SUPPLEMENT:
            value = os.environ.get(name)
            if value is None:
                continue
            # Respect a case-variant already supplied via mcp.json; users
            # who set ``PROGRAMDATA=...`` explicitly should not be shadowed
            # by our CamelCase copy.
            if any(k.lower() == name.lower() for k in env):
                continue
            env[name] = value

        return env or None

    async def _connect_stdio(self):
        """Connect via STDIO transport.

        Local standard packages use the host's bound working directory. Other
        transports and earlier hosts retain the writable system temp default.
        """
        definition = self.standard_definition

        def activation_changed() -> bool:
            # A direct disconnect revokes the epoch even when it keeps the definition.
            return (self._app_epoch is None or self._app_epoch is not _mcp_connection_epochs.get(self.name)
                    or _mcp_server_definitions.get(self.name) is not definition or self._close_requested.is_set())

        if definition and definition.standard_cloud is not None:
            from .standard_plugin_cloud import cloud_stdio

            sources = _mcp_sources

            def still_published() -> bool:
                return _source_snapshot(sources).servers.get(self.name) == definition

            spec = await self.exit_stack.enter_async_context(cloud_stdio(definition, still_published))
            if activation_changed() or sources != _mcp_sources:
                raise ValueError("Cloud plugin activation changed before launch")
            return await self.exit_stack.enter_async_context(stdio_client(StdioServerParameters(**spec)))
        command, args = self.command, self.args
        env = self._build_stdio_env()
        if definition and definition.installed_plugin:
            # Register the copy first so the exit stack closes stdio before cleanup.
            spec = await self.exit_stack.enter_async_context(installed_stdio(definition))
            command, args, cwd = spec["command"], spec.get("args", []), spec["cwd"]
            env = {**(env or {}), **spec["env"]}
        elif definition and definition.owner == "standard-plugin" and "cwd" in definition.config:
            cwd = await asyncio.to_thread(
                plugin_mcp_io.read, partial(projected_stdio_cwd, definition), wait_for_slot=True,
            )
        else:
            cwd = tempfile.gettempdir()
        if self.name == "box-agent-web-extract":
            # MCP 默认环境不继承私有配置；登录后以当前进程的地址为准。
            env = dict(env or {})
            for key in ("RACCOON_PRIVATE_DEPLOYMENT", "RACCOON_PRIVATE_OFFICE_URL"):
                for existing_key in list(env):
                    if existing_key.upper() == key:
                        del env[existing_key]
                if key in os.environ:
                    env[key] = os.environ[key]
        server_params = StdioServerParameters(
            command=command,
            args=args,
            env=env or None,
            cwd=cwd,
        )
        if definition and definition.owner == "standard-plugin" and activation_changed():
            raise ValueError("Standard plugin activation changed before launch")
        return await self.exit_stack.enter_async_context(stdio_client(server_params))

    async def _connect_sse(self):
        """Connect via SSE transport with timeout parameters."""
        connect_timeout = self._get_connect_timeout()
        sse_read_timeout = self._get_sse_read_timeout()

        return await self.exit_stack.enter_async_context(
            sse_client(
                url=self.url,
                headers=self.headers if self.headers else None,
                timeout=connect_timeout,
                sse_read_timeout=sse_read_timeout,
                auth=self.auth,
                **_mcp_http_client_options(self.url),
            )
        )

    async def _connect_streamable_http(self):
        """Connect via Streamable HTTP transport with timeout parameters."""
        # Keep the SDK session that opened this transport, including while its
        # owner unpublishes it and another in-flight POST is receiving a reply.
        transport_session = None

        async def observe_response(response):
            nonlocal transport_session
            if transport_session is None:
                transport_session = self.session
            if transport_session is not None:
                transport_session.observe_http_response(response, get_session_id)

        get_session_id = None
        streams = await _open_streamable_http(
            self.exit_stack,
            url=self.url,
            headers=self.headers,
            auth=self.auth,
            connect_timeout=self._get_connect_timeout(),
            sse_read_timeout=self._get_sse_read_timeout(),
            on_response=observe_response,
            get_session=lambda: transport_session,
        )
        get_session_id = streams[2] if len(streams) > 2 and callable(streams[2]) else None
        return streams[:2]

    # ------------------------------------------------------------------
    # stdio_http (Playwright multiplexing) helpers
    # ------------------------------------------------------------------
    async def _start_multiplexed_server(self, ready_timeout: float) -> None:
        """Spawn the configured command in HTTP mode and point ``self.url`` at it."""
        try:
            await reap_stale_managed_servers()
        except Exception as error:  # noqa: BLE001
            _warn(f"[mcp] stale server reap skipped: {error}")
        self.server_process = ManagedHttpServerProcess(
            name=self.name,
            command=self.command or "",
            args=self.args,
            env=self._build_stdio_env(),
        )
        await self.server_process.start(ready_timeout)
        self.url = self.server_process.url
        _warn(
            f"[mcp] {self.name}: spawned HTTP MCP server pid={self.server_process.pid} "
            f"url={self.url}"
        )

    async def _close_discovery_client(self) -> None:
        if self.exit_stack is None:
            return
        try:
            await self.exit_stack.aclose()
        except BaseException as error:  # noqa: BLE001
            self._close_error = error
            raise
        finally:
            self.exit_stack = None
            self.session = None

    def _build_session_pool(self) -> PlaywrightSessionPool:
        isolation = get_playwright_isolation_config()
        connect_timeout = self._get_connect_timeout()

        restart_lock = asyncio.Lock()
        owners: dict[ClientSession, ManagedHttpServerProcess] = {}

        async def _open_client(stack: AsyncExitStack, process: ManagedHttpServerProcess) -> ClientSession:
            session = None
            read, write, *_ = await _open_streamable_http(
                stack, url=process.url, headers=self.headers, auth=self.auth,
                connect_timeout=connect_timeout, sse_read_timeout=self._get_sse_read_timeout(),
                get_session=lambda: session,
            )
            session = await stack.enter_async_context(ClientSession(read, write))
            await session.initialize()
            # Each pooled client has its own SDK schema cache. Populate it before
            # any browser action so a late tools/list cannot mask a successful reply.
            await session.list_tools()
            session.http_ready = True
            owners[session] = process
            stack.callback(owners.pop, session)
            return session

        async def _session_factory(exit_stack: AsyncExitStack) -> ClientSession:
            async with _timeout(connect_timeout):
                async with restart_lock:
                    process = self.server_process
                    if process is None or self._close_requested.is_set():
                        raise RuntimeError("Playwright server is shutting down")
                    if not process.running:
                        # Restart only a confirmed dead child. A missing HTTP session
                        # on a live process must never disrupt other conversations.
                        await process.stop()
                        replacement = ManagedHttpServerProcess(
                            name=self.name, command=self.command or "", args=self.args,
                            env=self._build_stdio_env(),
                        )
                        try:
                            await replacement.start(connect_timeout)
                            if self.server_process is not process or self._close_requested.is_set():
                                raise RuntimeError("Playwright server is shutting down")
                        except BaseException:
                            await replacement.stop()
                            raise
                        self.server_process = process = replacement
                        self.url = process.url
                return await _open_client(exit_stack, process)

        async def _mode_factory(exit_stack: AsyncExitStack, mode: str) -> ClientSession:
            # An alternate window mode owns a separate process for this client.
            # Never restart the shared discovery/default server or another session.
            args = [arg for arg in self.args if arg != "--headless"]
            if mode == "headless":
                args.append("--headless")
            env = dict(self._build_stdio_env() or {})
            env["PLAYWRIGHT_MCP_HEADLESS"] = "1" if mode == "headless" else ""
            process = ManagedHttpServerProcess(
                name=self.name, command=self.command or "", args=args, env=env,
            )
            exit_stack.push_async_callback(process.stop)
            async with _timeout(connect_timeout):
                await process.start(connect_timeout)
                return await _open_client(exit_stack, process)

        return PlaywrightSessionPool(
            _session_factory,
            max_clients=isolation.max_clients,
            idle_timeout=isolation.idle_timeout,
            default_mode="headless" if "--headless" in self.args or self.env.get("PLAYWRIGHT_MCP_HEADLESS") else "headed",
            mode_factory=_mode_factory,
            session_alive=lambda session: session in owners and owners[session].running,
        )

    async def _shutdown_multiplexed_server(self) -> None:
        pool, self.session_pool = self.session_pool, None
        process, self.server_process = self.server_process, None
        try:
            if pool is not None:
                try:
                    await pool.close_all(final=True)
                except Exception:  # noqa: BLE001
                    pass
        finally:
            if process is not None:
                await process.stop()

    async def disconnect(self):
        """Ask the task that entered the SDK contexts to close them in place."""
        async with self._lifecycle_lock:
            self._close_requested.set()
            await self._wait_for_connection_close()


@dataclass(frozen=True)
class _RetiringMcpConnection:
    owner: MCPServerConnection
    removed_source: ResolvedMcpServer | None


# Unpublished connections remain owned until their transports finish closing.
_mcp_connections: list[MCPServerConnection] = []
_mcp_retiring_connections: dict[int, _RetiringMcpConnection] = {}
_mcp_reconnect_locks: dict[str, asyncio.Lock] = {}
_mcp_connection_epochs: dict[str, object] = {}
_mcp_interrupted_remotes: dict[str, str] = {}
_mcp_network_online: bool | None = None
_mcp_network_epoch = 0
_MCP_NETWORK_RECOVERY_DELAYS = (0, 2, 5)
_mcp_recovery_jobs: set[asyncio.Task] = set()
_mcp_source_reconcile_lock = asyncio.Lock()
# A cancelled retry must not hide an earlier queued addition from a later removal.
_mcp_pending_source_servers: dict[asyncio.Task, tuple[str, ResolvedMcpServer | None]] = {}
_mcp_source_workers = ThreadPoolExecutor(max_workers=4, thread_name_prefix="mcp-source")
_mcp_recovery_notification: ContextVar[Callable[[], None] | None] = ContextVar(
    "mcp_recovery_notification", default=None,
)


@contextmanager
def bind_mcp_recovery_notifications(callback: Callable[[], None]) -> Iterator[None]:
    """Notify the current host when a server starts, changes or recovers."""
    token = _mcp_recovery_notification.set(callback)
    try:
        yield
    finally:
        _mcp_recovery_notification.reset(token)


def _start_mcp_recovery(coro, name: str, on_done: Callable[[], None] | None = None) -> asyncio.Task:
    task = asyncio.create_task(coro, name=name)
    _mcp_recovery_jobs.add(task)

    def finished(job: asyncio.Task) -> None:
        _mcp_recovery_jobs.discard(job)
        if not job.cancelled():
            job.exception()  # A timed-out card may no longer be waiting for this result.
            if on_done is not None:
                on_done()

    task.add_done_callback(finished)
    return task


def _begin_mcp_connection(name: str) -> object:
    epoch = object()
    _mcp_connection_epochs[name] = epoch
    return epoch


def _retain_cancelled_handshake(conn: MCPServerConnection) -> None:
    """A cancelled startup can outlive its close deadline. Keep it owned until exit."""
    owner = conn._connection_task
    if owner is None or owner.done():
        return
    key, retiring = id(conn), _RetiringMcpConnection(conn, None)
    _mcp_retiring_connections[key] = retiring

    def released(_) -> None:
        if _mcp_retiring_connections.get(key) is retiring:
            del _mcp_retiring_connections[key]

    owner.add_done_callback(released)


async def _close_obsolete_connection(conn: "MCPServerConnection") -> None:
    try:
        await conn.disconnect()
    except Exception:
        # A retired transport must never republish tools or overwrite current status.
        _warn(f"[mcp] obsolete connection cleanup failed: {conn.name!r}")
    finally:
        conn.tools = []


@dataclass
class McpServerStatus:
    name: str
    state: str  # deferred | connecting | connected | failed | disabled
    owner: str = "user"
    config_id: str = ""
    connector_id: str | None = None
    connector_name: str | None = None
    source_path: str = ""
    transport: str = ""
    tool_count: int = 0
    tools: list = field(default_factory=list)
    error: str | None = None
    auth_status: int | None = None
    description: str = ""
    awaiting_credential: bool = False
    cloud_failure: dict | None = None
    plugin_hints: list[dict[str, str]] = field(default_factory=list)


_mcp_status: dict[str, McpServerStatus] = {}
_mcp_loading: bool = False
_mcp_initial_connections: dict[str, asyncio.Task[None]] = {}
_plugin_starts: dict[str, asyncio.Task] = {}
# A stuck optional cache must not exhaust the slots used to validate live sources.
_plugin_cache_io = PluginFileReader(limit=2, timeout=0.5)
_mcp_initial_connections_ready: asyncio.Event | None = None
_mcp_config_path: str | None = None
_mcp_sources: tuple[McpConfigSource, ...] = ()
_mcp_server_definitions: dict[str, ResolvedMcpServer] = {}
_mcp_source_overrides: dict[str, dict[str, dict]] = {}
_mcp_runtime_credentials: dict[str | tuple[str, str], dict[str, str]] = {}
_mcp_credential_targets: dict[str, dict] = {}
_mcp_runtime_credential_versions: dict[str | tuple[str, str], int] = {}
# Auth inputs from the last load_mcp_tools_async() call — reused by
# reconnect_mcp_server() so a single-server hot reconnect gets the same
# DynamicBearer / Authorization headers the cold-start path would build.
_mcp_auth_file: str = ""
_mcp_auth_token: str = ""


def is_mcp_loading() -> bool:
    return _mcp_loading or get_mcp_tool_catalog().loading


def prepare_mcp_loading() -> None:
    """Publish background discovery before its task first gets to run."""
    global _mcp_initial_connections_ready
    if _mcp_initial_connections_ready is None or _mcp_initial_connections_ready.is_set():
        _mcp_initial_connections_ready = asyncio.Event()
        _mcp_initial_connections.clear()
    get_mcp_tool_catalog().mark_loading()


async def _load_plugin_hints(deferred: list[tuple[ResolvedMcpServer, McpServerStatus]]) -> None:
    # Never delay publication of ordinary MCP tools for the optional search index.
    try:
        rows = await asyncio.to_thread(_plugin_cache_io.read, lambda: [load_hints(d) for d, _ in deferred])
    except OSError:
        return
    for (definition, status), hints in zip(deferred, rows):
        if _mcp_status.get(definition.name) is status:
            status.plugin_hints = hints


async def _save_plugin_hints(definition: ResolvedMcpServer, tools: list) -> None:
    try:
        hints = [{"name": tool.name[:128], "description": (tool.mcp_search_description or "")[:160]}
                 for tool in tools if mcp_tool_allows(tool, "model")]
        await asyncio.to_thread(_plugin_cache_io.read, partial(save_hints, definition, hints))
    except (OSError, ValueError, RuntimeError):
        pass  # A live connection never depends on a writable cache.


def deferred_plugin_candidates() -> list[dict]:
    rows = []
    for name, status in _mcp_status.items():
        definition = _mcp_server_definitions.get(name)
        if status.state != "deferred" or not definition or not definition.binds_standard_apps:
            continue
        package = definition.standard_package or {}
        rows.append({
            "server_name": name, "package": package.get("id", ""),
            "titles": [slot["title"] for slot in package.get("slots", [])[:4]],
            "tools": status.plugin_hints,
        })
    return rows


def plugin_tool_target(tool_names: list[str]) -> str | None:
    """Never guess the owner of an ambiguous qualified name."""
    owners = set()
    for tool in tool_names:
        if tool.startswith("mcp:") and "/" in tool:
            owners.add(tool[4:].split("/", 1)[0])
        elif tool.startswith("mcp__"):
            owners.update(name for name in _mcp_server_definitions
                          if tool.startswith(f"mcp__{name}__") and len(tool) > len(name) + 7)
    return next(iter(owners)) if len(owners) == 1 else None


async def activate_deferred_plugin(name: str) -> bool:
    """Join one real handshake. Only a still-published activation may open."""
    ready = _mcp_initial_connections_ready
    if ready is not None and not ready.is_set() and standard_plugins_enabled():
        await ready.wait()
    pending = _plugin_starts.get(name)
    if pending is None:
        status = _mcp_status.get(name)
        definition = _mcp_server_definitions.get(name)
        if not (status and status.state == "deferred" and definition and definition.binds_standard_apps):
            return False

        def current(candidate: ResolvedMcpServer | None) -> bool:
            return (_mcp_status.get(name) is status and candidate is not None
                    and candidate.fingerprint == definition.fingerprint and candidate.binds_standard_apps)

        pending = _start_mcp_recovery(
            reconnect_mcp_server(name, retry_if=current), f"mcp-plugin-start:{name}",
            _mcp_recovery_notification.get(),
        )
        _plugin_starts[name] = pending

        def finished(task: asyncio.Task) -> None:
            if _plugin_starts.get(name) is task:
                del _plugin_starts[name]

        pending.add_done_callback(finished)
    try:
        result = await asyncio.shield(pending)
    except Exception as exc:
        raise ValueError("Plugin connection failed") from exc
    if not result.get("success"):
        raise ValueError("Plugin unavailable or changed. Refresh plugin status and retry.")
    return True


async def wait_for_mcp_server(name: str) -> None:
    """Wait only when a caller needs this server, keeping shared startup alive."""
    ready = _mcp_initial_connections_ready
    if ready is not None:
        await ready.wait()
    connection = _mcp_initial_connections.get(name)
    if connection is not None:
        await asyncio.shield(connection)
    reconnect = _mcp_reconnect_locks.get(name)
    if reconnect is not None:
        async with reconnect:
            pass


def get_mcp_config_path() -> str | None:
    return _mcp_config_path


def get_mcp_config_paths() -> dict[str, str]:
    return {source.owner: str(source.path) for source in _mcp_sources}


def _published_mcp_connections() -> Iterator[MCPServerConnection]:
    """Exclude withdrawn grants without losing ownership of unfinished calls."""
    return (c for c in _mcp_connections if not getattr(c, "_plugin_withdrawn", False))


def get_mcp_tools_for_server(name: str) -> list:
    """Return the tools currently published by a connected server."""
    conn = next((c for c in _published_mcp_connections() if c.name == name), None)
    return list(conn.tools) if conn else []


def get_all_mcp_tools() -> list:
    """Return current MCP tools in connection registration order."""
    return [tool for conn in _published_mcp_connections() for tool in conn.tools]


def _owned_mcp_connections() -> list[MCPServerConnection]:
    return [*_mcp_connections, *(r.owner for r in _mcp_retiring_connections.values())]


@asynccontextmanager
async def _plugin_request(name: str, session: ClientSession) -> AsyncIterator[None]:
    # Admission and epoch revocation run on the same event loop, with no await
    # between checking the published session and pinning its transport.
    connection = next((c for c in _published_mcp_connections() if c.name == name and c.session is session), None)
    if (connection is None or connection._close_requested.is_set()
            or connection._app_epoch is not _mcp_connection_epochs.get(name)):
        raise RuntimeError("Standard plugin MCP connection is no longer available")
    connection._active_tool_calls += 1
    connection._tool_calls_drained.clear()
    try:
        yield
    finally:
        connection._active_tool_calls -= 1
        if not connection._active_tool_calls:
            connection._tool_calls_drained.set()


def _plugin_busy(name: str, *, withdraw: bool = False) -> dict | None:
    for conn in _mcp_connections:
        definition = getattr(conn, "standard_definition", None)
        if conn.name != name or definition is None or not conn._active_tool_calls:
            continue
        # Only a validated catalog change revokes the old grant. Preserve the
        # transport and its tool metadata for replies and in-flight resource checks.
        if withdraw and definition.installed_plugin and not conn._plugin_withdrawn:
            conn._plugin_withdrawn = True
            get_mcp_tool_catalog().remove_server(name)
            _record_status(name, "disabled", definition=definition)
        return {"success": False, "busy": True, "error": f"Standard plugin MCP server '{name}' is busy; retry later"}
    return None


async def disconnect_mcp_server(name: str, *, remove_definition: bool = False) -> dict:
    """Revoke a named server now and retain ownership through transport cleanup."""
    if busy := _plugin_busy(name):
        return busy
    # Direct ACP disconnects are withdrawals too, including before the first
    # connection is published. Internal retirement already has an ordered snapshot.
    for pending in _plugin_reconciles:
        pending.disconnected.add(name)
    return await _disconnect_mcp_server(name, remove_definition=remove_definition)


async def _disconnect_mcp_server(name: str, *, remove_definition: bool = False) -> dict:
    global _mcp_connections
    _mcp_interrupted_remotes.pop(name, None)
    epoch = _begin_mcp_connection(name)
    connections = [c for c in _owned_mcp_connections() if c.name == name]
    definition = _mcp_server_definitions.get(name)
    removing = remove_definition or (definition is not None and any(
        r.removed_source is definition for r in _mcp_retiring_connections.values()
    ))
    _mcp_connections = [c for c in _mcp_connections if c.name != name]
    get_mcp_tool_catalog().remove_server(name)
    removed_tools = [t.name for conn in connections for t in conn.tools]
    for conn in connections:
        conn.tools = []
        _mcp_retiring_connections[id(conn)] = _RetiringMcpConnection(conn, definition if removing else None)

    async def finish() -> dict:
        error = None
        for conn in connections:
            try:
                await conn.disconnect()
            except Exception as failure:
                error = str(failure)
                if _mcp_connection_epochs.get(name) is epoch:
                    _mcp_connections.append(conn)
                    _mcp_retiring_connections.pop(id(conn), None)
            else:
                _mcp_retiring_connections.pop(id(conn), None)
        if _mcp_connection_epochs.get(name) is not epoch:
            return {"success": False, "superseded": True, "removedTools": removed_tools}
        _record_status(name, "failed" if error else "disabled", error=error)
        if removing and error is None and _mcp_server_definitions.get(name) is definition:
            _mcp_server_definitions.pop(name, None)
        return {"success": error is None, "removedTools": removed_tools, **({"error": error} if error else {})}

    # A cancelled caller must not cancel the close or its final bookkeeping.
    if connections:
        return await asyncio.shield(finish())
    return await finish()


def _record_status(
    name: str,
    state: str,
    transport: str = "",
    tool_count: int = 0,
    tools: list | None = None,
    error: str | None = None,
    auth_status: int | None = None,
    definition: ResolvedMcpServer | None = None,
    awaiting_credential: bool = False,
    failed_connection: MCPServerConnection | None = None,
) -> None:
    if auth_status is None and error:
        if "HTTP 401" in error or "Authentication failed" in error:
            auth_status = 401
        elif "HTTP 403" in error or "Authorization failed" in error:
            auth_status = 403
    if state in {"connected", "disabled"} or auth_status in {401, 403}:
        _mcp_interrupted_remotes.pop(name, None)
    definition = definition or _mcp_server_definitions.get(name)
    # Never infer a failed generation from the name or a newer registry entry.
    failed = getattr(failed_connection, "standard_definition", None)
    cloud_failure = None
    if (state == "failed" and failed_connection is not None and failed_connection._app_epoch is not None
            and failed_connection._app_epoch is _mcp_connection_epochs.get(name)
            and failed is not None and failed is definition and failed.owner == "user" and failed.standard_cloud is not None):
        cloud_failure = dict(failed.standard_cloud)
    raw_description = definition.config.get("description") if definition else None
    description = (
        " ".join(raw_description.split())[:256]
        if isinstance(raw_description, str) and raw_description.strip()
        else ""
    )
    _mcp_status[name] = McpServerStatus(
        name=name,
        state=state,
        owner=definition.owner if definition else "user",
        config_id=definition.config_id if definition else f"custom-mcp:{name}",
        connector_id=definition.connector_id if definition else None,
        connector_name=definition.connector_name if definition else None,
        source_path=definition.source_path if definition else (_mcp_config_path or ""),
        transport=transport,
        tool_count=tool_count, tools=tools or [], error=error,
        auth_status=auth_status,
        description=description,
        awaiting_credential=awaiting_credential,
        cloud_failure=cloud_failure,
    )


def get_playwright_session_pool() -> PlaywrightSessionPool | None:
    """Return the live per-session Playwright client pool, if multiplexing is active."""
    conn = next((c for c in _mcp_connections if c.name == PLAYWRIGHT_SERVER_NAME), None)
    return conn.session_pool if conn is not None else None


def inspect_live_browser() -> dict | None:
    """Report the connected runtime instead of the user-writable config file."""
    conn = next((c for c in _mcp_connections if c.name == PLAYWRIGHT_SERVER_NAME), None)
    if conn is None:
        return None
    if conn.session_pool is not None:
        return {"source": "runtime", "enabled": True, **conn.session_pool.browser_status()}
    return {
        "source": "runtime", "enabled": True, "mode": "unknown",
        "scope": "shared", "switch_supported": False,
        "note": "This connection has no owned per-session browser; do not change global config to switch one task.",
    }


def get_browser_isolation_status() -> dict | None:
    """Describe the managed-browser isolation mode for ``_mcp/status`` consumers."""
    conn = next((c for c in _mcp_connections if c.name == PLAYWRIGHT_SERVER_NAME), None)
    if conn is None:
        return None
    if conn.session_pool is not None:
        snapshot = conn.session_pool.snapshot()
        if conn.server_process is not None:
            snapshot["pid"] = conn.server_process.pid
            snapshot["url"] = conn.server_process.url
        return snapshot
    return {"mode": "shared_context"}


async def close_browser_session(session_key: str) -> bool:
    """Close the managed BrowserContext owned by ``session_key`` (no-op if none)."""
    pool = get_playwright_session_pool()
    if pool is None:
        return False
    return await pool.close(session_key)


def get_mcp_status() -> list[dict]:
    browser = get_browser_isolation_status()
    statuses = []
    packages = {c.name: d for c in _mcp_connections
                if (d := getattr(c, "standard_definition", None)) is not None
                and d.standard_package is not None and c.session is not None
                and not c._close_requested.is_set() and c._app_epoch is _mcp_connection_epochs.get(c.name)}
    for s in _mcp_status.values():
        entry = {
            "name": s.name,
            "owner": s.owner,
            "configId": s.config_id,
            "connectorId": s.connector_id,
            "connectorName": s.connector_name,
            "sourcePath": s.source_path,
            "state": s.state,
            "transport": s.transport,
            "toolCount": s.tool_count,
            "tools": s.tools,
            "error": s.error,
            "authStatus": s.auth_status,
        }
        # Preserve historical rows for existing clients, but distinguish a completed
        # revocation from a disabled definition which still owns the server name.
        if s.state == "connected" and s.name in packages:
            definition = packages[s.name]
            entry["standardPackage"] = bounded_json(definition.standard_package)
            if (definition.standard_cloud is not None and definition.owner == s.owner == "user"
                    and definition.source_path == s.source_path and _mcp_server_definitions.get(s.name) is definition):
                entry["standardCloud"] = dict(definition.standard_cloud)
        if s.state == "failed" and s.cloud_failure is not None:
            current = _mcp_server_definitions.get(s.name)
            if (current is not None and current.owner == s.owner == "user"
                    and current.source_path == s.source_path and current.standard_cloud == s.cloud_failure):
                entry["standardCloudFailure"] = dict(s.cloud_failure)
        if s.state == "disabled" and s.name not in _mcp_server_definitions:
            entry["definitionRemoved"] = True
        if s.name == PLAYWRIGHT_SERVER_NAME and browser is not None:
            entry["browser"] = browser
        statuses.append(entry)
    return statuses


def get_user_mcp_runtime_statuses() -> list[dict]:
    """Return credential-free runtime status summaries for active user-configured MCP servers."""
    return [
        {
            "name": s.name,
            "owner": s.owner,
            "state": s.state,
            "auth_status": s.auth_status,
            "tool_count": s.tool_count,
            "description": s.description,
            "awaiting_credential": s.awaiting_credential,
        }
        for s in _mcp_status.values()
        if s.owner == "user" and s.state != "deferred"
        and (definition := _mcp_server_definitions.get(s.name)) is not None
        and definition.owner == "user"
    ]


def _determine_connection_type(server_config: dict) -> ConnectionType:
    """Determine connection type from server config."""
    explicit_type = str(server_config.get("type") or server_config.get("transport") or "").lower()
    if explicit_type in ("stdio", "sse", "http", "streamable_http"):
        return explicit_type
    # Auto-detect: if url exists, default to streamable_http; otherwise stdio
    if server_config.get("url"):
        return "streamable_http"
    return "stdio"


def _effective_connection_type(server_name: str, server_config: dict) -> ConnectionType:
    """Connection type after applying Playwright per-session multiplexing."""
    conn_type = _determine_connection_type(server_config)
    if server_name == PLAYWRIGHT_SERVER_NAME and conn_type == "stdio":
        blocker = playwright_multiplex_blocker(server_name, server_config)
        if blocker is None:
            return "stdio_http"
        _warn(
            "[mcp] playwright: per-session browser contexts disabled "
            f"({blocker}); falling back to one shared stdio session"
        )
    return conn_type


def set_mcp_runtime_credential(
    credential_ref: str, headers: dict[str, str], *, target: dict | None = None,
) -> list[str]:
    """Store host credentials in memory, scoped to a connector ref or exact user config."""
    normalized_ref = credential_ref.strip()
    credential_key = mcp_credential_key("user" if target is not None else "connector", normalized_ref)
    if not normalized_ref:
        raise ValueError("credentialRef is required")
    if target is not None and not all(
        isinstance(key, str) and isinstance(value, str) for key, value in headers.items()
    ):
        raise ValueError("credential headers must be strings")
    normalized_headers = {
        str(key): str(value) for key, value in headers.items()
        if str(key).strip() and str(value).strip()
    }
    if not normalized_headers:
        raise ValueError("credential headers are required")
    if target is not None:
        if not isinstance(target, dict) or target.get("owner") != "user":
            raise ValueError("credential target must be user-owned")
        name, config = target.get("name"), target.get("config")
        if (not isinstance(name, str) or not name.strip() or not isinstance(config, dict)
                or not isinstance(config.get("url"), str) or not config["url"].strip()):
            raise ValueError("name and URL config are required")
        if normalized_ref != f"user-mcp:{name}":
            raise ValueError("credentialRef must match the user target")
        if "credentialRef" in config or config.get("command"):
            raise ValueError("User credential binding requires a URL server without credentialRef")
        definition = _mcp_server_definitions.get(name)
        if definition is not None and (definition.owner != "user" or definition.binds_standard_apps):
            raise ValueError("User credential binding cannot target a protected server")
        _mcp_credential_targets[normalized_ref] = {
            "owner": "user", "name": name,
            "config": {key: value for key, value in config.items() if key != "disabled"},
        }
        affected = [name]
    else:
        affected = [
            name for name, definition in _mcp_server_definitions.items()
            if definition.owner == "connector" and definition.config.get("credentialRef") == normalized_ref
        ]
    _mcp_runtime_credentials[credential_key] = normalized_headers
    _mcp_runtime_credential_versions[credential_key] = (
        _mcp_runtime_credential_versions.get(credential_key, 0) + 1
    )
    for name in affected:
        _begin_mcp_connection(name)
    return affected


def get_mcp_connector_server_names() -> dict[str, frozenset[str]]:
    """Return every configured MCP server name expected for each connector."""
    names_by_connector: dict[str, set[str]] = {}
    for definition in _mcp_server_definitions.values():
        if definition.owner != "connector" or not definition.connector_id:
            continue
        names_by_connector.setdefault(definition.connector_id, set()).add(definition.name)
    return {
        connector_id: frozenset(server_names)
        for connector_id, server_names in names_by_connector.items()
    }


def clear_mcp_runtime_credential(credential_ref: str, *, target: dict | None = None) -> list[str]:
    normalized_ref = credential_ref.strip()
    key = mcp_credential_key("user" if target is not None else "connector", normalized_ref)
    if target is not None:
        if (not isinstance(target, dict) or target.get("owner") != "user"
                or not isinstance(target.get("name"), str) or not target["name"].strip()
                or normalized_ref != f"user-mcp:{target['name']}"):
            raise ValueError("credentialRef must match a user target")
        _mcp_credential_targets.pop(normalized_ref, None)
        # Stale user credentials must not retire a same-name protected connection.
        definition = _mcp_server_definitions.get(target["name"])
        affected = ([target["name"]] if definition is not None and definition.owner == "user"
                    and not definition.binds_standard_apps else [])
    else:
        affected = [
            name for name, definition in _mcp_server_definitions.items()
            if definition.owner == "connector" and definition.config.get("credentialRef") == normalized_ref
        ]
    _mcp_runtime_credentials.pop(key, None)
    _mcp_runtime_credential_versions[key] = _mcp_runtime_credential_versions.get(key, 0) + 1
    for name in affected:
        _begin_mcp_connection(name)
    return affected


def _merge_runtime_headers(configured: dict, runtime: dict) -> dict:
    overridden = {key.lower() for key in runtime}
    return {**{key: value for key, value in configured.items() if key.lower() not in overridden}, **runtime}


def _materialize_server_config(definition: ResolvedMcpServer) -> dict:
    server_config = dict(definition.config)
    server_config.pop("x-raccoon-standard-plugin", None)
    credential_ref = server_config.pop("credentialRef", None)
    if credential_ref is not None and definition.owner != "connector":
        raise ValueError("credentialRef requires a connector-owned source")
    server_config.pop("_connectorId", None)
    server_config.pop("_connectorName", None)
    if definition.owner == "user":
        reference = f"user-mcp:{definition.name}"
        target = _mcp_credential_targets.get(reference)
        config = {key: value for key, value in definition.config.items() if key != "disabled"}
        if target is not None and target["config"] == config:
            server_config["headers"] = _merge_runtime_headers(
                dict(server_config.get("headers") or {}),
                _mcp_runtime_credentials.get(mcp_credential_key("user", reference), {}),
            )
    if isinstance(credential_ref, str):
        credential_headers = _mcp_runtime_credentials.get(credential_ref)
        if credential_headers:
            server_config["headers"] = _merge_runtime_headers(
                dict(server_config.get("headers") or {}), credential_headers,
            )
    return server_config


def _waiting_for_credential(definition: ResolvedMcpServer) -> bool:
    credential_ref = definition.config.get("credentialRef")
    return isinstance(credential_ref, str) and not _mcp_runtime_credentials.get(credential_ref)


def _defer_user_mcp_startup(definition: ResolvedMcpServer) -> bool:
    """Wait only for exact user configurations explicitly declared by the host."""
    config = definition.config
    headers = config.get("headers") or {}
    if (definition.owner != "user" or config.get("command")
            or not isinstance(config.get("url"), str)
            or any(str(key).lower() == "authorization" for key in headers)):
        return False
    try:
        targets = json.loads(os.environ.get("BOX_AGENT_USER_MCP_CREDENTIAL_TARGETS", "{}"))
    except (TypeError, ValueError):
        return False
    if not isinstance(targets, dict):
        return False
    expected = targets.get(definition.name)
    current = {key: value for key, value in config.items() if key != "disabled"}
    policy_fields = {"disabled", "alwaysLoad"}
    if (not isinstance(expected, dict)
            or {key: value for key, value in expected.items() if key not in policy_fields}
            != {key: value for key, value in current.items() if key not in policy_fields}):
        return False
    reference = f"user-mcp:{definition.name}"
    bound = _mcp_credential_targets.get(reference)
    return not (bound and bound["config"] == current and _mcp_runtime_credentials.get(mcp_credential_key("user", reference)))


def _build_connection(definition: ResolvedMcpServer) -> "MCPServerConnection":
    server_config = _materialize_server_config(definition)
    conn_type = _effective_connection_type(definition.name, server_config)
    url = server_config.get("url")
    auth = None
    connection_headers = {}
    if definition.owner != "standard-plugin" and definition.standard_package is None:
        connection_headers = server_config.get("headers", {})
        auth = _dynamic_bearer_auth_for_url(
            url=url, headers=connection_headers, auth_file=_mcp_auth_file, auth_token=_mcp_auth_token,
        )
        if auth is None:
            connection_headers = request_auth_headers(
                auth_file=_mcp_auth_file, explicit_token=_mcp_auth_token,
                existing=connection_headers, url=url,
            )
    connection = MCPServerConnection(
        name=definition.name,
        connection_type=conn_type,
        command=server_config.get("command"),
        args=server_config.get("args", []),
        env=server_config.get("env", {}),
        url=url,
        headers=connection_headers,
        auth=auth,
        connect_timeout=server_config.get("connect_timeout"),
        execute_timeout=server_config.get("execute_timeout"),
        sse_read_timeout=server_config.get("sse_read_timeout"),
        always_load=bool(server_config.get("alwaysLoad", False)),
        connector_id=definition.connector_id,
        connector_name=definition.connector_name,
    )
    if definition.binds_standard_apps:
        connection.standard_definition = definition
    return connection


_cua_service = None  # Owned with the existing process-wide MCP registry; closed below.
_retired_cua_servers: set[str] = set()


def get_retired_cua_server_names() -> frozenset[str]:
    """Share confirmed CUA identities with discovery and historical-ref guards."""
    names = set(_retired_cua_servers)
    if _cua_service is not None and not getattr(_cua_service, "uses_driver_tools", False):
        names.add(_cua_service.name)
    return frozenset(names)


def get_cua_service():
    """Borrow the process-owned Driver service without activating MCP tools."""
    if _cua_service is not None and _cua_service.mcp_disabled:
        return None
    return _cua_service


def register_cua_service(service, config_path=None):
    global _cua_service
    if _cua_service is not None and _cua_service is not service:
        if (_cua_service.name == service.name and _cua_service.config == service.config
                and _cua_service.uses_driver_tools == service.uses_driver_tools):
            service.adapter.cleanup()
            return _cua_service
        raise RuntimeError("CUA runtime is already registered")
    _cua_service = service
    if config_path and service is not None:
        # Session assembly may finish before background MCP discovery starts.
        service.mcp_disabled = True
        try:
            _resolve_registered_sources(str(config_path))
        except (ValueError, OSError) as exc:
            _warn(f"Desktop control disabled until MCP configuration can be read: {exc}")
    return service


async def load_mcp_startup_policy(config_path: str) -> dict[str, ResolvedMcpServer]:
    """Read CUA opt-outs and web tool availability once, before MCP discovery."""
    global _mcp_sources
    service = _cua_service
    if service is not None:
        service.mcp_disabled = True

    def read() -> ResolvedMcpSources:
        return _source_snapshot(_registered_source_paths(config_path, include_projection=False), policy_only=True)

    try:
        async with _timeout(get_mcp_timeout_config().connect_timeout):
            resolved = await asyncio.get_running_loop().run_in_executor(_mcp_source_workers, read)
    except (ValueError, OSError) as exc:
        _warn(f"Desktop control disabled until MCP configuration can be read: {exc}")
        return {}
    if service is not _cua_service:
        return {}
    _mcp_sources = resolved.sources
    return _runtime_servers(resolved)


def _resolve_registered_sources(config_path: str) -> dict[str, ResolvedMcpServer]:
    global _mcp_sources
    _mcp_sources = _registered_source_paths(config_path)
    return _read_registered_servers(_mcp_sources)


async def _read_live_sources(config_path: str, *, strict_projection: bool = False,
                             target: str | None = None,
                             connector_override: dict[str, dict] | None = None,
                             projection_names: frozenset[str] | None = None) -> ResolvedMcpSources:
    """Read a complete snapshot off-loop, publishing registry state only on success."""
    global _mcp_sources
    registry = _mcp_server_definitions

    def read(overrides: dict[str, dict[str, dict]]) -> ResolvedMcpSources:
        sources = _registered_source_paths(config_path, strict_projection=strict_projection,
                                           runtime_connector="connector" in overrides)
        return _source_snapshot(sources, strict_projection=strict_projection, projection_names=projection_names,
                                overrides=overrides)

    # A parallel connector restore may change owner precedence. Re-read once
    # against the new overrides, never across a registry replacement or teardown.
    for _ in range(2):
        overrides = _mcp_source_overrides.copy()
        # A proposed replacement is private until its complete snapshot validates.
        candidate = overrides if connector_override is None else {**overrides, "connector": connector_override}
        resolved = await asyncio.get_running_loop().run_in_executor(_mcp_source_workers, read, candidate)
        if registry is not _mcp_server_definitions or config_path != _mcp_config_path:
            break
        if overrides == _mcp_source_overrides:
            _mcp_sources = resolved.sources
            return resolved
        # A single user reconnect cannot be shadowed by an unrelated connector.
        # Consume only its row, without publishing stale global source paths.
        if (target is not None and (selected := resolved.servers.get(target)) is not None
                and selected.owner == "user" and target not in overrides.get("connector", {})
                and target not in _mcp_source_overrides.get("connector", {})):
            return resolved
    raise ValueError("MCP sources changed during read; retry")


def _registered_source_paths(
    config_path: str, *, strict_projection: bool = False, include_projection: bool = True,
    runtime_connector: bool | None = None,
) -> tuple[McpConfigSource, ...]:
    configured = configured_mcp_sources(
        config_path, strict_projection=strict_projection, include_projection=include_projection,
    )
    if runtime_connector is None:
        runtime_connector = "connector" in _mcp_source_overrides
    if runtime_connector and not any(
        source.owner == "connector" for source in configured
    ):
        connector_source = McpConfigSource("connector", Path("<runtime:connector>"))
        sources = list(configured)
        user_index = next(
            (index for index, source in enumerate(sources) if source.owner == "user"),
            len(sources),
        )
        sources.insert(user_index, connector_source)
        configured = tuple(sources)
    return configured


def _read_registered_servers(sources: tuple[McpConfigSource, ...]) -> dict[str, ResolvedMcpServer]:
    return _runtime_servers(_source_snapshot(sources))


def _source_snapshot(sources: tuple[McpConfigSource, ...], *, strict_projection: bool = False,
                     policy_only: bool = False, projection_names: frozenset[str] | None = None,
                     overrides: dict[str, dict[str, dict]] | None = None) -> ResolvedMcpSources:
    raw_reserved_names = os.environ.get("BOX_AGENT_RESERVED_MCP_SERVER_NAMES", "")
    reserved_names: set[str] = set()
    if raw_reserved_names:
        try:
            parsed_reserved_names = json.loads(raw_reserved_names)
            if isinstance(parsed_reserved_names, list):
                reserved_names = {
                    name.strip()
                    for name in parsed_reserved_names
                    if isinstance(name, str) and name.strip()
                }
        except json.JSONDecodeError:
            _warn("Ignoring invalid BOX_AGENT_RESERVED_MCP_SERVER_NAMES JSON")
    resolved = resolve_mcp_sources(
        sources,
        _mcp_runtime_credential_versions.copy(),
        reserved_names,
        _mcp_source_overrides.copy() if overrides is None else overrides,
        strict_projection=strict_projection, policy_only=policy_only, projection_names=projection_names,
    )
    # Keep live projection diagnostics on the reader thread, not the registry's event loop.
    for conflict in resolved.conflicts:
        _warn(f"Skipping conflicting MCP server: {conflict}")
    return resolved


def _runtime_servers(resolved: ResolvedMcpSources, *, publish_policy: bool = True) -> dict[str, ResolvedMcpServer]:
    servers = dict(resolved.servers)
    if os.environ.get("RACCOON_PRIVATE_DEPLOYMENT") == "true":
        search = servers.get(HOSTED_WEB_SEARCH_SERVER_NAME)
        # 同名 MCP 可能已换成私有地址或来自客户配置，不能只按名称删除。
        if (
            search is not None
            and (
                search.owner == "system"
                or (search.owner == "user" and search.managed_default)
            )
            and is_default_hosted_search_url(search.config.get("url"))
            # 宿主声明的私有服务优先，即使复用官方域名和搜索路径也保留。
            and not is_private_service_url(search.config["url"])
        ):
            servers.pop(HOSTED_WEB_SEARCH_SERVER_NAME)
    # Desktop hosts may still publish the retired CUA server on every refresh.
    # The App adapter opens its own Driver connection outside this registry.
    from box_agent.plugins.cua.runtime.connection import is_legacy_cua_mcp
    retired = {name for name, server in servers.items()
               if _determine_connection_type(server.config) == "stdio" and is_legacy_cua_mcp(server.config)}
    if _cua_service is not None:
        if publish_policy:
            disable_aliases = {"computer-use", _cua_service.name}
            _cua_service.mcp_disabled = bool(disable_aliases & resolved.explicit_disables) or any(
                servers[name].config.get("disabled") is True for name in disable_aliases if name in servers
            )
        if _cua_service.uses_driver_tools:
            name, config = _cua_service.name, _cua_service.driver_server_config
            retired.discard(name)
            servers[name] = ResolvedMcpServer(
                name=name, config=config, owner="system", config_id=name,
                connector_id=None, connector_name=None, source_path="<runtime:cua>",
                fingerprint=json.dumps(config, sort_keys=True),
            )
    if publish_policy:
        _retired_cua_servers.clear()
        _retired_cua_servers.update(retired)
    if _cua_service is not None and not _cua_service.uses_driver_tools:
        retired.add(_cua_service.name)
    for name in retired:
        servers.pop(name, None)
    return servers


def _resolve_mcp_config_path(config_path: str) -> Path | None:
    """
    Resolve MCP config path with fallback logic.

    Priority:
    1. If the specified path exists, use it
    2. If mcp.json doesn't exist, try mcp-example.json in the same directory
    3. Keep the requested path if the host configured independent sources

    Args:
        config_path: User-specified config path

    Returns:
        Resolved Path object or None if not found
    """
    config_file = Path(config_path)

    # If specified path exists, use it directly
    if config_file.exists():
        return config_file

    # Fallback: if looking for mcp.json, try mcp-example.json
    if config_file.name == "mcp.json":
        example_file = config_file.parent / "mcp-example.json"
        if example_file.exists():
            _warn(f"mcp.json not found, using template: {example_file}")
            return example_file

    if standard_plugin_root_candidate() is not None or any(
        os.environ.get(name, "").strip()
        for name in (
            "BOX_AGENT_USER_MCP_CONFIG_PATH",
            "BOX_AGENT_SYSTEM_MCP_CONFIG_PATH",
            "BOX_AGENT_CONNECTOR_MCP_CONFIG_PATH",
        )
    ):
        return config_file.expanduser()
    return None


async def load_mcp_tools_async(
    config_path: str = "mcp.json",
    auth_token: str = "",
    auth_file: str = "",
    *,
    defer_standard_plugins: bool = False,
) -> list[Tool]:
    """
    Load MCP tools from config file.

    This function:
    1. Reads the MCP config file (with fallback to mcp-example.json)
    2. Connects to each active server (STDIO or URL-based)
    3. Fetches tool definitions
    4. Wraps them as Tool objects

    Supported config formats:
    - STDIO: {"command": "...", "args": [...], "env": {...}}
    - URL-based: {"url": "https://...", "type": "sse|http|streamable_http", "headers": {...}}

    Per-server timeout overrides (optional):
    - "connect_timeout": float - Connection timeout in seconds
    - "execute_timeout": float - Tool execution timeout in seconds
    - "sse_read_timeout": float - SSE read timeout in seconds

    Note:
    - If mcp.json is not found, will automatically fallback to mcp-example.json
    - User-specific mcp.json should be created by copying mcp-example.json

    Args:
        config_path: Path to MCP configuration file (default: "mcp.json")
        auth_token: Optional in-memory product login token.
        auth_file: Optional auth.json path read before connecting URL-based
            MCP servers that do not define their own Authorization.
        defer_standard_plugins: Publish idle plugin definitions for on-demand discovery.

    Returns:
        List of Tool objects representing MCP tools
    """
    global _mcp_connections, _mcp_status, _mcp_loading, _mcp_config_path
    global _mcp_server_definitions
    global _mcp_auth_file, _mcp_auth_token
    _mcp_loading = True
    catalog = get_mcp_tool_catalog()
    prepare_mcp_loading()
    connections_ready = _mcp_initial_connections_ready
    # Remember the auth inputs so reconnect_mcp_server() can rebuild the same
    # dynamic bearer / Authorization headers it would have used on cold start.
    _mcp_auth_file = auth_file
    _mcp_auth_token = auth_token
    try:
        registry = _mcp_server_definitions
        startup_epochs = _mcp_connection_epochs.copy()
        config_file = await asyncio.get_running_loop().run_in_executor(
            _mcp_source_workers, _resolve_mcp_config_path, config_path,
        )
        if registry is not _mcp_server_definitions:
            return []
        if config_file is None:
            _warn(f"MCP config not found: {config_path}")
            return []

        _mcp_config_path = str(config_file)
        discovered = _runtime_servers(await _read_live_sources(_mcp_config_path))
        # Direct reconnects and withdrawals during discovery win for their name only.
        superseded = {name for name, epoch in _mcp_connection_epochs.items() if startup_epochs.get(name) is not epoch}
        for name in superseded:
            discovered.pop(name, None)
        _mcp_server_definitions = {name: d for name, d in registry.items() if name in superseded}
        _mcp_server_definitions.update(discovered)

        if not _mcp_server_definitions:
            import sys as _sys
            _sys.stderr.write("No MCP servers configured\n")
            return []

        connections: list[MCPServerConnection] = []

        # Build connection objects for each enabled server
        epochs: list[object] = []
        for server_name, definition in discovered.items():
            try:
                server_config = _materialize_server_config(definition)
                if server_config.get("disabled", False):
                    _warn(f"Skipping disabled server: {server_name}")
                    _record_status(server_name, "disabled", definition=definition)
                    continue

                if defer_standard_plugins and definition.binds_standard_apps:
                    _record_status(server_name, "deferred", definition=definition)
                    continue

                if _waiting_for_credential(definition):
                    _record_status(
                        server_name, "connecting",
                        error="Waiting for host credential", definition=definition,
                        awaiting_credential=True,
                    )
                    continue

                if _defer_user_mcp_startup(definition):
                    _record_status(
                        server_name, "connecting",
                        definition=definition, awaiting_credential=True,
                    )
                    continue

                if (_cua_service is not None and _cua_service.uses_driver_tools
                        and server_name == _cua_service.name):
                    _record_status(server_name, "connecting", error="Call ensure_cua_ready to prepare CUA", definition=definition)
                    continue

                conn_type = _effective_connection_type(server_name, server_config)
                url = server_config.get("url")
                command = server_config.get("command")

                # Validate config
                if conn_type in ("stdio", "stdio_http") and not command:
                    _warn(f"No command specified for STDIO server: {server_name}")
                    continue
                if conn_type in ("sse", "http", "streamable_http") and not url:
                    _warn(f"No url specified for {conn_type.upper()} server: {server_name}")
                    continue

                conn = _build_connection(definition)
                connections.append(conn)
                epochs.append(_begin_mcp_connection(server_name))

            except Exception as error:
                _record_status(server_name, "failed", error=str(error), definition=definition)

        # Connect to all servers in parallel — one slow/broken server no
        # longer blocks the others. Each connection has its own timeout.

        # Seed connecting state before gather so UI shows spinner during window
        for conn in connections:
            _record_status(conn.name, "connecting", transport=conn.transport_label)

        async def connect_and_publish(conn: MCPServerConnection, epoch: object) -> None:
            conn._app_epoch = epoch
            try:
                success = await conn.connect()
            except (Exception, asyncio.CancelledError) as error:
                if isinstance(error, asyncio.CancelledError):
                    _retain_cancelled_handshake(conn)
                success = error
            if _mcp_connection_epochs.get(conn.name) is not epoch:
                await _close_obsolete_connection(conn)
            elif isinstance(success, BaseException):
                _warn(f"✗ MCP server '{conn.name}' raised during connect: {success}")
                _record_status(
                    conn.name, "failed",
                    transport=conn.transport_label,
                    error=str(success),
                    auth_status=_mcp_auth_status(success),
                    failed_connection=conn,
                )
            elif success and conn.last_error is None:
                _mcp_connections.append(conn)
                _replace_server_catalog(conn)
                _record_status(
                    conn.name, "connected",
                    transport=conn.transport_label,
                    tool_count=len(conn.tools),
                    tools=[t.name for t in conn.tools],
                )
            else:
                _record_status(
                    conn.name, "failed",
                    transport=conn.transport_label,
                    error=conn.last_error or "connect() returned False",
                    auth_status=conn.last_auth_status,
                    failed_connection=conn,
                )
            if (_mcp_connection_epochs.get(conn.name) is epoch and not isinstance(success, asyncio.CancelledError)
                    and (notify := _mcp_recovery_notification.get()) is not None):
                asyncio.get_running_loop().call_soon(notify)

        tasks = {
            conn.name: asyncio.create_task(
                connect_and_publish(conn, epoch), name=f"mcp-connect:{conn.name}",
            )
            for conn, epoch in zip(connections, epochs)
        }
        deferred = [(definition, _mcp_status[name]) for name, definition in discovered.items()
                    if name in _mcp_status and _mcp_status[name].state == "deferred"]
        if deferred:
            _start_mcp_recovery(_load_plugin_hints(deferred), "plugin-search-hints")
        _mcp_initial_connections.update(tasks)
        if connections_ready is not None:
            connections_ready.set()
        # Keep ownership of every handshake until it settles, but let searches
        # and source updates proceed once the ordinary servers are published.
        # Callers needing a particular plugin can still wait_for_mcp_server.
        ordinary = {
            task for name, task in tasks.items() if not _mcp_server_definitions[name].binds_standard_apps
        }
        if len(ordinary) < len(tasks):
            def published(task: asyncio.Task) -> None:
                ordinary.discard(task)
                if not ordinary:
                    catalog.mark_ready()

            if not ordinary:
                catalog.mark_ready()
            else:
                for task in ordinary:
                    task.add_done_callback(published)
        await asyncio.gather(*tasks.values())

        all_tools = get_all_mcp_tools()
        _warn(f"Total MCP tools loaded: {len(all_tools)}")

        return all_tools

    except Exception as e:
        _warn(f"Error loading MCP config: {e}")
        import traceback

        traceback.print_exc()
        return []

    finally:
        if connections_ready is not None:
            connections_ready.set()
        _mcp_loading = False
        catalog.mark_ready()


async def cleanup_mcp_connections():
    """Clean up all MCP connections."""
    global _mcp_connections, _mcp_server_definitions, _mcp_sources, _cua_service
    global _mcp_network_online, _mcp_network_epoch
    _mcp_network_online = None
    _mcp_network_epoch += 1
    _mcp_interrupted_remotes.clear()
    _mcp_connection_epochs.clear()
    recovery_jobs = tuple(_mcp_recovery_jobs)
    for job in recovery_jobs:
        job.cancel()
    if recovery_jobs:
        await asyncio.gather(*recovery_jobs, return_exceptions=True)
    failed = []
    closed = []

    async def close(connection: MCPServerConnection) -> None:
        try:
            await connection.disconnect()
        except Exception as error:
            failed.append(connection)
            connection.tools = []
            _record_status(connection.name, "failed", error=str(error))
            _warn(f"[mcp] cleanup:failed server={connection.name!r} error={error}")
        else:
            closed.append(connection)
        finally:
            get_mcp_tool_catalog().remove_server(connection.name)

    try:
        # Each plugin owns its own SDK task. Let their stdio grace periods
        # overlap, preserving the existing shutdown order of ordinary servers.
        plugins = []
        for connection in _owned_mcp_connections():
            if getattr(connection, "standard_definition", None) is not None:
                plugins.append(connection)
            else:
                await close(connection)
        if plugins:
            outcomes = await asyncio.gather(*(close(conn) for conn in plugins), return_exceptions=True)
            for outcome in outcomes:
                if isinstance(outcome, BaseException):
                    raise outcome
    finally:
        _mcp_connections = [connection for connection in _mcp_connections if connection not in closed]
        for connection in closed:
            _mcp_retiring_connections.pop(id(connection), None)
        if _cua_service is not None:
            await _cua_service.close()
            _cua_service = None
    if failed:
        raise RuntimeError(f"Failed to clean up MCP connections: {', '.join(c.name for c in failed)}")
    _mcp_connections.clear()
    _mcp_reconnect_locks.clear()
    _mcp_server_definitions = {}
    _mcp_sources = ()
    _retired_cua_servers.clear()
    _mcp_source_overrides.clear()
    _mcp_pending_source_servers.clear()
    _mcp_credential_targets.clear()
    _mcp_status.clear()
    _mcp_initial_connections.clear()
    if _mcp_initial_connections_ready is not None:
        _mcp_initial_connections_ready.set()
    get_mcp_tool_catalog().clear()


async def reconnect_mcp_server(
    name: str, *, expected_session: ClientSession | None = None,
    recovery_from: MCPServerConnection | None = None,
    retry_if: Callable[[ResolvedMcpServer | None], bool] | None = None,
    wait_for_lock: bool = True,
) -> dict:
    """Serialize hot reconnects for one server name."""
    global _mcp_server_definitions
    observed_epoch = _mcp_connection_epochs.get(name)
    lock = _mcp_reconnect_locks.setdefault(name, asyncio.Lock())
    # A first reconnect has neither a definition nor an epoch for an empty
    # withdrawal to change. Track it before queuing, without fencing other reads.
    update = _PluginReconcile(frozenset({name}))
    _plugin_reconciles.append(update)
    acquired = False
    try:
        # The host can restore OAuth immediately after ACP initialization.
        # Wait for source publication, never for unrelated server handshakes.
        ready = _mcp_initial_connections_ready
        if ready is not None and not ready.is_set():
            if not wait_for_lock:
                return {"success": False, "skipped": True}
            try:
                async with _timeout(max(5.0, get_mcp_timeout_config().connect_timeout)):
                    await ready.wait()
            except TimeoutError:
                return {"success": False, "error": "MCP source discovery is still loading; retry"}
        if wait_for_lock:
            acquired = await lock.acquire()
        else:
            # A fair Lock can be unlocked and already promised to a waiter. Only its
            # immediate acquire path may admit a prompt's opportunistic login refresh.
            try:
                async with _timeout(0):
                    acquired = await lock.acquire()
            except TimeoutError:
                return {"success": False, "skipped": True}
        expected_connection = recovery_from
        expected_epoch = recovery_from._app_epoch if recovery_from is not None else None

        def revoked() -> bool:
            return expected_connection is not None and _mcp_connection_epochs.get(name) is not expected_epoch

        if expected_session is not None or recovery_from is not None:
            if recovery_from is None:
                current = next((conn for conn in _mcp_connections if conn.name == name), None)
                if current is None:
                    return {"success": False, "error": "MCP server is no longer connected"}
                if current.session is not expected_session:
                    return {"success": current.session is not None}
                expected_connection = current
                expected_epoch = current._app_epoch
            if revoked():
                return {"success": False, "superseded": True}
            # A transport failure is not a user revocation. Preserve accepted
            # calls and finish the old owner's cleanup before rebuilding it.
            try:
                async with _timeout(_MCP_CONNECTION_CLOSE_TIMEOUT):
                    await expected_connection._tool_calls_drained.wait()
                    owner = expected_connection._connection_task
                    if expected_connection._close_requested.is_set() and owner is not None:
                        await asyncio.shield(owner)
            except TimeoutError:
                return {"success": False, "error": (
                    f"MCP recovery wait timed out after {_MCP_CONNECTION_CLOSE_TIMEOUT:g}s "
                    "while waiting for prior calls or connection cleanup"
                )}
            if revoked():
                return {"success": False, "superseded": True}
        previous = _mcp_server_definitions.get(name)
        # Plain reconnects queue behind each other. A predecessor can rotate
        # the epoch while reading its config, before this waiter owns the lock.
        # A withdrawal, plugin activation or session recovery must stay fenced.
        if (expected_connection is None and retry_if is None and name not in update.disconnected
                and previous is not None and not previous.binds_standard_apps):
            observed_epoch = _mcp_connection_epochs.get(name)
        projection = None
        strict = previous is not None and previous.owner == "standard-plugin"
        if _mcp_config_path and (strict or retry_if is None or (previous and previous.standard_cloud)):
            try:
                snapshot = await _read_live_sources(
                    _mcp_config_path, strict_projection=strict, target=name, projection_names=frozenset({name}),
                )
                if name in snapshot.invalid_cloud_projections and (previous is None or previous.owner == "user"):
                    return {"success": False, "error": "standard-plugin: invalid cloud projection"}
                if snapshot.installation_unavailable(previous):
                    return {"success": False, "error": "standard-plugin: unreadable installation"}
                projection = _runtime_servers(snapshot, publish_policy=not any(
                    d and d.binds_standard_apps for d in (previous, snapshot.servers.get(name))
                ))
            except (OSError, ValueError) as error:
                return {"success": False, "error": str(error)}
            if (revoked() or _mcp_server_definitions.get(name) is not previous
                    or _mcp_connection_epochs.get(name) is not observed_epoch):
                return {"success": False, "superseded": True}
            candidate = projection.get(name)
            if update.is_superseded(name, previous, candidate):
                return {"success": False, "superseded": True, "busy": True,
                        "error": f"MCP server '{name}' changed; retry"}
        if busy := _plugin_busy(name):
            return busy
        if retry_if is not None:
            # Recovery checks the latest enabled source before publishing anything.
            # A slow config file must not hold up other ACP sessions.
            definitions = _mcp_server_definitions
            if projection is not None:
                definitions = projection
            elif _mcp_config_path:
                try:
                    definitions = await asyncio.get_running_loop().run_in_executor(
                        _mcp_source_workers, _read_registered_servers, _mcp_sources,
                    )
                except (OSError, ValueError) as error:
                    return {"success": False, "error": str(error)}
            if (revoked() or _mcp_server_definitions.get(name) is not previous
                    or _mcp_connection_epochs.get(name) is not observed_epoch):
                return {"success": False, "superseded": True}
            definition = definitions.get(name)
            # Transport recovery cannot provide a first activation or transfer
            # ownership to a plugin. Only a fresh reconciliation can do that.
            if (definition is not None and definition.binds_standard_apps
                    and (previous is None or previous.fingerprint != definition.fingerprint)):
                return {"success": False, "superseded": True}
            if busy := _plugin_busy(name):
                return busy
            if not retry_if(definition):
                connected = any(c.name == name and c.session is not None for c in _mcp_connections)
                return {"success": connected, "skipped": True}
            if definition is None or definition.config.get("disabled"):
                retired = await _retire_mcp_server_locked(name, _mcp_server_definitions.get(name), definition)
                return retired or {"success": True, "skipped": True}
            _mcp_server_definitions[name] = definition
        elif projection is not None:
            try:
                # Reading another server's new credential version does not mean
                # its existing connection has used it. Update this server only.
                if name in projection:
                    selected = projection[name]
                    if selected.binds_standard_apps:
                        update.accept_snapshot(selected.owner)
                    _mcp_server_definitions[name] = selected
                else:
                    if name in _mcp_server_definitions or any(c.name == name for c in _owned_mcp_connections()):
                        # 过滤或删除配置后先撤销旧连接/工具，再移除定义，避免先重连时遗留可用工具。
                        retired = await _disconnect_mcp_server(name, remove_definition=True)
                        if not retired.get("success"):
                            return retired
            except Exception as error:
                return {"success": False, "error": str(error)}
        return await _reconnect_mcp_server_locked(name)
    finally:
        _plugin_reconciles.remove(update)
        if acquired:
            lock.release()


def _start_network_recovery(name: str, epoch: int, on_reconnect: Callable[[], None]) -> asyncio.Task[bool] | None:
    status = _mcp_status.get(name)
    fingerprint = _mcp_interrupted_remotes.get(name)
    lock = _mcp_reconnect_locks.get(name)
    pending = lock is not None and lock.locked()
    if status is not None and status.auth_status in {401, 403}:
        # Teardown can establish an auth failure after a network retry was queued.
        on_reconnect()
        return None
    if (epoch != _mcp_network_epoch or fingerprint is None or status is None
            or not (status.state == "failed" or (pending and status.state == "connecting"))):
        return None

    def still_interrupted(definition: ResolvedMcpServer | None) -> bool:
        # Under this server's lock: an attempt already in flight at the new
        # online edge may have succeeded, or published a *new* failed status.
        current = _mcp_status.get(name)
        return (epoch == _mcp_network_epoch and current is not None and current.state == "failed"
                and (current is status or pending)
                and _mcp_interrupted_remotes.get(name) == fingerprint
                and definition is not None and definition.fingerprint == fingerprint
                and not definition.config.get("disabled"))

    interrupted = next((c for c in _mcp_connections if c.name == name
                        and c._interrupted_source == fingerprint and c._app_epoch is _mcp_connection_epochs.get(name)), None)
    owner = interrupted._connection_task if interrupted is not None else None

    async def recover() -> bool:
        nonlocal status, pending
        try:
            if owner is not None and not owner.done():
                async with _timeout(_MCP_CONNECTION_CLOSE_TIMEOUT):
                    await asyncio.shield(owner)
            for delay in _MCP_NETWORK_RECOVERY_DELAYS:
                if delay:
                    _warn(f"[mcp] network recovery retry server={name!r} delay_s={delay}")
                    await asyncio.sleep(delay)
                if epoch != _mcp_network_epoch or _mcp_interrupted_remotes.get(name) != fingerprint:
                    return False
                result = await reconnect_mcp_server(name, retry_if=still_interrupted)
                if result.get("skipped") or result.get("superseded"):
                    return False
                # Capture this attempt before the next await. Other attempts must still win.
                status, pending = _mcp_status.get(name), False
                on_reconnect()
                if result.get("success"):
                    return True
                if not result.get("retryable"):
                    return False
        except Exception as error:
            _warn(f"[mcp] network recovery failed server={name!r} error={type(error).__name__}")
            on_reconnect()
        return False

    return _start_mcp_recovery(recover(), f"mcp-network-recovery:{name}")


async def update_mcp_network_state(online: bool, on_reconnect: Callable[[], None], *, initial: bool = False) -> int:
    """Recover previously connected remote transports once per network restoration."""
    global _mcp_network_online, _mcp_network_epoch
    if _mcp_network_online is online or (initial and _mcp_network_online is None):
        _mcp_network_online = online
        return 0
    _mcp_network_online = online
    _mcp_network_epoch += 1
    epoch = _mcp_network_epoch
    if not online:
        return 0

    # An old stream can report its loss after the browser is already online.
    # Only arm those existing transports; replacement connections get no retry loop.
    for connection in _mcp_connections:
        if connection.is_remote_http and connection._connection_task and not connection._connection_task.done():
            connection._on_network_loss = partial(_start_network_recovery, connection.name, epoch, on_reconnect)
    tasks = [task for name in _mcp_interrupted_remotes
             if (task := _start_network_recovery(name, epoch, on_reconnect)) is not None]
    if not tasks:
        return 0
    done, _ = await asyncio.wait(tasks, timeout=15)
    return sum(task.result() for task in done if not task.cancelled())


@asynccontextmanager
async def _mcp_source_update(source: str | None) -> AsyncIterator[bool]:
    """Only initial discovery can hold up the whole batch, never a handshake."""
    deadline = asyncio.get_running_loop().time() + max(5.0, get_mcp_timeout_config().connect_timeout)
    while True:
        async with (nullcontext() if source == "standard-plugin" else _mcp_source_reconcile_lock):
            ready = _mcp_initial_connections_ready
            if ready is None or ready.is_set():
                yield True
                return

        # Another source can publish while we wait. Recheck under the lock before
        # mutating overrides. A timeout or cancellation must leave discovery alive.
        try:
            async with _timeout(deadline - asyncio.get_running_loop().time()):
                await ready.wait()
        except TimeoutError:
            yield False
            return


@dataclass(eq=False)
class _PluginReconcile:
    names: frozenset[str] | None
    disconnected: set[str] = field(default_factory=set)
    superseded: set[tuple[str, str | None]] = field(default_factory=set)

    def is_superseded(self, name: str, *definitions: ResolvedMcpServer | None) -> bool:
        return name in self.disconnected or any(
            d is not None and ((d.owner, None) in self.superseded or (d.owner, name) in self.superseded)
            for d in definitions
        )

    def accept_snapshot(self, source: str | None) -> None:
        # Track the scope even for an empty withdrawal: the first activation
        # may still be reading and have no definition yet. A local plugin
        # refresh cannot fence user servers; a user withdrawal must do so.
        owners = (source,) if source is not None else ("standard-plugin", "user")
        for older in _plugin_reconciles:
            if older is self:
                break
            for owner in owners:
                if self.names is None:
                    older.superseded.add((owner, None))
                else:
                    older.superseded.update((owner, name) for name in self.names
                                            if older.names is None or name in older.names)


_plugin_reconciles: list[_PluginReconcile] = []


async def reconcile_mcp_sources(source: str | None = None, *, server_names: frozenset[str] | None = None) -> dict:
    """Apply source-file changes without restarting unrelated MCP servers."""

    if source == "standard-plugin" and not standard_plugins_enabled():
        return {"success": False, "error": "Standard plugins are disabled"}
    return await _run_mcp_source_update(source, server_names=server_names)


async def replace_mcp_source(
    source: str, config: dict, connector_ids: list[str] | None = None,
) -> dict:
    """Replace a host-managed MCP source in memory and reconcile its connections."""

    if source != "connector":
        return {"success": False, "error": f"Unsupported runtime MCP source: {source}"}
    if not isinstance(config, dict):
        return {"success": False, "error": "config must be an object"}
    raw_servers = config.get("mcpServers", {})
    if not isinstance(raw_servers, dict):
        return {"success": False, "error": "mcpServers must be an object"}
    servers: dict[str, dict] = {}
    for name, server_config in raw_servers.items():
        if not isinstance(name, str) or not name.strip() or not isinstance(server_config, dict):
            return {"success": False, "error": "Invalid MCP server entry"}
        servers[name] = dict(server_config)

    if connector_ids is not None and (
        not isinstance(connector_ids, list) or not connector_ids
        or any(not isinstance(item, str) or not item.strip() for item in connector_ids)
    ):
        return {"success": False, "error": "connectorIds must be a non-empty list for the connector source"}

    if connector_ids is not None:
        connector_ids = sorted({item.strip().lower() for item in connector_ids})
    return await _run_mcp_source_update(source, servers=servers, connector_ids=connector_ids)


async def _run_mcp_source_update(
    source: str | None, *, servers: dict[str, dict] | None = None,
    connector_ids: list[str] | None = None, server_names: frozenset[str] | None = None,
) -> dict:
    # A direct disconnect must also fence queued work that has no epoch yet.
    update = _PluginReconcile(server_names)
    _plugin_reconciles.append(update)
    try:
        async with _mcp_source_update(source) as ready:
            if not ready:
                return {"success": False, "error": "MCP startup is still loading; retry the source update after readiness."}
            if servers is not None and connector_ids is not None:
                # Scope includes removals. Merge against the latest accepted overrides,
                # including any connections that have not yet started their handshake.
                existing = _mcp_source_overrides.get("connector")
                if existing is None:
                    existing = {
                        name: definition.config
                        for name, definition in _mcp_server_definitions.items()
                        if definition.owner == "connector"
                    }
                retained = {
                    name: value for name, value in existing.items()
                    if str(value.get("_connectorId", "")).strip().lower() not in connector_ids
                }
                incoming = {
                    name: value for name, value in servers.items()
                    if str(value.get("_connectorId", "")).strip().lower() in connector_ids
                }
                conflicts = sorted(retained.keys() & incoming.keys())
                if conflicts:
                    return {"success": False, "error": (
                        "MCP server names belong to connectors outside connectorIds: "
                        + ", ".join(conflicts)
                    )}
                servers = {**retained, **incoming}
            plan = await _plan_mcp_source_update(source, connector_ids, update, servers)
            if isinstance(plan, dict):
                return plan
            if servers is not None:
                _mcp_source_overrides["connector"] = servers
        # Handshakes and closes can block. They only hold their own server lock.
        return await _finish_mcp_source_update(source, *plan)
    finally:
        _plugin_reconciles.remove(update)


async def _retire_mcp_server_locked(name: str, before: ResolvedMcpServer | None,
                                    after: ResolvedMcpServer | None) -> dict | None:
    """Revoke the published tools and transport for a removed or disabled definition."""
    if busy := _plugin_busy(name, withdraw=True):
        return {"name": name, **busy}
    if after is None:
        result = await _disconnect_mcp_server(name, remove_definition=True)
        return {"name": name, "action": "removed", **result}
    _mcp_server_definitions[name] = after
    if before is None or not before.config.get("disabled", False) or any(
        connection.name == name for connection in _owned_mcp_connections()
    ):
        result = await _disconnect_mcp_server(name)
        return {"name": name, "action": "disabled", **result}
    _record_status(name, "disabled", definition=after)
    return None


async def _plan_mcp_source_update(
    source: str | None, connector_ids: list[str] | None,
    plugin_update: _PluginReconcile, servers: dict[str, dict] | None,
) -> tuple[list[asyncio.Task], str | None] | dict:
    """Validate a snapshot and enqueue its changes before the next update can merge."""
    server_names = plugin_update.names
    if source is not None and source not in {"system", "connector", "user", "standard-plugin"}:
        return {"success": False, "error": f"Unknown MCP source: {source}"}
    if not _mcp_config_path:
        return {"success": False, "error": "MCP source paths are not initialized"}

    previous = dict(_mcp_server_definitions)
    pending: dict[str, ResolvedMcpServer | None] = {}
    for task, (name, target) in _mcp_pending_source_servers.items():
        if not task.done():
            pending[name] = target
            if target is not None and target.owner in {"system", "connector"}:
                previous[name] = target
    epochs = _mcp_connection_epochs.copy()
    try:
        strict = source == "standard-plugin" or (source is None and bool(os.environ.get("BOX_AGENT_STANDARD_PLUGIN_ROOT")))
        snapshot = await _read_live_sources(
            _mcp_config_path, strict_projection=strict,
            projection_names=server_names if source == "standard-plugin" else None,
            connector_override=servers,
        )
        current = _runtime_servers(snapshot, publish_policy=source != "standard-plugin")
    except Exception as error:
        return {"success": False, "error": str(error)}

    if source in (None, "user", "standard-plugin"):
        plugin_update.accept_snapshot(source)
        # An earlier first enable may already have published during this read.
        for name, definition in _mcp_server_definitions.items():
            if (name not in previous and definition.owner in {"standard-plugin", "user"}
                    and not plugin_update.is_superseded(name, definition)):
                previous[name] = definition
                epochs[name] = _mcp_connection_epochs.get(name)

    def unchanged(live: ResolvedMcpServer | None, after: ResolvedMcpServer) -> bool:
        if live is None or live.fingerprint != after.fingerprint:
            return False
        status = _mcp_status.get(after.name)
        # Re-adding the same source while its old owner is retiring is a new
        # activation. Join the close and publish a replacement before acknowledging.
        removing = any(r.removed_source is live for r in _mcp_retiring_connections.values())
        if status and status.state == "disabled" and any(
            c.name == after.name and getattr(c, "_plugin_withdrawn", False) for c in _mcp_connections
        ):
            return False
        return not removing and (status is None or status.state != "failed")

    async def apply(name: str, before: ResolvedMcpServer | None, after: ResolvedMcpServer | None) -> dict | None:
        # A full refresh can mix ordinary servers and local settings edits.
        # Keep the actual owner for ACP even after deleting its definition.
        owner = after or before
        local_edit = owner is not None and owner.installed_plugin
        async with _mcp_reconnect_locks.setdefault(name, asyncio.Lock()):
            # The cold loader owns its handshake. Joining it here keeps sibling
            # updates independent, and cancelling a waiter must not cancel startup.
            cold = _mcp_initial_connections.get(name)
            if cold is not None and not cold.done():
                try:
                    async with _timeout(max(5.0, get_mcp_timeout_config().connect_timeout)):
                        await asyncio.wait({cold})
                except TimeoutError:
                    return {"name": name, "success": False, "busy": True,
                            "error": f"MCP server '{name}' is still starting; retry"}
            live = _mcp_server_definitions.get(name)
            superseded = plugin_update.is_superseded(name, before, after, live)
            plugin_changed = live is not before and any(
                d and d.owner == "standard-plugin" for d in (before, after, live)
            )
            # A user re-add queued behind its own removal sees that exact epoch
            # with the old definition gone. Direct disconnects remain fenced.
            removed = (live is None and before is not None and not before.binds_standard_apps
                       and name in pending and pending[name] is None)
            user_changed = any(d and d.owner == "user" for d in (before, after, live)) and (
                (live is not before and not removed) or epochs.get(name) is not _mcp_connection_epochs.get(name)
            )
            if superseded or plugin_changed or user_changed:
                return {"name": name, "success": False, "busy": True,
                        "error": f"MCP server '{name}' changed; retry"}
            # Compare against the live owner after earlier changes have settled.
            # A queued removal followed by re-adding the same config is not a no-op.
            if after is None and not in_scope(live):
                return None
            if after is None or after.config.get("disabled", False):
                retired = await _retire_mcp_server_locked(name, live, after)
                if retired and local_edit:
                    retired["_localPluginEdit"] = True
                return retired
            status = _mcp_status.get(name)
            if after.binds_standard_apps and status and status.state == "deferred":
                # Only scoped host verification requires a live handshake for an idle plugin.
                if server_names is None:
                    if not unchanged(live, after):
                        _mcp_server_definitions[name] = after
                        _record_status(name, "deferred", definition=after)
                    return None
            elif unchanged(live, after):
                # Display metadata is not transport identity. Preserve live MCP App bindings.
                if status is not None:
                    status.connector_name = after.connector_name
                for connection in _mcp_connections:
                    if connection.name == name:
                        connection.connector_name = after.connector_name
                        for tool in connection.tools:
                            tool._connector_name = after.connector_name
                return None
            if busy := _plugin_busy(name, withdraw=True):
                return {"name": name, **busy}
            # Use this update's validated snapshot, even if a newer one is queued.
            _mcp_server_definitions[name] = after
            result = await _reconnect_mcp_server_locked(name)
            return {"name": name, "action": "added" if live is None else "modified", **result,
                    **({"_localPluginEdit": True} if local_edit else {})}

    def in_scope(definition: ResolvedMcpServer | None) -> bool:
        return definition is not None and (
            source is None or definition.owner == source
        ) and (
            connector_ids is None or definition.connector_id in connector_ids
        )

    def finished(task: asyncio.Task) -> None:
        _mcp_pending_source_servers.pop(task, None)
        notify = _mcp_recovery_notification.get()
        if notify is not None and not task.cancelled() and task.exception() is None:
            result = task.result()
            if result and result.get("action") and not result.get("superseded"):
                notify()

    # Only a missing declaration revokes a cloud service. A rejected declaration
    # must neither retire it nor suppress explicit withdrawals of other names.
    invalid = snapshot.invalid_cloud_projections if source in (None, "user") else frozenset()
    error = "standard-plugin: invalid cloud projection" if invalid else None
    operations = []
    all_names = sorted(set(previous) | set(current))
    for name in all_names:
        # A single package change must not reconnect an unrelated failed server.
        if server_names is not None and name not in server_names:
            continue
        before = previous.get(name)
        if name in invalid and before is not None and before.owner == "user":
            continue
        if source in (None, "standard-plugin") and snapshot.installation_unavailable(before):
            error = "standard-plugin: unreadable installation"
            continue
        after = current.get(name)
        before_in_scope, after_in_scope = in_scope(before), in_scope(after)
        # Runtime CUA definitions depend on user/system disable aliases. A
        # scoped policy refresh must revoke (or restore) that one derived
        # transport even though its connection remains system-owned.
        if (_cua_service is not None and _cua_service.uses_driver_tools
                and name == _cua_service.name and before is not None and after is not None
                and before.owner == after.owner == "system"
                and before.source_path == after.source_path == "<runtime:cua>"
                and bool(before.config.get("disabled")) != bool(after.config.get("disabled"))):
            before_in_scope = after_in_scope = True
        if not before_in_scope and not after_in_scope:
            continue
        # Do not activate a newly revealed owner outside the requested scope.
        target = after if after_in_scope else None
        # Full-file refreshes include untouched peers. Never join their cold or
        # hot handshakes, unless an earlier queued change would replace them.
        live = _mcp_server_definitions.get(name)
        queued = pending.get(name, live)
        # Explicit restores must recheck the outcome under the per-server lock.
        if connector_ids is None and live is not None and not live.binds_standard_apps:
            if target is None and queued is None and any(
                r.removed_source is live for r in _mcp_retiring_connections.values()
            ):
                continue
            if target is not None and queued is not None and unchanged(live, target):
                status = _mcp_status.get(name)
                display_name = getattr(status, "connector_name", live.connector_name)
                if (queued.fingerprint == target.fingerprint
                        and display_name == target.connector_name == queued.connector_name
                        and (not target.config.get("disabled") or name in pending)):
                    continue
        task = asyncio.create_task(apply(name, before, target), name=f"mcp-update:{name}")
        _mcp_pending_source_servers[task] = (name, target)
        task.add_done_callback(finished)
        operations.append(task)
    return operations, error


async def _finish_mcp_source_update(source: str | None, operations: list[asyncio.Task], error: str | None) -> dict:
    # Keep the operation registered until all its queued writes have finished,
    # even when a peer fails. Otherwise a later withdrawal cannot fence them.
    results = []
    for result in await asyncio.gather(*operations, return_exceptions=True):
        if isinstance(result, BaseException):
            raise result
        if result is not None:
            results.append(result)
    # A withdrawn tool may still be returning a result on its old transport.
    # Only publish a disconnect or replacement when the switch is complete.
    busy = next((result for result in results if result.get("busy")), None)
    return {
        "success": not error and all(result.get("success", False) for result in results),
        **({"error": error} if error else {}),
        **({"busy": True, "error": busy["error"]} if busy else {}),
        "source": source,
        "results": [result for result in results if not result.get("busy")],
        "configPaths": get_mcp_config_paths(),
    }


async def _reconnect_mcp_server_locked(name: str) -> dict:
    """Reconnect one server from the resolved multi-source registry."""
    global _mcp_connections

    epoch = _begin_mcp_connection(name)
    def obsolete() -> bool:
        return _mcp_connection_epochs.get(name) is not epoch

    superseded = {"success": False, "superseded": True}
    definition = _mcp_server_definitions.get(name)
    if definition is None:
        return {"success": False, "error": f"Server '{name}' not found in MCP sources"}
    try:
        server_config = _materialize_server_config(definition)
    except Exception as error:
        _record_status(name, "failed", error=str(error), definition=definition)
        return {"success": False, "error": str(error)}

    if server_config.get("disabled"):
        retired = await _retire_mcp_server_locked(name, definition, definition)
        if retired is not None and not retired["success"]:
            return retired
        return {"success": False, "error": "Server is disabled", "configPath": definition.source_path}

    if (_cua_service is not None and _cua_service.uses_driver_tools
            and name == _cua_service.name):
        try:
            await _cua_service.prepare(require_pinned=False)
        except (OSError, RuntimeError, ValueError) as error:
            if obsolete():
                return superseded
            _record_status(name, "failed", error=str(error), definition=definition)
            return {"success": False, "error": str(error)}

    if obsolete():
        return superseded
    catalog = get_mcp_tool_catalog()
    # Plugin activation is optional. Revoking its own tools is sufficient:
    # an unrelated connector, CUA or tool search must not wait for it.
    if not definition.binds_standard_apps:
        catalog.mark_server_loading(name)
    try:
        # Revoke tools now, but keep ownership of the old transport until its
        # teardown finishes. Global shutdown also joins it if this job is cancelled.
        old_conn = next((c for c in _owned_mcp_connections() if c.name == name), None)
        if old_conn:
            old_conn.tools = []
            catalog.remove_server(name)
            try:
                await old_conn.disconnect()
            except asyncio.CancelledError:
                if not obsolete():
                    _record_status(name, "failed", error="MCP reconnection cancelled", definition=definition)
                raise
            except Exception as error:
                if obsolete():
                    return superseded
                _record_status(name, "failed", error=str(error), definition=definition)
                return {"success": False, "error": str(error), "configPath": definition.source_path}
            _mcp_connections = [c for c in _mcp_connections if c is not old_conn]
            _mcp_retiring_connections.pop(id(old_conn), None)
            if obsolete():
                return superseded

        url = server_config.get("url")
        command = server_config.get("command")
        transport_label = url or command or ""
        if _waiting_for_credential(definition):
            _record_status(
                name, "connecting", transport=transport_label,
                error="Waiting for host credential", definition=definition,
            )
            return {
                "success": False, "waitingForCredential": True,
                "error": "Waiting for host credential", "configPath": definition.source_path,
            }
        conn = None
        _record_status(name, "connecting", transport=transport_label)
        try:
            conn = _build_connection(definition)
            conn._app_epoch = epoch
            if old_conn is not None:
                conn._web_search_concurrency_limiter = getattr(old_conn, "_web_search_concurrency_limiter", None)
            success = await conn.connect()
        except asyncio.CancelledError:
            if conn is not None:
                _retain_cancelled_handshake(conn)
            if not obsolete():
                _record_status(name, "failed", transport=transport_label, error="MCP reconnection cancelled")
            raise
        except Exception as e:
            if obsolete():
                if conn is not None:
                    await _close_obsolete_connection(conn)
                return superseded
            _record_status(
                name,
                "failed",
                transport=transport_label,
                error=str(e),
                auth_status=_mcp_auth_status(e),
                failed_connection=conn,
            )
            return {"success": False, "error": str(e), "configPath": definition.source_path}

        if obsolete():
            await _close_obsolete_connection(conn)
            return superseded
        if success and conn.last_error is None:
            _mcp_connections.append(conn)
            _replace_server_catalog(conn)
            _record_status(
                name, "connected",
                transport=transport_label,
                tool_count=len(conn.tools),
                tools=[t.name for t in conn.tools],
            )
            if definition.binds_standard_apps:
                _start_mcp_recovery(_save_plugin_hints(definition, list(conn.tools)), "save-plugin-search-hints")
            return {"success": True, "toolCount": len(conn.tools), "tools": [t.name for t in conn.tools], "configPath": definition.source_path}

        _record_status(
            name,
            "failed",
            transport=transport_label,
            error=conn.last_error,
            auth_status=conn.last_auth_status,
            failed_connection=conn,
        )
        result = {"success": False, "error": conn.last_error or "connect() returned False", "configPath": definition.source_path}
        network_error = any(
            isinstance(error, (httpx.ConnectError, httpx.ConnectTimeout, socket.gaierror))
            for cause in (getattr(conn, "_connect_error", None), getattr(conn, "_close_error", None))
            for error in _walk_exception_tree(cause)
        )
        if network_error and conn.is_remote_http and conn.last_auth_status is None:
            result["retryable"] = True
        return result
    finally:
        if not definition.binds_standard_apps:
            catalog.mark_server_ready(name)


def _resolve_mcp_app_connection(
    server_name: str, *, server_identity: str | None, allowed_connector_ids: frozenset[str] | Callable[[], frozenset[str]],
    completed_call: bool = False, returning_resource: bool = False,
) -> MCPServerConnection:
    connections = _mcp_connections if completed_call or returning_resource else _published_mcp_connections()
    connection = next((item for item in connections if item.name == server_name), None)
    if connection is None or not connection.apps_enabled:
        raise McpAppError("APP_SERVER_UNAVAILABLE")
    if not completed_call and (connection.session is None or connection._close_requested.is_set()):
        raise McpAppError("APP_SERVER_UNAVAILABLE")
    if (not connection.server_identity
            or (server_identity is not None and connection.server_identity != server_identity)
            or connection._app_epoch is not _mcp_connection_epochs.get(server_name)
            or (isinstance(connection.auth, DynamicBearerAuth) and connection.auth.app_scope_changed())):
        raise McpAppError("APP_SERVER_CHANGED")
    allowed = allowed_connector_ids() if callable(allowed_connector_ids) else allowed_connector_ids
    if connection.connector_id is not None and connection.connector_id not in allowed:
        raise McpAppError("APP_CONNECTOR_DISABLED")
    return connection


@dataclass(frozen=True)
class McpAppBinding:
    server_identity: str
    generation: int
    standard_binding: str | None = None
    local_standard_plugin: tuple[str, str] | None = None


def current_mcp_app_binding(
    server_name: str, allowed_connector_ids: Callable[[], frozenset[str]], *, completed_call: bool = False,
    returning_resource: bool = False,
) -> McpAppBinding:
    connection = _resolve_mcp_app_connection(
        server_name, server_identity=None, allowed_connector_ids=allowed_connector_ids, completed_call=completed_call,
        returning_resource=returning_resource,
    )
    definition = getattr(connection, "standard_definition", None)
    # Cloud aliases also have package metadata, but only the local projection owns this grant.
    local_plugin = None
    if definition is not None and definition.owner == "standard-plugin" and definition.name == server_name:
        package = definition.standard_package
        if package:
            local_plugin = (package["id"], package["version"])
    return McpAppBinding(connection.server_identity, connection.app_generation,
                         definition.fingerprint if definition is not None else None, local_plugin)


async def prepare_plugin_header(
    server_name: str, plugin_id: str, version: str, activation: str, resource_uri: str,
    *, bound: bool, badge_tool: str | None, on_reconnect: Callable[[], None] | None,
) -> str:
    """Admit just the published local plugin before joining its lazy connection."""
    from box_agent.plugins.standard_package import conversation_header

    definition = _mcp_server_definitions.get(server_name)
    if (not definition or definition.owner != "standard-plugin" or definition.name != server_name
            or not definition.standard_package or definition.connector_id is not None
            or definition.standard_package["id"] != plugin_id or definition.standard_package["version"] != version
            or definition.config.get("x-raccoon-standard-plugin") != activation):
        raise McpAppError("APP_SERVER_CHANGED")
    if bound:
        # Bound requests must match the exact grant issued after a successful UI read.
        # Never launch a new connection on behalf of a stale panel.
        return definition.fingerprint
    root = Path(definition.config.get("env", {}).get("PLUGIN_ROOT", ""))
    try:
        header = await asyncio.to_thread(
            plugin_mcp_io.read, partial(conversation_header, root, plugin_id), wait_for_slot=True,
        )
    except (ValueError, OSError) as exc:
        raise McpAppError("APP_RESOURCE_NOT_ALLOWED") from exc
    selected = header.get("server")
    if selected is None:
        candidates = [d.name for d in _mcp_server_definitions.values()
                      if d.owner == "standard-plugin" and d.config.get("x-raccoon-standard-plugin") == activation]
        selected = candidates[0] if len(candidates) == 1 else None
    if (selected != server_name or header.get("resourceUri") != resource_uri
            or not resource_uri.startswith("ui://")):
        raise McpAppError("APP_RESOURCE_NOT_ALLOWED")
    if badge_tool is not None and badge_tool != header.get("badgeTool"):
        raise McpAppError("APP_TOOL_NOT_ALLOWED")
    if _mcp_server_definitions.get(server_name) != definition:
        raise McpAppError("APP_SERVER_CHANGED")
    # User-initiated opens can recover a failed transport. Polls can join the
    # initial handshake, but must not retry a failed connection every interval.
    await prepare_mcp_app_connection(server_name, frozenset, on_reconnect, retry_connection=badge_tool is None)
    return definition.fingerprint


async def prepare_mcp_app_connection(
    server_name: str, selected_connectors: Callable[[], frozenset[str]], on_reconnect: Callable[[], None] | None,
    *, retry_connection: bool = False,
) -> bool:
    """Return whether this open used or joined a replacement connection."""
    observed_status = _mcp_status.get(server_name) if retry_connection else None
    initial_connection = next((item for item in _mcp_connections if item.name == server_name), None)
    observed_epoch = _mcp_connection_epochs.get(server_name)
    async with _timeout(15):
        await wait_for_mcp_server(server_name)
        try:
            if await activate_deferred_plugin(server_name):
                if on_reconnect is not None:
                    on_reconnect()
                return False
        except ValueError as error:
            raise McpAppError("APP_SERVER_UNAVAILABLE") from error
        if (observed_status is not None and observed_status.state in {"connected", "failed"}
                and observed_status.auth_status not in {401, 403} and initial_connection is not None
                and initial_connection in _mcp_connections and initial_connection._interrupted_source is not None
                and initial_connection._app_epoch is observed_epoch
                and _mcp_connection_epochs.get(server_name) is observed_epoch):
            # The SDK owner knows it lost the transport but may still be closing.
            # Its final status distinguishes an interruption from a 401/403.
            owner = initial_connection._connection_task
            if owner is not None and not owner.done():
                await asyncio.shield(owner)
            if observed_status.state == "connected" and _mcp_connection_epochs.get(server_name) is observed_epoch:
                observed_status = _mcp_status.get(server_name)
            await wait_for_mcp_server(server_name)
        connection = next((item for item in _mcp_connections if item.name == server_name), None)
        if connection is None or connection.session is None or connection._close_requested.is_set():
            status = _mcp_status.get(server_name)
            if status and status.auth_status in {401, 403}:
                raise McpAppError("APP_AUTH_REQUIRED")
            if retry_connection and status and status.state == "disabled":
                raise McpAppError("APP_CONNECTOR_DISABLED")
            if status is None or status is not observed_status or status.state != "failed":
                return False

            def retry_failed(definition: ResolvedMcpServer | None) -> bool:
                # A disconnect revokes its epoch before cleanup publishes the final status.
                # Another completed attempt also replaces the status, even on failure.
                if (_mcp_status.get(server_name) is not observed_status
                        or _mcp_connection_epochs.get(server_name) is not observed_epoch
                        or any(r.owner.name == server_name for r in _mcp_retiring_connections.values())):
                    return False
                selected = selected_connectors()
                if definition is None:
                    raise McpAppError("APP_SERVER_UNAVAILABLE")
                if (definition.config.get("disabled")
                        or (definition.connector_id is not None and definition.connector_id not in selected)):
                    raise McpAppError("APP_CONNECTOR_DISABLED")
                return True

            reconnect = reconnect_mcp_server(server_name, retry_if=retry_failed)
        else:
            if retry_connection and (
                connection is not initial_connection or observed_epoch is not _mcp_connection_epochs.get(server_name)
                or (observed_status is not None and observed_status.state != "connected")
            ):
                # This click joined a replacement while waiting, including when its login has since changed.
                return True
            if (not connection.apps_enabled or not isinstance(connection.auth, DynamicBearerAuth)
                    or not connection.auth.app_scope_changed()):
                return False
            selected = selected_connectors()
            if connection.connector_id is not None and connection.connector_id not in selected:
                raise McpAppError("APP_CONNECTOR_DISABLED")
            reconnect = reconnect_mcp_server(server_name, expected_session=connection.session)

        # One card may time out while another is waiting for this shared handshake.
        job = _start_mcp_recovery(reconnect, f"mcp-app-recovery:{server_name}", on_reconnect)
        result = await asyncio.shield(job)
        if not result.get("success"):
            status = _mcp_status.get(server_name)
            if status and status.auth_status in {401, 403}:
                raise McpAppError("APP_AUTH_REQUIRED")
            if retry_connection and status and status.state == "disabled":
                raise McpAppError("APP_CONNECTOR_DISABLED")
            raise McpAppError("APP_SERVER_UNAVAILABLE")
        return True


def resolve_mcp_app_tool(
    server_name: str,
    remote_name: str,
    *,
    server_identity: str,
    allowed_connector_ids: frozenset[str] | Callable[[], frozenset[str]],
    generation: int | None = None,
    actor: str = "app",
) -> MCPTool:
    """Resolve one trusted server binding; names never route across services."""
    connection = _resolve_mcp_app_connection(
        server_name, server_identity=server_identity,
        allowed_connector_ids=allowed_connector_ids,
    )
    matches = [tool for tool in connection.tools if tool.remote_name == remote_name]
    if len(matches) != 1:
        raise McpAppError("APP_TOOL_UNAVAILABLE")
    tool = matches[0]
    if tool.mcp_server_identity != connection.server_identity:
        raise McpAppError("APP_SERVER_CHANGED")
    if generation is not None and tool.mcp_generation != generation:
        raise McpAppError("APP_BINDING_EXPIRED")
    if not mcp_tool_allows(tool, actor):
        raise McpAppError("APP_TOOL_NOT_ALLOWED")
    return tool


def _is_terminated_session(error: McpError) -> bool:
    return error.error.code in (32600, -32000) and error.error.message == "Session terminated"


def _report_terminal_session_error(name: str, session: ClientSession | None, error: Exception) -> bool:
    if not isinstance(error, (SessionRejected, ClosedResourceError, BrokenResourceError, EndOfStream)):
        return False
    for connection in _mcp_connections:
        if session is not None and connection.name == name and connection.session is session:
            connection._invalidate_session("MCP session closed")
            break
    return True


def is_mcp_app_resource_not_found(
    error: types.ErrorData, resource_uri: str, *, historical_entry: bool = False,
) -> bool:
    """Distinguish a missing resource from other JSON-RPC Invalid Params errors."""
    if error.code == -32002:
        return True
    if error.code != -32602 or error.data not in (None, {}, {"uri": resource_uri}):
        return False
    if error.message in {
        "Resource not found", f"Resource not found: {resource_uri}",
        f"Resource {resource_uri} not found", f"Unknown resource: {resource_uri}",
    }:
        return True
    # Some App servers omit data for a retired entry page. Ordinary reads still
    # require the matching URI for these messages.
    return (historical_entry or error.data == {"uri": resource_uri}) and error.message in {
        "Unknown UI resource", "未知卡片资源", "リソースが見つかりません",
    }


async def read_mcp_app_resource(
    server_name: str,
    resource_uri: str,
    *,
    server_identity: str,
    generation: int,
    allowed_connector_ids: frozenset[str] | Callable[[], frozenset[str]],
    require_ui: bool = True,
    saved_ui_uri: str | None = None,
    ui_tool_name: str | None = None,
) -> dict[str, Any]:
    """Read the session's saved entry or a page currently advertised by its tool."""
    connection = _resolve_mcp_app_connection(
        server_name, server_identity=server_identity,
        allowed_connector_ids=allowed_connector_ids,
    )

    def check_resource() -> None:
        if connection.app_generation != generation:
            raise McpAppError("APP_BINDING_EXPIRED")
        if not require_ui or (resource_uri == saved_ui_uri and resource_uri.startswith("ui://")):
            return
        if not any(tool.mcp_ui_resource_uri == resource_uri and (
            ui_tool_name is None or (tool.remote_name == ui_tool_name and mcp_tool_allows(tool, "model"))
        ) for tool in connection.tools):
            raise McpAppError("APP_RESOURCE_NOT_ALLOWED")

    check_resource()
    session = connection.session
    request = (_plugin_request(server_name, session)
               if getattr(connection, "standard_definition", None) is not None else nullcontext())
    async with request, _timeout(connection._get_execute_timeout()):
        try:
            response = await session.read_resource(resource_uri)
        except HttpServerError as exc:
            raise McpAppError("MCP_APP_RESOURCE_UNAVAILABLE") from exc
        except Exception as exc:
            if _mcp_auth_status(exc) is not None:
                raise McpAppError("APP_AUTH_REQUIRED") from exc
            if _report_terminal_session_error(server_name, session, exc):
                raise McpAppError("APP_SERVER_UNAVAILABLE") from exc
            if isinstance(exc, McpError) and is_mcp_app_resource_not_found(exc.error, resource_uri):
                raise McpAppError("APP_RESOURCE_NOT_FOUND") from exc
            raise
        value = response.model_dump(mode="json", by_alias=True, exclude_none=True)
        contents = value.get("contents", [])
        if require_ui:
            contents = [item for item in contents if item.get("uri") == resource_uri]
            if len(contents) != 1 or contents[0].get("mimeType") != UI_MIME_TYPE:
                raise McpAppError("APP_RESOURCE_INVALID")
            content = contents[0]
            if not isinstance(content.get("text"), str) and not isinstance(content.get("blob"), str):
                raise McpAppError("APP_RESOURCE_INVALID")
            # Content metadata wins. Older servers may put static CSP on the listing.
            meta = content.get("_meta")
            if not isinstance(meta, dict) or not isinstance(meta.get("ui"), dict):
                try:
                    cursor = None
                    seen_cursors: set[str] = set()
                    while True:
                        listed = (
                            await session.list_resources()
                            if cursor is None else await session.list_resources(
                                params=types.PaginatedRequestParams(cursor=cursor),
                            )
                        )
                        resource = next((item for item in listed.resources
                                         if str(item.uri) == resource_uri), None)
                        if resource is not None:
                            resource_meta = getattr(resource, "meta", None)
                            if (isinstance(resource_meta, dict)
                                    and isinstance(resource_meta.get("ui"), dict)):
                                content["_meta"] = {**(meta or {}), "ui": resource_meta["ui"]}
                            break
                        cursor = listed.nextCursor
                        if cursor is None or cursor in seen_cursors:
                            break
                        seen_cursors.add(cursor)
                except (McpError, AttributeError, ClosedResourceError, BrokenResourceError, EndOfStream) as exc:
                    # UI-only resources need not be listed. Missing policy remains
                    # restrictive in the host; this never loosens a declared CSP.
                    if _report_terminal_session_error(server_name, session, exc):
                        raise McpAppError("APP_SERVER_UNAVAILABLE") from exc
        current = _resolve_mcp_app_connection(
            server_name, server_identity=server_identity,
            allowed_connector_ids=allowed_connector_ids, returning_resource=True,
        )
        if current is not connection:
            raise McpAppError("APP_BINDING_EXPIRED")
        check_resource()
        try:
            return bounded_json({**value, "contents": contents})
        except (TypeError, ValueError):
            raise McpAppError("APP_RESOURCE_TOO_LARGE") from None


async def call_mcp_app_tool(
    server_name: str,
    remote_name: str,
    arguments: dict[str, Any],
    *,
    server_identity: str,
    generation: int,
    allowed_connector_ids: frozenset[str] | Callable[[], frozenset[str]],
    invocation_context: ToolInvocationContext | None = None,
    is_cancelled: Callable[[], bool] | None = None,
    actor: str = "app",
) -> dict[str, Any]:
    """Dispatch once through the shared invocation guards, without an LLM turn."""
    from .base import bind_tool_cancellation
    from .engine.execution import invoke_tool_once

    def resolve() -> MCPTool:
        return resolve_mcp_app_tool(
            server_name, remote_name, server_identity=server_identity,
            generation=generation, allowed_connector_ids=allowed_connector_ids, actor=actor,
        )

    tool = resolve()
    if not isinstance(arguments, dict):
        raise McpAppError("APP_ARGUMENTS_INVALID")
    try:
        arguments = bounded_json(arguments)
    except (TypeError, ValueError):
        raise McpAppError("APP_ARGUMENTS_INVALID") from None
    if is_cancelled is not None and is_cancelled():
        raise McpAppError("APP_CALL_CANCELLED")

    def admit() -> str | None:
        if is_cancelled is not None and is_cancelled():
            return "APP_CALL_CANCELLED"
        try:
            if resolve() is not tool:
                return "APP_BINDING_EXPIRED"
        except McpAppError as error:
            return error.code
        return None

    captured: list[dict[str, Any]] = []
    with (capture_raw_app_result(captured.append),
          bind_tool_cancellation(is_cancelled or (lambda: False)), bind_mcp_app_admission(admit)):
        result = await invoke_tool_once(
            tool, arguments, context=invocation_context, admission_check=admit,
        )
    if captured:
        return captured[0]
    # Local validation/guard failure, transport failure, or unavailable host-only
    # projection. Never replay a remote write to obtain a missing response.
    if result.success:
        raise McpAppError("APP_RESULT_UNAVAILABLE")
    return {"content": [{"type": "text", "text": result.error or result.content or "MCP App call failed"}],
            "isError": True}
