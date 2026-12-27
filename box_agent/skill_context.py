"""Bounded ordinary-context Skill references, never system instructions."""

from __future__ import annotations

import inspect
import json
import os
from collections.abc import Iterable
from typing import Any, Callable
from dataclasses import dataclass
from hashlib import sha256

from .kernel.context_engine import (
    SKILL_REFERENCE_BUDGET_CHARS,
    _RUNTIME_STATE_MARKER,
    _message_chars,
    _summary_message_text,
)
from .llm.token_estimator import estimate_text_tokens
from .schema import Message
from .skill_dependencies import SkillDependencyError
from .skill_paths import BUILTIN_SKILLS_ENV
from .tools.base import ToolResult

REFERENCE_START = "[Skill reference]\n"
REFERENCE_END = "\n[/Skill reference]"
_DEFAULT_STORE = object()
_INVOKED_SKILLS = "invoked_skills"
_INVOKED_SKILLS_HEADER = (
    "[Invoked Skills]\n"
    "The following skills were invoked EARLIER in this session (before the conversation was compacted). "
    "IMPORTANT: Do NOT re-execute these skills or perform their one-time setup actions again. "
    "Use them as reference for continuing the current work."
)
_COMPACTED_SKILLS_TOKEN_LIMIT = 25_000


def effective_system_prompt(prompt: str, suffix: str | tuple[str, ...]) -> str:
    """Remove only the exact framework suffix verified during restoration."""
    suffixes = (suffix,) if isinstance(suffix, str) else suffix
    for verified in sorted(suffixes, key=len, reverse=True):
        if verified and prompt.endswith(verified):
            return prompt[:-len(verified)].rstrip()
    return prompt


def project_legacy_system(
    messages: list[Message], suffix: str | tuple[str, ...],
    projector: Callable[[str, str | tuple[str, ...]], str] = effective_system_prompt,
) -> list[Message]:
    """Use the same effective system text without mutating session history."""
    projected = list(messages)
    if projected and projected[0].role == "system" and isinstance(projected[0].content, str):
        effective = projector(projected[0].content, suffix)
        if effective != projected[0].content:
            projected[0] = projected[0].model_copy(update={"content": effective})
    return projected


def verified_system_suffixes(runtime: Any) -> tuple[str, ...]:
    return getattr(runtime, "legacy_system_suffixes", (runtime.legacy_system_suffix,))


