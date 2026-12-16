"""Publish user Markdown files and bind their bodies to the native Skill reader."""

from __future__ import annotations

from collections.abc import Iterable
from copy import copy
from dataclasses import replace
from hashlib import sha256
import json
from pathlib import Path
import re
from threading import RLock

from box_agent.session_log import run_session_io
from box_agent.skill_state import SkillReferenceSnapshot
from box_agent.tools.skill_catalog_tool import ListSkillsTool
from box_agent.tools.skill_tool import GetSkillTool

from .attribution import SkillVersion
from .records import atomic_write, file_key, ranked_observations

BEGIN = "<!-- box-agent:self-evolve:begin -->"
END = "<!-- box-agent:self-evolve:end -->"
NOTICE = "以下经验来自以往操作，请结合当前任务和已有的工具反馈，判断哪些做法可以沿用。"
BLOCK_HEADER = "\n\n" + BEGIN + "\n## 操作经验\n\n" + NOTICE + "\n\n"
BLOCK_FOOTER = END + "\n"
MAX_ITEMS = 10
MAX_ITEM_CHARS = 100
MAX_BLOCK_CHARS = 800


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


def body_revision(body: str) -> str:
    return sha256(body.strip().encode()).hexdigest()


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


def _bounded_body(body: str) -> str:
    # Read-only sessions can still encounter copies published with the old limits.
    original, marker, block = body.rstrip().rpartition(BLOCK_HEADER)
    if not marker or not block.endswith(END):
        return body
    items = block.removesuffix(END).removeprefix("- ").split("\n- ")
    return original + _experience_block(items)


class SkillDocuments:
    def __init__(self, root: Path):
        self.root = root

    def path(self, skill, version: str) -> Path:
        origin = sha256(str(skill.skill_path.resolve()).encode()).hexdigest()
        return self.root / file_key(skill.name) / origin / version / "SKILL.md"

    def sync(self, loader, records, store, skills: set[str] | None = None) -> int:
        """Publish changed Skills after a QA, or reconcile all copies on a lifecycle sweep."""
        if skills is None:
            paths = {p.stem: p for p in records.paths() if p.parent.name == "skills"}
            copies = {}
            for path in self.root.glob("*/*/*/SKILL.md"):
                copies.setdefault(path.parents[2].name, set()).add(path)
        else:
            paths = {file_key(name): records.path(name) for name in skills}
            copies = {key: set((self.root / key).glob("*/*/SKILL.md")) for key in paths}
        if not paths and not copies:
            return 0
        if loader is not None:
            loader.maybe_reload()
        barriers = store.barriers()
        changed = 0
        first_error = None
        for key in sorted(paths.keys() | copies.keys()):
            try:
                doc = json.loads(paths[key].read_bytes()) if key in paths else None
                changed += self._sync_skill(loader, doc, copies.get(key, set()), barriers)
            except (OSError, ValueError, KeyError, TypeError, IndexError) as error:
                # A failed Skill retains its last publication. Other documents
                # can still advance; lifecycle callers must see an incomplete sweep.
                if first_error is None:
                    first_error = error
        if first_error is not None:
            raise first_error
        return changed

    def _sync_skill(self, loader, doc, copies, barriers):
        name = doc["skill"] if doc is not None else None
        origin = loader.get_skill(name) if name and loader is not None else None
        versions = {}

        def publish(path, head, body, version):
            if version not in versions:
                versions[version] = ranked_observations(doc, SkillVersion(name, version), barriers) if doc else []
            rows = versions[version]
            data = render_document(head, body, rows)
            try:
                if path.read_bytes() == data:
                    return 0
            except FileNotFoundError:
                if not rows:
                    return 0
            atomic_write(path, data)
            return 1

        changed = 0
        if origin and not origin.broken and origin.skill_path:
            head, body = source_parts(origin.skill_path.read_text(encoding="utf-8"))
            version = body_revision(body)
            path = self.path(origin, version)
            changed += publish(path, head, body, version)
            copies.discard(path)
        for path in copies:
            head, body = source_parts(path.read_text(encoding="utf-8"))
            changed += publish(path, head, body, path.parent.name)
        return changed


