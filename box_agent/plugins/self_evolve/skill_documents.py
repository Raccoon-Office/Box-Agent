"""Publish user Markdown files and bind their bodies to the native Skill reader."""

from __future__ import annotations

import asyncio
from collections.abc import Iterable
from concurrent.futures import Future, TimeoutError as ReadTimeout
from copy import copy
from dataclasses import replace
from hashlib import sha256
import json
from pathlib import Path
import re
from stat import S_ISREG
from threading import BoundedSemaphore, Lock, Thread
from time import monotonic

from box_agent.skill_dependencies import SkillDependencyError
from box_agent.skill_state import SkillReferenceSnapshot
from box_agent.tools.skill_catalog_tool import ListSkillsTool
from box_agent.tools.skill_loader import source_identity
from box_agent.tools.skill_tool import GetSkillTool

from .attribution import UNVERSIONED, SkillVersion
from .models import valid_text, wall_clock_ns
from .records import (
    MAX_ITEMS, MAX_ITEM_CHARS, LocalRecords, atomic_write, file_key, ranked_observations,
    recorded_version, storage_path, version_folder,
)

BEGIN = "<!-- box-agent:self-evolve:begin -->"
END = "<!-- box-agent:self-evolve:end -->"
NOTICE = "以下经验来自以往操作，请结合当前任务和已有的工具反馈，判断哪些做法可以沿用。"
BLOCK_HEADER = "\n\n" + BEGIN + "\n## 操作经验\n\n" + NOTICE + "\n\n"
BLOCK_FOOTER = END + "\n"
MAX_BLOCK_CHARS = 800
# Stuck optional reads must not occupy session-log threads or hold up exit.
_READ_SLOTS = BoundedSemaphore(4)


def markdown_parts(text: str) -> tuple[str, str]:
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    head = re.match(r"\A---\n.*?\n---\n", text, re.DOTALL)
    if not head:
        raise ValueError("missing Skill frontmatter")
    return head.group(), text[head.end():]


def source_parts(text: str) -> tuple[str, str]:
    head, body = markdown_parts(text)
    if body.rstrip().endswith(END):
        start = body.rfind("\n\n" + BEGIN + "\n## 操作经验\n")
        if start >= 0:
            body = body[:start]
    return head, body


def _resolve_version(skill, *, read_marker=True, sampled=None) -> tuple[str | None, bool]:
    """Return the candidate revision and whether the market confirmed it."""
    # Read only the selected market Skill's optional metadata, off the foreground path.
    marker = skill._market_marker
    if marker is not None and not read_marker and skill.version:
        # On timeout the frontmatter cannot establish a market version.
        return None, False
    if read_marker and marker is not None:
        try:
            info = marker.lstat()
        except FileNotFoundError:
            pass
        except OSError:
            return None, False
        else:
            if not S_ISREG(info.st_mode) or info.st_size > 64 * 1024:
                return None, False
            try:
                data = json.loads(marker.read_text(encoding="utf-8"))
                after = marker.lstat()
            except (OSError, ValueError, RecursionError):
                return None, False
            # The market installer can replace the package between native
            # validation and this optional read. Never pair A's body with B's ID.
            if (not skill._source_identity or source_identity(skill.skill_path) != skill._source_identity
                    or (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size)
                    != (after.st_dev, after.st_ino, after.st_mtime_ns, after.st_size)
                    or (sampled and info.st_mtime_ns > sampled[0])):
                return None, False
            if isinstance(data, dict) and data.get("source") == "hub":
                if valid_text(data.get("versionId"), 120):
                    return data["versionId"], True
                return None, False
    return (skill.version if valid_text(skill.version, 120) else UNVERSIONED), False


def skill_version(skill, *, read_marker=True, sampled=None) -> str | None:
    return _resolve_version(skill, read_marker=read_marker, sampled=sampled)[0]


def _origin(skill) -> str:
    return sha256(str(skill.skill_path.absolute()).encode()).hexdigest()


def _experience_block(items: Iterable[str]) -> str:
    remaining = MAX_BLOCK_CHARS - len(BLOCK_HEADER) - len(BLOCK_FOOTER)
    selected = []
    for item in items:
        item = item.strip().replace(BEGIN, "&lt;" + BEGIN[1:]).replace(END, "&lt;" + END[1:])
        # Never cut a condition, parameter or negation to fit the available space.
        if not item or len(item) > MAX_ITEM_CHARS or len(item.splitlines()) > 1:
            continue
        line = f"- {item}\n"
        if len(line) > remaining or line in selected:
            continue
        selected.append(line)
        remaining -= len(line)
        if len(selected) == MAX_ITEMS:
            break
    if not selected:
        return ""
    return BLOCK_HEADER + "".join(selected) + BLOCK_FOOTER


