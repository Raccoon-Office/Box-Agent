"""Desktop hosts retain interaction; headless ACP uses allowed defaults."""

import asyncio
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace

import pytest

from acp.schema import Implementation

from box_agent.acp import BoxACPAgent
from box_agent.config import AgentConfig, Config, LLMConfig, ToolsConfig
from box_agent.schema import FunctionCall, LLMResponse, StreamEvent, ToolCall
from tests.acp_helpers import acp_params
from tests.acp_host.probe import AcpHostProbe
from tests.test_acp import DummyConn, EchoTool, discover_tool, invoke_discovered_tool


class DecisionWorkflowLLM:
    def __init__(self, outline_overrides=None):
        self.outline_overrides = outline_overrides or {}
        self.requests = []
        self.prefix = ""

    async def generate(self, messages, tools=None, **kwargs):
        return LLMResponse(content="general", finish_reason="stop")

    async def generate_stream(self, messages, tools=None, **kwargs):
        self.requests.append([message.model_copy(deep=True) for message in messages])
        completed = {message.tool_call_id for message in messages if message.role == "tool"}
        completed = {identifier.removeprefix(self.prefix) for identifier in completed
                     if identifier and identifier.startswith(self.prefix)}
        if "mode-choice" not in completed or "outline-choice" not in completed:
            outline = "mode-choice" in completed
            default = "approve" if outline else "design"
            arguments = {
                "question": "Continue with the outline?" if outline else "Select a mode",
                "decision_kind": "outline_confirmation" if outline else "presentation_mode",
                "options": [{"id": default, "label": default},
                            {"id": "revise" if outline else "fast", "label": "alternative"}],
                "default_option_id": default,
                "requested_auto_submit_seconds": 60 if outline else 30,
                "risk_level": "low", "reversible": True, "preserves_user_intent": True,
            }
            if outline:
                arguments.update(self.outline_overrides)
                arguments = {key: value for key, value in arguments.items() if value is not None}
            invocation = ToolCall(id=self.prefix + ("outline-choice" if outline else "mode-choice"), type="function",
                function=FunctionCall(name="request_user_decision", arguments=arguments))
        elif "after-choices" not in completed:
            invocation = ToolCall(id=self.prefix + "after-choices", type="function",
                function=FunctionCall(name="echo", arguments={"text": "choices completed"}))
        else:
            yield StreamEvent(type="text", delta="choices completed")
            yield StreamEvent(type="finish", finish_reason="stop")
            return
        yield StreamEvent(type="finish", finish_reason="tool_use", tool_calls=[invocation])


def make_host(tmp_path, model=None, *, version=1):
    config = Config(llm=LLMConfig(api_key="test-key"),
        agent=AgentConfig(workspace_dir=str(tmp_path), max_steps=6, tool_interface_version=version,
                          enable_memory=False, enable_memory_extraction=False),
        tools=ToolsConfig(enable_file_tools=False, enable_bash=False, enable_mcp=False,
                          enable_skills=False, enable_sub_agent=False, enable_plan=False))
    conn = DummyConn()
    model = model or DecisionWorkflowLLM()
    return BoxACPAgent(conn, config, model, [EchoTool()], "system"), conn, model


async def new_session(host, meta):
    return await host.new_session(**acp_params(SimpleNamespace(
        cwd=None, field_meta={"session_mode": "general", **meta})))


async def prompt(host, identifier, meta=None):
    return await host.prompt(**acp_params(SimpleNamespace(sessionId=identifier,
        prompt=[{"text": "Run the mode and outline workflow, then echo the result."}],
        field_meta=meta or {})))


def decisions(conn):
    return [update.update.rawOutput for update in conn.updates
            if isinstance(getattr(update.update, "rawOutput", None), dict)
            and update.update.rawOutput.get("type") == "user_decision_request"]


DESKTOP_INFO = {"name": "@raccoon/office-desktop", "platform": "desktop-macos-arm64",
                "version": "v1.3.0", "channel": "official"}


