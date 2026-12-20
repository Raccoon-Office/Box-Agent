from __future__ import annotations

import asyncio
from dataclasses import dataclass

import pytest

from box_agent.api import ControlCommand, RunRequest
from box_agent.events import ContentEvent, DoneEvent, StopReason
from box_agent.run_control import PermissionBroker
from box_agent.sdk import AgentClient
from box_agent.tools.permissions import GrantStore


class _Agent:
    def __init__(self) -> None:
        self.messages: list[str] = []
        self.workspace_dir = "."
        self.session_log = None

    def add_user_message(self, content, *, input_facts=None) -> None:
        from box_agent.schema import Message
        from box_agent.input_context import project_user_message
        message = Message(role="user", content=content.user_text, input_facts=input_facts)
        self.messages.append(project_user_message(message).content)


@dataclass
class _Options:
    run_control: object | None = None
    permission_negotiator: object | None = None


class _Session:
    def __init__(self) -> None:
        self.agent = _Agent()
        self.inject_queue: asyncio.Queue[object] = asyncio.Queue()
        self.cancelled = False
        self.grant_store = GrantStore()

    def build_run_options(self, **overrides: object) -> _Options:
        return _Options()

    async def run_events(self, *, options=None):
        if options.run_control is not None:
            await options.run_control.checkpoint()
        yield ContentEvent(content="answer")
        yield DoneEvent(
            stop_reason=StopReason.END_TURN,
            final_content="answer",
        )


@pytest.mark.asyncio
async def test_sdk_client_starts_and_completes_a_run() -> None:
    session = _Session()
    client = AgentClient(session)

    result = await client.run(
        RunRequest("sdk-run", "sdk-session", "Explain this"),
    )

    assert session.agent.messages == ["Explain this"]
    assert result.run_id == "sdk-run"
    assert result.status == "completed"
    assert result.final_content == "answer"


@pytest.mark.asyncio
async def test_sdk_result_only_run_reports_cleanup_failure_after_done() -> None:
    class CleanupFailureSession(_Session):
        async def run_events(self, *, options=None):
            try:
                yield DoneEvent(stop_reason=StopReason.END_TURN, final_content="answer")
            finally:
                raise RuntimeError("cleanup failed")

    result = await AgentClient(CleanupFailureSession()).run(
        RunRequest("sdk-cleanup", "sdk-session", "Explain this"),
    )

    assert result.status == "failed"
    assert result.error == {"type": "RuntimeError", "message": "cleanup failed"}


@pytest.mark.asyncio
@pytest.mark.parametrize("approved", [False, True])
async def test_sdk_result_only_run_uses_permission_callback(approved):
    decisions = []

    async def callback(request):
        if approved:
            await broker.respond(ControlCommand.permission_response(request["request_id"], approved=True))

    broker = PermissionBroker(run_id="sdk-permission", on_request=callback)

    class PermissionSession(_Session):
        async def run_events(self, *, options=None):
            decisions.append(await options.permission_negotiator.negotiate({"scope": "safety"}))
            yield DoneEvent(stop_reason=StopReason.END_TURN, final_content="done")

    result = await asyncio.wait_for(AgentClient(PermissionSession()).run(
        RunRequest("sdk-permission", "s"), options=_Options(permission_negotiator=broker),
    ), 1)
    assert result.final_content == "done"
    assert decisions == [approved]


@pytest.mark.asyncio
async def test_sdk_result_only_run_returns_structured_delivery_failure():
    from box_agent.api import RunDeliveryOptions

    result = await AgentClient(_Session()).run(
        RunRequest("sdk-failed", "s"), delivery_options=RunDeliveryOptions(max_bytes=1),
    )
    assert result.status == "failed"
    assert result.error["code"] == "RUN_EVENT_TOO_LARGE"


@pytest.mark.asyncio
async def test_sdk_client_exposes_handle_for_streaming_and_control() -> None:
    session = _Session()
    handle = await AgentClient(session).start(
        RunRequest("sdk-stream", "sdk-session", "Stream this"),
    )
    await handle.send(ControlCommand.cancel())

    events = [event async for event in handle.events()]

    assert [type(event.payload) for event in events] == [ContentEvent, DoneEvent]
    assert session.cancelled is True
    assert (await handle.result()).run_id == "sdk-stream"


