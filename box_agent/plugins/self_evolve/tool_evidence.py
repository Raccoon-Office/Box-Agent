"""Pair durable tool calls with their original, explicit outcomes."""

from dataclasses import dataclass
from typing import Iterable


def original_event(event: dict) -> bool:
    return not (event.get('surfaceDerived') or event['data'].get('surfaceDerived') or event.get('sourceEventSeqs')
                or isinstance(event.get('surfaceOp'), dict))


@dataclass(frozen=True)
class ToolEvidence:
    call: dict
    result: dict | None

    @property
    def call_id(self) -> str:
        return self.call['data']['callId']

    @property
    def name(self) -> str:
        return self.call['data']['name']

    @property
    def outcome(self) -> dict:
        return self.result['data']['result'] if self.result is not None else {}

    @property
    def success(self) -> bool | None:
        return self.outcome.get('success')


def result_call_id(event: dict) -> str | None:
    data = event['data']
    result = data.get('result')
    if not isinstance(result, dict) or type(result.get('success')) is not bool:
        return None
    # The scheduler emits this receipt when a dispatched call is interrupted.
    if result.get('error') == 'Tool execution interrupted — no result returned.':
        return None
    return data.get('message', {}).get('tool_call_id')


def tool_evidence(events: Iterable[dict]) -> list[ToolEvidence]:
    calls, results = {}, {}
    for event in events:
        if not original_event(event):
            continue
        data = event['data']
        if event['type'] == 'tool/call' and data.get('callId'):
            calls.setdefault((data.get('turn'), data['callId']), event)
        elif event['type'] == 'tool/result':
            key = (data.get('turn'), result_call_id(event))
            if key in calls:
                results.setdefault(key, event)
    return [ToolEvidence(call, results.get(key)) for key, call in calls.items()]
