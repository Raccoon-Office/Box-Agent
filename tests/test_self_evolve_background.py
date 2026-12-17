"""Background learning never owns a session or waits on its user-facing lifecycle."""

import asyncio
from contextvars import ContextVar
import gc
from threading import Event
import weakref

import pytest

from box_agent.events import DoneEvent, StopReason
from box_agent.llm import LLMClient, SessionBoundLLM
from box_agent.plugins.self_evolve import create_runtime, run_qa
from box_agent.plugins.self_evolve.extractor import learning_route
from box_agent.schema import LLMProvider
from tests.test_self_evolve_qa_switches import open_session, seed_experience
from tests.test_self_evolve_skill_delivery import LearningProvider, config_at
from tests.test_skill_entry_boundaries import loader_at


async def chat(session, **settings):
    events = [event async for event in run_qa(session, "Read the demo, then try the absent Skill.", **settings)]
    assert [event.stop_reason for event in events if isinstance(event, DoneEvent)] == [StopReason.END_TURN]


@pytest.mark.parametrize("pause", ["experience_extract", "experience_consolidate"])
async def test_old_learning_cannot_repopulate_a_rolled_back_skill(tmp_path, monkeypatch, pause):
    loader, app = loader_at(tmp_path / "skills"), create_runtime()
    source = loader.get_skill("demo").skill_path
    source.write_text(source.read_text().replace("name: demo", "name: demo\nversion: 1.0.0"))
    loader.discover_skills()
    provider = LearningProvider()
    started, release = asyncio.Event(), asyncio.Event()
    generate = provider.generate

    async def delayed(messages, *, call_kind):
        if call_kind == pause:
            started.set()
            await release.wait()
        return await generate(messages, call_kind=call_kind)

    monkeypatch.setattr(provider, "generate", delayed)
    try:
        session, rt = await open_session(app, config_at(tmp_path), loader, provider)
        await chat(session)
        await asyncio.wait_for(started.wait(), 3)
        skill = loader.get_skill("demo")
        original = skill.skill_path.read_text()
        tool = session.agent.tools["get_skill"]
        skill.skill_path.write_text(original.replace("1.0.0", "2.0.0"))
        assert (await tool.execute("demo")).raw_output["skill_reference"]["base_revision"] == "2.0.0"
        skill.skill_path.write_text(original)
        assert (await tool.execute("demo")).raw_output["skill_reference"]["base_revision"] == "1.0.0"
        release.set()
        await asyncio.wait_for(rt.drain(), 3)
        doc = rt.records.load("demo")
        assert not doc["facts"] and not doc["observations"]
        job, = rt.store.jobs()
        assert job["state"] == "completed" and not job["progress"]["result_refs"]
        assert "先核对已安装的名称。" not in (await tool.execute("demo")).content

        fresh, new_rt = await open_session(app, config_at(tmp_path), loader, LearningProvider())
        await chat(fresh)
        await asyncio.wait_for(new_rt.drain(), 3)
        assert "先核对已安装的名称。" in (await tool.execute("demo")).content
    finally:
        release.set()
        await app.aclose()


def test_route_excludes_credentials_and_distinguishes_model_selection():
    first, second = LearningProvider(), LearningProvider()
    first.api_base += "/"
    first.api_key, second.api_key = "fixture-a", "fixture-b"
    assert learning_route(first) == learning_route(second)
    second.model = "other"
    assert learning_route(first) != learning_route(second)
    second.model = first.model
    second.auto_model_candidates = [{"model": "extra"}]
    assert learning_route(first) != learning_route(second)
    for endpoint in (None, "", "https://user@example.invalid/v1", "https://example.invalid/v1?key=fixture"):
        second.api_base = endpoint
        assert learning_route(second) is None


