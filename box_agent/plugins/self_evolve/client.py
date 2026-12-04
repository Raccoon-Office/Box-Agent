"""MemSense experience contract: source_refs, observation rationale, and operation reason."""

from __future__ import annotations

import asyncio
import json
import os
import time
from collections import Counter
from urllib.parse import urlsplit

import httpx

from .attribution import fact_owner
from .models import EvidenceRejected, MemoryType, digest, fact_evidence_steps, observation_reference


class MemSenseError(RuntimeError):
    def __init__(self, code: str, status: int = 0):
        super().__init__(code)
        self.code, self.status = code, status

    @property
    def conflict(self):
        return self.code in {'REVISION_CONFLICT', 'OBSERVATION_CONFLICT'}


class MemSenseClient:
    def __init__(self, config, scope, store, *, headers=None, emit=lambda *a, **k: None):
        base = config.base_url.rstrip('/')
        if not base or urlsplit(base).scheme not in {'http', 'https'} or urlsplit(base).username:
            raise EvidenceRejected('memsense_base_url_required')
        self.base = base if base.endswith('/v1/memory/experience') else base + '/v1/memory/experience'
        auth = json.loads(os.environ.get(config.headers_env, '{}')) if headers is None else headers
        if not isinstance(auth, dict) or any(not isinstance(k, str) or not isinstance(v, str) for k, v in auth.items()):
            raise ValueError('experience headers must be string pairs')
        self.http = httpx.AsyncClient(headers=auth, timeout=config.remote_timeout_seconds, follow_redirects=False)
        self.config, self.scope, self.store, self.emit = config, scope, store, emit
        self.counts = Counter()

    async def post(self, route, body):
        payload = {'scope': self.scope.__dict__, **body}
        for attempt in range(self.config.remote_retries + 1):
            started = time.monotonic()
            code, status = None, 0
            self.counts[route] += 1
            try:
                response = await self.http.post(self.base + '/' + route, json=payload)
                status = response.status_code
                try:
                    data = response.json()
                except ValueError:
                    raise MemSenseError('EXPERIENCE_ROUTE_NOT_FOUND' if status == 404 else 'INVALID_SERVICE_RESPONSE', status) from None
                if status >= 400 or not isinstance(data, dict) or data.get('ok') is not True:
                    code = data.get('code', 'HTTP_ERROR') if isinstance(data, dict) else 'HTTP_ERROR'
                    raise MemSenseError(code, status)
                result = data.get('data')
                if not isinstance(result, dict):
                    raise MemSenseError('INVALID_SERVICE_DATA', status)
                self.emit('self_evolve.remote', route=route, status=status, attempt=attempt + 1,
                          request_hash=digest(body), response_hash=digest(result),
                          items=len(result.get('items', result.get('saved', []))),
                          deduped=result.get('deduped', False), elapsed_seconds=time.monotonic() - started)
                return result
            except (httpx.TransportError, MemSenseError) as error:
                code = getattr(error, 'code', type(error).__name__)
                self.emit('self_evolve.remote_error', route=route, status=status, code=code, attempt=attempt + 1)
                retryable = isinstance(error, httpx.TransportError) or (status in {429, 500, 502, 503, 504}
                              and code not in {'EXPERIENCE_DISABLED', 'SEARCH_UNAVAILABLE'})
                if not retryable or attempt == self.config.remote_retries:
                    raise
                await asyncio.sleep(min(2 ** attempt, 4))

    async def write(self, route, body, *, identity, merges=(), allow_forget=False):
        if not allow_forget:
            self.store.check_publish()
        op_id = self.store.prepare(route, identity, body, merges)
        self.store.operation_state(op_id, 'sent')
        try:
            result = await self.post(route, {**body, 'idempotency_key': op_id})
        except BaseException as error:
            state = 'conflict' if isinstance(error, MemSenseError) and error.conflict else 'uncertain'
            self.store.operation_state(op_id, state)
            raise
        receipt = {key: result[key] for key in ['deduped', 'next_cursor', 'has_more', 'completion',
                   'affected_observation_ids', 'invalidated_fact_ids', 'deleted', 'missing_targets'] if key in result}
        receipt['items'] = result.get('items', result.get('saved', []))
        receipt['response_hash'] = digest(result)
        self.store.operation_state(op_id, 'confirmed', receipt)
        return result

    async def replay(self, operation):
        """Confirm a sent request with its original payload and idempotency key."""
        self.store.check_publish()
        body = json.loads(operation['payload'])
        try:
            result = await self.post(operation['route'], {**body, 'idempotency_key': operation['op_id']})
        except MemSenseError as error:
            if error.conflict:
                self.store.operation_state(operation['op_id'], 'conflict')
            raise
        receipt = {'response_hash': digest(result)}
        self.store.operation_state(operation['op_id'], 'confirmed', receipt)
        return result

    async def pages(self, record_type, filter):
        cursor = None
        seen = set()
        while True:
            data = await self.post(record_type + '/get', {'filter': filter, 'limit': 200,
                                  **({'cursor': cursor} if cursor else {})})
            for row in data['items']:
                if row.get('scope') != self.scope.__dict__:
                    raise MemSenseError('RESPONSE_SCOPE_MISMATCH')
            yield data['items']
            if not data.get('has_more'):
                return
            cursor = data.get('next_cursor')
            if not cursor or cursor in seen:
                raise MemSenseError('INVALID_PAGINATION')
            seen.add(cursor)

    async def directory(self, record_type, filter=None):
        rows = []
        async for page in self.pages(record_type, {} if filter is None else filter):
            rows.extend(page)
        return rows

    async def get(self, record_type, ids, *, revision=None):
        rows = []
        values = list(dict.fromkeys(ids))
        for start in range(0, len(values), 200):
            batch = values[start:start + 200]
            if record_type == 'observations':
                selector = {'refs': [{'observation_id': i, **({'revision': revision} if revision else {})} for i in batch]}
            else:
                selector = {'fact_ids': batch}
            data = await self.post(record_type + '/get', selector)
            for row in data['items']:
                if row.get('scope') != self.scope.__dict__:
                    raise MemSenseError('RESPONSE_SCOPE_MISMATCH')
                if record_type == 'facts':
                    self.store.index_fact(row)
                elif record_type == 'observations':
                    self.store.index_observation(row)
                rows.append(row)
        return rows

    async def search_observations(self, query: str, memory_type: MemoryType,
                                  *, channel: str, top_k: int) -> list[dict]:
        """Retrieve one ranked scenario channel within one memory type."""
        data = await self.post('observations/search', {
            'query': query, 'search_field': 'scenario',
            'filter': {'memory_type': memory_type, 'status': 'active'},
            'channels': [channel], 'top_k': top_k,
        })
        rows = data['items']
        if not isinstance(rows, list) or len(rows) > top_k:
            raise MemSenseError('INVALID_SEARCH_RESULTS')
        # MemSense skips channel execution when the category has no eligible records.
        if (not rows and data.get('executed_channels') == []
                and data.get('unavailable_channels') == [] and data.get('degraded') is False):
            return rows
        if (channel in data.get('unavailable_channels', [])
                or ('executed_channels' in data and data['executed_channels'] != [channel])):
            raise MemSenseError('SEARCH_UNAVAILABLE')
        seen = set()
        for row in rows:
            observation_reference(row)
            if (row['memory_type'] != memory_type or row['observation_id'] in seen
                    or (row.get('matched_by') and channel not in row['matched_by'])):
                raise MemSenseError('INVALID_SEARCH_RESULTS')
            seen.add(row['observation_id'])
        return rows

    async def aclose(self):
        await self.http.aclose()