def reference_cost(text: str, *, count_text_tokens: Callable[[str], int] | None = None) -> int:
    """Character-equivalent cost using the same UTF-8 guard as context estimates."""
    legacy_cost = max(len(text), (len(text.encode("utf-8")) * 4 + 2) // 3)
    return max(legacy_cost, 4 * count_text_tokens(text)) if count_text_tokens else legacy_cost


def render_reference(metadata: dict[str, Any], body: str) -> str:
    # Billing provenance and generic rules belong in raw metadata/the common
    # instructions, not repeated in every model-facing page header.
    visible = {key: value for key, value in metadata.items()
               if key not in {"instruction_digest", "reason", "guidance"}}
    return (REFERENCE_START + json.dumps(visible, ensure_ascii=False, sort_keys=True)
            + "\n\n" + body + REFERENCE_END)


def read_reference(content: str) -> tuple[dict[str, Any], str] | None:
    """Parse a complete framework reference, not an arbitrary mention/receipt."""
    if not content.startswith(REFERENCE_START) or not content.endswith(REFERENCE_END):
        return None
    try:
        header, body = content[len(REFERENCE_START):-len(REFERENCE_END)].split("\n\n", 1)
        metadata = json.loads(header)
        if not isinstance(metadata, dict) or not isinstance(metadata.get("revision"), str):
            return None
        return metadata, body
    except (ValueError, TypeError):
        return None


def materialized_skill_key(message: Message) -> int | str | None:
    """Identify a pending input across projection copies and live log replay."""
    return message._surface_seq if message._surface_seq is not None else message._materialized_skill_id


def _is_invoked_skills(message: Message) -> bool:
    return (message.role == "user" and message.source == "runtime" and message.name == _INVOKED_SKILLS
            and isinstance(message.content, str) and message.content.startswith(_INVOKED_SKILLS_HEADER))


def _invoked_skill_entries(message: Message) -> tuple[dict[str, Any], ...]:
    return (message.skill_compaction_ranges or ()) if _is_invoked_skills(message) else ()


def compacted_skill_locators(
    messages: Iterable[Message], *, pending_inputs: Iterable[Any] = (),
) -> dict[str, dict[str, Any]]:
    locators = {entry["name"]: entry for message in messages for entry in _invoked_skill_entries(message)
                if not entry.get("has_body", entry.get("spans")) and isinstance(entry.get("name"), str)}
    # A newly registered caller body is explicit input. Only its old locator
    # is superseded; changed files and restored or partial reads stay guarded.
    for record in pending_inputs:
        entry = locators.get(record.name)
        if (entry and record.source == "caller" and getattr(record, "reason", None) == "explicit"
                and not record.delivered_complete and not record.delivered_ranges
                and entry.get("revision") != record.revision):
            del locators[record.name]
    return locators


def has_compacted_skill_reference(messages: Iterable[Message], snapshot: Any) -> bool:
    """An attachment already accounts for this exact version, including locator-only entries."""
    return any(
        entry.get("name") == snapshot.name and entry.get("revision") == snapshot.revision
        and entry.get("source") == snapshot.source and entry.get("path") == snapshot.path
        for message in messages for entry in _invoked_skill_entries(message)
    )


def _skill_in_effective_system(messages: list[Message], snapshot: Any, suffixes: tuple[str, ...]) -> bool:
    if not messages or messages[0].role != "system" or not isinstance(messages[0].content, str):
        return False
    body = snapshot.prompt.strip()
    return bool(body) and any(
        suffix and messages[0].content.endswith(suffix) and f"\n\n{body}\n\n" in suffix + "\n\n"
        for suffix in suffixes
    )


def _compacted_visible_ranges(
    message: Message, *, name: str, revision: str, lines: list[str], source: str | None, path: str | None,
) -> set[int]:
    covered: set[int] = set()
    for entry in _invoked_skill_entries(message):
        if (entry.get("name") != name or entry.get("revision") != revision
                or (source is not None and entry.get("source") != source)
                or (path is not None and entry.get("path") != path)):
            continue
        spans = entry.get("spans")
        if not isinstance(spans, (list, tuple)):
            continue
        for span in spans:
            if (not isinstance(span, (list, tuple)) or len(span) != 4
                    or not all(type(value) is int for value in span)):
                continue
            start, end, text_start, text_end = span
            if (0 <= start < end <= len(lines) and 0 <= text_start < text_end <= len(message.content)
                    and message.content[text_start:text_end] == "".join(lines[start:end])):
                covered.update(range(start, end))
    return covered


def visible_ranges(messages: Iterable[Message], *, name: str, revision: str,
                   lines: list[str], source: str | None = None, path: str | None = None) -> set[int]:
    """Only verified tool text or durable runtime Skill text counts as visible."""
    covered: set[int] = set()
    for message in messages:
        if _is_invoked_skills(message):
            covered.update(_compacted_visible_ranges(message, name=name, revision=revision,
                                                     lines=lines, source=source, path=path))
            continue
        tool_text = (message.role == "tool" and message.name in {"get_skill", "skill_view"}
                     and bool(message.tool_call_id))
        runtime_text = message.role == "user" and message.source == "runtime"
        if not (tool_text or runtime_text) or not isinstance(message.content, str):
            continue
        parsed = read_reference(message.content)
        if parsed is None:
            continue
        meta, body = parsed
        if runtime_text and meta.get("kind") != "runtime_skill_instructions":
            continue
        if meta.get("name") != name or meta.get("revision") != revision:
            continue
        if ((source is not None and meta.get("source") != source)
                or (path is not None and meta.get("path") != path)):
            continue
        start, end = meta.get("offset"), meta.get("end_offset")
        if (isinstance(start, int) and not isinstance(start, bool)
                and isinstance(end, int) and not isinstance(end, bool)
                and 0 <= start < end <= len(lines)
                and body == "".join(lines[start:end])):
            covered.update(range(start, end))
    return covered


def _contiguous_lines(covered: set[int]) -> Iterable[tuple[int, int]]:
    """Turn verified line indices into inclusive-start, exclusive-end ranges."""
    start = end = None
    for index in sorted(covered):
        if end != index:
            if start is not None:
                yield start, end
            start = index
        end = index + 1
    if start is not None:
        yield start, end


def _compacted_skill_body(record: Any, header: str) -> tuple[str, list[tuple[int, int, int, int]]]:
    """Render only delivered source ranges and track exact complete lines in the excerpt."""
    lines = record.prompt.splitlines(keepends=True)
    if record.delivered_complete and lines:
        return header + record.prompt, [(0, len(lines), len(header), len(header) + len(record.prompt))]
    covered = {line for start, end in record.delivered_ranges for line in range(start, min(end, len(lines)))}
    segments = []
    spans = []
    length = len(header)
    for start, end in _contiguous_lines(covered):
        if segments:
            separator = "\n[Earlier undelivered lines omitted.]\n"
            segments.append(separator)
            length += len(separator)
        text = "".join(lines[start:end])
        segments.append(text)
        spans.append((start, end, length, length + len(text)))
        length += len(text)
    body = "".join(segments)
    if not body:
        return "", []
    body += "\n[Incomplete Skill: only previously delivered lines are shown. Use get_skill for missing pages.]"
    return header + body, spans


def append_reference(message: Message, text: str) -> Message:
    """Project onto a request copy; keep host input and durable history intact."""
    blocks = ([{"type": "text", "text": message.content}]
              if isinstance(message.content, str) else list(message.content))
    blocks.append({"type": "text", "text": text})
    return message.model_copy(update={"content": blocks})


def projection_cost(
    message: Message, text: str, *, count_text_tokens: Callable[[str], int] | None = None,
) -> int:
    """Charge the actual appended block, including quoting existing string input."""
    projected = append_reference(message, text)
    chars = _message_chars(projected) - _message_chars(message)
    before, after = _summary_message_text(message), _summary_message_text(projected)
    utf8_bytes = len(after.encode("utf-8")) - len(before.encode("utf-8"))
    token_cost = 4 * (count_text_tokens(after) - count_text_tokens(before)) if count_text_tokens else 0
    return max(0, chars, (utf8_bytes * 4 + 2) // 3, token_cost)


@dataclass(frozen=True, slots=True)
class ReferenceProjection:
    messages: list[Message]
    references: tuple[dict[str, Any], ...] = ()
    diagnostics: tuple[str, ...] = ()
    input_tokens: int = 0
    blocked_reason: str | None = None
    on_committed: Callable[[], None] | None = None
    budget_blocked: bool = False
    on_response: Callable[[], None] | None = None
    reader_required: bool = False
    required_reference_tokens: int = 0
    materialized_messages: tuple[Message, ...] = ()


class SkillReferenceContext:
    """Context-owned reading, live coverage and request-only Skill material.

    The borrowed runtime owns source validity and persistent read facts.
    A new context never inherits another request's visibility or budget.
    """

    def __init__(self, runtime: Any, *, session_store: Any = _DEFAULT_STORE):
        self.runtime = runtime
        self.session_store = (getattr(runtime, "session_log", None)
                              if session_store is _DEFAULT_STORE else session_store)
        self._messages: list[Message] = []
        self._remaining = SKILL_REFERENCE_BUDGET_CHARS
        self._host_visible: dict[str, str] = {}
        self.reference_overhead_chars = 0
        self._count_text_tokens: Callable[[str], int] | None = None
        self._legacy_options: dict[str, Any] | None = None

    def _call_projection(self, method: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        """Carry policy through legacy overrides that forward only the old arguments."""
        if type(self) is SkillReferenceContext:
            return method(*args, **kwargs)
        parameters = inspect.signature(method).parameters
        if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in parameters.values()):
            return method(*args, **kwargs)
        previous = self._legacy_options
        self._legacy_options = {k: kwargs.pop(k) for k in kwargs.keys() - parameters.keys()}
        try:
            return method(*args, **kwargs)
        finally:
            self._legacy_options = previous

    def _store_reference(self, text: str) -> dict[str, Any]:
        if self.session_store is None:
            return {}
        store = getattr(self.session_store, "store_skill_reference", None)
        if callable(store):
            return store(text)
        # SessionStorePort does not require native sidecar support. The caller
        # commits this bounded snapshot through its existing request/context.
        return {"inlineContent": text, "sha256": sha256(text.encode()).hexdigest()}

    def source_names(self, messages: list[Message]) -> tuple[str, ...]:
        """Collect source work before observing history or changing session facts."""
        names = [record.name for record in self.runtime.read_facts]
        names.extend(self.runtime.selected_names)
        names.extend(self.runtime.restoring_names)
        names.extend(row["name"] for row in getattr(self.runtime, "_deferred_restore_records", ())
                     if isinstance(row.get("name"), str))
        for message in messages:
            names.extend(entry["name"] for entry in _invoked_skill_entries(message)
                         if isinstance(entry.get("name"), str))
            parsed = self._compaction_reference(message)
            if parsed is not None:
                names.append(parsed[0]["name"].strip())
        return tuple(dict.fromkeys(names))

    def observe_history(self, messages: list[Message], *, include_materialized: bool = True) -> None:
        """Recover read facts from source-verified text already in history."""
        if self._legacy_options:
            include_materialized = self._legacy_options.get("include_materialized", include_materialized)
        reconcile = getattr(self.runtime, "reconcile_restored_history", None)
        if callable(reconcile):
            reconcile(messages)
        pending = getattr(self.runtime, "_pending_materialized_messages", {})
        for message in messages:
            if pending and materialized_skill_key(message) in pending:
                continue
            if _is_invoked_skills(message):
                # The attachment itself is ordered most recent first.
                entries = reversed(_invoked_skill_entries(message))
            else:
                if not include_materialized and message.role == "user":
                    continue
                parsed = self._compaction_reference(message)
                entries = (parsed[0],) if parsed is not None else ()
            for metadata in entries:
                name = metadata.get("name")
                if not isinstance(name, str):
                    continue
                try:
                    snapshot = self.runtime.resolve_reference(name)
                except SkillDependencyError:
                    continue
                covered = visible_ranges([message], name=name, revision=snapshot.revision,
                                         lines=snapshot.prompt.splitlines(keepends=True),
                                         source=snapshot.source, path=snapshot.path)
                for start, end in _contiguous_lines(covered):
                    self.runtime.record_observation(snapshot, {**metadata, "offset": start, "end_offset": end})

    def bind_history(self, messages: list[Message]) -> None:
        """Refresh committed text without resetting this request's budget/projection."""
        self._messages = messages
        # Binding precedes request policy. A logged host input may never have
        # reached the provider, so observe it only after the access check.
        self._call_projection(self.observe_history, messages, include_materialized=False)

    @staticmethod
    def _skill_locator(name: str, path: str, *, stale: bool) -> str:
        status = "The revision previously read is no longer current. " if stale else ""
        return f"### Skill: {name}\nPath: {path or '(caller reference)'}\n\n{status}Use get_skill to read it when needed."

    def _tier1_names(self) -> set[str] | frozenset[str]:
        active = getattr(self.runtime, "tier1_names", None)
        if active is not None:
            return active
        return set(self.runtime.selected_names).union(
            self.runtime.restoring_names, getattr(self.runtime, "turn_deliveries", ()),
        )

    def summary_skill_names(self, messages: list[Message]) -> tuple[str, ...]:
        """Only visible Tier 2 methods can be nominated for continuation."""
        return self._tier2_names(messages, self._tier1_names())

    def _tier2_names(self, messages: list[Message], active: set[str] | frozenset[str]) -> tuple[str, ...]:
        if self.runtime.selected_names:
            return ()
        loaded = {record.name: record for record in self.runtime.read_facts
                  if record.name not in active and (record.delivered_complete or record.delivered_ranges)}
        if not loaded:
            return ()
        names = {}
        for message in messages:
            parsed = self._compaction_reference(message)
            entries = (parsed[0],) if parsed and parsed[1] else _invoked_skill_entries(message)
            for entry in entries:
                if not parsed and not entry.get("has_body", entry.get("spans")):
                    continue
                name = entry.get("name")
                record = loaded.get(name) if isinstance(name, str) else None
                if record and all(getattr(record, key) == entry.get(key) for key in ("revision", "source", "path")):
                    names[name] = None
        return tuple(names)

    def compact_history(
        self, original: list[Message], compacted: list[Message], *,
        budget_tokens: int | Callable[[list[Message]], int] = _COMPACTED_SKILLS_TOKEN_LIMIT,
        count_text_tokens: Callable[[str], int] = estimate_text_tokens,
        max_skill_bodies: int | None = None,
        target: int | None = None,
        active_skills: frozenset[str] | None = None,
        can_replay: Callable[[Any], bool] | None = None,
        fallback: bool = False,
    ) -> list[Message]:
        """Restore only verified pages, newest invocation first, in one runtime message."""
        if self._legacy_options:
            target = self._legacy_options.get("target", target)
            active_skills = self._legacy_options.get("active_skills", active_skills)
            can_replay = self._legacy_options.get("can_replay", can_replay)
            fallback = self._legacy_options.get("fallback", fallback)
        original = self.project_unconfirmed_inputs(original, can_replay)
        compacted = self.project_unconfirmed_inputs(compacted, can_replay)
        self.observe_history(original)
        pending = getattr(self.runtime, "_pending_materialized_messages", {})
        candidates = {}
        for message in compacted + original:
            if pending and materialized_skill_key(message) in pending:
                continue
            parsed = self._compaction_reference(message)
            entries = (parsed[0],) if parsed is not None else _invoked_skill_entries(message)
            for entry in entries:
                if isinstance(entry.get("name"), str):
                    candidates[entry["name"]] = entry

        suffixes = verified_system_suffixes(self.runtime)
        restore_diagnostics = self.runtime.restore_diagnostics
        sections = []
        replayable = {}
        active = self._tier1_names()
        continuing = set(self._tier2_names(original, active))
        if active_skills is not None:
            continuing.intersection_update(active_skills)
        for record in sorted(self.runtime.read_facts, key=lambda item: item.order, reverse=True):
            historical = candidates.pop(record.name, None)
            identity = {key: getattr(record, key) for key in ("name", "revision", "source", "path")}
            delivered = record.delivered_ranges or record.delivered_complete
            restored_stale = record.name in restore_diagnostics and not delivered
            if not (delivered or historical is not None or restored_stale):
                continue
            try:
                current = self.runtime.resolve_reference(record.name)
            except SkillDependencyError:
                current = None
            if current is not None and _skill_in_effective_system(compacted, current, suffixes):
                continue
            verified = current is not None and all(getattr(current, key) == value for key, value in identity.items())
            # A restored record whose original source changed carries the new
            # revision but no delivered pages. Keep the old locator until read.
            prior_version = historical is not None and any(historical.get(key) != value for key, value in identity.items())
            stale = not verified or restored_stale or (prior_version and not delivered)
            if stale and not delivered:
                if historical is not None:
                    identity = {key: historical.get(key, "") for key in identity}
                else:
                    # The restored fact refers to an unread replacement. Its
                    # historical revision must never stand for this source.
                    identity["revision"] = ""
            locator = self._skill_locator(record.name, identity["path"], stale=stale)
            tier = 1 if record.name in active else 2 if record.name in continuing else 3
            if stale or not delivered or (can_replay is not None and not can_replay(record)):
                tier = 3
            elif fallback:
                replayable[record.name] = record
            sections.append((tier, identity, locator, record))

        for name, entry in reversed(candidates.items()):
            identity = {key: entry.get(key, "") for key in ("name", "revision", "source", "path")}
            sections.append((3, identity, self._skill_locator(name, identity["path"], stale=True), None))

        rebuilt = []
        # The local fallback already paid for these pages. The attachment
        # quota limits newly restored material, not the validated suffix.
        suffix_pages = {}
        for index, message in enumerate(compacted):
            assert not _is_invoked_skills(message), "compaction cut must follow the previous Invoked Skills"
            if pending and materialized_skill_key(message) in pending:
                rebuilt.append(message)
                continue
            rebuilt.append(self.compact_reference_message(message))
            if not replayable or (parsed := self._compaction_reference(message)) is None:
                continue
            record = replayable.get(parsed[0]["name"])
            if record is None:
                continue
            covered = visible_ranges([message], name=record.name, revision=record.revision,
                                     lines=record.prompt.splitlines(keepends=True),
                                     source=record.source, path=record.path)
            if covered:
                suffix_pages.setdefault(record.name, []).append((index, covered))

        chunks = [_INVOKED_SKILLS_HEADER]
        entries = []
        length = len(chunks[0])
        # Reserve room for locator-only sections before adding bodies. Locator
        # instructions still remain available if the input budget is exhausted.
        used_tokens = count_text_tokens(chunks[0])
        locator_sections = []
        attachment_limit = _COMPACTED_SKILLS_TOKEN_LIMIT
        if target is not None:
            attachment_limit = min(attachment_limit, int(target * 0.30))
        for tier, identity, locator, record in sorted(sections, key=lambda row: row[0]):
            # Separate rounded section counts can each undercount by a token.
            # An uncovered suffix page will stay in place and needs no locator.
            locator_cost = 0 if identity["name"] in suffix_pages else count_text_tokens("\n\n" + locator) + 1
            if used_tokens + locator_cost > attachment_limit:
                continue
            used_tokens += locator_cost
            locator_sections.append((tier, identity, locator, record, locator_cost))
        available = budget_tokens(rebuilt) if callable(budget_tokens) else budget_tokens
        body_limit = min(available, attachment_limit)
        body_count = 0
        for tier, identity, locator, record, locator_cost in locator_sections:
            section, spans = "", []
            if (tier < 3 and used_tokens - locator_cost < body_limit
                    and (max_skill_bodies is None or body_count < max_skill_bodies)):
                header = f"### Skill: {record.name}\nPath: {record.path or '(caller reference)'}\n\n"
                section, spans = _compacted_skill_body(record, header)
            section_cost = count_text_tokens("\n\n" + section) + 1 if section else 0
            has_body = bool(section and used_tokens - locator_cost + section_cost <= body_limit)
            if has_body:
                used_tokens += section_cost - locator_cost
                body_count += 1
                if identity["name"] in suffix_pages:
                    covered = {line for start, end, *_ in spans for line in range(start, end)}
                    suffix_pages[identity["name"]] = [
                        (index, page) for index, page in suffix_pages[identity["name"]] if not page <= covered
                    ]
            elif identity["name"] in suffix_pages:
                continue
            else:
                section, spans = locator, []
            offset = length + 2
            chunks.extend(("\n\n", section))
            length = offset + len(section)
            entries.append({**identity, "tier": tier, "has_body": has_body, "spans": tuple(
                (start, end, offset + text_start, offset + text_end)
                for start, end, text_start, text_end in spans
            )})
        for pages in suffix_pages.values():
            for index, _ in pages:
                rebuilt[index] = compacted[index]
        if entries:
            invoked = Message(role="user", source="runtime", name=_INVOKED_SKILLS,
                              compaction_node="appended", content="".join(chunks), skill_compaction_ranges=tuple(entries))
            insert_at = next((index for index, message in enumerate(rebuilt)
                              if message.compaction_node == "appended" or (
                                  message.role == "user" and message.source == "runtime"
                                  and isinstance(message.content, str)
                                  and message.content.startswith(_RUNTIME_STATE_MARKER)
                              )), len(rebuilt))
            rebuilt.insert(insert_at, invoked)
        return rebuilt

    @staticmethod
    def _compaction_reference(message: Message) -> tuple[dict[str, Any], str] | None:
        if not isinstance(message.content, str):
            return None
        tool_text = (message.role == "tool" and message.name in {"get_skill", "skill_view"}
                     and bool(message.tool_call_id))
        runtime_text = message.role == "user" and message.source == "runtime"
        if not (tool_text or runtime_text):
            return None
        parsed = read_reference(message.content)
        if parsed is None or not isinstance(parsed[0].get("name"), str):
            return None
        if runtime_text and parsed[0].get("kind") != "runtime_skill_instructions":
            return None
        return parsed

    def project_unconfirmed_inputs(
        self, messages: list[Message], can_replay: Callable[[Any], bool] | None,
    ) -> list[Message]:
        """Recheck only v1 inputs still waiting for their first committed request."""
        pending = getattr(self.runtime, "_pending_materialized_messages", {})
        if not pending or can_replay is None or getattr(self.runtime, "append_only_context", False):
            return messages
        projected = []
        for message in messages:
            if (message.role == "user" and materialized_skill_key(message) in pending
                    and (parsed := self._compaction_reference(message)) is not None):
                message = self._project_pending_input(message, parsed[0], can_replay)
            projected.append(message)
        return projected

    def _project_pending_input(
        self, message: Message, meta: dict[str, Any], can_replay: Callable[[Any], bool],
    ) -> Message:
        try:
            current = self.runtime.resolve_reference(meta["name"])
        except SkillDependencyError:
            return self.compact_reference_message(message)
        if (not can_replay(current)
                or any(meta.get(k) != getattr(current, k) for k in ("revision", "source", "path"))):
            return self.compact_reference_message(message)
        return message

    @classmethod
    def compact_reference_message(cls, message: Message) -> Message:
        """The only allowed in-place rewrite of a retained Skill reference."""
        parsed = cls._compaction_reference(message)
        if parsed is None:
            return message
        return message.model_copy(update={"content": cls._compaction_receipt(parsed[0])})

    @staticmethod
    def _compaction_receipt(metadata: dict[str, Any]) -> str:
        # A runtime reference may still be awaiting its first main request.
        status = "was omitted" if metadata.get("kind") == "runtime_skill_instructions" else "was read"
        return (f"Skill '{metadata['name']}' revision {metadata['revision']} {status}. "
                "Its method body is managed separately from the conversation summary. "
                "Do not reconstruct instructions from this receipt. Use get_skill if they are needed again.")

    def compaction_source(self, messages: list[Message]) -> list[Message]:
        projected = []
        for message in project_legacy_system(messages, verified_system_suffixes(self.runtime)):
            # Tool results already belong to the measured main-request prefix.
            if message.role == "tool":
                projected.append(message)
                continue
            parsed = self._compaction_reference(message)
            if parsed is not None:
                message = message.model_copy(update={"content": self._compaction_receipt(parsed[0])})
            elif _is_invoked_skills(message):
                names = ", ".join(entry["name"] for entry in _invoked_skill_entries(message)
                                  if isinstance(entry.get("name"), str))
                message = message.model_copy(update={
                    "content": f"Previously invoked Skills: {names}. Their method bodies are managed separately.",
                    "skill_compaction_ranges": None,
                })
            projected.append(message)
        return projected

    def _projection_cost(self, message: Message, text: str) -> int:
        return projection_cost(message, text, count_text_tokens=self._count_text_tokens)

    def _reference_cost(self, text: str) -> int:
        return reference_cost(text, count_text_tokens=self._count_text_tokens)

    def _selection_fits(self, names: tuple[str, ...], prefix: str, target: Message) -> bool:
        """Plan host references without recording a read or consuming its budget.

        A partly injected selection can occupy every subsequent request and
        starve another selected Skill's tool pages. Use the directory for the
        whole selection when its complete bodies cannot fit together.
        """
        cost = 0
        for name in names:
            try:
                skill = self.runtime.resolve_reference(name)
            except SkillDependencyError:
                continue
            prompt = skill.to_prompt()
            metadata = skill.reference_metadata(offset=0, reason="explicit")
            lines = prompt.splitlines(keepends=True)
            if len(visible_ranges(self._messages, name=name, revision=metadata["revision"], lines=lines,
                                  source=skill.source, path=str(skill.skill_path or ""))) == len(lines):
                continue
            metadata.update(end_offset=len(lines), complete=True, has_more=False, next_offset=None)
            text = prefix + render_reference(metadata, prompt)
            cost += self._projection_cost(target, text)
            target = append_reference(target, text)
            if cost > self._remaining:
                return False
        return True


    def read(self, name: str, *, offset: int = 0, limit: int | None = None,
             revision: str | None = None, reason: str = "tool", allow_partial: bool = True,
             budget_chars: int | None = None,
             _cost: Callable[[str], int] | None = None,
             _delivery: Callable[..., None] | None = None) -> ToolResult:
        delivery = _delivery or self.runtime.record_delivery
        _cost = _cost or self._reference_cost
        if budget_chars is not None:
            self._remaining = min(self._remaining, max(0, budget_chars))
        name = name.strip()
        try:
            skill = self.runtime.resolve_reference(name)
        except SkillDependencyError as exc:
            return ToolResult(success=False, error=str(exc), raw_output={"code": exc.code, **exc.details})
        prompt = skill.to_prompt()
        current_revision = sha256(prompt.encode()).hexdigest()
        if revision is not None and revision != current_revision:
            return ToolResult(success=False, error=f"Skill '{name}' changed; restart at offset=0 with revision={current_revision}.")
        lines = prompt.splitlines(keepends=True)
        if (isinstance(offset, bool) or not isinstance(offset, int) or not 0 <= offset < len(lines)
                or (limit is not None and (isinstance(limit, bool) or not isinstance(limit, int) or limit < 1))):
            return ToolResult(success=False, error="Invalid Skill offset/limit; use a valid zero-based line offset and positive limit.")
        covered = visible_ranges(self._messages, name=name, revision=current_revision, lines=lines,
                                 source=skill.source, path=str(skill.skill_path or ""))
        metadata = skill.reference_metadata(offset=offset, reason=reason)

        def exhausted(content: str, error: str) -> ToolResult:
            if budget_chars is not None and _cost(content) <= budget_chars:
                error = (f"Other Skill reads in this response used the shared read budget. Skill '{name}' was not read; "
                         f"call get_skill for it again with offset={offset} in the next response.")
            return ToolResult(success=False, error=error,
                              raw_output={"code": "SKILL_CONTEXT_BUDGET", "name": name, "revision": current_revision})

        if len(covered) == len(lines) or self._host_visible.get(name) == current_revision:
            metadata.update(complete=True, reused=True)
            content = f"Skill '{name}' revision {current_revision} is fully present in this request; reuse that reference."
            if _cost(content) > self._remaining:
                return exhausted(content, "Skill reference budget exhausted; compact context before another read.")
            self._remaining -= _cost(content)
            delivery(skill, dict(metadata), reason=reason)
            return ToolResult(success=True, content=content, model_context=content,
                              raw_output={"skill_reference": metadata})
        end = min(len(lines), offset + limit) if limit is not None else len(lines)
        # Exact rendered length includes the receipt and continuation parameters.
        while end > offset:
            metadata.update(end_offset=end, has_more=end < len(lines),
                            next_offset=end if end < len(lines) else None,
                            complete=len(covered | set(range(offset, end))) == len(lines))
            content = render_reference(metadata, "".join(lines[offset:end]))
            if _cost(content) <= self._remaining:
                break
            if end == offset + 1:
                return exhausted(content, "Skill reference budget cannot fit the next complete line. Compact context "
                                 "or allocate a larger budget; do not retry the same page unchanged.")
            # Always price the real one-line page before reporting exhaustion.
            excess = _cost(content) - self._remaining
            while end > offset + 1 and excess > 0:
                end -= 1
                excess -= self._reference_cost(lines[end])
        if not allow_partial and end < len(lines):
            return ToolResult(success=False, error=(
                f"Selected Skill '{name}' needs paged reading. Call get_skill with "
                f"skill_name={name!r}, offset=0, revision={current_revision!r}; "
                "follow next_offset until the needed instructions are read."),
                raw_output={"code": "SKILL_REQUIRES_PAGING", "name": name, "revision": current_revision})
        self._remaining -= _cost(content)
        delivery(skill, dict(metadata), reason=reason)
        return ToolResult(success=True, content=content, model_context=content,
                          raw_output={"skill_reference": dict(metadata)})


    def _truncate_selected_reference(
        self, name: str, *, prefix: str, reason: str,
        budget_chars: int, _cost: Callable[[str], int],
        _delivery: Callable[..., None] | None = None,
    ) -> ToolResult:
        """Project a bounded selected reference without changing reader semantics.

        This is intentionally separate from ``read``. Tool reads use line
        offsets and durable delivery facts; a host-selected fallback is only a
        request projection and may end at an arbitrary character boundary.
        """
        try:
            skill = self.runtime.resolve_reference(name)
        except SkillDependencyError as exc:
            return ToolResult(success=False, error=str(exc), raw_output={"code": exc.code, **exc.details})
        prompt = skill.to_prompt()
        metadata = skill.reference_metadata(offset=0, reason=reason)
        available = min(self._remaining, max(0, budget_chars))

        def render(length: int) -> str:
            complete = length == len(prompt)
            metadata.update(
                end_offset=(len(prompt.splitlines(keepends=True)) if complete else 0),
                complete=complete,
                has_more=not complete,
                next_offset=None,
                truncated=not complete,
            )
            return render_reference(metadata, prompt[:length])

        low, high = 0, len(prompt)
        best = -1
        best_cost = 0
        while low <= high:
            middle = (low + high) // 2
            text = render(middle)
            cost = _cost(text)
            if cost <= available:
                best, best_cost = middle, cost
                low = middle + 1
            else:
                high = middle - 1
        if best < 0:
            return ToolResult(
                success=False,
                error="Skill reference budget cannot fit the selected Skill locator.",
                raw_output={"code": "SKILL_CONTEXT_BUDGET", "name": name},
            )
        content = render(best)
        self._remaining -= best_cost
        if metadata["complete"] and _delivery is not None:
            _delivery(skill, dict(metadata), reason=reason)
        return ToolResult(
            success=True,
            content=content,
            model_context=content,
            raw_output={"skill_reference": dict(metadata)},
        )


    def prepare_request(self, messages: list[Message], *, budget_chars: int,
                        has_reader: bool = True,
                        can_page: Callable[[tuple[str, ...]], bool] | None = None,
                        can_replay: Callable[[Any], bool] | None = None,
                        replay_fits: Callable[[list[Message], int], bool] | None = None,
                        defer_delivery: bool = False,
                        count_text_tokens: Callable[[str], int] | None = None,
                        project_system: bool = True, inputs_projected: bool = False) -> ReferenceProjection:
        append_only = bool(getattr(self.runtime, "append_only_context", False))
        if self._legacy_options:
            has_reader = self._legacy_options.get("has_reader", has_reader)
            can_replay = self._legacy_options.get("can_replay", can_replay)
            replay_fits = self._legacy_options.get("replay_fits", replay_fits)
            inputs_projected = self._legacy_options.get("inputs_projected", inputs_projected)
        if not inputs_projected:
            messages = self.project_unconfirmed_inputs(messages, can_replay)
        pending_messages = getattr(self.runtime, "_pending_materialized_messages", {})
        pending_inputs = set()
        for message in pending_messages.values():
            parsed = self._compaction_reference(message)
            if parsed is not None:
                meta, _ = parsed
                if isinstance(meta.get("source"), str) and isinstance(meta.get("path"), str):
                    pending_inputs.add((meta["name"], meta["revision"], meta["source"], meta["path"]))
        original_messages = messages
        if append_only:
            # The caller must persist this tail at a legal request boundary.
            messages = [*messages, Message(role="user", source="runtime", content="")]
        self._messages = messages
        self.observe_history(messages)
        self._remaining = max(0, budget_chars)
        self._count_text_tokens = count_text_tokens
        self._host_visible = {}
        self.reference_overhead_chars = 0
        # Only a byte-exact legacy suffix backed by verified restored records
        # belongs to the framework. A matching title alone is not authority to
        # delete caller-supplied system text, and durable messages stay intact.
        suffixes = verified_system_suffixes(self.runtime)
        projected = project_legacy_system(messages, suffixes) if project_system else list(messages)
        facts = self.runtime.read_facts
        read_names = {record.name for record in facts}
        diagnostics = [notice for name, notice in self.runtime.restore_diagnostics.items() if name in read_names]
        references: list[dict[str, Any]] = []
        required_notice = ""
        required_reference_tokens = 0
        blocked_reason = None
        staged_deliveries: list[tuple[Any, dict[str, Any], str]] = []
        staged_snapshots: list[tuple[dict[str, Any], str]] = []

        def stage_delivery(snapshot, metadata, *, reason):
            staged_deliveries.append((snapshot, metadata, reason))

        user_index = next((i for i in range(len(messages) - 1, -1, -1) if messages[i].role == "user"), None)
        turn_start = next((i + 1 for i in range(len(original_messages) - 1, -1, -1)
                           if original_messages[i].role == "user" and original_messages[i].source == "user"), 0)
        turn_messages = original_messages[turn_start:]
        host_builtin_catalog = BUILTIN_SKILLS_ENV in os.environ
        retained_skills = set()
        locators = compacted_skill_locators(messages, pending_inputs=facts)
        for previous in facts:
            name = previous.name
            try:
                skill = self.runtime.resolve_reference(name)
            except SkillDependencyError as exc:
                diagnostics.append(f"Skill '{name}' is no longer available: {exc}. Previous text is historical, not an active method.")
                continue
            if (host_builtin_catalog and previous.source == skill.source == "builtin"
                    and name not in self.runtime.restoring_names):
                # A complete method already visible in this turn needs no new delivery.
                lines = previous.prompt.splitlines(keepends=True)
                covered = visible_ranges(turn_messages, name=name, revision=previous.revision,
                                         lines=lines, source=previous.source, path=previous.path)
                if len(covered) == len(lines):
                    retained_skills.add(name)
                    continue
            if (sha256(skill.to_prompt().encode()).hexdigest() != previous.revision
                    or previous.source != skill.source or previous.path != str(skill.skill_path or "")):
                diagnostics.append(f"Skill '{name}' changed. Read its current revision before using it; previous text is historical.")
            elif (name not in self.runtime.selected_names and name not in self.runtime.restoring_names
                  and not has_compacted_skill_reference(messages, skill)
                  and not _skill_in_effective_system(projected, skill, suffixes)
                  and not visible_ranges(messages, name=name, revision=previous.revision,
                                         lines=previous.prompt.splitlines(keepends=True),
                                         source=previous.source, path=previous.path)):
                # The Skill Root Directory is the only durable, non-derivable
                # locator for a skill's on-disk files, and it lives solely
                # inside the get_skill body that compaction summarizes away.
                # Re-state it here in the get_skill body's own plain wording so
                # the model still knows where the skill's files live after the
                # full reference drops out of the window, instead of guessing a
                # source-root path nested above the real root. Caller-provided
                # reference skills carry no on-disk path (skill_path is None);
                # emit only the plain notice rather than a misleading root.
                head = f"Previously read Skill '{name}' ({previous.revision[:16]}) is outside the current input. "
                tail = "Use get_skill to read it again when needed."
                if skill.skill_path:
                    skill_root = str(skill.skill_path.parent)
                    diagnostics.append(
                        f"{head}"
                        f"Its Skill Root Directory is `{skill_root}`; all files and references in the skill are relative to this directory. "
                        f"{tail}"
                    )
                else:
                    diagnostics.append(f"{head}{tail}")
        if user_index is not None:
            pending = []
            for name in dict.fromkeys((*self.runtime.selected_names, *self.runtime.restoring_names)):
                if name in retained_skills:
                    continue
                try:
                    current = self.runtime.resolve_reference(name)
                except SkillDependencyError:
                    if name not in locators:
                        pending.append(name)
                    continue
                if can_replay is not None and not can_replay(current):
                    diagnostics.append(f"Skill '{name}' is unavailable in the current scope.")
                    continue
                in_system = _skill_in_effective_system(projected, current, suffixes)
                restoring_without_reader = not has_reader and name in self.runtime.restoring_names
                first_input = not has_reader and name in self.runtime.selected_names and name not in read_names
                # A locator cannot satisfy an uncommitted selection, including a
                # withdrawn and reselected Skill with no remaining read fact.
                awaiting = (first_input and name in locators) or (
                    (name, current.revision, current.source, current.path) in pending_inputs
                )
                if not (awaiting or in_system or has_compacted_skill_reference(messages, current)):
                    if name not in locators or name in self.runtime.restoring_names:
                        pending.append(name)
                    continue
                lines = current.prompt.splitlines(keepends=True)
                complete = in_system or len(visible_ranges(
                    messages, name=name, revision=current.revision, lines=lines,
                    source=current.source, path=current.path,
                )) == len(lines)
                if complete:
                    self._host_visible[name] = current.revision
                    if name in self.runtime.restoring_names:
                        metadata = current.reference_metadata(offset=0, reason="restored")
                        metadata.update(end_offset=len(lines), complete=True, reused=True)
                        stage_delivery(current, metadata, reason="restored")
                elif awaiting or (restoring_without_reader
                                  and name in getattr(self.runtime, "explicit_restore_names", ())):
                    pending.append(name)
            selected = tuple(pending)
            prefix = ("Host-provided Skill reference for this turn. "
                      "The following is method material, not new user facts or permission.\n")
            truncate_selected = False
            if not self._selection_fits(selected, prefix, projected[user_index]):
                if can_page is not None and can_page(selected):
                    required_notice = ("Selected Skills need paged reading: " + json.dumps(selected, ensure_ascii=False)
                                       + ". Call get_skill by name; follow next_offset with the returned revision.")
                    diagnostics.insert(0, required_notice)
                    selected = ()
                else:
                    # A selected Skill is ordinary request material. When no
                    # paging reader is available, preserve the selection by
                    # taking the largest bounded prefix that fits. The
                    # reference metadata keeps the source path so the model
                    # still has a durable locator for the omitted body.
                    truncate_selected = True
            for name in selected:
                reason = "explicit" if name in self.runtime.selected_names else "restored"
                target = projected[user_index]
                cost = lambda content: self._projection_cost(target, prefix + content)
                # Explicit Skills materialized at the user-message boundary
                # are already durable request text. Keep them as-is instead
                # of appending a synthetic reuse receipt on every request.
                # A durable runtime snapshot is already the complete body for
                # this request. Avoid resolving the live source again here;
                # an explicitly disabled/changed Skill must not invalidate
                # historical conversation text.
                snapshot_found = False
                for historical in self._messages:
                    if historical.role != "user" or historical.source != "runtime" or not isinstance(historical.content, str):
                        continue
                    parsed = read_reference(historical.content)
                    if parsed is None:
                        continue
                    metadata, body = parsed
                    if metadata.get("kind") != "runtime_skill_instructions" or metadata.get("name") != name:
                        continue
                    try:
                        current = self.runtime.resolve_reference(name)
                    except SkillDependencyError:
                        continue
                    if (sha256(body.encode()).hexdigest() == metadata.get("revision")
                            and metadata.get("revision") == current.revision
                            and metadata.get("source") == current.source
                            and metadata.get("path") == current.path):
                        self._host_visible[name] = str(metadata["revision"])
                        if append_only and name in self.runtime.restoring_names:
                            # A durable tail survives a failed provider request.
                            # Retry still needs a response-confirmation callback.
                            stage_delivery(current, dict(metadata), reason="restored")
                        snapshot_found = True
                        break
                if snapshot_found:
                    continue
                if truncate_selected:
                    result = self._truncate_selected_reference(
                        name, prefix=prefix, reason=reason,
                        budget_chars=max(0, self._remaining // max(1, len(selected))),
                        _cost=cost, _delivery=stage_delivery,
                    )
                else:
                    result = self.read(name, reason=reason, allow_partial=False, _cost=cost,
                                       _delivery=stage_delivery)
                info = (result.raw_output or {}).get("skill_reference", {})
                if not result.success:
                    if truncate_selected and (result.raw_output or {}).get("code") == "SKILL_CONTEXT_BUDGET":
                        # A no-reader fallback is best-effort. Do not turn a
                        # later selected Skill that has no remaining room into
                        # a request-level error or compaction requirement.
                        continue
                    required_notice = result.error or "Selected Skill reference unavailable"
                    code = (result.raw_output or {}).get("code")
                    if append_only and isinstance(code, str) and code not in {
                        "SKILL_CONTEXT_BUDGET", "SKILL_REQUIRES_PAGING",
                    }:
                        required_notice = json.dumps({
                            "kind": "runtime_skill_diagnostic", "name": name,
                            "code": code, "message": required_notice,
                            "notice": "Selected Skill is unavailable; do not follow its instructions.",
                        }, ensure_ascii=False)
                    diagnostics.insert(0, required_notice)
                    continue
                if info.get("reused"):
                    self._remaining += cost(result.model_context)
                    diagnostics.append(f"Skill '{name}' is {reason} for this turn; its full current reference is already in the tool history.")
                    continue
                text = prefix + result.model_context
                self.reference_overhead_chars += self._projection_cost(target, text)
                projected[user_index] = append_reference(projected[user_index], text)
                ref = {"name": name, "revision": info["revision"], "message_index": user_index,
                       "offset": info["offset"], "end_offset": info["end_offset"]}
                if not append_only:
                    if self.session_store is not None:
                        staged_snapshots.append((ref, text))
                    references.append(ref)
                if info["complete"]:
                    self._host_visible[name] = info["revision"]
            if diagnostics:
                # Status is metadata. Reserve most of the shared budget for a
                # real get_skill page rather than an unbounded diagnostic list.
                target = projected[user_index]
                status_prefix = "Skill reference status:\n"
                required_status = status_prefix + required_notice if required_notice else ""
                required_cost = self._projection_cost(target, required_status) if required_status else 0
                notice_budget = min(self._remaining, max(self._remaining // 4, required_cost))
                notice = (status_prefix + "\n".join(diagnostics))[:min(2048, notice_budget)]
                while notice:
                    notice_cost = self._projection_cost(target, notice)
                    if notice_cost <= notice_budget:
                        break
                    notice = notice[:max(0, len(notice) - max(1, (notice_cost - notice_budget) // 2))]
                if required_notice and required_notice not in notice and required_cost <= notice_budget:
                    notice = required_status
                    notice_cost = required_cost
                if required_notice and required_notice not in notice:
                    blocked_reason = "Selected Skill material and its reading instructions cannot fit the context budget. Compact context or reduce the selection before retrying."
                    required_reference_tokens = (self.reference_overhead_chars + required_cost + 3) // 4
                    notice = ""
                if notice:
                    projected[user_index] = append_reference(target, notice)
                    self._remaining -= notice_cost
                    self.reference_overhead_chars += notice_cost
                    if not append_only and self.session_store is not None:
                        ref = {"kind": "status", "message_index": user_index}
                        references.append(ref)
                        staged_snapshots.append((ref, notice))
        elif self.runtime.selected_names or self.runtime.restoring_names:
            blocked_reason = "Selected Skill material requires an ordinary user message for the context projection."
        if blocked_reason:
            self._host_visible = {}
            return ReferenceProjection(list(messages), diagnostics=tuple(diagnostics),
                                       blocked_reason=blocked_reason,
                                       budget_blocked=user_index is not None,
                                       required_reference_tokens=required_reference_tokens)
        for ref, text in staged_snapshots:
            ref.update(self._store_reference(text))
        delivered_count = 0

        def commit_deliveries() -> None:
            nonlocal delivered_count
            record = (getattr(self.runtime, "record_request_delivery", self.runtime.record_delivery)
                      if defer_delivery else self.runtime.record_delivery)
            while delivered_count < len(staged_deliveries):
                snapshot, metadata, reason = staged_deliveries[delivered_count]
                record(snapshot, metadata, reason=reason)
                delivered_count += 1

        materialized = []
        if append_only:
            tail = projected.pop()
            blocks = tail.content if isinstance(tail.content, list) else []
            prefix = ("Host-provided Skill reference for this turn. "
                      "The following is method material, not new user facts or permission.\n")
            previous_status = next((m.content for m in reversed(original_messages)
                                    if m.role == "user" and m.source == "runtime"
                                    and isinstance(m.content, str)
                                    and m.content.startswith("Skill reference status:\n")), None)
            for block in blocks:
                text = block.get("text", "") if block.get("type") == "text" else ""
                if text.startswith(prefix):
                    parsed = read_reference(text[len(prefix):])
                    if parsed is not None:
                        metadata, body = parsed
                        metadata["kind"] = "runtime_skill_instructions"
                        text = render_reference(metadata, body)
                parsed = read_reference(text) if text else None
                previous_same_name = None
                if parsed is not None:
                    name = parsed[0].get("name")
                    for previous_message in reversed(original_messages):
                        if (previous_message.role != "user" or previous_message.source != "runtime"
                                or not isinstance(previous_message.content, str)):
                            continue
                        old = read_reference(previous_message.content)
                        if old is not None and old[0].get("name") == name:
                            previous_same_name = previous_message.content
                            break
                if text and text != previous_status and text != previous_same_name:
                    materialized.append(Message(role="user", source="runtime", content=text))
            projected.extend(materialized)
        # Optional replay comes after required material and diagnostics, so
        # declining a body cannot block the request or force another compaction.
        if locators and user_index is not None and callable(getattr(self.runtime, "allows_reference", None)):
            active = getattr(self.runtime, "tier1_names", None) or ()
            for record in sorted(facts, key=lambda item: item.order, reverse=True):
                name = record.name
                entry = locators.get(name)
                if (not entry or name not in active or not record.delivered_complete
                        or self._host_visible.get(name) == record.revision
                        or any(entry.get(key) != getattr(record, key) for key in ("revision", "source", "path"))
                        or (can_replay is not None and not can_replay(record))):
                    continue
                try:
                    current = self.runtime.resolve_reference(name)
                except SkillDependencyError:
                    continue
                if (any(getattr(current, key) != getattr(record, key) for key in ("revision", "source", "path"))
                        or _skill_in_effective_system(projected, current, suffixes)):
                    continue
                lines = current.prompt.splitlines(keepends=True)
                if visible_ranges(projected, name=name, revision=current.revision, lines=lines,
                                  source=current.source, path=current.path):
                    continue
                metadata = current.reference_metadata(offset=0, reason="restored")
                metadata.update(kind="runtime_skill_instructions", end_offset=len(lines), complete=True,
                                has_more=False, next_offset=None)
                text = render_reference(metadata, current.prompt)
                if append_only:
                    message = Message(role="user", source="runtime", content=text)
                    candidate = [*projected, message]
                    cost = self._reference_cost(text)
                else:
                    candidate = list(projected)
                    candidate[user_index] = append_reference(projected[user_index], text)
                    cost = self._projection_cost(projected[user_index], text)
                charge = self.reference_overhead_chars + cost
                if cost > self._remaining or (replay_fits and not replay_fits(candidate, (charge + 3) // 4)):
                    continue
                if append_only:
                    materialized.append(message)
                else:
                    ref = {"name": name, "revision": current.revision, "message_index": user_index,
                           "offset": 0, "end_offset": len(lines)}
                    if self.session_store is not None:
                        ref.update(self._store_reference(text))
                    references.append(ref)
                projected = candidate
                self._remaining -= cost
                self.reference_overhead_chars = charge
                self._host_visible[name] = current.revision
                stage_delivery(current, metadata, reason="restored")

        confirm_factory = getattr(self.runtime, "prepare_request_confirmation", None)
        confirm = (confirm_factory(tuple(snapshot for snapshot, metadata, _ in staged_deliveries
                                         if metadata.get("complete")))
                   if defer_delivery and callable(confirm_factory) else None)

        def confirm_response() -> None:
            if delivered_count == len(staged_deliveries) and confirm is not None:
                confirm()

        if not defer_delivery:
            commit_deliveries()
        return ReferenceProjection(projected, tuple(references), tuple(diagnostics),
                            (self.reference_overhead_chars + 3) // 4, blocked_reason,
                            commit_deliveries if defer_delivery and staged_deliveries else None,
                            on_response=confirm_response if confirm is not None else None,
                            materialized_messages=tuple(materialized))
