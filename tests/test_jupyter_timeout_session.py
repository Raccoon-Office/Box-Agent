"""B2 regression: a timed-out execute_code must discard (not reuse) the kernel
session.

Before the fix, ``execute`` caught the timeout and returned an error while
leaving the busy kernel in ``self._sessions``. The next call reused that
still-executing kernel, interleaving its IOPub messages and corrupting output;
repeated timeouts could also exhaust the thread pool. The fix discards the
session on timeout so a fresh kernel is built next time.
"""

from __future__ import annotations

import queue
import asyncio
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from box_agent.tools.jupyter_tool import (
    ExecutionStatus,
    KernelResult,
    JupyterKernelSession,
    JupyterSandboxTool,
    SandboxStatusTool,
    InProcessKernelSession,
)
from box_agent.tools import jupyter_tool


@pytest.mark.parametrize("session_class", [JupyterKernelSession, InProcessKernelSession])
def test_continuous_kernel_output_cannot_extend_execution_deadline(tmp_path, monkeypatch, session_class):
    clock = [0.0]
    monkeypatch.setattr(jupyter_tool, "monotonic", lambda: clock[0], raising=False)
    class ChattyClient:
        started = False
        reads = 0
        def execute(self, code, silent=False):
            self.started = True
            return "current"
        def get_iopub_msg(self, timeout=None):
            if not self.started:
                raise queue.Empty()
            self.reads += 1
            clock[0] += 0.4
            if self.reads == 8:
                return {"msg_type": "status", "content": {"execution_state": "idle"}}
            return {"msg_type": "stream", "content": {"name": "stdout", "text": "still running\n"}}
    session = (session_class("s", tmp_path, object()) if session_class is JupyterKernelSession
               else session_class("s", tmp_path))
    session._kc = ChattyClient()
    result = session.execute("while True: print('still running')", timeout=1)
    assert result.status is ExecutionStatus.TIMED_OUT
    assert session._kc.reads < 8
    assert result.output


@pytest.mark.parametrize("session_class", [JupyterKernelSession, InProcessKernelSession])
def test_previous_requests_idle_cannot_finish_current_execution(tmp_path, session_class):
    class MixedClient:
        messages = []
        def execute(self, code, silent=False):
            self.messages = [
                {"parent_header": {"msg_id": "previous"}, "msg_type": "status", "content": {"execution_state": "idle"}},
                {"parent_header": {"msg_id": "current"}, "msg_type": "stream", "content": {"name": "stdout", "text": "actual result"}},
                {"parent_header": {"msg_id": "current"}, "msg_type": "status", "content": {"execution_state": "idle"}},
            ]
            return "current"
        def get_iopub_msg(self, timeout=None):
            if not self.messages:
                raise queue.Empty()
            return self.messages.pop(0)
    session = (session_class("s", tmp_path, object()) if session_class is JupyterKernelSession
               else session_class("s", tmp_path))
    session._kc = MixedClient()
    result = session.execute("print('actual result')", timeout=1)
    assert result.status is ExecutionStatus.COMPLETED
    assert result.output == "actual result"


@pytest.mark.asyncio
@pytest.mark.parametrize("preparation", ["sandbox", "host"])
async def test_environment_preparation_returns_diagnostic_before_call_hangs(tmp_path, monkeypatch, preparation):
    closed = asyncio.Event()
    class WaitingEnvironment:
        async def ensure_ready(self, on_progress=None, *, provision=True):
            try:
                await asyncio.Event().wait()
            finally:
                closed.set()
    monkeypatch.setattr(jupyter_tool, "_SANDBOX_PREPARE_TIMEOUT_SECONDS", 0.01, raising=False)
    monkeypatch.setattr(JupyterSandboxTool, "_get_sandbox_env", lambda _: WaitingEnvironment())
    tool = JupyterSandboxTool(workspace_dir=str(tmp_path))
    if preparation == "host":
        tool.runtime_preparer = WaitingEnvironment().ensure_ready
    result = await asyncio.wait_for(tool.execute("print(1)"), 0.5)
    assert not result.success
    assert "SANDBOX_PREPARE_TIMEOUT" in result.error
    assert result.raw_output["phase"] == "environment_prepare"
    assert closed.is_set()


