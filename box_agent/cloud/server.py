"""Authenticated HTTP bootstrap, inbound and outbound WebSockets share one ACP host."""
from __future__ import annotations

import asyncio
import hmac
import json
import logging
import time
from collections import Counter
from contextlib import nullcontext
from typing import TYPE_CHECKING

import httpx
import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route, WebSocketRoute
from starlette.websockets import WebSocket, WebSocketDisconnect
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed

from .contracts import Json, Scope, encode
from .database import DISPATCH_SECONDS, LostLease
from .reports import reconcile_reports
from .transport import BindingConflict, MAX_BYTES, Transport, parse_hello

if TYPE_CHECKING:
    from .__main__ import Settings
    from .supervisor import RunnerPool
    from .worker import Worker

_log = logging.getLogger(__name__)
_INVALID = (KeyError, TypeError, ValueError, RecursionError, OverflowError)
_CONTROL_LIMIT = 16384


class _DirectConnect(connect):
    def process_redirect(self, exc: Exception) -> Exception:
        # Never forward the service credential to a redirect target.
        return exc


class _Server(uvicorn.Server):
    def capture_signals(self):
        # __main__ signals the workers to drain before closing their sockets.
        return nullcontext()


async def health(worker: Worker, pool: RunnerPool | None, path: str) -> JSONResponse:
    if path in ("/live", "/healthz"):
        return JSONResponse({"ok": True})
    metrics = path == "/metrics"

    def ping() -> dict:
        if not metrics and worker.db.mongo is not None:
            worker.db.mongo.ping()
        return worker.db.migration_backlog()

    try:
        backlog = await asyncio.wait_for(asyncio.to_thread(ping), 2)
    except Exception:
        return JSONResponse({"migration_unavailable": 1} if metrics else {"ok": False}, 503)
    if metrics:
        data = Counter(worker.stats)
        if pool:
            data.update(pool.metrics())
        else:
            data.update(worker_processes=1, workers_ready=int(not worker.stopping.is_set()),
                        worker_concurrency=worker.concurrency, worker_restarts=0, worker_timeouts=0)
        data.update({"migration_" + k: v for k, v in backlog.items()})
        return JSONResponse(data)
    if worker.stopping.is_set() or backlog["blocked"] or (pool and pool.ready_count < len(pool.slots)):
        return JSONResponse({"ok": False, "migration": backlog}, 503)
    return JSONResponse({"ok": True})


async def _body(request: Request) -> Json:
    data = bytearray()
    async for block in request.stream():
        if len(data) + len(block) > _CONTROL_LIMIT:
            raise ValueError("control request too large")
        data.extend(block)
    result = json.loads(data)
    if not isinstance(result, dict):
        raise ValueError("expected JSON object")
    return result