def render_document(head: str, body: str, rows: list[dict]) -> bytes:
    block = _experience_block(row["scenario"] + row["content"] for row in rows)
    return (head + body + block).encode()


def _published_experience(body: str) -> str:
    # Read-only sessions can still encounter copies published with the old limits.
    _, marker, block = body.rstrip().rpartition(BLOCK_HEADER)
    if not marker or not block.endswith(END):
        return ""
    items = block.removesuffix(END).removeprefix("- ").split("\n- ")
    return _experience_block(items)


class SkillDocuments:
    def __init__(self, root: Path):
        self.root = storage_path(root)
        self.records = LocalRecords(root.parent / "records")

    def path(self, skill, version: str) -> Path:
        return self.root / file_key(skill.name) / _origin(skill) / version_folder(version) / "SKILL.md"

    def _copies(self, key: str) -> set[Path]:
        folder = self.root / key
        if folder.is_symlink():
            return set()
        # Only the generated origin/version pair belongs to this publisher.
        return {p for p in folder.glob("*/*/SKILL.md")
                if re.fullmatch(r"[0-9a-f]{64}", p.parent.parent.name)
                and re.fullmatch(r"v-[\w.%~-]+|(?:h-)?[0-9a-f]{64}", p.parent.name)
                and not p.parent.is_symlink() and not p.parent.parent.is_symlink()}

    def select_version(self, skill, version, *, learn, sampled=None, market=False):
        key = file_key(skill.name)
        path = self.records.path(skill.name)
        if not learn and not (self.root / key).is_dir() and not path.is_file():
            return version, 0
        with self.records.locked(path) as fd:
            copies = self._copies(key)
            if not market and copies and all(p.parent.name == version_folder(version) for p in copies):
                generation, reset = self.records.copy_epoch(fd)
                if sampled is not None:
                    if sampled[0] <= reset:
                        return None, None
                    self.records.copy_seen_at(fd, sampled[1])
                return version, generation
            doc = self.records.load(skill.name)
            selected = self.records.select_version(doc, version, copies, sampled, lock_fd=fd,
                                                   origin=_origin(skill), market=market)
            return selected, doc.get("base_generation", 0)

    def sync(self, loader, records, store, skills: set[str] | None = None, live=True, sampled=None) -> int:
        """Only a fresh catalog can change a known version during synchronization."""
        paths = (records.paths() if skills is None else [records.path(name) for name in sorted(skills)])
        invalidated = store.invalidated_fact_ids()
        changed = 0
        first_error = None
        for path in paths:
            if path.parent.name != "skills":
                continue
            try:
                with records.locked(path) as fd:
                    doc = records.load_for_sync(path)
                    copies = self._copies(path.stem)
                    changed += self._sync_skill(loader, doc, copies, invalidated, live, sampled, fd)
            except (OSError, ValueError, KeyError, TypeError, IndexError) as error:
                if first_error is None:
                    first_error = error
        if first_error is not None:
            raise first_error
        return changed

    def _sync_skill(self, loader, doc, copies, invalidated, live, sampled, lock_fd):
        origin = loader.get_skill(doc["skill"]) if loader else None
        current = None
        if origin and not origin.broken and origin.skill_path and origin._source_markdown:
            source = source_parts(origin._source_markdown)
            revision, market = _resolve_version(origin, sampled=sampled)
            if revision is None:
                return 0
            if revision == UNVERSIONED:
                revision = recorded_version(doc) or revision
            if live or not doc.get("base_revision"):
                # A stale catalog read leaves the newer recorded version alone.
                selected = self.records.select_version(doc, revision, copies, sampled if live else None,
                                                       lock_fd=lock_fd, origin=_origin(origin), market=market)
                if selected is None:
                    return 0
            if doc.get("base_revision") == revision:
                current = self.path(origin, revision)
                copies.add(current)
        version = recorded_version(doc)
        if not version:
            return 0
        epoch = doc.get("base_generation", 0), doc.get("generation_started_ns", 0)
        if copies and self.records.copy_epoch(lock_fd) != epoch:
            self.records.copy_epoch(lock_fd, epoch)
        rows = ranked_observations(doc, SkillVersion(doc["skill"], version), invalidated)
        changed = 0
        for path in copies:
            if path.parent.name != version_folder(version):
                continue
            head, body = source if path == current else source_parts(path.read_text(encoding="utf-8"))
            data = render_document(head, body, rows)
            try:
                if path.read_bytes() == data:
                    continue
            except FileNotFoundError:
                if not rows:
                    continue
            atomic_write(path, data)
            changed += 1
        return changed


