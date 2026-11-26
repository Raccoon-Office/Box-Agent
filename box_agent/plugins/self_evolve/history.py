"""Completed-QA experience on the ordinary, compactable Session Log surface."""

import json
from hashlib import sha256

from box_agent.schema import Message

from .budget import MARKER as CONTEXT_MARKER, remove_operation_reference
from .models import EvidenceRejected, canonical, reference
from .skill_usage import SKILL_TOOLS

MARKER = '<self_evolve_history>'
END_MARKER = '</self_evolve_history>'


def is_history(message: Message) -> bool:
    return (message.source == 'runtime' and isinstance(message.content, str)
            and message.content.startswith(MARKER))


def read_history(message: Message, scope) -> dict | None:
    """None denotes ordinary history; an empty payload denotes invalid history."""
    if not is_history(message):
        return None
    try:
        if not message.content.endswith(END_MARKER):
            return {}
        payload = json.loads(message.content[len(MARKER):-len(END_MARKER)])
        if not isinstance(payload, dict) or payload.get('scope') != scope.__dict__:
            return {}
        rows = payload['observations']
        if not isinstance(rows, list):
            return {}
        for row in rows:
            if (not isinstance(row, dict) or row.get('record_type') != 'task_observation'
                    or not isinstance(row.get('id'), str) or not row['id']
                    or type(row.get('revision')) is not int or row['revision'] < 1
                    or not isinstance(row.get('content'), str)
                    or any(not isinstance(row.get(k), list)
                           or any(not isinstance(v, str) for v in row[k])
                           for k in ('entities', 'fact_ids'))):
                return {}
        return {**payload, 'observations': [{**r, 'observation_id': r['id']} for r in rows]}
    except (ValueError, KeyError, TypeError):
        return {}


def history_message(payload: dict) -> Message:
    body = {**payload, 'observations': [json.loads(reference(r)) for r in payload['observations']]}
    return Message(role='user', source='runtime', content=MARKER + '\n' + canonical(body) + '\n' + END_MARKER)


def retain_history(messages, scope, allowed, store) -> list[Message]:
    """Retain validated snapshots without deduplicating across different QAs."""
    retained = []
    for message in messages:
        payload = read_history(message, scope)
        if payload is None:
            retained.append(message)
            continue
        rows = []
        for row in payload.get('observations', []):
            if (row['observation_id'], row['revision']) not in allowed:
                continue
            try:
                store.check_publish(observations=[row])
            except EvidenceRejected:
                continue
            rows.append(row)
        if rows:
            retained.append(message if len(rows) == len(payload['observations'])
                            else history_message({**payload, 'observations': rows}))
    return retained


def persist_surface(agent, *, turn: int, step: int | None = None) -> None:
    log = getattr(agent, 'session_log', None)
    if log is not None:
        log.append_unlogged_messages([m for m in agent.messages if m.role != 'system'], turn=turn, step=step)
        log.flush()


def recorded_section(message: Message, sections: dict) -> str:
    if (message.role == 'tool' and message.name in SKILL_TOOLS and isinstance(message.content, str)
            and (section := sections.get(message.tool_call_id))):
        text = message.content[-section['chars']:]
        if len(text) == section['chars'] and sha256(text.encode()).hexdigest() == section['sha256']:
            return text
    return ''


def strip_operation_references(messages: list[Message], events: tuple[dict, ...], *,
                               skill_sections: bool = False) -> list[Message]:
    """Use committed plugin metadata, never tool-output markers, to identify appendices."""
    references = {}
    sections = {}
    for event in events:
        data = event['data']
        if event['type'] == 'tool/result' and 'self_evolve_operation_reference' in data:
            call_id = data['message']['tool_call_id']
            references.setdefault(call_id, []).append(data['self_evolve_operation_reference'])
        elif skill_sections and event['type'] == 'experience/skill_recall' and 'section' in data:
            sections[data['tool_call_id']] = data['section']
    retained = []
    for message in messages:
        if message.role == 'tool':
            if text := recorded_section(message, sections):
                message = message.model_copy(update={'content': message.content[:-len(text)]})
            for text in reversed(references.get(message.tool_call_id, [])):
                message = remove_operation_reference(message, text)
        retained.append(message)
    return retained


def discard_history(agent, *, operation_references: bool = True, query_context: bool = False,
                    skill_sections: bool = False) -> None:
    """Explicit withdrawal also covers completed QAs while no Run is active."""
    retained = [m for m in agent.messages if not is_history(m) and not (
        query_context and m.source == 'runtime' and isinstance(m.content, str)
        and m.content.startswith(CONTEXT_MARKER))]
    log = getattr(agent, 'session_log', None)
    if operation_references and log is not None:
        retained = strip_operation_references(retained, log.events, skill_sections=skill_sections)
    if retained != agent.messages:
        agent.messages[:] = retained
        persist_surface(agent, turn=max(0, log.next_turn_number() - 1) if log is not None else 0)
