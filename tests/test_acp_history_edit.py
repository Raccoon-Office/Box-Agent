"""Edited branches must reach the model without any discarded future history."""

from tests.acp_helpers import acp_params, resume_created_session
from acp.schema import PromptRequest, SessionNotification

import asyncio
import base64
import io
from copy import deepcopy
from types import SimpleNamespace

from PIL import Image
import pytest

from box_agent.acp import BoxACPAgent, RequestError
from box_agent.config import AgentConfig, Config, LLMConfig, ToolsConfig
from box_agent.schema import StreamEvent
from box_agent.schema import Message
from box_agent.session_history import prompt_fingerprint, revision_request, revise_agent_history


class Connection:
    async def session_update(self, session_id, update, **meta):
        pass


class CaptureLLM:
    def __init__(self):
        self.requests = []

    async def generate_stream(self, messages, tools=None, **kwargs):
        self.requests.append(deepcopy(messages))
        yield StreamEvent(type="text", delta="generated-answer")
        yield StreamEvent(type="finish", finish_reason="stop")


def adapter(tmp_path, llm):
    return BoxACPAgent(Connection(), Config(
        llm=LLMConfig(api_key="test"),
        agent=AgentConfig(workspace_dir=str(tmp_path), max_steps=2),
        tools=ToolsConfig(enable_sub_agent=False),
    ), llm, [], "system")


def request(session, text, turn_id, edit=None):
    meta = {"turnId": turn_id}
    if edit is not None:
        meta["historyEdit"] = edit
    return PromptRequest(session_id=session.sessionId, prompt=[{"type": "text", "text": text}], field_meta=meta)


def edit(target, revision="initial"):
    return {"targetTurnId": target, "expectedRevisionId": revision}


@pytest.mark.asyncio
async def test_edit_keeps_session_and_jsonl_and_survives_restart(tmp_path):
    llm = CaptureLLM()
    host = adapter(tmp_path, llm)
    try:
        session = await host.new_session(**acp_params(SimpleNamespace(cwd=str(tmp_path), field_meta={"session_id": "same-session"})))
        await host.prompt(**acp_params(request(session, "kept-question", "t1")))
        await host.prompt(**acp_params(request(session, "discarded-question", "t2")))
        state = host._sessions[session.sessionId]
        log = state.agent.session_log
        original = log.path.read_bytes()
        result = await host.prompt(**acp_params(request(session, "edited-question", "t3", edit("t2"))))
        assert result.field_meta["historyRevisionId"] == "t3"
        assert state.agent.session_log is log
        assert log.path.read_bytes().startswith(original)
        assert log.header["id"] == session.sessionId
        assert len([e for e in log.events if e["type"] == "history/revise"]) == 1
        assert "kept-question" in str(llm.requests[-1])
        assert "discarded-question" not in str(llm.requests[-1])
        resumed = await resume_created_session(host, session.sessionId, cwd=str(tmp_path))
        assert resumed.field_meta["historyRevisionId"] == "t3"
        await host.prompt(**acp_params(request(resumed, "follow-up", "t4")))
        assert "edited-question" in str(llm.requests[-1])
        assert "discarded-question" not in str(llm.requests[-1])
    finally:
        await host.aclose()


@pytest.mark.asyncio
async def test_edit_restores_pending_consent_only_from_kept_turns(tmp_path):
    host = adapter(tmp_path, CaptureLLM())
    try:
        session = await host.new_session(cwd=str(tmp_path), mcp_servers=[])
        state = host._sessions[session.sessionId]
        await host.prompt(**acp_params(request(session, "先出一个计划", "t1")))
        assert state.pending_plan_approval["request_id"] == "t1"
        await host.prompt(**acp_params(request(session, "继续执行", "t2")))
        assert state.pending_plan_approval is None
        await host.resume_session(str(tmp_path), session.sessionId)
        state = host._sessions[session.sessionId]
        assert state.pending_plan_approval is None
        await host.prompt(**acp_params(request(session, "修改当前计划", "t3", edit("t2"))))
        assert state.pending_plan_approval["request_id"] == "t3"
        await host.prompt(**acp_params(request(session, "总结这段话", "t4", edit("t1", "t3"))))
        assert state.pending_plan_approval is None
    finally:
        await host.aclose()