class UserSkillLoader:
    """Delegate access policy and resource paths to the source catalog. Only the body is user-local."""

    def __init__(self, source, documents, settings):
        self.source, self.documents, self.settings = source, documents, settings
        self._views = {}
        self._reading = Lock()

    def __getattr__(self, name):
        return getattr(self.source, name)

    def _start_read(self, operation, timeout):
        """Allow one read per loader. Only the caller can publish a timely result."""
        if timeout <= 0 or not self._reading.acquire(blocking=False):
            return None
        if not _READ_SLOTS.acquire(blocking=False):
            self._reading.release()
            return None
        result = Future()

        def release(_):
            _READ_SLOTS.release()
            self._reading.release()

        result.add_done_callback(release)

        def read():
            try:
                if result.set_running_or_notify_cancel():
                    result.set_result(operation())
            except BaseException as error:
                result.set_exception(error)

        try:
            Thread(target=read, name="self-evolve-read", daemon=True).start()
        except RuntimeError:
            result.cancel()
            return None
        return result

    async def _read(self, operation, timeout):
        result = self._start_read(operation, timeout)
        if result is None:
            return None
        try:
            return await asyncio.wait_for(asyncio.wrap_future(result), timeout)
        except (asyncio.TimeoutError, OSError):
            return None

    def _document(self, skill, use_experience, *, validated=False, sampled=None):
        generation = None
        if skill is None or skill.broken or not skill.skill_path or not skill._source_markdown:
            return skill, None, generation
        # The synchronous fallback after a timeout must never start another file read.
        version, market = _resolve_version(skill, read_marker=use_experience is not None, sampled=sampled)
        if version is None:
            return skill, None, generation
        try:
            if validated:
                version, generation = self.documents.select_version(
                    skill, version, learn=self.settings().learn, sampled=sampled, market=market,
                )
                if version is None:
                    return skill, None, generation
            elif use_experience and version == UNVERSIONED:
                version = recorded_version(self.documents.records.load(skill.name)) or version
            if not use_experience:
                return skill, version, generation
            text = self.documents.path(skill, version).read_text(encoding="utf-8")
            _, private_body = markdown_parts(text)
        except (OSError, ValueError, KeyError, TypeError):
            return skill, version, generation
        # Only append the bounded experience. Keep the exact native body and
        # paths that passed validation, even if the installation has changed.
        block = _published_experience(private_body)
        return replace(skill, content=(skill.content + block).strip()), version, generation

    def _load_views(self):
        views = {}
        for name in self.source.list_skills():
            if (self.documents.root / file_key(name)).is_dir():
                original = self.source.get_skill(name)
                # This catalog may be stale. Only fresh validation can reset a Skill.
                projected, _, _ = self._document(original, True)
                if original and projected:
                    views[name] = (original, projected)
        return views

    async def refresh(self) -> None:
        # Selection runs synchronously on the event loop. Discard old advice
        # when a refresh stalls, including after a withdrawal.
        views = self._views = {}
        if self.settings().use_experience:
            views.update(await self._read(self._load_views, self.source.validation_timeout_seconds) or {})

    def get_skill(self, name, *, include_disabled=False):
        original = self.source.get_skill(name, include_disabled=include_disabled)
        cached = self._views.get(name)
        if (self.settings().use_experience and original and cached and cached[0].skill_path == original.skill_path
                and cached[0].version == original.version and cached[0].instruction_digest == original.instruction_digest):
            return replace(original, content=cached[1].content)
        return original

    def _project(self, validation, use_experience=None, sampled=None):
        views = {}
        references = dict(validation.references)
        for name, ref in references.items():
            if not isinstance(ref, SkillReferenceSnapshot):
                continue
            original = validation.catalog.get_skill(name)
            skill, version, generation = self._document(
                original, use_experience, validated=use_experience is not None, sampled=sampled,
            )
            if original is not None:
                views[name] = (original, skill)
            metadata = json.loads(ref.metadata_json)
            if version is None:
                metadata["base_generation"] = None
                references[name] = replace(ref, metadata_json=json.dumps(metadata, ensure_ascii=False))
                continue
            prompt = skill.to_prompt()
            revision = sha256(prompt.encode()).hexdigest()
            metadata.update(base_revision=version, base_generation=generation,
                            revision=revision, total_lines=len(prompt.splitlines()))
            references[name] = replace(ref, prompt=prompt, revision=revision,
                                       metadata_json=json.dumps(metadata, ensure_ascii=False))
        return replace(validation, references=references), views

    def _finish(self, native, views, projected):
        # A refresh (including withdrawal) supersedes any read in progress.
        if views is not self._views:
            projected = None
        # Even without the optional copy, keep the verified source revision
        # for learning. Never replace a native error with a cached document.
        result, updates = projected or self._project(native)
        views.update(updates)
        return result

    def _with_documents(self, validation, sampled=None):
        settings = self.settings()
        if validation.catalog is None or not (settings.learn or settings.use_experience):
            return validation
        views, projected = self._views, None
        if not validation.timed_out:
            timeout = self.source.validation_timeout_seconds
            job = self._start_read(lambda: self._project(validation, settings.use_experience, sampled), timeout)
            if job is not None:
                try:
                    projected = job.result(timeout)
                except (ReadTimeout, OSError):
                    pass
        return self._finish(validation, views, projected)

    def loaded_references(self, names):
        # Native snapshots alone cannot represent private advice or its withdrawal.
        settings = self.settings()
        if names and (settings.learn or settings.use_experience):
            return None
        return self.source.loaded_references(names)

    def validate_references(self, names):
        started = wall_clock_ns()
        native = self.source.validate_references(names)
        return self._with_documents(native, (started, wall_clock_ns()))

    async def avalidate_references(self, names, **kwargs):
        timeout = kwargs.get("timeout")
        deadline = monotonic() + (self.source.validation_timeout_seconds if timeout is None else timeout)
        started = wall_clock_ns()
        native = await self.source.avalidate_references(names, **kwargs)
        settings = self.settings()
        # A same-size rewrite can keep the file timestamp. Native validation
        # marks the catalog for reload on a digest mismatch. Use the remaining
        # budget for one fresh validation, never a cached or mixed revision.
        remaining = deadline - monotonic()
        if ((settings.learn or settings.use_experience) and not native.timed_out and remaining > 0
                and any(isinstance(ref, SkillDependencyError) and ref.code == "SKILL_SOURCE_CHANGED"
                        for ref in native.references.values())):
            started = wall_clock_ns()
            native = await self.source.avalidate_references(
                names, **{**kwargs, "timeout": remaining, "allow_stale": False},
            )
        sampled = (started, wall_clock_ns())
        if (not (settings.learn or settings.use_experience) or native.catalog is None
                or not any(isinstance(ref, SkillReferenceSnapshot) for ref in native.references.values())):
            return native
        views, projected = self._views, None
        if not native.timed_out:
            projected = await self._read(
                lambda: self._project(native, settings.use_experience, sampled), deadline - monotonic(),
            )
        return self._finish(native, views, projected)