class ExperienceRecords:
    """Show QA steps on plugin reads while keeping the stored MemSense records intact."""

    def __init__(self, storage: MemSenseClient):
        self.storage = storage

    def __getattr__(self, name):
        return getattr(self.storage, name)

    async def _with_evidence(self, record_type, rows):
        records = [dict(row) for row in rows]
        for record in records:
            skill = fact_owner(record)
            if skill and skill.revision:
                record['entities'] = skill.entities
        if record_type == 'facts':
            for fact in records:
                fact['evidence_ids'] = fact_evidence_steps(fact)
            return records
        ids = sorted({fid for row in records for fid in row['fact_ids']})
        facts = await self.storage.get('facts', ids)
        sources = {f['fact_id']: [(f['source_qa_id'], step) for step in fact_evidence_steps(f)] for f in facts}
        if set(sources) != set(ids):
            raise EvidenceRejected('observation_fact_readback_missing')
        for record in records:
            steps = dict.fromkeys(source for fid in record.pop('fact_ids') for source in sources[fid])
            record['evidence_ids'] = [{'source_qa_id': qa, 'step': step} for qa, step in steps]
        return records

    async def get(self, record_type, ids, *, revision=None):
        rows = await self.storage.get(record_type, ids, revision=revision)
        return await self._with_evidence(record_type, rows)

    async def pages(self, record_type, filter):
        async for page in self.storage.pages(record_type, filter):
            yield await self._with_evidence(record_type, page)

    async def directory(self, record_type, filter=None):
        rows = await self.storage.directory(record_type, filter)
        return await self._with_evidence(record_type, rows)
