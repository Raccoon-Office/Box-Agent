"""Fetch and revalidate all operation experiences associated with a Skill."""

from .attribution import SkillVersion, fact_owner
from .models import EXTRACTOR_VERSION, observation_reference

OPERATION_EXPERIENCE = 'operation_experience'


def matches_skill(row: dict, skill: SkillVersion) -> bool:
    return bool(skill.revision) and fact_owner(row) == skill


class ExperienceRecall:
    def __init__(self, remote, store):
        self.remote, self.store = remote, store

    async def skill_ids(self, skill: SkillVersion) -> set[str]:
        if not skill.revision:
            return set()
        rows = await self.remote.directory('observations', {
            'memory_type': OPERATION_EXPERIENCE, 'status': 'active', 'entities': [skill.name],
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
        owners = {fact['fact_id']: fact_owner(fact) for fact in await self.remote.get('facts', fact_ids)
                  if self.store.fact_usable(fact) and fact['extractor_version'] == EXTRACTOR_VERSION}
        return {oid: row for oid, row in latest.items()
                if row['fact_ids'] and all(fid in owners and owners[fid] == fact_owner(row) for fid in row['fact_ids'])}
