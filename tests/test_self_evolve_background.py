"""Background learning never owns a session or waits on its user-facing lifecycle."""

import asyncio
from contextvars import ContextVar
import gc
import json
from pathlib import Path
from threading import Event
import weakref

import httpx
import pytest

from box_agent.events import DoneEvent, StopReason, ToolCallResult
from box_agent.llm import LLMClient, SessionBoundLLM
from box_agent.plugins.self_evolve import create_runtime, run_qa
from box_agent.plugins.self_evolve.background import _client_factory
from box_agent.plugins.self_evolve.extractor import learning_route
from box_agent.retry import RetryConfig
from box_agent.schema import LLMProvider, Message
from box_agent.tools.skill_loader import SkillLoader
from tests.self_evolve_test_support import PROGRESS_TIMEOUT, STALL_TIMEOUT
from tests.test_self_evolve_qa_switches import open_session, seed_experience
from tests.test_self_evolve_skill_delivery import LearningProvider, config_at
from tests.test_skill_entry_boundaries import loader_at


async def chat(session, **settings):
    events = [event async for event in run_qa(session, "Read the demo, then try the absent Skill.", **settings)]
    assert [event.stop_reason for event in events if isinstance(event, DoneEvent)] == [StopReason.END_TURN]


async def test_expert_session_never_probes_storage_to_choose_a_directory(tmp_path, monkeypatch):
    from box_agent.plugins.self_evolve.models import digest

    expert = loader_at(tmp_path / "package").get_skill("demo").skill_path.parent
    loader = SkillLoader(sources=[]).with_expert_skill_sources(["demo"], skill_directories=[expert])
    app, llm = create_runtime(), LearningProvider()
    key = digest([str(root) for root in loader.expert_skill_directories])
    original = Path.is_dir
    probes = []

    def check(path):
        if path.name == key and path.parent.name == "experts":
            probes.append(path)
        return original(path)

    try:
        with monkeypatch.context() as patch:
            patch.setattr(Path, "is_dir", check)
            session, rt = await open_session(app, config_at(tmp_path, enabled=False), loader, llm)
            tool = session.agent.tools["get_skill"]
            await chat(session, learn=False, use_experience=False)
            assert not probes and rt.store is None
            assert rt.directory.name == key and not rt.directory.exists()
        llm.requests.clear()
        await chat(session, learn=True, use_experience=True)
        await asyncio.wait_for(rt.drain(), 3)
        assert session.agent.tools["get_skill"] is tool
        assert not (rt.directory.parent.parent / "local-learning.sqlite3").exists()
        assert rt.store.jobs()[0]["state"] == "completed"
        assert llm.learning == ["experience_extract", "experience_consolidate"]
    finally:
        await app.aclose()


@pytest.mark.parametrize("version", ["1.0.0", "2.0.0"])
async def test_expert_package_cannot_replace_builtin_experience(tmp_path, version):
    builtin, package = tmp_path / "builtin", tmp_path / "package"
    for directory, revision in ((builtin, "1.0.0"), (package, version)):
        path = directory / "demo" / "SKILL.md"
        path.parent.mkdir(parents=True)
        path.write_text(f"---\nname: demo\ndescription: example\nversion: {revision}\n---\n{directory.name}\n")
    loader = SkillLoader(sources=[(builtin, "builtin")])
    loader.discover_skills()
    expert = loader.with_expert_skill_sources(["demo"], skill_directories=[package / "demo"])
    assert expert.get_skill("demo").source == "expert"
    app = create_runtime()
    cfg = config_at(tmp_path, learn=False, use_experience=True)
    try:
        regular, rt = await open_session(app, cfg, loader, LearningProvider())
        copy = seed_experience(rt, loader.get_skill("demo"))
        tool = regular.agent.tools["get_skill"]
        assert "PUBLISHED" in (await tool.execute("demo")).content
        prior = rt.documents.records.load("demo")
        other, scoped = await open_session(app, cfg, expert, LearningProvider())
        read = await other.agent.tools["get_skill"].execute("demo")
        assert "package" in read.content and "PUBLISHED" not in read.content
        assert rt.documents.records.load("demo") == prior and copy.is_file()
        await chat(other, learn=True)
        await scoped.drain()
        assert scoped.store.jobs()[0]["state"] == "completed"
        assert "先核对已安装的名称。" in (await other.agent.tools["get_skill"].execute("demo")).content
        await other.aclose()
        reopened, _ = await open_session(app, cfg, expert, LearningProvider())
        assert "先核对已安装的名称。" in (await reopened.agent.tools["get_skill"].execute("demo")).content
        assert "PUBLISHED" in (await tool.execute("demo")).content
        assert rt.documents.records.load("demo") == prior
    finally:
        await app.aclose()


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
    started, release, resumed = Event(), Event(), Event()
    sync = runtime.documents.sync

    def blocked_sync(*args):
        started.set()
        release.wait(STALL_TIMEOUT)
        resumed.set()
        return sync(*args)

    monkeypatch.setattr(runtime.documents, "sync", blocked_sync)
    try:
        await asyncio.wait_for(chat(session), PROGRESS_TIMEOUT)
        assert await asyncio.to_thread(started.wait, PROGRESS_TIMEOUT)
        assert "PUBLISHED" in session.skill_loader.get_skill("demo").content
        await asyncio.wait_for(chat(session, learn=False, use_experience=True), PROGRESS_TIMEOUT)
        assert "PUBLISHED" in session.skill_loader.get_skill("demo").content
        await asyncio.wait_for(session.aclose(), PROGRESS_TIMEOUT)
        assert not resumed.is_set()
        assert "PUBLISHED" in path.read_text()
        release.set()
        await asyncio.wait_for(runtime.drain(), PROGRESS_TIMEOUT)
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

    calls = []

    async def failed_model(messages, *, call_kind):
        calls.append(call_kind)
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
        await asyncio.wait_for(runtime.drain(), PROGRESS_TIMEOUT)
        if failure == "storage":
            assert runtime.store is None
        else:
            first, second = runtime.store.jobs()
            assert first["state"] == ("completed" if failure == "sync" else "failed")
            if failure == "timeout":
                assert first["error"] == "TimeoutError"
            if failure == "sync":
                assert first["attempts"] == 1
                assert provider.learning == ["experience_extract", "experience_consolidate"]
                monkeypatch.undo()
                assert await runtime.sync_skills() == 1
                assert "先核对已安装的名称。" in (await session.agent.tools["get_skill"].execute("demo")).content
            else:
                assert first["attempts"] == 1 and calls == ["experience_extract"]
            assert second["state"] == "completed"
    finally:
        await app.aclose()