@pytest.mark.asyncio
async def test_first_turn_and_repeated_edits_use_exact_prefix(tmp_path):
    llm = CaptureLLM()
    host = adapter(tmp_path, llm)
    try:
        session = await host.new_session(**acp_params(SimpleNamespace(cwd=str(tmp_path), field_meta={"session_id": "first"})))
        await host.prompt(**acp_params(request(session, "old-first", "t1")))
        await host.prompt(**acp_params(request(session, "new-first", "t2", edit("t1"))))
        assert [m.role for m in llm.requests[-1] if m.source != "runtime"] == ["system", "user"]
        await host.prompt(**acp_params(request(session, "newer-first", "t3", edit("t2", "t2"))))
        assert [m.role for m in llm.requests[-1] if m.source != "runtime"] == ["system", "user"]
        assert "new-first" not in str(llm.requests[-1])
        assert "newer-first" in str(llm.requests[-1])
    finally:
        await host.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("with_missing_attachment", [False, True])
async def test_refused_edit_returns_revision_for_next_edit(tmp_path, with_missing_attachment):
    llm = CaptureLLM()
    host = adapter(tmp_path, llm)
    try:
        await host.initialize(1, input_policy={
            "keywords": ["blocked phrase"],
            "reply": {"zh": "本地拒答", "en": "Local refusal", "ja": "回答不可"},
        })
        session = await host.new_session(str(tmp_path))
        await host.prompt(**acp_params(request(session, "original-question", "t1")))
        revised = acp_params(request(session, "blocked phrase", "t2", edit("t1")))
        if with_missing_attachment:
            attachment = tmp_path / "missing.txt"
            revised["prompt"].append({"type": "resource_link", "uri": attachment.as_uri(),
                                      "name": attachment.name, "mimeType": "text/plain"})
        refused = await host.prompt(**revised)
        assert refused.stop_reason == "end_turn"
        assert refused.field_meta["historyRevisionId"] == "t2"
        assert len(llm.requests) == 1

        result = await host.prompt(**acp_params(request(
            session, "updated-question", "t3", edit("t2", refused.field_meta["historyRevisionId"]),
        )))
        assert result.field_meta["historyRevisionId"] == "t3"
        assert len(llm.requests) == 2
        assert "updated-question" in str(llm.requests[-1])
        assert "blocked phrase" not in str(llm.requests[-1])
        assert "original-question" not in str(llm.requests[-1])
    finally:
        await host.aclose()


@pytest.mark.asyncio
async def test_edit_excludes_future_compaction_and_restores_goal_plan_todos(tmp_path):
    llm = CaptureLLM()
    host = adapter(tmp_path, llm)
    try:
        session = await host.new_session(**acp_params(SimpleNamespace(cwd=str(tmp_path), field_meta={"session_id": "compacted"})))
        await host.prompt(**acp_params(request(session, "kept-question", "t1")))
        state = host._sessions[session.sessionId]
        log = state.agent.session_log
        state.agent.set_goal("kept-goal")
        state.agent.pause_goal()
        kept_goal = log.replay().goal
        await host.prompt(**acp_params(request(session, "discarded-question", "t2")))
        state.agent.set_goal("future-goal")
        log.append("plan/write", {"plan": None})
        log.append("todo/write", {"todos": []})
        log.replace_surface([Message(role="user", content="future-summary-of-discarded-question")], turn=2, step=1)
        state.agent.messages[:] = [state.agent.messages[0], *log.replay().messages]
        await host.prompt(**acp_params(request(session, "edited-question", "t3", edit("t2"))))
        assert "kept-question" in str(llm.requests[-1])
        assert "future-summary" not in str(llm.requests[-1])
        assert "discarded-question" not in str(llm.requests[-1])
        assert log.replay().goal["objective"] == kept_goal["objective"]
    finally:
        await host.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["missing-anchor", "stale-revision", "malformed", "old-v2"])