def session_skill_tools(tools):
    # The host may reuse its tools across sessions. Make session-owned copies
    # before the first turn pins their identities in the model's tool catalog.
    return [copy(tool) if isinstance(tool, (GetSkillTool, ListSkillsTool)) else tool for tool in tools]


async def bind_documents(resources, documents, settings, *, agent=None) -> UserSkillLoader | None:
    """Bind at session construction or on the first opted-in turn of an existing session."""
    native_runtime = agent.skill_runtime if agent is not None else resources.state.get("skill_runtime")
    source = native_runtime.loader if native_runtime is not None else resources.skill_loader
    if source is None:
        return
    loader = UserSkillLoader(source, documents, settings)
    await loader.refresh()

    for tool in resources.tools:
        if isinstance(tool, (GetSkillTool, ListSkillsTool)):
            tool.skill_loader = loader
    resources.skill_loader = resources.state["skill_loader"] = loader
    if native_runtime is not None:
        runtime = copy(native_runtime)
        runtime.loader = loader
        runtime.session_log = resources.context.host.session_log
        resources.state["skill_runtime"] = runtime
        if agent is not None:
            agent.skill_runtime = runtime
        projection = resources.state.get("session_projection")
        if projection is not None:
            await runtime.arestore_records(projection.skills)
    return loader
