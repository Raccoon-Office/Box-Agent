"""Bounded host connector discovery; catalog visibility never grants execution."""

from __future__ import annotations

import asyncio
import json
import re
import unicodedata
from collections.abc import Awaitable, Callable, Iterable
from html import escape
from typing import Any
from uuid import uuid4

from .base import Tool, ToolResult
from .connector_cli import ConnectorCliPolicy
from .skill_loader import SkillLoader, connector_skill_selector


VERSION = 1
RESULT_BUDGET = 2400
MARKET_SEARCH_TIMEOUT = 3.0
PROMPT = (
    "Use status only for connector tasks or status questions. A status of unavailable invalidates prior snapshots. "
    "Status is not selection or access. Use fresh tool results. "
    "For videos, short videos or storyboard stories, suggest SEKO Canvas "
    "unless the user chose otherwise. "
    "For SEKO, use tool_search(connector=\"seko\") first; if absent, offer another route. "
    "Load HyperFrames only on the chosen local route. "
    "Use tool_search(connector=<exact ID>) alone for unready connectors. "
    "The setup receipt pauses the task for the user's choice. "
    "Only users may connect, authorize or select; no setup via other tools."
)
RECOMMENDATION_PROMPT = (
    "Respect the user's intended data source (e.g., a built-in knowledge base, configured database, "
    "or user-provided file). Do not suggest switching to a different source just because the original "
    "is unavailable or returns no results. "
    "For missing connectors, setup, recovery or missed cards, "
    "read recommend-connectors with get_skill if available, even if the short Skill catalog omits it. "
    "Discover search_connectors and suggest_connectors with tool_search(tool_names=...). "
    "Search by service or capability. If no candidates are returned, retry once "
    "with alternate terms, preserving any requested source. Use a ready match directly. For setup, submit one card "
    "with the latest search_id and up to three exact candidate IDs for the same step. For an "
    "uninstalled cloud connector (action=connect), the client downloads it after the user's choice. "
    "Use another source only if it meets the user's requirements. "
    "Recommend connectors when requested or when the task needs an external service. "
    "Mere mentions, comparisons, or questions about capabilities or connectors do not warrant a recommendation. "
    "Respect the user's chosen tools or Skills. Prefer built-in tools when sufficient "
    "(e.g., drafting PPTs or documents). "
    "Unless the user chooses another route, search SEKO Canvas first for video or storyboard generation, "
    "even if disconnected or unauthorized. For connect or reauthorize, call suggest_connectors "
    "to show the card. A text reply alone is insufficient. "
    "Offer alternatives only if SEKO cannot fulfill the request. Load HyperFrames only on the chosen local route. "
    "After a skip or timeout, do not repeat that card in the automatic continuation. "
    "Only after an explicit skip with no selection, suggest fewer connectors in this chat, especially for the same task. "
    "A timeout leaves recommendation preferences unchanged. "
    "A new task may still need an external service. Honor requests to pause or resume suggestions. "
    "If the user later asks to see a missed card again, search afresh and submit a new card; "
    "do not reuse an old search_id or treat the earlier skip as a permanent refusal."
)
_ID = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_TRANSITIONAL = {"configuring", "authorizing", "connecting", "cancelling", "disconnecting"}
_STATES = frozenset({"disconnected", "configuring", "authorizing", "connecting", "connected",
                     "unauthorized", "error", "cancelling", "disconnecting", "disabled", "unknown"})
_ENTRY_FIELDS = frozenset({"id", "name", "description", "kind", "auth_mode", "skills", "keywords",
                           "configured", "enabled", "status", "reason_code", "execution_ready"})


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _string(value: Any, limit: int, field: str, *, empty: bool = False) -> str:
    if (not isinstance(value, str) or len(value) > limit or (not empty and not value.strip())
            or any(ord(character) < 32 for character in value)):
        raise ValueError(f"Invalid connector discovery {field}")
    return value.strip()


