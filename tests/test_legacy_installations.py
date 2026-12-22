"""Upgrade the local desktop catalog, without ever touching the real desktop profile."""
from __future__ import annotations

import json
from pathlib import Path
import shutil
from uuid import uuid4

import pytest

from box_agent.plugins import installed
from box_agent.plugins.legacy_installations import migrate_legacy


@pytest.fixture
def profile(tmp_path: Path) -> tuple[Path, Path]:
    root = tmp_path.resolve()
    return root / "agent", root / "user-data" / "standard-plugins"


def save(scope: Path, *rows: dict):
    (scope / "ledger.json").write_text(json.dumps(rows), encoding="utf-8")


def entry(home: Path, scope: Path, name: str, *, active=False, limited=False) -> dict:
    slot = f"p-{uuid4().hex[:6]}"
    root = scope / slot / "root"
    root.mkdir(parents=True)
    data = root.with_name("data")
    data.mkdir()
    (data / "notes").write_text("account-private", encoding="utf-8")
    slot_decl = {"type": "aux_pane", "title": "Show", "tool": "show"}
    manifest = {"name": name, "version": "1.0", "extensions": {"com.raccoon": {"slots": [slot_decl]}},
                "mcpServers": {name: {"command": "python"}, "skipped": {"command": "skip"}}}
    (root / "plugin.json").write_text(json.dumps(manifest), encoding="utf-8")
    row = {**installed.preview_install(home, root), "slot": slot,
           "phase": "active" if active else "installed"}
    if active:
        row["receipt"] = {"activation": str(uuid4()), "digest": "a" * 64, "identity": 2}
    if limited:
        row["limited"] = True
        del row["plan"]["mcpServers"]["skipped"]
        row["plan"]["slots"] = []
    else:
        row["slotsWithAuxPane"] = row["plan"].pop("slots")
    return row


def test_local_scope_migrates_all_siblings_without_private_data_or_grants(profile):
    home, legacy = profile
    scope = legacy / ("a" * 32)
    local = entry(home, scope, "local", active=True)
    partial = entry(home, scope, "partial", limited=True)
    missing = entry(home, scope, "gone", active=True)
    shutil.rmtree(scope / missing["slot"])
    save(scope, local, partial, missing)
    before = {p: p.read_bytes() for p in legacy.rglob("*") if p.is_file()}

    assert migrate_legacy(home, legacy) == []
    rows = {row["id"]: row for row in installed.list_installed(home)}
    assert rows.keys() == {"local", "partial", "gone"}
    assert all(not row["enabled"] and row["activation"] is None for row in rows.values())
    assert rows["local"]["state"] == "installed"
    assert rows["local"]["plan"]["slots"] == local["slotsWithAuxPane"]
    # The portable MCP file declares the transport explicitly. No omitted server returns.
    assert rows["partial"]["plan"] == {
        **partial["plan"], "mcpServers": {"partial": {"type": "stdio", "command": "python"}},
    }
    assert rows["partial"]["limited"] is True
    assert rows["gone"]["reason"] == "PACKAGE_MISSING"
    assert rows["gone"]["plan"]["mcpServers"] == {}
    assert {p: p.read_bytes() for p in legacy.rglob("*") if p.is_file()} == before
    assert not list(home.rglob("notes"))
    assert local["receipt"]["activation"] not in (home / "plugins/installed.json").read_text()

    for row in rows.values():
        installed.uninstall(home, row["id"], row["digest"])
    assert migrate_legacy(home, legacy, local_scope=scope.name) == []
    assert not installed.list_installed(home)


def test_pending_local_scopes_are_not_mistaken_for_cloud_or_scanned_twice(profile, monkeypatch):
    home, legacy = profile
    first, second, remote = [legacy / (letter * 32) for letter in "abc"]
    save(first, entry(home, first, "one"))
    save(second, entry(home, second, "two"))
    cloud = entry(home, remote, "cloud")
    cloud.update(phase="active", receipt={"activation": str(uuid4()), "principal": "cloud", "files": []})
    save(remote, cloud, entry(home, remote, "sibling"))
    assert migrate_legacy(home, legacy) == []
    assert not installed.list_installed(home)
    # A known local scope can be presented after login. The catalog itself is shared.
    assert migrate_legacy(home, legacy, local_scope=first.name) == []
    assert migrate_legacy(home, legacy, local_scope=remote.name) == []
    assert [r["id"] for r in installed.list_installed(home)] == ["one"]
    assert migrate_legacy(home, legacy, local_scope=second.name) == []
    assert {r["id"] for r in installed.list_installed(home)} == {"one", "two"}
    monkeypatch.setattr(Path, "iterdir", lambda *_: pytest.fail("legacy directory scanned twice"))
    assert migrate_legacy(home, legacy, local_scope=first.name) == []


