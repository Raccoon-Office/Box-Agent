import asyncio
import base64
import json
from io import BytesIO
from time import perf_counter, time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from acp.schema import RequestPermissionResponse
from PIL import Image

from box_agent.acp.billing import BillingConfirmation
from box_agent.auth import HostedAuthRequiredError, refresh_hosted_auth_token_if_needed
from box_agent.run_control import RunControl
from box_agent.schema import StreamEvent
from box_agent.tools.billing import confirm_billing, confirmation
from box_agent.tools.image_generation_tool import GenerateImageTool
from box_agent.tools.base import ToolResult


@pytest.mark.asyncio
@pytest.mark.parametrize("private", [False, True])
@pytest.mark.parametrize("approved", [False, True])
async def test_billing_confirmation_respects_host_decision_in_each_deployment(monkeypatch, private, approved):
    from box_agent.acp import _request_org_scope

    monkeypatch.setenv("RACCOON_PRIVATE_DEPLOYMENT", str(private).lower())
    callback = AsyncMock(return_value=approved)
    token = confirmation.set(callback)
    try:
        with _request_org_scope({"org": None}):
            assert await confirm_billing("image_generation") is approved
    finally:
        confirmation.reset(token)
    callback.assert_awaited_once_with("image_generation")


@pytest.mark.asyncio
@pytest.mark.parametrize('decision', ['approve', 'approve_session', 'reject', 'cancelled'])
@pytest.mark.parametrize('edit', [False, True])
async def test_image_waits_for_host_decision_before_request(tmp_path, monkeypatch, decision, edit):
    waiting = asyncio.Event()
    reply = asyncio.Event()
    requests = []

    async def request_permission(**kwargs):
        requests.append(kwargs)
        waiting.set()
        await reply.wait()
        outcome = (
            {'outcome': 'cancelled'} if decision == 'cancelled'
            else {'outcome': 'selected', 'optionId': decision}
        )
        return RequestPermissionResponse.model_validate({'outcome': outcome})

    conn = SimpleNamespace(request_permission=request_permission)
    tool = GenerateImageTool(
        workspace_dir=str(tmp_path),
        endpoint='https://xiaohuanxiong.com/api/web/llm/v2/images/gen',
        api_key='', allow_full_access=True,
    )
    network = AsyncMock(return_value=(b'png', 'image/png'))
    monkeypatch.setattr(tool, '_request_image', network)
    monkeypatch.setattr(tool, '_request_image_edit', network)
    monkeypatch.setattr('box_agent.tools.image_generation_tool.apply_text_watermark', lambda data, *a, **k: (data, {}))
    reference = tmp_path / 'reference.png'
    reference.write_bytes(b'png')
    token = confirmation.set(BillingConfirmation(conn, 'acp-session', 'turn-1', lambda: True, control=RunControl()))
    try:
        task = asyncio.create_task(tool.execute(
            prompt='draw', output_path='out.png',
            reference_images=[str(reference)] if edit else None,
        ))
    finally:
        confirmation.reset(token)
    await asyncio.wait_for(waiting.wait(), 2)
    assert network.await_count == 0
    assert requests[0]['tool_call'].raw_input['turnId'] == 'turn-1'
    reply.set()
    result = await task
    allowed = decision in {'approve', 'approve_session'}
    assert result.success == allowed
    assert network.await_count == int(allowed)
    assert (tmp_path / 'out.png').exists() == allowed
    assert result.permission_request is None
    if not allowed:
        assert "no image request was sent" in result.error
        assert "call generate_image directly again" in result.error
        assert "call_tool" in result.error and "generate_image tool_ref" in result.error
        assert "request_user_decision" in result.error


@pytest.mark.asyncio
async def test_cancelled_and_inactive_confirmation_do_not_allow_execution(tmp_path, monkeypatch):
    called = asyncio.Event()
    async def request_permission(**kwargs):
        called.set()
        await asyncio.Future()
    callback = BillingConfirmation(
        SimpleNamespace(request_permission=request_permission), 's', 't', lambda: True, control=RunControl(),
    )
    task = asyncio.create_task(callback('image_generation'))
    await called.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    inactive = BillingConfirmation(
        SimpleNamespace(request_permission=AsyncMock()), 's', 't', lambda: False, control=RunControl(),
    )
    assert not await inactive('image_generation')
    inactive.connection.request_permission.assert_not_awaited()