class UserSkillLoader:
    """Delegate access policy and resource paths to the source catalog. Only the body is user-local."""

    def __init__(self, source, documents, settings):
        self.source, self.documents, self.settings = source, documents, settings
        self._views = {}
        self._lock = RLock()

    def __getattr__(self, name):
        return getattr(self.source, name)

    def _document(self, skill):
        settings = self.settings()
        if skill is None or skill.broken or not skill.skill_path or not (settings.learn or settings.use_experience):
            return skill, None
        try:
            _, body = source_parts(skill.skill_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, ValueError):
            # The catalog still owns source availability and its native diagnostics.
            return skill, None
        version = body_revision(body)
        if not settings.use_experience:
            # Learning from the native body still needs its pre-expansion revision.
            return skill, version
        try:
            text = self.documents.path(skill, version).read_text(encoding="utf-8")
            _, private_body = markdown_parts(text)
        except (OSError, UnicodeError, ValueError):
            private_body = body
        # Parse the private Markdown body only. Source metadata and trusted
        # scripts continue to come from the original loader and installation.
        content = self.source._process_skill_paths(private_body, skill.skill_path.parent)
        return replace(skill, content=_bounded_body(content).strip()), version

    def refresh(self) -> None:
        # Metadata and synchronous selection call get_skill on the event loop.
        # Publish a complete in-memory view there; native tool validation still
        # reads the physical Markdown on its I/O worker.
        with self._lock:
            if not self.settings().use_experience:
                self._views = {}
                return
            views = {}
            for name in self.source.list_skills():
                if (self.documents.root / file_key(name)).is_dir():
                    original = self.source.get_skill(name)
                    projected, _ = self._document(original)
                    if original and projected:
                        views[name] = (original, projected)
            self._views = views

    def get_skill(self, name, *, include_disabled=False):
        original = self.source.get_skill(name, include_disabled=include_disabled)
        cached = self._views.get(name)
        if (self.settings().use_experience and original and cached and cached[0].skill_path == original.skill_path
                and cached[0].instruction_digest == original.instruction_digest):
            return replace(original, content=cached[1].content)
        return original

    def _with_documents(self, validation):
        if validation.catalog is None:
            return validation
        references = dict(validation.references)
        for name, ref in references.items():
            if not isinstance(ref, SkillReferenceSnapshot):
                continue
            original = validation.catalog.get_skill(name)
            with self._lock:
                skill, version = self._document(original)
                if version and self.settings().use_experience:
                    self._views[name] = (original, skill)
            if version is None:
                continue
            prompt = skill.to_prompt()
            revision = sha256(prompt.encode()).hexdigest()
            metadata = json.loads(ref.metadata_json)
            metadata.update(base_revision=version, revision=revision, total_lines=len(prompt.splitlines()))
            references[name] = replace(ref, prompt=prompt, revision=revision,
                                       metadata_json=json.dumps(metadata, ensure_ascii=False))
        return replace(validation, references=references)

    def validate_references(self, names):
        return self._with_documents(self.source.validate_references(names))

    async def avalidate_references(self, names, **kwargs):
        native = await self.source.avalidate_references(names, **kwargs)
        settings = self.settings()
        if not (settings.learn or settings.use_experience):
            return native
        return await run_session_io(self._with_documents, native)


async def bind_documents(resources, documents, settings, *, agent=None) -> UserSkillLoader | None:
    """Bind at session construction or on the first opted-in turn of an existing session."""
    native_runtime = agent.skill_runtime if agent is not None else resources.state.get("skill_runtime")
    source = native_runtime.loader if native_runtime is not None else resources.skill_loader
    if source is None:
        return
    loader = UserSkillLoader(source, documents, settings)
    await run_session_io(loader.refresh)

    def bind_tool(tool):
        if isinstance(tool, (GetSkillTool, ListSkillsTool)):
            tool = copy(tool)
            tool.skill_loader = loader
        return tool

    if agent is None:
        resources.tools = [bind_tool(tool) for tool in resources.tools]
    else:
        # The host's tools and loader may be shared by unrelated ACP sessions.
        for name, tool in agent.tools.items():
            if isinstance(tool, (GetSkillTool, ListSkillsTool)):
                agent.tools[name] = bind_tool(tool)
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