def parse_snapshot(value: Any) -> dict[str, Any]:
    """Validate and copy only the versioned, credential-free host contract."""
    if not isinstance(value, dict) or set(value) != {
        "schema_version", "catalog_revision", "state_revision", "available", "entries",
    }:
        raise ValueError("Invalid connector discovery snapshot")
    if type(value["schema_version"]) is not int or value["schema_version"] != VERSION:
        raise ValueError("Unsupported connector discovery version")
    revision = value["state_revision"]
    if type(revision) is not int or not 0 <= revision <= 2**53 - 1:
        raise ValueError("Invalid connector discovery state_revision")
    if type(value["available"]) is not bool:
        raise ValueError("Invalid connector discovery availability")
    entries = value["entries"]
    if not isinstance(entries, list) or len(entries) > 256:
        raise ValueError("Invalid connector discovery entries")
    parsed = []
    seen = set()
    for entry in entries:
        required = _ENTRY_FIELDS - {"keywords", "reason_code"}
        if not isinstance(entry, dict) or not required <= entry.keys() or entry.keys() - _ENTRY_FIELDS:
            raise ValueError("Invalid connector discovery entry")
        item = {key: _string(entry.get(key), limit, key, empty=key == "description") for key, limit in (
            ("id", 64), ("name", 128), ("description", 1024), ("auth_mode", 32),
        )}
        if not _ID.fullmatch(item["id"]) or item["id"] in seen:
            raise ValueError("Invalid or duplicate connector discovery id")
        seen.add(item["id"])
        if (entry["kind"] not in ("mcp", "cli") or not isinstance(entry["status"], str)
                or entry["status"] not in _STATES):
            raise ValueError("Invalid connector discovery kind or status")
        item.update(kind=entry["kind"], status=entry["status"])
        for key in ("configured", "enabled", "execution_ready"):
            if type(entry[key]) is not bool:
                raise ValueError(f"Invalid connector discovery {key}")
            item[key] = entry[key]
        for key, limit in (("skills", 128), ("keywords", 64)):
            values = entry.get(key, [])
            if not isinstance(values, list) or len(values) > 16:
                raise ValueError(f"Invalid connector discovery {key}")
            item[key] = [_string(text, limit, key) for text in values]
        if "reason_code" in entry:
            item["reason_code"] = _string(entry["reason_code"], 64, "reason_code")
        parsed.append(item)
    return {"schema_version": VERSION,
            "catalog_revision": _string(value["catalog_revision"], 128, "catalog_revision"),
            "state_revision": revision, "available": value["available"], "entries": parsed}


def resolve_discovery_mode(log, *, requested: bool, new_session: bool, tool_version: int) -> bool:
    """Resolve the pinned mode without changing the log during construction."""
    contracts = list(log.events_of_type("connectors/discovery-contract")) if log else []
    if contracts:
        if any(event["data"] != {"version": VERSION} for event in contracts):
            from box_agent.session_log import SessionLogIncompatible
            raise SessionLogIncompatible("Unsupported connector discovery contract")
        return tool_version in (2, 3)
    return new_session and requested and tool_version in (2, 3)


def bind_discovery_mode(log, *, requested: bool, new_session: bool, tool_version: int) -> bool:
    """Persist only the mode in Session Log; older readers may ignore this event."""
    enabled = resolve_discovery_mode(log, requested=requested, new_session=new_session, tool_version=tool_version)
    if enabled and log is not None and not any(log.events_of_type("connectors/discovery-contract")):
        log.append("connectors/discovery-contract", {"version": VERSION}, ignorable=True)
        log.flush()
    return enabled


def _normalize(text: str) -> str:
    return unicodedata.normalize("NFKC", text).casefold()


def _terms(text: str) -> set[str]:
    terms = set()
    for term in re.findall(r"[a-z0-9]+|[\u3040-\u9fff]+", _normalize(text)[:512]):
        if re.fullmatch(r"[\u3040-\u9fff]+", term):
            terms.update(term[index:index + 2] for index in range(len(term) - 1))
        elif term not in {"the", "a", "an", "and", "or", "to", "of", "in", "for", "with", "my"}:
            terms.add(term)
    return terms


