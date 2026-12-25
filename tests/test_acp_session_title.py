"""First-turn titles are session metadata for every interactive ACP host."""

import asyncio
import json

import httpx
import pytest

from box_agent.input_preparation import prepare_user_input
from box_agent.schema import LLMProvider, Message
from tests.test_acp_org_billing import completion, new, prompt, wire_agent


@pytest.fixture
def cloud_cwd(monkeypatch, tmp_path):
    """Keep file I/O in tmp_path while sending the product's actual cwd over ACP."""
    import box_agent.acp as acp

    cwd = "/mnt/user/workspaces/RaccoonCloudWork"
    resolve = acp._session_workspace_path
    monkeypatch.setattr(acp, "_session_workspace_path", lambda path: tmp_path if path == cwd else resolve(path))
    return cwd


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", [True, False])
async def test_title_is_delivered_once_after_first_turn_even_across_resume(tmp_path, cloud_cwd, cloud):
    cwd = cloud_cwd if cloud else str(tmp_path)
    started, release = asyncio.Event(), asyncio.Event()
    titles = asyncio.Queue()

    def observe(params):
        if params["update"]["sessionUpdate"] == "session_info_update":
            titles.put_nowait(params)

    async def respond(req):
        if req.headers.get("X-RACCOON-Call-Kind") == "title_generate":
            assert req.headers["X-Org-Code"] == "team-a"
            assert req.headers["X-RACCOON-Session-ID"] == sid
            assert req.headers["X-RACCOON-Turn-ID"] == "first"
            body = json.loads(req.content)
            assert not body.get("tools")
            assert json.loads(body["messages"][-1]["content"]) == "分析季度营收"
            started.set()
            await release.wait()
        return completion(req, LLMProvider.OPENAI)

    async with wire_agent(tmp_path, respond=respond, on_update=observe) as (rpc, host, requests, _):
        sid = await new(rpc, cwd)
        reply = await prompt(rpc, sid, turnId="first", org="team-a", inputContext={
            "schemaVersion": 1, "userRequest": "分析季度营收",
        })
        assert reply["stopReason"] == "end_turn"
        await asyncio.wait_for(started.wait(), 3)
        await rpc("session/resume", {"cwd": cwd, "sessionId": sid, "mcpServers": []})
        assert (await prompt(rpc, sid, turnId="second"))["stopReason"] == "end_turn"
        release.set()
        assert await asyncio.wait_for(titles.get(), 3) == {
            "sessionId": sid,
            "_meta": {"turnId": "first"},
            "update": {"sessionUpdate": "session_info_update", "title": "ok", "_meta": {"turnId": "first"}},
        }
        assert sum(r.headers.get("X-RACCOON-Call-Kind") == "title_generate" for r in requests) == 1
        messages = host._sessions[sid].agent.session_log.replay().messages
        assert [m.input_facts["id"] for m in messages if m.is_user_request] == ["first", "second"]


@pytest.mark.asyncio
@pytest.mark.parametrize("private", [True, False])
async def test_session_scope_only_for_automatic_titles_on_private_proxy(tmp_path, monkeypatch, private):
    url = "https://tenant.example/v1" if private else "https://code-test.xiaohuanxiong.com/v1"
    monkeypatch.setenv("RACCOON_PRIVATE_DEPLOYMENT", "true" if private else "false")
    monkeypatch.setenv("RACCOON_PRIVATE_OFFICE_URL", url)
    titles = asyncio.Queue()

    def observe(params):
        if params["update"]["sessionUpdate"] == "session_info_update":
            titles.put_nowait(params["update"])

    async with wire_agent(tmp_path, api_base=url, on_update=observe) as (rpc, _, requests, _):
        sid = await new(rpc, tmp_path)
        assert (await prompt(rpc, sid, turnId="first"))["stopReason"] == "end_turn"
        update = await asyncio.wait_for(titles.get(), 3)
        assert update["_meta"]["turnId"] == "first"
        (title,) = [r.headers for r in requests if r.headers.get("X-RACCOON-Call-Kind") == "title_generate"]
        assert title["X-RACCOON-Session-ID"] == sid
        if private:
            assert title["X-Call-Scope"] == "session"
            assert "X-RACCOON-Turn-ID" not in title and "X-Turn-Id" not in title
        else:
            assert "X-Call-Scope" not in title
            assert title["X-RACCOON-Turn-ID"] == "first"
        chat = [r.headers for r in requests if r.headers.get("X-RACCOON-Call-Kind") != "title_generate"]
        assert chat and all("X-Call-Scope" not in h and h["X-RACCOON-Turn-ID"] == "first" for h in chat)

        # A caller-controlled utility purpose must not select session billing.
        params = {"sessionId": sid, "prompt": "write a title", "purpose": "title_generate",
                  "_meta": {"turnId": "utility"}}
        assert (await rpc("_llm/prompt", params))["text"] == "ok"
        assert "X-Call-Scope" not in requests[-1].headers
        assert requests[-1].headers["X-RACCOON-Turn-ID"] == "utility"


