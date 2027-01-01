"""The local profile owns install, activation grants, update and withdrawal."""
import json
import os
from pathlib import Path
import shutil
from uuid import UUID

import pytest

from box_agent.plugins import installed


EXAMPLES = Path(__file__).resolve().parents[1] / "examples/standard-plugins"
ECHO = EXAMPLES / "standard-echo"
VIEW = EXAMPLES / "standard-view"


@pytest.fixture
def home(tmp_path):
    # Never use a real profile even for fixtures that import MCP helpers.
    return tmp_path / "profile"


def add(home, source=ECHO, **kwargs):
    digest = installed.preview_install(home, source)["digest"]
    return installed.install(home, source, digest, **kwargs)


def toggle(home, row, enabled):
    return installed.set_enabled(home, row["id"], enabled, row["digest"], activation=row["activation"])


def package(home, row):
    return home / "plugins/packages" / row["id"]


def test_shared_installation_has_one_package_and_each_enable_gets_a_new_grant(home, tmp_path):
    source = shutil.copytree(ECHO, tmp_path / "source")
    assert installed.list_installed(home) == []
    assert not home.exists()
    row = add(home, source)
    assert row["state"] == "installed" and not row["enabled"] and row["activation"] is None
    root = package(home, row) / "root"
    assert (root / "echo_server.py").is_file()
    assert not (home / "standard-plugins").exists()
    shutil.rmtree(source)
    first = toggle(home, row, True)
    assert installed.list_installed(home) == [first]
    assert first["state"] == "enabled" and UUID(first["activation"]).version == 4
    with pytest.raises(ValueError, match="DISABLE_FIRST"):
        installed.uninstall(home, row["id"], row["digest"])
    with pytest.raises(ValueError, match="DISABLE_FIRST"):
        add(home, replace_digest=row["digest"])
    current = toggle(home, toggle(home, first, False), True)
    assert first["activation"] != current["activation"]
    with pytest.raises(ValueError, match="OWNERSHIP_CHANGED"):
        toggle(home, first, False)
    toggle(home, current, False)
    installed.uninstall(home, row["id"], row["digest"])
    assert installed.list_installed(home) == [] and not root.exists()


def test_replacement_and_uninstall_preserve_private_data(home, tmp_path):
    first = add(home)
    package_dir = package(home, first)
    private = package_dir / "data/not-an-installation-file"
    private.write_bytes(b"keep")
    source = shutil.copytree(ECHO, tmp_path / "update")
    (source / "plugin.json").write_text('{"name":"standard-echo","version":"2"}')
    with pytest.raises(ValueError, match="NAME_CONFLICT"):
        add(home, source)
    current = add(home, source, replace_digest=first["digest"])
    assert current["version"] == "2" and not current["enabled"]
    with pytest.raises(ValueError, match="OWNERSHIP_CHANGED"):
        toggle(home, first, True)
    assert private.read_bytes() == b"keep"
    installed.uninstall(home, current["id"], current["digest"])
    assert private.read_bytes() == b"keep"
    assert list(package_dir.iterdir()) == [private.parent]


def test_limited_install_never_recovers_excluded_servers_or_unbound_views(home):
    limited = add(home, VIEW, servers=[])
    assert limited["limited"] and not limited["plan"]["mcpServers"]
    assert all(slot["type"] != "aux_pane" for slot in limited["plan"]["slots"])
    active = toggle(home, limited, True)
    assert installed.list_installed(home) == [active]
    assert active["plan"] == limited["plan"]
    with pytest.raises(ValueError, match="INVALID_ARGUMENT"):
        add(home, ECHO, servers=["other"])


def test_preview_binds_install_but_enabling_uses_registered_grant(home, tmp_path):
    source = shutil.copytree(ECHO, tmp_path / "source")
    digest = installed.preview_install(home, source)["digest"]
    (source / "echo_server.py").write_text("raise RuntimeError()")
    with pytest.raises(ValueError, match="OWNERSHIP_CHANGED"):
        installed.install(home, source, digest)
    assert installed.list_installed(home) == []
    row = add(home, source)
    script = package(home, row) / "root/echo_server.py"
    script.write_bytes(b"local edit")
    active = toggle(home, row, True)
    copy = tmp_path / "launch"
    assert installed.snapshot_extension(home, row["id"], active["activation"], copy) == row["plan"]
    assert (copy / "echo_server.py").read_bytes() == b"local edit"