@pytest.mark.asyncio
async def test_kernel_start_timeout_discards_partially_started_session(tmp_path, monkeypatch, ready_sandbox):
    class WaitingSession:
        stopped = False
        async def start(self):
            await asyncio.Event().wait()
        async def stop(self):
            self.stopped = True
    session = WaitingSession()
    tool = JupyterSandboxTool(workspace_dir=str(tmp_path))
    monkeypatch.setattr(jupyter_tool, "_KERNEL_START_TIMEOUT_SECONDS", 0.01, raising=False)
    monkeypatch.setattr(tool, "_create_session", lambda *args: session)
    result = await asyncio.wait_for(tool.execute("print(1)", session_id="start-timeout"), 0.5)
    assert not result.success
    assert "KERNEL_START_TIMEOUT" in result.error
    assert session.stopped
    assert tool._session_key("start-timeout") not in tool._sessions


@pytest.mark.asyncio
async def test_cancelled_execution_stops_busy_kernel_before_reuse(tmp_path, ready_sandbox):
    started, stopped = threading.Event(), threading.Event()
    class BusySession:
        workspace = tmp_path
        def is_alive(self):
            return True
        def execute(self, *args):
            started.set()
            stopped.wait(1)
            return KernelResult(ExecutionStatus.COMPLETED, "", [])
        async def stop(self):
            stopped.set()
    tool = JupyterSandboxTool(workspace_dir=str(tmp_path))
    key = tool._session_key("cancelled")
    tool._sessions[key] = BusySession()
    task = asyncio.create_task(tool.execute("print(1)", session_id="cancelled"))
    try:
        assert await asyncio.to_thread(started.wait, 1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert stopped.is_set()
        assert key not in tool._sessions
    finally:
        stopped.set()


# ── Low-level: the real session.execute must return the timeout status ─────


class _BusyKernelClient:
    """Fake jupyter kernel client whose IOPub never reaches 'idle' — i.e. the
    kernel is still busy running the code past the per-call timeout."""

    def __init__(self):
        self.execute_called = False

    def execute(self, code, silent=False):
        self.execute_called = True
        return "msg-1"

    def get_iopub_msg(self, timeout=None):
        # Both the pre-execute drain loop and the post-execute collection loop
        # see an empty queue → kernel produced no idle status in time.
        raise queue.Empty()


class _IdleKernelClient:
    """Fake client that emits some stdout then an idle status (happy path)."""

    def __init__(self):
        self._pending: list[dict] = []

    def execute(self, code, silent=False):
        self._pending = [
            {"msg_type": "stream", "content": {"name": "stdout", "text": "hi\n"}},
            {"msg_type": "status", "content": {"execution_state": "idle"}},
        ]
        return "msg-1"

    def get_iopub_msg(self, timeout=None):
        if not self._pending:
            raise queue.Empty()
        return self._pending.pop(0)


def _bare_session(tmp_path: Path) -> JupyterKernelSession:
    # __init__ only stores args (no kernel start), so we can inject a fake _kc.
    return JupyterKernelSession("s", tmp_path / "ws", sandbox_env=object())


class _OwnedSession:
    def __init__(self, workspace: Path) -> None:
        self.workspace = workspace

    def is_alive(self) -> bool:
        return True


def test_live_kernel_retention_checks_all_owned_kernels(tmp_path, monkeypatch):
    monkeypatch.setattr(JupyterSandboxTool, "_sessions", {})
    tool = JupyterSandboxTool(workspace_dir=str(tmp_path), process_owner_id="acp-first")
    tool._session_id = "timed-out-B"
    tool._sessions[tool._session_key("A")] = _OwnedSession(tmp_path)
    tool._sessions["acp-second::A"] = _OwnedSession(tmp_path)

    assert tool.has_live_kernel
    del tool._sessions[tool._session_key("A")]
    assert not tool.has_live_kernel


@pytest.mark.asyncio
@pytest.mark.parametrize("session_class", [JupyterKernelSession, InProcessKernelSession])
async def test_real_stop_keeps_failed_channels_and_manager_for_retry(tmp_path, session_class):
    class Channels:
        attempts = 0
        def stop_channels(self):
            self.attempts += 1
            if self.attempts == 1:
                raise OSError("channel stop failed")

    class Manager:
        attempts = 0
        def shutdown_kernel(self, **kwargs):
            self.attempts += 1

    session = (session_class("a", tmp_path, object()) if session_class is JupyterKernelSession
               else session_class("a", tmp_path))
    channels, manager = Channels(), Manager()
    session._kc, session._km = channels, manager
    with pytest.raises(OSError, match="channel stop failed"):
        await session.stop()
    assert session._kc is channels and session._km is manager
    # Out-of-process shutdown still reaps a signalled leader when channels fail.
    assert manager.attempts == (1 if session_class is JupyterKernelSession else 0)
    await session.stop()
    await session.stop()
    assert session._kc is None and session._km is None
    assert channels.attempts == 2
    assert manager.attempts == (2 if session_class is JupyterKernelSession else 1)


@pytest.mark.asyncio
async def test_shutdown_all_attempts_remaining_real_kernels_and_retains_failed_stop(tmp_path, monkeypatch):
    class Manager:
        def __init__(self, fail_once):
            self.fail_once = fail_once
            self.attempts = 0
        def shutdown_kernel(self, **kwargs):
            self.attempts += 1
            if self.fail_once and self.attempts == 1:
                raise OSError("kernel stop failed")

    first = JupyterKernelSession("first", tmp_path, object())
    second = InProcessKernelSession("second", tmp_path)
    first_manager, second_manager = Manager(True), Manager(False)
    first._km, second._km = first_manager, second_manager
    monkeypatch.setattr(JupyterSandboxTool, "_sessions", {"first": first, "second": second})
    with pytest.raises(OSError, match="kernel stop failed"):
        await JupyterSandboxTool.shutdown_all()
    assert list(JupyterSandboxTool._sessions) == ["first"]
    assert first._km is first_manager and second._km is None
    assert first_manager.attempts == second_manager.attempts == 1
    await JupyterSandboxTool.shutdown_all()
    assert not JupyterSandboxTool._sessions and first._km is None
    assert first_manager.attempts == 2 and second_manager.attempts == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("session_class", [JupyterKernelSession, InProcessKernelSession])
@pytest.mark.parametrize("interruption", ["cancel", "timeout"])
async def test_real_stop_retry_joins_interrupted_shutdown(tmp_path, monkeypatch, session_class, interruption):
    monkeypatch.setattr(jupyter_tool, "_KERNEL_STOP_TIMEOUT_SECONDS", 0.5, raising=False)
    entered, release = threading.Event(), threading.Event()

    class Manager:
        attempts = 0
        def shutdown_kernel(self, **kwargs):
            self.attempts += 1
            entered.set()
            assert release.wait(2), "test did not release kernel shutdown"

    session = (session_class("a", tmp_path, object()) if session_class is JupyterKernelSession
               else session_class("a", tmp_path))
    manager = Manager()
    session._km = manager
    first = asyncio.create_task(session.stop())
    retry = None
    try:
        assert await asyncio.to_thread(entered.wait, 1)
        if interruption == "cancel":
            first.cancel()
            with pytest.raises(asyncio.CancelledError):
                await first
        else:
            with pytest.raises(asyncio.TimeoutError):
                await first
        assert session._km is manager
        retry = asyncio.create_task(session.stop())
        await asyncio.sleep(0.01)
        assert manager.attempts == 1 and not retry.done()
        release.set()
        await retry
        assert session._km is None and manager.attempts == 1
    finally:
        release.set()
        await asyncio.gather(first, *([retry] if retry is not None else []), return_exceptions=True)


@pytest.fixture
def ready_sandbox(monkeypatch):
    """Keep timeout tests independent of real sandbox bootstrap state."""

    class _ReadySandbox:
        async def ensure_ready(self, on_progress=None, *, provision=True) -> None:
            return None

    sandbox = _ReadySandbox()
    monkeypatch.setattr(
        JupyterSandboxTool,
        "_get_sandbox_env",
        lambda _self: sandbox,
    )


def test_low_level_execute_returns_timeout_status_when_kernel_stays_busy(tmp_path):
    """Without idle, report the timeout independently of any Python error."""
    session = _bare_session(tmp_path)
    session._kc = _BusyKernelClient()

    result = session.execute("time.sleep(100)", timeout=1)

    assert result.status is ExecutionStatus.TIMED_OUT
    assert result.output == ""
    assert result.images == []


@pytest.mark.asyncio
async def test_kernel_and_status_state_are_namespaced_by_host_session(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(JupyterSandboxTool, "_sessions", {})
    first = JupyterSandboxTool(
        workspace_dir=str(tmp_path / "first"),
        process_owner_id="acp-first",
    )
    second = JupyterSandboxTool(
        workspace_dir=str(tmp_path / "second"),
        process_owner_id="acp-second",
    )
    first._sessions[first._session_key("first-kernel")] = _OwnedSession(tmp_path / "first")
    second._sessions[second._session_key("second-kernel")] = _OwnedSession(tmp_path / "second")
    first._session_id = "first-kernel"
    second._session_id = "second-kernel"

    assert first._session_key("shared") != second._session_key("shared")
    assert [item["session_id"] for item in first.get_status()["sessions"]] == ["first-kernel"]
    assert [item["workspace"] for item in first.get_status()["sessions"]] == [
        str(tmp_path / "first")
    ]
    assert [item["workspace"] for item in second.get_status()["sessions"]] == [
        str(tmp_path / "second")
    ]

    first_status = await SandboxStatusTool(first).execute()
    second_status = await SandboxStatusTool(second).execute()
    assert "first-kernel" in first_status.content
    assert "second-kernel" not in first_status.content
    assert "second-kernel" in second_status.content
    assert "first-kernel" not in second_status.content


def test_low_level_execute_happy_path_still_succeeds(tmp_path):
    """Reaching idle must still return success (no false timeout)."""
    session = _bare_session(tmp_path)
    session._kc = _IdleKernelClient()

    result = session.execute("print('hi')", timeout=5)

    assert result.status is ExecutionStatus.COMPLETED
    assert "hi" in result.output


@pytest.mark.asyncio
@pytest.mark.parametrize("arguments, seconds", [({}, 300), ({"timeout": 1}, 1), ({"timeout": 600}, 600)])
async def test_outer_execute_discards_session_on_timeout_status(
    tmp_path,
    ready_sandbox,
    arguments,
    seconds,
):
    """When a session's execute() returns the timeout status (real low-level
    behavior), the tool must discard the session and report a timeout."""
    tool = JupyterSandboxTool(workspace_dir=str(tmp_path / "workspace"))
    ws = tmp_path / "workspace"
    ws.mkdir(parents=True, exist_ok=True)

    class _SentinelSession:
        def __init__(self, workspace):
            self.workspace = workspace
            self.stopped = False

        def is_alive(self):
            return True

        def execute(self, code, timeout=60):
            self.timeout = timeout
            return KernelResult(ExecutionStatus.TIMED_OUT, "", [], "deadline expired")

        async def stop(self):
            self.stopped = True

    session = _SentinelSession(ws)
    tool._sessions[tool._session_key("s1")] = session

    tool._session_id = "s1"
    result = await tool.invoke({"code": "while True: pass", **arguments})

    assert not result.success
    assert session.timeout == seconds
    assert f"timed out ({seconds}s)" in (result.error or "").lower()
    assert tool._session_key("s1") not in tool._sessions
    assert session.stopped is True


# ── Outer-branch coverage (wait_for timeout path) ───────────────────────────


class _TimingOutSession:
    """Fake kernel session whose execute() always times out (synchronously),
    landing in the tool's ``except (asyncio.TimeoutError, TimeoutError)`` branch
    without the real ~180s wait."""

    def __init__(self, workspace: Path):
        self.workspace = workspace
        self.stopped = False

    def is_alive(self) -> bool:
        return True

    def execute(self, code, timeout=60):
        raise TimeoutError("simulated kernel hang")

    async def start(self):  # pragma: no cover - not used (already in _sessions)
        pass

    async def stop(self):
        self.stopped = True


@pytest.mark.asyncio
async def test_execute_timeout_discards_session(tmp_path, ready_sandbox):
    tool = JupyterSandboxTool(workspace_dir=str(tmp_path / "workspace"))
    ws = tmp_path / "workspace"
    ws.mkdir(parents=True, exist_ok=True)

    session = _TimingOutSession(ws)
    tool._sessions[tool._session_key("s1")] = session

    result = await tool.execute(code="while True: pass", session_id="s1", timeout=1)

    # Timed out → error surfaced.
    assert not result.success
    assert "timed out" in (result.error or "").lower()

    # The busy session must be removed (not reusable) and stopped.
    assert tool._session_key("s1") not in tool._sessions, "timed-out session was left in the pool for reuse"
    assert session.stopped is True, "timed-out session kernel was not stopped"


@pytest.mark.asyncio
async def test_execute_after_timeout_rebuilds_fresh_session(
    tmp_path,
    monkeypatch,
    ready_sandbox,
):
    """After a timeout discards the session, the next call must build a NEW
    session rather than reuse the corrupted one."""
    tool = JupyterSandboxTool(workspace_dir=str(tmp_path / "workspace"))
    ws = tmp_path / "workspace"
    ws.mkdir(parents=True, exist_ok=True)

    bad = _TimingOutSession(ws)
    tool._sessions[tool._session_key("s1")] = bad
    await tool.execute(code="while True: pass", session_id="s1", timeout=1)
    assert tool._session_key("s1") not in tool._sessions

    # Next call for the same logical session id: stub session creation so we can
    # assert a fresh session is created and used (no reuse of `bad`).
    created = {}

    class _GoodSession:
        def __init__(self, workspace):
            self.workspace = workspace
            created["session"] = self

        def is_alive(self):
            return True

        def execute(self, code, timeout=60):
            return KernelResult(ExecutionStatus.COMPLETED, "ok-output", [])

        async def start(self):
            pass

        async def stop(self):
            pass

    monkeypatch.setattr(
        tool, "_create_session",
        lambda session_id, workspace, env: _GoodSession(workspace),
    )

    result = await tool.execute(code="print('hi')", session_id="s1", timeout=5)

    assert result.success, result.error
    assert "ok-output" in result.content
    assert created.get("session") is not None
    assert created["session"] is not bad


def test_closed_channel_preserves_partial_output_and_is_not_a_timeout(tmp_path):
    class DisconnectedClient(_IdleKernelClient):
        def get_iopub_msg(self, timeout=None):
            msg = super().get_iopub_msg(timeout)
            if msg["msg_type"] == "status":
                raise ConnectionError("channel closed")
            return msg

    session = _bare_session(tmp_path)
    session._kc = DisconnectedClient()
    result = session.execute("print('hi')")
    assert result.output == "hi\n"
    assert result.status is jupyter_tool.ExecutionStatus.UNKNOWN
    assert "channel closed" in result.error


@pytest.mark.parametrize("fail_user_code", [False, True])
async def test_cleanup_timeout_preserves_cell_outcome_and_retires_kernel(tmp_path, ready_sandbox, fail_user_code):
    class Client(_IdleKernelClient):
        calls = 0

        def execute(self, code, silent=False):
            self.calls += 1
            msg_id = super().execute(code, silent)
            if self.calls == 2 and fail_user_code:
                self._pending.insert(1, {"msg_type": "error", "content": {"ename": "ValueError", "evalue": "bad row"}})
            if self.calls == 3:
                self._pending.clear()
            return msg_id

        def stop_channels(self):
            pass

    tool = JupyterSandboxTool(workspace_dir=str(tmp_path), process_owner_id="guard-test")
    session = _bare_session(tmp_path)
    session._kc = Client()
    session._km = SimpleNamespace(is_alive=lambda: True, shutdown_kernel=lambda **_: None)
    tool._sessions[tool._session_key("one")] = session
    result = await tool.invoke({"code": "print('hi')", "session_id": "one"})
    assert result.success == (not fail_user_code)
    assert "hi" in result.content
    assert "cleanup" in result.content.lower()
    if fail_user_code:
        assert "ValueError: bad row" in result.error
    assert not tool.has_live_kernel


@pytest.mark.asyncio
async def test_real_kernel_recovery_does_not_replay_partial_writes(tmp_path):
    import sys

    tool = JupyterSandboxTool(workspace_dir=str(tmp_path), runtime_env={"BOX_AGENT_SANDBOX_PYTHON": sys.executable})
    try:
        no_stdin = await tool.execute("value = 12\ninput('unavailable')", timeout=2)
        assert not no_stdin.success and "StdinNotImplementedError" in no_stdin.error
        assert (await tool.execute("value")).content == "12"
        result = await tool.execute(
            "import time\nwith open('runs.txt', 'a') as f: f.write('x')\n"
            "print('written', flush=True)\ntime.sleep(20)", timeout=1,
        )
        assert not result.success and "timed out" in result.error
        assert "written" in result.content and not tool.has_live_kernel
        assert "In-memory state unavailable" in result.content
        assert result.raw_output["execution_status"] == "timed_out"
        assert (await tool.execute("'value' in globals()")).content == "False"
        assert (tmp_path / "runs.txt").read_text() == "x"
    finally:
        await tool.shutdown_owned_sessions()


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["dead", "guard", "cell"])
async def test_dead_session_setup_error_and_lost_reply_never_trigger_replay(
    tmp_path, ready_sandbox, phase,
):
    tool = JupyterSandboxTool(workspace_dir=str(tmp_path))
    code = "print('recorded')"
    calls = []

    def execute(source, timeout, **kwargs):
        calls.append(source)
        if phase == "guard":
            return KernelResult(ExecutionStatus.FAILED, "", [], "guard unavailable")
        if source == code:
            return KernelResult(ExecutionStatus.UNKNOWN, "recorded", [], "channel closed")
        return KernelResult(ExecutionStatus.COMPLETED, "", [])

    session = _bare_session(tmp_path)
    session._km = SimpleNamespace(is_alive=lambda: phase != "dead", shutdown_kernel=lambda **kwargs: None)
    session.execute = execute
    tool._sessions[tool._session_key("data")] = session
    result = await tool.execute(code, session_id="data")
    assert not result.success and not tool.has_live_kernel
    if phase == "cell":
        assert result.raw_output["execution_status"] == "unknown"
        assert "recorded" in result.content and "channel closed" in result.error
        assert len(calls) == 2 and calls[-1] == code
    else:
        assert result.raw_output["execution_status"] == "not_started"
        assert code not in calls and len(calls) == (phase == "guard")
