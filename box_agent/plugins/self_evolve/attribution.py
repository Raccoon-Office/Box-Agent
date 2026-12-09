"""Identify the Skill revision actually read before a failing tool step."""

import re
from typing import NamedTuple

from .models import valid_text


class SkillVersion(NamedTuple):
    name: str
    revision: str | None

    @property
    def entities(self) -> list[str]:
        return [self.name, f'revision:{self.revision}'] if self.revision else [self.name]

    @classmethod
    def from_reference(cls, ref: dict) -> 'SkillVersion | None':
        if not valid_text(ref.get('name'), 512):
            return None
        revision = ref.get('base_revision')
        if not isinstance(revision, str) or not re.fullmatch(r'[0-9a-f]{64}', revision):
            revision = None
        return cls(ref['name'], revision)


def fact_owner(row: dict) -> SkillVersion | None:
    entities = row['entities']
    if not entities:
        return None
    if len(entities) == 2:
        for index, value in enumerate(entities):
            match = re.fullmatch(r'revision:([0-9a-f]{64})', value)
            if match:
                return SkillVersion(entities[1 - index], match[1])
    return SkillVersion(entities[0], None)
