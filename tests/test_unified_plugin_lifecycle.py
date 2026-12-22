"""One installation model for native resources and packages selected on disk."""
import json
from pathlib import Path
import shutil
import sys

import pytest

from box_agent.plugins.management import manage
from box_agent.plugins.standard_formats import PLUGIN_SCHEMA
from box_agent.plugins.standard_package import inspect_standard_plugin

ECHO = Path(__file__).resolve().parents[1] / "examples/standard-plugins/standard-echo"
SEARCH = str(Path(sys.executable).parent)
BROWSER = {"available": True, "launch": {"command": "Electron", "args": ["browser.cjs"], "env": {}}}


def _install(home):
    video = home / "plugins/.video-123456/hyperframes-video"
    video.mkdir(parents=True)
    (video / "video-plugin.json").write_text('{"plugin":"video","skill":"hyperframes-video"}')
    (video / "SKILL.md").write_text("Video guide")
    for name, options in [
        ("browser", BROWSER),
        ("video", {"stage": video.parent.name}),
        ("computer-use", {"driverReady": True}),
    ]:
        row = manage(home, {"action": "install", "id": name, "source": "builtin", **options})
        assert row["installed"] and row["source"] == "builtin" and row["id"] == name
    options = {"source": "extension", "folder": str(ECHO), "searchPath": SEARCH}
    preview = manage(home, {"action": "preview", **options})
    row = manage(home, {"action": "install", "choice": "install", "ticket": preview["ticket"], **options})
    assert row["source"] == "extension"


def test_all_sources_use_one_catalog_package_layout_and_lifecycle(tmp_path):
    home = tmp_path / "agent"
    _install(home)
    plugins = home / "plugins"
    names = {"browser", "video", "computer-use", "standard-echo"}

    def listing():
        result = manage(home, {"action": "list"})
        assert result["conflicts"] == []
        return {item["id"]: item for item in result["items"]}

    rows = listing()
    records = json.loads((plugins / "installed.json").read_text())["packages"]
    assert rows.keys() == records.keys() == names
    assert not (plugins / "skills").exists()
    assert "browser.cjs" not in json.dumps(records)
    for name, item in rows.items():
        package = plugins / "packages" / name
        assert (package / "data").is_dir()
        (package / "data" / "keep.txt").write_text(name)
        root = package / "root"
        manifest = json.loads((root / "plugin.json").read_text())
        assert manifest["$schema"] == PLUGIN_SCHEMA
        assert manifest["name"] == name
        assert item["source"] == records[name]["source"] == ("extension" if name == "standard-echo" else "builtin")
        assert item["version"] == records[name]["plan"]["version"]
        assert inspect_standard_plugin(root)["id"] == name
        for skill in item["skills"]:
            assert Path(skill["path"]) == root / "skills" / skill["name"] / "SKILL.md"
            assert Path(skill["path"]).is_file()
        for enabled in (False, True, False):
            identity = {key: item[key] for key in ("id", "source", "activation", "digest")}
            options = BROWSER if name == "browser" else {}
            manage(home, {"action": "setEnabled", **identity, "enabled": enabled,
                          "searchPath": SEARCH, "confirmed": True, **options})
            item = listing()[name]
            assert item["enabled"] is enabled
            assert item["state"] == ("enabled" if enabled else "installed")
        identity = {key: item[key] for key in ("id", "source", "activation", "digest")}
        manage(home, {"action": "uninstall", **identity, "confirmed": True, "busy": False})
        assert name not in listing()
        assert not root.exists() and (package / "data" / "keep.txt").read_text() == name

    # Host startup can refresh native readiness, but cannot revive an uninstall.
    for name in ("browser", "video", "computer-use"):
        result = manage(home, {"action": "sync", "source": "builtin", "id": name, "driverReady": True,
                               **(BROWSER if name == "browser" else {})})
        assert result["removed"] and not result["enabled"]
    assert not listing()


def test_source_is_not_a_manifest_permission_or_a_raw_management_command(tmp_path):
    home = tmp_path / "agent"
    source = shutil.copytree(ECHO, tmp_path / "selected")
    manifest = source / "plugin.json"
    manifest.write_text(json.dumps({"name": "browser", "version": "1.0.0"}))
    with pytest.raises(ValueError, match="NAME_CONFLICT"):
        manage(home, {"action": "preview", "folder": str(source), "source": "extension"})
    with pytest.raises(ValueError, match="INVALID_ARGUMENT"):
        manage(home, {"action": "install", "folder": str(source), "id": "browser", "source": "builtin"})
    with pytest.raises(ValueError, match="INVALID_ARGUMENT"):
        manage(home, {"action": "component", "id": "browser", "operation": "install"})
    assert manage(home, {"action": "list"}) == {"items": [], "conflicts": []}
    # Early clients supplied a path in the source field. It always means an extension.
    assert manage(home, {"action": "preview", "source": str(ECHO), "searchPath": SEARCH})["ticket"]
