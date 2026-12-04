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
    receipt = dict(schema_version=1, source_commit=release.source_pin(), version="0.38.0",
                   platform="darwin-arm64", signing="adhoc-development",
                   executable_sha256=release.digest(driver), archive_sha256=release.digest(archive),
                   size_bytes=archive.stat().st_size)
    manifest = tmp_path / "driver-release.json"
    manifest.write_text(json.dumps(receipt))
    monkeypatch.setattr(release, "verify_source", Mock())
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
    release.verify_source.assert_called_once()
    driver.write_bytes(b"corrupted")
    assert release.installed_pinned_driver() is None


@pytest.mark.parametrize("field,value,error", [
    ("source_commit", "a" * 40, "source pin"),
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


@pytest.mark.parametrize("mutation", [{"git_sha": "a" * 40}, {"exe_sha256": "b" * 64}, {"version": "0.28.2"}])
def test_same_semver_is_not_enough_to_accept_driver_identity(tmp_path, mutation):
    driver = tmp_path / "driver"
    driver.write_bytes(b"driver")
    build = dict(git_sha=release.source_pin(), version="0.38.0", exe_sha256=release.digest(driver))
    release.require_build(build, driver)
    with pytest.raises(RuntimeError, match="identity mismatch"):
        release.require_build({**build, **mutation}, driver)


def test_doctor_identity_accepts_nonzero_permissions_result_without_fix(tmp_path, monkeypatch):
    driver = tmp_path / "driver"
    driver.write_bytes(b"driver")
    result = SimpleNamespace(returncode=1, stdout=json.dumps({"build": {
        "git_sha": release.source_pin(), "version": "0.38.0", "exe_sha256": release.digest(driver)}}))
    run = Mock(return_value=result)
    monkeypatch.setattr(release.subprocess, "run", run)
    release.verify_source(driver)
    assert run.call_args.args[0] == [str(driver), "doctor", "--json"]


@pytest.mark.asyncio
async def test_missing_pinned_install_never_falls_back_or_starts_daemon(monkeypatch):
    monkeypatch.setattr(release, "installed_pinned_driver", lambda: None)
    monkeypatch.setattr("box_agent.plugins.cua.ready_tool.installed_driver", lambda: None)
    service = CuaService(CuaConfig(runtime=CuaRuntimeConfig(enabled=True)))
    service.manager.ensure_ready = AsyncMock()
    try:
        with pytest.raises(RuntimeError, match="not installed"):
            await service.prepare()
        service.manager.ensure_ready.assert_not_awaited()
    finally:
        await service.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy_prepared", [False, True])
async def test_host_daemon_mismatch_blocks_before_permission_checks_and_never_restarts(
    tmp_path, monkeypatch, legacy_prepared,
):
    from box_agent.plugins.cua import driver as adapter_module
    driver = tmp_path / "driver"
    driver.write_bytes(b"driver")
    service = CuaService(CuaConfig(runtime=CuaRuntimeConfig(
        enabled=True, mode="external", driver_path=str(driver), endpoint="/host/socket")))
    monkeypatch.setattr(release, "verify_source", Mock())
    service.adapter.probe = AsyncMock(return_value=True)
    service.adapter.ready = AsyncMock(return_value=True)
    service.manager._start = AsyncMock()
    monkeypatch.setattr(adapter_module, "command", AsyncMock(return_value=(0, json.dumps({"build": {
        "version": "0.38.0", "git_sha": "a" * 40, "exe_sha256": release.digest(driver)}}))))
    try:
        if legacy_prepared:
            await service.prepare(require_pinned=False)
            service.adapter.ready.assert_awaited_once_with("/host/socket")
            service.adapter.ready.reset_mock()
        with pytest.raises(RuntimeError, match="identity mismatch"):
            await service.prepare()
        service.adapter.ready.assert_not_awaited()
        service.manager._start.assert_not_awaited()
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_legacy_installed_driver_is_available_only_to_fixed_native_tools(monkeypatch):
    monkeypatch.setattr(release, "installed_pinned_driver", lambda: None)
    monkeypatch.setattr("box_agent.plugins.cua.ready_tool.installed_driver", lambda: "/legacy/driver")
    verify = Mock(side_effect=RuntimeError("legacy driver does not match REPL source pin"))
    monkeypatch.setattr(release, "verify_source", verify)
    service = CuaService(CuaConfig(runtime=CuaRuntimeConfig(
        enabled=True, mode="external", endpoint="/host/socket")))
    service.adapter.ready = AsyncMock(return_value=True)
    try:
        assert service.config.driver_path == "/legacy/driver"
        await service.prepare(require_pinned=False)
        verify.assert_not_called()
        with pytest.raises(RuntimeError, match="does not match REPL"):
            await service.prepare()
        verify.assert_called_once_with(Path("/legacy/driver"))
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_late_daemon_availability_cannot_skip_repl_identity(tmp_path, monkeypatch):
    from box_agent.plugins.cua import driver as adapter_module

    driver = tmp_path / "driver"
    driver.write_bytes(b"driver")
    service = CuaService(CuaConfig(runtime=CuaRuntimeConfig(
        enabled=True, mode="external", driver_path=str(driver), endpoint="/host/socket")))
    monkeypatch.setattr(release, "verify_source", Mock())
    monkeypatch.setattr(adapter_module, "sys", SimpleNamespace(platform="darwin"))
    calls = []

    async def command(*args):
        calls.append(args)
        if args[1] == "status":
            return (1, "not running") if len(calls) == 1 else (0, "running")
        if args[2] == "health_report":
            return 0, json.dumps({"build": {"version": "0.38.0", "git_sha": "a" * 40,
                                           "exe_sha256": release.digest(driver)}})
        assert args[2] == "check_permissions"
        return 0, json.dumps({"accessibility": True, "screen_recording": True})

    monkeypatch.setattr(adapter_module, "command", command)
    service.manager._start = AsyncMock()
    try:
        with pytest.raises(RuntimeError, match="Host CUA daemon is unavailable"):
            await service.prepare()
        assert len(calls) == 1
        with pytest.raises(RuntimeError, match="identity mismatch"):
            await service.prepare()
        assert not any("check_permissions" in row for row in calls)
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
    monkeypatch.setattr(installer, "release", lambda base: (url, release.digest(archive)))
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
    signature = Mock()
    monkeypatch.setattr(installer, "verify", signature)
    driver = installer.install_cua()
    active = json.loads((root / "current-repl.json").read_text())
    receipt = json.loads((root / active["directory"] / "driver-release.json").read_text())
    assert receipt["archive_sha256"] == release.digest(archive)
    assert receipt["executable_sha256"] == release.digest(driver)
    assert receipt["source_commit"] == release.source_pin()
    assert signature.call_count == release.verify_source.call_count == 1
    assert installer.install_cua() == driver
    download.assert_called_once()
    assert signature.call_count == release.verify_source.call_count == 2
    if old_cli_install:
        assert old_driver.read_bytes() == b"old standalone driver"
    service = CuaService(CuaConfig(runtime=CuaRuntimeConfig(enabled=True)))
    service.manager.ensure_ready = AsyncMock(return_value=SimpleNamespace(state="ready"))
    try:
        assert service.config.driver_path == str(driver)
        await service.prepare()
        release.verify_source.assert_called_with(driver)
        service.manager.ensure_ready.assert_awaited_once()
    finally:
        await service.close()


def test_download_with_wrong_source_preserves_active_release(package, monkeypatch, capsys):
    from box_agent import cli
    from box_agent.tools import cua_install as installer

    archive, manifest, root = package
    driver = release.install_release(archive, manifest, allow_development=True)
    previous = (root / "current-repl.json").read_bytes()
    stub_download(archive, monkeypatch)
    monkeypatch.setattr(installer, "verify", Mock())
    release.verify_source.side_effect = RuntimeError("CUA Driver identity mismatch")
    monkeypatch.setattr("sys.argv", ["box-agent", "install-cua"])
    assert cli.main() == 1
    output = capsys.readouterr().out
    assert "identity mismatch" in output and "--archive" in output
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
