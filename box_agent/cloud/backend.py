"""Authenticated 2c supporting services. Device operations use ACP exclusively."""
from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

import httpx

from .contracts import Batch, Json, checked, digest, encode
from .remote_io import before_retry, tool_io

if TYPE_CHECKING:
    from .database import Database
    from .rpc import RedisACPConnection

READS = frozenset({
    "context.get", "model.authorize", "operation.get", "memory.read",
    "memory.search", "memory.snapshot", "schedule.list", "artifact.get",
})
WRITES = frozenset({
    "memory.write", "memory.initialize", "memory.extract", "schedule.draft",
})


class BackendError(Exception):
    def __init__(self, code: str, *, uncertain: bool = False):
        super().__init__(code)
        self.code = code
        self.uncertain = uncertain


class BackendClient:
    def __init__(self, db: Database, url: str, token: str, *, transport: Any = None, timeout: float = 10):
        self.db = db
        self.http = httpx.AsyncClient(
            base_url=url, timeout=timeout, transport=transport, trust_env=False,
            headers={"Authorization": "Bearer " + token},
        )

    async def close(self) -> None:
        await self.http.aclose()

    def acp(self, batch: Batch) -> "RedisACPConnection":
        from .rpc import RedisACPConnection

        return RedisACPConnection(self.db, batch)

    async def call(self, batch: Batch, method: str, params: Json, operation: str | None = None) -> Json:
        if method not in READS | WRITES or (method in WRITES and not operation):
            raise ValueError("unsupported operation or missing operation id")
        lease = batch.lease
        body = checked("operation", dict(
            schemaVersion=1, scope=lease.scope.wire(), runId=batch.run_id, ownerEpoch=lease.epoch,
            operationId=operation or digest(lease.key, batch.run_id, method, params),
            method=method, params=params,
        ))
        attempts = 2 if method in READS else 1
        for attempt in range(attempts):
            if attempt:
                await before_retry(method)
            await asyncio.to_thread(self.db.check, lease)
            try:
                with tool_io(method):
                    response = await self.http.post(
                        "/internal/assistant/v1/operations", content=encode(body).encode(),
                        headers={"Content-Type": "application/json"},
                    )
                if response.status_code in (401, 403):
                    raise BackendError("permission_denied")
                if response.status_code == 409:
                    raise BackendError("stale_operation")
                if response.status_code in (400, 404, 422):
                    raise BackendError("invalid_operation")
                response.raise_for_status()
                reply = response.json()
                if (not isinstance(reply, dict) or reply.get("operationId") != body["operationId"]
                        or reply.get("schemaVersion") != 1 or reply.get("scope") != body["scope"]
                        or not isinstance(reply.get("result"), dict)):
                    raise ValueError("invalid response binding")
                return reply["result"]
            except (httpx.HTTPError, ValueError) as exc:
                if attempt + 1 == attempts:
                    raise BackendError("backend_unavailable", uncertain=method in WRITES) from exc
                await asyncio.sleep(0.1)
        raise AssertionError("no backend attempts")
