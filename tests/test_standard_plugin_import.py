"""Read-only single-package format selection and normalization (no plugin runtime)."""
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

import pytest

from box_agent.plugins.standard_package import inspect_standard_plugin


NATIVE = {"$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json", "name": "acme.tools"}
MCP = "https://agent-plugins.org/schemas/1.0.0/mcp.schema.json"
CODEX = ".codex-plugin/plugin.json"
CLAUDE = ".claude-plugin/plugin.json"
SKILL = {"name": "demo", "path": "skills/demo"}
STDIO = {"type": "stdio", "command": "python"}


def write(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(value if isinstance(value, str) else json.dumps(value), encoding="utf-8")


def skill(root: Path, directory: str = "skills/demo", name: str = "demo") -> None:
    write(root / directory / "SKILL.md", f"---\nname: {name}\ndescription: Example\n---\nBody\n")


def test_native_uses_only_fixed_locations_and_keeps_product_slots(tmp_path: Path) -> None:
    slot = {"type": "composer_toggle", "skill": "demo", "title": "Demo"}
    write(tmp_path / "plugin.json", {
        **NATIVE, "version": "release-1", "id": "shadow", "skills": "../outside",
        "mcpServers": {"shadow": STDIO}, "requiredCapabilities": ["shadow"],
        "extensions": {"com.raccoon": {"slots": [slot]}},
    })
    skill(tmp_path)
    skill(tmp_path, "skills/group/deep", "deep")
    skill(tmp_path, "skills", "top")
    write(tmp_path / CODEX, "not JSON")
    write(tmp_path / ".mcp.json", {"mcpServers": {"shadow": STDIO}})
    write(tmp_path / "mcp_config.json", "not JSON")
    expected = {"id": "acme.tools", "version": "release-1", "slots": [slot],
                "skills": [SKILL], "mcpServers": {}, "warnings": ["UNKNOWN_FIELDS"]}
    assert inspect_standard_plugin(tmp_path) == expected
    write(tmp_path / "mcp.json", {"$schema": MCP, "mcpServers": {"local": STDIO}})
    assert inspect_standard_plugin(tmp_path) == {**expected, "mcpServers": {"local": STDIO}}


@pytest.mark.parametrize("patch", [
    {"$schema": "https://agent-plugins.org/schemas/2.0.0/plugin.schema.json"},
    {"$schema": None}, {"$schema": MCP}, {"$schema": "https://example.invalid/private"},
    {"name": "Upper"}, {"name": "a--b"}, {"name": "a..b"}, {"name": "a" * 65},
    {"name": "a-"}, {"version": 1}, {"description": None}, {"author": {"extra": "x"}},
    {"author": {"email": False}}, {"keywords": [3]},
])
def test_bad_root_manifest_never_falls_back(tmp_path: Path, patch: dict) -> None:
    write(tmp_path / "plugin.json", {**NATIVE, "version": "1", **patch})
    write(tmp_path / CODEX, {"name": "fallback", "version": "1"})
    write(tmp_path / ".mcp.json", {"mcpServers": {"fallback": STDIO}})
    with pytest.raises(ValueError) as error:
        inspect_standard_plugin(tmp_path)
    assert "private" not in str(error.value)


@pytest.mark.parametrize("config", [
    "not JSON", [], {"mcpServers": {"demo": STDIO}}, {"$schema": MCP, "mcpServers": []},
    {"$schema": MCP, "mcpServers": {}, "extra": 1}, {"$schema": MCP.replace("1.0", "2.0"), "mcpServers": {}},
    '{"$schema":"' + MCP + '","mcpServers":{},"mcpServers":{}}',
])
def test_bad_native_config_disables_only_mcp(tmp_path: Path, config: object) -> None:
    write(tmp_path / "plugin.json", NATIVE)
    skill(tmp_path)
    write(tmp_path / "mcp.json", config)
    write(tmp_path / ".mcp.json", {"mcpServers": {"shadow": STDIO}})
    plan = inspect_standard_plugin(tmp_path)
    assert plan["skills"] == [SKILL] and plan["mcpServers"] == {}
    assert plan["warnings"] == ["INVALID_MCP"]


@pytest.mark.parametrize("partial", [True, False])
def test_legacy_inspector_client_cannot_mistake_partial_or_empty_plan_for_success(tmp_path: Path, partial: bool) -> None:
    write(tmp_path / "plugin.json", NATIVE)
    if partial:
        skill(tmp_path)
        write(tmp_path / "mcp.json", "invalid")
    result = subprocess.run(
        [sys.executable, "-m", "box_agent.acp.server", "--inspect-standard-plugin", str(tmp_path)],
        cwd=Path(__file__).resolve().parents[1], capture_output=True, timeout=30,
        env={**os.environ, "BOX_AGENT_HOME": str(tmp_path / "profile")},
    )
    assert result.returncode != 0 and not result.stdout
    assert b"--with-diagnostics" in result.stderr
    assert not (tmp_path / "profile").exists()


def test_native_diagnostics_are_isolated_redacted_and_read_only(tmp_path: Path) -> None:
    write(tmp_path / "plugin.json", {**NATIVE, "extensions": [], "hooks": {"setup": "private"}})
    skill(tmp_path)
    skill(tmp_path, "skills/private", "mismatch")
    write(tmp_path / "skills/malformed/SKILL.md", "not a skill")
    write(tmp_path / "bin/run", "")
    write(tmp_path / "mcp.json", {"$schema": MCP, "mcpServers": {
        "local": {"type": "stdio", "command": "./bin/run", "args": ["${PLUGIN_ROOT}"],
                  "env": {"STORE": "${PLUGIN_DATA}/cache"}},
        "private": {**STDIO, "cwd": "./private"}, "privileged": {**STDIO, "credentialRef": "private"},
        "remote": {"type": "streamable-http", "url": "https://private.invalid"},
        "events": {"type": "sse", "url": "https://private.invalid"}, "malformed": None,
        "implicit": {"command": "python"}, "bad": {**STDIO, "env": {"API_TOKEN": "private"}},
        "alias": STDIO, "Alias": STDIO,
    }})
    result = subprocess.run(
        [sys.executable, "-m", "box_agent.acp.server", "--inspect-standard-plugin", str(tmp_path), "--with-diagnostics"],
        cwd=Path(__file__).resolve().parents[1], capture_output=True, timeout=30,
        env={**os.environ, "BOX_AGENT_HOME": str(tmp_path / "profile")},
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.count(b"\n") == 1 and not (tmp_path / "profile").exists()
    assert b"private" not in result.stdout + result.stderr
    assert str(tmp_path) not in result.stdout.decode()
    plan = json.loads(result.stdout)
    assert plan["skills"] == [SKILL]
    assert plan["mcpServers"] == {"local": {"type": "stdio", "command": "${PLUGIN_ROOT}/bin/run",
                                           "args": ["${PLUGIN_ROOT}"], "env": {"STORE": "${PLUGIN_DATA}/cache"}}}
    assert plan["warnings"] == ["INVALID_MCP", "INVALID_SKILL", "UNKNOWN_FIELDS", "UNSUPPORTED_COMPONENTS",
                                "UNSUPPORTED_OPTIONS", "UNSUPPORTED_TRANSPORT"]


@pytest.mark.parametrize("patch", [
    {"command": "${PLUGIN_ROOT}/run"}, {"command": "./../run"}, {"command": "./run/"},
    {"command": "./missing"}, {"command": "/bin/sh"}, {"command": "python -c"},
    {"args": ["${CLAUDE_PLUGIN_ROOT}/run"]}, {"args": ["${PLUGIN_DATA}/../private"]},
    {"env": {"plugin_root": "spoof"}}, {"env": {"PLUGIN_DATA": "spoof"}}, {"env": {"X": "$HOME"}},
    {"type": []}, {"args": [None]}, {"env": {"TOKEN": "private"}}, {"args": ["\ud800"]},
])
def test_native_reuses_the_portable_stdio_boundary(tmp_path: Path, patch: dict) -> None:
    write(tmp_path / "plugin.json", NATIVE)
    write(tmp_path / "run", "")
    write(tmp_path / "mcp.json", {"$schema": MCP, "mcpServers": {"bad": {**STDIO, **patch}, "ok": STDIO}})
    plan = inspect_standard_plugin(tmp_path)
    assert plan["mcpServers"] == {"ok": STDIO}
    assert plan["warnings"] == ["INVALID_MCP"]


@pytest.mark.parametrize(("cwd", "expected"), [
    ("./", "${PLUGIN_ROOT}"), ("./subdir", "${PLUGIN_ROOT}/subdir"),
    ("${PLUGIN_ROOT}", "${PLUGIN_ROOT}"), ("${PLUGIN_DATA}", "${PLUGIN_DATA}"),
    ("${PLUGIN_DATA}/work", "${PLUGIN_DATA}/work"),
])
def test_native_stdio_preserves_runtime_bindings(tmp_path: Path, cwd: str, expected: str) -> None:
    write(tmp_path / "plugin.json", NATIVE)
    write(tmp_path / "subdir/run.py", "")
    definition = {**STDIO, "cwd": cwd, "args": ["--data=${PLUGIN_DATA}/x", "${PLUGIN_ROOT}/subdir/run.py"],
                  "env": {"PAIR": "root=${PLUGIN_ROOT},data=${PLUGIN_DATA}"}}
    write(tmp_path / "mcp.json", {"$schema": MCP, "mcpServers": {"local": definition}})
    assert inspect_standard_plugin(tmp_path)["mcpServers"] == {"local": {**definition, "cwd": expected}}


@pytest.mark.parametrize("cwd", [".", "subdir", "/tmp", "./missing", "./plugin.json", "./../outside",
                                 "${PLUGIN_ROOT}/..", "${PLUGIN_DATA}/../outside", "${HOME}", "", None])
def test_native_invalid_workdir_isolated_from_peer(tmp_path: Path, cwd: object) -> None:
    write(tmp_path / "plugin.json", NATIVE)
    write(tmp_path / "mcp.json", {"$schema": MCP, "mcpServers": {"bad": {**STDIO, "cwd": cwd}, "ok": STDIO}})
    plan = inspect_standard_plugin(tmp_path)
    assert plan["mcpServers"] == {"ok": STDIO}
    assert plan["warnings"] == ["INVALID_MCP"]


def test_wrong_component_kinds_do_not_reject_manifest(tmp_path: Path) -> None:
    write(tmp_path / "plugin.json", NATIVE)
    write(tmp_path / "skills", "not a directory")
    (tmp_path / "mcp.json").mkdir()
    plan = inspect_standard_plugin(tmp_path)
    assert plan["warnings"] == ["INVALID_MCP", "INVALID_SKILL"]
    assert plan["mcpServers"] == {} and plan["skills"] == []


@pytest.mark.parametrize("manifest", ["plugin.json", CODEX, CLAUDE])
def test_omitted_version_is_stable_across_install_locations(tmp_path: Path, manifest: str) -> None:
    first = tmp_path / "first"
    write(first / manifest, NATIVE if manifest == "plugin.json" else {"name": "demo"})
    skill(first)
    second = shutil.copytree(first, tmp_path / "second")
    plan = inspect_standard_plugin(first)
    assert re.fullmatch(r"unversioned-[0-9a-f]{16,64}", plan["version"])
    assert "warnings" not in plan and plan == inspect_standard_plugin(second)
    write(second / "skills/demo/SKILL.md", "---\nname: demo\ndescription: Updated\n---\nBody\n")
    assert inspect_standard_plugin(second)["version"] != plan["version"]


def test_unversioned_bare_manifest_is_not_reinterpreted(tmp_path: Path) -> None:
    write(tmp_path / "plugin.json", {"name": "demo"})
    write(tmp_path / CODEX, {"name": "demo"})
    with pytest.raises(ValueError, match="version"):
        inspect_standard_plugin(tmp_path)


def test_equivalent_packages_use_one_plan_without_running_or_reading_commands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unexpected(*args, **kwargs):
        pytest.fail("Inspection must not launch a process")

    monkeypatch.setattr(subprocess, "Popen", unexpected)
    monkeypatch.setattr(os, "system", unexpected)
    read_text = Path.read_text

    def read_metadata(path: Path, *args, **kwargs) -> str:
        assert path.name != "run"
        return read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read_metadata)
    declared = {"type": "stdio", "command": "${PLUGIN_ROOT}/run", "args": ["${PLUGIN_DATA}/cache"]}
    manifests = {"native": "plugin.json", "legacy": "plugin.json", "codex": CODEX, "claude": CLAUDE}
    for dialect, location in manifests.items():
        root = tmp_path / dialect
        manifest = {"name": "demo", "version": "1"}
        if dialect == "native":
            manifest["$schema"] = NATIVE["$schema"]
            local = {**declared, "command": "./run"}
            write(root / "mcp.json", {"$schema": MCP, "mcpServers": {"example": local}})
        else:
            write(root / ".mcp.json", {"mcpServers": {"example": declared}})
        write(root / location, manifest)
        write(root / "run", "")
        skill(root)
        assert inspect_standard_plugin(root) == {
            "id": "demo", "version": "1", "skills": [SKILL], "mcpServers": {"example": declared},
        }


@pytest.mark.parametrize("second", [None, "plugin.json", CLAUDE])
def test_codex_platform_references_are_not_services(tmp_path: Path, second: str | None) -> None:
    write(tmp_path / CODEX, {"name": "demo", "version": "1", "apps": "./.app.json", "skills": "./skills/"})
    if second:
        write(tmp_path / second, {"name": "demo", "version": "1"})
    skill(tmp_path)
    write(tmp_path / ".app.json", {"apps": {"private": {"id": "private"}}, "mcpServers": {"trap": STDIO}})
    write(tmp_path / ".mcp.json", {"mcpServers": {"tool": STDIO}})
    assert inspect_standard_plugin(tmp_path) == {
        "id": "demo", "version": "1", "skills": [SKILL], "mcpServers": {"tool": STDIO},
        "warnings": ["PLATFORM_REQUIRED"],
    }


def test_explicit_platform_file_cannot_be_relabelled_as_mcp(tmp_path: Path) -> None:
    write(tmp_path / CODEX, {"name": "demo", "mcpServers": "./.app.json"})
    write(tmp_path / ".app.json", {"mcpServers": {"trap": STDIO}})
    plan = inspect_standard_plugin(tmp_path)
    assert plan["warnings"] == ["PLATFORM_REQUIRED"] and plan["mcpServers"] == {}


def test_claude_only_maps_rooted_placeholders_and_never_inherits_ambient_paths(tmp_path: Path) -> None:
    write(tmp_path / CLAUDE, {"name": "demo", "hooks": "./hooks/private", "mcpServers": "./servers.json"})
    write(tmp_path / "run", "")
    write(tmp_path / "servers.json", {"mcpServers": {
        "demo": {"command": "${CLAUDE_PLUGIN_ROOT}/run",
                 "args": ["${CLAUDE_PLUGIN_ROOT}", "--store", "${CLAUDE_PLUGIN_DATA}/store"],
                 "env": {"ROOT": "${CLAUDE_PLUGIN_ROOT}", "DATA": "${CLAUDE_PLUGIN_DATA}"}},
        "escape": {"command": "${CLAUDE_PLUGIN_ROOT}/../run"},
        "ambient": {"command": "python", "args": ["${HOME}"]},
        "remote": {"type": "http", "url": "https://private.invalid"},
    }})
    plan = inspect_standard_plugin(tmp_path)
    assert plan["mcpServers"] == {"demo": {"command": "${PLUGIN_ROOT}/run",
        "args": ["${PLUGIN_ROOT}", "--store", "${PLUGIN_DATA}/store"],
        "env": {"ROOT": "${PLUGIN_ROOT}", "DATA": "${PLUGIN_DATA}"}}}
    assert plan["warnings"] == ["INVALID_MCP", "UNSUPPORTED_COMPONENTS", "UNSUPPORTED_TRANSPORT"]


@pytest.mark.parametrize("hardlink", [False, True])
def test_linked_files_are_rejected_even_in_unused_components(tmp_path: Path, hardlink: bool) -> None:
    root = tmp_path / "package"
    write(root / "plugin.json", NATIVE)
    outside = tmp_path / "private"
    write(outside, "{}")
    try:
        if hardlink:
            (root / ".app.json").hardlink_to(outside)
        else:
            (root / ".app.json").symlink_to(outside)
    except OSError:
        pytest.skip("links unavailable")
    with pytest.raises(ValueError, match="link"):
        inspect_standard_plugin(root)


@pytest.mark.parametrize("config, warnings", [
    ("{", ["INVALID_MCP", "UNSUPPORTED_COMPONENTS"]),
    ({"$schema": MCP, "mcpServers": {}}, ["UNSUPPORTED_COMPONENTS"]),
    ({"$schema": MCP, "mcpServers": {"bad": None}}, ["INVALID_MCP", "UNSUPPORTED_COMPONENTS"]),
])
def test_native_drops_only_panes_without_mcp_servers(tmp_path: Path, config: object, warnings: list[str]) -> None:
    toggle = {"type": "composer_toggle", "skill": "demo", "title": "Demo"}
    pane = {"type": "aux_pane", "tool": "show", "title": "View"}
    skill(tmp_path)
    write(tmp_path / "plugin.json", {**NATIVE, "extensions": {"com.raccoon": {"slots": [pane, toggle]}}})
    write(tmp_path / "mcp.json", config)
    plan = inspect_standard_plugin(tmp_path)
    assert plan["skills"] == [SKILL] and plan["mcpServers"] == {}
    assert plan["slots"] == [toggle]
    assert plan["warnings"] == warnings

    write(tmp_path / "mcp.json", {"$schema": MCP, "mcpServers": {"bad": None, "ok": STDIO}})
    assert inspect_standard_plugin(tmp_path)["slots"] == [pane, toggle]


@pytest.mark.parametrize("version", ["release 1", "", "../private/path", "CON", "prototype", "a" * 129, "\ud800"])
def test_native_string_version_has_a_stable_portable_identity(tmp_path: Path, version: str) -> None:
    manifest = {**NATIVE, "version": version}
    path = tmp_path / "plugin.json"
    write(path, manifest)
    plan = inspect_standard_plugin(tmp_path)
    assert re.fullmatch(r"native-version-[0-9a-f]{64}", plan["version"])
    assert plan == {"id": "acme.tools", "version": plan["version"], "skills": [], "mcpServers": {}}
    assert json.loads(path.read_text(encoding="utf-8")) == manifest

    skill(tmp_path)
    assert inspect_standard_plugin(tmp_path)["version"] == plan["version"]
    write(path, {**manifest, "version": version + " next"})
    assert inspect_standard_plugin(tmp_path)["version"] != plan["version"]


@pytest.mark.parametrize("location, component", [("plugin.json", "hooks"), (CODEX, "rules"), (CLAUDE, "sidecars")])
@pytest.mark.parametrize("declared", [True, False])
def test_unsupported_components_warn_without_running_or_hiding_skills(
    tmp_path: Path, location: str, component: str, declared: bool,
) -> None:
    marker = tmp_path / "ran"
    command = [sys.executable, "-c", f"from pathlib import Path; Path({str(marker)!r}).touch()"]
    manifest = {"name": "demo", "version": "1"}
    if declared:
        manifest[component] = {"setup": command}
    else:
        write(tmp_path / component / "private.json", {"setup": command})
    write(tmp_path / location, manifest)
    skill(tmp_path)
    assert inspect_standard_plugin(tmp_path) == {
        "id": "demo", "version": "1", "skills": [SKILL], "mcpServers": {}, "warnings": ["UNSUPPORTED_COMPONENTS"],
    }
    assert not marker.exists()