@pytest.mark.asyncio
async def test_billing_errors_fail_closed_and_calls_are_not_coalesced():
    conn = SimpleNamespace(request_permission=AsyncMock(side_effect=TimeoutError))
    callback = BillingConfirmation(conn, 's', 't', lambda: True, control=RunControl())
    assert await asyncio.gather(callback('image_generation'), callback('image_generation')) == [False, False]
    assert conn.request_permission.await_count == 2
    calls = conn.request_permission.call_args_list
    assert calls[0].kwargs['tool_call'].tool_call_id != calls[1].kwargs['tool_call'].tool_call_id


@pytest.mark.asyncio
async def test_post_generation_permission_failure_does_not_offer_automatic_regeneration(tmp_path, monkeypatch):
    tool = GenerateImageTool(workspace_dir=str(tmp_path), endpoint='https://images.example/v1/images/generations')
    network = AsyncMock(return_value=(b'png', 'image/png'))
    monkeypatch.setattr(tool, '_request_image', network)
    checks = iter([None, ToolResult(success=False, error='outside workspace', permission_request={'scope': 'filesystem'})])
    monkeypatch.setattr(tool, '_check_write_permission', lambda path: next(checks))
    result = await tool.execute(prompt='draw', output_path='out.png')
    assert not result.success
    assert result.permission_request is None
    assert network.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["approve", "reject", "cancel_without_host_reply"])