@pytest.mark.asyncio
async def test_private_title_403_preserves_first_turn_and_falls_back(tmp_path, monkeypatch):
    url = "https://tenant.example/office/v1"
    monkeypatch.setenv("RACCOON_PRIVATE_DEPLOYMENT", "true")
    monkeypatch.setenv("RACCOON_PRIVATE_OFFICE_URL", "https://tenant.example/office")
    updates = []

    async def respond(req):
        if req.headers.get("X-RACCOON-Call-Kind") == "title_generate":
            return httpx.Response(403, json={"error": {"message": "session scope denied"}})
        return completion(req, LLMProvider.OPENAI)

    async with wire_agent(tmp_path, api_base=url, respond=respond, on_update=updates.append) as (rpc, host, requests, _):
        sid = await new(rpc, tmp_path)
        assert (await prompt(rpc, sid, turnId="first"))["stopReason"] == "end_turn"
        await asyncio.gather(*tuple(host._session_title_tasks.values()))
        assert (await prompt(rpc, sid, turnId="second"))["stopReason"] == "end_turn"
        (title,) = [r.headers for r in requests if r.headers.get("X-RACCOON-Call-Kind") == "title_generate"]
        assert title["X-Call-Scope"] == "session" and title["X-RACCOON-Session-ID"] == sid
        assert "X-RACCOON-Turn-ID" not in title and "X-Turn-Id" not in title
        (update,) = [p["update"] for p in updates if p["update"]["sessionUpdate"] == "session_info_update"]
        assert update["title"] == "hello" and update["_meta"]["turnId"] == "first"
        saved = host._sessions[sid].agent.session_log.events_of_type("session/title")
        assert [event["data"] for event in saved] == [{"title": "hello", "turnId": "first"}]


@pytest.mark.asyncio
async def test_pending_title_finishes_before_idle_retirement(tmp_path):
    started, release = asyncio.Event(), asyncio.Event()
    titles = asyncio.Queue()

    def observe(params):
        if params["update"]["sessionUpdate"] == "session_info_update":
            titles.put_nowait(params["update"])

    async def respond(req):
        if req.headers.get("X-RACCOON-Call-Kind") == "title_generate":
            started.set()
            await release.wait()
        return completion(req, LLMProvider.OPENAI)

    async with wire_agent(tmp_path, respond=respond, on_update=observe) as (rpc, host, requests, _):
        host._MAX_IDLE_SESSIONS = 1
        sid = await new(rpc, tmp_path, idleSessionResume=True)
        assert (await prompt(rpc, sid, turnId="first"))["stopReason"] == "end_turn"
        await asyncio.wait_for(started.wait(), 5)
        title_task = host._session_title_tasks[sid]
        store = host._sessions[sid].agent.session_log

        await new(rpc, tmp_path)
        await asyncio.gather(*tuple(host._retirements.values()))
        assert not store._handle.closed

        release.set()
        await asyncio.wait_for(title_task, 5)
        assert (await asyncio.wait_for(titles.get(), 5))["_meta"]["turnId"] == "first"
        await asyncio.gather(*tuple(host._retirements.values()))
        assert sid not in host._sessions and store._handle.closed

        await rpc("session/resume", {"cwd": str(tmp_path), "sessionId": sid, "mcpServers": []})
        assert (await asyncio.wait_for(titles.get(), 5))["title"] == "ok"
        reopened = host._sessions[sid].agent.session_log
        assert [record["data"] for record in reopened.events_of_type("session/title")] == [
            {"turnId": "first", "title": "ok"},
        ]
        assert sum(r.headers.get("X-RACCOON-Call-Kind") == "title_generate" for r in requests) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", [True, False])
async def test_title_failure_keeps_main_turn_and_sends_a_fallback(tmp_path, cloud_cwd, cloud):
    updates = []

    async def respond(req):
        if req.headers.get("X-RACCOON-Call-Kind") == "title_generate":
            return httpx.Response(400, json={"error": {"message": "title unavailable"}})
        return completion(req, LLMProvider.OPENAI)

    async with wire_agent(tmp_path, respond=respond, on_update=updates.append) as (rpc, host, requests, _):
        sid = await new(rpc, cloud_cwd if cloud else tmp_path / "RaccoonCloudWork")
        for turn in ("first", "second"):
            assert (await prompt(rpc, sid, turnId=turn))["stopReason"] == "end_turn"
        await asyncio.gather(*tuple(host._session_title_tasks.values()))
        assert sum(r.headers.get("X-RACCOON-Call-Kind") == "title_generate" for r in requests) == 1
        assert [p["update"]["title"] for p in updates if p["update"]["sessionUpdate"] == "session_info_update"] == ["hello"]


