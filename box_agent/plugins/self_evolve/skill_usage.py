"""Recognize actual Skill reads and host deliveries in Session Log order."""

from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
import re

from box_agent.skill_context import read_reference

from .attribution import SkillVersion
from .tool_evidence import original_event, result_call_id

SKILL_TOOLS = {'get_skill', 'skill_view'}
HOST_REFERENCE_PREFIX = 'Host-provided Skill reference for this turn. '
_REUSE = re.compile(r"Skill '([^'\n]+)' revision ([0-9a-f]{64}) is fully present in this request; reuse that reference\.")


@dataclass(frozen=True)
class SkillUse:
    name: str
    sequence: int
    evidence_sequence: int
    kind: str
    revision: str | None = None

    @property
    def skill(self) -> SkillVersion:
        return SkillVersion(self.name, self.revision)


def reference_skill(content: str, *, materialized: bool = False) -> SkillVersion | None:
    parsed = read_reference(content) if isinstance(content, str) else None
    if parsed is None:
        return None
    metadata, body = parsed
    if not body.strip() or (materialized and metadata.get('kind') != 'runtime_skill_instructions'):
        return None
    return SkillVersion.from_reference(metadata)


def host_reference_skill(ref: dict, directory: Path) -> SkillVersion | None:
    checksum = ref.get('sha256')
    if not isinstance(checksum, str) or len(checksum) != 64:
        return None
    content = ref.get('inlineContent')
    if content is None:
        relative = f'skill-references/{checksum}.txt'
        if not all(c in '0123456789abcdef' for c in checksum) or ref.get('contentRef') != relative:
            return None
        path = directory / relative
        if path.is_symlink() or path.parent.is_symlink() or not path.is_file():
            return None
        content = path.read_bytes().decode('utf-8')
    if (not isinstance(content, str) or not content.startswith(HOST_REFERENCE_PREFIX)
            or sha256(content.encode()).hexdigest() != checksum):
        return None
    _, _, body = content.partition('\n')
    skill = reference_skill(body)
    return skill if skill and skill.name == ref.get('name') else None


class SkillUsage:
    def __init__(self, log_path: str | Path):
        self.directory = Path(log_path).parent
        self.calls: dict[str, dict] = {}
        self.pending_host: dict[int, list[tuple[SkillVersion, int]]] = {}

    def observe(self, event: dict, *, selected: tuple[str, ...] | None = None) -> list[SkillUse]:
        if not original_event(event):
            return []
        kind, data, sequence = event['type'], event['data'], event['seq']
        uses = []
        if kind == 'tool/call' and data.get('name') in SKILL_TOOLS:
            arguments = data.get('arguments') or {}
            if 'not_needed_reason' not in arguments:
                self.calls.setdefault(data['callId'], {**data, 'sequence': sequence})
        elif kind == 'tool/result':
            call_id = result_call_id(event)
            call = self.calls.get(call_id)
            if call is not None and call.get('turn') == data.get('turn'):
                self.calls.pop(call_id)
                result = data['result']
                if result['success'] is True:
                    raw = result.get('rawOutput')
                    ref = raw.get('skill_reference') if isinstance(raw, dict) else None
                    text = result.get('content') or data['message'].get('content')
                    skill = SkillVersion.from_reference(ref) if isinstance(ref, dict) else reference_skill(text)
                    if skill is None and isinstance(text, str) and (receipt := _REUSE.fullmatch(text)):
                        skill = SkillVersion(receipt[1], receipt[2])
                    if skill:
                        uses.append(SkillUse(skill.name, sequence, sequence, call['name'], skill.revision))
        elif kind == 'user/message' and type(data.get('turn')) is int:
            message = data.get('message', data)
            if message.get('source') == 'runtime':
                skill = reference_skill(message.get('content'), materialized=True)
                if skill and (selected is None or skill.name in selected):
                    self.pending_host.setdefault(data['turn'], []).append((skill, sequence))
        elif kind == 'request/context' and type(data.get('turn')) is int and type(data.get('step')) is int:
            skills = dict(self.pending_host.pop(data['turn'], ()))
            for ref in data.get('skillReferences', ()):
                skill = host_reference_skill(ref, self.directory)
                if skill and (selected is None or skill.name in selected):
                    skills.setdefault(skill, sequence)
            uses.extend(SkillUse(skill.name, sequence, evidence, 'host_selection', skill.revision)
                        for skill, evidence in skills.items())
        elif kind == 'turn/end':
            self.pending_host.pop(data['turn'], None)
            self.calls.clear()
        return uses
