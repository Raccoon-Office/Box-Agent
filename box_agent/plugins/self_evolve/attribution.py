"""Identify the Skill version actually read before a failing tool step."""

from typing import NamedTuple

from .models import valid_text

UNVERSIONED = "_unversioned"


class SkillVersion(NamedTuple):
    name: str
    revision: str | None
    generation: int | None = 0

    @property
    def entities(self) -> list[str]:
        return [self.name, f'revision:{self.revision}'] if self.revision else [self.name]

    @classmethod
    def from_reference(cls, ref: dict) -> 'SkillVersion | None':
        if not valid_text(ref.get('name'), 512):
            return None
        revision = ref.get('base_revision')
        if not valid_text(revision, 120):
            revision = None
        generation = ref.get('base_generation', 0)
        return cls(ref['name'], revision, generation if type(generation) is int else None)


def fact_owner(row: dict) -> SkillVersion | None:
    entities = row['entities']
    if not entities:
        return None
    if len(entities) == 2:
        for index, value in enumerate(entities):
            prefix, _, version = value.partition(':')
            if prefix == 'revision' and valid_text(version, 120):
                return SkillVersion(entities[1 - index], version)
    return SkillVersion(entities[0], None)