class Gateway:
    def __init__(self, worker: Worker, settings: Settings, pool: RunnerPool | None = None):
        self.worker, self.settings, self.pool = worker, settings, pool
        self.transport = Transport(worker.db)
        self.auth = "Bearer " + settings.token
        self.reverse: dict[str, tuple[Json, asyncio.Event, asyncio.Task]] = {}
        self.app = Starlette(routes=[
            *(Route(path, self.probe) for path in ("/live", "/healthz", "/ready", "/readyz", "/metrics")),
            WebSocketRoute("/acp/ws", self.inbound),
            Route("/internal/assistant/initialize", self.initialize, methods=["POST"]),
            Route("/internal/assistant/reports", self.reports, methods=["POST"]),
            Route("/internal/assistant/authority", self.authority, methods=["POST"]),
        ])

    def authorized(self, request: WebSocket | Request) -> bool:
        return hmac.compare_digest(request.headers.get("authorization", "").encode(), self.auth.encode())

    async def probe(self, request: Request) -> JSONResponse:
        return await health(self.worker, self.pool, request.url.path)

    async def inbound(self, ws: WebSocket) -> None:
        if not self.authorized(ws) or self.worker.stopping.is_set():
            await ws.close(code=1008)
            return
        await ws.accept()
        try:
            raw = await asyncio.wait_for(ws.receive_text(), 5)
            if len(raw.encode()) > _CONTROL_LIMIT:
                raise ValueError("hello too large")
            await self.transport.connect(json.loads(raw), ws.receive_text, ws.send_text)
        except WebSocketDisconnect:
            return
        except BindingConflict:
            code = 4409
        except _INVALID:
            code = 1008
        except (TimeoutError, asyncio.TimeoutError, LostLease):
            code = 1013
        except Exception as exc:
            _log.warning("assistant socket stopped (%s)", type(exc).__name__)
            code = 1011
        try:
            await ws.close(code)
        except (WebSocketDisconnect, RuntimeError):
            pass

    async def _reverse(self, hello: Json, ready: asyncio.Event) -> None:
        async with _DirectConnect(self.settings.gateway_url, additional_headers={"Authorization": self.auth},
                                  open_timeout=5, close_timeout=2, max_size=MAX_BYTES, proxy=None) as ws:
            await ws.send(encode(hello))
            await self.transport.connect(hello, ws.recv, ws.send, ready)

    async def initialize(self, request: Request) -> JSONResponse:
        if not self.authorized(request):
            return JSONResponse({"ready": False}, 403)
        if not self.settings.gateway_url or self.worker.stopping.is_set():
            return JSONResponse({"ready": False}, 503)
        try:
            hello = await asyncio.wait_for(_body(request), 5)
            scope = parse_hello(hello)
        except (*_INVALID, asyncio.TimeoutError):
            return JSONResponse({"ready": False}, 400)
        uid = scope.user_id
        current = self.reverse.get(uid)
        if current and not current[2].done():
            if current[0] != hello:
                return JSONResponse({"ready": False}, 409)
            _, ready, task = current
        else:
            ready = asyncio.Event()
            task = asyncio.create_task(self._reverse(hello, ready))
            self.reverse[uid] = hello, ready, task

            def remove(done: asyncio.Task) -> None:
                if uid in self.reverse and self.reverse[uid][2] is done:
                    del self.reverse[uid]
                if not done.cancelled():
                    error = done.exception()
                    if error and not isinstance(error, (ConnectionClosed, BindingConflict)):
                        _log.warning("reverse assistant socket stopped (%s)", type(error).__name__)

            task.add_done_callback(remove)
        waiter = asyncio.create_task(ready.wait())
        try:
            await asyncio.wait([task, waiter], timeout=10, return_when=asyncio.FIRST_COMPLETED)
            if ready.is_set() and not task.done():
                return JSONResponse(dict(ready=True, bindingId=hello["bindingId"]))
            if task.done() and not task.cancelled() and isinstance(task.exception(), BindingConflict):
                return JSONResponse({"ready": False}, 409)
            task.cancel()
            return JSONResponse({"ready": False}, 502)
        finally:
            waiter.cancel()

    async def reports(self, request: Request) -> JSONResponse:
        if not self.authorized(request):
            return JSONResponse({"error": "unauthorized"}, 403)
        try:
            return JSONResponse(await asyncio.to_thread(reconcile_reports, self.worker.db, await _body(request)))
        except _INVALID:
            return JSONResponse({"error": "invalid report request"}, 400)

    async def authority(self, request: Request) -> JSONResponse:
        if not self.authorized(request):
            return JSONResponse({"allowed": False}, 403)
        started = time.monotonic()
        try:
            data = await asyncio.wait_for(_body(request), DISPATCH_SECONDS)
            scope = Scope.parse(data["scope"])
            rpc_id, op = data["rpcId"], data["operationId"]
            if (scope.wire() != data["scope"] or not all(
                    isinstance(v, str) and 0 < len(v) <= 256 and "\0" not in v for v in (rpc_id, op))):
                raise ValueError("invalid authority request")
            remaining = await asyncio.wait_for(
                asyncio.to_thread(self.worker.db.rpc_authority, scope, rpc_id, op), DISPATCH_SECONDS)
            allowed = remaining == DISPATCH_SECONDS and time.monotonic() - started < DISPATCH_SECONDS
        except _INVALID:
            return JSONResponse({"allowed": False}, 400)
        except Exception:
            allowed = False
        return JSONResponse({"allowed": allowed})

    async def close(self) -> None:
        tasks = [task for _, _, task in self.reverse.values()]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def serve_http(worker: Worker, settings: Settings, pool: RunnerPool | None) -> None:
    host = Gateway(worker, settings, pool)
    server = _Server(uvicorn.Config(host.app, host=settings.bind, port=settings.port, log_config=None,
                                    access_log=False, lifespan="off", ws="websockets-sansio",
                                    ws_max_size=MAX_BYTES, ws_max_queue=16, ws_per_message_deflate=False,
                                    timeout_graceful_shutdown=5))
    async with httpx.AsyncClient(base_url=settings.backend_url, headers={"Authorization": host.auth},
                                 timeout=3, trust_env=False) as client:
        async def wake(scope: Scope) -> None:
            response = await client.post("/internal/assistant/wake", json={"scope": scope.wire()})
            response.raise_for_status()

        work = asyncio.create_task(worker.serve(host.transport, runners=pool))
        http = asyncio.create_task(server.serve())
        recovery = [asyncio.create_task(host.transport.recover())]
        if settings.gateway_url:
            recovery.append(asyncio.create_task(host.transport.request_routes(wake)))
        try:
            done, _ = await asyncio.wait([work, http, *recovery], return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        finally:
            worker.stopping.set()
            for task in recovery:
                task.cancel()
            await asyncio.gather(work, *recovery, return_exceptions=True)
            server.should_exit = True
            await host.close()
            await http
