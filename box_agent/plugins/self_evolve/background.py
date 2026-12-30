"""Own learning tasks and their transports for the lifetime of the plugin host."""

from __future__ import annotations

import asyncio
from contextvars import Context
from functools import partial
import logging
from uuid import uuid4

from box_agent.desktop_proxy import desktop_resolver
from box_agent.llm import LLMClient, SessionBoundLLM
from box_agent.retry import RetryConfig
from box_agent.session_log import run_session_io

from .extractor import UtilityModel, learning_route

_log = logging.getLogger(__name__)
# A standalone SDK session has no application-owned PluginRuntime. Keep only
# its finishing tasks alive until they complete or the event loop shuts down.
_finishing: set[asyncio.Task] = set()


def _client_factory(llm):
    """Snapshot routing without retaining a rebindable session or its transport."""
    client = llm._delegate if isinstance(llm, SessionBoundLLM) else llm
    if not isinstance(client, LLMClient):
        # Custom SDK providers are supplied and owned by the application.
        return lambda: client, False
    # for_model() only creates a view of the original SDK connection pool.
    return partial(
        LLMClient, api_key=client.api_key, provider=client.provider, api_base=client.api_base,
        model=client.model, retry_config=RetryConfig(single_attempt=True), max_output_tokens=llm.max_output_tokens,
        auth_token=client.auth_token, auth_file=client.auth_file, timeout=client.timeout,
        reasoning_effort_when_disabled=client.reasoning_effort_when_disabled,
        max_request_body_bytes=client.max_request_body_bytes,
        image_input=client.capabilities.get("image_input"), context_window=llm.context_window,
    ), True


class LearningWorker:
    """One learning period. Detaching stops ticks, never a queued QA."""

    def __init__(self, queue, llm, config):
        self.queue = queue
        self.config = config
        self._factory, self._owns_client = _client_factory(llm)
        self._route = learning_route(llm)
        # Without a stable endpoint an SDK provider can only consume its own
        # live submissions. Another instance must not inherit its backlog.
        client = llm._delegate if isinstance(llm, SessionBoundLLM) else llm
        self._opaque_client = client if self._route is None else None
        queue.route = self._route or uuid4().hex
        self._candidates = tuple(dict(row) for row in getattr(llm, "auto_model_candidates", ()) or ())
        self._binding = None
        if isinstance(llm, SessionBoundLLM):
            # Preserve host routing preferences, but never inherit a mutable turn binding.
            self._binding = partial(SessionBoundLLM, reasoning_effort=llm._reasoning_effort,
                                    raccoon_thinking_level=llm._raccoon_thinking_level)
            self._client_info = llm._client_info
        self._wake = asyncio.Event()
        self._idle = asyncio.Event()
        self._stopping = False
        self._rescan = True
        self._pending_paths = set()
        self.wake()
        # Do not inherit prompt cancellation, run bindings or session trace sinks.
        context = Context()
        context.run(desktop_resolver.set, desktop_resolver.get())
        self.task = context.run(asyncio.create_task, self._run(), name="self-evolve-qa-queue")

    @property
    def active(self) -> bool:
        return not self._stopping and not self.task.done()

    def matches(self, llm) -> bool:
        if self._route is not None:
            return learning_route(llm) == self._route
        client = llm._delegate if isinstance(llm, SessionBoundLLM) else llm
        return client is self._opaque_client and learning_route(llm) is None

    def wake(self, *, path=None) -> None:
        if path is not None:
            self._pending_paths.add(path)
        self._idle.clear()
        self._wake.set()

    def finish(self) -> None:
        self._stopping = True
        if self._idle.is_set():
            self._wake.set()

    async def drain(self) -> None:
        if self.task.done():
            return
        if self._stopping:
            await asyncio.shield(self.task)
        else:
            await self._idle.wait()

    async def _periodic_sync(self) -> None:
        while not self._stopping:
            await asyncio.sleep(self.config.skill_sync_interval_seconds)
            if not self._stopping:
                await self.queue.publish()
                self.wake()

    async def _consume(self) -> None:
        while not self._stopping or not self._idle.is_set():
            await self._wake.wait()
            self._wake.clear()
            if self._idle.is_set():  # Detached while waiting for another QA.
                return
            if self._rescan or self._pending_paths:
                paths = None if self._rescan else self._pending_paths
                self._pending_paths = set()
                self._rescan = False
                try:
                    await self.queue.collect_registered(paths)
                except Exception as error:
                    self._rescan = True
                    self.queue.diagnose("collect", error)
            try:
                await self.queue.recover()
            except Exception as error:
                self.queue.diagnose("worker", error)
            if not self._wake.is_set():
                self._idle.set()

    async def _run(self) -> None:
        client = timer = None
        try:
            await self.queue.publish()
            client = await run_session_io(self._factory)
            model = client
            if self._binding is not None:
                model = self._binding(client)
                # A worker can serve multiple sessions. Each call gets its IDs from its own closed QA.
                model.set_request_context(client_info=self._client_info)
                model.set_auto_model_candidates(self._candidates)
            elif self._owns_client:
                model.auto_model_candidates = self._candidates
            self.queue.model = UtilityModel(model, self.config)
            if self.queue.model.route != self._route:
                raise ValueError("learning route changed while starting worker")
            timer = asyncio.create_task(self._periodic_sync(), name="self-evolve-skill-sync")
            await self._consume()
        except Exception as error:
            self.queue.diagnose("worker", error)
        finally:
            if timer is not None:
                timer.cancel()
                await asyncio.gather(timer, return_exceptions=True)
            if self._owns_client and client is not None:
                try:
                    await client.aclose()
                except Exception as error:
                    self.queue.diagnose("client_close", error)
            self._idle.set()


class LearningManager:
    """Process-scoped owner. Only application shutdown has a drain deadline."""

    def __init__(self):
        self._workers: set[LearningWorker] = set()

    def start(self, queue, llm, config) -> LearningWorker:
        worker = LearningWorker(queue, llm, config)
        self._workers.add(worker)
        Context().run(worker.task.add_done_callback, lambda _: self._workers.discard(worker))
        return worker

    def detach(self, worker: LearningWorker) -> None:
        self._workers.discard(worker)
        _finishing.add(worker.task)
        Context().run(worker.task.add_done_callback, _finishing.discard)

    async def _shutdown(self, worker: LearningWorker) -> None:
        worker.finish()
        timeout = worker.config.shutdown_timeout_seconds
        grace = min(0.1, timeout / 10)
        _, pending = await asyncio.wait([worker.task], timeout=timeout - grace)
        if pending:
            _log.warning("self_evolve shutdown timed out; interrupted learning will not be retried")
            worker.task.cancel()
            await asyncio.wait(pending, timeout=grace)

    async def aclose(self) -> None:
        await asyncio.gather(*(self._shutdown(worker) for worker in tuple(self._workers)))
