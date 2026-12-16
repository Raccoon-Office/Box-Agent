import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
import tarfile

import pytest

from box_agent.plugins.cua import pinned_release as release
from box_agent.plugins.cua.config import CuaConfig, CuaRuntimeConfig
from box_agent.plugins.cua.ready_tool import CuaService, create_cua_service


def test_driver_builder_hash_and_toml_support_python310(tmp_path, monkeypatch):
    import hashlib
    import runpy

    builder = runpy.run_path(str(Path(__file__).resolve().parents[1] / "scripts/build_cua_driver.py"))
    monkeypatch.delattr(hashlib, "file_digest", raising=False)
    source = tmp_path / "source"
    source.write_bytes(b"driver-build-fixture")
    assert builder["sha256"](source) == hashlib.sha256(source.read_bytes()).hexdigest()
    version = builder["tomllib"].loads('[workspace.package]\nversion = "0.38.0"\n')
    assert version["workspace"]["package"]["version"] == "0.38.0"


@pytest.fixture
def package(tmp_path, monkeypatch):
    monkeypatch.setattr("sys.platform", "darwin")
    monkeypatch.setattr("platform.machine", lambda: "arm64")
    root = tmp_path / "installed"
    monkeypatch.setenv("RACCOON_CUA_RESOURCE_DIR", str(root))
    driver = tmp_path / "payload/CuaDriver.app/Contents/MacOS/cua-driver"
    driver.parent.mkdir(parents=True)
    driver.write_bytes(b"local driver fixture")
    archive = tmp_path / "driver.tar.gz"
    with tarfile.open(archive, "w:gz") as contents:
        contents.add(driver.parents[2], arcname="CuaDriver.app")
    receipt = dict(schema_version=1, source_commit="80bcb2048fb81e9be88cd5fd79050bc59d92b553", version="0.38.0",
                   platform="darwin-arm64", signing="adhoc-development",
                   executable_sha256=release.digest(driver), archive_sha256=release.digest(archive),
                   size_bytes=archive.stat().st_size)
    manifest = tmp_path / "driver-release.json"
    manifest.write_text(json.dumps(receipt))
    monkeypatch.setattr(release.subprocess, "run", Mock())
    return archive, manifest, root


def test_local_install_has_separate_pointer_and_detects_corruption(package):
    archive, manifest, root = package
    root.mkdir()
    old = root / "current.json"
    old.write_text('{"directory":"old-official"}')
    driver = release.install_release(archive, manifest, allow_development=True)
    assert release.installed_pinned_driver() == str(driver)
    assert json.loads(old.read_text())["directory"] == "old-official"
    release.subprocess.run.assert_called_once()
    driver.write_bytes(b"corrupted")
    assert release.installed_pinned_driver() is None


@pytest.mark.parametrize("source_commit", [None, "85e2b1318bd77ccf3cfa88ccdf875a4bb7eaed19"])
@pytest.mark.parametrize("version", ["0.28.2", "0.38.0", "1.0.0"])
def test_local_release_does_not_bind_source_or_receipt_version(package, source_commit, version):
    archive, manifest, root = package
    receipt = json.loads(manifest.read_text())
    receipt.pop("source_commit")
    receipt["version"] = version
    if source_commit is not None:
        receipt["source_commit"] = source_commit
    manifest.write_text(json.dumps(receipt))
    driver = release.install_release(archive, manifest, allow_development=True)
    assert release.installed_pinned_driver() == str(driver)
    stored = json.loads((driver.parents[3] / "driver-release.json").read_text())
    assert stored.get("source_commit") == source_commit
    assert stored["version"] == version


