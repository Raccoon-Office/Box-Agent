"""Organize QA memory and tool-round operation guidance independently."""

from box_agent.correction import classify_forbidden_content

from .config import SelfEvolveConfig
from .models import (
    MEMORY_FIELDS, QUERY_FIELDS, EvidenceRejected, MemoryType, WorkingMemory, WorkingMemoryCandidate,
    check_working_memory, empty_working_memory, observation_reference, valid_text,
)
from .prompts import OPERATION_MEMORY_PROMPT, WORKING_MEMORY_PROMPT
from .qa_context import safe


def memory_candidates(kind: MemoryType, rows: list[dict]) -> list[WorkingMemoryCandidate]:
    if len(rows) > 3 or any(row['memory_type'] != kind for row in rows):
        raise EvidenceRejected('invalid_classified_candidates')
    candidates = []
    for row in rows:
        rationale = row['rationale']
        if not valid_text(rationale, None):
            raise EvidenceRejected('invalid_observation_rationale')
        candidates.append(WorkingMemoryCandidate(**observation_reference(row), rationale=rationale))
    return candidates


def memory_output(result: dict, fields: set[str]) -> WorkingMemory:
    if not isinstance(result, dict) or set(result) != fields:
        raise EvidenceRejected('invalid_working_memory')
    memory = check_working_memory({**empty_working_memory(), **result})
    if any(classify_forbidden_content(item) == 'secret'
           for items in memory.values() for item in items):
        raise EvidenceRejected('unsafe_working_memory')
    return memory


class WorkingMemoryAgent:
    def __init__(self, model, config: SelfEvolveConfig) -> None:
        self.model, self.config = model, config

    async def update(self, query: str, current: WorkingMemory,
                     candidates: dict[str, list[dict]]) -> WorkingMemory:
        fields = {MEMORY_FIELDS[kind] for kind in QUERY_FIELDS
                  if kind in self.config.enabled_recall_types}
        if not fields:
            return empty_working_memory()
        retrieved = {MEMORY_FIELDS[kind]: memory_candidates(kind, candidates[MEMORY_FIELDS[kind]])
                     for kind in QUERY_FIELDS if kind in self.config.enabled_recall_types}
        current = check_working_memory(current)
        result = await self.model.ask(WORKING_MEMORY_PROMPT, {
            'user_query': safe(query),
            'current_working_memory': {field: current[field] for field in fields},
            'retrieved_memories': retrieved,
        }, call_kind='experience_working_memory')
        return memory_output(result, fields)

    async def operation(self, tool_calls: list[dict], candidates: list[dict]) -> list[str]:
        if self.config.enable_operation_experience_rewrite:
            result = await self.model.ask(OPERATION_MEMORY_PROMPT, {
                'tool_calls': safe(tool_calls),
                'retrieved_memories': memory_candidates('operation_experience', candidates),
            }, call_kind='experience_operation_memory')
        else:
            result = {'operation_experiences': [
                f"适用场景：{row['scenario']}\n经验：{row['content']}"
                for row in candidates
            ]}
        return memory_output(result, {'operation_experiences'})['operation_experiences']
