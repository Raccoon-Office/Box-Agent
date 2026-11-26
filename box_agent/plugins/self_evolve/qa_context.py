"""Evidence windows around failed tool rounds in one closed QA."""

from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Any

from box_agent.correction import classify_forbidden_content

from .log_reader import ClosedTurn
from .models import EvidenceRejected, VIEW_VERSION, canonical, digest, log_source_id
from .tool_evidence import ToolEvidence, tool_evidence

_SECRET_KEY = re.compile(r"secret|(?:^|_)token$|password|authorization|cookie|api.?key", re.I)


def safe(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(k): '[redacted]' if _SECRET_KEY.search(str(k)) else safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [safe(v) for v in value]
    if isinstance(value, str) and classify_forbidden_content(value) == 'secret':
        return '[credential-bearing content omitted]'
    return value


def excerpt(value: Any, limit: int) -> Any:
    text = value if isinstance(value, str) else canonical(value)
    if len(text) <= limit:
        return value
    marker = '\n[excerpt omitted]\n'
    side = (limit - len(marker)) // 2
    return text[:side] + marker + text[-side:]


@dataclass(frozen=True)
class ErrorWindow:
    turn: ClosedTurn
    previous: tuple[ToolEvidence, ...]
    failed: tuple[ToolEvidence, ...]
    following: tuple[tuple[ToolEvidence, ...], ...]

    @property
    def window_id(self) -> str:
        return 'WIN-' + digest(self.turn.job['qa_id'], self.failed[0].call['seq'])

    def evidence_id(self, event_seqs: list[int]) -> str:
        return 'EV-' + digest(self.window_id, event_seqs)

    def record(self) -> dict:
        rounds = (self.previous, self.failed, *self.following)
        return {
            'window_id': self.window_id,
            'failed_step': self.failed[0].call['data']['step'],
            'failed_call_ids': [row.call_id for row in self.failed if row.success is False],
            'round_call_ids': [[row.call_id for row in group] for group in rounds if group],
        }

    def fit(self, budget: int) -> tuple[dict, dict, int]:
        refs, rows = {}, {}
        focus_ids = {row.call_id for row in self.failed if row.success is False}
        calls = (*self.previous, *self.failed, *(row for group in self.following for row in group))
        for index, row in enumerate(calls, 1):
            outcome = row.outcome
            prefix = 'F' if row.call_id in focus_ids else 'E'
            rows[row.call_id] = {
                'evidence_id': f'{prefix}{index}', 'tool_name': row.name,
                'arguments': safe(row.call['data'].get('arguments', {})),
                'result': {'success': row.success, 'content': safe(outcome.get('content'))}
                          if row.result is not None else None,
                'error': safe(outcome.get('error')),
            }
        for limit in (12000, 6000, 3000, 1500, 750):
            view = {}
            for call_id, original in rows.items():
                row = {**original, 'arguments': excerpt(original['arguments'], limit),
                       'error': excerpt(original['error'], limit)}
                if original['result'] is not None:
                    row['result'] = {**original['result'], 'content': excerpt(original['result']['content'], limit)}
                view[call_id] = row
            payload = {
                'previous_round': [view[row.call_id] for row in self.previous],
                'failed_round': [view[row.call_id] for row in self.failed],
                'following_rounds': [[view[row.call_id] for row in group] for group in self.following],
            }
            if len(canonical(payload)) <= budget:
                break
        else:
            raise EvidenceRejected('input_too_large')
        source_id = log_source_id(self.turn.job['scope'], self.turn.header['id'])
        for call in calls:
            row = view[call.call_id]
            seqs = [call.call['seq']]
            if call.result is not None:
                seqs.append(call.result['seq'])
            alias = row['evidence_id']
            cropped = row != rows[call.call_id]
            refs[alias] = {
                'evidence_id': self.evidence_id(seqs),
                'source_id': source_id, 'session_id': self.turn.header['id'],
                'event_seqs': seqs, 'event_type': 'tool/result' if call.result is not None else 'tool/call',
                'call_id': call.call_id, 'coverage': 'excerpt' if cropped else 'full',
                'view_spec': {'format_version': VIEW_VERSION, 'excerpt_limit': limit if cropped else None},
                'visible_sha256': digest(row),
            }
        return payload, refs, limit


def error_windows(turn: ClosedTurn) -> tuple[list[ErrorWindow], list[str]]:
    calls = tool_evidence(turn.events)
    by_step: dict[int, list[ToolEvidence]] = {}
    for call in calls:
        by_step.setdefault(call.call['data']['step'], []).append(call)
    rounds = [tuple(group) for group in by_step.values()]
    windows = [
        ErrorWindow(turn, rounds[index - 1] if index else (), failed, tuple(rounds[index + 1:index + 6]))
        for index, failed in enumerate(rounds) if any(call.success is False for call in failed)
    ]
    return windows, [row.call_id for row in calls if row.success is None]
