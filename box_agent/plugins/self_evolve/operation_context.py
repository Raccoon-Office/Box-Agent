"""Session-owned Skill recall state with durable trigger and delivery provenance."""

import asyncio
from dataclasses import asdict
from hashlib import sha256

from box_agent.skill_context import read_reference
from box_agent.tools.base import ToolResult
from box_agent.tools.engine.call_contracts import ToolCallRecord
from box_agent.tools.skill_tool import GetSkillTool

from .attribution import SkillVersion
from .models import EvidenceRejected
from .recall import matches_skill
from .skill_usage import SKILL_TOOLS, SkillUsage, SkillUse


def experience_section(rows: list[dict]) -> tuple[str, list[dict]]:
    items = []
    included = []
    for row in sorted(rows, key=lambda r: (-len(set(r['fact_ids'])), r['observation_id'])):
        items.append(f"- {row['scenario']}{row['content']}")
        included.append({'observation_id': row['observation_id'], 'revision': row['revision']})
    section = (
        '\n\n## 操作经验\n\n'
        '以下经验来自以往操作，请结合当前任务和已有的工具反馈，判断哪些做法可以沿用。\n\n'
        + '\n'.join(items)
        if items else ''
    )
    return section, included


class OperationContext:
    def __init__(self, runtime, log):
        self.runtime, self.log = runtime, log
        self.usage = SkillUsage(log.path)
        self.position = 0
        self.request_sequence = None
        self.pending: dict[tuple[int, SkillVersion], SkillUse] = {}
        self.matches: dict[SkillVersion, set[str]] = {}
        self.rows: dict[str, dict] = {}
        self.tool_sections: dict[str, dict] = {}
        self.needs_refresh = True
        self.generation = 0

    def enabled(self) -> bool:
        runtime = self.runtime
        return (runtime.enabled() and runtime.recall is not None
                and runtime.config.enable_operation_experience_recall
                and runtime.config.mode in ('assist', 'shadow') and not runtime.store.pending_forget())

    def append(self, kind: str, **data) -> None:
        self.log.append(kind, {'scope': self.runtime.scope.__dict__, **data}, ignorable=True)

    def observe(self, event: dict, selected: tuple[str, ...]) -> list[SkillUse]:
        data = event['data']
        if data.get('scope') == self.runtime.scope.__dict__:
            if event['type'] == 'experience/skill_use' and 'tool_call_id' in data:
                # This successful read was handled between execution and history commit.
                self.usage.calls.pop(data['tool_call_id'], None)
            elif event['type'] == 'experience/skill_recall' and 'section' in data:
                section = data['section']
                if data['use'].get('revision') != section['revision']:
                    # Keep the suffix digest so historical unversioned advice can be stripped.
                    section = {**section, 'revision': None}
                self.tool_sections[data['tool_call_id']] = section
        return self.usage.observe(event, selected=selected)

    async def restore(self) -> None:
        end = self.log.event_count
        owned = False
        recorded = set()
        recovered = {}
        while self.position < end:
            page = self.log.event_page(self.position, limit=min(256, end - self.position))
            for event in page:
                kind, data = event['type'], event['data']
                if kind == 'experience/subjects':
                    owned = data.get('scope') == self.runtime.scope.__dict__
                    if not owned:
                        self.pending.clear()
                        self.matches.clear()
                        self.tool_sections.clear()
                        recorded.clear()
                        recovered.clear()
                        self.usage = SkillUsage(self.log.path)
                elif data.get('scope') == self.runtime.scope.__dict__:
                    if kind == 'experience/skill_use':
                        use = SkillUse(**data['use'])
                        key = (use.sequence, use.skill)
                        recorded.add(key)
                        self.pending[key] = use
                    elif kind == 'experience/skill_recall':
                        use = SkillUse(**data['use'])
                        self.pending.pop((use.sequence, use.skill), None)
                        self.matches = {k: v for k, v in self.matches.items() if k.name != use.name}
                        if use.revision:
                            self.matches[use.skill] = {row['observation_id'] for row in data['observations']}
                if kind in ('user/message', 'turn/end'):
                    self.usage.observe(event, selected=None)
                elif owned:
                    for use in self.observe(event, selected=()):
                        if use.kind != 'host_selection':
                            recovered[(use.sequence, use.skill)] = use
            self.position += len(page)
        for key, use in recovered.items():
            if key not in recorded:
                self.pending[key] = use
                self.append('experience/skill_use', use=asdict(use), recovered=True)
        if self.matches and self.enabled():
            await self.refresh()
            self.append('experience/skill_context_restored', observations=[
                self.reference(row) for row in self.rows.values()])
        self.log.flush()

    def scan(self, selected: tuple[str, ...], *, dispatched: tuple[SkillVersion, ...] = ()) -> None:
        end = self.log.event_count
        changed = False
        while self.position < end:
            page = self.log.event_page(self.position, limit=min(128, end - self.position))
            for event in page:
                data = event['data']
                if event['type'] == 'request/context' and type(data.get('step')) is int and 'turn' in data:
                    self.request_sequence = event['seq']
                for use in self.observe(event, selected):
                    if use.kind == 'host_selection' and use.skill not in dispatched:
                        continue
                    key = (use.sequence, use.skill)
                    if key not in self.pending:
                        self.pending[key] = use
                        self.append('experience/skill_use', use=asdict(use))
                        changed = True
            self.position += len(page)
        if changed:
            self.log.flush()

    async def refresh(self, skill: SkillVersion | None = None) -> None:
        runtime = self.runtime
        generation = self.generation
        matches = {k: v for k, v in self.matches.items() if skill is None or k.name != skill.name}

        async def load():
            if skill is not None:
                matches[skill] = await runtime.recall.skill_ids(skill)
            return await runtime.recall.current(set().union(*matches.values()))

        rows = await asyncio.wait_for(load(), runtime.config.query_timeout_ms / 1000)
        if generation != self.generation or not self.enabled():
            raise EvidenceRejected('operation_experience_revoked')
        self.matches = {key: {oid for oid in ids if oid in rows and matches_skill(rows[oid], key)}
                        for key, ids in matches.items()}
        self.rows = {oid: rows[oid] for oid in sorted(set().union(*self.matches.values()))}
        self.needs_refresh = False

    def reference(self, row: dict) -> dict:
        oid = row['observation_id']
        return {'observation_id': oid, 'revision': row['revision'],
                'skills': [key.name for key, ids in self.matches.items() if oid in ids]}

    def record_recall(self, use: SkillUse, **detail) -> None:
        hits = [self.reference(self.rows[oid]) for oid in sorted(self.matches[use.skill])]
        self.append('experience/skill_recall', use=asdict(use), observations=hits, **detail)
        self.log.flush()
        self.pending.pop((use.sequence, use.skill))
        self.runtime.context.emit('self_evolve.skill_recall', skill=use.name,
                                  use_sequence=use.sequence, observation_count=len(hits))

    async def collect(self, selected: tuple[str, ...], *, new_turn: bool = False) -> None:
        self.scan(selected)
        if not self.enabled():
            return
        async with self.runtime.delivery_lock:
            for use in tuple(self.pending.values()):
                await self.refresh(use.skill)
                self.record_recall(use)
            if self.matches and (self.needs_refresh or new_turn):
                await self.refresh()

    async def project_tool_result(self, call: ToolCallRecord, result: ToolResult) -> str | None:
        """Recall for this successful native read before its model text is committed."""
        if (call.name not in SKILL_TOOLS or not isinstance(call.target, GetSkillTool)
                or 'not_needed_reason' in call.arguments or not self.enabled()):
            return None
        ref = (result.raw_output or {}).get('skill_reference')
        skill = SkillVersion.from_reference(ref) if isinstance(ref, dict) else None
        if skill is None or skill.revision is None:
            return None
        name = skill.name
        self.scan(())
        source = self.usage.calls[call.call_id]['sequence']
        use = SkillUse(name, source, source, call.name, skill.revision)
        self.pending[(source, skill)] = use
        self.append('experience/skill_use', use=asdict(use), tool_call_id=call.call_id)

        async with self.runtime.delivery_lock:
            await self.refresh(skill)
            section = ''
            detail = {'tool_call_id': call.call_id}
            page = read_reference(result.model_context) if result.model_context else None
            if (self.runtime.config.mode == 'assist' and not ref.get('reused')
                    and page is not None and page[1] and SkillVersion.from_reference(page[0]) == skill
                    and page[0].get('has_more') is False and page[0]['next_offset'] is None):
                rows = self.runtime.store.publishable_observations(
                    self.rows[oid] for oid in self.matches[skill])
                section, included = experience_section(rows)
                if included:
                    detail['section'] = {
                        'skill': name, 'revision': ref['revision'], 'offset': ref['offset'],
                        'end_offset': ref['end_offset'], 'chars': len(section),
                        'sha256': sha256(section.encode()).hexdigest(), 'observations': included,
                    }
                    self.tool_sections[call.call_id] = detail['section']
            self.record_recall(use, **detail)
        return result.model_context + section if section else None

    def revoke(self) -> None:
        self.generation += 1
        self.rows.clear()
        self.needs_refresh = True
