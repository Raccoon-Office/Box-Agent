"""Local experience test data with v3 step evidence."""

from hashlib import sha256

from box_agent.plugins.self_evolve.attribution import SkillVersion
from box_agent.plugins.self_evolve.models import EXTRACTOR_VERSION


# Bound the wait for real log/SQLite I/O on shared runners. The ordering
# assertions must run while the deliberately stalled operation is still held.
PROGRESS_TIMEOUT = 10
STALL_TIMEOUT = 60


def fact(fid, skill="sheets", *, version=None, qa="qa", step=1):
    owner = SkillVersion(skill, version or sha256(str(skill).encode()).hexdigest()) if skill else None
    return {"fact_id": fid, "content": fid, "entities": owner.entities if owner else [],
            "source_qa_id": qa, "source_refs": [{"evidence_id": f"EV-{step}-" + sha256(fid.encode()).hexdigest()}],
            "occurred_at": 0, "extractor_version": EXTRACTOR_VERSION, "evidence_ids": [step]}


def observation(oid, facts, content=None):
    return {"observation_id": oid, "memory_type": "operation_experience", "scenario": "打开文件时，",
            "content": content or oid, "rationale": "fixture", "fact_ids": [f["fact_id"] for f in facts],
            "entities": facts[0]["entities"], "status": "active", "status_reason": None, "superseded_by": None}