async def test_interrupted_learning_is_not_sent_again_on_restart(tmp_path, monkeypatch):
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
    # The cancelled worker records the failure after the shutdown grace period;
    # a FULL-sync SQLite commit on Windows can take longer than that.
    for _ in range(300):
        if runtime.store.jobs()[0]["state"] != "running":
            break
        await asyncio.sleep(0.01)
    assert runtime.store.jobs()[0]["state"] == "failed"

    app = create_runtime()
    resumed = LearningProvider()
    try:
        session, runtime = await open_session(app, config, loader, resumed)
        await chat(session, learn=False)
        assert not resumed.learning
        # Give the new prompt its own failed step. Only this step should be learned.
        resumed.requests.clear()
        await chat(session)
        await asyncio.wait_for(runtime.drain(), 3)
        assert [job["state"] for job in runtime.store.jobs()] == ["failed", "completed"]
        assert resumed.learning == ["experience_extract", "experience_consolidate"]
    finally:
        await app.aclose()


@pytest.mark.parametrize("provider,status", [
    (LLMProvider.OPENAI, 503), (LLMProvider.ANTHROPIC, 429), (LLMProvider.OPENAI, 400),
])
async def test_learning_sends_one_http_request_without_changing_chat_retries(monkeypatch, provider, status):
    requests = []

    async def reject(self, request, **kwargs):
        requests.append(request.url.path)
        error = {"message": "use max_completion_tokens", "code": "unsupported_parameter", "param": "max_tokens"}
        return httpx.Response(status, json={"error": error}, headers={"retry-after-ms": "1"}, request=request)

    monkeypatch.setattr(httpx.AsyncClient, "send", reject)
    policy = RetryConfig(max_retries=1, initial_delay=0.001)
    chat_client = LLMClient(api_key="test", api_base="https://test.invalid/v1", provider=provider,
                            model="offline", retry_config=policy)
    factory, owned = _client_factory(chat_client)
    learning = factory()
    try:
        assert owned
        messages = [Message(role="user", content="test")]
        with pytest.raises(Exception) as error:
            await learning.for_model("offline").generate(messages, call_kind="experience_extract")
        assert len(requests) == 1
        assert getattr(error.value, "status_code", None) == status
        assert chat_client.retry_config is policy and policy.enabled and policy.max_retries == 1
        assert chat_client._client.client.max_retries > 0
        with pytest.raises(Exception) as chat_error:
            await chat_client.generate(messages)
        assert len(requests) > 2 and str(status) in str(chat_error.value)
    finally:
        await learning.aclose()
        await chat_client.aclose()


@pytest.mark.parametrize("installed", [False, True])
async def test_background_sync_observes_upgrade_and_rollback_without_foreground_read(tmp_path, installed):
    loader, app = loader_at(tmp_path / "skills"), create_runtime()
    source = loader.get_skill("demo").skill_path
    original = source.read_text()

    def version(value):
        if installed:
            (source.parent / ".skill-installation.json").write_text(
                json.dumps({"source": "hub", "versionId": value}))
        else:
            source.write_text(original.replace("name: demo", f"name: demo\nversion: {value}"))

    version("release-a")
    loader.discover_skills()
    try:
        provider = LearningProvider()
        session, rt = await open_session(app, config_at(tmp_path), loader, provider)
        await rt.start(provider)
        await rt.drain()
        old = seed_experience(rt, loader.get_skill("demo"))
        await rt.sync_skills()
        queue = rt._worker.queue
        version("release-b")
        await queue.publish()
        doc = rt.records.load("demo")
        assert doc["base_revision"] == "release-b"
        assert not doc["facts"] and not doc["observations"] and not old.exists()
        version("release-a")
        await queue.publish()
        assert rt.records.load("demo")["base_revision"] == "release-a"
        read = await session.agent.tools["get_skill"].execute("demo")
        assert read.success and "PENDING" not in read.content
    finally:
        await app.aclose()


