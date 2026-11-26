"""Recognize actual Skill reads and host deliveries in Session Log order."""

from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
import re

from box_agent.skill_context import read_reference

from .models import valid_text
from .tool_evidence import original_event, result_call_id

SKILL_TOOLS = {'get_skill', 'skill_view'}
HOST_REFERENCE_PREFIX = 'Host-provided Skill reference for this turn. '
_REUSE = re.compile(r"Skill '([^'\n]+)' revision [0-9a-f]{64} is fully present in this request; reuse that reference\.")


@dataclass(frozen=True)
class SkillUse:
    name: str
    sequence: int
    evidence_sequence: int
    kind: str


def reference_name(content: str, *, materialized: bool = False) -> str | None:
    parsed = read_reference(content) if isinstance(content, str) else None
    if parsed is None:
        return None
    metadata, body = parsed
    name = metadata.get('name')
    if (not valid_text(name, 512) or not body.strip()
            or (materialized and metadata.get('kind') != 'runtime_skill_instructions')):
        return None
    return name


def host_reference_name(ref: dict, directory: Path) -> str | None:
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
    name = reference_name(body)
    return name if name == ref.get('name') else None


class SkillUsage:
    def __init__(self, log_path: str | Path):
        self.directory = Path(log_path).parent
        self.calls: dict[str, dict] = {}
        self.pending_host: dict[int, list[tuple[str, int]]] = {}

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
                    name = ref.get('name') if isinstance(ref, dict) else None
                    text = result.get('content') or data['message'].get('content')
                    name = name or reference_name(text)
                    if name is None and isinstance(text, str) and (receipt := _REUSE.fullmatch(text)):
                        name = receipt[1]
                    if valid_text(name, 512):
                        uses.append(SkillUse(name, sequence, sequence, call['name']))
        elif kind == 'user/message' and type(data.get('turn')) is int:
            message = data.get('message', data)
            if message.get('source') == 'runtime':
                name = reference_name(message.get('content'), materialized=True)
                if name and (selected is None or name in selected):
                    self.pending_host.setdefault(data['turn'], []).append((name, sequence))
        elif kind == 'request/context' and type(data.get('turn')) is int and type(data.get('step')) is int:
            names = dict(self.pending_host.pop(data['turn'], ()))
            for ref in data.get('skillReferences', ()):
                name = host_reference_name(ref, self.directory)
                if name and (selected is None or name in selected):
                    names.setdefault(name, sequence)
            uses.extend(SkillUse(name, sequence, evidence, 'host_selection')
                        for name, evidence in names.items())
        elif kind == 'turn/end':
            self.pending_host.pop(data['turn'], None)
            self.calls.clear()
        return uses
