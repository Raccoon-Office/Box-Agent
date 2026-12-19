"""Publish user Markdown files and bind their bodies to the native Skill reader."""

from __future__ import annotations

import asyncio
from collections.abc import Iterable
from concurrent.futures import Future, TimeoutError as ReadTimeout
from copy import copy
from dataclasses import replace
from hashlib import sha256
import json
import os
from pathlib import Path
import re
from stat import S_ISREG
from threading import BoundedSemaphore, Lock, Thread
from time import monotonic
from urllib.parse import unquote

from box_agent.skill_dependencies import SkillDependencyError
from box_agent.skill_state import SkillReferenceSnapshot
from box_agent.tools.skill_catalog_tool import ListSkillsTool
from box_agent.tools.skill_loader import source_identity
from box_agent.tools.skill_tool import GetSkillTool

from .attribution import UNVERSIONED, SkillVersion
from .models import valid_text, wall_clock_ns
from .records import (
    HASHED_VERSION_CHARS, MAX_ITEMS, MAX_ITEM_CHARS, VERSION_FOLDER_CHARS, LocalRecords, atomic_write,
    file_key, ranked_observations, recorded_version, version_folder,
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
    # The full digest identifies an installation in the records (market_origins).
    return sha256(str(skill.skill_path.absolute()).encode()).hexdigest()


# Folder names stay short so copies fit within the Windows MAX_PATH.
ORIGIN_FOLDER_CHARS = 16
_ORIGIN_FOLDER = re.compile(r"[0-9a-f]{%d}" % ORIGIN_FOLDER_CHARS)
_VERSION_FOLDER = re.compile(r"v-[\w.%%~-]{1,%d}|h-[0-9a-f]{%d}"
                             % (VERSION_FOLDER_CHARS - 2, HASHED_VERSION_CHARS))
# Copies published before the folders were shortened.
_LEGACY_ORIGIN_FOLDER = re.compile(r"[0-9a-f]{64}")
_LEGACY_VERSION_FOLDER = re.compile(r"v-[\w.%~-]+|h-[0-9a-f]{64}")


def origin_folder(origin: str) -> str:
    return origin[:ORIGIN_FOLDER_CHARS]


def _current_folders(origin: str, version: str) -> tuple[str, str] | None:
    """Map a legacy copy's folders to the current layout, or None if not ours."""
    if _ORIGIN_FOLDER.fullmatch(origin) or _LEGACY_ORIGIN_FOLDER.fullmatch(origin):
        origin = origin_folder(origin)
    else:
        return None
    if _VERSION_FOLDER.fullmatch(version):
        return origin, version
    if not _LEGACY_VERSION_FOLDER.fullmatch(version):
        return None
    if version.startswith("h-"):
        # Legacy hashed folders held the full digest of an over-long version.
        return origin, "h-" + version[2:2 + HASHED_VERSION_CHARS]
    return origin, version_folder(unquote(version[2:]))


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
        self.root = root
        self.records = LocalRecords(root.parent / "records")

    def path(self, skill, version: str) -> Path:
        return (self.root / file_key(skill.name) / origin_folder(_origin(skill))
                / version_folder(version) / "SKILL.md")

    def _copies(self, key: str) -> set[Path]:
        """Called under the Skill lock. Moves legacy copies into the current layout."""
        folder = self.root / key
        if folder.is_symlink():
            return set()
        copies = set()
        # Only the generated origin/version pair belongs to this publisher.
        for path in folder.glob("*/*/SKILL.md"):
            if path.parent.is_symlink() or path.parent.parent.is_symlink():
                continue
            names = _current_folders(path.parent.parent.name, path.parent.name)
            if names is None:
                continue
            target = folder / names[0] / names[1] / "SKILL.md"
            if target != path:
                target = self._migrate(path, target)
            if target is not None:
                copies.add(target)
        return copies

    @staticmethod
    def _migrate(legacy: Path, target: Path) -> Path | None:
        # A copy is derived from the JSON records, so a failed move only drops
        # it: never leave withdrawn advice where a reader could still find it.
        try:
            if not target.exists():
                target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                os.replace(legacy, target)
        except OSError:
            pass
        legacy.unlink(missing_ok=True)
        for directory in (legacy.parent, legacy.parent.parent):
            try:
                directory.rmdir()
            except OSError:
                break
        return target if target.is_file() else None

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


class OptionalSkillReader:
    """Bound optional filesystem reads without occupying a session worker."""

    def __init__(self):
        self._reading = Lock()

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

    async def read_optional(self, operation, timeout):
        result = self._start_read(operation, timeout)
        if result is None:
            return None
        try:
            return await asyncio.wait_for(asyncio.wrap_future(result), timeout)
        except (asyncio.TimeoutError, OSError):
            return None


class UserSkillLoader(OptionalSkillReader):
    """Delegate access policy and resource paths to the source catalog. Only the body is user-local."""

    def __init__(self, source, documents, settings):
        super().__init__()
        self.source, self.documents, self.settings = source, documents, settings
        self._views = {}

    def __getattr__(self, name):
        return getattr(self.source, name)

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
            views.update(await self.read_optional(self._load_views, self.source.validation_timeout_seconds) or {})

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
            projected = await self.read_optional(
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