class ConnectorDiscovery:
    """Per-session catalog and receipts, refreshed only from trusted host metadata."""

    def __init__(self, selected: Callable[[], set[str]], *, host_supported: bool = True,
                 recommendation_supported: bool = False,
                 market_search: Callable[[list[str]], Awaitable[dict[str, Any]]] | None = None):
        self._selected = selected
        self.cli_policy = ConnectorCliPolicy()
        self.host_supported = host_supported
        self.recommendation_supported = recommendation_supported
        self.market_search = market_search
        self.recommendation_search: tuple[str, dict[str, dict[str, Any]]] | None = None
        self.search_generation = 0
        self.recommendation_submitted = False
        self.available = False
        self.state_revision = 0
        self.catalog_revision = ""
        self.entries: dict[str, dict[str, Any]] = {}
        self.skipped_connector_id: str | None = None
        self.skipped_connector_ids: frozenset[str] = frozenset()
        self.ready_only = False
        self._snapshot: dict[str, Any] | None = None
        self._visible: set[str] = set()
        self._issued: set[str] = set()
        self._result_calls: dict[str, set[str]] = {}

    def update(self, value: Any, *, skipped_connector_id: str | None = None,
               skipped_connector_ids: frozenset[str] = frozenset(), ready_only: bool = False) -> None:
        self.search_generation += 1
        self.recommendation_search = None
        self.recommendation_submitted = False
        self.skipped_connector_id = skipped_connector_id
        self.skipped_connector_ids = skipped_connector_ids | (
            frozenset({skipped_connector_id}) if skipped_connector_id else frozenset()
        )
        self.ready_only = ready_only
        if value is None or not self.host_supported:
            self.available = False
            return
        try:
            snapshot = parse_snapshot(value)
            if self._snapshot is not None and (
                snapshot["state_revision"] < self.state_revision
                or (snapshot["state_revision"] == self.state_revision and snapshot != self._snapshot)
            ):
                raise ValueError("Stale or conflicting connector discovery revision")
        except ValueError:
            self.available = False
            return
        self._snapshot = snapshot
        self.available = snapshot["available"]
        self.state_revision = snapshot["state_revision"]
        self.catalog_revision = snapshot["catalog_revision"]
        self.entries = {entry["id"]: entry for entry in snapshot["entries"]}

    def catalog_entries(self, live_ids: Callable[[], frozenset[str]]) -> dict[str, dict[str, str]]:
        """Only configured or selected services may appear outside an explicit search."""
        if not self.available:
            return {}
        selected = self._selected()
        live_mcp_ids = None
        rows = {}
        for entry in self.entries.values():
            connector_id = entry["id"]
            if connector_id in self.skipped_connector_ids:
                continue
            legacy_seko = connector_id == "seko" and not self.recommendation_supported
            if not legacy_seko and not entry["configured"] and connector_id not in selected:
                continue
            if live_mcp_ids is None and entry["kind"] == "mcp" and self.permitted(connector_id):
                live_mcp_ids = live_ids()
            action = self.action(entry, live_mcp_ids or frozenset())
            state = {
                None: "connected", "connect": "disconnected", "enable": "disabled",
                "reauthorize": "unauthorized", "select": "not-selected", "retry": "error",
                "recheck": "unknown", "wait": entry["status"],
            }[action]
            rows[connector_id] = {
                "name": " ".join(entry["name"].splitlines()), "status": state,
                "description": entry["description"], "kind": entry["kind"],
            }
        return rows

    def prompt_statuses(self, live_ids: Callable[[], frozenset[str]]) -> tuple[tuple[str, str, str], ...]:
        """Render the legacy host snapshot, with a short purpose only when usable."""
        rows = []
        for connector_id, entry in self.catalog_entries(live_ids).items():
            name = escape(entry["name"], quote=False)
            state = entry["status"]
            if state == "connected":
                purpose = " ".join(entry["description"].split())[:60].rstrip()
                if purpose:
                    state += " — " + escape(purpose, quote=False)
            rows.append((connector_id, name, state))
        return tuple(rows)

    def permitted(self, connector_id: str) -> bool:
        entry = self.entries.get(connector_id)
        return bool(self.available and entry and connector_id not in self.skipped_connector_ids
                    and connector_id in self._selected()
                    and entry["configured"] and entry["enabled"] and entry["execution_ready"]
                    and entry["status"] == "connected")

    def action(self, entry: dict[str, Any], live_mcp_ids: frozenset[str], *, fresh: bool = False) -> str | None:
        if ((not self.available and not fresh) or entry["status"] == "unknown"
                or entry.get("reason_code", "").upper().startswith("UNSUPPORTED")):
            return "recheck"
        if entry["status"] in _TRANSITIONAL:
            return "wait"
        if entry["status"] == "unauthorized":
            return "reauthorize"
        if not entry["configured"]:
            return "connect"
        if not entry["enabled"] or entry["status"] == "disabled":
            return "enable"
        if entry["status"] != "connected" or not entry["execution_ready"]:
            return "retry"
        if entry["id"] not in self._selected():
            return "select"
        if fresh and entry["kind"] == "cli":
            # A market result can outlive initialization or a package change. Only
            # the host's turn snapshot can grant access to the listed methods.
            current = self.entries.get(entry["id"])
            if (not self.permitted(entry["id"]) or not current or current["kind"] != "cli"
                    or not set(entry["skills"]).issubset(current["skills"])):
                return "recheck"
        if entry["kind"] == "mcp" and entry["id"] not in live_mcp_ids:
            return "retry"
        return None

    def resolve(self, reference: str) -> dict[str, Any] | None:
        reference = _normalize(reference.strip())
        if reference in self.entries:
            return self.entries[reference]
        matches = [entry for entry in self.entries.values() if reference and reference in _normalize(entry["name"])]
        return matches[0] if len(matches) == 1 else None

    def search(
        self, queries: list[str], live_mcp_ids: frozenset[str] = frozenset(), *, limit: int = 3,
    ) -> list[dict[str, Any]]:
        terms = set().union(*(_terms(query) for query in queries[:12])) if queries else set()
        ranked = []
        for entry in self.entries.values():
            if entry["id"] in self.skipped_connector_ids or (
                self.ready_only and self.action(entry, live_mcp_ids) is not None
            ):
                continue
            fields = ((entry["id"], 8), (entry["name"], 8), (" ".join(entry["keywords"]), 5),
                      (entry["description"], 1))
            score = sum(weight * len(terms & _terms(text)) for text, weight in fields)
            if score:
                ranked.append((score, entry["id"], entry))
        return [entry for _, _, entry in sorted(ranked, key=lambda item: (-item[0], item[1]))[:limit]]

    async def recommendation_matches(
        self, queries: list[str], live_ids: frozenset[str],
    ) -> list[dict[str, Any]] | None:
        local = self.search(queries, live_ids, limit=len(self.entries)) if self.available else []
        fallback = local[:10] if self.available else None
        if self.market_search is None:
            return fallback
        request = asyncio.ensure_future(self.market_search(queries))
        try:
            done, _ = await asyncio.wait({request}, timeout=MARKET_SEARCH_TIMEOUT)
            if not done:
                return fallback
            response = request.result()
            snapshot = parse_snapshot(response["snapshot"])
            excluded = response.get("excluded_ids", [])
            if (not snapshot["available"] or len(snapshot["entries"]) > 30 or not isinstance(excluded, list)
                    or len(excluded) > 256 or any(not isinstance(i, str) or not _ID.fullmatch(i) for i in excluded)):
                return fallback
        except Exception:
            return fallback
        finally:
            if not request.done():
                # The reverse RPC may need to notify the desktop after our deadline.
                request.cancel()
                request.add_done_callback(lambda t: None if t.cancelled() else t.exception())
        # Market results can reserve names beyond the bounded turn catalog,
        # but only a new host turn can grant a connector executable.
        self.cli_policy.reserve_rules(response.get("connector_cli"))
        self.cli_policy.reserve({item["id"] for item in snapshot["entries"]} | set(excluded))
        blocked = set(self.skipped_connector_ids).union(excluded)
        if self.ready_only:
            blocked.update(e["id"] for e in snapshot["entries"] if self.action(e, live_ids, fresh=True) is not None)
        remote = {e["id"]: e for e in snapshot["entries"] if e["id"] not in blocked}
        local = [e for e in local if e["id"] not in blocked]
        if not remote:
            return local[:10]
        terms = {_normalize(q.strip()) for q in queries}
        configured = {e["id"]: remote.get(e["id"], e) for e in local if e["configured"]}
        merged = {**configured, **remote}

        def exact(e: dict[str, Any]) -> bool:
            return _normalize(e["id"]) in terms or _normalize(e["name"]) in terms

        # Reserve space for configured matches even if the market fills its result page.
        exact_ids = [i for i, e in merged.items() if exact(e)]
        reserved = list(dict.fromkeys([*exact_ids, *configured]))[:10]
        chosen = set((reserved + [i for i in remote if i not in reserved])[:10])
        order = dict.fromkeys([*exact_ids, *remote, *configured])
        return [merged[i] for i in order if i in chosen]

    def _description(self, entry: dict[str, Any]) -> dict[str, Any]:
        description = {"id": entry["id"], "name": entry["name"], "kind": entry["kind"],
                       "purpose": entry["description"][:160]}
        # Bound actual JSON, including escaping, while retaining the exact ID/name.
        while len(json.dumps(description, ensure_ascii=False)) > 600:
            description["purpose"] = description["purpose"][:-1]
        return description

    def augment(self, payload: dict, *, queries: list[str], connector: str | None,
                exact_request: bool, live_mcp_ids: frozenset[str]) -> dict[str, Any] | None:
        if not self.host_supported:
            return None
        resolved = self.resolve(connector) if connector else None
        skipped = resolved is not None and resolved["id"] in self.skipped_connector_ids
        if skipped or (
            self.ready_only and connector
            and (resolved is None or self.action(resolved, live_mcp_ids) is not None)
        ):
            if not payload.get("activated"):
                payload["notice"] = (
                    "Continue the original task with currently available tools or answer directly. "
                    "Do not request connector setup in this continuation. Explain any remaining limitation."
                    if self.ready_only else
                    "This connector was skipped for this continuation. Continue the original task; "
                    "other connectors can still be requested when needed."
                )
            return None
        entries = ([resolved] if resolved else []) if connector else self.search(queries, live_mcp_ids)
        activated_ids = {item.get("connector_id") for item in payload.get("activated", [])}
        candidates = []
        ready_skills = {}
        receipt = None
        for entry in entries:
            action = self.action(entry, live_mcp_ids)
            if action is None and entry["id"] in activated_ids:
                continue
            description = self._description(entry)
            signature = _json(description)
            candidate = ({"id": entry["id"]} if signature in self._visible else description)
            candidate.update(status="ready" if action is None else entry["status"] if self.available else "unknown",
                             action=action, state_revision=self.state_revision)
            if action is None and entry["kind"] == "cli":
                ready_skills[entry["id"]] = entry["skills"]
            candidates.append(candidate)
            if "purpose" in candidate:
                self._issued.add(signature)
            if exact_request and action is not None:
                receipt = {"type": "connector_action_required", "version": VERSION,
                           "connector_id": entry["id"], "action": action,
                           "state_revision": self.state_revision, "wait_for_user": True}
        if candidates:
            payload["connector_candidates"] = candidates
            payload["success"] = True
            if receipt:
                payload["notice"] = "The task is waiting for the user's connector choice."
            elif not payload.get("activated") and not self.ready_only:
                payload["notice"] = "Connector candidates are not callable tools. Request setup with only connector=<exact id>."
            # Reserve all candidate summaries before adding optional CLI method names.
            for candidate in candidates:
                if ready_skills.get(candidate["id"]):
                    candidate.update(skills=[], skills_omitted_count=len(ready_skills[candidate["id"]]))
            for candidate in candidates:
                skills = ready_skills.get(candidate["id"], [])
                if not skills:
                    continue
                for skill in skills:
                    candidate["skills"].append(skill)
                    candidate["skills_omitted_count"] -= 1
                    extra = {"connector_candidates": candidates, "notice": payload.get("notice", "")}
                    if len(json.dumps(extra, ensure_ascii=False)) > RESULT_BUDGET:
                        candidate["skills"].pop()
                        candidate["skills_omitted_count"] += 1
                        break
                if not candidate["skills_omitted_count"]:
                    del candidate["skills_omitted_count"]
        return receipt

    def record_result(self, call_id: str, content: str) -> None:
        descriptions = self._descriptions(content) & self._issued
        if descriptions:
            self._result_calls[call_id] = descriptions

    @staticmethod
    def _descriptions(content: str) -> set[str]:
        try:
            rows = json.loads(content).get("connector_candidates", [])
            return {_json({key: row[key] for key in ("id", "name", "kind", "purpose")})
                    for row in rows if isinstance(row, dict) and all(key in row for key in ("id", "name", "kind", "purpose"))}
        except (TypeError, ValueError, AttributeError):
            return set()

    def acknowledge(self, messages: Iterable[Any]) -> None:
        visible = set()
        for message in messages:
            if message.role == "tool" and message.name == "tool_search" and isinstance(message.content, str):
                visible.update(self._descriptions(message.content)
                               & self._result_calls.get(message.tool_call_id, set()))
        self._visible = visible


