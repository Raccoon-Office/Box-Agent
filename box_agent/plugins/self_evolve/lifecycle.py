"""Correction, withdrawal and recoverable forgetting in the local user store."""

import inspect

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
            await self.runtime.sync_skills()
            return result

    def _invalidate(self, key, state):
        docs = list(self.records.documents())
        ids, replacements = set(state["fact_ids"]), state["replacement_fact_ids"]
        facts = {fid: f for doc in docs for fid, f in doc["facts"].items()}
        if not ids.issubset(facts):
            raise EvidenceRejected("fact_unavailable")
        if any(fid not in facts or not self.store.fact_usable(facts[fid]) for fid in replacements):
            raise EvidenceRejected("replacement_fact_not_active")
        self.store.save_workflow(key, state)
        self.store.add_barriers(("evidence", fid) for fid in ids)
        affected = set(state.get("affected", ()))
        for doc in docs:
            changed = False
            for fid in ids.intersection(doc["facts"]):
                fact = doc["facts"][fid]
                fact.update(status="invalidated", status_reason=state["reason"], replacement_fact_ids=replacements)
                self.store.index_fact(fact)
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
            await self.runtime.sync_skills()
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

    def _remove_records(self, progress):
        docs = list(self.records.documents())
        for doc in docs:
            for fact in doc["facts"].values():
                self.store.index_fact(fact)
            for history in doc["observations"].values():
                for row in history:
                    self.store.index_observation(row)
        # A retry may see the expanded deletion list after some files were
        # already removed. Keep the caller's scope for source cleanup.
        requested = progress.setdefault("requested", progress["targets"])
        targets = self.store.expand(progress["targets"])
        self.store.add_barriers((t["record_type"], t["record_id"]) for t in targets)
        progress["targets"] = targets
        self.store.save_forget(progress)
        for doc in docs:
            changed = False
            for target in targets:
                field = "facts" if target["record_type"] == "fact" else "observations"
                if doc[field].pop(target["record_id"], None) is not None:
                    changed = True
            if changed:
                self.records.save(doc)
        retained = {fid for doc in docs for history in doc["observations"].values()
                    for fid in history[-1]["fact_ids"]}
        sources = self.store.scrub(targets, requested=requested, retained=retained)
        progress["sources"] = sorted(set(progress["sources"]).union(sources))
        progress["deleted"] = targets
        progress["anti_relearn"] = "blocked_for_original_sources_and_retained_evidence"
        self.store.save_forget(progress)

    async def _finish_forget(self, progress, source_cleanup=None):
        if progress["status"] == "completed":
            return progress
        if not progress.get("derived_cleaned"):
            await run_session_io(self._remove_records, progress)
            await self.runtime.sync_skills()
            progress["derived_cleaned"] = True
        sources = progress["sources"]
        if progress["local"] != "cleaned":
            progress["local"] = "derived_cleaned_raw_source_pending" if sources else "cleaned"
        if sources and source_cleanup:
            locators = [j["locator"] for j in await run_session_io(self.store.jobs) if j["qa_id"] in sources]
            ack = source_cleanup(locators)
            ack = await ack if inspect.isawaitable(ack) else ack
            if isinstance(ack, dict) and all(ack.get(qa) is True for qa in sources):
                progress["local"] = "cleaned"
        limitations = []
        if progress["local"] != "cleaned":
            limitations.append("host_session_log_redaction_required")
        if not progress["coverage_confirmed"]:
            limitations.append("external_writers_or_unindexed_copies_not_confirmed")
        progress.update(status="pending" if limitations else "completed", limitations=limitations)
        await run_session_io(self.store.save_forget, progress)
        return progress

    async def forget(self, targets, *, identity, coverage_confirmed=False, source_cleanup=None):
        if not targets or any(set(t) != {"record_type", "record_id"} or t["record_type"] not in {"fact", "observation"}
                              or not valid_text(t["record_id"], 512) for t in targets):
            raise ValueError("explicit forget targets required")
        iid = await run_session_io(self.store.begin_forget, targets, identity=identity,
                                   coverage_confirmed=coverage_confirmed)
        async with self.store.user_lock():
            progress = next(p for p in self.store.forget_intents() if p["intent_id"] == iid)
            if coverage_confirmed:
                progress["coverage_confirmed"] = True
            return await self._finish_forget(progress, source_cleanup)

    async def recover(self):
        async with self.store.user_lock():
            for progress in await run_session_io(self.store.forget_intents):
                if not progress.get("derived_cleaned"):
                    await self._finish_forget(progress)
            for key, state in await run_session_io(self.store.workflows, "invalidation:"):
                if state.get("status") == "pending":
                    await self._finish_invalidation(key, state)
