"""Per-run control gates shared by hosts and the execution kernel."""

from __future__ import annotations

import asyncio
import logging
import weakref
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine, Hashable, Iterator, Mapping
from contextlib import contextmanager
from typing import Any, TypeVar
from uuid import uuid4

from .api import ControlCommand
from .events import PermissionRequestEvent
from .tools.permissions import GrantStore

_T = TypeVar("_T")
_log = logging.getLogger(__name__)
_retained_cleanup_tasks: set[asyncio.Task[Any]] = set()


class RunControl:
    """Coordinate cooperative pause, resume, and cancellation for one run."""

    def __init__(self) -> None:
        self._resume_gate = asyncio.Event()
        self._resume_gate.set()
        self._state = "running"
        self._cancelled = False
        self._cancel_gate = asyncio.Event()
        self._active_invocations: set[Callable[[], None]] = set()
        self._kernel_reader: asyncio.Task | None = None
        self._stop_before_next_read = False
        self._cleanup_tasks: dict[asyncio.Task[Any], Hashable | None] = {}
        self._cleanup_failed = False
        self._cleanup_failures: set[Hashable] = set()
        self._cancelled_tasks: weakref.WeakSet[asyncio.Task] = weakref.WeakSet()

    def cancel_task(self, task: asyncio.Task, message: Any = None) -> None:
        """Send one owned cancellation without interrupting its cleanup again."""
        if task.done() or task in self._cancelled_tasks:
            return
        self._cancelled_tasks.add(task)
        if message is None:
            task.cancel()
        else:
            task.cancel(message)

    @property
    def state(self) -> str:
        return self._state

    @property
    def cancelled(self) -> bool:
        return self._cancelled

    def request_pause(self) -> None:
        if not self._cancelled and self._state in {"running", "resuming"}:
            self._state = "pausing"
            self._resume_gate.clear()

    def request_resume(self) -> None:
        if not self._cancelled:
            self._state = "resuming"
            self._resume_gate.set()

    def request_cancel(self) -> None:
        if self._cancelled:
            return
        self._cancelled = True
        self._state = "cancelled"
        self._resume_gate.set()
        self._cancel_gate.set()
        if self._active_invocations:
            # The scheduler records interruption separately from resource cleanup.
            for stop in tuple(self._active_invocations):
                stop()
        elif self._kernel_reader is not None and self._kernel_reader is not asyncio.current_task():
            self.cancel_task(self._kernel_reader, self)
        else:
            self._stop_before_next_read = True

    async def read_kernel_event(self, events: AsyncIterator[_T]) -> _T:
        """Only interrupt kernel work. The host owns delivery between reads."""
        if self._stop_before_next_read:
            self._stop_before_next_read = False
            raise asyncio.CancelledError(self)
        self._kernel_reader = asyncio.current_task()
        try:
            return await anext(events)
        finally:
            self._kernel_reader = None

    @contextmanager
    def own_invocations(self, stop: Callable[[], None]) -> Iterator[None]:
        self._active_invocations.add(stop)
        try:
            if self._cancelled:
                stop()
            yield
        finally:
            self._active_invocations.discard(stop)

    def retain_timed_out_tool(self, task: asyncio.Task) -> None:
        """An automatic batch timeout can precede a user stop in the same turn."""
        self.retain_cleanup_task(task)

    @property
    def has_pending_cleanup(self) -> bool:
        return any(not task.done() for task in self._cleanup_tasks)

    @property
    def cleanup_failed(self) -> bool:
        return self._cleanup_failed or bool(self._cleanup_failures)

    @property
    def cleanup_confirmed(self) -> bool:
        """Whether owned local cleanup finished without a reported failure."""
        return not self._cleanup_tasks and not self.cleanup_failed

    @property
    def needs_runtime_replacement(self) -> bool:
        return not self.cleanup_confirmed

    def mark_cleanup_failed(self, owner: Hashable | None = None) -> None:
        """Record a resource failure, or an unowned failure that cannot be cleared."""
        if owner is None:
            self._cleanup_failed = True
        else:
            self._cleanup_failures.add(owner)

    def clear_cleanup_failure(self, owner: Hashable) -> None:
        """A caller that confirmed a resource's retry may clear only its failure."""
        if owner is None:
            raise ValueError("An explicit cleanup owner is required")
        self._cleanup_failures.discard(owner)

    def retain_cleanup_task(self, task: asyncio.Task[Any], *, owner: Hashable | None = None) -> None:
        """Keep cleanup alive after the logical turn, and observe its outcome."""
        if task in self._cleanup_tasks:
            return
        self._cleanup_tasks[task] = owner
        _retained_cleanup_tasks.add(task)
        if task.done():
            self._cleanup_done(task)
        else:
            task.add_done_callback(self._cleanup_done)

    def _cleanup_done(self, task: asyncio.Task[Any]) -> None:
        owner = self._cleanup_tasks.pop(task, None)
        _retained_cleanup_tasks.discard(task)
        if task.cancelled():
            return
        error = task.exception()
        if error is not None:
            self.mark_cleanup_failed(owner)
            _log.warning("Retained run cleanup failed", exc_info=(type(error), error, error.__traceback__))

    async def wait_cleanup(self, timeout: float) -> bool:
        """Bound the caller's wait without cancelling cleanup a second time."""
        deadline = asyncio.get_running_loop().time() + max(0, timeout)
        while self._cleanup_tasks:
            _, pending = await asyncio.wait(
                tuple(self._cleanup_tasks),
                timeout=max(0, deadline - asyncio.get_running_loop().time()),
                return_when=asyncio.FIRST_COMPLETED,
            )
            if pending and asyncio.get_running_loop().time() >= deadline:
                return False
        return True

    async def finish_cancelled_turn(self) -> None:
        # Retired runs retain their resources until cleanup actually completes.
        # Publishing the cancellation result does not wait for every resource.
        await self.wait_cleanup(timeout=0)

    async def wait_cancelled(self) -> None:
        await self._cancel_gate.wait()

    async def run_until_cancelled(
        self, operation: Callable[[], Coroutine[Any, Any, _T]], *, cancelled_result: _T,
    ) -> _T:
        """Cancel a host operation and retain cleanup outside the logical turn."""
        if self.cancelled:
            return cancelled_result
        pending = asyncio.create_task(operation())
        cancelled = asyncio.create_task(self.wait_cancelled())
        try:
            await asyncio.wait((pending, cancelled), return_when=asyncio.FIRST_COMPLETED)
            return cancelled_result if self.cancelled else await pending
        finally:
            for task in (pending, cancelled):
                if not task.done():
                    self.cancel_task(task)
            if self.cancelled or not pending.done():
                self.retain_cleanup_task(pending)
            await asyncio.gather(cancelled, return_exceptions=True)

    async def checkpoint(self) -> bool:
        """Wait until this run may make its next externally visible action."""

        if self._cancelled:
            return False
        while not self._resume_gate.is_set():
            self._state = "paused"
            await self._resume_gate.wait()
        if self._cancelled:
            return False
        self._state = "running"
        return True