@pytest.mark.asyncio
async def test_cloud_attachment_only_title_uses_display_name_without_model_call(tmp_path, cloud_cwd):
    path = tmp_path / "records.csv"
    path.write_text("not part of the title", encoding="utf-8")
    titles = asyncio.Queue()

    def observe(params):
        if params["update"]["sessionUpdate"] == "session_info_update":
            titles.put_nowait(params["update"]["title"])

    async with wire_agent(tmp_path, on_update=observe) as (rpc, _, requests, _):
        sid = await new(rpc, cloud_cwd)
        await rpc("session/prompt", {"sessionId": sid, "prompt": [
            {"type": "resource_link", "uri": path.as_uri(), "name": "Quarterly report.csv"}
        ]})
        assert await asyncio.wait_for(titles.get(), 3) == "Quarterly report.csv"
        assert all(r.headers.get("X-RACCOON-Call-Kind") != "title_generate" for r in requests)


@pytest.mark.asyncio
async def test_cloud_recovery_prompt_leaves_existing_title_alone(tmp_path, cloud_cwd):
    async with wire_agent(tmp_path) as (rpc, host, requests, _):
        sid = await new(rpc, cloud_cwd)
        assert (await prompt(rpc, sid, autoRecovery=True))["stopReason"] == "end_turn"
        await asyncio.gather(*tuple(host._session_title_tasks.values()))
        assert all(r.headers.get("X-RACCOON-Call-Kind") != "title_generate" for r in requests)


@pytest.mark.asyncio
async def test_cloud_resume_in_a_fresh_host_does_not_rename_existing_history(tmp_path, cloud_cwd):
    async with wire_agent(tmp_path) as (rpc, host, first_requests, _):
        sid = await new(rpc, cloud_cwd)
        await prompt(rpc, sid, turnId="first")
        await asyncio.gather(*tuple(host._session_title_tasks.values()))
        assert any(r.headers.get("X-RACCOON-Call-Kind") == "title_generate" for r in first_requests)

    async with wire_agent(tmp_path) as (rpc, host, requests, _):
        await rpc("session/resume", {"cwd": cloud_cwd, "sessionId": sid, "mcpServers": []})
        assert (await prompt(rpc, sid, turnId="second"))["stopReason"] == "end_turn"
        await asyncio.gather(*tuple(host._session_title_tasks.values()))
        assert all(r.headers.get("X-RACCOON-Call-Kind") != "title_generate" for r in requests)


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", [True, False])
async def test_interrupted_title_recovers_original_turn_and_republishes_without_regenerating(tmp_path, cloud_cwd, cloud):
    cwd = cloud_cwd if cloud else str(tmp_path)
    started = asyncio.Event()
    async def interrupt(req):
        if req.headers.get("X-RACCOON-Call-Kind") == "title_generate":
            started.set()
            await asyncio.Event().wait()
        return completion(req, LLMProvider.OPENAI)

    async with wire_agent(tmp_path, respond=interrupt) as (rpc, _, _, _):
        sid = await new(rpc, cwd)
        assert (await prompt(rpc, sid, turnId="first", inputContext={
            "schemaVersion": 1, "userRequest": "original request",
        }))["stopReason"] == "end_turn"
        await asyncio.wait_for(started.wait(), 3)

    params = {"sessionId": sid, "cwd": cwd, "mcpServers": []}
    async def respond(req):
        if req.headers.get("X-RACCOON-Call-Kind") == "title_generate":
            assert json.loads(json.loads(req.content)["messages"][-1]["content"]) == "original request"
        return completion(req, LLMProvider.OPENAI)

    for method, expected_calls in (("session/resume", 1), ("session/load", 0), ("session/resume", 0)):
        titles = asyncio.Queue()
        def observe(p):
            if p["update"]["sessionUpdate"] == "session_info_update":
                titles.put_nowait(p)
        async with wire_agent(tmp_path, respond=respond, on_update=observe) as (rpc, host, requests, _):
            await rpc(method, params)
            assert await asyncio.wait_for(titles.get(), 3) == {
                "sessionId": sid,
                "_meta": {"turnId": "first"},
                "update": {"sessionUpdate": "session_info_update", "title": "ok", "_meta": {"turnId": "first"}},
            }
            records = list(host._sessions[sid].agent.session_log.events_of_type("session/title"))
            assert [r["data"] for r in records] == [{"turnId": "first", "title": "ok"}]
            assert sum(r.headers.get("X-RACCOON-Call-Kind") == "title_generate" for r in requests) == expected_calls


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", [True, False])
async def test_first_ordinary_input_after_recovery_and_empty_seed_can_title(tmp_path, cloud_cwd, cloud):
    cwd = cloud_cwd if cloud else str(tmp_path)
    async with wire_agent(tmp_path) as (rpc, host, requests, _):
        sid = await new(rpc, cwd)
        await prompt(rpc, sid, turnId="hidden", autoRecovery=True)
        assert all(r.headers.get("X-RACCOON-Call-Kind") != "title_generate" for r in requests)
    async with wire_agent(tmp_path) as (rpc, host, requests, _):
        await rpc("session/resume", {"sessionId": sid, "cwd": cwd, "mcpServers": []})
        await prompt(rpc, sid, turnId="visible", sessionContinuation={
            "schemaVersion": "officev3-session-continuation/v1", "productSessionId": "example", "messages": [],
        })
        await asyncio.gather(*host._session_title_tasks.values())
        assert [r.headers["X-RACCOON-Turn-ID"] for r in requests
                if r.headers.get("X-RACCOON-Call-Kind") == "title_generate"] == ["visible"]


