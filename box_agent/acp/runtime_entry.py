"""Clean entry point for the standalone ACP runtime binary.

PyInstaller freezes this module as the main script.  It must NOT import
anything at module level that prints to stdout — the ACP protocol owns
stdout exclusively.
"""

import json
import os
import sys


WEB_EXTRACT_MCP_ARG = "--web-extract-mcp"
CUA_MCP_ARG = "--cua-mcp"
CUA_NATIVE_ARG = "--cua-native"
BOOTSTRAP_MCP_CONFIG_ARG = "--bootstrap-mcp-config"
MANAGE_PLUGINS_ARG = "--manage-plugins"
INSPECT_STANDARD_PLUGIN_ARG = "--inspect-standard-plugin"


class _McpStdoutProxy:
    """Give MCP an owned stdout buffer without closing the launcher stream."""

    def __init__(self, stream: object) -> None:
        self._stream = stream
        self.buffer = os.fdopen(os.dup(stream.fileno()), "wb")

    def __getattr__(self, name: str) -> object:
        return getattr(self._stream, name)


def _preload_frozen_acp_schema() -> None:
    """Avoid source inspection for ACP field documentation in frozen binaries."""
    if not getattr(sys, "frozen", False):
        return

    from importlib import import_module
    from pydantic._internal import _fields

    extract_docstrings = _fields.extract_docstrings_from_cls

    def extract_runtime_docstrings(cls, *args, **kwargs):
        # SDK 0.12.1 enables use_attribute_docstrings on all ACP models.
        # Frozen modules have no source; Pydantic repeatedly scans frames and
        # modules looking for it. Field descriptions are optional metadata.
        if cls.__module__ == "acp.schema":
            return {}
        return extract_docstrings(cls, *args, **kwargs)

    _fields.extract_docstrings_from_cls = extract_runtime_docstrings
    try:
        import_module("acp.schema")
    finally:
        # Keep other models and subsequent imports on Pydantic's normal path.
        _fields.extract_docstrings_from_cls = extract_docstrings


def main() -> None:
    if sys.argv[1:] == [MANAGE_PLUGINS_ARG]:
        from box_agent.plugins.management import main as manage_plugins
        manage_plugins()
        return

    if sys.argv[1:2] == [INSPECT_STANDARD_PLUGIN_ARG]:
        from box_agent.plugins.standard_package import inspect_standard_plugin

        cloud = sys.argv[3:] == ["--with-diagnostics", "--for-cloud"]
        diagnostics = cloud or sys.argv[3:] == ["--with-diagnostics"]
        if len(sys.argv) < 3 or not sys.argv[2] or (len(sys.argv) > 3 and not diagnostics):
            raise SystemExit(f"Usage: {INSPECT_STANDARD_PLUGIN_ARG} <selected-directory> [--with-diagnostics [--for-cloud]]")
        try:
            plan = inspect_standard_plugin(sys.argv[2], for_cloud=cloud)
        except (ValueError, OSError) as exc:
            raise SystemExit(f"Invalid standard plugin: {exc}") from None
        # Legacy hosts ignore unknown fields and would report a normal installation.
        if not diagnostics and (plan.get("warnings") or not (plan["skills"] or plan["mcpServers"])):
            raise SystemExit("Partial or empty plugin plan requires --with-diagnostics")
        sys.stdout.buffer.write((json.dumps(plan, sort_keys=True) + "\n").encode("utf-8"))
        return

    if sys.argv[1:] == ["--history-import-worker"]:
        from box_agent.session_import_worker import main as run_history_import
        run_history_import()
        return

    if sys.argv[1:2] == [CUA_NATIVE_ARG]:
        import argparse
        from box_agent._vendor.mac_cua.cua_adapter.cua_native import window_context

        parser = argparse.ArgumentParser(description="Read-only native AX window context")
        parser.add_argument("--pid", type=int, required=True)
        args = parser.parse_args(sys.argv[2:])
        print(json.dumps(window_context(args.pid)))
        return

    if sys.argv[1:] == [BOOTSTRAP_MCP_CONFIG_ARG]:
        from box_agent.tools.mcp_bootstrap import (
            MANAGED_MCP_CONFIG_VERSION,
            bootstrap_managed_mcp_config,
            default_managed_mcp_config_path,
        )

        result = bootstrap_managed_mcp_config(default_managed_mcp_config_path())
        print(
            json.dumps(
                {
                    "managed_mcp_config_version": MANAGED_MCP_CONFIG_VERSION,
                    "path": str(result.path),
                    "changed": result.changed,
                    "warning": result.warning,
                },
                ensure_ascii=False,
            )
        )
        if result.warning:
            raise SystemExit(1)
        return

    if sys.argv[1:] == [WEB_EXTRACT_MCP_ARG]:
        # Reuse the frozen runtime binary for the bundled stdio MCP server.
        # This keeps desktop packaging to one PyInstaller payload while still
        # giving hosts a stable command they can advertise in mcp.json.
        from box_agent.mcp_servers.web_extract_server import main as run_web_extract_mcp

        protocol_stdout = sys.stdout
        sys.stdout = _McpStdoutProxy(protocol_stdout)
        try:
            run_web_extract_mcp()
        finally:
            # MCP owns and may close the duplicate buffer. Restore the original
            # stream before PyInstaller performs its final stdout flush.
            sys.stdout = protocol_stdout
        return

    if sys.argv[1:] == [CUA_MCP_ARG]:
        # Keep the documented standalone MCP endpoint for existing clients.
        from box_agent.mcp_servers.cua_server import main as run_cua_mcp

        protocol_stdout = sys.stdout
        sys.stdout = _McpStdoutProxy(protocol_stdout)
        try:
            run_cua_mcp()
        finally:
            sys.stdout = protocol_stdout
        return

    if sys.argv[1:]:
        raise SystemExit(f"Unsupported ACP runtime argument: {sys.argv[1]}")

    # Ensure stdout is only used for ACP protocol — redirect any stray
    # stdlib print() calls to stderr before importing anything else.
    # Use sys.stderr directly (NOT TextIOWrapper(sys.stderr.buffer))
    # because TextIOWrapper.__del__ closes the underlying buffer,
    # which would destroy sys.stderr when the wrapper is GC'd.
    sys.stdout = sys.stderr

    # Now safe to import and run
    _preload_frozen_acp_schema()
    import asyncio
    from box_agent import __version__
    from box_agent.acp import run_acp_server
    from box_agent.network_tls import windows_ca_counts, windows_trust_enabled

    counts = windows_ca_counts()
    if counts is not None:
        bundled, additional = counts
        print(
            f"[tls] Box-Agent {__version__} bundled_ca={bundled} system_ca_added={additional}",
            file=sys.stderr,
        )
    elif windows_trust_enabled():
        # Do not open a user-provided CA file or log its path during startup.
        print(f"[tls] Box-Agent {__version__} ca_source=environment", file=sys.stderr)
    asyncio.run(run_acp_server())


if __name__ == "__main__":
    main()
