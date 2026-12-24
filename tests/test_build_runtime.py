"""Tests for standalone runtime packaging helpers."""

from __future__ import annotations

import json
import os
import tarfile
import tomllib
from pathlib import Path
from subprocess import CompletedProcess

import pytest

from scripts import build_runtime
from scripts.build_runtime import _relativize_node_manifest


@pytest.mark.parametrize('external', [False, True])
def test_runtime_collects_native_panel_source(external):
    args = build_runtime.pyinstaller_collect_args(external_python_sandbox=external)
    assert ('--collect-data', 'box_agent.mcp_servers') in set(zip(args[::2], args[1::2]))
    files = pytest.importorskip('PyInstaller.utils.hooks').collect_data_files('box_agent.mcp_servers')
    assert any(Path(source).name == 'panel_keyboard.swift'
               and destination == 'box_agent/mcp_servers/native'
               for source, destination in files)


def test_python_312_runtime_contract() -> None:
    root = build_runtime.PROJECT_ROOT
    assert (root / ".python-version").read_text().strip() == "3.12"
    for project in (root, root / "test_workspace/acp_eval", root / "test_workspace/trace_viewer"):
        metadata = tomllib.loads((project / "pyproject.toml").read_text(encoding="utf-8"))
        assert metadata["project"]["requires-python"] == ">=3.12,<3.13"
        lock = tomllib.loads((project / "uv.lock").read_text(encoding="utf-8"))
        assert lock["requires-python"] == "==3.12.*"
    assert build_runtime.PYTHON_STANDALONE_VERSION.startswith("3.12.")
    dockerfile = (root / "docker/linux-runtime/Dockerfile").read_text()
    assert "/opt/python/cp312-cp312/bin" in dockerfile
    assert "python3.12 scripts/build_runtime.py" in dockerfile


@pytest.mark.parametrize("version", [(3, 10), (3, 11), (3, 13)])
def test_runtime_build_rejects_unsupported_python(monkeypatch, version):
    from types import SimpleNamespace

    monkeypatch.setattr(build_runtime, "sys", SimpleNamespace(version_info=version))
    with pytest.raises(RuntimeError, match="Python 3.12"):
        build_runtime.require_supported_build_process("linux", "x64")


def test_linux_runtime_pins_openai_to_utf8_header_compatible_version() -> None:
    project = (build_runtime.PROJECT_ROOT / "pyproject.toml").read_text()
    dockerfile = (
        build_runtime.PROJECT_ROOT / "docker" / "linux-runtime" / "Dockerfile"
    ).read_text()

    assert '"openai==2.8.0"' in project
    assert 'openai.__version__ == "2.8.0"' in dockerfile


def test_ppt_skill_and_runtimes_install_the_same_pdf_backend() -> None:
    root = build_runtime.PROJECT_ROOT
    entry = root / "box_agent/skills/presentation-design/skills/sn-ppt-design-entry/requirements.txt"
    project = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    for packages in (entry.read_text().splitlines(), project["project"]["optional-dependencies"]["runtime"],
                     build_runtime._SANDBOX_BUNDLED_PACKAGES):
        assert [pkg for pkg in packages if pkg.lower().startswith("pymupdf")] == ["pymupdf>=1.24.3,<2"]


