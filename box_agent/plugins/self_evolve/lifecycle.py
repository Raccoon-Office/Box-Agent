"""Correct facts and disable advice while retaining revision history."""

from box_agent.session_log import run_session_io

from .models import EvidenceRejected, check_refs, digest, valid_text


class MemoryLifecycle:
    def __init__(self, runtime):
        self.runtime = runtime
        self.store, self.records = runtime.store, runtime.records

    def _disable(self, oid, reason, key):
        receipt = self.store.workflow(key)
        if receipt:
            return receipt
        for doc in self.records.documents():
            history = doc["observations"].get(oid)
            if not history:
                continue
            old = history[-1]
            changed = old["status"] != "disabled" or old["status_reason"] != reason
            if changed:
                history.append({**old, "revision": old["revision"] + 1, "status": "disabled",
                                "superseded_by": None, "status_reason": reason, "change_reason": reason})
                self.records.save(doc)
            receipt = {"items": [{"observation_id": oid, "revision": history[-1]["revision"], "changed": changed}]}
            self.store.save_workflow(key, receipt)
            return receipt
        raise EvidenceRejected("observation_unavailable")

    async def disable(self, oid, reason, *, identity):
        if not valid_text(reason, None):
            raise ValueError("disable reason must be nonempty valid text")
        async with self.store.user_lock():
            result = await run_session_io(self._disable, oid, reason, "disable:" + digest(oid, reason, identity))
            await self.runtime.sync_skills(published_only=True)
            return result

    def _invalidate(self, key, state):
        docs = list(self.records.documents())
        ids, replacements = set(state["fact_ids"]), state["replacement_fact_ids"]
        facts = {fid: f for doc in docs for fid, f in doc["facts"].items()}
        # A previously validated correction can outlive a Skill upgrade.
        # Resume it only on records that still exist.
        if self.store.workflow(key) is None:
            if not ids.issubset(facts):
                raise EvidenceRejected("fact_unavailable")
            if (any(fid not in facts or facts[fid]["status"] != "active" for fid in replacements)
                    or (replacements and self.store.invalidated_fact_ids().intersection(replacements))):
                raise EvidenceRejected("replacement_fact_not_active")
            self.store.save_workflow(key, state)
        affected = set(state.get("affected", ()))
        for doc in docs:
            changed = False
            for fid in ids.intersection(doc["facts"]):
                fact = doc["facts"][fid]
                fact.update(status="invalidated", status_reason=state["reason"], replacement_fact_ids=replacements)
                changed = True
            for oid, history in doc["observations"].items():
                old = history[-1]
                if ids.intersection(old["fact_ids"]):
                    affected.add(oid)
                    if old["status"] == "active":
                        history.append({**old, "revision": old["revision"] + 1, "status": "pending_review",
                                        "status_reason": state["reason"], "change_reason": state["reason"]})
                        changed = True
            if changed:
                self.records.save(doc)
        state["affected"] = sorted(affected)
        return state

    async def _finish_invalidation(self, key, state):
        if state["status"] != "completed":
            await run_session_io(self._invalidate, key, state)
            await self.runtime.sync_skills(published_only=True)
            state["status"] = "completed"
            await run_session_io(self.store.save_workflow, key, state)
        return state

    async def invalidate(self, fact_ids, reason, *, identity, replacement_fact_ids=()):
        ids, replacements = list(fact_ids), list(replacement_fact_ids)
        check_refs(ids, required=True)
        check_refs(replacements)
        if not valid_text(reason, 1000) or set(ids).intersection(replacements):
            raise ValueError("distinct replacements and a reason are required")
        key = "invalidation:" + digest(identity, ids, replacements, reason)
        async with self.store.user_lock():
            state = self.store.workflow(key) or {"status": "pending", "fact_ids": ids, "reason": reason,
                                                 "replacement_fact_ids": replacements}
            return await self._finish_invalidation(key, state)

    async def recover(self):
        async with self.store.user_lock():
            for key, state in await run_session_io(self.store.workflows, "invalidation:"):
                if state.get("status") == "pending":
                    await self._finish_invalidation(key, state)
