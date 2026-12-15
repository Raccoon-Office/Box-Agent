"""User-browser target for one session, independent of the model context."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, NamedTuple


PAGE_TOOLS = frozenset({
    "user_browser_read_current_page", "user_browser_snapshot",
    "user_browser_read_page", "user_browser_read_article",
    "user_browser_open_tab_and_read", "user_browser_extract_structured_data",
    "user_browser_click", "user_browser_fill", "user_browser_submit",
})
CURRENT_READ_ACTIONS = frozenset({"read_page", "read_article", "read_current_page"})
PAGE_ACTIONS = CURRENT_READ_ACTIONS | {"open_url", "extract_structured_data"}
_TARGET_TOOLS = PAGE_TOOLS | {"browser_repl_js", "user_browser_session_call", "user_browser_read_section"}


class _BrowserCall(NamedTuple):
    name: str
    action: str | None
    dispatched: bool | None  # Message-only histories have no dispatch records.


@dataclass(slots=True)
class UserBrowserTarget:
    """None means unused, an empty string means a page with unknown identity."""

    tab: str | None = None
    needs_history: bool = False
    _calls: dict[str, _BrowserCall] = field(default_factory=dict, repr=False)

    def record_call(
        self, call_id: str | None, name: str | None, arguments: Any, *, dispatched: bool | None = None,
    ) -> None:
        if not isinstance(call_id, str) or not isinstance(name, str) or name not in _TARGET_TOOLS:
            return
        args = arguments if isinstance(arguments, dict) else {}
        if name == "browser_repl_js" and args.get("mode") != "user":
            return
        action = args.get("action") if name == "user_browser_session_call" else None
        self._calls[call_id] = _BrowserCall(name, action if isinstance(action, str) else None, dispatched)

    def clear_pending_calls(self) -> None:
        self._calls.clear()

    def record_result(
        self, name: str | None, call_id: str | None, binding: str | None,
        content: Any, data: dict[str, Any] | None = None,
    ) -> None:
        # SDK replies may omit the name, and interrupted replies can retain the wrapper name.
        pending = self._calls.pop(call_id, None) if isinstance(call_id, str) else None
        if pending and (not name or name == "call_tool"):
            name = pending.name
        if not name:
            if not isinstance(binding, str):
                return
        elif not isinstance(name, str) or name not in _TARGET_TOOLS:
            return
        data = data or {}
        error = data.get("error")
        error_code = error.get("code") if isinstance(error, dict) else None
        # Cancelling a serial batch also creates placeholders for calls still in the queue.
        if error_code == "TOOL_NOT_STARTED" or (
            error_code == "TOOL_OUTCOME_UNKNOWN" and pending and pending.dispatched is False
        ):
            return
        result = data.get("result")
        result = result if isinstance(result, dict) else {}
        raw = result.get("rawOutput")
        raw = raw if isinstance(raw, dict) else {}
        if name == "browser_repl_js":
            # A cancelled cell can still have completed a page operation.
            if binding is not None:
                self.tab = binding
            elif pending and error_code == "TOOL_OUTCOME_UNKNOWN":
                # The user-mode cell was dispatched, but crashed before recording any receipt.
                self.tab = ""
            else:
                operations = raw.get("operations")
                if isinstance(operations, list) and any(
                    isinstance(op, dict) and op.get("success") is True
                    and isinstance(op.get("tool"), str) and op["tool"] in PAGE_TOOLS
                    for op in operations
                ):
                    self.tab = ""
            return

        nested = name == "user_browser_session_call"
        action = pending.action if pending and pending.name == name else None
        # Display text may be rewritten by hooks. Only old receipts need the prefix heuristic.
        success = result.get("success")
        if success is False:
            return
        if (success is not True and binding is None and isinstance(content, str)
                and content.lstrip().startswith("Error:")):
            return
        # Old results can lack call records or an explicit unknown-tab marker.
        if binding is None or (nested and action is None):
            payload = raw.get("mcp_structured_content")
            if not isinstance(payload, dict):
                try:
                    payload = json.loads(content)
                except (TypeError, ValueError, RecursionError):
                    payload = None
            if isinstance(payload, dict):
                if payload.get("ok") is False:
                    return
                if nested and action is None:
                    action = payload.get("action")
        if name == "user_browser_read_section" or action == "read_section":
            if self.tab is None and binding:
                self.tab = binding
        elif not nested or (isinstance(action, str) and action in PAGE_ACTIONS):
            self.tab = binding or ""
        else:
            # An unclassified legacy call cannot select a new tab or authorize a first read.
            self.tab = ""