@pytest.mark.asyncio
async def test_sdk_handle_pauses_and_resumes_before_the_next_kernel_action() -> None:
    session = _Session()
    handle = await AgentClient(session).start(
        RunRequest("sdk-pause", "sdk-session", "Pause this"),
    )

    await handle.send(ControlCommand("pause"))
    stream = handle.events()
    next_event = asyncio.create_task(stream.__anext__())
    await asyncio.sleep(0)

    assert handle.control_state == "paused"
    assert not next_event.done()

    await handle.send(ControlCommand("resume"))
    assert (await next_event).payload.content == "answer"
    await stream.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("option_id", ["approve", "approve_session", "reject"])
async def test_sdk_permission_response_controls_real_file_access(tmp_path, monkeypatch, option_id):
    from pathlib import Path
    from box_agent.agent_session import AgentSession
    from box_agent.config import AgentConfig, Config, LLMConfig, ToolsConfig
    from box_agent.events import PermissionRequestEvent, ToolCallResult
    from box_agent.schema import FunctionCall, StreamEvent, ToolCall
    from box_agent.tools.file_tools import ReadTool
    from box_agent.tools.permissions import CapabilityPolicy, PermissionEngine

    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    source = tmp_path / "outside" / "data.txt"
    source.parent.mkdir()
    source.write_text("permission proof", encoding="utf-8")
    store = GrantStore()
    engine = PermissionEngine(CapabilityPolicy(), workspace, grant_store=store)
    reader = ReadTool(str(workspace), permission_engine=engine)

    class Model:
        calls = 0

        async def generate_stream(self, **kwargs):
            self.calls += 1
            if self.calls == 1:
                yield StreamEvent(type="finish", finish_reason="tool_use", tool_calls=[
                    ToolCall(id="read-1", type="function", function=FunctionCall(
                        name="read_file", arguments={"path": str(source)},
                    )),
                ])
            else:
                yield StreamEvent(type="text", delta="done")
                yield StreamEvent(type="finish", finish_reason="stop")

    config = Config(
        llm=LLMConfig(api_key="test"),
        agent=AgentConfig(workspace_dir=str(workspace), max_steps=2, enable_memory_extraction=False),
        tools=ToolsConfig(enable_mcp=False, enable_skills=False),
    )
    session = AgentSession.create(
        config=config, llm_client=Model(), system_prompt="system", tools=[reader],
        grant_store=store, permission_engine=engine,
    )
    broker = PermissionBroker(run_id="file-run", on_request=lambda _: None)
    handle = await AgentClient(session).start(
        RunRequest("file-run", "session", "read the file"),
        options=session.build_run_options(permission_negotiator=broker, logger=None),
    )
    results = []
    try:
        async with handle:
            async for envelope in handle.events():
                event = envelope.payload
                if isinstance(event, PermissionRequestEvent) and event.request_id:
                    await handle.send(ControlCommand.permission_response(event.request_id, option_id=option_id))
                if isinstance(event, ToolCallResult):
                    results.append(event)
        assert len(results) == 1
        assert results[0].success is (option_id != "reject")
        if option_id != "reject":
            assert "permission proof" in results[0].content
        assert not store.has_filesystem_dir_grant(tmp_path / "unrelated.txt")
        await AgentClient(session).run(
            RunRequest("continuation", "session"),
            options=session.build_run_options(logger=None),
        )
        assert store.has_filesystem_dir_grant(source) is (option_id != "reject")
        assert store.prompt_path_denied(source.resolve()) is (option_id == "reject")
        # A fresh SDK user turn clears only temporary grants in this same store.
        await AgentClient(session).run(
            RunRequest("next", "session", "next turn"),
            options=session.build_run_options(logger=None),
        )
        assert store.has_filesystem_dir_grant(source) is (option_id == "approve_session")
        assert not store.prompt_path_denied(source.resolve())
    finally:
        await session.aclose()