@pytest.mark.asyncio
@pytest.mark.parametrize("platform", ["desktop-macos-arm64", "desktop-windows-x64", "desktop-linux-x64"])
@pytest.mark.parametrize("location", ["session", "initialize", "partial_session"])
async def test_desktop_hosts_keep_interaction_without_new_flags(tmp_path, platform, location):
    host, conn, model = make_host(tmp_path)
    info = {**DESKTOP_INFO, "platform": platform}
    try:
        meta = {"autoApprovePlan": True}
        if location == "session":
            meta["host_client_info"] = info
        else:
            await host.initialize(protocol_version=1, hostClientInfo=info)
            if location == "partial_session":
                meta["host_client_info"] = {"name": "session-without-platform"}
        session = await new_session(host, meta)
        response = await prompt(host, session.sessionId, {"user_decision_mode": "auto_default"})
        assert response.field_meta["runStatus"] == "waiting_for_user"
        assert len(model.requests) == 1
        assert decisions(conn)[-1]["status"] == "waiting"
        assert "user_decision_mode" not in session.field_meta
    finally:
        await host.aclose()


@pytest.mark.asyncio
async def test_desktop_host_keeps_both_manual_choices_and_continues_after_replies(tmp_path):
    host, conn, model = make_host(tmp_path)
    try:
        await host.initialize(protocol_version=1, hostClientInfo=DESKTOP_INFO)
        session = await new_session(host, {})
        response = await prompt(host, session.sessionId)
        for kind, call_id, selected in [("presentation_mode", "mode-choice", "design"),
                                        ("outline_confirmation", "outline-choice", "approve")]:
            assert response.field_meta["runStatus"] == "waiting_for_user"
            decision = decisions(conn)[-1]
            assert decision["decisionKind"] == kind
            assert decision["status"] == "waiting"
            response = await prompt(host, session.sessionId, {"user_decision": {
                "request_id": decision["requestId"], "tool_call_id": call_id,
                "decision_kind": kind, "selected_option_id": selected, "trigger": "user"}})
        assert response.field_meta["runStatus"] == "completed"
        assert len(model.requests) == 4
        assert not any(item["status"] == "auto_submitted" for item in decisions(conn))
    finally:
        await host.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode, expected", [("auto_default", "completed"), ("interactive", "waiting_for_user")])
async def test_explicit_session_mode_overrides_desktop_default(tmp_path, mode, expected):
    host, _, _ = make_host(tmp_path)
    try:
        await host.initialize(protocol_version=1, hostClientInfo=DESKTOP_INFO)
        session = await new_session(host, {"user_decision_mode": mode})
        assert (await prompt(host, session.sessionId)).field_meta["runStatus"] == expected
        assert session.field_meta["user_decision_mode"] == mode
    finally:
        await host.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("restore_method", ["resume_session", "load_session"])
async def test_desktop_connection_keeps_interaction_when_restoring_without_metadata(tmp_path, restore_method):
    host, conn, model = make_host(tmp_path)
    try:
        await host.initialize(protocol_version=1, hostClientInfo=DESKTOP_INFO)
        session = await new_session(host, {"session_id": "desktop-restored"})
        assert (await prompt(host, session.sessionId)).field_meta["runStatus"] == "waiting_for_user"
        await getattr(host, restore_method)(cwd=str(tmp_path), session_id=session.sessionId)
        model.prefix = "restored-"
        assert (await prompt(host, session.sessionId)).field_meta["runStatus"] == "waiting_for_user"
        assert decisions(conn)[-1]["status"] == "waiting"
    finally:
        await host.aclose()


@pytest.mark.asyncio
async def test_standard_acp_program_name_does_not_imply_a_desktop_ui(tmp_path):
    host, _, _ = make_host(tmp_path)
    try:
        await host.initialize(protocol_version=1,
                              client_info=Implementation(name="@raccoon/office-desktop", version="1.3.0"))
        session = await new_session(host, {"host_client_info": {"name": "@raccoon/office-desktop",
                                                              "platform": "server-linux-x64"}})
        assert (await prompt(host, session.sessionId)).field_meta["runStatus"] == "completed"
    finally:
        await host.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("meta", [None, {}, {"autoApprovePlan": True},
                                   {"user_decision_mode": "auto_default"}])
