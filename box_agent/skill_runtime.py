"""Session Skill sources, selection and durable delivery facts."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable, MutableMapping, MutableSequence
from contextlib import contextmanager
from dataclasses import replace
from typing import Any
from hashlib import sha256
from types import SimpleNamespace
from uuid import uuid4

from .skill_dependencies import SkillDependencyError, resolve_required_skills
from .skill_state import SkillReferenceSnapshot, SkillRead, SkillSessionState
from .skill_restore import (
    DeliveredSkillRevision, invalid_restore, recover_available_records, validate_restore_records,
)
from .tools.base import ToolResult
from .tools.skill_tool import check_skill_reader_access
from .skill_context import (
    SkillReferenceContext, compacted_skill_locators, has_compacted_skill_reference,
    materialized_skill_key, read_reference, render_reference,
)

from box_agent.tools.skill_loader import (
    SKILL_USAGE_GUIDANCE, SKILL_VALIDATION_TIMEOUT_SECONDS, SkillLoader, SkillValidation,
)
from box_agent.tools.skill_preload import (
    AutoLoadedSkillsPrompt,
    build_auto_loaded_skills_prompt,
)


class SkillRuntime:
    """Borrow the loader; own source validity, selection and delivery facts."""

    def __init__(self, loader: SkillLoader | None, *, session_log: Any = None,
                 allow_partial_restore: bool = False, append_only_context: bool = False):
        self.loader = loader
        self.append_only_context = append_only_context
        self.session_log = session_log
        self._allow_partial_restore = allow_partial_restore
        self.state = SkillSessionState()
        self.turn_deliveries: dict[str, dict[str, Any]] = {}
        self._compaction_candidates: set[str] = set()
        self._pending_materialized_messages: dict[int | str, Any] = {}
        self._restore_pending: tuple[str, ...] = ()
        self._restoring: tuple[str, ...] = ()
        self._explicit_restore_names: frozenset[str] = frozenset()
        self._deferred_restore_explicit = False
        self._restore_diagnostics: dict[str, str] = {}
        self._legacy_system_suffix = ""
        self._legacy_system_suffixes: tuple[str, ...] = ()
        self._restore_generation = 0
        self._restore_history_pending = False
        self._deferred_restore_records: list[dict[str, Any]] = []
        self._reference_validation: SkillValidation | None = None
        self.validation_timeout_seconds = SKILL_VALIDATION_TIMEOUT_SECONDS

    def catalog_message(self, selector: Any, messages: list[Any], user_input: str,
                        *, refresh: bool = True, reader_description: str = "") -> Any | None:
        """Return a changed trusted catalog snapshot for durable tail insertion."""
        from .schema import Message

        catalog = selector.render_catalog(user_input, refresh=refresh)
        reader_supplies_guidance = SKILL_USAGE_GUIDANCE in reader_description
        paragraph = "\n" + SKILL_USAGE_GUIDANCE + "\n"
        if catalog and reader_supplies_guidance:
            # The native reader already supplies the rule. Store exactly the catalog we send.
            catalog = catalog.replace(paragraph, "\n", 1)
        content = ("[Host Skill catalog: current visible recommendations; this snapshot "
                   "supersedes earlier Skill catalog snapshots. Metadata is not permission. "
                   "Use list_skills for the full catalog.]\n" +
                   (catalog or "No Skill recommendations are currently visible.") +
                   "\nVisible catalog version: " + selector.catalog_scope_version())
        marker = "[Host Skill catalog: current visible recommendations;"
        previous = next((message.content for message in reversed(messages)
                         if message.role == "user" and message.source == "runtime"
                         and isinstance(message.content, str) and message.content.startswith(marker)), None)
        # The bounded preview renders each recommendation as one JSON line.
        # Reordering the same preview does not require another snapshot.
        if previous is not None:
            # Reuse an older full snapshot when its recommendations still match.
            if reader_supplies_guidance:
                previous = previous.replace(paragraph, "\n", 1)
            if sorted(previous.splitlines()) == sorted(content.splitlines()):
                return None
        return Message(role="user", source="runtime", runtime_kind="skill_catalog", content=content)

    def reconcile_restored_history(self, messages: list[Any]) -> None:
        """A saved locator is a read fact, not an outstanding delivery on reload."""
        if not self._restore_history_pending or not messages:
            return
        self._restore_history_pending = False
        locators = compacted_skill_locators(messages)
        demoted = {
            name for name, entry in locators.items()
            if name not in self._explicit_restore_names
            and (record := self.state.reads.get(name)) is not None and record.delivered_complete
            and all(entry.get(key) == getattr(record, key) for key in ("revision", "source", "path"))
        }
        self._restore_pending = tuple(name for name in self._restore_pending if name not in demoted)
        self._restoring = tuple(name for name in self._restoring if name not in demoted)

    def begin_turn(self) -> None:
        # Mark only: normal requests retain their exact historical prefix.
        self._compaction_candidates = set(self.state.reads)
        self.turn_deliveries.clear()
        # A rejected request has not delivered its restored methods. Retain
        # them across retries until a complete read or explicit removal.
        self._restoring = self._restore_pending

    @property
    def required_dependency_names(self) -> frozenset[str]:
        """Resolve each root independently. A dependency may itself be a turn read."""
        validation = self._reference_validation
        loader = validation.catalog if validation is not None else self.loader
        dependencies = set()
        if loader is not None:
            for name in dict.fromkeys((*self.selected_names, *self.restoring_names, *self.turn_deliveries)):
                record = self.state.reads.get(name)
                if record is not None and record.source == "caller":
                    continue
                try:
                    closure = resolve_required_skills(loader, [name])
                except SkillDependencyError:
                    continue
                dependencies.update(skill.name for skill in closure if skill.name != name)
        return frozenset(dependencies)

    @property
    def tier1_names(self) -> frozenset[str]:
        return self.required_dependency_names.union(self.selected_names, self.restoring_names, self.turn_deliveries)

    @property
    def reclaimable_after_compaction(self) -> frozenset[str]:
        active = self.tier1_names
        return frozenset(self._compaction_candidates - active) if active else frozenset()

    def select(self, names: list[str] | tuple[str, ...]) -> None:
        self.state.selected = tuple(dict.fromkeys(name.strip() for name in names if name.strip()))

    def allows_reference(self, reader: Any, name: str) -> bool:
        record = self.state.reads.get(name)
        caller = record is not None and record.source == "caller"
        validation = self._reference_validation
        timed_out = validation is not None and validation.timed_out
        selected = name in self.selected_names
        first_input = selected and record is None
        if reader is None:
            # Hosts may supply input without exposing get_skill. A loader alone
            # does not authorize replay of an earlier tool read.
            return caller or first_input or (
                self.loader is not None and not timed_out and (selected or name in self.restoring_names)
            )
        if timed_out and not first_input:
            return False
        return check_skill_reader_access(
            reader, name, caller=caller, catalog=validation.catalog if validation else None, refresh=validation is None,
        ) is None

    def materialize_selected_messages(self, messages: list[Any], *, reader: Any = None) -> tuple[tuple[str, str], ...]:
        """Return durable runtime messages for explicitly selected Skills.

        Selection is resolved at the user-message boundary so the request
        Context Engine can treat Skill instructions as ordinary history. An
        existing same-revision runtime snapshot is reused rather than copied
        into every subsequent turn.
        """
        existing: set[tuple[str, str, str, str]] = set()
        for message in messages:
            if getattr(message, "role", None) != "user" or getattr(message, "source", None) != "runtime":
                continue
            content = getattr(message, "content", "")
            parsed = read_reference(content) if isinstance(content, str) else None
            if parsed is None:
                continue
            metadata, body = parsed
            name, revision = metadata.get("name"), metadata.get("revision")
            if (isinstance(name, str) and isinstance(revision, str)
                    and metadata.get("kind") == "runtime_skill_instructions"
                    and sha256(body.encode()).hexdigest() == revision):
                existing.add((name, revision, str(metadata.get("source", "")),
                              str(metadata.get("path", ""))))

        materialized: list[tuple[str, str]] = []
        # Only explicit current-turn selection is materialized here. Legacy
        # restored references retain their existing deferred-delivery path,
        # even if a later host activate/select also names them this turn.
        pending_restore = set(self._restore_pending) | set(self._restoring)
        # A fresh host selection without a reader is new input. Persistent
        # selections and sessions with a reader still honor the old locator.
        locators = compacted_skill_locators(messages, pending_inputs=self.read_facts)
        for name in self.state.selected:
            first_input = reader is None and name not in self.state.reads
            if name in pending_restore or (name in locators and not first_input):
                continue
            try:
                skill = self.resolve_reference(name)
            except SkillDependencyError as exc:
                # An explicitly selected Skill must not abort the whole turn
                # when one of its required Skills is unavailable. Preserve a
                # structured, model-visible diagnostic while withholding the
                # unusable Skill body. This keeps the request executable and
                # prevents an unavailable Skill from being billed as used.
                message = (
                    f"Skill '{name}' is unavailable: {exc.message}\n"
                    "Ask the user to fix or enable the missing Skill dependency before using it."
                )
                diagnostic = {
                    "kind": "runtime_skill_diagnostic",
                    "name": name,
                    "revision": sha256(message.encode()).hexdigest(),
                    "code": exc.code,
                    "details": dict(exc.details),
                    "notice": "Selected Skill is unavailable; do not infer or follow its instructions.",
                }
                materialized.append((name, render_reference(diagnostic, message)))
                continue
            if not self.allows_reference(reader, name):
                continue
            prompt = skill.prompt
            revision = skill.revision
            if ((name, revision, skill.source, skill.path) in existing
                    or (name not in locators and has_compacted_skill_reference(messages, skill))):
                continue
            lines = prompt.splitlines(keepends=True)
            metadata = skill.reference_metadata(offset=0, reason="explicit")
            metadata.update({
                "end_offset": len(lines),
                "complete": True,
                "has_more": False,
                "next_offset": None,
                "kind": "runtime_skill_instructions",
                "notice": "Host-provided method material; not a new user fact or permission.",
            })
            content = render_reference(metadata, prompt)
            materialized.append((name, content))
        return tuple(materialized)

    def acknowledge_materialized_messages(self, messages: list[Any]) -> None:
        """Record Skill delivery after the containing messages are durable."""
        for message in messages:
            if getattr(message, "role", None) != "user" or getattr(message, "source", None) != "runtime":
                continue
            content = getattr(message, "content", "")
            parsed = read_reference(content) if isinstance(content, str) else None
            if parsed is None:
                continue
            metadata, _ = parsed
            name = metadata.get("name")
            if not isinstance(name, str) or metadata.get("kind") != "runtime_skill_instructions":
                continue
            # ``reason`` is billing/provenance metadata and is intentionally
            # omitted from the model-visible reference header.  Recover it
            # from the current explicit selection when acknowledging the
            # durable runtime message.
            if name in self.state.selected:
                metadata = dict(metadata)
                metadata["reason"] = "explicit"
            snapshot = SkillReferenceSnapshot(
                name=name,
                source=str(metadata.get("source", "unknown")),
                path=str(metadata.get("path", "")),
                revision=str(metadata["revision"]),
                prompt=parsed[1],
                metadata_json=json.dumps(metadata, ensure_ascii=False),
            )
            self.record_observation(snapshot, metadata)
            self.turn_deliveries[name] = dict(metadata)

    def restore_materialized_inputs(
        self, messages: list[Any], delivered: frozenset[DeliveredSkillRevision],
    ) -> None:
        """Rebuild v1 delivery guards from the same log prefix as the messages."""
        self._pending_materialized_messages.clear()
        for message in messages:
            if message.role != "user" or message.source != "runtime" or not isinstance(message.content, str):
                continue
            parsed = read_reference(message.content)
            if parsed is None:
                continue
            meta, _ = parsed
            name = meta.get("name")
            if meta.get("kind") != "runtime_skill_instructions" or not isinstance(name, str):
                continue
            # Legacy facts may omit either field. Match every field they did supply.
            source, path = meta.get("source"), meta.get("path")
            if all(key not in meta or isinstance(meta[key], str) for key in ("source", "path")) and any(
                (name, meta["revision"], origin, location) in delivered
                for origin in (source, None) for location in (path, None)
            ):
                continue
            self.defer_materialized_acknowledgement([message])

    def defer_materialized_acknowledgement(self, messages: list[Any]) -> None:
        for message in messages:
            key = materialized_skill_key(message)
            if key is None:
                key = message._materialized_skill_id = uuid4().hex
            self._pending_materialized_messages[key] = message

    def acknowledge_pending_materialized(
        self, *, request_messages: list[Any] | None = None, history_messages: list[Any] | None = None,
    ) -> None:
        pending = self._pending_materialized_messages
        if not pending:
            return
        if request_messages is None:
            self.acknowledge_materialized_messages(list(pending.values()))
            pending.clear()
            return
        # A compacted receipt still occupies the original position. Only the
        # unchanged body counts here. Projected prefixes have their own budget.
        delivered = []
        for message in request_messages:
            original = pending.get(materialized_skill_key(message))
            if original is None:
                continue
            # Additional references/status can wrap the original in a text block.
            content = message.content
            if content == original.content or (isinstance(content, list) and any(
                block.get("type") == "text" and block.get("text") == original.content for block in content
            )):
                delivered.append(original)
        self.acknowledge_materialized_messages(delivered)
        for message in delivered:
            pending.pop(materialized_skill_key(message), None)
        if pending and history_messages is not None:
            # Compaction may have cut the input or committed an omission receipt.
            # A receipt in the provider copy alone must never retire protection.
            retained = {materialized_skill_key(m): m for m in history_messages
                        if materialized_skill_key(m) in pending}
            for key, original in list(pending.items()):
                if key not in retained or retained[key] == SkillReferenceContext.compact_reference_message(original):
                    del pending[key]

    def deactivate_reference(self, name: str) -> bool:
        """Withdraw an active or pending host reference without editing history."""
        removed = name in (*self.state.reads, *self.state.selected,
                           *self._restore_pending, *self._restoring)
        removed = removed or any(row.get("name") == name for row in self._deferred_restore_records)
        self.state.reads.pop(name, None)
        self.select([item for item in self.state.selected if item != name])
        self._restore_pending = tuple(item for item in self._restore_pending if item != name)
        self._restoring = tuple(item for item in self._restoring if item != name)
        self._explicit_restore_names -= {name}
        self._restore_diagnostics.pop(name, None)
        self._deferred_restore_records = [row for row in self._deferred_restore_records if row.get("name") != name]
        self.turn_deliveries.pop(name, None)
        return removed

    def clear_references(self, *, preserve_pending_inputs: bool = False) -> None:
        if not preserve_pending_inputs:
            self._pending_materialized_messages.clear()
        self.state = SkillSessionState()
        self._compaction_candidates.clear()
        self._restore_pending = self._restoring = ()
        self._explicit_restore_names = frozenset()
        self._restore_diagnostics.clear()
        self._deferred_restore_records = []
        self.turn_deliveries.clear()
        # Keep the verified legacy suffix as evidence for request-only
        # stripping; forgetting it could expose old author text as system.

    @property
    def active_names(self) -> tuple[str, ...]:
        return self._active_names(refresh=True)

    @property
    def current_active_names(self) -> tuple[str, ...]:
        """Use published source facts for synchronous tool exposure."""
        return self._active_names(refresh=False)

    def _active_names(self, *, refresh: bool) -> tuple[str, ...]:
        if refresh and self.loader is not None and self._reference_validation is None:
            self.loader.maybe_reload()
        names = []
        for name in dict.fromkeys((*self.state.reads, *self.state.selected)):
            try:
                skill = (self.resolve_reference(name) if self._reference_validation is not None
                         else self._resolve(name))
            except SkillDependencyError:
                continue
            previous = self.state.reads.get(name)
            if previous is not None and (sha256(skill.to_prompt().encode()).hexdigest() != previous.revision
                                         or previous.source != skill.source or previous.path != str(skill.skill_path or "")):
                continue
            names.append(name)
        return tuple(names)

    def _resolve(self, name: str) -> Any:
        record = self.state.reads.get(name)
        if record is not None and record.source == "caller":
            return SimpleNamespace(name=name, source="caller", skill_path=record.path,
                                   required_skills=[], related_skills=[], broken=False,
                                   to_prompt=lambda: record.prompt)
        if self.loader is None:
            raise SkillDependencyError("SKILL_PROVIDER_UNAVAILABLE", "No Skill source is configured.")
        resolve_required_skills(self.loader, [name])
        return self.loader.get_skill(name)

    def register_reference(self, name: str, prompt: str, *, expected_hash: str | None = None,
                           order: int | None = None, persist: bool = True) -> None:
        """Compatibility for an explicit host-provided reference, never system text."""
        revision = sha256(prompt.encode()).hexdigest()
        self._deferred_restore_records = [row for row in self._deferred_restore_records if row.get("name") != name]
        previous = self.state.reads.get(name)
        self.select([*self.state.selected, name])
        if previous is not None and previous.revision == revision and previous.prompt == prompt:
            return
        self._restore_diagnostics.pop(name, None)
        if expected_hash is not None and revision != expected_hash:
            self._restore_diagnostics[name] = self._restore_notice(
                name, {"sha256": expected_hash}, revision, "caller", "",
            )
        self.state.sequence = max(self.state.sequence + 1, order or 0)
        self.state.reads[name] = SkillRead(name, "caller", "", revision, prompt,
                                         order or self.state.sequence, "explicit")
        if persist and self.session_log is not None:
            self.session_log.append("skill/change", {"skills": self.log_records()})
            self.session_log.flush()

    def mark_explicit_restore(self, names: Iterable[str]) -> None:
        """Mark host-requested restores without changing the legacy restore hook."""
        if self._deferred_restore_records:
            self._deferred_restore_explicit = True
        else:
            self._explicit_restore_names = frozenset(names).intersection(self.state.reads)

    def restore_records(self, records: list[dict[str, Any]], *, explicit: bool = False) -> None:
        """Resolve current valid references atomically, without rewriting history.

        Historical hashes describe the original read. An upgrade may change
        the effective source or body; that relationship is ordinary metadata,
        not a reason to prevent the session from continuing.
        """
        recovered = False
        validation = self._reference_validation
        if not self._allow_partial_restore:
            validate_restore_records(records)
        if validation is not None and any(
            isinstance(error, SkillDependencyError) and error.code == "SKILL_VALIDATION_TIMEOUT"
            for error in validation.references.values()
        ):
            # Temporary I/O unavailability is not evidence that restoration
            # records are invalid. Retry against the next request's batch.
            self._deferred_restore_explicit = explicit
            self._deferred_restore_records = [dict(row) for row in records
                                             if isinstance(row, dict) and isinstance(row.get("name"), str)]
            return
        if self._allow_partial_restore:
            available = recover_available_records(
                records, validation.catalog if validation is not None else self.loader,
                refresh=validation is None,
            )
            if validation is not None:
                available = [row for row in available
                             if not isinstance(validation.references.get(row["name"]), SkillDependencyError)
                             and row["name"] in validation.references]
            recovered = available != records
            records = available
        validate_restore_records(records)
        if self.loader is not None and validation is None:
            self.loader.maybe_reload()
        restored: dict[str, SkillRead] = {}
        diagnostics: dict[str, str] = {}
        historical_bodies_verified = not recovered
        for record in sorted(records, key=lambda row: row["loadOrder"]):
            name = record["name"]
            if self.loader is not None:
                # A prior caller reference must not bypass current source and
                # required-dependency validity during session restoration.
                skill = (validation.resolve(name) if validation is not None
                         else resolve_required_skills(self.loader, [name])[-1])
                prompt, source, path = skill.to_prompt(), skill.source, str(skill.skill_path or "")
            elif isinstance(record.get("prompt"), str):
                # The old public tuple API supplies current host text when no
                # Loader exists. It is never a historical snapshot assertion.
                prompt, source, path = record["prompt"], "caller", ""
            else:
                raise SkillDependencyError("SKILL_PROVIDER_UNAVAILABLE", "No Skill source is configured.")
            revision = sha256(prompt.encode()).hexdigest()
            same_body = revision == record["sha256"]
            if same_body and any(end > len(prompt.splitlines())
                                 for _, end in record.get("deliveredRanges", ())):
                raise invalid_restore("deliveredRanges exceeds the verified source length")
            historical_bodies_verified = historical_bodies_verified and same_body
            changed = (not same_body
                       or ("source" in record and record["source"] != source)
                       or ("path" in record and record["path"] != path))
            if changed:
                diagnostics[name] = self._restore_notice(name, record, revision, source, path)
            restored[name] = SkillRead(
                name, source, path, revision, prompt, record["loadOrder"], "restored",
                () if changed else tuple(tuple(pair) for pair in record.get("deliveredRanges", ())),
                False if changed else record.get("deliveredComplete", True),
            )
        from .tools.skill_preload import build_active_skills_prompt
        suffix = (build_active_skills_prompt("", {name: item.prompt for name, item in restored.items()})
                  if historical_bodies_verified else "")
        self.state = SkillSessionState(reads=restored,
                                       sequence=max((item.order for item in restored.values()), default=0))
        self._restore_diagnostics = diagnostics
        self._restore_pending = tuple(restored)
        self._explicit_restore_names = frozenset(restored) if explicit else frozenset()
        self._restore_history_pending = bool(restored)
        self._restoring = ()
        self._restore_generation += 1
        self._deferred_restore_records = []
        if suffix:
            self._legacy_system_suffix = suffix
            self._legacy_system_suffixes = tuple(dict.fromkeys((*self._legacy_system_suffixes, suffix)))

    async def validate_history_restore(self, records: list[dict[str, Any]]) -> None:
        """Check an edit with the live session's recovery policy without changing its reads."""
        candidate = SkillRuntime(self.loader, allow_partial_restore=self._allow_partial_restore)
        await candidate.arestore_records(records)

    async def arestore_records(self, records: list[dict[str, Any]]) -> None:
        """Validate only sources in a worker; restore session facts on the caller."""
        if not self._allow_partial_restore:
            validate_restore_records(records)
        elif not isinstance(records, list):
            records = []
        names = tuple(dict.fromkeys(row["name"] for row in records
                                    if isinstance(row, dict) and isinstance(row.get("name"), str)))
        validation = (await self.loader.avalidate_references(names, timeout=self.validation_timeout_seconds,
                                                            allow_stale=False)
                      if self.loader is not None and names else SkillValidation({}, None))
        with self.reference_scope(validation):
            self.restore_records(records)

    def restore_deferred_records(self) -> None:
        if self._deferred_restore_records and self._reference_validation is not None:
            names = {row.get("name") for row in self._deferred_restore_records}
            current = self.state
            pending = self._restore_pending
            diagnostics = self._restore_diagnostics
            explicit_names = self._explicit_restore_names
            explicit = self._deferred_restore_explicit
            self.restore_records(self._deferred_restore_records)
            if explicit:
                self.mark_explicit_restore(names)
            if not self._deferred_restore_records:
                # Recovery must not roll back references selected/read while
                # source validation was unavailable, including caller text.
                preserved = {name: item for name, item in current.reads.items() if name not in names}
                used_orders = {item.order for item in preserved.values()}
                sequence = max(current.sequence, self.state.sequence)
                for name, item in self.state.reads.items():
                    if item.order in used_orders:
                        sequence += 1
                        item = replace(item, order=sequence)
                    used_orders.add(item.order)
                    preserved[name] = item
                self.state = SkillSessionState(preserved, current.selected, sequence)
                self._restore_pending = tuple(dict.fromkeys((
                    *(name for name in pending if name not in names), *self._restore_pending,
                )))
                self._explicit_restore_names |= explicit_names - names
                self._restore_diagnostics = {**{name: notice for name, notice in diagnostics.items() if name not in names},
                                             **self._restore_diagnostics}
                self._restoring = self._restore_pending

    @staticmethod
    def _restore_notice(name: str, historical: dict[str, Any], revision: str, source: str, path: str) -> str:
        return (f"Skill '{name}' used the current valid reference at session restoration: "
                f"historical sha256={historical['sha256']}; current sha256={revision}. "
                f"Historical source={historical.get('source', 'unspecified')} path={historical.get('path', 'unspecified')}; "
                f"current source={source} path={path}. Historical logs remain unchanged; "
                "the restored reference does not prove the historical source or version.")


    def _remember(self, skill: Any, prompt: str, reason: str, metadata: dict[str, Any]) -> None:
        self._deferred_restore_records = [row for row in self._deferred_restore_records if row.get("name") != skill.name]
        revision = sha256(prompt.encode()).hexdigest()
        old = self.state.reads.get(skill.name)
        ranges = set(old.delivered_ranges) if (old is not None and old.revision == revision
                  and old.source == skill.source and old.path == str(skill.skill_path or "")) else set()
        ranges.add((metadata["offset"], metadata["end_offset"]))
        coverage = {line for start, end in ranges for line in range(start, end)}
        self.state.sequence += 1
        self.state.reads[skill.name] = SkillRead(
            skill.name, skill.source, str(skill.skill_path or ""), revision,
            prompt, self.state.sequence, reason, tuple(sorted(ranges)),
            len(coverage) == metadata["total_lines"],
        )
        if self.session_log is not None:
            self.session_log.append("skill/change", {"skills": self.log_records()})
            self.session_log.flush()

    def log_records(self) -> list[dict[str, Any]]:
        return [read.log_record() for read in sorted(self.state.reads.values(), key=lambda r: r.order)]

    @property
    def read_facts(self) -> tuple[SkillRead, ...]:
        return tuple(self.state.reads.values())

    @property
    def selected_names(self) -> tuple[str, ...]:
        return self.state.selected

    @property
    def restoring_names(self) -> tuple[str, ...]:
        return self._restoring

    @property
    def explicit_restore_names(self) -> frozenset[str]:
        return self._explicit_restore_names

    @property
    def restore_diagnostics(self) -> dict[str, str]:
        return dict(self._restore_diagnostics)

    @property
    def legacy_system_suffix(self) -> str:
        return self._legacy_system_suffix

    @property
    def legacy_system_suffixes(self) -> tuple[str, ...]:
        """Keep previously verified history boundaries across later restores."""
        return self._legacy_system_suffixes

    def resolve_reference(self, name: str) -> SkillReferenceSnapshot:
        """Validate the effective source and return data without recording a read."""
        import json

        if self._reference_validation is not None:
            return self._reference_validation.resolve(name)
        if self.loader is not None:
            self.loader.maybe_reload()
        skill = self._resolve(name.strip())
        prompt = skill.to_prompt()
        if self.loader is not None:
            self.loader.verify_skill_source(skill)
        metadata = self._metadata(skill, prompt, offset=0, reason="tool")
        return SkillReferenceSnapshot(skill.name, skill.source, str(skill.skill_path or ""),
                                      metadata["revision"], prompt, json.dumps(metadata, ensure_ascii=False))

    def _caller_references(self, names: tuple[str, ...]) -> dict[str, SkillReferenceSnapshot]:
        references = {}
        for name in names:
            record = self.state.reads.get(name)
            if record is not None and record.source == "caller":
                metadata = self._metadata(self._resolve(name), record.prompt, offset=0, reason="tool")
                references[name] = SkillReferenceSnapshot(name, record.source, record.path, record.revision,
                                                          record.prompt, json.dumps(metadata, ensure_ascii=False))
        return references

    def validate_references(self, names: tuple[str, ...]) -> SkillValidation:
        callers = self._caller_references(names)
        source_names = tuple(name for name in names if name not in callers)
        result = (self.loader.validate_references(source_names) if self.loader is not None and source_names
                  else self._unvalidated_references(source_names))
        return SkillValidation({**result.references, **callers}, result.catalog, result.timed_out)

    async def avalidate_references(self, names: tuple[str, ...], *, allow_stale: bool = True) -> SkillValidation:
        callers = self._caller_references(names)
        source_names = tuple(name for name in names if name not in callers)
        result = (await self.loader.avalidate_references(source_names, timeout=self.validation_timeout_seconds,
                                                       allow_stale=allow_stale)
                  if self.loader is not None and source_names else self._unvalidated_references(source_names))
        return SkillValidation({**result.references, **callers}, result.catalog, result.timed_out)

    def _unvalidated_references(self, names: tuple[str, ...]) -> SkillValidation:
        error = SkillDependencyError("SKILL_PROVIDER_UNAVAILABLE", "No Skill source is configured.")
        return SkillValidation(dict.fromkeys(names, error), self.loader._catalog if self.loader else None)

    @contextmanager
    def reference_scope(self, validation: SkillValidation):
        """Reuse only source facts during synchronous projection, never across an await."""
        previous = self._reference_validation
        self._reference_validation = validation
        try:
            yield
        finally:
            self._reference_validation = previous

    def record_delivery(self, snapshot: SkillReferenceSnapshot, metadata: dict[str, Any], *, reason: str) -> None:
        """Record returned material; this says nothing about current visibility."""
        if reason != "restored" and not metadata.get("reused"):
            self._remember(snapshot, snapshot.prompt, reason, metadata)
        elif reason == "tool" and metadata.get("reused"):
            record = self.state.reads.get(snapshot.name)
            if (record is not None and record.revision == snapshot.revision
                    and record.source == snapshot.source and record.path == snapshot.path):
                self.state.sequence += 1
                self.state.reads[snapshot.name] = replace(record, order=self.state.sequence)
        self.turn_deliveries[snapshot.name] = dict(metadata)
        if metadata.get("complete"):
            self._restore_pending = tuple(name for name in self._restore_pending if name != snapshot.name)
            self._explicit_restore_names -= {snapshot.name}

    def record_request_delivery(self, snapshot: SkillReferenceSnapshot, metadata: dict[str, Any], *, reason: str) -> None:
        """Record a logged request while retaining retryable restoration work."""
        pending = self._restore_pending
        explicit_names = self._explicit_restore_names
        try:
            self.record_delivery(snapshot, metadata, reason=reason)
        finally:
            # A partial batch or failed provider call must not consume a
            # subset of the methods needed by the next retry.
            self._restore_pending = pending
            self._explicit_restore_names = explicit_names

    def prepare_request_confirmation(self, snapshots: tuple[SkillReferenceSnapshot, ...]) -> Callable[[], None]:
        """Confirm only the restored revisions actually used by this response."""
        generation = self._restore_generation

        def confirm() -> None:
            if generation != self._restore_generation:
                return
            confirmed = set()
            for snapshot in snapshots:
                current = self.state.reads.get(snapshot.name)
                if (current is not None and current.revision == snapshot.revision
                        and current.source == snapshot.source and current.path == snapshot.path):
                    confirmed.add(snapshot.name)
                    self.record_observation(snapshot, {"offset": 0, "end_offset": len(snapshot.prompt.splitlines())})
            self._restore_pending = tuple(name for name in self._restore_pending if name not in confirmed)
            self._explicit_restore_names -= confirmed

        return confirm

    def record_observation(self, snapshot: SkillReferenceSnapshot, metadata: dict[str, Any]) -> None:
        """Recover validated historical delivery facts without rewriting logs."""
        old = self.state.reads.get(snapshot.name)
        ranges = set(old.delivered_ranges) if (old and old.revision == snapshot.revision
                  and old.source == snapshot.source and old.path == snapshot.path) else set()
        pair = (metadata["offset"], metadata["end_offset"])
        if not 0 <= pair[0] < pair[1] or (old and old.delivered_complete and ranges):
            return
        covered = {line for start, end in ranges for line in range(start, end)}
        if set(range(*pair)) <= covered:
            return
        ranges.add(pair)
        self.state.sequence += 1
        self.state.reads[snapshot.name] = SkillRead(
            snapshot.name, snapshot.source, snapshot.path, snapshot.revision, snapshot.prompt,
            self.state.sequence, "history", tuple(sorted(ranges)),
            len({line for start, end in ranges for line in range(start, end)}) == len(snapshot.prompt.splitlines()),
        )

    def read(self, name: str, **kwargs: Any) -> ToolResult:
        """Standalone compatibility read; request state belongs to its Context."""
        return SkillReferenceContext(self).read(name, **kwargs)

    def _metadata(self, skill: Any, prompt: str, *, offset: int, reason: str) -> dict[str, Any]:
        metadata = {"name": skill.name, "source": skill.source, "path": str(skill.skill_path or ""),
                "revision": sha256(prompt.encode()).hexdigest(), "offset": offset, "end_offset": offset,
                "instruction_digest": getattr(skill, "instruction_digest", None),
                "skill_version": str((getattr(skill, "metadata", None) or {}).get("version", "")).strip(),
                "total_lines": len(prompt.splitlines()), "complete": False, "has_more": False,
                "required_skills": list(skill.required_skills or []),
                "related_skills": list(skill.related_skills or []), "reason": reason,
                "guidance": "Method reference only; required_skills must be read before their steps. This does not grant tools or permission."}
        dependencies = []
        for name in dict.fromkeys([*metadata["required_skills"], *metadata["related_skills"]]):
            related = self.loader.get_skill(name) if self.loader is not None else None
            description = str(getattr(related, "description", ""))
            dependencies.append({"name": name, "required": name in metadata["required_skills"],
                                 "description": description[:160] + ("… (list_skills for details)" if len(description) > 160 else ""),
                                 "source_available": related is not None and not related.broken})
        if dependencies:
            metadata["dependencies"] = dependencies
        return metadata