def test_case_insensitive_collision_never_overwrites_or_chooses_an_owner(profile):
    home, legacy = profile
    one, two = legacy / ("a" * 32), legacy / ("b" * 32)
    existing = entry(home, one, "keep")
    installed.install(home, one / existing["slot"] / "root", existing["digest"])
    save(one, existing, entry(home, one, "conflict", active=True))
    save(two, entry(home, two, "Conflict", active=True))
    result = migrate_legacy(home, legacy)
    assert len(result) == 1 and result[0]["id"].lower() == "conflict"
    assert result[0]["reason"] == "MIGRATION_CONFLICT"
    assert result == migrate_legacy(home, legacy)
    assert [r["id"] for r in installed.list_installed(home)] == ["keep"]


def test_legacy_path_and_plan_tampering_cannot_admit_plugins_or_block_neighbors(profile):
    home, legacy = profile
    scope = legacy / ("a" * 32)
    good = entry(home, scope, "good", active=True)
    escaped = entry(home, scope, "escaped")
    escaped["slot"] = "../" + escaped["slot"]
    edited = entry(home, scope, "edited")
    (scope / edited["slot"] / "root" / "notes").write_text("changed")
    liar = entry(home, scope, "claimed")
    liar["plan"]["id"] = "liar"
    save(scope, escaped, edited, liar, good)
    conflicts = migrate_legacy(home, legacy)
    assert {c["id"] for c in conflicts} == {"escaped", "edited", "liar"}
    assert all(c["reason"] == "MIGRATION_CONFLICT" for c in conflicts)
    assert [r["id"] for r in installed.list_installed(home)] == ["good"]


def test_no_ledger_links_and_no_external_directory_import(profile):
    home, legacy = profile
    outside = home.parent / "outside"
    save(outside, entry(home, outside, "outside", active=True))
    legacy.mkdir(parents=True)
    try:
        (legacy / ("a" * 32)).symlink_to(outside, target_is_directory=True)
        folder = legacy / ("b" * 32)
        folder.mkdir()
        (folder / "ledger.json").symlink_to(outside / "ledger.json")
    except OSError:
        pytest.skip("Links unavailable")
    assert migrate_legacy(home, legacy, local_scope="../outside") == []
    assert not installed.list_installed(home)


def test_later_login_cannot_resurrect_previously_removed_id(profile):
    home, legacy = profile
    first, deferred = legacy / ("a" * 32), legacy / ("b" * 32)
    save(first, entry(home, first, "demo", active=True))
    save(deferred, entry(home, deferred, "Demo"), entry(home, deferred, "other"))
    assert migrate_legacy(home, legacy) == []
    row, = installed.list_installed(home)
    installed.uninstall(home, row["id"], row["digest"])
    assert migrate_legacy(home, legacy, local_scope=deferred.name) == []
    assert [r["id"] for r in installed.list_installed(home)] == ["other"]


def test_damaged_migration_marker_neither_reinstalls_nor_blocks_the_catalog(profile):
    from box_agent.plugins.management import manage

    home, legacy = profile
    scope = legacy / ("a" * 32)
    save(scope, entry(home, scope, "obsolete", active=True), entry(home, scope, "keep"))
    assert migrate_legacy(home, legacy) == []
    old = next(r for r in installed.list_installed(home) if r["id"] == "obsolete")
    installed.uninstall(home, old["id"], old["digest"])
    marker = home / "plugins" / "legacy-import.json"
    marker.write_text("broken", encoding="utf-8")
    result = manage(home, {"action": "list", "userData": str(legacy.parent)})
    assert [r["id"] for r in result["items"]] == ["keep"]
    assert marker.read_text(encoding="utf-8") == "broken"


def test_retry_unreadable_ledger_after_recovery(profile, monkeypatch):
    from box_agent.plugins import legacy_installations as legacy_io

    home, legacy = profile
    scope = legacy / ("a" * 32)
    save(scope, entry(home, scope, "local", active=True))
    read = legacy_io._read_json

    def busy(path):
        if path == scope / "ledger.json":
            raise PermissionError
        return read(path)

    with monkeypatch.context() as patch:
        patch.setattr(legacy_io, "_read_json", busy)
        migrate_legacy(home, legacy)
        assert not installed.list_installed(home)
    migrate_legacy(home, legacy)
    assert [row["id"] for row in installed.list_installed(home)] == ["local"]