async def test_acp_completes_both_choices_in_one_prompt_by_default(tmp_path, meta):
    host, conn, model = make_host(tmp_path)
    try:
        initialized = await host.initialize(protocol_version=1)
        session = (await host.new_session(**acp_params(SimpleNamespace(cwd=None, field_meta=None)))
                   if meta is None else await new_session(host, meta))
        response = await prompt(host, session.sessionId)
        assert response.field_meta["runStatus"] == "completed"
        assert initialized.field_meta["user_decision_defaults"]["versions"] == [1]
        if meta and "user_decision_mode" in meta:
            assert session.field_meta["user_decision_mode"] == "auto_default"
        assert len(model.requests) == 4
        resolved = {item["decisionKind"]: item for item in decisions(conn)}
        assert set(resolved) == {"presentation_mode", "outline_confirmation"}
        assert all(item["status"] == "auto_submitted" for item in resolved.values())
        assert resolved["presentation_mode"]["selectedOptionId"] == "design"
        assert resolved["outline_confirmation"]["selectedOptionId"] == "approve"
        assert all("[HOST_USER_DECISION_RESPONSE]" in str(model.requests[index])
                   for index in (1, 2))
    finally:
        await host.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("meta", [
    {"user_decision_mode": "interactive"}, {"user_decision_mode": "unknown"},
    {"user_decision_mode": None}, {"user_decision_mode": True},
    {"user_decision_mode": {"mode": "auto_default"}}])
async def test_acp_keeps_explicit_interaction_and_invalid_modes_interactive(tmp_path, meta):
    host, conn, model = make_host(tmp_path)
    try:
        session = await new_session(host, meta)
        assert session.field_meta.get("user_decision_mode", "interactive") == "interactive"
        response = await prompt(host, session.sessionId, {"user_decision_mode": "auto_default"})
        assert response.field_meta["runStatus"] == "waiting_for_user"
        assert len(model.requests) == 1
        assert decisions(conn)[-1]["status"] == "waiting"
    finally:
        await host.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("overrides", [
    {"default_option_id": None, "requested_auto_submit_seconds": None,
     "risk_level": None, "reversible": None, "preserves_user_intent": None},
    {"default_option_id": None, "requested_auto_submit_seconds": None},
    {"risk_level": "medium"}, {"risk_level": "high"},
    {"reversible": False}, {"preserves_user_intent": False},
    {"decision_kind": "publish"}, {"decision_kind": "delete"},
])
async def test_auto_default_acp_still_waits_without_a_policy_allowed_default(tmp_path, overrides):
    host, conn, model = make_host(tmp_path, DecisionWorkflowLLM(overrides))
    try:
        session = await new_session(host, {})
        response = await prompt(host, session.sessionId)
        assert response.field_meta["runStatus"] == "waiting_for_user"
        assert len(model.requests) == 2
        assert decisions(conn)[-1]["status"] == "waiting"
        assert decisions(conn)[-1]["autoSubmit"]["allowed"] is False
    finally:
        await host.aclose()