async def test_market_marker_never_blocks_the_native_catalog_or_another_skill(tmp_path, monkeypatch):
    root = tmp_path / "skills"
    loader = loader_at(root)
    folder = root / "other"
    folder.mkdir()
    (folder / "SKILL.md").write_text("---\nname: other\ndescription: other\n---\nBODY")
    marker = folder / ".skill-installation.json"
    marker.write_text(json.dumps({"source": "hub", "versionId": "1.0"}))
    entered, release = Event(), Event()
    original = Path.read_text

    def blocked(path, *args, **kwargs):
        if path == marker:
            entered.set()
            release.wait(6)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", blocked)
    try:
        result = await loader.avalidate_references(("demo",), timeout=1, allow_stale=False)
        assert not entered.is_set() and not result.timed_out
        assert "METHOD_BODY" in result.resolve("demo").prompt
    finally:
        release.set()


async def test_open_turn_before_upgrade_cannot_relearn_after_rollback(tmp_path):
    loader, app = loader_at(tmp_path / "skills"), create_runtime()
    source = loader.get_skill("demo").skill_path
    original = source.read_text().replace("name: demo", "name: demo\nversion: release-a")
    source.write_text(original)
    loader.discover_skills()
    try:
        first, rt = await open_session(app, config_at(tmp_path), loader, LearningProvider())
        second, current = await open_session(app, config_at(tmp_path), loader, LearningProvider())
        tool = second.agent.tools["get_skill"]
        switched = False
        async for event in run_qa(first, "Read the demo, then try the absent Skill."):
            if isinstance(event, ToolCallResult) and not event.success and not switched:
                source.write_text(original.replace("release-a", "release-b"))
                assert (await tool.execute("demo")).raw_output["skill_reference"]["base_revision"] == "release-b"
                source.write_text(original)
                assert (await tool.execute("demo")).raw_output["skill_reference"]["base_revision"] == "release-a"
                switched = True
        assert switched
        await asyncio.wait_for(rt.drain(), 3)
        doc = rt.records.load("demo")
        assert not doc["facts"] and not doc["observations"]
        job, = rt.store.jobs()
        assert job["state"] == "completed" and not job["progress"]["result_refs"]
        assert "先核对已安装的名称。" not in (await tool.execute("demo")).content
        await chat(second)
        await asyncio.wait_for(current.drain(), 3)
        reread = await tool.execute("demo")
        assert "先核对已安装的名称。" in reread.content
        latest = current.records.load("demo")
        assert reread.raw_output["skill_reference"]["base_generation"] == latest["base_generation"] == 2
        assert {row["base_generation"] for row in latest["facts"].values()} == {2}
    finally:
        await app.aclose()


@pytest.mark.parametrize("published", [False, True])
async def test_catalog_captured_before_rollback_cannot_claim_the_new_generation(
    tmp_path, monkeypatch, published,
):
    loader, app = loader_at(tmp_path / "skills"), create_runtime()
    path = loader.get_skill("demo").skill_path
    original = path.read_text().replace("name: demo", "name: demo\nversion: release-a")
    path.write_text(original)
    loader.discover_skills()
    try:
        llm = LearningProvider()
        first, rt = await open_session(app, config_at(tmp_path), loader, llm)
        second, current = await open_session(app, config_at(tmp_path), loader, LearningProvider())
        tool = second.agent.tools["get_skill"]
        assert (await tool.execute("demo")).raw_output["skill_reference"]["base_revision"] == "release-a"
        native = rt.source_loader.avalidate_references
        switched = False

        async def roll_back_after_sampling(names, **kwargs):
            nonlocal switched
            snapshot = await native(names, **kwargs)
            if "demo" in names and not switched:
                switched = True
                path.write_text(original.replace("release-a", "release-b"))
                assert (await tool.execute("demo")).raw_output["skill_reference"]["base_generation"] == 1
                path.write_text(original)
                assert (await tool.execute("demo")).raw_output["skill_reference"]["base_generation"] == 2
                if published:
                    await chat(second)
                    await asyncio.wait_for(current.drain(), 3)
            return snapshot

        monkeypatch.setattr(rt.source_loader, "avalidate_references", roll_back_after_sampling)
        await chat(first)
        assert switched
        await asyncio.wait_for(rt.drain(), 3)
        doc = rt.records.load("demo")
        assert len(doc["facts"]) == len(doc["observations"]) == int(published)
        assert not llm.learning
        assert ("先核对已安装的名称。" in (await tool.execute("demo")).content) == published
    finally:
        await app.aclose()
