"""Resolve a Fact's Skill from its cited failures and the preceding native reads."""

from dataclasses import dataclass
from functools import lru_cache
import json
import posixpath
from pathlib import PurePosixPath, PureWindowsPath
import re
from typing import TYPE_CHECKING

from box_agent.tools.safety import BUILTIN_SKILLS_ROOT
from box_agent.tools.shell_inspection import ShellInvocation, inspect_shell_command

from .models import EvidenceRejected, entity_key, valid_text
from .skill_usage import SKILL_TOOLS, SkillUse
from .tool_evidence import original_event

if TYPE_CHECKING:
    from .qa_context import ErrorWindow


@lru_cache(maxsize=1)
def builtin_catalog() -> dict[str, str]:
    manifest = json.loads((BUILTIN_SKILLS_ROOT / '_manifest.json').read_text(encoding='utf-8'))
    return {row['name']: str((BUILTIN_SKILLS_ROOT / row['path']).parent) for row in manifest['skills']}


def script_operand(invocation: ShellInvocation) -> str | None:
    executable = invocation.executable.replace('\\', '/')
    program = posixpath.basename(executable).lower().removesuffix('.exe')
    arguments = list(invocation.arguments)
    if program == 'uv' and arguments[:1] == ['run'] and len(arguments) > 1:
        executable = arguments[1]
        program = posixpath.basename(executable).lower()
        arguments = arguments[2:]
    if re.fullmatch(r'\$(?:BOX_AGENT_PYTHON3?|\{BOX_AGENT_PYTHON3?\})', executable):
        program = 'python'
    if re.fullmatch(r'python(?:w|[23](?:\.\d+)?)?', program):
        flags = {'-I', '-u', '-B', '-O', '-OO', '-E', '-s', '-S', '-P', '-x'}
    elif program in ('sh', 'bash', 'zsh'):
        flags = {'-e', '-u', '-x'}
    elif program in ('node', 'nodejs', 'ruby', 'perl'):
        flags = set()
    else:
        return executable if '/' in executable else None
    # Inline code, modules and options taking an argument do not establish a script path.
    for i, argument in enumerate(arguments):
        if argument == '--':
            return next(iter(arguments[i + 1:]), None)
        if argument in flags:
            continue
        return argument if not argument.startswith('-') else None
    return None


@dataclass(frozen=True)
class CallSkill:
    targets: frozenset[str]
    direct_basis: str
    last_read: str | None
    read_seq: int | None


class SkillAttribution:
    """Catalog and last successful read as observed at each original call boundary."""

    def __init__(self) -> None:
        self.directories = dict(builtin_catalog())
        self.names = {entity_key(name): name for name in self.directories}
        self.last_read = None
        self.read_seq = None

    def register(self, name: str, path: str | None = None) -> None:
        if valid_text(name, 512):
            self.names[entity_key(name)] = name
            if isinstance(path, str) and path.replace('\\', '/').endswith('/SKILL.md'):
                self.directories[name] = posixpath.dirname(path.replace('\\', '/'))

    def observe(self, event: dict, uses: list[SkillUse]) -> None:
        if not original_event(event):
            return
        data = event['data']
        result = data.get('result') or {}
        raw = result.get('rawOutput') if isinstance(result, dict) else None
        if (event['type'] == 'tool/result' and isinstance(raw, dict) and result.get('success') is True
                and data['message'].get('name') == 'list_skills'):
            for row in raw.get('skills', ()):
                self.register(row['name'], row.get('path'))
        for use in uses:
            ref = raw.get('skill_reference', {}) if isinstance(raw, dict) else {}
            self.register(use.name, ref.get('path'))
            if use.kind in SKILL_TOOLS:
                self.last_read, self.read_seq = use.name, use.evidence_sequence

    def script_owners(self, command: str, cwd: str | None) -> set[str]:
        owners = set()
        path_type = PureWindowsPath if PureWindowsPath(cwd or '').drive else PurePosixPath
        roots = {}
        for name, directory in self.directories.items():
            roots.setdefault(path_type(directory), set()).add(name)
        base = path_type(cwd or '.')
        prefix = command.lstrip()
        for invocation in inspect_shell_command(command, posix=path_type is PurePosixPath).invocations:
            if invocation.executable == 'cd':
                # Only a literal leading `cd DIR &&` establishes the next command's cwd.
                rest = prefix.removeprefix(invocation.raw_segment).lstrip()
                if prefix.startswith(invocation.raw_segment) and rest.startswith('&&') and len(invocation.arguments) == 1:
                    base = base / invocation.arguments[0]
                    prefix = rest[2:].lstrip()
                elif not invocation.indirect:
                    base = path_type('.')
                continue
            operand = script_operand(invocation)
            if not operand:
                continue
            path = path_type(posixpath.normpath((base / operand).as_posix()))
            if path.is_absolute():
                for parent in path.parents:
                    if parent in roots:
                        owners.update(roots[parent])
                        break
        return owners

    def at_call(self, data: dict, cwd: str | None) -> CallSkill:
        args = data.get('arguments') or {}
        tool = data.get('name')
        targets = set()
        basis = 'skill_script'
        if tool in SKILL_TOOLS:
            basis = 'get_skill_target'
            target = args.get('skill_name')
            if isinstance(target, str) and entity_key(target) in self.names:
                targets.add(self.names[entity_key(target)])
        elif tool == 'bash' and isinstance(command := args.get('command'), str):
            targets = self.script_owners(command, cwd)
        return CallSkill(frozenset(targets), basis, self.last_read, self.read_seq)


def fact_attribution(window: 'ErrorWindow', source_refs: list[dict]) -> dict:
    """Replay the attribution from the Fact's existing references and the original window."""
    cited = {(ref['call_id'], *ref['event_seqs']) for ref in source_refs
             if ref['evidence_id'] == window.evidence_id(ref['event_seqs'])}
    seqs = sorted(call.call['seq'] for call in window.failed if call.success is False
                  and (call.call_id, call.call['seq'], call.result['seq']) in cited)
    if not seqs:
        raise EvidenceRejected('fact_missing_target_error')
    calls = window.turn.call_skills
    targets = set().union(*(calls[seq].targets for seq in seqs))
    if len(targets) == 1:
        skill = next(iter(targets))
        seq = next(seq for seq in seqs if skill in calls[seq].targets)
        return {'skill': skill, 'basis': calls[seq].direct_basis, 'call_seq': seq}
    seq = seqs[0]
    at_call = calls[seq]
    return {'skill': at_call.last_read, 'basis': 'last_read' if at_call.last_read else 'no_prior_read',
            'call_seq': seq, 'read_seq': at_call.read_seq}


def fact_owner(fact: dict) -> str | None:
    """The v2 Fact writer reserves the first entity for its owner, or sends an empty list."""
    return fact['entities'][0] if fact['entities'] else None