def test_upgrade_keeps_installed_permissions_without_reinspecting_files(home, monkeypatch, tmp_path):
    row = add(home, VIEW, servers=[])

    def unexpected(*args):
        pytest.fail("reading or enabling an installation must not scan or reinterpret the package")

    monkeypatch.setattr(installed, "_snapshot", unexpected)
    monkeypatch.setattr(installed, "_inspect", unexpected)
    active = toggle(home, row, True)
    assert installed.list_installed(home) == [active]
    assert active["plan"] == row["plan"] and not active["plan"]["mcpServers"]
    assert installed.snapshot_extension(home, row["id"], active["activation"], tmp_path / "copy") == row["plan"]


def test_lost_directory_does_not_trap_user_or_break_other_plugins(home):
    missing = toggle(home, add(home), True)
    healthy = toggle(home, add(home, VIEW), True)
    shutil.rmtree(package(home, missing))
    broken, other = installed.list_installed(home)
    assert broken["enabled"] and broken["reason"] == "PACKAGE_MISSING" and healthy == other
    disabled = toggle(home, broken, False)
    assert not disabled["enabled"]
    repaired = add(home, replace_digest=disabled["digest"])
    assert repaired["state"] == "installed" and not repaired["enabled"]
    shutil.rmtree(package(home, repaired))
    installed.uninstall(home, repaired["id"], repaired["digest"])
    assert installed.list_installed(home) == [healthy]


def test_legacy_missing_record_grants_nothing_and_can_be_removed(home):
    preview = installed.preview_install(home, ECHO)
    missing = installed.record_missing(home, **preview)
    assert missing["state"] == "unavailable" and missing["reason"] == "PACKAGE_MISSING"
    assert not missing["plan"]["mcpServers"] and not missing["plan"]["skills"]
    with pytest.raises(ValueError, match="PACKAGE_MISSING"):
        toggle(home, missing, True)
    installed.uninstall(home, missing["id"], missing["digest"])
    assert installed.list_installed(home) == []


def test_local_edits_stay_enabled_and_survive_removal(home):
    active = toggle(home, add(home), True)
    directory = package(home, active)
    original = directory / "root/echo_server.py"
    original.write_bytes(b"?" * original.stat().st_size)
    assert installed.list_installed(home) == [active]
    toggle(home, active, False)
    installed.uninstall(home, active["id"], active["digest"])
    saved, = directory.glob(".retired-*/echo_server.py")
    assert saved.read_bytes().startswith(b"?")
    assert add(home)["state"] == "installed"


def test_replacement_rollback_if_index_write_fails(home, tmp_path, monkeypatch):
    original = add(home)
    original_bytes = (package(home, original) / "root/plugin.json").read_bytes()
    original_registry = (home / "plugins/installed.json").read_bytes()
    update = shutil.copytree(ECHO, tmp_path / "update")
    (update / "plugin.json").write_text('{"name":"standard-echo","version":"2"}')

    def fail(*_):
        raise OSError("full")

    monkeypatch.setattr(installed, "_save", fail)
    with pytest.raises(OSError, match="full"):
        add(home, update, replace_digest=original["digest"])
    with pytest.raises(OSError, match="full"):
        installed.uninstall(home, original["id"], original["digest"])
    assert installed.list_installed(home) == [original]
    assert (package(home, original) / "root/plugin.json").read_bytes() == original_bytes
    assert (home / "plugins/installed.json").read_bytes() == original_registry


def test_active_names_are_reserved_and_busy_writes_are_not_replayed(home, tmp_path):
    current = toggle(home, add(home), True)
    second = shutil.copytree(ECHO, tmp_path / "other")
    (second / "plugin.json").write_text('{"name":"other","version":"1"}')
    with pytest.raises(ValueError, match="NAME_CONFLICT"):
        add(home, second)
    with installed.catalog_lock(home), pytest.raises(ValueError, match="RESOURCES_PENDING"):
        toggle(home, current, False)
    assert installed.list_installed(home) == [current]