async def test_invalid_edits_do_not_append_input_or_revise_history(tmp_path, kind):
    llm = CaptureLLM()
    host = adapter(tmp_path, llm)
    try:
        session = await host.new_session(**acp_params(SimpleNamespace(cwd=str(tmp_path), field_meta={"session_id": "invalid"})))
        await host.prompt(**acp_params(request(session, "original", "t1")))
        log = host._sessions[session.sessionId].agent.session_log
        before = log.path.read_bytes()
        revision = edit("foreign" if kind == "missing-anchor" else "t1", "stale" if kind == "stale-revision" else "initial")
        if kind == "malformed":
            revision["messages"] = []
        req = request(session, "must-not-run", "t2", revision)
        if kind == "old-v2":
            req.field_meta = {"session_continuation": {"schema_version": "officev3-session-continuation/v2"}}
        with pytest.raises(RequestError, match="HISTORY"):
            await host.prompt(**acp_params(req))
        assert log.path.read_bytes() == before
        assert len(llm.requests) == 1
    finally:
        await host.aclose()


@pytest.mark.asyncio
async def test_duplicate_edit_cannot_rewind_or_execute_twice(tmp_path):
    llm = CaptureLLM()
    host = adapter(tmp_path, llm)
    try:
        session = await host.new_session(**acp_params(SimpleNamespace(cwd=str(tmp_path), field_meta={"session_id": "dedupe"})))
        await host.prompt(**acp_params(request(session, "old", "t1")))
        req = request(session, "new", "t2", edit("t1"))
        await host.prompt(**acp_params(req))
        log = host._sessions[session.sessionId].agent.session_log
        before = log.path.read_bytes()
        with pytest.raises(RequestError, match="TURN_ALREADY_ACCEPTED"):
            await host.prompt(**acp_params(req))
        assert log.path.read_bytes() == before
        assert len(llm.requests) == 2
    finally:
        await host.aclose()


@pytest.mark.asyncio
async def test_edit_waits_for_old_prompt_to_stop(tmp_path):
    started = asyncio.Event()
    class SlowLLM(CaptureLLM):
        async def generate_stream(self, messages, tools=None, **kwargs):
            self.requests.append(deepcopy(messages))
            if any(m.role == "user" and m.source == "user" and "old-running" in str(m.content) for m in messages):
                started.set()
                await asyncio.Event().wait()
            yield StreamEvent(type="text", delta="answer")
            yield StreamEvent(type="finish", finish_reason="stop")
    llm = SlowLLM()
    host = adapter(tmp_path, llm)
    old = None
    try:
        session = await host.new_session(**acp_params(SimpleNamespace(cwd=str(tmp_path), field_meta={"session_id": "running"})))
        old = asyncio.create_task(host.prompt(**acp_params(request(session, "old-running", "t1"))))
        await asyncio.wait_for(started.wait(), 5)
        await asyncio.wait_for(host.prompt(**acp_params(request(session, "new", "t2", edit("t1")))), 5)
        assert old.done()
        assert "old-running" not in str(llm.requests[-1])
        assert "new" in str(llm.requests[-1])
    finally:
        if old is not None and not old.done():
            old.cancel()
            await asyncio.gather(old, return_exceptions=True)
        await host.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("workspace_name", ["workspace", "folders"])
async def test_retry_after_revision_commit_and_restart_does_not_revise_twice(tmp_path, workspace_name):
    workspace = tmp_path / workspace_name
    workspace.mkdir()
    llm = CaptureLLM()
    host = adapter(workspace, llm)
    try:
        session = await host.new_session(**acp_params(SimpleNamespace(cwd=str(workspace), field_meta={"session_id": "retry"})))
        await host.prompt(**acp_params(request(session, "old", "t1")))
        state = host._sessions[session.sessionId]
        req = request(session, "new", "t2", edit("t1"))
        revision = revision_request(list(state.agent.session_log.events), target_turn_id="t1",
                                    turn_id="t2", expected_revision_id="initial",
                                    fingerprint=prompt_fingerprint(req.prompt))
        await revise_agent_history(state.agent, revision)
        resumed = await resume_created_session(host, session.sessionId, cwd=str(workspace))
        await host.prompt(**acp_params(request(resumed, "new", "t2", edit("t1"))))
        events = host._sessions[resumed.sessionId].agent.session_log.events
        assert sum(e["type"] == "history/revise" for e in events) == 1
        messages = [message for message in llm.requests[-1] if message.source != "runtime"]
        assert [message.role for message in messages] == ["system", "user"]
        assert messages[-1].content.splitlines()[0] == "new"
        assert "old" not in messages[-1].content
        assert len(llm.requests) == 2
    finally:
        await host.aclose()


