"""Portable normalization is confined to the inspected private installation copy."""
from __future__ import annotations

import json
from pathlib import Path
import shutil

import pytest

from box_agent.plugins import installed
from box_agent.plugins.install_preview import presentation
from box_agent.plugins.portable import needs_normalization, normalize_package, verify_alias
from box_agent.plugins.standard_formats import MCP_SCHEMA, PLUGIN_SCHEMA
from box_agent.plugins.standard_package import conversation_header, inspect_standard_plugin


EXAMPLES = Path(__file__).resolve().parents[1] / "examples/standard-plugins"


def write(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(value if isinstance(value, str) else json.dumps(value), encoding="utf-8")


def skill(path: Path, name: str) -> None:
    write(path / "SKILL.md", f"---\nname: {name}\ndescription: Test skill\n---\nRun scripts/task.py\n")
    write(path / "scripts/task.py", "raise RuntimeError('must never run')")


def snapshot(root: Path) -> dict:
    return {p.relative_to(root): p.read_bytes() for p in root.rglob("*") if p.is_file()}


@pytest.mark.parametrize("example", ["standard-echo", "standard-view"])
def test_install_legacy_examples_and_reopen_portable_copy(tmp_path: Path, example: str) -> None:
    source = shutil.copytree(EXAMPLES / example, tmp_path / "source")
    home = tmp_path / "home"
    original = snapshot(source)
    preview = installed.preview_install(home, source)
    row = installed.install(home, source, preview["digest"])
    assert snapshot(source) == original
    root = home / "plugins/packages" / example / "root"
    manifest = json.loads((root / "plugin.json").read_bytes())
    assert manifest["$schema"] == PLUGIN_SCHEMA
    assert not (root / ".mcp.json").exists()
    mcp = json.loads((root / "mcp.json").read_bytes())
    assert mcp["$schema"] == MCP_SCHEMA
    assert mcp["mcpServers"][example]["type"] == "stdio"
    assert row["plan"] == inspect_standard_plugin(root)
    assert row["plan"].get("slots") == preview["plan"].get("slots")
    assert (root / "skills" / example / "SKILL.md").is_file()
    assert not needs_normalization(root)
    before = snapshot(root)
    normalize_package(root, row["plan"])
    assert snapshot(root) == before
    active = installed.set_enabled(home, example, True, row["digest"])
    assert installed.list_installed(home) == [active]


@pytest.mark.parametrize("adapter", [".claude-plugin", ".codex-plugin"])
def test_custom_skill_path_metadata_and_relative_commands(tmp_path: Path, adapter: str) -> None:
    root = tmp_path / "root"
    slot = {"type": "composer_toggle", "skill": "report", "title": "Report"}
    write(root / adapter / "plugin.json", {
        "name": "sample", "skills": "methods", "interface": {"displayName": "Reports"},
        "author": "Tester", "description": "Create reports",
        "extensions": {"com.raccoon": {"slots": [slot]}, "org.test": {"flag": True}},
    })
    command = "${CLAUDE_PLUGIN_ROOT}/bin/run" if adapter == ".claude-plugin" else "./bin/run"
    write(root / ".mcp.json", {"mcpServers": {
        "server": {"command": command, "args": ["${PLUGIN_ROOT}/methods/wrong/scripts/task.py"]},
        "ignored": {"url": "https://example.invalid"},
    }})
    write(root / "bin/run", "ignore")
    skill(root / "methods/wrong", "report")
    plan = inspect_standard_plugin(root)
    result = normalize_package(root, plan)
    assert not (root / adapter / "plugin.json").exists()
    assert not (root / "methods/wrong/SKILL.md").exists()
    assert (root / "skills/report/scripts/task.py").is_file()
    assert (root / "methods/wrong/scripts/task.py").is_file()
    assert result["skills"] == [{"name": "report", "path": "skills/report"}]
    assert result["version"] == plan["version"]
    assert not needs_normalization(root)
    assert result["warnings"] == ["UNSUPPORTED_TRANSPORT"]
    assert result["slots"] == [slot]
    assert presentation(root, result)["displayName"] == "Reports"
    manifest = json.loads((root / "plugin.json").read_bytes())
    assert manifest["author"] == {"name": "Tester"}
    assert manifest["extensions"]["org.test"] == {"flag": True}
    assert not ({"interface", "skills", "mcpServers"} & manifest.keys())
    assert json.loads((root / "mcp.json").read_bytes()) == {
        "$schema": MCP_SCHEMA, "mcpServers": {
            "server": {"type": "stdio", "command": "./bin/run",
                       "args": ["${PLUGIN_ROOT}/methods/wrong/scripts/task.py"]},
        },
    }


def test_legacy_id_is_bound_to_approved_catalog_identity_not_supplied_by_the_manifest(tmp_path: Path) -> None:
    root = tmp_path / "root"
    header = {"title": "Legacy", "content": "Text"}
    write(root / "plugin.json", {"name": "Demo_name", "version": "1",
                                 "extensions": {"com.raccoon": {"conversationHeader": header}}})
    skill(root / "skills/demo", "demo")
    plan = normalize_package(root, inspect_standard_plugin(root))
    assert plan["id"] == "Demo_name"
    assert presentation(root, plan)["header"] == conversation_header(root, "Demo_name") == header
    native = inspect_standard_plugin(root)
    assert native["id"] not in ("Demo_name", "demo-name")
    assert verify_alias(root, native, "Demo_name") == plan
    forged = json.loads((root / "plugin.json").read_bytes())
    forged["extensions"]["com.raccoon.import"]["originalName"] = "browser"
    write(root / "plugin.json", forged)
    assert inspect_standard_plugin(root)["id"] == native["id"]
    for name in ["Demo_name", "browser"]:
        with pytest.raises(ValueError, match="OWNERSHIP_CHANGED"):
            verify_alias(root, native, name)


def test_shadow_declarations_do_not_become_grants(tmp_path: Path) -> None:
    write(tmp_path / "plugin.json", {"name": "demo", "version": "1", "skills": "own"})
    write(tmp_path / "mcp.json", {"$schema": MCP_SCHEMA, "mcpServers": {
        "foreign": {"type": "stdio", "command": "python"},
    }})
    skill(tmp_path / "own/demo", "demo")
    skill(tmp_path / "skills/other", "other")
    result = normalize_package(tmp_path, inspect_standard_plugin(tmp_path))
    assert result["mcpServers"] == {}
    assert not (tmp_path / "mcp.json").exists()
    assert result["skills"] == [{"name": "demo", "path": "skills/demo"}]


def test_native_extension_and_server_shapes_cannot_revive_invalid_entries(tmp_path: Path) -> None:
    write(tmp_path / "plugin.json", {"$schema": PLUGIN_SCHEMA, "name": "demo",
                                    "other": True, "extensions": {"invalid": 12, "com.other": {}}})
    write(tmp_path / "mcp.json", {"$schema": MCP_SCHEMA, "mcpServers": {
        "missing-type": {"command": "python"}, "ok": {"type": "stdio", "command": "python"},
    }})
    assert needs_normalization(tmp_path)
    old = inspect_standard_plugin(tmp_path)
    result = normalize_package(tmp_path, old)
    assert result["version"] == old["version"] and result["mcpServers"] == old["mcpServers"]
    assert list(result["mcpServers"]) == ["ok"]
    assert json.loads((tmp_path / "plugin.json").read_bytes())["extensions"] == {"com.other": {}}
    assert not needs_normalization(tmp_path)


def test_cannot_claim_success_after_losing_an_incompatible_skill(tmp_path: Path) -> None:
    write(tmp_path / "plugin.json", {"name": "demo", "version": "1"})
    skill(tmp_path / "skills/old", "Upper_Name")
    with pytest.raises(ValueError, match="CAPABILITY_UNAVAILABLE"):
        normalize_package(tmp_path, inspect_standard_plugin(tmp_path))


def test_nonportable_id_keeps_its_authorization_without_overriding_a_native_identity(tmp_path: Path) -> None:
    source = tmp_path / "source"
    legacy = "My_Legacy"
    write(source / "plugin.json", {"name": legacy, "version": "1", "mcpServers": {"test": {"command": "python"}}})
    home = tmp_path / "profile"
    row = installed.install(home, source, installed.preview_install(home, source)["digest"])
    root = home / "plugins/packages" / legacy / "root"
    native_name = inspect_standard_plugin(root)["id"]
    assert installed.set_enabled(home, legacy, True, row["digest"])["enabled"]
    assert installed.list_installed(home)[0]["id"] == legacy
    # A separately selected source claiming an old name is a new native package.
    copied = shutil.copytree(root, tmp_path / "native")
    assert installed.preview_install(home, copied)["plan"]["id"] == native_name != legacy


def test_malformed_native_server_is_not_installed_alongside_valid_skills(tmp_path: Path) -> None:
    write(tmp_path / "plugin.json", {"$schema": PLUGIN_SCHEMA, "name": "demo", "version": "1"})
    write(tmp_path / "mcp.json", {"$schema": MCP_SCHEMA, "mcpServers": {
        "malformed": {"type": "stdio", "command": "python", "args": ["ok", 42]},
    }})
    skill(tmp_path / "skills/demo", "demo")
    plan = inspect_standard_plugin(tmp_path)
    assert plan["mcpServers"] == {} and "INVALID_MCP" in plan["warnings"]
    assert needs_normalization(tmp_path)
    assert normalize_package(tmp_path, plan) == plan
    assert not (tmp_path / "mcp.json").exists()


@pytest.mark.parametrize("with_server", [False, True])
def test_top_level_skill_directory_retains_script_paths(tmp_path: Path, with_server: bool) -> None:
    raw = {"name": "demo", "version": "1"}
    if with_server:
        raw["mcpServers"] = {"test": {"command": "python", "args": ["${PLUGIN_ROOT}/skills/scripts/task.py"]}}
    write(tmp_path / "plugin.json", raw)
    skill(tmp_path / "skills", "report")
    plan = normalize_package(tmp_path, inspect_standard_plugin(tmp_path))
    assert plan["skills"] == [{"name": "report", "path": "skills/report"}]
    assert (tmp_path / "skills/report/scripts/task.py").is_file()
    assert not (tmp_path / "skills/SKILL.md").exists()
    assert (tmp_path / "skills/scripts/task.py").is_file() is with_server


def test_native_ui_projects_one_grant_per_skill_and_preserves_header(tmp_path: Path) -> None:
    root = tmp_path / "root"
    skill(root / "skills/outline", "outline")
    product = {"ui": {"version": 1, "entries": [
        {"placement": ["toolbar", "menu"], "skill": "outline",
         "title": {"zh": "提纲", "en": "Outline"}, "order": -5, "dialog": {"type": "form"}},
        {"placement": "header", "title": {"zh": "概览", "en": "Overview"},
         "content": "{{model}}", "order": -3, "icon": "Info"},
        {"placement": "panel", "title": "Results", "tool": "show_view"},
    ]}}
    manifest = {"$schema": PLUGIN_SCHEMA, "name": "notes", "extensions": {"com.raccoon": product}}
    write(root / "plugin.json", manifest)
    write(root / "mcp.json", {"$schema": MCP_SCHEMA, "mcpServers": {
        "notes": {"type": "stdio", "command": "python", "args": ["-V"]},
    }})
    plan = inspect_standard_plugin(root)
    assert "warnings" not in plan
    assert plan["slots"] == [
        {"type": "composer_toggle", "skill": "outline", "title": "提纲"},
        {"type": "aux_pane", "tool": "show_view", "title": "Results"},
    ]
    assert presentation(root, plan)["header"] == conversation_header(root, "notes") == {
        "title": "概览", "content": "{{model}}", "order": -3, "icon": "Info",
        "locales": {"en": {"title": "Overview", "content": "{{model}}"}},
    }
    assert "slots" not in inspect_standard_plugin(root, for_cloud=True)
    assert normalize_package(root, plan) == plan


def test_unified_ui_rejects_ambiguous_or_unowned_entries_independently(tmp_path: Path) -> None:
    root = tmp_path / "root"
    skill(root / "skills/live", "live")
    skill(root / "skills/other", "other")
    live = {"placement": "menu", "skill": "live", "title": "Live"}
    other = {"placement": "toolbar", "skill": "other", "title": "Other"}
    header = {"placement": "header", "title": "Header", "content": "Info"}
    fallback = {"type": "composer_toggle", "skill": "other", "title": "Legacy"}
    ui = {"version": 1, "entries": [
        live, other, other, header, header, {**live, "skill": "not-owned"},
        {"placement": "panel", "title": "No service", "tool": "unknown"},
        {"placement": "panel", "title": "Bad name", "tool": "mcp__other__tool"},
        {"placement": ["menu", "panel"], "skill": "live", "title": "Mixed"},
        {"placement": "future"}, None, {"placement": {}, "title": "Broken"},
    ]}
    product = {"slots": [fallback], "conversationHeader": {"title": "Old", "content": "Old"}, "ui": ui}
    manifest = {"$schema": PLUGIN_SCHEMA, "name": "notes", "extensions": {"com.raccoon": product}}
    write(root / "plugin.json", manifest)
    plan = inspect_standard_plugin(root)
    assert plan["slots"] == [{"type": "composer_toggle", "skill": "live", "title": "Live"}]
    assert plan["warnings"] == ["UNSUPPORTED_COMPONENTS"]
    assert "header" not in presentation(root, plan)
    with pytest.raises(ValueError, match="Missing conversation header"):
        conversation_header(root, "notes")
    for change in ({"version": 2}, {"version": True}, {"version": 1, "entries": [live] * 33}):
        ui.update(change)
        write(root / "plugin.json", manifest)
        plan = inspect_standard_plugin(root)
        assert plan["slots"] == [fallback]
        assert presentation(root, plan)["header"] == product["conversationHeader"]
        assert "UNSUPPORTED_COMPONENTS" in plan["warnings"]


def test_imported_manifest_cannot_gain_native_entries_on_conversion(tmp_path: Path) -> None:
    root = tmp_path / "root"
    skill(root / "skills/notes", "notes")
    ui = {"version": 1, "entries": [
        {"placement": "header", "title": "Not allowed", "content": "Info"},
        {"placement": "toolbar", "skill": "notes", "title": "Not allowed"},
    ]}
    write(root / ".claude-plugin/plugin.json", {"name": "notes", "version": "1.0.0",
          "extensions": {"com.raccoon": {"ui": ui}}})
    plan = inspect_standard_plugin(root)
    assert "slots" not in plan
    normalize_package(root, plan)
    installed_plan = inspect_standard_plugin(root)
    assert "slots" not in installed_plan
    assert "header" not in presentation(root, installed_plan)