@pytest.mark.asyncio
async def test_sdk_handle_routes_permission_response_to_pending_request() -> None:
    session = _Session()

    async def run_events(*, options=None):
        assert isinstance(options.permission_negotiator, PermissionBroker)
        approved = await options.permission_negotiator.negotiate({
            "scope": "filesystem",
            "requested_scope": "workspace",
        })
        yield DoneEvent(
            stop_reason=StopReason.END_TURN,
            final_content="approved" if approved else "denied",
        )

    session.run_events = run_events
    broker = PermissionBroker(run_id="sdk-permission", on_request=lambda _request: None)
    options = _Options(permission_negotiator=broker)
    handle = await AgentClient(session).start(
        RunRequest("sdk-permission", "sdk-session", "Check permission"),
        options=options,
    )

    stream = handle.events()
    permission = await stream.__anext__()
    request_id = permission.payload.request_id
    assert request_id
    await handle.send(ControlCommand(
        "permission_response",
        request_id=request_id,
        payload={"approved": True},
    ))
    done = await stream.__anext__()
    assert done.payload.final_content == "approved"
    await stream.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize('utility', [False, True])
async def test_sdk_adds_language_hint_without_changing_request_or_routing(utility):
    class Session(_Session):
        def build_run_options(self, **overrides):
            self.routing_text = overrides['current_turn_text']
            return _Options()

    session = Session()
    session.utility_session = utility
    text = 'Write a short product blurb based on product.md and save it as blurb.md.'
    request = RunRequest('hint-run', 'hint-session', text)
    await AgentClient(session).run(request)
    assert request.user_message == session.routing_text == text
    assert ('[Deliverable language: English.' in session.agent.messages[0]) is (not utility)


@pytest.mark.asyncio
async def test_sdk_synthetic_continuation_preserves_message_without_language_hint():
    session = _Session()
    text = 'Please continue this task and save the completed report in the workspace.'
    await AgentClient(session).run(RunRequest(
        'continuation-run', 'hint-session', text, metadata={'synthetic_continuation': True},
    ))
    assert session.agent.messages == [text]


@pytest.mark.asyncio
@pytest.mark.parametrize('utility', [False, True])
@pytest.mark.parametrize('synthetic_continuation', [False, True])
async def test_sdk_credential_notice_respects_utility_and_continuation_opt_out(utility, synthetic_continuation):
    session = _Session()
    session.utility_session = utility
    text = 'password: fixture-password-not-real'
    await AgentClient(session).run(RunRequest(
        'credential-run', 'session', text,
        metadata={'synthetic_continuation': synthetic_continuation},
    ))
    assert ('[敏感信息' in session.agent.messages[0]) is (not utility and not synthetic_continuation)
    assert session.agent.messages[0].startswith(text)


@pytest.mark.asyncio
async def test_sdk_session_without_session_log_reads_back_its_own_tool_results(tmp_path, monkeypatch):
    """Persisted results stay readable for their own session, never for another."""
    from box_agent.agent_session import AgentSession
    from box_agent.config import AgentConfig, Config, LLMConfig, ToolsConfig
    from box_agent.events import ToolCallResult
    from box_agent.schema import FunctionCall, StreamEvent, ToolCall
    from box_agent.tool_result_storage import _safe_path_segment
    from box_agent.tools.file_tools import ReadTool
    from box_agent.tools.permissions import CapabilityPolicy, PermissionEngine

    from pathlib import Path

    monkeypatch.delenv("BOX_AGENT_HOME", raising=False)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    profile = tmp_path / ".box-agent"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    sessions = profile / "sessions"
    mine = sessions / _safe_path_segment("sdk-session", "local") / "tool-results" / "call-1.txt"
    theirs = sessions / _safe_path_segment("other-session", "local") / "tool-results" / "call-1.txt"
    for path, text in ((mine, "my full result"), (theirs, "their result")):
        path.parent.mkdir(parents=True)
        path.write_text(text, encoding="utf-8")
    store = GrantStore()
    engine = PermissionEngine(CapabilityPolicy(), workspace, grant_store=store)
    # No Session Log: scratch lives under the profile and no session ID is known yet.
    scoped = engine.with_session_scratch(profile / "scratch" / "abc123")
    reader = ReadTool(str(workspace), permission_engine=scoped)

    class Model:
        calls = 0

        async def generate_stream(self, **kwargs):
            self.calls += 1
            if self.calls == 1:
                yield StreamEvent(type="finish", finish_reason="tool_use", tool_calls=[
                    ToolCall(id="read-mine", type="function", function=FunctionCall(
                        name="read_file", arguments={"path": str(mine)})),
                    ToolCall(id="read-theirs", type="function", function=FunctionCall(
                        name="read_file", arguments={"path": str(theirs)})),
                ])
            else:
                yield StreamEvent(type="text", delta="done")
                yield StreamEvent(type="finish", finish_reason="stop")

    config = Config(
        llm=LLMConfig(api_key="test"),
        agent=AgentConfig(workspace_dir=str(workspace), max_steps=2, enable_memory_extraction=False),
        tools=ToolsConfig(enable_mcp=False, enable_skills=False),
    )
    session = AgentSession.create(
        config=config, llm_client=Model(), system_prompt="system", tools=[reader],
        grant_store=store, permission_engine=engine,
    )
    assert session.agent.session_log is None
    results = {}
    try:
        handle = await AgentClient(session).start(
            RunRequest("read-run", "sdk-session", "read my result"),
        )
        async with handle:
            async for envelope in handle.events():
                if isinstance(envelope.payload, ToolCallResult):
                    results[envelope.payload.tool_call_id] = envelope.payload
    finally:
        await session.aclose()
    assert results["read-mine"].success, results["read-mine"].error
    assert "my full result" in results["read-mine"].content
    assert not results["read-theirs"].success
    assert "their result" not in (results["read-theirs"].content or "")