@pytest.mark.asyncio
@pytest.mark.parametrize("require_pinned", [None, False, True])
async def test_repl_readiness_needs_no_source_version_or_binary_metadata(monkeypatch, require_pinned):
    from box_agent.plugins.cua import driver as adapter_module

    service = CuaService(CuaConfig(runtime=CuaRuntimeConfig(
        enabled=True, mode="external", driver_path="/host/old-driver", endpoint="/host/socket")))
    monkeypatch.setattr(adapter_module, "sys", SimpleNamespace(platform="darwin"))
    commands = []

    async def command(*args):
        commands.append(args)
        if args[1] == "status":
            return 0, "running"
        assert args[1:3] == ("call", "check_permissions")
        assert json.loads(args[3]) == {"prompt": False}
        return 0, json.dumps({"accessibility": True, "screen_recording": True})

    monkeypatch.setattr(adapter_module, "command", command)
    service.manager._start = AsyncMock()
    try:
        await service.prepare(**({} if require_pinned is None else {"require_pinned": require_pinned}))
        assert [args[1] for args in commands] == ["status", "call"]
        assert all(args[-1] == "/host/socket" for args in commands)
        service.manager._start.assert_not_awaited()
    finally:
        await service.close()


@pytest.mark.parametrize("field,value,error", [
    ("schema_version", 2, "Unsupported Driver release manifest"),
    ("archive_sha256", "0" * 64, "archive SHA-256"),
    ("executable_sha256", "0" * 64, "executable SHA-256"),
    ("platform", "linux-arm64", "macOS ARM64"),
])
def test_bad_release_preserves_existing_pointer(package, field, value, error):
    archive, manifest, root = package
    root.mkdir()
    pointer = root / "current-repl.json"
    pointer.write_text("old pointer")
    receipt = json.loads(manifest.read_text())
    receipt[field] = value
    manifest.write_text(json.dumps(receipt))
    with pytest.raises(ValueError, match=error):
        release.install_release(archive, manifest, allow_development=True)
    assert pointer.read_text() == "old pointer"


def test_development_signature_requires_explicit_opt_in(package):
    archive, manifest, root = package
    with pytest.raises(ValueError, match="explicit"):
        release.install_release(archive, manifest)
    assert not root.exists()


def test_nondevelopment_release_retains_gatekeeper_verification(package, monkeypatch):
    archive, manifest, root = package
    receipt = json.loads(manifest.read_text())
    receipt["signing"] = "certificate"
    manifest.write_text(json.dumps(receipt))
    verify = Mock(side_effect=ValueError("Gatekeeper rejected"))
    monkeypatch.setattr(release, "verify", verify)
    with pytest.raises(ValueError, match="Gatekeeper"):
        release.install_release(archive, manifest, allow_development=True)
    verify.assert_called_once()
    assert not (root / "current-repl.json").exists()


@pytest.mark.asyncio
async def test_missing_install_returns_guidance_without_starting_daemon(monkeypatch):
    monkeypatch.setattr(release, "installed_pinned_driver", lambda: None)
    monkeypatch.setattr("box_agent.plugins.cua.ready_tool.installed_driver", lambda: None)
    service = CuaService(CuaConfig(runtime=CuaRuntimeConfig(enabled=True)))
    service.adapter.ready = AsyncMock()
    service.manager._start = AsyncMock()
    try:
        with pytest.raises(RuntimeError, match="Install and configure"):
            await service.prepare()
        service.adapter.ready.assert_not_awaited()
        service.manager._start.assert_not_awaited()
    finally:
        await service.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", ["accessibility", "screen_recording"])