@pytest.mark.asyncio
async def test_resume_preserves_deferred_title_across_unmarked_runtime_context(tmp_path):
    async with wire_agent(tmp_path) as (rpc, host, _, _):
        sid = await new(rpc, tmp_path)
        agent = host._sessions[sid].agent
        facts, _ = prepare_user_input("Device delegation", tmp_path)
        facts["policy"]["session_title"] = "deferred"
        await agent.aadd_user_message("Device delegation", input_source="runtime", input_facts=facts)
        await agent.aadd_user_message("Runtime context", input_source="runtime")

    async with wire_agent(tmp_path) as (rpc, host, requests, _):
        await rpc("session/resume", {"sessionId": sid, "cwd": str(tmp_path), "mcpServers": []})
        await prompt(rpc, sid, turnId="visible")
        await asyncio.gather(*host._session_title_tasks.values())
        assert [r.headers["X-RACCOON-Turn-ID"] for r in requests
                if r.headers.get("X-RACCOON-Call-Kind") == "title_generate"] == ["visible"]


@pytest.mark.asyncio
async def test_resume_preserves_legacy_conversation_without_title_marker(tmp_path):
    async with wire_agent(tmp_path) as (rpc, host, _, _):
        sid = await new(rpc, tmp_path)
        store = host._sessions[sid].agent.session_log
        message = Message(role="user", content="A conversation saved by an older release")
        store.append("user/message", message.model_dump(mode="json", exclude_none=True), surface_op="append")
        store.flush()

    async with wire_agent(tmp_path) as (rpc, host, requests, _):
        await rpc("session/resume", {"sessionId": sid, "cwd": str(tmp_path), "mcpServers": []})
        await prompt(rpc, sid, turnId="later")
        await asyncio.gather(*host._session_title_tasks.values())
        assert all(r.headers.get("X-RACCOON-Call-Kind") != "title_generate" for r in requests)
        assert not list(host._sessions[sid].agent.session_log.events_of_type("session/title"))


@pytest.mark.asyncio
async def test_resume_retries_a_failed_notification_without_another_model_call(tmp_path, monkeypatch):
    received = asyncio.Queue()

    def observe(params):
        if params["update"]["sessionUpdate"] == "session_info_update":
            received.put_nowait(params["update"])

    async with wire_agent(tmp_path, on_update=observe) as (rpc, host, requests, _):
        sid = await new(rpc, tmp_path)
        send = host._send

        async def drop_title(session_id, turn_id, update, **kwargs):
            if getattr(update, "session_update", None) == "session_info_update":
                return False
            return await send(session_id, turn_id, update, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(host, "_send", drop_title)
            await prompt(rpc, sid, turnId="first")
            await asyncio.gather(*host._session_title_tasks.values())
        assert host._sessions[sid].session_title.title == "ok"
        assert not host._sessions[sid].title_delivered
        await rpc("session/resume", {"sessionId": sid, "cwd": str(tmp_path), "mcpServers": []})
        update = await asyncio.wait_for(received.get(), 3)
        assert (update["title"], update["_meta"]["turnId"]) == ("ok", "first")
        assert sum(r.headers.get("X-RACCOON-Call-Kind") == "title_generate" for r in requests) == 1