async def test_acp_image_permission_waits_and_finishes_in_same_turn_with_full_access(tmp_path, monkeypatch, decision):
    from tests.test_acp import (
        BoxACPAgent, DummyConn, ImageGenerationLLM, Config, AgentConfig, ToolsConfig,
        LLMConfig, ImageGenerationConfig, acp_params,
    )

    waiting = asyncio.Event()
    reply = asyncio.Event()
    permission_cancelled = asyncio.Event()
    async def permission(**kwargs):
        waiting.set()
        try:
            await reply.wait()
        except asyncio.CancelledError:
            permission_cancelled.set()
            raise
        return RequestPermissionResponse.model_validate({
            "outcome": {"outcome": "selected", "optionId": decision},
        })
    conn = DummyConn()
    conn.request_permission = AsyncMock(side_effect=permission)
    network = AsyncMock(return_value=(b'png', 'image/png'))
    monkeypatch.setattr(GenerateImageTool, '_request_image', network)
    monkeypatch.setattr('box_agent.tools.image_generation_tool.apply_text_watermark', lambda data, *a, **k: (data, {}))
    config = Config(
        llm=LLMConfig(api_key='test'),
        agent=AgentConfig(max_steps=3, workspace_dir=str(tmp_path)),
        tools=ToolsConfig(enable_sub_agent=False, enable_mcp=False, enable_skills=False),
        image_generation=ImageGenerationConfig(
            endpoint='https://xiaohuanxiong.com/api/web/llm/v2/images/gen',
        ),
    )
    agent = BoxACPAgent(conn, config, ImageGenerationLLM(), [], 'system')
    session = await agent.new_session(**acp_params(SimpleNamespace(
        cwd=str(tmp_path), field_meta={'permission_mode': 'full_access'},
    )))
    task = asyncio.create_task(agent.prompt(**acp_params(SimpleNamespace(
        sessionId=session.sessionId, prompt=[{'text': 'draw an image'}],
        field_meta={'turn_id': 'test-turn'},
    ))))
    try:
        await asyncio.wait_for(waiting.wait(), 2)
        assert not task.done()
        network.assert_not_awaited()
        assert conn.request_permission.await_count == 1
        raw = conn.request_permission.call_args.kwargs['tool_call'].raw_input
        assert set(raw) == {'scope', 'requestedScope', 'turnId', 'invocationId', 'org'}
        assert raw['org'] is None
        assert raw['scope'] == 'billing'
        assert raw['turnId'] == 'test-turn'
        if decision == "cancel_without_host_reply":
            await agent.cancel(session.sessionId)
        else:
            reply.set()
        result = await asyncio.wait_for(task, 3)
        if decision == "cancel_without_host_reply":
            assert result.stopReason == "cancelled"
            assert permission_cancelled.is_set()
            assert not reply.is_set()
        else:
            assert result.stopReason == 'end_turn'
            assert result.field_meta['runStatus'] == 'completed'
        assert network.await_count == int(decision == 'approve')
        assert (tmp_path / 'image.png').exists() == (decision == 'approve')
        assert confirmation.get() is None
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await agent._sessions[session.sessionId].aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", [
    "complete", "cancel", "account_change", "account_change_during_refresh",
    "refresh_after_401", "refresh_before_send", "refresh_from_other_call",
    "account_change_during_other_refresh", "image_failure",
])
async def test_acp_hosted_image_http_requests_overlap_after_approval(tmp_path, monkeypatch, scenario):
    from tests.test_acp import (
        BoxACPAgent, DummyConn, DoneLLM, Config, AgentConfig, ToolsConfig,
        LLMConfig, ImageGenerationConfig, acp_params, discover_tool, invoke_discovered_tool,
    )

    prompts = [f"image-{index}" for index in range(7)]
    denied, waiting = prompts[1], prompts[-1]
    expected_outputs = set(prompts) - {denied}
    failed = prompts[2] if scenario == "image_failure" else None
    if failed is not None:
        expected_outputs.remove(failed)
    approved, permission_ids = set(), []
    last_check, approve_last, permission_cancelled = (asyncio.Event() for _ in range(3))
    saturation, release, earlier_finished = (asyncio.Event() for _ in range(3))
    over_limit = asyncio.Event()
    arrivals, completions = {}, {}
    connections = set()
    refresh_requests = []
    rejected_for_refresh = set()
    peak = 0

    def expiring_token(seconds):
        claims = base64.urlsafe_b64encode(json.dumps({"exp": int(time()) + seconds}).encode())
        return "fixture." + claims.decode().rstrip("=") + ".signature"

    old_token = expiring_token(60) if scenario == "refresh_before_send" else "fixture-token"
    new_token = expiring_token(3600)
    retry_on_401 = scenario in {"refresh_after_401", "account_change_during_refresh"}
    refresh_from_other_call = scenario in {"refresh_from_other_call", "account_change_during_other_refresh"}
    change_during_refresh = scenario in {"account_change_during_refresh", "account_change_during_other_refresh"}
    refresh_enabled = retry_on_401 or scenario == "refresh_before_send" or refresh_from_other_call
    expected_token = new_token if refresh_enabled and not refresh_from_other_call else old_token
    replacement_auth = {"access_token": "other-token", "office_identity": "fixture-team"}

    class ImageBatchLLM(DoneLLM):
        async def generate_stream(self, messages, tools=None, **kwargs):
            if not self.calls:
                self.calls += 1
                yield StreamEvent(type="finish", finish_reason="tool_use", tool_calls=[discover_tool("generate_image")])
                return
            if self.calls > 1:
                async for event in super().generate_stream(messages, tools, **kwargs):
                    yield event
                return
            self.calls += 1
            yield StreamEvent(type="finish", finish_reason="tool_use", tool_calls=[
                invoke_discovered_tool(messages, "generate_image", prompt, prompt=prompt, output_path=f"{prompt}.png")
                for prompt in prompts
            ])

    async def permission(**kwargs):
        request = kwargs["tool_call"]
        prompt = prompts[len(permission_ids)]
        permission_ids.append(request.tool_call_id)
        assert request.raw_input["requestedScope"] == "image_generation"
        if prompt == waiting:
            last_check.set()
            try:
                await approve_last.wait()
            except asyncio.CancelledError:
                permission_cancelled.set()
                raise
        if prompt != denied:
            approved.add(prompt)
        return RequestPermissionResponse.model_validate({
            "outcome": {"outcome": "selected", "optionId": "reject" if prompt == denied else "approve"},
        })

    png = BytesIO()
    Image.new("RGB", (64, 64), "gold").save(png, format="PNG")
    body = png.getvalue()

    async def reply(writer, status, content_type, payload):
        writer.write(
            f"HTTP/1.1 {status}\r\nContent-Type: {content_type}\r\nContent-Length: {len(payload)}\r\n"
            "Connection: close\r\n\r\n".encode() + payload
        )
        await writer.drain()

    async def image_service(reader, writer):
        nonlocal peak
        connection = asyncio.current_task()
        connections.add(connection)
        try:
            headers = await reader.readuntil(b"\r\n\r\n")
            request_line = headers.split(b"\r\n", 1)[0]
            length = next(int(line.split(b":", 1)[1]) for line in headers.splitlines()
                          if line.lower().startswith(b"content-length:"))
            payload = json.loads(await reader.readexactly(length))
            if request_line.startswith(b"POST /api/web/auth/v1/refresh "):
                assert refresh_enabled
                assert payload == {"refresh_token": "fixture-refresh"}
                refresh_requests.append(payload)
                await last_check.wait()
                if change_during_refresh:
                    auth_file.write_text(json.dumps(replacement_auth))
                await reply(writer, "200 OK", "application/json", json.dumps({"data": {
                    "access_token": new_token, "refresh_token": "fixture-refresh-rotated",
                }}).encode())
                return
            prompt = payload["prompt"]
            assert prompt in approved
            uses_old_token = f"Authorization: Bearer {old_token}\r\n".encode() in headers
            if not (retry_on_401 and uses_old_token):
                assert f"Authorization: Bearer {expected_token}\r\n".encode() in headers
            arrivals.setdefault(prompt, perf_counter())
            peak = max(peak, len(arrivals) - len(completions))
            if peak == 3:
                saturation.set()
            if peak > 3:
                over_limit.set()
            await release.wait()
            if retry_on_401 and uses_old_token:
                rejected_for_refresh.add(prompt)
                await reply(writer, "401 Unauthorized", "application/json", b"{}")
                return
            if prompt == failed:
                await reply(writer, "503 Service Unavailable", "application/json", b"{}")
            else:
                await reply(writer, "200 OK", "image/png", body)
            completions[prompt] = perf_counter()
            if set(completions) == set(prompts) - {denied, waiting}:
                earlier_finished.set()
        finally:
            writer.close()
            await writer.wait_closed()
            connections.discard(connection)

    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.delenv("RACCOON_PRIVATE_DEPLOYMENT", raising=False)
    for name in ("BOX_AGENT_IMAGE_GENERATION_API_KEY", "BOX_AGENT_IMAGE_GEN_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    auth_file = tmp_path / "auth.json"
    auth_file.write_text(json.dumps({
        "access_token": old_token, "refresh_token": "fixture-refresh", "office_identity": "fixture-team",
    }))
    async with await asyncio.start_server(image_service, "127.0.0.1", 0) as server:
        origin = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
        monkeypatch.setenv("BOX_AGENT_LOCAL_GATEWAY_ORIGIN", origin)
        endpoint = f"{origin}/v1/images/generations"
        conn = DummyConn()
        conn.request_permission = permission
        config = Config(
            llm=LLMConfig(api_key="test", auth_file=str(auth_file)),
            agent=AgentConfig(max_steps=3, workspace_dir=str(tmp_path)),
            tools=ToolsConfig(enable_sub_agent=False, enable_mcp=False, enable_skills=False),
            image_generation=ImageGenerationConfig(endpoint=endpoint, auth_file=str(auth_file)),
        )
        agent = BoxACPAgent(conn, config, ImageBatchLLM(), [], "system")
        session = await agent.new_session(**acp_params(SimpleNamespace(
            cwd=str(tmp_path), field_meta={"permission_mode": "full_access"},
        )))
        task = asyncio.create_task(agent.prompt(**acp_params(SimpleNamespace(
            sessionId=session.sessionId, prompt=[{"text": "draw seven images"}],
            field_meta={"turn_id": "image-batch"},
        ))))
        try:
            await asyncio.wait_for(saturation.wait(), 5)
            await asyncio.wait_for(last_check.wait(), 5)
            assert len(set(permission_ids)) == len(prompts)
            assert len(approved) == 5
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(over_limit.wait(), 0.15)
            assert len(arrivals) == 3 and not completions
            in_flight = set(arrivals)
            if refresh_from_other_call:
                refresh = refresh_hosted_auth_token_if_needed(
                    endpoint, auth_file, force=True, rejected_token=old_token,
                )
                if change_during_refresh:
                    with pytest.raises(HostedAuthRequiredError, match="登录账号或组织已变更"):
                        await refresh
                else:
                    assert await refresh == new_token
                    expected_token = new_token
            if scenario == "cancel":
                await agent.cancel(session.sessionId)
                assert (await asyncio.wait_for(task, 5)).stopReason == "cancelled"
                assert permission_cancelled.is_set()
                assert set(arrivals) == in_flight
                assert not list(tmp_path.glob("image-*.png"))
            elif scenario in {"account_change", "account_change_during_other_refresh"}:
                # Changing accounts inside the same organization still invalidates earlier approvals.
                if not change_during_refresh:
                    auth_file.write_text(json.dumps(replacement_auth))
                release.set()
                approve_last.set()
                assert (await asyncio.wait_for(task, 5)).stopReason == "end_turn"
                assert set(arrivals) == set(completions) == in_flight
                assert {path.stem for path in tmp_path.glob("image-*.png")} == in_flight
                assert len(refresh_requests) == int(refresh_from_other_call)
                assert json.loads(auth_file.read_text()) == replacement_auth
            elif scenario == "account_change_during_refresh":
                release.set()
                approve_last.set()
                assert (await asyncio.wait_for(task, 5)).stopReason == "end_turn"
                assert set(arrivals) == rejected_for_refresh == in_flight
                assert not list(tmp_path.glob("image-*.png"))
                assert len(refresh_requests) == 1
                assert json.loads(auth_file.read_text()) == replacement_auth
            else:
                release.set()
                await asyncio.wait_for(earlier_finished.wait(), 5)
                assert waiting not in arrivals
                approve_last.set()
                assert (await asyncio.wait_for(task, 5)).stopReason == "end_turn"
                assert set(arrivals) == set(completions) == set(prompts) - {denied}
                assert peak == 3
                assert max(sorted(arrivals.values())[:3]) < min(completions.values())
                assert {path.stem for path in tmp_path.glob("image-*.png")} == expected_outputs
                assert len(refresh_requests) == int(refresh_enabled)
                if scenario == "refresh_after_401":
                    assert rejected_for_refresh == in_flight
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            for connection in tuple(connections):
                connection.cancel()
            await asyncio.gather(*connections, return_exceptions=True)
            await agent._sessions[session.sessionId].aclose()


@pytest.mark.asyncio
async def test_custom_image_service_keeps_its_own_billing_policy(tmp_path, monkeypatch):
    tool = GenerateImageTool(workspace_dir=str(tmp_path), endpoint="https://images.example/v1/images/generations", api_key="custom")
    callback = AsyncMock(return_value=False)
    network = AsyncMock(return_value=(b"png", "image/png"))
    monkeypatch.setattr(tool, "_request_image", network)
    monkeypatch.setattr("box_agent.tools.image_generation_tool.apply_text_watermark", lambda data, *a, **k: (data, {}))
    token = confirmation.set(callback)
    try:
        result = await tool.execute(prompt="draw", output_path="out.png")
    finally:
        confirmation.reset(token)
    assert result.success
    callback.assert_not_awaited()
    network.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("edit", [False, True])
async def test_new_image_attempt_checks_runtime_approval_again_after_denial(tmp_path, monkeypatch, edit):
    tool = GenerateImageTool(
        workspace_dir=str(tmp_path),
        endpoint="https://xiaohuanxiong.com/api/web/llm/v2/images/gen", api_key="",
    )
    consent = AsyncMock(side_effect=[False, True])
    network = AsyncMock(return_value=(b"png", "image/png"))
    monkeypatch.setattr(tool, "_request_image", network)
    monkeypatch.setattr(tool, "_request_image_edit", network)
    monkeypatch.setattr(
        "box_agent.tools.image_generation_tool.apply_text_watermark",
        lambda data, *a, **k: (data, {}),
    )
    reference = tmp_path / "reference.png"
    reference.write_bytes(b"png")
    arguments = dict(
        prompt="draw", output_path="out.png",
        reference_images=[str(reference)] if edit else None,
    )
    token = confirmation.set(consent)
    try:
        first = await tool.execute(**arguments)
        assert not first.success
        assert "Do not switch to Seko or another image service" in first.error
        network.assert_not_awaited()
        second = await tool.execute(**arguments)
        assert second.success
        network.assert_awaited_once()
        assert consent.await_count == 2
    finally:
        confirmation.reset(token)


@pytest.mark.asyncio
@pytest.mark.parametrize("use_permission_engine", [False, True])
async def test_image_edit_rechecks_reference_permission_after_billing_approval(
    tmp_path, monkeypatch, use_permission_engine,
):
    from box_agent.tools.permissions import CapabilityPolicy, PermissionEngine

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    reference = workspace / "reference.png"
    reference.write_bytes(b"original image")
    outside = tmp_path / "outside.png"
    outside.write_bytes(b"outside image")
    replacement = workspace / "replacement.png"
    try:
        replacement.symlink_to(outside)
    except OSError:
        pytest.skip("Symlinks are unavailable")
    engine = PermissionEngine(
        CapabilityPolicy(session_workspace_root=str(workspace)), workspace,
    ) if use_permission_engine else None
    tool = GenerateImageTool(
        workspace_dir=str(workspace), allow_full_access=False,
        permission_engine=engine,
        endpoint="https://xiaohuanxiong.com/api/web/llm/v2/images/gen", api_key="",
    )
    headers = AsyncMock(return_value=({}, None))
    network = AsyncMock(side_effect=AssertionError("Unexpected image request"))
    monkeypatch.setattr(tool, "_request_headers", headers)
    monkeypatch.setattr(tool, "_send_with_hosted_auth_retry", network)

    async def approve(capability):
        assert capability == "image_generation"
        replacement.replace(reference)
        return True

    token = confirmation.set(approve)
    try:
        result = await tool.execute(
            prompt="edit", output_path="output.png", reference_images=[str(reference)],
        )
    finally:
        confirmation.reset(token)
    assert not result.success
    assert "outside" in result.error.lower()
    headers.assert_not_awaited()
    network.assert_not_awaited()
    assert not (workspace / "output.png").exists()


@pytest.mark.asyncio
async def test_obsolete_image_resume_metadata_does_not_execute_tools(tmp_path, monkeypatch):
    from tests.test_acp import (
        BoxACPAgent, DummyConn, DoneLLM, Config, AgentConfig, ToolsConfig,
        LLMConfig, ImageGenerationConfig, acp_params,
    )

    conn = DummyConn()
    conn.request_permission = AsyncMock(return_value=RequestPermissionResponse.model_validate({
        "outcome": {"outcome": "selected", "optionId": "approve"},
    }))
    network = AsyncMock(return_value=(b"png", "image/png"))
    monkeypatch.setattr(GenerateImageTool, "_request_image", network)
    config = Config(
        llm=LLMConfig(api_key="test"), agent=AgentConfig(max_steps=3, workspace_dir=str(tmp_path)),
        tools=ToolsConfig(enable_sub_agent=False, enable_mcp=False, enable_skills=False),
        image_generation=ImageGenerationConfig(endpoint="https://xiaohuanxiong.com/images/gen"),
    )
    agent = BoxACPAgent(conn, config, DoneLLM(), [], "system")
    session = await agent.new_session(**acp_params(SimpleNamespace(
        cwd=str(tmp_path), field_meta={"permission_mode": "full_access"},
    )))
    try:
        await agent.prompt(**acp_params(SimpleNamespace(
            sessionId=session.sessionId, prompt=[{"text": "hello"}],
            field_meta={"turn_id": "ordinary", "billing_resume": {"operation": {
                "tool": "generate_image", "arguments": {"prompt": "obsolete", "output_path": "obsolete.png"},
            }}},
        )))
        conn.request_permission.assert_not_awaited()
        network.assert_not_awaited()
        assert not (tmp_path / "obsolete.png").exists()
    finally:
        await agent._sessions[session.sessionId].aclose()