async def test_standalone_sdk_releases_session_and_uses_a_separate_transport(tmp_path, monkeypatch):
    loader = loader_at(tmp_path / "skills")
    llm = LLMClient(api_key="test", provider=LLMProvider.OPENAI, model="offline")
    provider = LearningProvider()
    started, release, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()
    prompt = ContextVar("prompt", default=None)
    calls = []
    close = LLMClient.aclose

    async def generate(self, messages, *args, call_kind="", **kwargs):
        calls.append((self._client.client, prompt.get()))
        if call_kind == "experience_extract":
            started.set()
            await release.wait()
        return await provider.generate(messages, call_kind=call_kind)

    async def closed(self):
        await close(self)
        if self is not llm:
            finished.set()

    monkeypatch.setattr(LLMClient, "generate_stream", provider.generate_stream)
    monkeypatch.setattr(LLMClient, "generate", generate)
    monkeypatch.setattr(LLMClient, "aclose", closed)
    session, runtime = await open_session(None, config_at(tmp_path), loader, SessionBoundLLM(llm))
    path = runtime.documents.path(loader.get_skill("demo"), "_unversioned")
    owner = weakref.ref(runtime)
    try:
        token = prompt.set("foreground")
        try:
            await chat(session)
        finally:
            prompt.reset(token)
        await asyncio.wait_for(started.wait(), 3)
        await asyncio.wait_for(session.aclose(), 2)
        await llm.aclose()
        del session, runtime, loader
        await asyncio.sleep(0)
        gc.collect()
        assert owner() is None
        assert not finished.is_set()
        release.set()
        await asyncio.wait_for(finished.wait(), 3)
        transport = calls[0][0]
        assert transport is not llm._client.client
        assert calls == [(transport, None), (transport, None)]
        assert transport.is_closed()
        assert "先核对已安装的名称。" in path.read_text()
    finally:
        release.set()
        await llm.aclose()


async def test_stalled_publication_does_not_delay_skill_use_switch_or_session_close(tmp_path, monkeypatch):
    loader, app = loader_at(tmp_path / "skills"), create_runtime()
    session, runtime = await open_session(app, config_at(tmp_path), loader, LearningProvider())
    path = seed_experience(runtime, loader.get_skill("demo"))
    started, release = Event(), Event()
    sync = runtime.documents.sync

    def blocked_sync(*args):
        started.set()
        release.wait(10)
        return sync(*args)

    monkeypatch.setattr(runtime.documents, "sync", blocked_sync)
    try:
        await asyncio.wait_for(chat(session), 2)
        assert await asyncio.to_thread(started.wait, 1)
        assert "PUBLISHED" in session.skill_loader.get_skill("demo").content
        await asyncio.wait_for(chat(session, learn=False, use_experience=True), 2)
        assert "PUBLISHED" in session.skill_loader.get_skill("demo").content
        await asyncio.wait_for(session.aclose(), 2)
        assert "PUBLISHED" in path.read_text()
        release.set()
        await asyncio.wait_for(runtime.drain(), 3)
        assert "先核对已安装的名称。" in path.read_text()
    finally:
        release.set()
        await app.aclose()


async def test_stalled_log_scan_does_not_hold_the_end_of_the_turn(tmp_path, monkeypatch):
    loader, app = loader_at(tmp_path / "skills"), create_runtime()
    session, runtime = await open_session(app, config_at(tmp_path), loader, LearningProvider())
    started, release = Event(), Event()
    collect = runtime.reader.collect

    def blocked_scan(*args):
        started.set()
        release.wait(5)
        return collect(*args)

    try:
        await chat(session)
        await runtime.drain()
        monkeypatch.setattr(runtime.reader, "collect", blocked_scan)
        prompt = asyncio.create_task(chat(session))
        try:
            assert await asyncio.to_thread(started.wait, 2)
            done, _ = await asyncio.wait([prompt], timeout=1)
            assert prompt in done
            await asyncio.wait_for(session.aclose(), 1)
        finally:
            release.set()
            await prompt
        await asyncio.wait_for(runtime.drain(), 3)
        assert [j["state"] for j in runtime.store.jobs()] == ["completed", "completed"]
    finally:
        await app.aclose()