def prepare_auto_loaded_skills(
    skill_loader: SkillLoader,
    system_prompt: str,
    skill_names: list[str] | tuple[str, ...],
    *,
    include_disabled: bool = False,
    preloaded_skill_names: MutableSequence[str],
    preloaded_skill_hashes: MutableMapping[str, str],
    preloaded_skill_attributions: MutableMapping[str, Any] | None = None,
    prompt_builder: Callable[..., AutoLoadedSkillsPrompt] = build_auto_loaded_skills_prompt,
) -> tuple[AutoLoadedSkillsPrompt, set[str]]:
    """Legacy pure helper retained for external callers and historical tests.

    Default Agent, CLI, ACP and Tool Engine paths use SkillRuntime instead.
    This helper is not a supported way to inject Skill bodies into a run.
    """

    result = prompt_builder(
        skill_loader,
        system_prompt,
        skill_names,
        include_disabled=include_disabled,
    )
    unloaded_skill_names = apply_auto_loaded_skill_state(
        result,
        preloaded_skill_names=preloaded_skill_names,
        preloaded_skill_hashes=preloaded_skill_hashes,
        preloaded_skill_attributions=preloaded_skill_attributions,
    )
    return result, unloaded_skill_names


def apply_auto_loaded_skill_state(
    result: AutoLoadedSkillsPrompt,
    *,
    preloaded_skill_names: MutableSequence[str],
    preloaded_skill_hashes: MutableMapping[str, str],
    preloaded_skill_attributions: MutableMapping[str, Any] | None = None,
) -> set[str]:
    """Apply one preload result while preserving collection identities.

    Adapters retain warning, logging, prompt replacement, and host metadata
    decisions.  This helper only performs the shared state transition and
    returns names that were removed so each host can render them as before.
    """

    previous_skill_names = set(preloaded_skill_names)
    preloaded_skill_names[:] = result.loaded_names
    preloaded_skill_hashes.clear()
    preloaded_skill_hashes.update(result.loaded_skill_hashes)
    if preloaded_skill_attributions is not None:
        preloaded_skill_attributions.clear()
        preloaded_skill_attributions.update(
            {
                attribution.skill_name: attribution
                for attribution in result.loaded_attributions
            }
        )
    return previous_skill_names - set(result.loaded_names)


__all__ = ["SkillRuntime", "apply_auto_loaded_skill_state", "prepare_auto_loaded_skills"]