async def test_repl_still_reports_missing_system_permissions(monkeypatch, missing):
    from box_agent.plugins.cua import driver as adapter_module

    service = CuaService(CuaConfig(runtime=CuaRuntimeConfig(
        enabled=True, mode="external", driver_path="/host/old-driver", endpoint="/host/socket")))
    monkeypatch.setattr(adapter_module, "sys", SimpleNamespace(platform="darwin"))

    async def command(*args):
        if args[1] == "status":
            return 0, "running"
        assert args[1:3] == ("call", "check_permissions")
        permissions = {"accessibility": True, "screen_recording": True}
        permissions[missing] = False
        return 0, json.dumps(permissions)

    monkeypatch.setattr(adapter_module, "command", command)
    service.manager._start = AsyncMock()
    try:
        with pytest.raises(RuntimeError, match="Accessibility and Screen Recording"):
            await service.prepare()
        service.manager._start.assert_not_awaited()
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_legacy_driver_is_available_to_native_tools_and_repl(monkeypatch):
    monkeypatch.setattr(release, "installed_pinned_driver", lambda: None)
    monkeypatch.setattr("box_agent.plugins.cua.ready_tool.installed_driver", lambda: "/legacy/driver")
    service = CuaService(CuaConfig(runtime=CuaRuntimeConfig(
        enabled=True, mode="external", endpoint="/host/socket")))
    service.adapter.ready = AsyncMock(return_value=True)
    try:
        assert service.config.driver_path == "/legacy/driver"
        await service.prepare(require_pinned=False)
        await service.prepare()
        assert service.adapter.ready.await_count == 2
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_recovered_daemon_retries_normal_readiness_without_build_metadata(monkeypatch):
    from box_agent.plugins.cua import driver as adapter_module

    service = CuaService(CuaConfig(runtime=CuaRuntimeConfig(
        enabled=True, mode="external", driver_path="/host/old-driver", endpoint="/host/socket")))
    monkeypatch.setattr(adapter_module, "sys", SimpleNamespace(platform="darwin"))
    calls = []

    async def command(*args):
        calls.append(args)
        if args[1] == "status":
            return (1, "not running") if len(calls) == 1 else (0, "running")
        assert args[1:3] == ("call", "check_permissions")
        return 0, json.dumps({"accessibility": True, "screen_recording": True})

    monkeypatch.setattr(adapter_module, "command", command)
    service.manager._start = AsyncMock()
    try:
        with pytest.raises(RuntimeError, match="Host CUA daemon is unavailable"):
            await service.prepare()
        assert len(calls) == 1
        await service.prepare()
        assert len(calls) == 3
        service.manager._start.assert_not_awaited()
    finally:
        await service.close()


def test_repl_uses_pinned_install_but_preserves_explicit_host_path(monkeypatch):
    monkeypatch.delenv("BOX_AGENT_CUA_RUNTIME_CONFIG", raising=False)
    monkeypatch.setattr(release, "installed_pinned_driver", lambda: "/pinned/driver")
    config = SimpleNamespace(plugins={"repl": {"enabled": True, "trusted_local_code": True}})
    service = create_cua_service(config)
    try:
        assert service.config.driver_path == "/pinned/driver"
    finally:
        service.adapter.cleanup()


    monkeypatch.setenv("BOX_AGENT_CUA_RUNTIME_CONFIG", json.dumps({
        "enabled": True, "mode": "external", "endpoint": "/host/socket", "driver_path": "/host/driver"}))
    service = create_cua_service(config)
    try:
        assert service.config.driver_path == "/host/driver"
        assert service.adapter.endpoint == "/host/socket"
    finally:
        service.adapter.cleanup()


def test_no_browser_repl_configuration_still_uses_pinned_driver(monkeypatch):
    monkeypatch.delenv("BOX_AGENT_CUA_RUNTIME_CONFIG", raising=False)
    monkeypatch.setattr(release, "installed_pinned_driver", lambda: "/pinned/driver")
    service = create_cua_service(SimpleNamespace(plugins={}))
    try:
        assert service.config.driver_path == "/pinned/driver"
    finally:
        service.adapter.cleanup()

def stub_download(archive, monkeypatch):
    from box_agent.tools import cua_install as installer

    url = "https://driver.example/release.tar.gz"
    expected = release.digest(archive)
    monkeypatch.setitem(installer.HASHES, "darwin-universal", expected)
    monkeypatch.setattr(installer, "release", lambda base: (url, expected))
    response = archive.open("rb")
    response.url = url
    download = Mock(return_value=response)
    monkeypatch.setattr(installer, "build_opener", lambda *args: SimpleNamespace(open=download))
    return download