def test_unsafe_package_paths_and_profile_recursion_are_rejected(home, tmp_path):
    source = shutil.copytree(ECHO, tmp_path / "source")
    os.link(source / "echo_server.py", source / "hard-link")
    with pytest.raises(ValueError, match="INVALID_PACKAGE"):
        installed.preview_install(home, source)
    for path in (tmp_path, home, home / "plugins"):
        with pytest.raises(ValueError, match="INVALID_PACKAGE"):
            installed.preview_install(home, path)
    with pytest.raises(ValueError, match="INVALID_ARGUMENT"):
        installed.uninstall(home, "../outside", "0" * 64)


def test_linked_directories_cannot_load_or_receive_packages(home, tmp_path):
    active = toggle(home, add(home), True)
    directory = package(home, active)
    outside = directory.rename(tmp_path / "outside")
    try:
        directory.symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("Directory symlinks unavailable")
    broken, = installed.list_installed(home)
    assert broken["reason"] == "PACKAGE_CHANGED"
    toggle(home, broken, False)
    installed.uninstall(home, active["id"], active["digest"])
    with pytest.raises(ValueError, match="OWNERSHIP_CHANGED"):
        add(home)
    assert (outside / "root/echo_server.py").is_file()


def test_catalog_ignores_path_timestamp_but_rejects_replacement(home, monkeypatch):
    row = add(home)
    path = home / "plugins/installed.json"
    original = Path.lstat
    info = path.lstat()

    class CatalogStat:
        st_ctime_ns = info.st_ctime_ns + 1
        st_mtime_ns = info.st_mtime_ns + 1

        def __getattr__(self, name):
            return getattr(info, name)

    monkeypatch.setattr(Path, "lstat", lambda target: CatalogStat() if target == path else original(target))
    assert installed.list_installed(home) == [row]
    with pytest.raises(ValueError, match="OWNERSHIP_CHANGED"):
        installed._read(path, installed._stamp(path.lstat()))
    CatalogStat.st_ino = info.st_ino + 1
    with pytest.raises(ValueError, match="OWNERSHIP_CHANGED"):
        installed.list_installed(home)


@pytest.mark.parametrize("kind", ["hardlink", "oversize"])
def test_catalog_rejects_unsafe_file_and_recovers(home, kind):
    row = add(home)
    path = home / "plugins/installed.json"
    original = path.read_bytes()
    if kind == "hardlink":
        link = path.with_suffix(".link")
        link.hardlink_to(path)
    else:
        path.write_bytes(original.ljust(installed._MAX_INDEX + 1))
    with pytest.raises(ValueError, match="OWNERSHIP_CHANGED"):
        installed.list_installed(home)
    if kind == "hardlink":
        link.unlink()
    else:
        path.write_bytes(original)
    assert installed.list_installed(home) == [row]


def test_catalog_damage_is_not_an_empty_install_or_silent_grant(home):
    row = add(home)
    path = home / "plugins/installed.json"
    path.write_text("{")
    with pytest.raises(ValueError, match="OWNERSHIP_CHANGED"):
        installed.list_installed(home)
    with pytest.raises(ValueError, match="OWNERSHIP_CHANGED"):
        installed.uninstall(home, row["id"], row["digest"])
    assert path.read_text() == "{"


def test_data_cwd_is_prepared_only_when_enabled(home, tmp_path):
    source = tmp_path / "demo"
    source.mkdir()
    (source / "plugin.json").write_text(json.dumps({
        "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
        "name": "demo", "version": "1",
    }))
    (source / "mcp.json").write_text(json.dumps({
        "$schema": "https://agent-plugins.org/schemas/1.0.0/mcp.schema.json",
        "mcpServers": {"demo": {"command": "python", "type": "stdio", "cwd": "${PLUGIN_DATA}/nested"}},
    }))
    row = add(home, source)
    cwd = package(home, row) / "data/nested"
    assert not cwd.exists()
    toggle(home, row, True)
    assert cwd.is_dir()


