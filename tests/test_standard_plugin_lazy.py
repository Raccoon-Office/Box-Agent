"""On-demand activation through the same catalog used by ACP."""
import asyncio
from collections import OrderedDict
import json
import threading

import pytest

from box_agent.tools import mcp_loader, mcp_tool_catalog, skill_loader
from box_agent.tools.mcp_tool_search import ToolSearchTool
from box_agent.tools.setup import initialize_base_tools
from tests.test_standard_plugin_mcp_reconcile import SERVER, profile, write_servers
from tests.test_standard_plugin_projection import config, skill


async def discover(primary):
    await mcp_loader.load_mcp_tools_async(str(primary), defer_standard_plugins=True)
    return ToolSearchTool(mcp_tool_catalog.get_mcp_tool_catalog(), OrderedDict())


async def test_selection_starts_only_one_plugin_and_cancelled_waiter_does_not_stop_it(profile, monkeypatch):
    primary, projected = profile
    write_servers(projected, {"weather": SERVER, "other": SERVER})
    search = await discover(primary)
    result = await search.execute(queries=["weather"])
    assert result.success and json.loads(result.content)["plugin_candidates"][0]["server_name"] == "weather"
    assert not mcp_loader._mcp_connections
    started, release = asyncio.Event(), asyncio.Event()
    original = mcp_loader.reconnect_mcp_server
    calls = []

    async def delayed(name, **kwargs):
        calls.append(name)
        started.set()
        await release.wait()
        return await original(name, **kwargs)

    monkeypatch.setattr(mcp_loader, "reconnect_mcp_server", delayed)
    first = asyncio.create_task(search.execute(server_name="weather"))
    await asyncio.wait_for(started.wait(), 2)
    second = asyncio.create_task(search.execute(tool_names=["mcp__weather__echo"]))
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    release.set()
    reply = await asyncio.wait_for(second, 8)
    assert reply.success and "mcp__weather__echo" in reply.content, reply
    assert calls == ["weather"]
    tool, = mcp_loader.get_mcp_tools_for_server("weather")
    assert (await tool.execute(text="live")).success
    assert not mcp_loader.get_mcp_tools_for_server("other")


async def test_hints_help_search_but_never_launch_changed_or_removed_plugin(profile):
    primary, projected = profile
    definition = {**SERVER, "x-raccoon-standard-plugin": "3d7c01eb-499e-43ad-ac11-6a66a4370d6d",
                  "x-raccoon-standard-package": {"id": "pkg", "version": "1", "slots": []}}
    write_servers(projected, {"weather": definition})
    search = await discover(primary)
    assert (await search.execute(server_name="weather")).success
    await asyncio.gather(*tuple(mcp_loader._mcp_recovery_jobs))
    await mcp_loader.cleanup_mcp_connections()
    search = await discover(primary)
    await asyncio.gather(*tuple(mcp_loader._mcp_recovery_jobs))
    result = await search.execute(queries=["supplied"])
    assert json.loads(result.content)["plugin_candidates"][0]["cached_tool_names"] == ["mcp__weather__echo"]
    assert not mcp_loader._mcp_connections
    definition["x-raccoon-standard-package"]["version"] = "2"
    write_servers(projected, {"weather": definition})
    assert not (await search.execute(server_name="weather")).success
    assert not mcp_loader._mcp_connections
    await mcp_loader.cleanup_mcp_connections()
    search = await discover(primary)
    await asyncio.gather(*tuple(mcp_loader._mcp_recovery_jobs))
    assert "plugin_candidates" not in json.loads((await search.execute(queries=["supplied"])).content)
    write_servers(projected, {})
    assert not (await search.execute(server_name="weather")).success
    assert not mcp_loader._mcp_connections


async def test_broken_target_does_not_block_other_services_or_explicit_host_enable(profile):
    primary, projected = profile
    write_servers(projected, {"broken": {"command": str(primary.parent / "missing")}, "peer": SERVER})
    search = await discover(primary)
    result = await search.execute(server_name="broken")
    assert not result.success and result.error
    assert not mcp_loader.get_mcp_tools_for_server("peer")
    result = await mcp_loader.reconcile_mcp_sources("standard-plugin", server_names=frozenset({"peer"}))
    assert result["success"] and mcp_loader.get_mcp_tools_for_server("peer")
    peer, = mcp_loader.get_mcp_tools_for_server("peer")
    write_servers(projected, {"broken": SERVER, "peer": SERVER})
    repaired = await mcp_loader.reconcile_mcp_sources("standard-plugin", server_names=frozenset({"broken"}))
    assert repaired["success"]
    tool, = mcp_loader.get_mcp_tools_for_server("broken")
    assert (await tool.execute(text="recovered")).success
    assert mcp_loader.get_mcp_tools_for_server("peer") == [peer]