async def test_busy_sqlite_writer_defers_collection_without_holding_the_prompt(tmp_path):
    loader, app = loader_at(tmp_path / "skills"), create_runtime()
    session, runtime = await open_session(app, config_at(tmp_path), loader, LearningProvider())
    try:
        await chat(session)
        await asyncio.wait_for(runtime.drain(), 3)
        with runtime.store.db() as writer:
            writer.execute("BEGIN IMMEDIATE")
            await asyncio.wait_for(chat(session), 2)
            await asyncio.wait_for(session.aclose(), 2)
            assert len(runtime.store.jobs()) == 1
        await asyncio.wait_for(runtime.drain(), 3)
        assert [(job["locator"]["turn"], job["state"]) for job in runtime.store.jobs()] == [
            (1, "completed"), (2, "completed"),
        ]
    finally:
        await app.aclose()


@pytest.mark.parametrize("failure", ["model", "timeout", "sync", "storage"])
async def test_learning_faults_leave_the_foreground_available(tmp_path, monkeypatch, failure):
    provider, app = LearningProvider(), create_runtime()
    loader = loader_at(tmp_path / "skills")
    config = config_at(tmp_path, model_timeout_seconds=0.05)
    if failure == "storage":
        (tmp_path / "state").write_text("not a directory")
    session, runtime = await open_session(app, config, loader, provider)
    generate = provider.generate

    async def failed_model(messages, *, call_kind):
        if call_kind == "experience_extract":
            if failure == "timeout":
                await asyncio.Event().wait()
            if failure == "model":
                raise RuntimeError("offline")
        return await generate(messages, call_kind=call_kind)

    def failed_sync(*args):
        raise OSError("unavailable")

    monkeypatch.setattr(provider, "generate", failed_model)
    if failure == "sync":
        monkeypatch.setattr(runtime.documents, "sync", failed_sync)
    try:
        await chat(session)
        await chat(session)
        await asyncio.wait_for(runtime.drain(), 3)
        if failure == "storage":
            assert runtime.store is None
        else:
            first, second = runtime.store.jobs()
            assert first["state"] == ("completed" if failure == "sync" else "failed")
            if failure == "sync":
                assert first["attempts"] == 1
                assert provider.learning == ["experience_extract", "experience_consolidate"]
                monkeypatch.undo()
                assert await runtime.sync_skills() == 1
                assert "先核对已安装的名称。" in (await session.agent.tools["get_skill"].execute("demo")).content
            else:
                assert first["attempts"] == 3
            assert second["state"] == "completed"
    finally:
        await app.aclose()


async def test_only_application_shutdown_times_out_and_next_runtime_recovers(tmp_path, monkeypatch):
    config = config_at(tmp_path, shutdown_timeout_seconds=0.1)
    loader, app, llm = loader_at(tmp_path / "skills"), create_runtime(), LearningProvider()
    entered, cancelled = asyncio.Event(), asyncio.Event()

    async def stall(messages, *, call_kind):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    monkeypatch.setattr(llm, "generate", stall)
    session, runtime = await open_session(app, config, loader, llm)
    try:
        await chat(session)
        await asyncio.wait_for(entered.wait(), 3)
        await session.aclose()
        assert not cancelled.is_set()
    finally:
        await asyncio.wait_for(app.aclose(), 2)
    assert cancelled.is_set()
    assert runtime.store.jobs()[0]["state"] == "pending"

    app = create_runtime()
    resumed = LearningProvider()
    try:
        session, runtime = await open_session(app, config, loader, resumed)
        await chat(session, learn=False)
        assert not resumed.learning
        await chat(session)
        await asyncio.wait_for(runtime.drain(), 3)
        assert [job["state"] for job in runtime.store.jobs()] == ["completed", "completed"]
        assert resumed.learning == ["experience_extract", "experience_consolidate"]
    finally:
        await app.aclose()