def test_session_results_binding_only_adds_read_access_for_bound_runs(tmp_path, monkeypatch):
    from box_agent.tools.permissions import CapabilityPolicy, FILESYSTEM_READ, FILESYSTEM_WRITE, PermissionEngine

    profile = tmp_path / "profile"
    monkeypatch.setenv("BOX_AGENT_HOME", str(profile))
    scoped = PermissionEngine(CapabilityPolicy(), tmp_path / "ws").with_session_scratch(profile / "scratch" / "x")
    results = lambda sid: str(profile / "sessions" / sid / "tool-results" / "r.txt")  # noqa: E731
    assert not scoped.check(FILESYSTEM_READ, {"path": results("a")}, "read_file").allowed
    scoped.bind_session_results("a")
    scoped.bind_session_results("child")  # a sub-agent run sharing these tools
    for sid in ("a", "child"):
        assert scoped.check(FILESYSTEM_READ, {"path": results(sid)}, "read_file").allowed
        assert not scoped.check(FILESYSTEM_WRITE, {"path": results(sid)}, "write_file").allowed
    assert not scoped.check(FILESYSTEM_READ, {"path": results("other")}, "read_file").allowed



@pytest.mark.asyncio
async def test_run_binds_session_results_for_a_non_dict_tool_catalog(tmp_path, monkeypatch):
    """A custom ToolCatalogPort iterates names; binding must reach the tools themselves."""
    from box_agent.core import run_agent_loop
    from box_agent.schema import Message, StreamEvent
    from box_agent.tools.permissions import CapabilityPolicy, FILESYSTEM_READ, PermissionEngine

    profile = tmp_path / "profile"
    monkeypatch.setenv("BOX_AGENT_HOME", str(profile))
    scoped = PermissionEngine(CapabilityPolicy(), tmp_path / "ws").with_session_scratch(profile / "scratch" / "x")

    from box_agent.tools.file_tools import ReadTool

    (tmp_path / "ws").mkdir()

    class Catalog:
        def __init__(self):
            self._tools = {"read_file": ReadTool(str(tmp_path / "ws"), permission_engine=scoped)}
        def __contains__(self, name): return name in self._tools
        def __getitem__(self, name): return self._tools[name]
        def __setitem__(self, name, tool): self._tools[name] = tool
        def __delitem__(self, name): del self._tools[name]
        def __iter__(self): return iter(self._tools)
        def __len__(self): return len(self._tools)
        def values(self): return self._tools.values()
        def items(self): return self._tools.items()
        def get(self, name): return self._tools.get(name)

    class Model:
        async def generate_stream(self, **kwargs):
            yield StreamEvent(type="text", delta="done")
            yield StreamEvent(type="finish", finish_reason="stop")

    async for _ in run_agent_loop(llm=Model(), messages=[Message(role="user", content="hi")],
                                  tools=Catalog(), max_steps=1, session_id="catalog-session"):
        pass
    result = profile / "sessions" / "catalog-session" / "tool-results" / "r.txt"
    assert scoped.check(FILESYSTEM_READ, {"path": str(result)}, "read_file").allowed