@pytest.mark.asyncio
async def test_real_stdio_auto_defaults_preserve_manual_waits_and_cancellation():
    repository = Path(__file__).resolve().parents[1]
    workspace = repository / "workspace"
    workspace.mkdir(exist_ok=True)
    with TemporaryDirectory(prefix="decision-defaults-", dir=workspace) as folder:
        root = Path(folder)
        cwd = root / "profile" / "workspaces"
        probe = AcpHostProbe(command=[sys.executable, "-m", "tests.desktop_runtime_fixture"],
            cwd=repository, env={"BOX_AGENT_DESKTOP_TEST_ROOT": str(root)}, timeout_s=30)
        await probe.start()
        try:
            initialized = await probe.initialize()
            assert initialized["_meta"]["user_decision_defaults"]["versions"] == [1]
            interactive = await probe.session_new(cwd=str(cwd),
                meta={"hostClientInfo": DESKTOP_INFO})
            automatic = await probe.session_new(cwd=str(cwd))
            waiting = await probe.session_prompt(interactive, "fixture:decision_defaults")
            assert waiting["_meta"]["runStatus"] == "waiting_for_user"
            completed = await probe.session_prompt(automatic, "fixture:decision_defaults")
            assert completed["_meta"]["runStatus"] == "completed"
            manual = await probe.session_new(cwd=str(cwd))
            waiting = await probe.session_prompt(manual, "fixture:decision_manual")
            assert waiting["_meta"]["runStatus"] == "waiting_for_user"
            results = [json.loads(line) for line in (root / "results.jsonl").read_text().splitlines()]
            assert [result["executions"] for result in results] == [[],
                [{"tool": "fixture_count", "n": 2}], []]
            cancellable = await probe.session_new(cwd=str(cwd))
            running = asyncio.create_task(probe.session_prompt(cancellable, "fixture:decision_cancel"))

            async def wait_until_both_defaults_resolved():
                while not (root / "decision-ready").exists():
                    await asyncio.sleep(0.01)

            await asyncio.wait_for(wait_until_both_defaults_resolved(), 10)
            await probe.session_cancel(cancellable)
            cancelled = await running
            assert cancelled["stopReason"] == "cancelled"
            peer = await probe.session_new(cwd=str(cwd))
            completed = await probe.session_prompt(peer, "fixture:decision_defaults")
            assert completed["_meta"]["runStatus"] == "completed"
            results = [json.loads(line) for line in (root / "results.jsonl").read_text().splitlines()]
            assert results[-2]["executions"] == []
        finally:
            await probe.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("restore_method", ["resume_session", "load_session"])
async def test_rebinding_uses_auto_defaults_unless_interaction_is_requested(tmp_path, restore_method):
    host, conn, model = make_host(tmp_path)
    try:
        session = await new_session(host, {"session_id": "rebind"})
        assert (await prompt(host, session.sessionId)).field_meta["runStatus"] == "completed"
        restore = getattr(host, restore_method)
        await restore(cwd=str(tmp_path), session_id=session.sessionId)
        model.prefix = "resumed-"
        assert (await prompt(host, session.sessionId)).field_meta["runStatus"] == "completed"
        restored = await restore(cwd=str(tmp_path), session_id=session.sessionId,
                                 user_decision_mode="interactive")
        assert restored.field_meta["user_decision_mode"] == "interactive"
        model.prefix = "interactive-"
        assert (await prompt(host, session.sessionId)).field_meta["runStatus"] == "waiting_for_user"
        assert decisions(conn)[-1]["status"] == "waiting"
        await restore(cwd=str(tmp_path), session_id=session.sessionId)
        model.prefix = "default-"
        assert (await prompt(host, session.sessionId)).field_meta["runStatus"] == "completed"
    finally:
        await host.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("version", [1, 2])
async def test_auto_default_does_not_answer_missing_facts(tmp_path, version):
    class MissingInputLLM(DecisionWorkflowLLM):
        async def generate_stream(self, messages, tools=None, **kwargs):
            name = "request_user_input"
            arguments = {"question": "Which reporting year?", "missing_fields": ["year"]}
            if version == 1:
                call = ToolCall(id="missing-facts", type="function", function=FunctionCall(
                    name=name, arguments=arguments))
            elif any(m.role == "tool" and m.name == "tool_search" for m in messages):
                call = invoke_discovered_tool(messages, name, "missing-facts", **arguments)
            else:
                call = discover_tool(name)
            yield StreamEvent(type="finish", finish_reason="tool_use", tool_calls=[call])

    host, conn, _ = make_host(tmp_path, MissingInputLLM(), version=version)
    try:
        session = await new_session(host, {})
        assert (await prompt(host, session.sessionId)).field_meta["runStatus"] == "waiting_for_user"
        assert any(getattr(update.update, "rawOutput", {}).get("type") == "user_input_request"
                   for update in conn.updates if isinstance(getattr(update.update, "rawOutput", None), dict))
    finally:
        await host.aclose()
