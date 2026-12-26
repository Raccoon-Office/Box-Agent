"""The desktop plugins use existing, account-independent profile resources."""

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import shutil
from types import SimpleNamespace

import pytest

from box_agent.plugins import desktop_components, installed
from box_agent.plugins.desktop_components import SKILLS, manage_component, migrate_builtins
from box_agent.resource_paths import bundled_resource_dir
from box_agent.plugins.standard_formats import PLUGIN_SCHEMA
from box_agent.plugins.standard_package import inspect_standard_plugin
from box_agent.plugins.installed import catalog_lock


def _manage(home: Path, plugin: str, operation: str, **options):
    return manage_component(home, {"id": plugin, "operation": operation, **options})


def _put(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


def _get(path):
    return json.loads(path.read_text(encoding="utf-8"))


def _guide(name: str, payload: str) -> str:
    return f"---\nname: {name}\ndescription: {name}\n---\n{payload}"


def _stage(home: Path, component: str, payload="test") -> str:
    if component == "video":
        directory = home / "plugins/.video-Q1xMyz/hyperframes-video"
        _put(directory / "video-plugin.json", {"plugin": "video", "skill": directory.name})
        (directory / "SKILL.md").write_text(_guide(directory.name, payload))
    else:
        directory = home / "plugins/.cua-skills-ju4kgJ/desktop-control"
        _put(directory / "desktop-control-plugin.json", {"plugin": "desktop-control"})
        for name in ["computer-use", "office-gui-basics"]:
            _put(directory / name / "SKILL.md", payload)
    return directory.parent.name


def test_browser_preserves_preference_and_withdraws_only_tool(tmp_path):
    config = tmp_path / "config/mcp.system.json"
    other = {"command": "unchanged"}
    _put(config, {"mcpServers": {"playwright": {"disabled": True}, "browser-gateway": other}})
    details = {"launch": {"command": "Electron", "args": ["mcp.cjs"], "env": {}}, "available": True}
    _manage(tmp_path, "browser", "sync", **details)
    assert _get(config)["mcpServers"]["playwright"]["disabled"] is True
    _manage(tmp_path, "browser", "enable", **details)
    assert _get(config)["mcpServers"]["playwright"]["disabled"] is False
    _manage(tmp_path, "browser", "sync", **{**details, "available": False})
    assert _get(config)["mcpServers"]["playwright"]["disabled"] is True
    _manage(tmp_path, "browser", "sync", **details)
    assert _get(config)["mcpServers"]["playwright"]["disabled"] is False
    _manage(tmp_path, "browser", "uninstall", busy=False)
    _manage(tmp_path, "browser", "sync", **details)
    assert _get(config)["mcpServers"] == {"browser-gateway": other}
    with pytest.raises(ValueError, match="MISSING_DEPENDENCY"):
        _manage(tmp_path, "browser", "enable", **details)
    _manage(tmp_path, "browser", "install", **details)
    assert _get(config)["mcpServers"]["playwright"]["disabled"] is False


def test_video_publish_disable_and_uninstall_keep_user_files(tmp_path):
    config = tmp_path / "config/skill-settings.json"
    user = tmp_path / "skills/hyperframes-video/SKILL.md"
    _put(user, "independent")
    _put(config, {"custom": 3, "disabledSkillNames": ["pdf"]})
    _manage(tmp_path, "video", "install", stage=_stage(tmp_path, "video"))
    directory = tmp_path / "plugins/packages/video/root/skills/hyperframes-video"
    assert (directory / "SKILL.md").read_text() == _guide("hyperframes-video", "test")
    _manage(tmp_path, "video", "disable")
    assert _get(config) == {"disabledSkillNames": ["pdf"], "custom": 3}
    assert not _manage(tmp_path, "video", "status")["enabled"]
    stage = _stage(tmp_path, "video", "replacement")
    with pytest.raises(ValueError, match="RESOURCES_PENDING"):
        _manage(tmp_path, "video", "update", stage=stage)
    assert (directory / "SKILL.md").read_text() == _guide("hyperframes-video", "test")
    _manage(tmp_path, "video", "enable")
    assert _get(config) == {"disabledSkillNames": ["pdf"], "custom": 3}
    _manage(tmp_path, "video", "update", stage=stage)
    assert (directory / "SKILL.md").read_text() == _guide("hyperframes-video", "replacement")
    _manage(tmp_path, "video", "uninstall", busy=False)
    assert not directory.exists()
    assert _get(user) == "independent"
    _manage(tmp_path, "video", "uninstall", busy=False)
    assert not _manage(tmp_path, "video", "status")["installed"]


def test_computer_use_removes_activation_but_not_shared_driver(tmp_path):
    profile = tmp_path / "computer-use"
    shared = tmp_path / "shared/driver"
    _put(shared, "shared")
    _put(profile / "installation.json", {"active": {"scope": "shared"}})
    _put(profile / "settings.json", {"enabled": True, "directory": ""})
    _manage(tmp_path, "computer-use", "sync")
    _manage(tmp_path, "computer-use", "install", stage=_stage(tmp_path, "computer-use"))
    _manage(tmp_path, "computer-use", "disable")
    assert _manage(tmp_path, "computer-use", "sync")["enabled"] is False
    assert _get(profile / "settings.json")["enabled"] is True  # legacy value no longer authoritative
    _manage(tmp_path, "computer-use", "enable")
    assert _manage(tmp_path, "computer-use", "status")["enabled"] is True
    _manage(tmp_path, "computer-use", "uninstall", busy=False)
    assert not (profile / "installation.json").exists()
    assert _get(shared) == "shared"
    assert not (tmp_path / "plugins/packages/computer-use/root/skills").exists()
    assert not _manage(tmp_path, "computer-use", "status", driverReady=True)["installed"]
    with pytest.raises(ValueError, match="MISSING_DEPENDENCY"):
        _manage(tmp_path, "computer-use", "enable")
    with pytest.raises(ValueError, match="MISSING_DEPENDENCY"):
        _manage(tmp_path, "computer-use", "install")
    _manage(tmp_path, "computer-use", "install", driverReady=True)
    assert not _manage(tmp_path, "computer-use", "status")["enabled"]


@pytest.mark.parametrize("component", ["browser", "video", "computer-use"])
def test_uninstall_while_busy_never_mutates(tmp_path, component):
    with pytest.raises(ValueError, match="RESOURCES_PENDING"):
        _manage(tmp_path, component, "uninstall", busy=True)
    assert not list(tmp_path.iterdir())


def test_uninstall_only_removes_owned_directory(tmp_path):
    file = tmp_path / "plugins/skills/hyperframes-video/independent"
    _put(file, "keep")
    with pytest.raises(ValueError, match="OWNERSHIP_CHANGED"):
        _manage(tmp_path, "video", "uninstall", busy=False)
    assert _get(file) == "keep"
    with pytest.raises(ValueError, match="INVALID_ARGUMENT"):
        _manage(tmp_path, "video", "install", stage="../other")


def test_skill_root_cannot_be_redirected(tmp_path):
    root = tmp_path / "plugins"
    outside = tmp_path / "unmanaged"
    root.mkdir()
    outside.mkdir()
    try:
        (root / "skills").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("host does not support directory links")
    with pytest.raises(ValueError, match="OWNERSHIP_CHANGED"):
        _manage(tmp_path, "video", "install", stage=_stage(tmp_path, "video"))
    assert not list(outside.iterdir())


def test_rejected_write_preserves_previous_skill(tmp_path):
    _manage(tmp_path, "video", "install", stage=_stage(tmp_path, "video"))
    stage = _stage(tmp_path, "video", "new")
    _put(tmp_path / "plugins" / stage / "hyperframes-video/video-plugin.json", {"plugin": "other"})
    with pytest.raises(ValueError, match="OWNERSHIP_CHANGED"):
        _manage(tmp_path, "video", "install", stage=stage)
    assert (tmp_path / "plugins/packages/video/root/skills/hyperframes-video/SKILL.md").read_text() == _guide("hyperframes-video", "test")


def test_serializes_parallel_component_changes(tmp_path):
    _manage(tmp_path, "video", "install", stage=_stage(tmp_path, "video"))
    with catalog_lock(tmp_path.resolve()):
        with pytest.raises(ValueError, match="RESOURCES_PENDING"):
            _manage(tmp_path, "video", "disable")


@pytest.mark.skipif(os.name != "nt", reason="Windows path and handle timestamps")
@pytest.mark.parametrize("changed", [False, True])
def test_windows_video_install_checks_changes_on_the_same_handle(tmp_path, monkeypatch, changed):
    stage = _stage(tmp_path, "video")
    guide = tmp_path / "plugins" / stage / "hyperframes-video/SKILL.md"
    before = guide.lstat()
    calls = 0

    def fstat(fd):
        nonlocal calls
        info = os.fstat(fd)
        if not os.path.samestat(info, before):
            return info
        calls += 1
        return SimpleNamespace(
            st_dev=info.st_dev, st_ino=info.st_ino, st_mode=info.st_mode, st_nlink=info.st_nlink,
            st_size=info.st_size, st_mtime_ns=info.st_mtime_ns,
            st_birthtime_ns=before.st_ctime_ns,
            st_ctime_ns=before.st_ctime_ns + 5_000_000 + int(changed and calls > 1),
        )

    simulated_os = SimpleNamespace(**vars(os))
    simulated_os.fstat = fstat
    monkeypatch.setattr(installed, "os", simulated_os)
    if changed:
        with pytest.raises(ValueError, match="OWNERSHIP_CHANGED"):
            _manage(tmp_path, "video", "install", stage=stage)
        assert not (tmp_path / "plugins/installed.json").exists()
    else:
        assert _manage(tmp_path, "video", "install", stage=stage)["state"] == "enabled"
    assert calls == 2


def test_runtime_and_skill_are_published_together(tmp_path):
    runtime = tmp_path / "hyperframes-runtime/v1-0123456789abcdef"
    pending = runtime.with_name(runtime.name + ".tmp-123-456")
    _put(runtime / ".provision-complete", {"target": "old"})
    _put(pending / ".provision-complete", {"target": "new"})
    with pytest.raises(ValueError, match="INVALID_ARGUMENT"):
        _manage(tmp_path, "video", "install", stage="../", runtimeStage=pending.name)
    assert _get(runtime / ".provision-complete")["target"] == "old"
    assert _get(pending / ".provision-complete")["target"] == "new"
    _manage(tmp_path, "video", "install", stage=_stage(tmp_path, "video"), runtimeStage=pending.name)
    assert _get(runtime / ".provision-complete")["target"] == "new"
    assert not pending.exists()


def test_rollback_requires_the_same_installed_generation(tmp_path):
    _manage(tmp_path, "video", "install", stage=_stage(tmp_path, "video", "first"))
    stage = _stage(tmp_path, "video", "replacement")
    result = _manage(tmp_path, "video", "update", stage=stage)
    installed = tmp_path / "plugins/packages/video/root/skills/hyperframes-video/SKILL.md"
    with pytest.raises(ValueError, match="OWNERSHIP_CHANGED"):
        _manage(tmp_path, "video", "rollback", stage=stage, receipt="different")
    assert installed.read_text() == _guide("hyperframes-video", "replacement")
    _manage(tmp_path, "video", "rollback", stage=stage, receipt=result["receipt"])
    assert installed.read_text() == _guide("hyperframes-video", "first")


def test_manual_driver_install_rejects_external_paths(tmp_path):
    ref = {"directory": "0.38.0-darwin-arm64-dead-beef", "version": "0.38.0", "scope": "shared"}
    record = {"schemaVersion": 1, "active": ref}
    _manage(tmp_path, "computer-use", "install", driverReady=True, record=record)
    path = tmp_path / "computer-use/installation.json"
    assert _get(path) == record
    ref["directory"] = "../other"
    with pytest.raises(ValueError, match="INVALID_ARGUMENT"):
        _manage(tmp_path, "computer-use", "install", driverReady=True, record=record)
    assert _get(path)["active"]["directory"] == "0.38.0-darwin-arm64-dead-beef"


def test_uninstall_preserves_driver_and_guides_on_failed_revocation(tmp_path):
    profile = tmp_path / "computer-use"
    _put(profile / "settings.json", {"enabled": True, "directory": ""})
    (profile / "installation.json").mkdir()
    _manage(tmp_path, "computer-use", "install", stage=_stage(tmp_path, "computer-use"))
    with pytest.raises(ValueError, match="OWNERSHIP_CHANGED"):
        _manage(tmp_path, "computer-use", "uninstall", busy=False)
    assert (tmp_path / "plugins/packages/computer-use/root/skills/computer-use/SKILL.md").exists()
    assert _get(profile / "settings.json")["enabled"] is True
    assert (profile / "installation.json").is_dir()


def test_video_install_cannot_overwrite_other_cached_files(tmp_path):
    keep = tmp_path / "hyperframes-runtime/preserved"
    _put(keep, "unrelated")
    pending = tmp_path / "hyperframes-runtime.tmp-123-456"
    _put(pending / ".provision-complete", {"target": "new"})
    with pytest.raises(ValueError, match="OWNERSHIP_CHANGED"):
        _manage(tmp_path, "video", "install", stage=_stage(tmp_path, "video"), runtimeStage=pending.name)
    assert _get(keep) == "unrelated"
    assert not _manage(tmp_path, "video", "status")["enabled"]


def test_background_driver_update_keeps_legacy_settings_and_cannot_restore_removed_plugins(tmp_path):
    profile = tmp_path / "computer-use"
    setting = profile / "settings.json"
    _put(setting, {"enabled": False, "directory": "0.28.2-darwin-arm64-aabb-1111"})
    original = setting.read_bytes()
    ref = {"directory": "0.38.0-darwin-arm64-dead-beef", "version": "0.38.0", "scope": "shared"}
    details = {"driverReady": True, "record": {"schemaVersion": 1, "active": ref}}
    _manage(tmp_path, "computer-use", "update", **details)
    assert _get(profile / "installation.json")["active"] == ref
    assert setting.read_bytes() == original
    _manage(tmp_path, "computer-use", "uninstall", busy=False)
    with pytest.raises(ValueError, match="MISSING_DEPENDENCY"):
        _manage(tmp_path, "computer-use", "update", **details)
    assert not (profile / "installation.json").exists()


@pytest.mark.parametrize("bundled_browser", [True, False], ids=["full", "slim"])
def test_migrate_installed_guides_to_one_catalog_once(tmp_path, monkeypatch, bundled_browser):
    # Browser guides come from the runtime, independently of legacy downloads.
    bundle = tmp_path / "bundle"
    monkeypatch.setattr(desktop_components, "bundled_resource_dir", lambda name: bundle / name)
    browser, = SKILLS["browser"]
    if bundled_browser:
        guide = bundle / "skills" / browser / "SKILL.md"
        guide.parent.mkdir(parents=True)
        guide.write_text(_guide(browser, "bundled"), encoding="utf-8")

    old = tmp_path / "plugins/skills"
    video = old / "hyperframes-video"
    _put(video / "video-plugin.json", {"plugin": "video", "skill": video.name, "archiveVersion": "v2"})
    (video / "SKILL.md").write_text(_guide(video.name, "original"))
    director = video / "hyperframes-video-director"
    director.mkdir()
    (director / "SKILL.md").write_text(_guide(director.name, "companion"))
    _put(director / "references/storyboard.json", {"frames": 3})
    desktop = old / "desktop-control"
    _put(desktop / "desktop-control-plugin.json", {"plugin": "desktop-control"})
    for name in SKILLS["computer-use"]:
        _put(desktop / name / "SKILL.md", "legacy Markdown")
    _put(tmp_path / "config/skill-settings.json", {"disabledSkillNames": ["pdf", director.name]})
    _put(tmp_path / "computer-use/settings.json", {"enabled": True, "directory": ""})
    _put(tmp_path / "config/mcp.system.json", {
        "mcpServers": {"playwright": {"command": "/native/Electron", "raccoonEnabledPreference": False}}
    })
    assert migrate_builtins(tmp_path) == []
    assert not old.exists()
    index = tmp_path / "plugins/installed.json"
    records = _get(index)["packages"]
    assert set(records) == set(SKILLS)
    for component, names in SKILLS.items():
        package = tmp_path / "plugins/packages" / component
        assert (package / "data").is_dir()
        root = package / "root"
        manifest = _get(root / "plugin.json")
        assert manifest["$schema"] == PLUGIN_SCHEMA
        assert manifest["name"] == component
        assert manifest["extensions"]["com.raccoon"]["component"] == component
        assert "/native/Electron" not in json.dumps(manifest)
        assert not (root / "mcp.json").exists()
        assert records[component]["source"] == "builtin"
        assert inspect_standard_plugin(root) == records[component]["plan"]
        if component == "browser" and not bundled_browser:
            assert records[component]["plan"]["skills"] == []
            assert not (root / "skills" / browser).exists()
            continue
        for name in names:
            assert (root / "skills" / name / "SKILL.md").is_file()
    assert (tmp_path / "plugins/packages/video/root/skills/hyperframes-video/SKILL.md").read_text() == _guide(video.name, "original")
    assert _get(tmp_path / "plugins/packages/video/root/skills/hyperframes-video-director/references/storyboard.json") == {"frames": 3}
    assert _manage(tmp_path, "video", "status")["archiveVersion"] == "v2"
    assert not _manage(tmp_path, "video", "status")["enabled"]
    assert not _manage(tmp_path, "browser", "status")["enabled"]
    assert _manage(tmp_path, "computer-use", "status")["enabled"]
    # Old client settings may change after migration. Only the catalog decides.
    _put(tmp_path / "config/skill-settings.json", {"disabledSkillNames": []})
    _put(tmp_path / "computer-use/settings.json", {"enabled": False, "directory": ""})
    _put(tmp_path / "config/mcp.system.json", {"mcpServers": {"playwright": {"disabled": False}}})
    assert migrate_builtins(tmp_path) == []
    assert not _manage(tmp_path, "video", "status")["enabled"]
    assert _manage(tmp_path, "computer-use", "sync")["enabled"]
    launch = {"command": "Electron", "args": [], "env": {}}
    assert not _manage(tmp_path, "browser", "sync", launch=launch, available=True)["enabled"]
    assert _get(index)["packages"] == records


def test_removed_builtin_ignores_stale_legacy_copy_and_preserves_data(tmp_path):
    _manage(tmp_path, "video", "install", stage=_stage(tmp_path, "video"))
    data = tmp_path / "plugins/packages/video/data/projects/demo"
    _put(data, "keep")
    _manage(tmp_path, "video", "uninstall", busy=False)
    legacy = tmp_path / "plugins/skills/hyperframes-video"
    _put(legacy / "video-plugin.json", {"plugin": "video", "skill": legacy.name})
    _put(legacy / "SKILL.md", "stale")
    assert migrate_builtins(tmp_path) == []
    assert not _manage(tmp_path, "video", "status")["installed"]
    assert _get(legacy / "SKILL.md") == "stale"
    _manage(tmp_path, "video", "install", stage=_stage(tmp_path, "video"))
    assert _get(data) == "keep"


def test_migration_conflict_does_not_lose_old_files_or_block_other_components(tmp_path):
    user = tmp_path / "plugins/skills/hyperframes-video/SKILL.md"
    _put(user, "foreign")
    _put(tmp_path / "computer-use/settings.json", {"enabled": False, "directory": ""})
    assert migrate_builtins(tmp_path) == [{"id": "video", "reason": "MIGRATION_CONFLICT"}]
    assert _get(user) == "foreign"
    assert _manage(tmp_path, "computer-use", "status")["installed"]


def test_concurrent_startup_uses_same_catalog_without_cross_component_overwrite(tmp_path):
    with ThreadPoolExecutor(max_workers=3) as pool:
        tasks = [
            pool.submit(_manage, tmp_path, "browser", "sync", available=True,
                        launch={"command": "Electron", "args": [], "env": {}}),
            pool.submit(_manage, tmp_path, "computer-use", "sync", driverReady=True),
            pool.submit(_manage, tmp_path, "video", "install", stage=_stage(tmp_path, "video")),
        ]
        assert all(task.result()["installed"] for task in tasks)
    assert set(_get(tmp_path / "plugins/installed.json")["packages"]) == set(SKILLS)


def test_cua_combined_driver_install_rolls_back_bad_record(tmp_path):
    stage = _stage(tmp_path, "computer-use")
    with pytest.raises(ValueError, match="INVALID_ARGUMENT"):
        _manage(tmp_path, "computer-use", "install", stage=stage, driverReady=True, record={})
    assert not (tmp_path / "plugins/packages/computer-use/root").exists()
    assert not _manage(tmp_path, "computer-use", "status")["installed"]


def test_slim_runtime_keeps_capability_until_companion_skills_arrive(tmp_path):
    state = _manage(tmp_path, "computer-use", "install", driverReady=True, bundledSkills=False)
    assert state["installed"] and not state["enabled"] and not state["skills"]
    _manage(tmp_path, "computer-use", "enable")
    result = _manage(tmp_path, "computer-use", "update", stage=_stage(tmp_path, "computer-use"))
    assert result["enabled"]
    assert {s["name"] for s in result["skills"]} == set(SKILLS["computer-use"])


@pytest.mark.parametrize("component", SKILLS)
@pytest.mark.parametrize("missing_part", ["root", "root/plugin.json"])
def test_missing_package_is_repairable_without_touching_shared_data(tmp_path, component, missing_part):
    details = {
        "browser": {"launch": {"command": "Electron", "args": [], "env": {}}, "available": True},
        "video": {"stage": _stage(tmp_path, "video")},
        "computer-use": {"driverReady": True},
    }[component]
    _manage(tmp_path, component, "install", **details)
    package = tmp_path / "plugins/packages" / component
    (package / missing_part).rename(tmp_path / "missing")
    _put(package / "data/user", "keep")
    missing = _manage(tmp_path, component, "status")
    assert not missing["installed"] and missing["reason"] == "PACKAGE_MISSING"
    disabled = _manage(tmp_path, component, "disable")
    assert disabled["state"] == "unavailable" and not disabled["enabled"]
    assert _manage(tmp_path, component, "install", **details)["installed"]
    assert (package / "root/plugin.json").is_file()
    assert _get(package / "data/user") == "keep"
    _put(package / "root/unknown", "user file")
    _manage(tmp_path, component, "uninstall", busy=False)
    assert not (package / "root").exists()
    assert [_get(file) for file in package.glob(".retired-*/unknown")] == ["user file"]
    assert _get(package / "data/user") == "keep"


def test_video_guides_keep_their_contents_and_references(tmp_path):
    source = bundled_resource_dir("skills")
    staging = tmp_path / "plugins/.video-abcdef"
    video, director = SKILLS["video"]
    # Slim distributions install both guides from a downloaded archive.
    if not (source / video).exists() and not (source / director).exists():
        source = tmp_path / "download"
        for name in (video, director):
            _put(source / name / "references/storyboard.json", {"owner": name, "frames": 3})
            (source / name / "SKILL.md").write_text(_guide(name, "See references/storyboard.json"), encoding="utf-8")
    shutil.copytree(source / video, staging / video)
    shutil.copytree(source / director, staging / video / director)
    _put(staging / video / "video-plugin.json", {"plugin": "video", "skill": video})
    result = _manage(tmp_path, "video", "install", stage=staging.name)
    assert result["state"] == "enabled"
    assert {item["name"] for item in result["skills"]} == {video, director}
    for name in (video, director):
        installed = tmp_path / "plugins/packages/video/root/skills" / name
        for file in (source / name).rglob("*"):
            if file.is_file():
                assert (installed / file.relative_to(source / name)).read_bytes() == file.read_bytes()


def test_video_cleanup_failure_preserves_published_install(tmp_path, monkeypatch):
    runtime = tmp_path / "hyperframes-runtime/v1-0123456789abcdef"
    pending = runtime.with_name(runtime.name + ".tmp-123-456")
    _put(runtime / ".provision-complete", {"target": "old"})
    _put(pending / ".provision-complete", {"target": "new"})
    remove = shutil.rmtree

    def busy(path, *args, **kwargs):
        if Path(path).name.startswith(".previous-"):
            raise PermissionError
        return remove(path, *args, **kwargs)

    monkeypatch.setattr(shutil, "rmtree", busy)
    _manage(tmp_path, "video", "install", stage=_stage(tmp_path, "video"), runtimeStage=pending.name)
    assert _get(runtime / ".provision-complete")["target"] == "new"
    assert (tmp_path / "plugins/packages/video/root/skills/hyperframes-video/SKILL.md").is_file()
