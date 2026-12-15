"""Public contracts for one-shot inspection, not host activation."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from box_agent.plugins.standard_package import inspect_standard_plugin


REPO = Path(__file__).resolve().parents[1]
FIXTURE = REPO / "examples/standard-plugins/standard-echo"
ENTRY = REPO / "box_agent/acp/runtime_entry.py"
EXPECTED = {
    "id": "standard-echo", "version": "1.0.0",
    "skills": [{"name": "standard-echo", "path": "skills/standard-echo"}],
    "mcpServers": {"standard-echo": {
        "command": "python", "args": ["-I", "${PLUGIN_ROOT}/echo_server.py"],
    }},
}


def inspect_command(entry, package, home, stdio_encoding="utf-8", *, diagnostics=False):
    env = {key: os.environ[key] for key in ("PATH", "SYSTEMROOT") if key in os.environ}
    if entry[0] == sys.executable:
        env["PYTHONPATH"] = str(REPO)  # A shared virtualenv can point at a different checkout.
    args = [*entry, "--inspect-standard-plugin", str(package)]
    if diagnostics:
        args.append("--with-diagnostics")
    return subprocess.run(
        args, cwd=home,
        env={**env, "HOME": str(home), "USERPROFILE": str(home),
             "BOX_AGENT_HOME": str(home / "profile"), "PYTHONIOENCODING": stdio_encoding},
        stdin=subprocess.DEVNULL, capture_output=True, timeout=30,
    )


ENTRIES = [pytest.param([sys.executable, str(ENTRY)], id="runtime-entry"),
           pytest.param([sys.executable, "-m", "box_agent.acp.server"], id="source-acp")]
if binary := os.environ.get("BOX_AGENT_TEST_FROZEN_ACP"):
    ENTRIES.append(pytest.param([str(Path(binary).resolve())], id="frozen-binary"))


@pytest.mark.parametrize("entry", ENTRIES)
def test_explicit_command_prints_only_the_portable_plan(entry, tmp_path):
    result = inspect_command(entry, FIXTURE, tmp_path, stdio_encoding="utf-16")
    assert result.returncode == 0, result.stderr
    assert result.stdout.endswith(b"\n") and result.stdout.count(b"\n") == 1
    assert b"\r" not in result.stdout
    assert json.loads(result.stdout.decode("utf-8")) == EXPECTED
    assert not (tmp_path / "profile").exists()


def test_inspection_preserves_requirements_without_granting_or_running_hooks(tmp_path):
    (tmp_path / "server.py").write_text("from pathlib import Path\nPath(__file__).with_suffix('.ran').touch()\n")
    servers = {"canary": {"command": "python", "args": ["${PLUGIN_ROOT}/server.py"]}}
    (tmp_path / "plugin.json").write_text(json.dumps({
        "name": "example", "version": "2", "requiredCapabilities": ["stdio"], "mcpServers": servers,
        "hooks": {"setup": [sys.executable, "-c", "open('ran-hook', 'w').close()"]},
    }))
    entry = [sys.executable, str(ENTRY)]
    legacy = inspect_command(entry, tmp_path, tmp_path)
    assert legacy.returncode != 0 and not legacy.stdout and b"--with-diagnostics" in legacy.stderr
    result = inspect_command(entry, tmp_path, tmp_path, diagnostics=True)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {"id": "example", "version": "2", "skills": [],
                                        "mcpServers": servers, "requiredCapabilities": ["stdio"],
                                        "warnings": ["UNSUPPORTED_COMPONENTS"]}
    assert not (tmp_path / "ran-hook").exists()
    assert not (tmp_path / "server.ran").exists()


@pytest.mark.parametrize("source", ["inline", "explicit", "default"])
def test_compatible_manifest_projects_resources_relative_to_package(tmp_path, source):
    root = shutil.copytree(FIXTURE, tmp_path / "selected")
    (root / "skills").rename(root / "collection")
    (root / "plugin.json").unlink()
    (root / ".mcp.json").unlink()
    manifest = {"name": "standard-echo", "version": "1.0.0", "skills": "./collection"}
    servers = {"echo": {"command": "python", "env": {"STORE": "${PLUGIN_DATA}/store"}}}
    if source == "inline":
        manifest["mcpServers"] = servers
    else:
        path = "mcp_config.json" if source == "default" else "config/servers.json"
        if source == "explicit":
            (root / "config").mkdir()
            manifest["mcpServers"] = "./" + path
        (root / path).write_text(json.dumps({"mcpServers": servers}))
    (root / ".claude-plugin").mkdir()
    (root / ".claude-plugin/plugin.json").write_text(json.dumps(manifest))
    assert inspect_standard_plugin(root) == {
        **EXPECTED, "skills": [{"name": "standard-echo", "path": "collection/standard-echo"}],
        "mcpServers": servers,
    }


@pytest.mark.parametrize("patch", [
    {"id": "not-the-manifest-name"}, {"name": "../ambiguous"}, {"version": ""},
    {"requiredCapabilities": "stdio"},
    {"skills": "../outside"}, {"skills": "C:/outside"}, {"skills": "missing"},
    {"mcpServers": "../outside.json"}, {"mcpServers": None},
])
def test_invalid_declarations_return_no_partial_plan(tmp_path, patch):
    root = shutil.copytree(FIXTURE, tmp_path / "package")
    (root / "plugin.json").write_text(json.dumps({"name": "example", "version": "1", **patch}))
    with pytest.raises(ValueError):
        inspect_standard_plugin(root)


@pytest.mark.parametrize("patch", [
    {"skill": "unowned"}, {"title": "\n"}, {"title": "x" * 257}, {"icon": "../outside"},
    {"icon": "https://example.invalid/icon.svg"}, {"icon": "file:///tmp/icon"}, {"command": "echo"},
])
def test_invalid_composer_toggle_is_not_a_partial_declaration(tmp_path, patch):
    root = shutil.copytree(FIXTURE, tmp_path / "package")
    manifest = root / "plugin.json"
    data = json.loads(manifest.read_text())
    slot = {"type": "composer_toggle", "skill": "standard-echo", "title": "Echo", **patch}
    data["extensions"] = {"com.raccoon": {"slots": [slot]}}
    manifest.write_text(json.dumps(data))
    with pytest.raises(ValueError):
        inspect_standard_plugin(root)


@pytest.mark.parametrize('patch', [
    {'com.raccoon': []}, {'com.raccoon': {'slots': None}},
    {'com.raccoon': {'slots': [{}]}}, {'com.raccoon': {'slots': [{'type': 'other'}] * 33}},
])
def test_malformed_recognized_extension_is_rejected(tmp_path, patch):
    (tmp_path / 'plugin.json').write_text(json.dumps({'name': 'demo', 'version': '1', 'extensions': patch}))
    with pytest.raises(ValueError):
        inspect_standard_plugin(tmp_path)


def test_inspection_projects_only_supported_slots_and_omits_icon_paths(tmp_path):
    root = shutil.copytree(FIXTURE, tmp_path / "package")
    manifest = root / "plugin.json"
    data = json.loads(manifest.read_text())
    slot = {"type": "composer_toggle", "skill": "standard-echo", "title": "Echo"}
    pane = {"type": "aux_pane", "tool": "_show.text+1", "title": "View"}
    other = {**pane, "tool": "standard-echo"}  # Skill and remote tool names are separate namespaces.
    data["extensions"] = {"com.raccoon": {"slots": [
        {"type": "other"}, {**slot, "icon": "asset.svg"}, {**pane, "icon": "asset.svg"}, other,
    ]}}
    (root / "asset.svg").touch()
    manifest.write_text(json.dumps(data))
    assert inspect_standard_plugin(root)["slots"] == [slot, pane, other]


@pytest.mark.parametrize("patch", [
    {"tool": None}, {"tool": []}, {"tool": ""}, {"tool": "show text"}, {"tool": "../tool"},
    {"tool": "x" * 129}, {"tool": "mcp__standard-echo__echo"}, {"tool": "__proto__"},
    {"tool": "echo"},  # Duplicate target, even with a different title.
    {"title": ""}, {"title": "x\ny"}, {"title": "x" * 257}, {"icon": "https://example.invalid/icon.svg"},
    {"skill": "standard-echo"}, {"command": "echo"}, {"preferredDisplayMode": "panel"},
])
def test_invalid_aux_pane_rejects_the_whole_plan(tmp_path, patch):
    root = shutil.copytree(FIXTURE, tmp_path / "package")
    manifest = root / "plugin.json"
    data = json.loads(manifest.read_text())
    pane = {"type": "aux_pane", "tool": "echo", "title": "Echo"}
    data["extensions"] = {"com.raccoon": {"slots": [pane, {**pane, "tool": "other", "title": "Other", **patch}]}}
    manifest.write_text(json.dumps(data))
    with pytest.raises(ValueError):
        inspect_standard_plugin(root)


def test_packaged_command_must_name_the_file_without_a_trailing_slash(tmp_path):
    (tmp_path / "runner").touch()
    command = "${PLUGIN_ROOT}/runner"
    server = {"command": command}
    manifest = {"name": "demo", "version": "1", "mcpServers": {"demo": server}}
    path = tmp_path / "plugin.json"
    path.write_text(json.dumps(manifest))
    assert inspect_standard_plugin(tmp_path)["mcpServers"]["demo"]["command"] == command

    server["command"] += "/"
    path.write_text(json.dumps(manifest))
    with pytest.raises(ValueError):
        inspect_standard_plugin(tmp_path)


@pytest.mark.parametrize("patch", [
    {"command": None}, {"args": "--verbose"}, {"env": []}, {"type": "http"},
    {"credentialRef": "user-mcp:other"}, {"headers": {"Authorization": "private"}},
    {"_connectorId": "protected"}, {"env": {"INPUT": "${HOME}"}},
    {"env": {"API_TOKEN": "not-for-the-plan"}}, {"env": {"__proto__": "bad"}},
    {"args": ["$HOME"]}, {"args": ["%USERPROFILE%"]},
    {"args": ["${PLUGIN_DATA}/../sibling"]}, {"args": ["${PLUGIN_ROOT}/absent"]},
    {"command": "/bin/echo"}, {"args": ["C:\\outside"]},
])
def test_inspection_refuses_nonportable_or_privileged_mcp_declarations(tmp_path, patch):
    (tmp_path / "plugin.json").write_text(json.dumps({"name": "echo", "version": "1",
        "mcpServers": {"test": {"command": "python", **patch}}}))
    with pytest.raises(ValueError):
        inspect_standard_plugin(tmp_path)


@pytest.mark.parametrize("entry", ENTRIES)
def test_rejected_mcp_config_has_empty_stdout_and_does_not_leak_values(entry, tmp_path):
    root = shutil.copytree(FIXTURE, tmp_path / "selected")
    (root / ".mcp.json").write_text(json.dumps({"mcpServers": {
        "bad": {"command": "python", "headers": {"Authorization": "private-value"}},
    }}))
    result = inspect_command(entry, root, tmp_path)
    assert result.returncode != 0 and result.stdout == b""
    assert b"bad" in result.stderr and b"private-value" not in result.stderr
    assert not (tmp_path / "profile").exists()


async def test_fixture_skill_is_discoverable_and_mcp_echo_returns_call_input(tmp_path, monkeypatch):
    import anyio
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    from box_agent.tools.skill_loader import SkillLoader

    monkeypatch.setenv("BOX_AGENT_HOME", str(tmp_path / "profile"))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    # Only this repository-owned fixture is trusted for execution. The inspector
    # itself neither materializes these resources nor starts a client.
    root = shutil.copytree(FIXTURE, tmp_path / "trusted package")
    plan = inspect_standard_plugin(root)
    loader = SkillLoader(sources=[(root / plan["skills"][0]["path"], "plugin")],
                         skill_settings_path=tmp_path / "settings.json")
    assert [(s.name, s.broken) for s in loader.discover_skills()] == [("standard-echo", False)]
    definition = plan["mcpServers"]["standard-echo"]
    params = StdioServerParameters(command=definition["command"],
        args=[a.replace("${PLUGIN_ROOT}", str(root)) for a in definition["args"]],
        cwd=tmp_path, env={"PATH": os.path.dirname(sys.executable) + os.pathsep + os.environ["PATH"]})
    with anyio.fail_after(10):
        async with stdio_client(params) as streams, ClientSession(*streams) as client:
            await client.initialize()
            assert [tool.name for tool in (await client.list_tools()).tools] == ["echo"]
            for text in ("hello 01", "second input — 第二次"):
                result = await client.call_tool("echo", {"text": text})
                assert not result.isError and result.content[0].text == text


def test_tree_entry_limit_counts_nested_files_and_directories(tmp_path, monkeypatch):
    monkeypatch.setattr("box_agent.plugins.standard_package._MAX_PACKAGE_ENTRIES", 3)
    (tmp_path / "plugin.json").write_text('{"name":"demo","version":"1"}')
    assets = tmp_path / "assets"
    assets.mkdir()
    (assets / "one").touch()
    assert inspect_standard_plugin(tmp_path)["id"] == "demo"

    (assets / "two").touch()
    with pytest.raises(ValueError, match="entry limit"):
        inspect_standard_plugin(tmp_path)


def test_metadata_byte_limit_is_shared_by_manifest_skills_and_mcp_config(tmp_path, monkeypatch):
    root = shutil.copytree(FIXTURE, tmp_path / "package")
    metadata = [root / "plugin.json", root / "skills/standard-echo/SKILL.md", root / ".mcp.json"]
    total = sum(path.stat().st_size for path in metadata)
    monkeypatch.setattr("box_agent.plugins.standard_package._MAX_TOTAL_METADATA_BYTES", total)
    assert inspect_standard_plugin(root) == EXPECTED

    with (root / ".mcp.json").open("ab") as config:
        config.write(b" ")
    with pytest.raises(ValueError, match="metadata byte limit"):
        inspect_standard_plugin(root)


def test_inspection_rejects_linked_resources_instead_of_reading_through_them(tmp_path):
    root = shutil.copytree(FIXTURE, tmp_path / "package")
    skill = root / "skills/standard-echo/SKILL.md"
    outside = tmp_path / "outside"
    skill.rename(outside)
    try:
        skill.symlink_to(outside)
    except OSError:
        pytest.skip("symlink not permitted on this platform")
    with pytest.raises(ValueError, match="link"):
        inspect_standard_plugin(root)


def test_misnamed_skill_file_is_rejected_instead_of_target_dependent_discovery(tmp_path):
    root = shutil.copytree(FIXTURE, tmp_path / "selected")
    skill = root / "skills/standard-echo/SKILL.md"
    skill.rename(skill.with_name("skill.md"))
    with pytest.raises(ValueError, match="SKILL.md"):
        inspect_standard_plugin(root)


@pytest.mark.parametrize("duplicate", ["manifest", "skill", "server", "json-key", "skill-name"])
def test_package_with_ambiguous_identity_is_not_projected(tmp_path, duplicate):
    root = shutil.copytree(FIXTURE, tmp_path / "package")
    if duplicate == "manifest":
        (root / ".claude-plugin").mkdir()
        shutil.copy(root / "plugin.json", root / ".claude-plugin/plugin.json")
    elif duplicate == "skill":
        shutil.copytree(root / "skills/standard-echo", root / "skills/another-dir")
    elif duplicate == "skill-name":
        (root / "skills/standard-echo/SKILL.md").write_text(
            "---\nname: one\nname: two\ndescription: Echo\n---\nBody\n"
        )
    else:
        other = "Echo" if duplicate == "server" else "echo"
        (root / ".mcp.json").write_text(
            '{"mcpServers":{"echo":{"command":"one"},"%s":{"command":"two"}}}' % other
        )
    with pytest.raises(ValueError):
        inspect_standard_plugin(root)
