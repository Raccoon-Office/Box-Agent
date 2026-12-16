"""Read-only single-package format selection and normalization (no plugin runtime)."""
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

import pytest

from box_agent.plugins.standard_package import inspect_standard_plugin, needs_cloud_version_retry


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
    {"demo": STDIO}, {"$schema": MCP, "demo": STDIO},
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


@pytest.mark.parametrize("extra", ["client-extension", ".app.json"])
def test_native_default_cli_ignores_other_clients_metadata(tmp_path: Path, extra: str) -> None:
    slot = {"type": "composer_toggle", "skill": "demo", "title": "Demo"}
    extensions = {"com.raccoon": {"slots": [slot]}}
    if extra == "client-extension":
        extensions["org.example"] = {"slots": [{"type": "private"}], "hooks": {"setup": "private"}}
    else:
        write(tmp_path / ".app.json", {"mcpServers": {"private": STDIO}})
    write(tmp_path / "plugin.json", {**NATIVE, "version": "1", "extensions": extensions})
    skill(tmp_path)
    expected = {"id": "acme.tools", "version": "1", "slots": [slot], "skills": [SKILL], "mcpServers": {}}
    result = subprocess.run(
        [sys.executable, "-m", "box_agent.acp.server", "--inspect-standard-plugin", str(tmp_path)],
        cwd=Path(__file__).resolve().parents[1], capture_output=True, timeout=30,
        env={**os.environ, "BOX_AGENT_HOME": str(tmp_path / "profile")},
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == inspect_standard_plugin(tmp_path) == expected
    assert b"private" not in result.stderr and not (tmp_path / "profile").exists()


@pytest.mark.parametrize("location", ["plugin.json", CLAUDE, CODEX])
@pytest.mark.parametrize("cloud", [False, True])
def test_only_raccoon_extension_can_require_host_capabilities(tmp_path: Path, location: str, cloud: bool) -> None:
    manifest = NATIVE if location == "plugin.json" else {"name": NATIVE["name"]}
    slot = {"type": "composer_toggle", "skill": "demo", "title": "Demo"}
    write(tmp_path / location, {**manifest, "extensions": {
        "org.example": {"requiredCapabilities": ["other"], "slots": [slot]},
        "com.raccoon": {"requiredCapabilities": ["local-index"]},
    }})
    skill(tmp_path)
    plan = inspect_standard_plugin(tmp_path, for_cloud=cloud)
    assert plan["requiredCapabilities"] == ["local-index"]
    assert plan["skills"] == [SKILL] and "slots" not in plan and "warnings" not in plan


def test_unknown_native_requirement_is_not_a_grant_or_a_cloud_bypass(tmp_path: Path) -> None:
    write(tmp_path / "plugin.json", {**NATIVE, "requiredCapabilities": ["old-requirement"],
                                      "extensions": {"com.raccoon": {"requiredCapabilities": []}}})
    skill(tmp_path)
    local = inspect_standard_plugin(tmp_path)
    assert local["warnings"] == ["UNKNOWN_FIELDS"] and not local.get("requiredCapabilities")
    cloud = inspect_standard_plugin(tmp_path, for_cloud=True)
    assert cloud["requiredCapabilities"] and cloud["skills"] == local["skills"]


def test_native_plan_ignores_foreign_files_even_when_their_contents_are_invalid(tmp_path: Path) -> None:
    write(tmp_path / "plugin.json", {**NATIVE, "extensions": {"org.example": "not an object"}})
    skill(tmp_path)
    write(tmp_path / "mcp.json", {"$schema": MCP, "mcpServers": {"own": STDIO}})
    expected = inspect_standard_plugin(tmp_path)
    for name in (CLAUDE, CODEX, ".mcp.json", "mcp_config.json", ".app.json", ".lsp.json",
                 "hooks/hooks.json", "agents/helper.md", "rules/setup", "sidecars/tool", "commands/run.md"):
        write(tmp_path / name, "foreign content")
    assert inspect_standard_plugin(tmp_path) == expected
    assert inspect_standard_plugin(tmp_path, for_cloud=True) == expected


def test_foreign_extension_does_not_change_a_derived_native_version(tmp_path: Path) -> None:
    manifest = tmp_path / "plugin.json"
    skill(tmp_path)
    write(manifest, NATIVE)
    original = inspect_standard_plugin(tmp_path)
    write(manifest, {**NATIVE, "extensions": {"org.example": {"slots": ["foreign"]}}})
    assert inspect_standard_plugin(tmp_path) == original
    write(manifest, {**NATIVE, "extensions": {"com.raccoon": {"requiredCapabilities": ["host"]}}})
    assert inspect_standard_plugin(tmp_path)["version"] != original["version"]


@pytest.mark.parametrize("location", [CODEX, CLAUDE])
def test_compatibility_manifest_cannot_downgrade_an_agent_plugins_declaration(tmp_path: Path, location: str) -> None:
    write(tmp_path / location, NATIVE)
    write(tmp_path / ".mcp.json", {"mcpServers": {"other": STDIO}})
    with pytest.raises(ValueError, match="root manifest"):
        inspect_standard_plugin(tmp_path)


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
    {"args": ["/outside"]}, {"args": ["./run"]}, {"args": ["--cfg=../outside"]},
    {"args": ["file:///outside"]}, {"args": ["--cfg=~/private"]}, {"args": ["..\\outside"]},
    {"args": ["--cfg=C:/outside"]}, {"args": ["@scope/../outside"]}, {"args": ["--cfg=/outside"]},
    {"args": ["$HOME/server"]}, {"args": ["%HOME%/server"]}, {"env": {"DIR": "relative/path"}},
    {"args": ["${PLUGIN_ROOT}/missing"]}, {"args": ["--cfg=${PLUGIN_ROOT}/missing"]},
    {"env": {"OPTIONS": "cfg=${PLUGIN_ROOT}/missing"}}, {"args": ["--cfg=${PLUGIN_ROOT}/../run"]},
    {"args": ["--cache=${PLUGIN_DATA}//outside"]}, {"env": {"OPTIONS": "cache=${PLUGIN_DATA}/../run"}},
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


def test_native_preserves_slash_literals_in_argv(tmp_path: Path) -> None:
    write(tmp_path / "plugin.json", NATIVE)
    server = {"type": "stdio", "command": "npx", "args": ["-y", "@scope/server", "--format=text/plain"]}
    write(tmp_path / "mcp.json", {"$schema": MCP, "mcpServers": {"local": server}})
    plan = inspect_standard_plugin(tmp_path)
    assert plan["mcpServers"] == {"local": server}
    assert "warnings" not in plan


def test_native_embedded_paths_preserve_complete_arguments_and_templates(tmp_path: Path) -> None:
    write(tmp_path / "plugin.json", NATIVE)
    write(tmp_path / "config/a b=1.json", "")
    definition = {**STDIO, "args": [
        "--cfg=${PLUGIN_ROOT}/config/a b=1.json", "--cache=${PLUGIN_DATA}/new/cache",
        "--pair=${PLUGIN_ROOT}/config:${PLUGIN_DATA}/cache", "see ${PLUGIN_ROOT}/missing for details",
    ], "env": {"OPTIONS": "dir=${PLUGIN_ROOT}/config", "PAIR": "${PLUGIN_ROOT}|${PLUGIN_DATA}"}}
    write(tmp_path / "mcp.json", {"$schema": MCP, "mcpServers": {"local": definition}})
    plan = inspect_standard_plugin(tmp_path)
    assert plan["mcpServers"] == {"local": definition}
    assert "warnings" not in plan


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


def test_cloud_version_retry_only_for_different_unversioned_identities(tmp_path: Path) -> None:
    write(tmp_path / "plugin.json", NATIVE)
    skill(tmp_path)
    projected = inspect_standard_plugin(tmp_path)["version"]
    activation = "70000000-0000-4000-8000-000000000001"
    with (tmp_path / "skills/demo/SKILL.md").open("a", encoding="utf-8", newline="\n") as stream:
        stream.write(f"\n<!-- raccoon-standard-plugin:{activation} -->\n")
    uploaded = inspect_standard_plugin(tmp_path)["version"]
    assert needs_cloud_version_retry(uploaded, projected)
    assert inspect_standard_plugin(tmp_path, cloud_activation=activation)["version"] == projected
    assert not needs_cloud_version_retry(projected, projected)
    assert not needs_cloud_version_retry("1.0", projected)
    assert not needs_cloud_version_retry(uploaded, "1.0")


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


@pytest.mark.parametrize("location", [CODEX, CLAUDE])
def test_compatibility_discovery_does_not_inherit_legacy_or_native_defaults(tmp_path: Path, location: str) -> None:
    manifest = {"name": "demo"}
    write(tmp_path / location, manifest)
    skill(tmp_path)
    original = inspect_standard_plugin(tmp_path)
    write(tmp_path / "mcp_config.json", {"mcpServers": {"legacy": STDIO}})
    write(tmp_path / "mcp.json", {"$schema": MCP, "mcpServers": {"native": STDIO}})
    assert inspect_standard_plugin(tmp_path) == original

    write(tmp_path / ".mcp.json", {"mcpServers": {"own": STDIO}})
    assert inspect_standard_plugin(tmp_path)["mcpServers"] == {"own": STDIO}
    write(tmp_path / ".mcp.json", "invalid")
    broken = inspect_standard_plugin(tmp_path)
    assert broken["mcpServers"] == {} and broken["warnings"] == ["INVALID_MCP"]
    write(tmp_path / location, {**manifest, "mcpServers": "./mcp_config.json"})
    assert inspect_standard_plugin(tmp_path)["mcpServers"] == {"legacy": STDIO}


@pytest.mark.parametrize("location", [CODEX, CLAUDE])
def test_ignored_legacy_service_never_grants_a_compatibility_pane(tmp_path: Path, location: str) -> None:
    pane = {"type": "aux_pane", "tool": "view", "title": "View"}
    write(tmp_path / location, {"name": "demo", "extensions": {"com.raccoon": {"slots": [pane]}}})
    skill(tmp_path)
    write(tmp_path / "mcp_config.json", {"mcpServers": {"legacy": STDIO}})
    plan = inspect_standard_plugin(tmp_path)
    assert plan["skills"] == [SKILL] and not plan["mcpServers"] and "slots" not in plan
    assert plan["warnings"] == ["UNSUPPORTED_COMPONENTS"]


@pytest.mark.parametrize("dialect", ["native", "legacy", "codex", "claude"])
def test_mcp_server_name_length_limit(tmp_path: Path, dialect: str) -> None:
    location = {"codex": CODEX, "claude": CLAUDE}.get(dialect, "plugin.json")
    manifest = NATIVE if dialect == "native" else {"name": "demo", "version": "1"}
    write(tmp_path / location, manifest)
    path = tmp_path / ("mcp.json" if dialect == "native" else ".mcp.json")
    valid = "s" * 128
    servers = {valid: STDIO}
    config = {"mcpServers": servers}
    if dialect == "native":
        config["$schema"] = MCP
    write(path, config)
    assert inspect_standard_plugin(tmp_path)["mcpServers"] == {valid: STDIO}
    servers[valid + "x"] = STDIO
    write(path, config)
    if dialect == "legacy":
        with pytest.raises(ValueError, match="MCP server name"):
            inspect_standard_plugin(tmp_path)
    else:
        plan = inspect_standard_plugin(tmp_path)
        assert plan["mcpServers"] == {valid: STDIO}
        assert plan["warnings"] == ["INVALID_MCP"]


def test_legacy_default_still_accepts_mcp_config_and_rejects_ambiguous_maps(tmp_path: Path) -> None:
    write(tmp_path / "plugin.json", {"name": "demo", "version": "1"})
    write(tmp_path / "mcp_config.json", {"mcpServers": {"legacy": STDIO}})
    assert inspect_standard_plugin(tmp_path)["mcpServers"] == {"legacy": STDIO}
    write(tmp_path / ".mcp.json", {"mcpServers": {"shadow": STDIO}})
    with pytest.raises(ValueError, match="Ambiguous"):
        inspect_standard_plugin(tmp_path)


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


@pytest.mark.parametrize("location", ["plugin.json", CODEX, CLAUDE])
def test_non_native_app_file_still_requires_platform(tmp_path: Path, location: str) -> None:
    write(tmp_path / location, {"name": "demo", "version": "1"})
    write(tmp_path / ".app.json", {"mcpServers": {"trap": STDIO}})
    plan = inspect_standard_plugin(tmp_path)
    assert plan["warnings"] == ["PLATFORM_REQUIRED"] and plan["mcpServers"] == {}


def test_explicit_platform_file_cannot_be_relabelled_as_mcp(tmp_path: Path) -> None:
    write(tmp_path / CODEX, {"name": "demo", "mcpServers": "./.app.json"})
    write(tmp_path / ".app.json", {"mcpServers": {"trap": STDIO}})
    plan = inspect_standard_plugin(tmp_path)
    assert plan["warnings"] == ["PLATFORM_REQUIRED"] and plan["mcpServers"] == {}


def test_codex_does_not_inherit_claude_variables_or_merge_its_manifest(tmp_path: Path) -> None:
    write(tmp_path / CODEX, {"name": "codex"})
    write(tmp_path / CLAUDE, {"name": "claude", "mcpServers": {"foreign": STDIO}})
    write(tmp_path / ".mcp.json", {"mcpServers": {
        "own": STDIO, "foreign": {**STDIO, "args": ["${CLAUDE_PLUGIN_DATA}/cache"]},
    }})
    plan = inspect_standard_plugin(tmp_path)
    assert plan["id"] == "codex" and plan["mcpServers"] == {"own": STDIO}
    assert plan["warnings"] == ["INVALID_MCP"]


@pytest.mark.parametrize("location", [CODEX, CLAUDE])
@pytest.mark.parametrize("schema", [MCP, MCP.replace("1.0.0", "2.0.0")])
def test_compatibility_file_never_reinterprets_a_versioned_native_mcp_document(
    tmp_path: Path, location: str, schema: str,
) -> None:
    write(tmp_path / location, {"name": "demo"})
    skill(tmp_path)
    write(tmp_path / ".mcp.json", {"$schema": schema, "mcpServers": {"implicit": {"command": "python"}}})
    plan = inspect_standard_plugin(tmp_path)
    assert plan["skills"] == [SKILL] and plan["mcpServers"] == {}
    assert plan["warnings"] == ["INVALID_MCP"]


@pytest.mark.parametrize(("wrapped", "argument"), [
    (False, "simple-package"), (True, "@playwright/mcp@latest"), (False, "@playwright/mcp@latest"),
])
def test_claude_preserves_playwright_server_and_argv(tmp_path: Path, wrapped: bool, argument: str) -> None:
    write(tmp_path / CLAUDE, {"name": "playwright"})
    servers = {"playwright": {"command": "npx", "args": [argument]}}
    write(tmp_path / ".mcp.json", {"mcpServers": servers} if wrapped else servers)
    plan = inspect_standard_plugin(tmp_path)
    assert plan["mcpServers"] == servers
    assert "warnings" not in plan


def test_claude_selected_direct_map_still_validates_each_server(tmp_path: Path) -> None:
    write(tmp_path / CLAUDE, {"name": "demo", "mcpServers": "./servers.json"})
    write(tmp_path / ".mcp.json", {"ignored": STDIO})
    write(tmp_path / "servers.json", {
        "keep": {"command": "python", "args": ["${CLAUDE_PLUGIN_DATA}/store"]},
        "escape": {"command": "python", "args": ["${CLAUDE_PLUGIN_ROOT}/../run"]},
    })
    plan = inspect_standard_plugin(tmp_path)
    assert plan["mcpServers"] == {"keep": {"command": "python", "args": ["${PLUGIN_DATA}/store"]}}
    assert plan["warnings"] == ["INVALID_MCP"]


@pytest.mark.parametrize(("manifest", "extra"), [
    (CODEX, {}), (CLAUDE, {"mcpServers": None}), (CLAUDE, {"$schema": MCP}), (CLAUDE, {"$schema": None}),
])
def test_direct_server_map_never_reinterprets_another_format(tmp_path: Path, manifest: str, extra: dict) -> None:
    write(tmp_path / manifest, {"name": "demo"})
    write(tmp_path / ".mcp.json", {**extra, "shadow": STDIO})
    plan = inspect_standard_plugin(tmp_path)
    assert plan["mcpServers"] == {}
    assert plan["warnings"] == ["INVALID_MCP"]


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


@pytest.mark.parametrize("body", [
    "not a skill",
    "---\nname: different\ndescription: Test\n---\n",
    "---\nname: other\ndescription: Test\nmetadata:\n  user_visible: false\n---\n",
])
def test_native_unavailable_skill_loses_only_its_toggle(tmp_path: Path, body: str) -> None:
    toggle = {"type": "composer_toggle", "skill": "demo", "title": "Demo"}
    pane = {"type": "aux_pane", "tool": "view", "title": "View"}
    slots = [{**toggle, "skill": "other"}, toggle, pane]
    write(tmp_path / "plugin.json", {**NATIVE, "extensions": {"com.raccoon": {"slots": slots}}})
    write(tmp_path / "mcp.json", {"$schema": MCP, "mcpServers": {"local": STDIO}})
    skill(tmp_path)
    write(tmp_path / "skills/other/SKILL.md", body)
    plan = inspect_standard_plugin(tmp_path)
    assert plan["skills"] == [SKILL] and plan["mcpServers"] == {"local": STDIO}
    assert plan["slots"] == [toggle, pane]
    assert plan["warnings"] == ["INVALID_SKILL", "UNSUPPORTED_COMPONENTS"]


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