def test_relativize_node_manifest_rewrites_paths_under_node_root(tmp_path: Path) -> None:
    node_root = tmp_path / "box-agent-runtime" / "runtimes" / "node"
    bin_dir = node_root / "versions" / "node-v24-test-darwin-arm64" / "bin"
    bin_dir.mkdir(parents=True)
    manifest = {
        "active": {
            "version": "v24-test",
            "node": str(bin_dir / "node"),
            "npm": str(bin_dir / "npm"),
            "npx": str(bin_dir / "npx"),
            "node_modules": str(node_root / "sandbox" / "node_modules"),
        }
    }
    (node_root / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    _relativize_node_manifest(node_root)

    active = json.loads((node_root / "manifest.json").read_text(encoding="utf-8"))["active"]
    assert Path(active["node"]) == Path("versions/node-v24-test-darwin-arm64/bin/node")
    assert Path(active["npm"]) == Path("versions/node-v24-test-darwin-arm64/bin/npm")
    assert Path(active["npx"]) == Path("versions/node-v24-test-darwin-arm64/bin/npx")
    assert Path(active["node_modules"]) == Path("sandbox/node_modules")


def test_parse_target_accepts_darwin_x64() -> None:
    assert build_runtime.parse_target("darwin-x64") == ("darwin", "x64")


def test_parse_target_accepts_arch_shortcut(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(build_runtime, "detect_platform", lambda: ("darwin", "arm64"))

    assert build_runtime.parse_target("x64") == ("darwin", "x64")


def test_parse_target_rejects_unsupported_target() -> None:
    with pytest.raises(ValueError, match="Unsupported target"):
        build_runtime.parse_target("darwin-ppc")


def test_require_supported_build_process_allows_matching_process(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(build_runtime, "detect_platform", lambda: ("darwin", "x64"))

    build_runtime.require_supported_build_process("darwin", "x64")


def test_require_supported_build_process_allows_macos_arch_switch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(build_runtime, "detect_platform", lambda: ("darwin", "arm64"))

    build_runtime.require_supported_build_process("darwin", "x64")


def test_require_supported_build_process_rejects_mismatched_platform(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(build_runtime, "detect_platform", lambda: ("darwin", "arm64"))

    with pytest.raises(RuntimeError, match="matching target platform"):
        build_runtime.require_supported_build_process("linux", "arm64")


def test_pyinstaller_target_arch_args_maps_darwin_x64() -> None:
    assert build_runtime.pyinstaller_target_arch_args(plat="darwin", arch="x64") == [
        "--target-arch",
        "x86_64",
    ]


def test_pyinstaller_target_arch_args_omits_non_macos() -> None:
    assert build_runtime.pyinstaller_target_arch_args(plat="linux", arch="x64") == []


def test_macos_runtime_includes_repl_modules_loaded_by_path() -> None:
    root = build_runtime.PROJECT_ROOT
    args = build_runtime.pyinstaller_vendor_args(root, plat="darwin")
    files = set(zip(args[::2], args[1::2]))
    for relative in (
        Path("box_agent/_vendor/mac_cua/cua_images.py"),
        Path("box_agent/_vendor/mac_cua/cua_adapter/cua_evidence.py"),
    ):
        assert (root / relative).is_file()
        assert ("--add-data", f"{root / relative}{os.pathsep}{relative.parent}") in files


def test_bundled_stable_runtime_components_default_platforms() -> None:
    assert build_runtime.bundled_stable_runtime_components(
        plat="darwin",
        arch="arm64",
    ) == ()


def test_bundled_stable_runtime_components_empty_for_external_python_mode() -> None:
    assert build_runtime.bundled_stable_runtime_components(
        plat="darwin",
        arch="arm64",
        external_python_sandbox=True,
    ) == ()


def test_runtime_manifest_advertises_bundled_web_extract_mcp() -> None:
    manifest = build_runtime.build_runtime_manifest(
        version="0.9.7",
        plat="darwin",
        arch="arm64",
        entry_path="bin/box-agent-acp",
        external_python_sandbox=False,
        bundled_components=(),
    )

    assert manifest["entry"] == "bin/box-agent-acp"
    assert manifest["managed_mcp_config_version"] == 1
    assert manifest["connector_skill_sources_version"] == 1
    assert manifest["plugin_skills_env_version"] == 1
    assert manifest["mcp_multi_source_version"] == 1
    assert "connector_mcp_proxy_version" not in manifest
    assert manifest["mcp_servers"] == {
        "box-agent-web-extract": {
            "entry": "bin/box-agent-acp",
            "args": ["--web-extract-mcp"],
            "transport": "stdio",
        }
    }


@pytest.mark.parametrize("arch", ["arm64", "x64"])
def test_linux_uses_host_stable_runtimes_in_external_sandbox_mode(arch: str) -> None:
    assert build_runtime.bundled_stable_runtime_components(
        plat="linux",
        arch=arch,
        external_python_sandbox=True,
    ) == ()


def test_verify_entry_binary_arch_accepts_linux_x64(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    entry = tmp_path / "box-agent-acp"
    entry.write_bytes(b"ELF")
    monkeypatch.setattr(
        build_runtime.subprocess,
        "run",
        lambda *args, **kwargs: CompletedProcess(
            args=args[0],
            returncode=0,
            stdout=f"{entry}: ELF 64-bit LSB pie executable, x86-64",
            stderr="",
        ),
    )

    build_runtime.verify_entry_binary_arch(entry, plat="linux", arch="x64")


def test_pyinstaller_args_keep_bundled_sandbox_by_default() -> None:
    hidden = build_runtime.pyinstaller_hidden_imports()
    collect = build_runtime.pyinstaller_collect_args()
    exclude = build_runtime.pyinstaller_exclude_args()
    collect_pairs = list(zip(collect[0::2], collect[1::2]))

    assert "ipykernel" in hidden
    assert "pandas" in hidden
    assert "pip._internal.cli.main" in hidden
    assert "box_agent.mcp_servers.web_extract_server" in hidden
    assert "box_agent._vendor.mac_cua.cua_adapter.cua_adapter" in hidden
    assert "box_agent.mcp_servers.cua_server" not in hidden
    assert "box_agent.mcp_servers.cua_adapter" not in hidden
    assert "box_agent.mcp_servers.cua_panel_keyboard" not in hidden
    assert ("--collect-all", "ipykernel") in collect_pairs
    assert ("--collect-submodules", "pandas") in collect_pairs
    assert ("--collect-submodules", "pip") in collect_pairs
    assert exclude == []


def test_pyinstaller_args_drop_sandbox_stack_for_external_python_mode() -> None:
    hidden = build_runtime.pyinstaller_hidden_imports(external_python_sandbox=True)
    collect = build_runtime.pyinstaller_collect_args(external_python_sandbox=True)
    exclude = build_runtime.pyinstaller_exclude_args(external_python_sandbox=True)
    collect_pairs = list(zip(collect[0::2], collect[1::2]))
    exclude_pairs = list(zip(exclude[0::2], exclude[1::2]))

    assert "jupyter_client" in hidden
    assert "box_agent.tools.jupyter_tool" in hidden
    assert "jupyter_core" in hidden
    assert "dateutil" in hidden
    assert "dateutil.parser" in hidden
    assert "box_agent.mcp_servers.web_extract_server" in hidden
    assert "box_agent._vendor.mac_cua.cua_adapter.cua_adapter" in hidden
    assert "box_agent.mcp_servers.cua_server" not in hidden
    assert "box_agent.mcp_servers.cua_adapter" not in hidden
    assert "box_agent.mcp_servers.cua_panel_keyboard" not in hidden
    assert "ipykernel" not in hidden
    assert "pandas" not in hidden
    assert "pip._internal.cli.main" not in hidden
    assert ("--collect-all", "jupyter_client") in collect_pairs
    assert ("--collect-all", "jupyter_core") in collect_pairs
    assert ("--collect-all", "ipykernel") not in collect_pairs
    assert ("--collect-submodules", "pandas") not in collect_pairs
    assert ("--collect-submodules", "pip") not in collect_pairs
    assert ("--exclude-module", "ipykernel") in exclude_pairs
    assert ("--exclude-module", "pandas") in exclude_pairs
    assert ("--exclude-module", "pip") in exclude_pairs
    assert ("--exclude-module", "jupyter_client") not in exclude_pairs
    assert ("--exclude-module", "dateutil") not in exclude_pairs


def test_resolve_officev3_dir_accepts_explicit_checkout(tmp_path: Path) -> None:
    officev3_dir = tmp_path / "officev3"
    installer = officev3_dir / "scripts" / "install-box-agent-runtime.js"
    installer.parent.mkdir(parents=True)
    installer.write_text("// test installer\n", encoding="utf-8")

    assert build_runtime.resolve_officev3_dir(str(officev3_dir)) == officev3_dir.resolve()


def test_resolve_officev3_dir_uses_environment(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    officev3_dir = tmp_path / "officev3"
    installer = officev3_dir / "scripts" / "install-box-agent-runtime.js"
    installer.parent.mkdir(parents=True)
    installer.write_text("// test installer\n", encoding="utf-8")
    monkeypatch.setenv("BOX_AGENT_OFFICEV3_DIR", str(officev3_dir))

    assert build_runtime.resolve_officev3_dir() == officev3_dir.resolve()


def test_resolve_lab_dir_accepts_lab_checkout(tmp_path: Path) -> None:
    lab_dir = tmp_path / "raccoon-lab"
    desktop_dir = lab_dir / "apps" / "office-desktop"
    desktop_dir.mkdir(parents=True)
    (desktop_dir / "package.json").write_text("{}", encoding="utf-8")

    assert build_runtime.resolve_lab_dir(str(lab_dir)) == lab_dir.resolve()


@pytest.mark.parametrize("running_at_check", [None, 1, 2])
def test_lab_install_replaces_stopped_runtime_and_preserves_running_runtime(
    tmp_path: Path, monkeypatch, running_at_check,
) -> None:
    lab_dir = tmp_path / "raccoon-lab"
    desktop_dir = lab_dir / "apps" / "office-desktop"
    desktop_dir.mkdir(parents=True)
    (desktop_dir / "package.json").write_text("{}", encoding="utf-8")
    target = desktop_dir / "build-resources" / "box-agent-runtime"
    (target / "bin").mkdir(parents=True)
    (target / "VERSION").write_text("old\n", encoding="utf-8")

    runtime = tmp_path / "box-agent-runtime"
    entry = runtime / "bin" / "box-agent-acp"
    entry.parent.mkdir(parents=True)
    entry.write_bytes(b"runtime")
    manifest = {
        "name": "box-agent",
        "version": "0.9.11",
        "platform": "darwin",
        "arch": "arm64",
        "entry": "bin/box-agent-acp",
        "mode": "standalone",
    }
    (runtime / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    (runtime / "VERSION").write_text("0.9.11\n", encoding="utf-8")
    archive = tmp_path / "runtime.tar.gz"
    with tarfile.open(archive, "w:gz") as handle:
        handle.add(runtime, arcname="box-agent-runtime")

    checks = []

    def process_list(*args, **kwargs):
        checks.append(args)
        output = (
            f"123 {target}/bin/box-agent-acp --web-extract-mcp\n"
            if len(checks) == running_at_check else ""
        )
        return CompletedProcess(args=args[0], returncode=0, stdout=output, stderr="")

    monkeypatch.setattr(build_runtime.subprocess, "run", process_list)
    monkeypatch.setattr(build_runtime, "detect_platform", lambda: ("darwin", "arm64"))
    if running_at_check is not None:
        with pytest.raises(RuntimeError, match="runtime is still running"):
            build_runtime.install_runtime_into_lab(archive, lab_dir, expected_version="0.9.11")
        assert (target / "VERSION").read_text() == "old\n"
        assert not list(target.parent.glob(".box-agent-runtime-*"))
        return

    installed = build_runtime.install_runtime_into_lab(
        archive,
        lab_dir,
        expected_version="0.9.11",
    )

    assert installed == target
    assert (target / "VERSION").read_text(encoding="utf-8") == "0.9.11\n"
    assert (target / "bin" / "box-agent-acp").read_bytes() == b"runtime"


def test_lab_install_stops_if_running_processes_cannot_be_checked(tmp_path, monkeypatch):
    target = tmp_path / "runtime"
    target.mkdir()

    def unavailable(*args, **kwargs):
        raise OSError("process list unavailable")

    monkeypatch.setattr(build_runtime.subprocess, "run", unavailable)
    with pytest.raises(RuntimeError, match="installation stopped"):
        build_runtime.ensure_lab_runtime_stopped(target, platform_name="darwin")


def test_install_runtime_into_officev3_runs_installer_and_checks_version(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    archive = tmp_path / "box-agent-runtime-v0.8.82-darwin-arm64.tar.gz"
    archive.write_bytes(b"runtime")
    officev3_dir = tmp_path / "officev3"
    installer = officev3_dir / "scripts" / "install-box-agent-runtime.js"
    installer.parent.mkdir(parents=True)
    installer.write_text("// test installer\n", encoding="utf-8")
    installed_dir = officev3_dir / "build-resources" / "box-agent-runtime"
    installed_dir.mkdir(parents=True)
    (installed_dir / "manifest.json").write_text(
        json.dumps({"version": "0.8.82"}),
        encoding="utf-8",
    )
    calls: list[tuple[list[str], str]] = []

    monkeypatch.setattr(build_runtime.shutil, "which", lambda _name: "/usr/bin/node")

    def fake_run(command: list[str], *, cwd: str) -> CompletedProcess[str]:
        calls.append((command, cwd))
        return CompletedProcess(command, 0)

    monkeypatch.setattr(build_runtime.subprocess, "run", fake_run)

    result = build_runtime.install_runtime_into_officev3(
        archive,
        officev3_dir,
        expected_version="0.8.82",
    )

    assert result == installed_dir
    assert calls == [
        (
            ["/usr/bin/node", str(installer), str(archive.resolve())],
            str(officev3_dir),
        )
    ]


def test_install_runtime_into_officev3_rejects_installed_version_mismatch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    archive = tmp_path / "runtime.tar.gz"
    archive.write_bytes(b"runtime")
    officev3_dir = tmp_path / "officev3"
    installer = officev3_dir / "scripts" / "install-box-agent-runtime.js"
    installer.parent.mkdir(parents=True)
    installer.write_text("// test installer\n", encoding="utf-8")
    installed_dir = officev3_dir / "build-resources" / "box-agent-runtime"
    installed_dir.mkdir(parents=True)
    (installed_dir / "manifest.json").write_text(
        json.dumps({"version": "0.8.81"}),
        encoding="utf-8",
    )

    monkeypatch.setattr(build_runtime.shutil, "which", lambda _name: "/usr/bin/node")
    monkeypatch.setattr(
        build_runtime.subprocess,
        "run",
        lambda command, *, cwd: CompletedProcess(command, 0),
    )

    with pytest.raises(RuntimeError, match="version mismatch"):
        build_runtime.install_runtime_into_officev3(
            archive,
            officev3_dir,
            expected_version="0.8.82",
        )


def test_data_analysis_packages_are_aligned_across_runtime_lists() -> None:
    from box_agent.tools.jupyter_tool import (
        ALLOWED_RUNTIME_PACKAGES,
        SANDBOX_DEFAULT_PACKAGES,
        SandboxEnvironment,
    )

    project = tomllib.loads((build_runtime.PROJECT_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    runtime_extras = project["project"]["optional-dependencies"]["runtime"]

    for package_list in (runtime_extras, SANDBOX_DEFAULT_PACKAGES, build_runtime._SANDBOX_BUNDLED_PACKAGES):
        assert "pyarrow" in package_list
        pymupdf_entries = [pkg for pkg in package_list if pkg.lower().startswith("pymupdf")]
        assert pymupdf_entries == ["pymupdf>=1.24.3,<2"]

    assert {"pymupdf", "pyarrow"} <= ALLOWED_RUNTIME_PACKAGES
    assert SandboxEnvironment._REQUIRED_MODULES["pymupdf"] == "pymupdf>=1.24.3,<2"
    assert "pyarrow" not in SandboxEnvironment._REQUIRED_MODULES

    full_hidden = set(build_runtime.pyinstaller_hidden_imports(external_python_sandbox=False))
    full_collect = set(zip(
        build_runtime.pyinstaller_collect_args(external_python_sandbox=False)[::2],
        build_runtime.pyinstaller_collect_args(external_python_sandbox=False)[1::2],
    ))
    assert {"pyarrow", "pymupdf"} <= full_hidden
    assert ("--collect-all", "pyarrow") in full_collect
    assert ("--collect-all", "pymupdf") in full_collect

    slim_hidden = set(build_runtime.pyinstaller_hidden_imports(external_python_sandbox=True))
    slim_collect = set(zip(
        build_runtime.pyinstaller_collect_args(external_python_sandbox=True)[::2],
        build_runtime.pyinstaller_collect_args(external_python_sandbox=True)[1::2],
    ))
    slim_exclude = set(build_runtime.pyinstaller_exclude_args(external_python_sandbox=True)[1::2])
    assert "pyarrow" not in slim_hidden and "pymupdf" not in slim_hidden
    assert ("--collect-all", "pyarrow") not in slim_collect
    assert ("--collect-all", "pymupdf") not in slim_collect
    assert {"pyarrow", "pymupdf"} <= slim_exclude
