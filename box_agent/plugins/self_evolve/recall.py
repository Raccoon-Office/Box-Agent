"""Fetch and revalidate all operation experiences associated with a Skill."""

from .models import entity_key, observation_reference

OPERATION_EXPERIENCE = 'operation_experience'


def matches_skill(row: dict, skill: str) -> bool:
    key = entity_key(skill)
    return any(entity_key(name) == key for name in row['entities'])


class ExperienceRecall:
    def __init__(self, remote, store):
        self.remote, self.store = remote, store

    async def skill_ids(self, skill: str) -> set[str]:
        rows = await self.remote.directory('observations', {
            'memory_type': OPERATION_EXPERIENCE, 'status': 'active', 'entities': [skill],
        })
        return {row['observation_id'] for row in rows
                if row['memory_type'] == OPERATION_EXPERIENCE and row['status'] == 'active'
                and matches_skill(row, skill)}

    async def current(self, ids) -> dict[str, dict]:
        """Read current active revisions and verify their supporting Facts."""
        if not ids or self.store.pending_forget():
            return {}
        rows = await self.remote.get('observations', sorted(ids))
        latest = {}
        for row in rows:
            oid = row['observation_id']
            if (oid not in ids or row['status'] != 'active' or row['memory_type'] != OPERATION_EXPERIENCE
                    or self.store.blocked('observation', oid)):
                continue
            observation_reference(row)
            if oid not in latest or row['revision'] > latest[oid]['revision']:
                latest[oid] = row
        fact_ids = sorted({fid for row in latest.values() for fid in row['fact_ids']})
        facts = {fact['fact_id'] for fact in await self.remote.get('facts', fact_ids)
                 if self.store.fact_usable(fact)}
        return {oid: row for oid, row in latest.items()
                if row['fact_ids'] and all(fid in facts for fid in row['fact_ids'])}