@pytest.mark.asyncio
async def test_edit_error_reports_authoritative_revision_without_losing_history(tmp_path):
    llm = CaptureLLM()
    host = adapter(tmp_path, llm)
    try:
        session = await host.new_session(**acp_params(SimpleNamespace(cwd=str(tmp_path), field_meta={"session_id": "error-revision"})))
        await host.prompt(**acp_params(request(session, "old", "t1")))
        with pytest.raises(RequestError) as caught:
            await host.prompt(**acp_params(request(session, "new", "t2", edit("missing"))))
        assert caught.value.data["historyRevisionId"] == "initial"
        await host.prompt(**acp_params(request(session, "follow-up", "t3")))
        assert "old" in str(llm.requests[-1])
    finally:
        await host.aclose()


@pytest.mark.asyncio
async def test_stop_during_edit_preparation_does_not_commit_or_execute(tmp_path, monkeypatch):
    import box_agent.acp as acp_module

    entered, release = asyncio.Event(), asyncio.Event()
    original = acp_module.revise_agent_history

    async def preparing(*args, **kwargs):
        entered.set()
        await release.wait()
        return await original(*args, **kwargs)

    monkeypatch.setattr(acp_module, "revise_agent_history", preparing)
    llm = CaptureLLM()
    host = adapter(tmp_path, llm)
    try:
        session = await host.new_session(**acp_params(SimpleNamespace(cwd=str(tmp_path), field_meta={"session_id": "stop-edit"})))
        await host.prompt(**acp_params(request(session, "old", "t1")))
        editing = asyncio.create_task(host.prompt(**acp_params(request(session, "new", "t2", edit("t1")))))
        await asyncio.wait_for(entered.wait(), 5)
        await host.cancel(**acp_params(SimpleNamespace(sessionId=session.sessionId)))
        release.set()
        with pytest.raises(RequestError, match="HISTORY_CANCELLED"):
            await editing
        log = host._sessions[session.sessionId].agent.session_log
        assert not any(e["type"] == "history/revise" for e in log.events)
        assert len(llm.requests) == 1
        assert "old" in str(log.replay().messages)
    finally:
        release.set()
        await host.aclose()


@pytest.mark.asyncio
async def test_duplicate_edit_does_not_cancel_its_already_running_turn(tmp_path):
    entered, release = asyncio.Event(), asyncio.Event()

    class WaitingLLM(CaptureLLM):
        async def generate_stream(self, messages, tools=None, **kwargs):
            self.requests.append(deepcopy(messages))
            if any(m.role == "user" and m.source == "user" and "new-running" in str(m.content) for m in messages):
                entered.set()
                await release.wait()
            yield StreamEvent(type="text", delta="answer")
            yield StreamEvent(type="finish", finish_reason="stop")

    llm = WaitingLLM()
    host = adapter(tmp_path, llm)
    running = None
    try:
        session = await host.new_session(**acp_params(SimpleNamespace(cwd=str(tmp_path), field_meta={"session_id": "duplicate-running"})))
        await host.prompt(**acp_params(request(session, "old", "t1")))
        req = request(session, "new-running", "t2", edit("t1"))
        running = asyncio.create_task(host.prompt(**acp_params(req)))
        await asyncio.wait_for(entered.wait(), 5)
        with pytest.raises(RequestError, match="TURN_ALREADY_ACCEPTED"):
            await host.prompt(**acp_params(req))
        assert not host._sessions[session.sessionId].cancelled
        assert not running.done()
        release.set()
        await asyncio.wait_for(running, 5)
        assert len(llm.requests) == 2
    finally:
        release.set()
        if running is not None:
            await asyncio.gather(running, return_exceptions=True)
        await host.aclose()


@pytest.fixture
def upload_images():
    encoded = []
    for color in ("blue", "orange"):
        output = io.BytesIO()
        Image.new("RGB", (512, 512), color).save(output, format="PNG", compress_level=0)
        encoded.append(base64.b64encode(output.getvalue()).decode("ascii"))
    return encoded


