from types import SimpleNamespace
import subprocess

import pytest

from scripts import mac_build_preflight as checks
from scripts import build_runtime


def test_low_space_fails_without_creating_output(tmp_path, monkeypatch):
    monkeypatch.setattr(checks.shutil, "disk_usage", lambda _: SimpleNamespace(free=1024))
    output = tmp_path / "uncreated/output"
    with pytest.raises(RuntimeError, match="Insufficient disk space"):
        checks.check_disk_space(output)
    assert not output.exists()


def test_unsupported_node_error_is_reported_before_build(tmp_path, monkeypatch):
    monkeypatch.setattr(checks.shutil, "which", lambda name: "/tools/" + name)
    monkeypatch.setattr(checks.subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess(
        a[0], 1, stdout="", stderr="PPT requires Node >=22 <25"))
    with pytest.raises(RuntimeError, match="requires Node"):
        checks.check_node_environment(tmp_path)


@pytest.mark.parametrize("arch", ["arm64", "x64"])
def test_npm_success_cannot_hide_missing_mac_native_package(tmp_path, monkeypatch, arch):
    monkeypatch.setattr(build_runtime.shutil, "which", lambda _: "npm")
    calls = []
    def execute(args, **kwargs):
        calls.append(kwargs)
        return subprocess.CompletedProcess(args, 0)
    monkeypatch.setattr(build_runtime.subprocess, "run", execute)
    with pytest.raises(RuntimeError, match=f"sharp-darwin-{arch}"):
        build_runtime.install_ppt_design_dependencies(tmp_path, "darwin", arch)
    assert calls[0]["env"]["npm_config_engine_strict"] == "true"


def test_binding_without_libvips_is_rejected(tmp_path):
    module = tmp_path / "module"
    native = module / "node_modules/@img/sharp-darwin-x64/lib/sharp-darwin-x64.node"
    native.parent.mkdir(parents=True)
    native.write_bytes(b"native")
    with pytest.raises(RuntimeError, match="sharp-libvips-darwin-x64"):
        checks.assert_ppt_native_packages(module, "x64")
    library = module / "node_modules/@img/sharp-libvips-darwin-x64/lib/libvips.dylib"
    library.parent.mkdir(parents=True)
    library.write_bytes(b"native")
    checks.assert_ppt_native_packages(module, "x64")
