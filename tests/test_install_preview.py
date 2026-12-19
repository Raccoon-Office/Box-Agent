"""Local import selection, dependency diagnostics and non-executable catalog copy."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys

import pytest

from box_agent.plugins.install_preview import compatibility, local_package_choices, presentation
from box_agent.plugins.standard_package import inspect_standard_plugin


CODEX = ".agents/plugins/marketplace.json"
CLAUDE = ".claude-plugin/marketplace.json"
TOOL = "tool.exe" if os.name == "nt" else "tool"


def local_packages(root: Path) -> list[tuple[str, Path]]:
    return [(choice["name"], Path(choice["path"])) for choice in local_package_choices(root)]


def write(path: Path, value: object) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(value if isinstance(value, str) else json.dumps(value), encoding="utf-8")
    return path


def market(root: Path, *plugins: dict, catalog: str = CODEX) -> Path:
    return write(root / catalog, {"plugins": plugins})


@pytest.mark.parametrize("manifest", ["plugin.json", ".claude-plugin/plugin.json", ".codex-plugin/plugin.json"])
def test_plain_folder_has_one_candidate_and_manifest_takes_priority(tmp_path: Path, manifest: str) -> None:
    with pytest.raises(ValueError, match="^INVALID_PACKAGE$"):
        local_packages(tmp_path)
    write(tmp_path / "SKILL.md", "")
    with pytest.raises(ValueError, match="^SKILL_DIRECTORY$"):
        local_packages(tmp_path)
    write(tmp_path / manifest, "inspection happens later")
    assert local_packages(tmp_path) == [(tmp_path.name, tmp_path)]


def test_local_only_across_markets_skip_unsafe_paths_and_duplicate_entries(tmp_path: Path) -> None:
    write(tmp_path / "plugin.json", "do not install the entire market")
    one = {"name": "first", "source": "./plugins/one"}
    two = {"name": "second", "source": {"source": "local", "path": "plugins//two/./"}}
    write(tmp_path / "plugins/one/plugin.json", {})
    write(tmp_path / "plugins/two/.codex-plugin/plugin.json", {})
    market(tmp_path, *[
        {"name": f"entry{i}", "source": value} for i, value in enumerate((
            ".", "/plugins/one", "plugins/../plugins/one", str(tmp_path), ".\\plugins\\one",
            "https://example.invalid", "./unknown", {"source": "url", "path": "./plugins/one"},
        ))
    ])
    with pytest.raises(ValueError, match="^NO_LOCAL_PACKAGES$"):
        local_packages(tmp_path)
    market(tmp_path, one)
    market(tmp_path, one, two, catalog=CLAUDE)
    assert local_packages(tmp_path) == [
        ("first", tmp_path / "plugins/one"), ("second", tmp_path / "plugins/two"),
    ]


def test_market_never_copies_a_package_containing_another_candidate(tmp_path: Path) -> None:
    write(tmp_path / "a/plugin.json", {})
    write(tmp_path / "a/skills/b/plugin.json", {})
    one = {"name": "one", "source": "./a/."}
    market(tmp_path, one, {"name": "two", "source": "a//skills/./b/"})
    assert local_packages(tmp_path) == [("two", tmp_path / "a/skills/b")]
    for other in [{"name": "ONE", "source": "a/skills/b"}, {"name": "two", "source": "./a/"}]:
        market(tmp_path, one, other)
        with pytest.raises(ValueError, match="^INVALID_PACKAGE$"):
            local_packages(tmp_path)


@pytest.mark.parametrize("value", [
    "{", {"plugins": [], "oversize": "x" * (256 * 1024)}, {"plugins": [None] * 257},
    {"plugins": [{"name": "bad\nentry", "source": "./a"}]},
    {"plugins": [{"name": "deep", "source": "./" + "a/" * 17}]},
    '{"plugins":[],"plugins":[]}', {"plugins": "not a list"},
])
def test_rejects_invalid_or_unbounded_catalog(tmp_path: Path, value: object) -> None:
    write(tmp_path / CODEX, value)
    with pytest.raises(ValueError, match="^INVALID_PACKAGE$"):
        local_packages(tmp_path)


def test_root_and_catalog_links_are_rejected(tmp_path: Path) -> None:
    root = tmp_path / "market"
    catalog = market(root, {"name": "one", "source": "./a"})
    os.link(catalog, tmp_path / "alias")
    for path in [root, Path("."), Path(tmp_path.anchor)]:
        with pytest.raises(ValueError, match="^INVALID_PACKAGE$"):
            local_packages(path)


@pytest.mark.skipif(os.name == "nt", reason="Creating file links needs Windows developer mode")
@pytest.mark.parametrize("redirect", ["market", "market/.agents", "market/a"])
def test_redirected_marketplace_is_not_opened(tmp_path: Path, redirect: str) -> None:
    root = tmp_path / "market"
    market(root, {"name": "one", "source": "./a"})
    write(root / "a/plugin.json", {})
    path = tmp_path / redirect
    path.rename(tmp_path / "other")
    path.symlink_to(tmp_path / "other", target_is_directory=True)
    with pytest.raises(ValueError, match="^INVALID_PACKAGE$"):
        local_packages(root)


def test_executable_probe_never_runs_commands_or_searches_working_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "pkg"
    fake = write(tmp_path / TOOL, "#!/bin/sh\ntouch sentinel")
    fake.chmod(0o700)
    monkeypatch.chdir(tmp_path)
    servers = {"local": {"command": TOOL}, "bundled": {"command": "${PLUGIN_ROOT}/" + TOOL},
               "managed": {"command": TOOL}, "PlayWright": {"command": TOOL}}
    write(root / "plugin.json", {"name": "demo", "version": "1", "mcpServers": servers})
    write(root / TOOL, "")
    plan = inspect_standard_plugin(root)
    report = compatibility(plan, root, ".", ["Managed"])
    assert report == {
        "id": "demo", "version": "1", "servers": [], "skills": [], "warnings": [],
        "reserved": ["managed", "PlayWright"], "blocked": True, "unchecked": False,
        "missing": [{"server": "local", "command": TOOL}, {"server": "bundled", "command": "${PLUGIN_ROOT}"}],
    }
    partial = compatibility(plan, root, str(tmp_path), ["Managed"])
    assert partial["servers"] == ["local"] and not partial["blocked"]
    assert partial["missing"] == [{"server": "bundled", "command": "${PLUGIN_ROOT}"}]
    assert compatibility(plan, root, None, [])["unchecked"]
    bundled = write(root / TOOL, "not executed")
    bundled.chmod(0o700)
    assert compatibility(plan, root, str(tmp_path), ["Managed"])["servers"] == ["local", "bundled"]
    assert not (tmp_path / "sentinel").exists()


def test_windows_managed_cmd_shim(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    shim = write(tmp_path / "npx.cmd", "inert")
    shim.chmod(0o700)
    plan = {"id": "demo", "version": "1", "skills": [], "mcpServers": {"js": {"command": "npx"}}}
    monkeypatch.setattr(sys, "platform", "win32")
    assert compatibility(plan, tmp_path, str(tmp_path), [])["servers"] == ["js"]


def test_forbids_search_path_injection_and_keeps_skill_only_diagnostics(tmp_path: Path) -> None:
    plan = {"id": "demo", "version": "1", "skills": [{"name": "help", "path": "skills/help"}],
            "mcpServers": {}, "warnings": ["INVALID_MCP"]}
    preview = compatibility(plan, tmp_path, None, [])
    assert not preview["unchecked"] and not preview["blocked"]
    assert preview["skills"] == ["help"] and preview["warnings"] == ["INVALID_MCP"]
    assert compatibility({**plan, "requiredCapabilities": ["unsupported"]}, tmp_path, "", [])["blocked"]
    for server in ({"command": "node", "env": {"pAtH": str(tmp_path)}},
                   {"command": "${PLUGIN_ROOT}/../outside"}, {"command": "/bin/sh"}):
        with pytest.raises(ValueError, match="^INVALID_PACKAGE$"):
            compatibility({**plan, "mcpServers": {"bad": server}}, tmp_path, "", [])


def test_presentation_uses_the_same_manifest_and_optional_fields_as_inspection(tmp_path: Path) -> None:
    header = {"title": "用量监控", "content": "Usage", "icon": "Info"}
    write(tmp_path / ".codex-plugin/plugin.json", {
        "name": "usage", "interface": {"displayName": "Codex", "shortDescription": "Preview"},
    })
    assert presentation(tmp_path, inspect_standard_plugin(tmp_path)) == {
        "displayName": "Codex", "description": "Preview",
    }
    write(tmp_path / "plugin.json", {"name": "usage", "version": "1", "description": "  查看用量  ",
                                     "extensions": {"com.raccoon": {"conversationHeader": header}}})
    assert presentation(tmp_path, inspect_standard_plugin(tmp_path)) == {
        "header": header, "displayName": "用量监控", "description": "查看用量",
    }
    assert presentation(tmp_path, {"id": "different"}) == {}
    assert presentation(tmp_path / "absent", {}) == {}


def test_presentation_uses_composer_label_without_copying_untrusted_fields(tmp_path: Path) -> None:
    write(tmp_path / "plugin.json", {"name": "picker", "displayName": "Untrusted\u202e",
                                     "description": 42, "extensions": {"com.raccoon": {"other": True}}})
    plan = {"id": "picker", "slots": [{"type": "aux_pane", "title": "转盘"},
                                     {"type": "composer_toggle", "title": "帮我选"}]}
    assert presentation(tmp_path, plan) == {"displayName": "帮我选"}


@pytest.mark.parametrize("changed", ["market", "parent", "package", "another"])
def test_choice_revision_rechecks_all_paths_after_native_prompt(tmp_path: Path, changed: str) -> None:
    root = tmp_path / "market"
    catalog = market(root, {"name": "first", "source": "./plugins/one"}, {"name": "second", "source": "./other"})
    write(root / "plugins/one/plugin.json", {})
    write(root / "other/plugin.json", {})
    choice = local_package_choices(root)[0]
    assert local_package_choices(root)[0] == choice
    if changed == "market":
        catalog.replace(tmp_path / "old")
        catalog.write_bytes((tmp_path / "old").read_bytes())
    else:
        target = {"parent": root / "plugins", "package": root / "plugins/one", "another": root / "other"}[changed]
        target.rename(tmp_path / "old")
        write(root / ("other" if changed == "another" else "plugins/one") / "plugin.json", {})
    refreshed = local_package_choices(root)[0]
    assert choice["name"] == refreshed["name"] and choice["path"] == refreshed["path"]
    assert choice["revision"] != refreshed["revision"]