def request_image_data(messages):
    return [block["data"] for message in messages if isinstance(message.content, list)
            for block in message.content if block.get("type") == "input_image"]


async def upload_over_budget(host, session, encoded, monkeypatch):
    # Preserve enough space for the complete ACP prompt and either image.
    # The two encoded PNGs together exceed this request budget.
    monkeypatch.setattr("box_agent.image_context.MAX_IMAGE_CONTEXT_BODY_BYTES", len(encoded) * 3 // 2)
    await host.prompt(session_id=session.sessionId, turnId="overflow", prompt=[
        {"type": "text", "text": "Compare with this new image."},
        {"type": "image", "data": encoded, "mimeType": "image/png"},
    ])


@pytest.mark.asyncio
@pytest.mark.parametrize("close_source", [False, True])
async def test_edited_branch_retains_copied_image_until_body_limit(tmp_path, close_source, upload_images, monkeypatch):
    llm = CaptureLLM()
    llm.capabilities = {"image_input": True}
    host = adapter(tmp_path, llm)
    encoded, new_upload = upload_images
    try:
        original = await host.new_session(**acp_params(SimpleNamespace(cwd=str(tmp_path), field_meta={"session_id": "image-source"})))
        await host.prompt(**acp_params(SimpleNamespace(sessionId=original.sessionId, field_meta={}, prompt=[
            {"type": "text", "text": "Remember this image."},
            {"type": "image", "data": encoded, "mimeType": "image/png"},
        ])))
        source_state = host._sessions[original.sessionId]
        source_log = source_state.agent.session_log
        projection = source_log.replay()
        image_ref = projection.images[0]
        prior_user = next(message for message in projection.messages if message.role == "user")
        if close_source:
            await source_state.aclose()
            source_log.close()
            host._sessions.pop(original.sessionId)
        branch = await host.new_session(**acp_params(SimpleNamespace(cwd=str(tmp_path), field_meta={"session_id": "image-branch"})))
        seed = {
            "schema_version": "officev3-session-continuation/v1", "product_session_id": branch.sessionId,
            "reason": "history_edit", "truncated": False, "source_session_id": original.sessionId,
            "messages": [{"role": "user", "content": prior_user.content,
                          "image_refs": [{"imageId": image_ref["imageId"]}]}],
        }
        await host.prompt(**acp_params(SimpleNamespace(
            sessionId=branch.sessionId, prompt=[{"text": "Continue."}],
            field_meta={"turn_id": "branch-1", "session_continuation": seed},
        )))
        branch_log = host._sessions[branch.sessionId].agent.session_log
        assert branch_log.replay().model_round == projection.model_round + 1
        copied = branch_log.replay().images[0]
        assert copied["createdRound"] == image_ref["createdRound"]
        assert (branch_log.path.parent / copied["contentRef"]).read_bytes()
        assert encoded not in branch_log.path.read_text(encoding="utf-8")
        assert any(isinstance(message.content, list) for message in llm.requests[-1])
        await host.prompt(**acp_params(request(branch, "Third inference.", "branch-2")))
        assert any(isinstance(message.content, list) and any(block.get("type") == "input_image" for block in message.content)
                   for message in llm.requests[-1])
        await host.prompt(**acp_params(request(branch, "Fourth inference.", "branch-3")))
        assert request_image_data(llm.requests[-1]) == [encoded]
        await upload_over_budget(host, branch, new_upload, monkeypatch)
        assert request_image_data(llm.requests[-1]) == [new_upload]
        old, new = branch_log.replay().images
        assert old["imageId"] == copied["imageId"] and old["evictionReason"] == "provider_body_limit"
        assert new["active"] and new["delivered"]
        assert "already seen" in str(llm.requests[-1])
    finally:
        await host.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("restart", [False, True])
async def test_edit_retains_only_prefix_image_until_body_limit(tmp_path, restart, upload_images, monkeypatch):
    llm = CaptureLLM()
    llm.capabilities = {"image_input": True}
    host = adapter(tmp_path, llm)
    encoded, new_upload = upload_images
    try:
        session = await host.new_session(**acp_params(SimpleNamespace(
            cwd=str(tmp_path), field_meta={"session_id": "image-revision"},
        )))
        for turn_id in ("t1", "t2"):
            await host.prompt(**acp_params(SimpleNamespace(
                sessionId=session.sessionId, field_meta={"turn_id": turn_id},
                prompt=[{"type": "text", "text": turn_id},
                        {"type": "image", "data": encoded, "mimeType": "image/png"}],
            )))
        log = host._sessions[session.sessionId].agent.session_log
        original_images = log.replay().images
        assert len(original_images) == 2
        await host.prompt(**acp_params(request(session, "Replace the second turn.", "t3", edit("t2"))))
        state = host._sessions[session.sessionId]
        assert [ref["imageId"] for ref in state.agent.image_context.images] == [original_images[0]["imageId"]]
        assert log.replay().model_round == 2
        assert len([block for message in llm.requests[-1] if isinstance(message.content, list)
                    for block in message.content if block.get("type") == "input_image"]) == 1
        if restart:
            await host.resume_session(str(tmp_path), session.sessionId)
        await host.prompt(**acp_params(request(session, "Third accepted inference.", "t4")))
        assert any(isinstance(message.content, list) for message in llm.requests[-1])
        await host.prompt(**acp_params(request(session, "Fourth accepted inference.", "t5")))
        assert request_image_data(llm.requests[-1]) == [encoded]
        await upload_over_budget(host, session, new_upload, monkeypatch)
        assert request_image_data(llm.requests[-1]) == [new_upload]
        old, new = host._sessions[session.sessionId].agent.session_log.replay().images
        assert old["imageId"] == original_images[0]["imageId"] and old["evictionReason"] == "provider_body_limit"
        assert new["imageId"] != original_images[1]["imageId"] and new["delivered"]
    finally:
        await host.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", ["none", "extra", "all"])
async def test_connector_upgrade_preserves_available_skills_when_editing_history(tmp_path, missing):
    import json

    from box_agent.tools.skill_loader import SkillLoader

    root = tmp_path / "skills"
    receipt = root / ".installations" / "demo.json"
    receipt.parent.mkdir(parents=True)

    def publish(version):
        revision = f"v-{version}-" + "a" * 32
        package = root.parent / "skill-versions" / "connector-demo" / revision
        package.mkdir(parents=True)
        for folder in ("left", "right", "extra"):
            if version == 2 and missing in ("all", folder):
                continue
            file = package / folder / "SKILL.md"
            file.parent.mkdir(parents=True)
            name = "extra" if folder == "extra" else "guide"
            file.write_text(f"---\nname: {name}\ndescription: Guide\n---\n{folder}-v{version}", encoding="utf-8")
        receipt.write_text(json.dumps({"connectorId": "demo", "entries": [
            {"scope": "connector", "directory": "connector-demo", "revision": revision}
        ]}))

    publish(1)
    loader = SkillLoader(sources=[(root, "connector")])
    loader.discover_skills()
    names = [name for name in loader.list_skills() if name.startswith("connector:demo:guide#")]
    assert len(set(names)) == 2
    host = adapter(tmp_path, CaptureLLM())
    try:
        session = await host.new_session(**acp_params(SimpleNamespace(cwd=str(tmp_path), field_meta={})))
        await host.prompt(**acp_params(request(session, "keep", "t1")))
        agent = host._sessions[session.sessionId].agent
        runtime = agent.skill_runtime
        runtime.loader = loader
        owners = {name: loader.get_skill(name).skill_path.parent.name for name in names}
        for name, folder in owners.items():
            assert f"{folder}-v1" in runtime.read(name).content
        assert "extra-v1" in runtime.read("connector:demo:extra").content
        await host.prompt(**acp_params(request(session, "discard", "t2")))
        publish(2)
        loader.discover_skills()
        req = request(session, "replace", "t3", edit("t2"))
        result = await host.prompt(**acp_params(req))
        assert result.field_meta["historyRevisionId"] == "t3"
        assert agent.session_log.current_revision() == "t3"
        if missing == "all":
            assert not runtime.state.reads
            return
        for name, folder in owners.items():
            assert f"{folder}-v2" in runtime.state.reads[name].prompt
        assert ("connector:demo:extra" in runtime.state.reads) is (missing == "none")
    finally:
        await host.aclose()
