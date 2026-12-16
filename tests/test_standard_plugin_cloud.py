"""Paired Linux cloud resources, using isolated homes and trusted stdio fixtures only."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
from types import SimpleNamespace
from uuid import uuid4

import pytest
import yaml

from box_agent.config import Config
from box_agent.plugins.standard_formats import MCP_SCHEMA, PLUGIN_SCHEMA
from box_agent.plugins.standard_package import inspect_standard_plugin
from box_agent.tools import mcp_loader
from box_agent.tools.mcp_sources import configured_mcp_sources, resolve_mcp_sources
from tests.acp_host.probe import AcpHostProbe
from tests.test_acp_history_edit import CaptureLLM, adapter
from tests.test_standard_plugin_mcp_reconcile import ECHO, SERVER, pause_first_projection_read, write_servers


pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux cloud resource layout")

ACTIVATION = "x-raccoon-standard-plugin"
PACKAGE = "x-raccoon-standard-package"
CLOUD = "x-raccoon-standard-cloud"
PROBE = {"standardPluginLifecycle": 1}
INSTALL = "ccb5d411-bb61-4e56-a067-2e3384b93e40"
ACTIVE = "a001c9f7-6504-4686-899f-db516dff2896"


def projection():
    return {
        "type": "stdio", "command": "/dev/null", ACTIVATION: f"raccoon-plugin-{ACTIVE}",
        PACKAGE: {"id": "cloud-echo", "version": "1.0.0", "slots": []},
        CLOUD: {"version": 1, "installationId": INSTALL, "digest": "a" * 64},
    }


@pytest.fixture
async def cloud(tmp_path, monkeypatch):
    home = tmp_path / "box-agent-home"
    primary = home / "config/mcp.json"
    user = home / "config/user-mcp.json"
    primary.parent.mkdir(parents=True)
    write_servers(primary, {})
    write_servers(user, {})
    monkeypatch.setenv("BOX_AGENT_HOME", str(home))
    monkeypatch.setenv("BOX_AGENT_STANDARD_PLUGINS_ENABLED", "1")
    monkeypatch.setenv("BOX_AGENT_SYSTEM_MCP_CONFIG_PATH", str(primary))
    monkeypatch.setenv("BOX_AGENT_USER_MCP_CONFIG_PATH", str(user))
    for suffix in ("STANDARD_PLUGIN_ROOT", "CONNECTOR_MCP_CONFIG_PATH", "RESERVED_MCP_SERVER_NAMES"):
        monkeypatch.delenv("BOX_AGENT_" + suffix, raising=False)
    try:
        yield home, primary, user
    finally:
        await mcp_loader.cleanup_mcp_connections()


@pytest.mark.parametrize("enabled", [None, "0", "invalid", "1"])
async def test_ordinary_status_never_probes_plugin_storage(cloud, monkeypatch, enabled):
    home, primary, user = cloud
    if enabled is None:
        monkeypatch.delenv("BOX_AGENT_STANDARD_PLUGINS_ENABLED")
    else:
        monkeypatch.setenv("BOX_AGENT_STANDARD_PLUGINS_ENABLED", enabled)
    write_servers(user, {"ordinary": {"command": "unused", "disabled": True}})
    await mcp_loader.load_mcp_tools_async(str(primary))
    host = adapter(home, CaptureLLM())
    try:
        queries = [{}, {"standardPluginLifecycle": True}, {"standardPluginLifecycle": 2}]
        if enabled != "1":
            queries.append(PROBE)
        for params in queries:
            status = await host.ext_method("mcp/status", params)
            assert "standardPluginCloud" not in status
            assert status["configPaths"] == {"system": str(primary), "user": str(user)}
            assert not status["loading"]
            assert [(s["name"], s["state"]) for s in status["servers"]] == [("ordinary", "disabled")]
        assert host._mcp_cloud_probe is None
        assert not (home / "standard-plugin-data").exists()
    finally:
        await host.aclose()


async def test_disabled_runtime_does_not_launch_cloud_projections_as_user_servers(cloud, monkeypatch):
    _, primary, user = cloud
    monkeypatch.delenv("BOX_AGENT_STANDARD_PLUGINS_ENABLED")
    write_servers(user, {"echo": projection(), "legacy": {"command": "python", ACTIVATION: f"raccoon-plugin-{ACTIVE}"},
                         "ordinary": {"command": "python"}})
    resolved = resolve_mcp_sources(configured_mcp_sources(str(primary)))
    assert set(resolved.servers) == {"ordinary"}


async def test_status_grants_only_usable_paired_cloud_paths(cloud, monkeypatch):
    home, primary, user = cloud
    await mcp_loader.load_mcp_tools_async(str(primary))
    host = adapter(home, CaptureLLM())
    try:
        status = await host.ext_method("mcp/status", PROBE)
        assert status["standardPluginCloud"] == {"version": 1, "data": True, "packagedCommand": True}
        assert "standardPluginCloud" not in await host.ext_method("mcp/status", {})
        with monkeypatch.context() as patch:
            patch.setattr(os, "statvfs", lambda _: SimpleNamespace(f_flag=os.ST_NOEXEC))
            status = await host.ext_method("mcp/status", PROBE)
            assert status["standardPluginCloud"] == {"version": 1, "data": True, "packagedCommand": False}
        with monkeypatch.context() as patch:
            patch.setattr(tempfile, "tempdir", str(home / "nonexistent"))
            assert "standardPluginCloud" not in await host.ext_method("mcp/status", PROBE)
        with monkeypatch.context() as patch:
            patch.setenv("BOX_AGENT_SYSTEM_MCP_CONFIG_PATH", str(user))
            assert "standardPluginCloud" not in await host.ext_method("mcp/status", PROBE)
        (home / "standard-plugin-data").rename(home / "redirected")
        (home / "standard-plugin-data").symlink_to(home / "redirected", target_is_directory=True)
        assert "standardPluginCloud" not in await host.ext_method("mcp/status", PROBE)
    finally:
        await host.aclose()


async def test_cloud_marker_is_never_an_ordinary_command_or_a_disable(cloud):
    _, primary, user = cloud
    sources = configured_mcp_sources(str(primary))
    wire = projection()
    cases = [
        {CLOUD: None}, {ACTIVATION: None}, {ACTIVATION: f"raccoon-plugin-{ACTIVE.upper()}"},
        {"type": "http"}, {"args": []}, {"cwd": "/tmp"}, {"env": {}}, {"command": "python"},
        {"disabled": True}, {"credentialRef": "other"}, {"extra": {}},
        {PACKAGE: {**wire[PACKAGE], "url": "https://example.invalid"}},
        *({CLOUD: {**wire[CLOUD], **change}} for change in (
            {"version": True}, {"version": 1.0}, {"version": 2}, {"digest": "A" * 64},
            {"digest": "a" * 63}, {"installationId": INSTALL.upper()}, {"installationId": "../escape"},
            {"installationId": INSTALL.replace("-4e56", "-1e56")}, {"unused": True},
        )),
    ]
    for change in cases:
        write_servers(user, {"echo": {**wire, **change}, "ordinary": {"command": "python"}})
        result = resolve_mcp_sources(sources)
        assert set(result.servers) == {"ordinary"} and not result.explicit_disables, change
        assert result.invalid_cloud_projections == {"echo"}, change
    write_servers(primary, {"foreign": {**wire, "command": "python"}})
    write_servers(user, {"Playwright": wire, "reserved": wire})
    protected = resolve_mcp_sources(sources, reserved_names={"Reserved"})
    assert not protected.servers and not protected.invalid_cloud_projections
    assert not resolve_mcp_sources(sources, source_server_overrides={"user": {"echo": wire}}).servers


async def test_partial_cloud_declarations_are_isolated_to_the_paired_user_source(cloud):
    _, primary, user = cloud
    sources = configured_mcp_sources(str(primary))
    wire = projection()
    del wire[CLOUD]
    legacy = {"command": "python", ACTIVATION: wire[ACTIVATION]}
    broken = {
        "activation-only": {"command": "/dev/null", ACTIVATION: wire[ACTIVATION]},
        "package-only": {"command": "/dev/null", PACKAGE: wire[PACKAGE]},
        "disabled": {**wire, "disabled": True},
        "no-command": {ACTIVATION: wire[ACTIVATION], PACKAGE: wire[PACKAGE]},
        "unbound": {**legacy, "args": ["${PLUGIN_DATA}/cache"]},
    }
    write_servers(primary, {"foreign": wire, "owned": {"command": "python"}})
    write_servers(user, {**broken, "Owned": wire, "reserved": wire, "legacy": legacy})
    result = resolve_mcp_sources(sources, reserved_names={"Reserved"})
    assert result.invalid_cloud_projections == set(broken)
    assert not result.explicit_disables
    assert set(result.servers) == {"owned", "legacy"}
    assert result.servers["legacy"].binds_standard_apps

    override = resolve_mcp_sources(sources, source_server_overrides={"user": {"echo": wire}})
    assert set(override.servers) == {"owned"} and not override.invalid_cloud_projections
    unpaired = resolve_mcp_sources(tuple(source for source in sources if source.owner == "user"))
    assert set(unpaired.servers) == {"legacy"} and not unpaired.invalid_cloud_projections


async def test_cloud_validation_requires_enabled_paired_paths(cloud, monkeypatch):
    _, primary, user = cloud
    package = projection()[PACKAGE]
    ordinary = {"type": "stdio", "command": "python", PACKAGE: package}
    remote = {"type": "http", "url": "https://example.invalid", PACKAGE: package}
    partial = {"type": "stdio", PACKAGE: package}
    write_servers(user, {"ordinary": ordinary, "remote": remote, "partial": partial})
    result = resolve_mcp_sources(configured_mcp_sources(str(primary)))
    assert result.invalid_cloud_projections == {"partial"}
    assert set(result.servers) == {"ordinary", "remote"}
    assert all(server.standard_package is None for server in result.servers.values())

    for key, value in (("BOX_AGENT_STANDARD_PLUGINS_ENABLED", "0"), ("BOX_AGENT_HOME", str(primary.parent))):
        with monkeypatch.context() as patch:
            patch.setenv(key, value)
            sources = configured_mcp_sources(str(primary))
            user.write_text(json.dumps({"other": True}))
            assert not resolve_mcp_sources(sources).servers
            write_servers(user, {"ordinary": ordinary, "partial": partial})
            result = resolve_mcp_sources(sources)
            assert not result.invalid_cloud_projections
            assert set(result.servers) == {"ordinary", "partial"}


async def test_invalid_cloud_declaration_is_skipped_at_startup(cloud):
    _, primary, user = cloud
    wire = projection()
    wire[CLOUD]["digest"] = "bad"
    write_servers(user, {"echo": wire, "ordinary": SERVER})
    await asyncio.wait_for(mcp_loader.load_mcp_tools_async(str(primary)), 10)
    assert not mcp_loader.get_mcp_tools_for_server("echo")
    assert mcp_loader.get_mcp_tools_for_server("ordinary")


async def test_each_cloud_principal_field_changes_the_standard_binding(cloud):
    _, primary, user = cloud
    sources = configured_mcp_sources(str(primary))
    wire = projection()
    bindings = set()
    for change in ({}, {ACTIVATION: f"raccoon-plugin-{uuid4()}"},
                   {CLOUD: {**wire[CLOUD], "installationId": str(uuid4())}},
                   {CLOUD: {**wire[CLOUD], "digest": "b" * 64}}):
        write_servers(user, {"echo": {**wire, **change}})
        definition = resolve_mcp_sources(sources).servers["echo"]
        assert definition.binds_standard_apps
        bindings.add(definition.fingerprint)
    assert len(bindings) == 4


# The trusted echo fixture reports its own launch environment over the actual MCP pipe.
LAUNCHER = '''
import json, os, runpy, sys
from pathlib import Path
root, data = Path(os.environ["PLUGIN_ROOT"]), Path(os.environ["PLUGIN_DATA"])
reply = runpy.run_path(str(root / "echo.py"))["reply"]
state = data / "count"
count = int(state.read_text()) + 1 if state.exists() else 1
state.write_text(str(count))
for line in sys.stdin.buffer:
    request = json.loads(line)
    if request.get("method") == "tools/call":
        request["params"]["arguments"]["text"] = json.dumps({
            "root": str(root), "data": str(data), "cwd": os.getcwd(), "count": count,
            "args": sys.argv[1:], "pair": os.environ["PAIR"], "program": sys.argv[0],
        })
    response = reply(request)
    if response is not None:
        print(json.dumps(response), flush=True)
'''


def digest(root):
    records = []
    for path in root.rglob("*"):
        if path.is_file():
            records.append((path.relative_to(root).as_posix().encode(), hashlib.sha256(path.read_bytes()).hexdigest()))
    result = hashlib.sha256()
    for relative, revision in sorted(records):
        result.update(relative)
        result.update(f"\0{revision}\n".encode())
    return result.hexdigest()


def publish(cloud, *, installation=INSTALL, activation=ACTIVE):
    home, _, user = cloud
    wire = projection()
    wire[ACTIVATION] = f"raccoon-plugin-{activation}"
    root = home / "skills/cloud" / wire[ACTIVATION]
    (root / "bin").mkdir(parents=True)
    (root / "plugin.json").write_text(json.dumps({
        "$schema": PLUGIN_SCHEMA, "name": "cloud-echo", "version": "1.0.0",
    }))
    (root / "mcp.json").write_text(json.dumps({"$schema": MCP_SCHEMA, "mcpServers": {"echo": {
        "type": "stdio", "command": "./bin/server", "cwd": "./bin",
        "args": ["--data=${PLUGIN_DATA}/cache", "${PLUGIN_ROOT}/echo.py"],
        "env": {"PAIR": "${PLUGIN_ROOT}|${PLUGIN_DATA}"},
    }}}))
    (root / "bin/server").write_text(f"#!{sys.executable} -I\n" + LAUNCHER)
    (root / "echo.py").write_bytes(ECHO.read_bytes())
    (root / "资源").write_bytes(b"approved\0bytes")
    wire[CLOUD].update(installationId=installation, digest=digest(root))
    write_servers(user, {"echo": wire})
    return root, wire


async def report():
    tool, = mcp_loader.get_mcp_tools_for_server("echo")
    result = await asyncio.wait_for(tool.execute(text="probe"), 5)
    assert result.success, result
    return json.loads(result.content)


@pytest.mark.parametrize("damage", ["package_only", "missing_map"])
async def test_damaged_cloud_snapshot_preserves_live_servers(cloud, damage):
    _, primary, user = cloud
    _, wire = publish(cloud)
    write_servers(user, {"echo": wire, "ordinary": SERVER})
    await asyncio.wait_for(mcp_loader.load_mcp_tools_async(str(primary)), 10)
    first = await report()
    ordinary, = mcp_loader.get_mcp_tools_for_server("ordinary")
    if damage == "package_only":
        write_servers(user, {"echo": {"type": "stdio", PACKAGE: wire[PACKAGE]}, "ordinary": SERVER})
    else:
        user.write_text(json.dumps({"mcpServer": {}}))
    for source in ("user", None):
        result = await asyncio.wait_for(mcp_loader.reconcile_mcp_sources(source), 5)
        assert not result["success"] and result["error"], result
        assert await report() == first
        assert mcp_loader.get_mcp_tools_for_server("ordinary") == [ordinary]
    result = await asyncio.wait_for(mcp_loader.reconnect_mcp_server("echo"), 5)
    assert not result["success"] and await report() == first


@pytest.mark.parametrize("damage", ["bad_digest", "missing_cloud"])
async def test_invalid_cloud_declaration_is_not_a_withdrawal(cloud, damage):
    _, primary, user = cloud
    _, wire = publish(cloud)
    write_servers(user, {"echo": wire, "ordinary": SERVER})
    await asyncio.wait_for(mcp_loader.load_mcp_tools_async(str(primary)), 10)
    tool, = mcp_loader.get_mcp_tools_for_server("echo")
    assert mcp_loader.get_mcp_tools_for_server("ordinary")
    first = await report()

    if damage == "missing_cloud":
        del wire[CLOUD]
    else:
        wire[CLOUD]["digest"] = "bad"
    write_servers(user, {"echo": wire})
    for source in ("user", None):
        result = await asyncio.wait_for(mcp_loader.reconcile_mcp_sources(source), 5)
        assert not result["success"] and result["error"], result
        assert not any(row["name"] == "echo" for row in result["results"])
        assert not mcp_loader.get_mcp_tools_for_server("ordinary")  # Explicit withdrawal still applies.
        assert mcp_loader.get_mcp_tools_for_server("echo") == [tool]
        assert await report() == first
    result = await asyncio.wait_for(mcp_loader.reconnect_mcp_server("echo"), 5)
    assert not result["success"] and await report() == first

    write_servers(user, {})
    result = await asyncio.wait_for(mcp_loader.reconcile_mcp_sources("user"), 5)
    assert result["success"] and result["results"][0]["action"] == "removed", result
    assert not mcp_loader.get_mcp_tools_for_server("echo")
    assert not Path(first["root"]).exists()


async def test_cloud_plugin_stays_idle_until_requested(cloud):
    _, primary, _ = cloud
    publish(cloud)
    await mcp_loader.load_mcp_tools_async(str(primary), defer_standard_plugins=True)
    assert (await mcp_loader.reconcile_mcp_sources("user"))["success"]
    row, = mcp_loader.get_mcp_status()
    assert row["state"] == "deferred"
    assert not mcp_loader.get_mcp_tools_for_server("echo")
    assert await mcp_loader.activate_deferred_plugin("echo")
    assert (await report())["count"] == 1


async def test_authorized_snapshot_launch_status_withdrawal_and_reactivation(cloud):
    home, primary, user = cloud
    source, wire = publish(cloud)
    await asyncio.wait_for(mcp_loader.load_mcp_tools_async(str(primary)), 10)
    row, = mcp_loader.get_mcp_status()
    assert row["state"] == "connected", row
    assert row["owner"] == "user" and row["sourcePath"] == str(user)
    assert row["standardCloud"] == {**wire[CLOUD], "activation": ACTIVE}
    assert row["standardPackage"] == wire[PACKAGE]
    first = await report()
    root, data = Path(first["root"]), Path(first["data"])
    assert root != source and not os.access(source / "bin/server", os.X_OK)
    assert root.stat().st_mode & 0o777 == data.stat().st_mode & 0o777 == 0o700
    assert (root / "bin/server").stat().st_mode & 0o777 == 0o700
    assert not os.access(root / "echo.py", os.X_OK)
    assert data.is_relative_to(home) and not data.is_relative_to(home / "skills")
    assert first == {
        "root": str(root), "data": str(data), "cwd": str(root / "bin"), "count": 1,
        "args": [f"--data={data}/cache", str(root / "echo.py")],
        "pair": f"{root}|{data}", "program": str(root / "bin/server"),
    }
    write_servers(user, {})
    assert (await mcp_loader.reconcile_mcp_sources("user"))["success"]
    assert not root.exists() and data.exists() and not mcp_loader.get_mcp_tools_for_server("echo")
    assert "standardCloud" not in mcp_loader.get_mcp_status()[0]
    publish(cloud, activation=str(uuid4()))
    assert (await mcp_loader.reconcile_mcp_sources("user"))["success"]
    second = await report()
    assert second["count"] == 2 and second["data"] == str(data) and second["root"] != str(root)
    publish(cloud, installation=str(uuid4()), activation=str(uuid4()))
    assert (await mcp_loader.reconcile_mcp_sources("user"))["success"]
    other = await report()
    assert other["count"] == 1 and other["data"] != str(data)


@pytest.mark.parametrize("failure", [
    "withdrawn", "asset", "command", "link", "hardlink", "data", "data-child", "ancestor",
    "noexec", "foreign", "slots", "server", "extra-skill", "required", "path-override", "oversized",
])
async def test_bad_cloud_launch_never_runs_or_claims_package(cloud, monkeypatch, failure):
    home, primary, user = cloud
    source, wire = publish(cloud)
    asset = source / "资源"
    temporary = home.parent / "temp"
    temporary.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(temporary))
    name = "echo"
    if failure == "withdrawn":
        statvfs = os.statvfs

        def withdraw_during_copy(path):
            write_servers(user, {})
            return statvfs(path)

        monkeypatch.setattr(os, "statvfs", withdraw_during_copy)
    elif failure == "asset":
        asset.write_bytes(b"changed")
    elif failure == "command":
        with (source / "bin/server").open("ab") as script:
            script.write(b"# changed")
    elif failure in {"hardlink", "link"}:
        other = home / "asset"
        asset.rename(other)
        if failure == "link":
            asset.symlink_to(other)
        else:
            asset.hardlink_to(other)
    elif failure in {"data", "data-child"}:
        path = home / "standard-plugin-data"
        if failure == "data-child":
            for path in (path, path / "cloud-echo", path / "cloud-echo" / INSTALL):
                path.mkdir(mode=0o700)
            path = path / "cache"
        path.symlink_to(home, target_is_directory=True)
    elif failure == "ancestor":
        (home / "skills").rename(home / "redirected")
        (home / "skills").symlink_to(home / "redirected", target_is_directory=True)
    elif failure == "noexec":
        monkeypatch.setattr(os, "statvfs", lambda _: SimpleNamespace(f_flag=os.ST_NOEXEC))
    elif failure == "foreign":
        wire[PACKAGE]["id"] = "different"
    elif failure == "slots":
        wire[PACKAGE]["slots"] = [{"type": "aux_pane", "title": "Fake", "tool": "echo"}]
    elif failure == "server":
        name = "other"
    elif failure == "oversized":
        with asset.open("wb") as large:
            large.truncate((16 << 20) + 1)
        wire[CLOUD]["digest"] = digest(source)
    else:
        if failure == "extra-skill":
            (source / "SKILL.md").write_text(f"\n<!-- raccoon-standard-plugin:{ACTIVE} -->\n")
        elif failure == "required":
            manifest = source / "plugin.json"
            manifest.write_text(json.dumps({**json.loads(manifest.read_text()), "requiredCapabilities": ["unknown"]}))
        else:
            path = source / "mcp.json"
            config = json.loads(path.read_text())
            config["mcpServers"]["echo"]["env"]["PATH"] = "custom"
            path.write_text(json.dumps(config))
        wire[CLOUD]["digest"] = digest(source)
    write_servers(user, {name: wire})
    await asyncio.wait_for(mcp_loader.load_mcp_tools_async(str(primary)), 10)
    row, = mcp_loader.get_mcp_status()
    assert row["state"] == "failed" and not mcp_loader.get_mcp_tools_for_server(name), row
    assert "standardPackage" not in row and "standardCloud" not in row
    assert not list(home.rglob("count")) and not list(temporary.iterdir())


@pytest.mark.parametrize("separator", [",", ";"])
async def test_validate_complete_data_path_and_reject_ambiguous_embedded_tail(cloud, separator):
    home, primary, user = cloud
    source, wire = publish(cloud)
    data = home / "standard-plugin-data/cloud-echo" / INSTALL
    for parent in (data.parent.parent, data.parent, data):
        parent.mkdir(mode=0o700)
    component = f"cache{separator}v2"
    link = data / component
    link.symlink_to(home, target_is_directory=True)
    path = source / "mcp.json"
    config = json.loads(path.read_text())

    def update(value):
        config["mcpServers"]["echo"]["args"] = [value]
        path.write_text(json.dumps(config))
        wire[CLOUD]["digest"] = digest(source)
        write_servers(user, {"echo": wire})

    value = "${PLUGIN_DATA}/" + component + "/state"
    update(value)
    await mcp_loader.load_mcp_tools_async(str(primary))
    assert mcp_loader.get_mcp_status()[0]["state"] == "failed"
    link.unlink()
    update("--cache=" + value)
    assert not (await mcp_loader.reconnect_mcp_server("echo"))["success"]
    assert not (data / "count").exists()
    update(value)
    assert (await mcp_loader.reconnect_mcp_server("echo"))["success"]
    assert (await report())["args"] == [str(link / "state")]


async def test_data_only_unversioned_skill_and_reconnect(cloud, monkeypatch):
    home, primary, user = cloud
    source, wire = publish(cloud)
    (source / "plugin.json").write_text(json.dumps({"$schema": PLUGIN_SCHEMA, "name": "cloud-echo"}))
    config = json.loads((source / "mcp.json").read_text())
    server = config["mcpServers"]["echo"]
    server.update(command="python3", args=["-I", "${PLUGIN_ROOT}/bin/server"], cwd="${PLUGIN_DATA}/a/b")
    (source / "mcp.json").write_text(json.dumps(config))
    skill = source / "skills/demo/SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_bytes(b"---\r\nname: demo\r\ndescription: Demo\r\n---\r\nBody\r\n")
    wire[PACKAGE]["version"] = inspect_standard_plugin(source)["version"]
    with skill.open("ab") as stream:
        stream.write(f"\n<!-- raccoon-standard-plugin:{ACTIVE} -->\n".encode())
    wire[CLOUD]["digest"] = digest(source)
    write_servers(user, {"echo": wire})
    monkeypatch.setattr(os, "statvfs", lambda _: SimpleNamespace(f_flag=os.ST_NOEXEC))
    # Even with a relative host PATH entry, a persisted file must not shadow the interpreter.
    directory = home
    for part in ("standard-plugin-data", "cloud-echo", INSTALL, "a", "b"):
        directory = directory / part
        directory.mkdir(mode=0o700)
    shadow = directory / "python3"
    shadow.write_text("#!/bin/sh\nexit 42\n")
    shadow.chmod(0o700)
    monkeypatch.setenv("PATH", "." + os.pathsep + os.environ["PATH"])
    await asyncio.wait_for(mcp_loader.load_mcp_tools_async(str(primary)), 10)
    first = await report()
    assert first["cwd"] == first["data"] + "/a/b"
    assert mcp_loader.get_mcp_status()[0]["standardPackage"] == wire[PACKAGE]
    (source / "资源").write_bytes(b"tampered")
    assert not (await asyncio.wait_for(mcp_loader.reconnect_mcp_server("echo"), 10))["success"]
    assert not mcp_loader.get_mcp_tools_for_server("echo") and not Path(first["root"]).exists()
    row, = mcp_loader.get_mcp_status()
    assert "standardCloud" not in row and "standardPackage" not in row
    assert row["standardCloudFailure"] == {**wire[CLOUD], "activation": ACTIVE}
    assert (Path(first["data"]) / "count").read_text() == "1"


@pytest.mark.parametrize("operation", ["startup", "reconnect", "reconcile"])
async def test_disconnect_supersedes_pending_user_source_read(cloud, monkeypatch, operation):
    home, primary, user = cloud
    if operation == "startup":
        write_servers(primary, {"peer": SERVER})
        request = mcp_loader.load_mcp_tools_async(str(primary))
    else:
        await mcp_loader.load_mcp_tools_async(str(primary))
        request = (mcp_loader.reconnect_mcp_server("echo") if operation == "reconnect"
                   else mcp_loader.reconcile_mcp_sources("user"))
    publish(cloud)
    started, release = pause_first_projection_read(user, monkeypatch)
    pending = asyncio.create_task(request)
    try:
        await asyncio.wait_for(started.wait(), 2)
        assert (await mcp_loader.disconnect_mcp_server("echo"))["success"]
    finally:
        release.set()
        result = await asyncio.wait_for(pending, 5)
    if operation == "startup":
        assert mcp_loader.get_mcp_tools_for_server("peer")
    else:
        assert not result["success"] and (result.get("busy") or result.get("superseded")), result
    assert not list(home.rglob("count")) and not mcp_loader.get_mcp_tools_for_server("echo")


async def test_stale_user_removal_cannot_retire_new_system_owner(cloud, monkeypatch):
    _, primary, user = cloud
    publish(cloud)
    await mcp_loader.load_mcp_tools_async(str(primary))
    write_servers(user, {})
    started, release = pause_first_projection_read(user, monkeypatch)
    pending = asyncio.create_task(mcp_loader.reconcile_mcp_sources("user"))
    try:
        await asyncio.wait_for(started.wait(), 2)
        write_servers(primary, {"echo": SERVER})
        assert (await asyncio.wait_for(mcp_loader.reconnect_mcp_server("echo"), 3))["success"]
    finally:
        release.set()
        result = await asyncio.wait_for(pending, 5)
    assert result.get("busy"), result
    row, = mcp_loader.get_mcp_status()
    assert row["owner"] == "system" and row["state"] == "connected"


@pytest.mark.parametrize("cold", [True, False])
async def test_disconnect_during_snapshot_prevents_spawn(cloud, monkeypatch, cold):
    home, primary, user = cloud
    if not cold:
        await mcp_loader.load_mcp_tools_async(str(primary))
    publish(cloud)
    loop = asyncio.get_running_loop()
    started, release = asyncio.Event(), threading.Event()
    original, read = os.statvfs, Path.read_text
    workers = []

    def pause(path):
        workers.append(threading.get_ident())
        loop.call_soon_threadsafe(started.set)
        assert release.wait(5)
        return original(path)

    def observe(path, *args, **kwargs):
        if path == user and started.is_set():
            workers.append(threading.get_ident())
        return read(path, *args, **kwargs)

    monkeypatch.setattr(os, "statvfs", pause)
    monkeypatch.setattr(Path, "read_text", observe)
    pending = asyncio.create_task(mcp_loader.load_mcp_tools_async(str(primary)) if cold
                                  else mcp_loader.reconnect_mcp_server("echo"))
    try:
        await asyncio.wait_for(started.wait(), 2)
        assert (await mcp_loader.disconnect_mcp_server("echo"))["success"]
    finally:
        release.set()
        await asyncio.wait_for(pending, 5)
    assert not list(home.rglob("count"))
    assert mcp_loader.get_mcp_status()[0]["state"] == "disabled"
    assert len(workers) == 2 and workers[0] == workers[1] != threading.get_ident()


async def test_stalled_preparations_leave_prompt_executor_free_and_cleanup_after_cancel(cloud, monkeypatch):
    home, primary, user = cloud
    source, wire = publish(cloud)
    temp = home.parent / "snapshots"
    temp.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(temp))
    config = json.loads((source / "mcp.json").read_text())
    server = config["mcpServers"]["echo"]
    config["mcpServers"] = {f"echo{i}": server for i in range(12)}
    (source / "mcp.json").write_text(json.dumps(config))
    wire[CLOUD]["digest"] = digest(source)
    write_servers(user, dict.fromkeys(config["mcpServers"], wire))
    loop = asyncio.get_running_loop()
    loop.set_default_executor(ThreadPoolExecutor(max_workers=1))
    started, release = asyncio.Event(), threading.Event()
    original = os.statvfs
    copies = []

    def stall(path):
        copies.append(path)
        loop.call_soon_threadsafe(started.set)
        assert release.wait(5)
        return original(path)

    monkeypatch.setattr(os, "statvfs", stall)
    pending = asyncio.create_task(mcp_loader.load_mcp_tools_async(str(primary)))
    try:
        await asyncio.wait_for(started.wait(), 2)
        await asyncio.wait_for(asyncio.to_thread(lambda: None), 1)
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(pending, 2)
    finally:
        release.set()
        await asyncio.gather(pending, return_exceptions=True)
    for _ in range(100):
        if not list(temp.iterdir()):
            break
        await asyncio.sleep(0.02)
    assert 1 <= len(copies) <= 4 and not list(temp.iterdir())
    assert not list(home.rglob("count"))


async def test_stalled_volume_does_not_multiply_status_probes(cloud, monkeypatch):
    home, primary, _ = cloud
    await mcp_loader.load_mcp_tools_async(str(primary))
    host = adapter(home, CaptureLLM())
    release = threading.Event()
    calls = []
    statvfs = os.statvfs

    def slow_probe(path):
        calls.append(path)
        release.wait(5)
        return statvfs(path)

    monkeypatch.setattr(os, "statvfs", slow_probe)
    try:
        responses = await asyncio.wait_for(asyncio.gather(*(host.ext_method("mcp/status", PROBE) for _ in range(5))), 3)
        assert all("standardPluginCloud" not in row and row["servers"] == [] for row in responses)
        assert len(calls) == 1
    finally:
        release.set()
        await host.aclose()


async def test_real_acp_restart_reuses_data_and_rejected_reconnect_leaves_peer_live(cloud, monkeypatch):
    home, primary, user = cloud
    source, wire = publish(cloud)
    example = Config.get_package_dir() / "config/isolated-profile-example.yaml"
    config = yaml.safe_load(example.read_text(encoding="utf-8"))
    config["tools"]["enable_mcp"] = True
    (home / "config/config.yaml").write_text(yaml.safe_dump(config))
    command = ("from tests.desktop_runtime_fixture import FixtureLLM; import box_agent.acp as acp; "
               "acp.LLMClient = FixtureLLM; from box_agent.acp.server import main; main()")
    count = home / "standard-plugin-data/cloud-echo" / INSTALL / "count"
    for previous, expected in ((None, "1"), ("1", "2")):
        probe = AcpHostProbe(command=[sys.executable, "-c", command], cwd=home, timeout_s=15, env={
            "BOX_AGENT_HOME": str(home), "BOX_AGENT_DESKTOP_TEST_ROOT": str(home),
            "BOX_AGENT_STANDARD_PLUGINS_ENABLED": "1",
            "BOX_AGENT_MCP_CONFIG_PATH": str(primary), "BOX_AGENT_SYSTEM_MCP_CONFIG_PATH": str(primary),
            "BOX_AGENT_USER_MCP_CONFIG_PATH": str(user), "PYTHONIOENCODING": "utf-8",
        })
        with monkeypatch.context() as clean:
            clean.setattr(os, "environ", {k: v for k, v in os.environ.items() if k in {"PATH", "HOME", "LANG"}})
            await probe.start()
        try:
            await probe.initialize()
            first = await probe.session_new(cwd=str(home))
            assert (await probe.session_prompt(first, "fixture:normal"))["stopReason"] == "end_turn"
            # Chat must neither launch the cloud process nor issue a live activation receipt.
            async def registered():
                while True:
                    status = await probe.ext_request("mcp/status", PROBE)
                    for row in status["servers"]:
                        if row["name"] == "echo":
                            assert status["standardPluginCloud"]["packagedCommand"]
                            return row
                    await asyncio.sleep(0.02)

            row = await asyncio.wait_for(registered(), 5)
            assert row["state"] == "deferred" and "standardCloud" not in row and "standardPackage" not in row
            assert (count.read_text() if count.exists() else None) == previous
            result = await probe.ext_request("mcp/reconnect", {"name": "echo"})
            assert result["success"], result
            status = await probe.ext_request("mcp/status", PROBE)
            row = next(s for s in status["servers"] if s["name"] == "echo")
            assert row["state"] == "connected" and row["standardPackage"] == wire[PACKAGE], row
            assert row["standardCloud"] == {**wire[CLOUD], "activation": ACTIVE}, row
            assert count.read_text() == expected
            if expected == "2":
                (source / "资源").write_bytes(b"changed")
                failure = await probe.ext_request("mcp/reconnect", {"name": "echo"})
                assert not failure["success"], failure
                peer = await probe.session_new(cwd=str(home))
                assert peer != first
                reply = await asyncio.wait_for(probe.session_prompt(peer, "fixture:normal"), 5)
                assert reply["stopReason"] == "end_turn" and reply["_meta"]["ok"], reply
                assert "digest mismatch" in probe.stderr_text
        finally:
            await asyncio.wait_for(probe.stop(), 8)