@pytest.mark.asyncio
@pytest.mark.parametrize("old_cli_install", [False, True], ids=["fresh", "current-json-only"])
async def test_cli_download_is_discovered_and_checked_by_repl(package, monkeypatch, old_cli_install):
    from box_agent.tools import cua_install as installer

    archive, _, root = package
    if old_cli_install:
        previous = root / "0.38.0-darwin-arm64-aabb"
        old_driver = installer.executable(previous)
        old_driver.parent.mkdir(parents=True)
        old_driver.write_bytes(b"old standalone driver")
        (root / "current.json").write_text(json.dumps({"directory": previous.name}))
    download = stub_download(archive, monkeypatch)
    release.subprocess.run.return_value.stdout = "cua-driver 0.38.0"
    monkeypatch.setattr(release, "digest", Mock(side_effect=AssertionError("unexpected second hash")))
    driver = installer.install_cua()
    active = json.loads((root / "current-repl.json").read_text())
    receipt = json.loads((root / active["directory"] / "driver-release.json").read_text())
    assert receipt["archive_sha256"] == installer.HASHES["darwin-universal"]
    assert "executable_sha256" not in receipt
    assert "source_commit" not in receipt
    assert installer.install_cua() == driver
    download.assert_called_once()
    assert release.subprocess.run.call_count == 2
    assert all(call.args[0][1:] == ["--version"] for call in release.subprocess.run.call_args_list)
    if old_cli_install:
        assert old_driver.read_bytes() == b"old standalone driver"
    service = CuaService(CuaConfig(runtime=CuaRuntimeConfig(enabled=True)))
    service.manager.ensure_ready = AsyncMock(return_value=SimpleNamespace(state="ready"))
    try:
        assert service.config.driver_path == str(driver)
        await service.prepare()
        service.manager.ensure_ready.assert_awaited_once()
    finally:
        await service.close()


def test_download_with_wrong_version_preserves_rejected_local_release(package, monkeypatch, capsys):
    from box_agent import cli
    from box_agent.tools import cua_install as installer

    archive, manifest, root = package
    driver = release.install_release(archive, manifest, allow_development=True)
    previous = (root / "current-repl.json").read_bytes()
    stub_download(archive, monkeypatch)
    signature = Mock(side_effect=ValueError("signature invalid"))
    monkeypatch.setattr(installer, "verify", signature)
    release.subprocess.run.return_value.stdout = "cua-driver 0.28.2"
    monkeypatch.setattr("sys.argv", ["box-agent", "install-cua"])
    assert cli.main() == 1
    output = capsys.readouterr().out
    signature.assert_called_once_with(driver)
    assert "must be version 0.38.0" in output
    assert (root / "current-repl.json").read_bytes() == previous
    assert release.installed_pinned_driver() == str(driver)


def test_cli_local_package_requires_opt_in_and_uses_repl_record(package, monkeypatch, capsys):
    from box_agent import cli

    archive, manifest, root = package
    args = ["box-agent", "install-cua", "--archive", str(archive), "--manifest", str(manifest)]
    monkeypatch.setattr("sys.argv", args)
    assert cli.main() == 1
    assert not root.exists()
    monkeypatch.setattr("sys.argv", [*args, "--allow-development-signature"])
    assert cli.main() == 0
    assert f"CuaDriver ready: {release.installed_pinned_driver()}" in capsys.readouterr().out


@pytest.mark.parametrize("args", [["--archive", "driver.tar.gz"], ["--manifest", "receipt.json"],
                                  ["--allow-development-signature"]])
def test_cli_incomplete_local_install_fails_before_download(package, monkeypatch, capsys, args):
    from box_agent import cli

    monkeypatch.setattr("sys.argv", ["box-agent", "install-cua", *args])
    assert cli.main() == 1
    assert "Supply both --archive and --manifest" in capsys.readouterr().out
    assert not package[2].exists()


def test_non_repl_platform_install_reports_standalone_scope(monkeypatch, capsys):
    from box_agent import cli
    from box_agent.tools import cua_install as installer

    monkeypatch.setattr("sys.platform", "linux")
    monkeypatch.setattr(installer, "install_cua", lambda **kwargs: Path("/installed/cua-driver"))
    monkeypatch.setattr("sys.argv", ["box-agent", "install-cua"])
    assert cli.main() == 0
    assert "standalone Driver" in capsys.readouterr().out