def test_same_version_replacement_cannot_reuse_approval_for_other_servers(home):
    from box_agent.plugins.management import catalog, manage

    partial = add(home, servers=[])
    ticket = catalog(home)[0]["digest"]
    full = add(home, replace_digest=partial["digest"])
    assert partial["digest"] == full["digest"]
    assert catalog(home)[0]["digest"] != ticket
    for action in ["setEnabled", "uninstall"]:
        with pytest.raises(ValueError, match="OWNERSHIP_CHANGED"):
            manage(home, {"id": partial["id"], "action": action, "enabled": True, "digest": ticket, "confirmed": True})
    # Recheck the selection inside the writer lock, even if it changed while confirming.
    with pytest.raises(ValueError, match="OWNERSHIP_CHANGED"):
        installed.set_enabled(home, full["id"], True, full["digest"], expected_plan=partial["plan"])
    with pytest.raises(ValueError, match="OWNERSHIP_CHANGED"):
        installed.uninstall(home, full["id"], full["digest"], expected_plan=partial["plan"])
    with pytest.raises(ValueError, match="OWNERSHIP_CHANGED"):
        add(home, replace_digest=full["digest"], expected_plan=partial["plan"])
    assert installed.list_installed(home) == [full]


def test_malformed_entry_cannot_publish_foreign_resources_or_hide_healthy_package(home):
    from box_agent.plugins.management import catalog

    broken = toggle(home, add(home), True)
    healthy = toggle(home, add(home, VIEW), True)
    registry = home / "plugins/installed.json"
    doc = json.loads(registry.read_text())
    doc["packages"][broken["id"]]["plan"]["id"] = healthy["id"]
    registry.write_text(json.dumps(doc))
    first, second = catalog(home)
    assert first["state"] == "unavailable" and first["skills"] == [] and first["servers"] == []
    assert second["state"] == "enabled" and second["id"] == healthy["id"]


def test_install_rollback_if_publishing_the_new_directory_fails(home, monkeypatch):
    first = add(home)
    rename = Path.rename

    def fail_publish(source, destination):
        if source.parent.name.startswith(".install-"):
            raise OSError("busy")
        return rename(source, destination)

    monkeypatch.setattr(Path, "rename", fail_publish)
    with pytest.raises(OSError, match="busy"):
        add(home, servers=[], replace_digest=first["digest"])
    assert installed.list_installed(home) == [first]
    assert (package(home, first) / "root/plugin.json").is_file()


def test_abrupt_exit_before_publish_leaves_repairable_listing(home):
    import subprocess
    import sys

    digest = installed.preview_install(home, ECHO)["digest"]
    script = """
import os
from pathlib import Path
import sys
from box_agent.plugins import installed

rename = Path.rename

def interrupt_publish(path, target):
    if path.parent.name.startswith('.install-'):
        os._exit(91)
    return rename(path, target)

Path.rename = interrupt_publish
installed.install(Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3])
"""
    child = subprocess.run([sys.executable, "-c", script, str(home), str(ECHO), digest],
                           cwd=EXAMPLES.parents[1], timeout=20)
    assert child.returncode == 91
    broken, = installed.list_installed(home)
    assert not broken["enabled"] and broken["reason"] == "PACKAGE_MISSING"
    assert add(home, replace_digest=broken["digest"])["state"] == "installed"


def native_stage(home, name, version="1"):
    stage = home / "plugins" / f".builtin-{version}" / "root"
    stage.mkdir(parents=True)
    (stage / "plugin.json").write_text(json.dumps({
        "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
        "name": name, "version": version, "extensions": {"com.raccoon": {"component": name}},
    }))
    return {"stage": stage, "plan": installed.inspect_standard_plugin(stage)}