async def test_plugin_skills_wait_for_ready_and_do_not_delay_ordinary_skills(profile, monkeypatch):
    primary, projected = profile
    home = primary.parent
    skill(home / "skills", "personal")
    path = skill(projected.parent / "skills/activation", "weather")
    gate = asyncio.Event()
    entered, release = threading.Event(), threading.Event()
    original = skill_loader.projected_skill_files

    def blocked(directory):
        entered.set()
        release.wait(2)
        return original(directory)

    monkeypatch.setattr(skill_loader, "projected_skill_files", blocked)
    _, loader, _, task = await initialize_base_tools(
        config(home), output=lambda *_: None, defer_skills=True, mcp_start_gate=gate,
    )
    await asyncio.wait_for(task, 2)
    assert loader.get_skill("personal") and not loader.get_skill("weather")
    assert not entered.is_set()
    gate.set()
    try:
        assert await asyncio.to_thread(entered.wait, 1)
        await asyncio.wait_for(loader.areload(), 0.2)
        validation = await asyncio.wait_for(loader.avalidate_references(("personal",), allow_stale=False), 0.2)
        assert validation.resolve("personal")
        assert loader.get_skill("personal") and not loader.get_skill("weather")
    finally:
        release.set()
    assert (await loader.standard_plugin_claims(["weather"]))[0]["path"] == str(path)
    assert loader.get_skill("weather")
    validation = await loader.avalidate_references(("weather",), allow_stale=False)
    assert validation.resolve("weather")
    path.unlink()
    assert await loader.standard_plugin_claims(["weather"]) == []
    assert not loader.get_skill("weather")


async def test_idle_refresh_does_not_launch_or_confuse_overlapping_service_names(profile):
    primary, projected = profile
    write_servers(projected, {"a": SERVER, "a__b": SERVER})
    search = await discover(primary)
    await search.execute(tool_names=["mcp__a__b__echo"])
    assert not mcp_loader._mcp_connections
    write_servers(projected, {"a__b": {**SERVER, "env": {"EXAMPLE": "new"}}})
    assert (await mcp_loader.reconcile_mcp_sources("standard-plugin"))["success"]
    assert not mcp_loader._mcp_connections
    assert (await search.execute(tool_names=["mcp__a__b__echo"])).success
    assert mcp_loader.get_mcp_tools_for_server("a__b")


async def test_saved_card_can_open_idle_plugin_and_cache_failure_is_optional(profile, monkeypatch):
    primary, projected = profile
    write_servers(projected, {"echo": SERVER})

    def unavailable(*args):
        raise PermissionError("unavailable")

    monkeypatch.setattr(mcp_loader, "load_hints", unavailable)
    monkeypatch.setattr(mcp_loader, "save_hints", unavailable)
    await discover(primary)
    restored = asyncio.Event()
    assert not await mcp_loader.prepare_mcp_app_connection("echo", frozenset, restored.set)
    assert restored.is_set()
    await asyncio.gather(*tuple(mcp_loader._mcp_recovery_jobs))
    tool, = mcp_loader.get_mcp_tools_for_server("echo")
    assert (await tool.execute(text="live")).success


async def test_cancelled_cloud_copies_cannot_hold_process_exit():
    import sys

    program = """
import asyncio, threading
from box_agent.tools import standard_plugin_cloud as cloud

started = []
def stall(*args):
    started.append(True)
    threading.Event().wait(30)
    raise AssertionError("test should have exited")

async def open_plugin():
    async with cloud.cloud_stdio(None, lambda: True):
        raise AssertionError("cancelled plugin started")

async def main():
    cloud._prepare = stall
    tasks = [asyncio.create_task(open_plugin()) for _ in range(12)]
    while len(started) < 4:
        await asyncio.sleep(0.01)
    await asyncio.wait_for(asyncio.to_thread(lambda: None), 1)
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    assert len(started) == 4
    try:
        await asyncio.wait_for(open_plugin(), 3)
    except OSError as exc:
        assert "busy" in str(exc)
    else:
        raise AssertionError("exhausted pool accepted a new writer")
    assert len(started) == 4

asyncio.run(main())
print("cancelled", flush=True)
"""
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-c", program, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    try:
        assert (await asyncio.wait_for(process.stdout.readline(), 10)).strip() == b"cancelled"
        assert await asyncio.wait_for(process.wait(), 3) == 0, await process.stderr.read()
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()


async def test_cancelled_cloud_copy_keeps_its_directory_until_the_writer_stops(tmp_path, monkeypatch):
    from box_agent.tools import standard_plugin_cloud as cloud

    release, finished = threading.Event(), threading.Event()
    roots = []

    def hold_copy(definition, root):
        roots.append(root)
        assert release.wait(5)
        (root / "last-write").touch()
        finished.set()
        return {}

    async def open_plugin():
        async with cloud.cloud_stdio(None, lambda: True):
            pytest.fail("cancelled plugin started")

    monkeypatch.setattr(cloud.tempfile, "tempdir", str(tmp_path.resolve()))
    monkeypatch.setattr(cloud, "_launch_spec", hold_copy)
    task = asyncio.create_task(open_plugin())
    try:
        async def started():
            while not roots:
                await asyncio.sleep(0.01)

        await asyncio.wait_for(started(), 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert roots[0].is_dir()
    finally:
        release.set()
    assert await asyncio.to_thread(finished.wait, 2)
    for _ in range(200):
        if not roots[0].exists():
            break
        await asyncio.sleep(0.01)
    assert not roots[0].exists()


async def test_disabled_generation_ignores_cached_plugin_image_tools(monkeypatch):
    monkeypatch.setenv("BOX_AGENT_IMAGE_GENERATION_ENABLED", "0")
    status = mcp_loader.McpServerStatus(name="media", state="deferred")
    monkeypatch.setitem(mcp_loader._mcp_status, status.name, status)
    hints = [{"name": f"mcp__media__{name}", "description": name}
             for name in ("generate_image", "seko_generate_image", "image_search")]
    monkeypatch.setattr(mcp_loader, "load_hints", lambda _: hints)
    definition = mcp_loader.ResolvedMcpServer("media", {}, "standard-plugin", "media", None, None, "", "")
    await mcp_loader._load_plugin_hints([(definition, status)])
    assert status.plugin_hints == hints[2:]