class SearchConnectorsTool(Tool):
    name = "search_connectors"
    description = (
        "Search the desktop connector directory by capability or exact platform name. "
        "Use this read-only directory first for a requested service or external system's data "
        "or actions when no matching connector is ready. Preserve the requested source. "
        "Also use to connect, enable, reauthorize, "
        "retry, or select a known connector. Includes previously configured or authorized "
        "connectors; current status and action determine what is needed. Returns up to ten "
        "candidate IDs and actions. This read-only search does not show a card or change connections. "
        "If action is null, use the ready capability directly. Otherwise pass the latest search_id "
        "and exact IDs to suggest_connectors."
    )
    parameters = {
        "type": "object",
        "properties": {
            "queries": {"type": "array", "minItems": 1, "maxItems": 3,
                        "items": {"type": "string", "minLength": 1, "maxLength": 128}},
        },
        "required": ["queries"],
        "additionalProperties": False,
    }

    def __init__(self, discovery: ConnectorDiscovery, live_ids: Callable[[], frozenset[str]],
                 skill_loader: SkillLoader | None = None):
        self.discovery = discovery
        self.live_ids = live_ids
        self.skill_loader = skill_loader

    def _cli_skills(self, entry: dict[str, Any]) -> list[str]:
        owner = entry["id"]
        names = entry["skills"][:3]
        if self.skill_loader is None:
            return [connector_skill_selector(owner, name) for name in names]
        # Look up the actual selector, including a suffix if a personal Skill
        # already occupies the qualified name. Never fall back to a bare name.
        selectors = {
            skill.declared_skill.name: skill.name
            for skill in self.skill_loader.loaded_skills.values()
            if skill.source == "connector" and skill.owner_id == owner and skill.declared_skill is not None
        }
        return [selectors[name] for name in names if name in selectors]

    async def execute(self, queries: list[str]) -> ToolResult:
        discovery = self.discovery
        discovery.search_generation += 1
        generation = discovery.search_generation
        discovery.recommendation_search = None
        if not discovery.available and discovery.market_search is None:
            return ToolResult(success=False, error="The desktop connector directory is unavailable.")
        if not isinstance(queries, list) or not 1 <= len(queries) <= 3 or any(
            not isinstance(q, str) or not q.strip() or len(q) > 128 for q in queries
        ):
            return ToolResult(success=False, error="Supply one to three short connector queries.")
        live_ids = self.live_ids()
        matches = await discovery.recommendation_matches(queries, live_ids)
        if generation != discovery.search_generation:
            return ToolResult(success=False, error="A newer connector search or turn superseded this request.")
        if matches is None:
            return ToolResult(success=False, error="The desktop connector directory is unavailable.")
        candidates = []
        for entry in matches:
            action = discovery.action(entry, live_ids, fresh=True)
            candidate = {
                **discovery._description(entry),
                "status": "ready" if action is None else entry["status"],
                "action": action,
            }
            if action is None and entry["kind"] == "cli" and entry["skills"]:
                candidate["skills"] = self._cli_skills(entry)
            candidates.append(candidate)
        search_id = uuid4().hex
        discovery.recommendation_search = (search_id, {entry["id"]: entry for entry in matches})
        return ToolResult(success=True, content=_json({
            "search_id": search_id,
            "connector_candidates": candidates,
        }))