@pytest.mark.parametrize("name", ["browser", "video", "computer-use"])
def test_builtin_and_extension_share_catalog_grants_and_withdrawal(home, name):
    extension = toggle(home, add(home), True)
    assert extension["source"] == "extension" and installed.builtin_state(home, name) is None
    with installed.builtin_change(home, name, **native_stage(home, name), enabled=True, receipt="") as native:
        assert native["source"] == "builtin" and native["state"] == "enabled"
        with pytest.raises(ValueError, match="RESOURCES_PENDING"):
            toggle(home, extension, False)
    assert installed.list_installed(home) == [extension, native]
    assert installed.list_builtins(home) == [native]
    doc = json.loads((home / "plugins/installed.json").read_text())
    assert set(doc["packages"]) == {"standard-echo", name}
    with installed.builtin_change(home, name, enabled=False) as disabled:
        assert not disabled["enabled"]
    with installed.builtin_change(home, name, enabled=True) as again:
        assert again["activation"] != native["activation"]
    with installed.builtin_change(home, name, remove=True):
        pass
    assert installed.builtin_state(home, name)["removed"]
    assert installed.list_installed(home) == [extension] and not installed.list_builtins(home)
    assert not (package(home, native) / "root").exists()
    with pytest.raises(ValueError, match="OWNERSHIP_CHANGED"):
        with installed.builtin_change(home, name, receipt="", **native_stage(home, name, "2")):
            pytest.fail("startup must not silently reverse removal")


def test_native_grants_only_come_from_trusted_adapter(home, tmp_path):
    with installed.builtin_change(home, "browser", **native_stage(home, "browser")) as row:
        pass
    for name in ("browser", "VIDEO", "computer-use"):
        source = shutil.copytree(ECHO, tmp_path / name)
        (source / "plugin.json").write_text(json.dumps({"name": name, "version": "1"}))
        with pytest.raises(ValueError, match="NAME_CONFLICT"):
            installed.preview_install(home, source)
    with pytest.raises(ValueError, match="NAME_CONFLICT"):
        toggle(home, row, True)
    with pytest.raises(ValueError, match="NAME_CONFLICT"):
        installed.uninstall(home, "browser", row["digest"])
    with pytest.raises(ValueError, match="INVALID_ARGUMENT"):
        with installed.builtin_change(home, "foreign", **native_stage(home, "foreign", "2")):
            pytest.fail("unknown native adapter")
    forged = shutil.copytree(ECHO, tmp_path / "forged")
    (forged / "plugin.json").write_text(json.dumps({
        "name": "unrelated", "version": "1", "extensions": {"com.raccoon": {"component": "browser"}},
    }))
    assert toggle(home, add(home, forged), True)["source"] == "extension"
    assert installed.list_builtins(home) == [row]


def test_builtin_rollback_and_foreign_file_preservation(home, monkeypatch):
    first = native_stage(home, "video")
    with installed.builtin_change(home, "video", **first, enabled=True) as original:
        pass
    root = package(home, original) / "root"
    saved = root.with_name("data") / "movie"
    saved.write_text("keep")
    update = native_stage(home, "video", "2")
    backup = update["stage"].with_name("previous")
    with pytest.raises(OSError, match="adapter"):
        with installed.builtin_change(home, "video", **update, backup=backup) as candidate:
            assert candidate["enabled"] and candidate["version"] == "2"
            raise OSError("adapter")
    assert installed.builtin_state(home, "video") == original
    assert json.loads((root / "plugin.json").read_text())["version"] == "1"
    assert update["stage"].is_dir() and not backup.exists()
    with installed.builtin_change(home, "video", **update, backup=backup) as current:
        assert current["enabled"]
    with pytest.raises(ValueError, match="OWNERSHIP_CHANGED"):
        with installed.builtin_change(home, "video", stage=backup, plan=first["plan"], receipt=original["digest"]):
            pytest.fail("stale rollback")
    with installed.builtin_change(home, "video", stage=backup, plan=first["plan"], receipt=current["digest"]) as row:
        assert row["version"] == "1" and row["enabled"]
    # External contents must survive uninstall; native code never has a startup hash gate.
    (root / "new-file").write_text("local edits")
    monkeypatch.setattr(installed, "_tree", lambda *_: pytest.fail("unexpected builtin content hash"))
    assert installed.builtin_state(home, "video") == row
    replacement = native_stage(home, "video", "3")
    with pytest.raises(ValueError, match="OWNERSHIP_CHANGED"):
        with installed.builtin_change(home, "video", **replacement, backup=replacement["stage"].with_name("previous")):
            pytest.fail("modified files cannot be handed to the updater for automatic deletion")
    assert (root / "new-file").read_text() == "local edits"
    with installed.builtin_change(home, "video", remove=True):
        pass
    assert saved.read_text() == "keep"
    assert next(root.parent.glob(".retired-*/new-file")).read_text() == "local edits"