class CancellablePermissionNegotiator:
    """Keep host permission waits within the shared run cancellation scope."""

    def __init__(self, delegate: Any, control: RunControl) -> None:
        self._delegate = delegate
        self._control = control

    async def negotiate(self, request: Mapping[str, object]) -> bool:
        return await self._control.run_until_cancelled(
            lambda: self._delegate.negotiate(request), cancelled_result=False,
        )

    async def ask_code_assistant(self, assistant: str, tool_call: Any, options: Any) -> Any:
        """Forward the host's original choice without turning it into a boolean grant."""
        ask = getattr(self._delegate, "ask_code_assistant", None)
        if ask is None:
            return None
        return await self._control.run_until_cancelled(
            lambda: ask(assistant, tool_call, options), cancelled_result=None,
        )


class PermissionBroker:
    """Match host permission responses to one pending request in one run."""

    def __init__(
        self,
        *,
        run_id: str,
        on_request: Callable[[dict[str, object]], Awaitable[None] | None],
        grant_store: GrantStore | None = None,
    ) -> None:
        self._run_id = run_id
        self._on_request = on_request
        self._event_sink: Callable[[PermissionRequestEvent], Awaitable[None] | None] | None = None
        self._pending: dict[str, tuple[dict[str, object], asyncio.Future[str | None]]] = {}
        self._cancelled = False
        self._grant_store = grant_store
        self._result_only = False
        self._fallback_tasks: dict[str, asyncio.Task] = {}
        self._cancel_event = asyncio.Event()
        self._cleanup_control = RunControl()

    def use_result_only(self) -> None:
        """Route pending and future permissions to an awaited host callback."""
        self._result_only = True
        for request_id, (request, future) in self._pending.items():
            if not future.done():
                self._start_fallback(request_id, request, future)

    def _start_fallback(self, request_id, request, future) -> asyncio.Task:
        if request_id not in self._fallback_tasks:
            self._fallback_tasks[request_id] = asyncio.create_task(
                self._notify_fallback(request, future),
            )
        return self._fallback_tasks[request_id]

    async def _notify_fallback(self, request, future) -> None:
        try:
            notification = self._on_request(request)
            if notification is not None:
                await notification
        finally:
            # A callback that cannot answer must not leave an invisible prompt.
            if not future.done():
                future.set_result(None)

    async def aclose(self) -> None:
        self.cancel()
        self._fallback_tasks.clear()
        await self._cleanup_control.wait_cleanup(timeout=0)

    def bind_run(
        self, *, run_id: str, grant_store: GrantStore | None, control: RunControl | None = None,
    ) -> None:
        """Bind once to the owning run and its existing permission store."""
        if (run_id != self._run_id or self._event_sink is not None
                or self._cancelled or self._pending):
            raise ValueError("permission broker belongs to a different or finished run")
        if self._grant_store is not None and self._grant_store is not grant_store:
            raise ValueError("permission broker belongs to a different grant store")
        self._grant_store = grant_store
        if control is not None:
            self._cleanup_control = control

    def _retire_notification(self, task: asyncio.Task) -> None:
        if not task.done():
            self._cleanup_control.cancel_task(task)
            self._cleanup_control.retain_cleanup_task(task)
        elif not task.cancelled():
            if self._cancelled:
                self._cleanup_control.retain_cleanup_task(task)
            else:
                task.exception()

    async def _await_notification(self, notification: Awaitable[Any]) -> bool:
        async def wait_notification():
            return await notification

        task = notification if isinstance(notification, asyncio.Task) else asyncio.create_task(wait_notification())
        cancelled = asyncio.create_task(self._cancel_event.wait())
        try:
            await asyncio.wait((task, cancelled), return_when=asyncio.FIRST_COMPLETED)
            if self._cancelled:
                return False
            await task
            return True
        finally:
            cancelled.cancel()
            await asyncio.gather(cancelled, return_exceptions=True)
            self._retire_notification(task)

    def set_event_sink(
        self,
        sink: Callable[[PermissionRequestEvent], Awaitable[None] | None],
    ) -> None:
        self._event_sink = sink

    async def negotiate(self, permission_request: Mapping[str, object]) -> bool:
        if self._cancelled:
            return False
        target = None
        if self._grant_store is not None and permission_request.get("scope") == "filesystem":
            target = await asyncio.to_thread(GrantStore.filesystem_target, permission_request)
            if self._cancelled or (target is not None and self._grant_store.prompt_path_denied(target)):
                return False
        request_id = str(permission_request.get("request_id") or uuid4().hex)
        if request_id in self._pending:
            raise ValueError("permission request_id is already pending")
        future = asyncio.get_running_loop().create_future()
        request = {
            **dict(permission_request),
            "run_id": self._run_id,
            "request_id": request_id,
        }
        self._pending[request_id] = (request, future)
        try:
            if self._result_only:
                notification = self._start_fallback(request_id, request, future)
            elif self._event_sink is not None:
                notification = self._event_sink(PermissionRequestEvent(
                    tool_call_id=str(request.get("tool_call_id") or ""),
                    scope=str(request.get("scope") or ""),
                    requested_scope=str(request.get("requested_scope") or ""),
                    reason=str(request.get("reason") or ""),
                    path=str(request.get("path") or ""),
                    temporary_supported=bool(request.get("temporary_supported", True)),
                    persistent_supported=bool(request.get("persistent_supported", True)),
                    persistent_label=str(request.get("persistent_label") or ""),
                    command=str(request.get("command") or ""),
                    risk=str(request.get("risk") or ""),
                    request_id=request_id,
                ))
            else:
                notification = self._on_request(request)
            if notification is not None:
                if not await self._await_notification(notification):
                    return False
            grant_scope = await future
            if grant_scope is None or self._cancelled:
                return False
            if grant_scope == "reject":
                if self._grant_store is not None and target is not None:
                    self._grant_store.deny_prompt_path(target)
                return False
            if self._grant_store is not None:
                return self._grant_store.apply_permission_grant(request, grant_scope)
            # Safety retries need a one-shot decision, not a durable grant.
            return request.get("scope") == "safety"
        except asyncio.CancelledError:
            raise
        finally:
            self._pending.pop(request_id, None)
            task = self._fallback_tasks.pop(request_id, None)
            if task is not None:
                self._retire_notification(task)

    async def respond(self, command: ControlCommand) -> bool:
        """Apply one permission command; return false for stale/unknown IDs."""

        request_id = command.request_id
        if not request_id or request_id not in self._pending:
            return False
        option_id = command.payload.get("option_id", command.payload.get("optionId"))
        approved = command.payload.get("approved")
        choices = {
            "approve": "prompt", "approve_session": "session",
            "reject": None, "deny": None, "denied": None,
        }
        if "approved" in command.payload and not isinstance(approved, bool):
            raise ValueError("approved must be a boolean")
        if option_id is not None and (
            not isinstance(option_id, str) or option_id not in choices
        ):
            raise ValueError("unknown permission response option")
        if option_id is None and approved is None:
            raise ValueError("permission_response requires option_id or approved")
        if (option_id is not None and approved is not None
                and approved != (choices[option_id] is not None)):
            raise ValueError("conflicting permission response")
        grant_scope = (
            choices[option_id] if option_id is not None
            else ("prompt" if approved else None)
        )
        request, future = self._pending[request_id]
        if future.done():
            return False
        if grant_scope is not None:
            support_key = "temporary_supported" if grant_scope == "prompt" else "persistent_supported"
            if request.get(support_key, True) is False:
                raise ValueError("permission response option is not supported by this request")
        # None is reserved for a cancelled or unanswered request.
        future.set_result(grant_scope or "reject")
        return True

    def cancel(self) -> None:
        self._cancelled = True
        self._cancel_event.set()
        for task in self._fallback_tasks.values():
            self._retire_notification(task)
        for _request, future in self._pending.values():
            if not future.done():
                future.set_result(None)


__all__ = ["PermissionBroker", "RunControl"]