class SuggestConnectorsTool(Tool):
    name = "suggest_connectors"
    description = (
        "Show one desktop card to connect, enable, reauthorize, retry, or select connectors, "
        "including previously authorized ones. "
        "Use for one named connector or up to three alternatives for the same task step. "
        "Pass the latest search_connectors search_id and exact candidate IDs in connector_ids; "
        "combine all candidates in one call. The user can connect or select one or more of them. "
        "The desktop handles the required action based on current state after user interaction. "
        "Follow the returned action; do not infer reauthorization from permission denial, network "
        "errors, or missing tools alone. This tool does not connect or authorize anything itself. "
        "Submit at most one successful card per turn; do not call in parallel or batch with actions "
        "that depend on the user's choice. Success submits structured card data and ends this turn; "
        "it does not confirm connection or authorization. The desktop handles the card and countdown; "
        "do not wait or poll. In the automatic continuation after a skip, timeout, or cancellation, "
        "do not repeat candidates in text or submit the same card again. If the user later asks to "
        "show a missed card again, run search_connectors afresh and use its new search_id and IDs; "
        "use already-ready capabilities directly."
    )
    parameters = {
        "type": "object",
        "properties": {
            "search_id": {"type": "string"},
            "connector_ids": {"type": "array", "minItems": 1, "maxItems": 3,
                              "uniqueItems": True, "items": {"type": "string"}},
        },
        "required": ["search_id", "connector_ids"],
        "additionalProperties": False,
    }
    may_require_user_input = True

    def __init__(self, discovery: ConnectorDiscovery, live_ids: Callable[[], frozenset[str]]):
        self.discovery = discovery
        self.live_ids = live_ids

    def ends_turn_after_success(self, result: ToolResult) -> bool:
        receipt = result.raw_output
        return isinstance(receipt, dict) and receipt.get("wait_for_user") is True

    async def execute(self, search_id: str, connector_ids: list[str]) -> ToolResult:
        discovery = self.discovery
        search = discovery.recommendation_search
        if (not discovery.available and search is None) or discovery.recommendation_submitted:
            return ToolResult(success=False, error="A new connector card is unavailable in this turn.")
        if (
            search is None or search_id != search[0]
            or not isinstance(connector_ids, list) or not 1 <= len(connector_ids) <= 3
            or any(not isinstance(cid, str) or cid not in search[1] for cid in connector_ids)
            or len(set(connector_ids)) != len(connector_ids)
        ):
            return ToolResult(success=False, error="Use exact IDs from the latest connector search in this turn.")
        live_ids = self.live_ids()
        choices = []
        for cid in connector_ids:
            action = discovery.action(search[1][cid], live_ids, fresh=True)
            if action is None:
                return ToolResult(success=False, error=f"{cid} is ready. Use tool_search for its business tools.")
            choices.append({"connector_id": cid, "action": action})
        discovery.recommendation_submitted = True
        receipt = {
            "type": "connector_action_required",
            "version": VERSION,
            **choices[0],
            "state_revision": discovery.state_revision,
            "wait_for_user": True,
        }
        if len(choices) > 1:
            receipt["candidates"] = choices
        return ToolResult(success=True, content="Waiting for the user's connector choice.", raw_output=receipt)