def test_upgrade_old_registry_preserves_activation_data_and_partial_authorization(home):
    root = home / "plugins/packages/standard-view/root"
    shutil.copytree(VIEW, root)
    data = root.with_name("data")
    data.mkdir()
    (data / "items").write_text("private")
    source = installed.preview_install(home, VIEW)
    activation = "fa54a07e-f1f9-4482-9504-0293bc4fb39b"
    old = {"plan": installed._restrict(source["plan"], []), "digest": source["digest"],
           "activation": activation, "limited": True}
    (home / "plugins/installed.json").write_text(json.dumps({"version": 1, "packages": {"standard-view": old}}))
    before, = installed.list_installed(home)
    assert before["source"] == "extension" and before["state"] == "enabled"
    assert installed.upgrade_installed(home) == ["standard-view"]
    assert not installed.upgrade_installed(home)
    after, = installed.list_installed(home)
    assert after["activation"] == activation and after["enabled"] and after["limited"]
    assert after["plan"]["mcpServers"] == {} and after["plan"]["slots"] == old["plan"]["slots"]
    assert json.loads((root / "plugin.json").read_text())["$schema"].endswith("1.0.0/plugin.schema.json")
    assert (root / "mcp.json").exists() and not (root / ".mcp.json").exists()
    assert (data / "items").read_text() == "private"


def test_preview_checks_conversion_without_changing_user_files(home, tmp_path):
    source = tmp_path / "plugin"
    skill = source / "skills/old/SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("---\nname: Upper_Name\ndescription: Test skill\n---\nOriginal\n")
    (source / "plugin.json").write_text('{"name":"plugin","version":"1"}')
    with pytest.raises(ValueError, match="CAPABILITY_UNAVAILABLE"):
        installed.preview_install(home, source)
    assert skill.read_text().endswith("Original\n") and not installed.list_installed(home)


def test_failed_publication_of_enabled_update_restores_old_grant_and_files(home, monkeypatch):
    with installed.builtin_change(home, "video", **native_stage(home, "video"), enabled=True) as previous:
        pass
    registry = home / "plugins/installed.json"
    before = registry.read_bytes()
    save = installed._save
    update = native_stage(home, "video", "2")

    def fail_on_activation(profile, rows):
        entry = rows["video"]
        if entry["activation"] and entry["plan"]["version"] == "2":
            pending, = installed.list_builtins(profile)
            assert not pending["enabled"] and pending["version"] == "2"
            raise OSError("full")
        save(profile, rows)

    monkeypatch.setattr(installed, "_save", fail_on_activation)
    with pytest.raises(OSError, match="full"):
        with installed.builtin_change(home, "video", **update):
            pytest.fail("cannot start a native adapter without publishing its grant")
    assert installed.list_builtins(home) == [previous] and registry.read_bytes() == before
    assert json.loads((package(home, previous) / "root/plugin.json").read_text())["version"] == "1"
    assert (update["stage"] / "plugin.json").is_file()


def test_upgrade_does_not_approve_changed_files_or_block_other_packages(home):
    records = {}
    for source in (ECHO, VIEW):
        root = home / "plugins/packages" / source.name / "root"
        shutil.copytree(source, root)
        root.with_name("data").mkdir()
        records[source.name] = {**installed.preview_install(home, source), "limited": False, "activation": None}
    corrupt = home / "plugins/packages/standard-echo/root/echo_server.py"
    corrupt.write_text("changed before upgrade")
    registry = home / "plugins/installed.json"
    registry.write_text(json.dumps({"version": 1, "packages": records}))

    assert installed.upgrade_installed(home) == ["standard-view"]
    assert json.loads(registry.read_text())["packages"]["standard-echo"] == records["standard-echo"]
    assert corrupt.read_text() == "changed before upgrade"
    edited, healthy = installed.list_installed(home)
    assert toggle(home, edited, True)["enabled"]
    assert toggle(home, healthy, True)["enabled"]
