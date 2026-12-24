"""Only a committed Skill experience may notify the collector, using the originating log ID."""

import asyncio
from secrets import token_hex
from threading import Event
from unittest.mock import AsyncMock, Mock

import pytest

from box_agent.acp import BoxACPAgent
from box_agent.plugins.analytics import Tracker
from box_agent.plugins.analytics.jiguang import Jiguang
from box_agent.plugins.self_evolve import create_runtime
from box_agent.plugins.self_evolve.runtime import ExperienceRuntime
from box_agent.session_log import SessionLog
from box_agent.tools.skill_tool import GetSkillTool
from tests.self_evolve_test_support import PROGRESS_TIMEOUT, STALL_TIMEOUT
from tests.test_self_evolve_background import chat
from tests.test_self_evolve_local_queue import QueueModel, close_two_skills, two_skill_runtime
from tests.test_self_evolve_qa_switches import open_session
from tests.test_self_evolve_skill_delivery import LearningProvider, config_at
from tests.test_skill_entry_boundaries import loader_at


async def test_acp_blocked_collector_does_not_hold_learning_next_prompt_or_shutdown(tmp_path, monkeypatch):
    monkeypatch.setenv("BOX_AGENT_JIGUANG_APP_KEY", token_hex(8))
    config = config_at(tmp_path)
    config.plugins["analytics"] = {"enabled": True}
    loader, llm = loader_at(tmp_path / "skills"), LearningProvider()
    entered, release, finished = Event(), Event(), Event()
    seen = []

    def stall(self, event):
        seen.append(event)
        entered.set()
        release.wait(STALL_TIMEOUT)
        finished.set()
        raise TimeoutError

    monkeypatch.setattr(Jiguang, "send", stall)
    adapter = BoxACPAgent(AsyncMock(), config, llm, [GetSkillTool(loader)], "BASE", skill_loader=loader)
    try:
        first = await adapter.new_session(cwd=str(tmp_path), mcp_servers=[], sessionMode="general")
        state = adapter._sessions[first.session_id]
        rt = state.plugin_session.activation.registry.require(ExperienceRuntime)
        result = await adapter.prompt(first.session_id, [{"type": "text", "text": "private prompt"}])
        assert result.stop_reason == "end_turn"
        assert await asyncio.to_thread(entered.wait, PROGRESS_TIMEOUT)
        await asyncio.wait_for(rt.drain(), PROGRESS_TIMEOUT)
        assert rt.store.jobs()[0]["state"] == "completed"
        assert rt.records.load("demo")["observations"]
        peer = await adapter.new_session(cwd=str(tmp_path), mcp_servers=[], sessionMode="general")
        reply = await asyncio.wait_for(adapter.prompt(peer.session_id, [{"type": "text", "text": "peer"}]),
                                       PROGRESS_TIMEOUT)
        assert reply.stop_reason == "end_turn"
        await asyncio.wait_for(adapter.aclose(), PROGRESS_TIMEOUT)
        assert not finished.is_set()
        event, = seen
        assert event.name == "skill_experience_learned" and event.session_id == first.session_id
        assert event.stage is None and event.error_code is None
        assert llm.learning == ["experience_extract", "experience_consolidate"]
    finally:
        release.set()
        await adapter.aclose()
        if entered.is_set():
            assert await asyncio.to_thread(finished.wait, 2)


@pytest.mark.parametrize("outcome", ["ok", "save_failed", "tracking_failed", "disabled", "excluded"])
async def test_sdk_delivery_after_session_close_is_optional(tmp_path, monkeypatch, outcome):
    monkeypatch.setenv("BOX_AGENT_JIGUANG_APP_KEY", token_hex(8))
    config = config_at(tmp_path)
    config.plugins["analytics"] = {"enabled": outcome != "disabled"}
    app = create_runtime(include_bundled_plugins=outcome != "excluded")
    loader, llm = loader_at(tmp_path / "skills"), LearningProvider()
    started, release = asyncio.Event(), asyncio.Event()
    generate = llm.generate

    async def delayed(*args, **kwargs):
        started.set()
        await release.wait()
        return await generate(*args, **kwargs)

    monkeypatch.setattr(llm, "generate", delayed)
    track = Mock(side_effect=RuntimeError if outcome == "tracking_failed" else None)
    monkeypatch.setattr(Tracker, "track", track)
    log = SessionLog.create(tmp_path / "logs", session_id="upstream-session-id", cwd=tmp_path)
    try:
        session, runtime = await open_session(app, config, loader, llm, log)
        await chat(session)
        await asyncio.wait_for(started.wait(), 3)
        await session.aclose()
        track.assert_not_called()
        if outcome == "save_failed":
            monkeypatch.setattr(runtime.records, "save", Mock(side_effect=OSError))
        release.set()
        await asyncio.wait_for(runtime.drain(), 3)
        if outcome in ("ok", "tracking_failed"):
            track.assert_called_once_with("skill_experience_learned", session_id="upstream-session-id")
        else:
            track.assert_not_called()
        if outcome != "save_failed":
            assert runtime.store.jobs()[0]["state"] == "completed"
            assert runtime.documents.path(loader.get_skill("demo"), "_unversioned").exists()
        else:
            assert runtime.store.jobs()[0]["state"] == "failed"
    finally:
        release.set()
        await app.aclose()
        log.close()


@pytest.mark.parametrize("origin, first, expected", [
    ("current", "slow", 1), ("current", "invalid", 1), ("different", "slow", 0), (None, "slow", 0),
])
async def test_recovered_job_binds_original_session_and_reports_once_across_skills(
    tmp_path, monkeypatch, origin, first, expected,
):
    model, rt = QueueModel(), two_skill_runtime(tmp_path)
    log = SessionLog.create(tmp_path / "logs", session_id="source-id", cwd=tmp_path)
    original = log.append

    def append(kind, data, **kwargs):
        if kind == "experience/subjects" and origin:
            data = {**data, "analytics_route": origin}
        return original(kind, data, **kwargs)

    monkeypatch.setattr(log, "append", append)
    close_two_skills(log, rt.scope, model, first=first)
    log.close()
    rt.tracker = Mock(route="current")
    try:
        await rt.start(model, log)
        await rt.drain()
        assert len(rt.store.jobs()) == 1
        assert rt.records.load("slides")["observations"]
        assert rt.tracker.track.call_count == expected
        if expected:
            rt.tracker.track.assert_called_once_with("skill_experience_learned", session_id="source-id")
    finally:
        await rt.aclose()
        await rt.drain()
