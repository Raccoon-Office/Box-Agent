"""Authenticated 2c supporting services. Device operations use ACP exclusively."""
from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING, Any, Literal

import httpx

from .contracts import Batch, Json, checked, digest, encode

if TYPE_CHECKING:
    from .database import Database
    from .delegation import SessionExecutor
    from .rpc import CloudACPConnection

READS = frozenset({
    "context.get", "model.authorize", "operation.get", "memory.read",
    "memory.search", "memory.snapshot", "schedule.list", "artifact.get",
})
WRITES = frozenset({"memory.write", "schedule.draft"})


class BackendError(Exception):
    def __init__(self, code: str, *, uncertain: bool = False):
        super().__init__(code)
        self.code = code
        self.uncertain = uncertain


class BackendClient:
    def __init__(self, db: Database, url: str, token: str, *, transport: Any = None, timeout: float = 10):
        self.db = db
        self._checked: dict[asyncio.Task, tuple[Batch, str]] = {}
        self.http = httpx.AsyncClient(
            base_url=url, timeout=timeout, transport=transport, trust_env=False,
            headers={"Authorization": "Bearer " + token},
        )

    def _share_check(self, batch: Batch, method: str) -> None:
        """Reuse a fenced PG snapshot for one immediate read, never across a task switch."""
        task = asyncio.current_task()
        if task is not None:
            self._checked[task] = batch, method
            asyncio.get_running_loop().call_soon(self._checked.pop, task, None)

    async def startup_controls(self, batch: Batch, *, before: Literal["context.get", "model.authorize"]) -> list[Json]:
        events = await asyncio.to_thread(self.db.controls, batch)
        self._share_check(batch, before)
        return events

    async def startup_facts(self, executor: SessionExecutor) -> tuple[list[Json], list[Json]]:
        facts = await asyncio.to_thread(executor.store.context_facts, executor.batch.lease)
        self._share_check(executor.batch, "memory.snapshot")
        return facts

    async def close(self) -> None:
        await self.http.aclose()

    def acp(self, batch: Batch) -> "CloudACPConnection":
        from .rpc import CloudACPConnection

        return CloudACPConnection(self.db, batch)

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
        task = asyncio.current_task()
        snapshot = self._checked.pop(task, None) if task is not None else None
        checked_here = (snapshot and snapshot[0] is batch and snapshot[1] == method
                        and method in ("context.get", "memory.snapshot", "model.authorize")
                        and time.time() < batch.expires)
        for attempt in range(attempts):
            if attempt or not checked_here:
                await asyncio.to_thread(self.db.check, lease)
            try:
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
