"""External resource assembly and version-matched Windows payload updates."""

from __future__ import annotations

import json
import os
from pathlib import Path
from subprocess import CompletedProcess
import shutil
import sys
import tarfile

import pytest

from scripts import build_runtime, build_win_runtime, verify_linux_runtime


def source_tree(root: Path) -> Path:
    config = root / "box_agent/config"
    config.mkdir(parents=True)
    for name in build_runtime._RUNTIME_CONFIG_FILES:
        (config / name).write_text("bundled " + name)
    (config / "config.yaml").write_text("private configuration")
    (config / "auth.json").write_text("private authentication")
    skills = root / "box_agent/skills"
    skills.mkdir()
    (skills / "_manifest.json").write_text('{"skills": []}')
    for relative in (
        "example/SKILL.md", "example/references/input.txt",
        "browser-use/scripts/check_motion.py",
        "hyperframes-video-director/scripts/render.py",
        "example/scripts/helper.py", "example/lib/renderer.cjs",
        "example/node_modules/dependency/private.txt",
        "example/__pycache__/helper.pyc", "example/helper.pyo", ".DS_Store",
    ):
        path = skills / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("fixture " + relative)
    for relative in build_runtime._RUNTIME_ASSET_FILES:
        path = root / "box_agent/assets" / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("fixture " + relative)
    experts = root / "box_agent/experts"
    experts.mkdir()
    (experts / "catalog.json").write_text('{"schemaVersion": 1, "experts": []}')
    for relative in ("example/package/agents/lead.md", "example/package/skills/skill-0/SKILL.md",
                     "example/package/skills/skill-0/references/example.txt",
                     "example/package/skills/skill-0/scripts/helper.py",
                     "example/package/node_modules/dependency/private.txt",
                     "example/package/__pycache__/helper.pyc"):
        path = experts / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("fixture " + relative)
    return root


def payload(root: Path, version: str) -> Path:
    for relative in (
        "bin/box-agent-acp.exe", "skills/_manifest.json", "config/config-example.yaml",
        "assets/fonts/NotoSansSC.ttf",
        *(f"assets/{name}" for name in build_runtime._RUNTIME_ASSET_FILES),
    ):
        file = root / relative
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(version)
    build_win_runtime._write_manifest(root, version)
    return root


def files(root: Path) -> dict[str, bytes]:
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def test_ppt_and_canvas_share_a_flat_runtime_font_directory():
    package = Path(__file__).resolve().parents[1] / "box_agent"
    fonts = package / "assets/fonts"
    font_files = [p for p in fonts.rglob("*") if p.suffix.lower() in {".otf", ".ttf"}]
    assert font_files and all(p.parent == fonts for p in font_files)
    assert (fonts / "canvas-IBMPlexMono-Regular.ttf").read_bytes() != (fonts / "IBMPlexMono-Regular.ttf").read_bytes()
    for skill in ("presentation-suite", "presentation-design", "canvas-design"):
        copies = [p for p in (package / "skills" / skill).rglob("*")
                  if p.suffix.lower() in {".otf", ".ttf"} and "node_modules" not in p.parts]
        assert not copies


def test_resource_copy_preserves_skill_assets_without_local_dependencies_or_credentials(tmp_path):
    project = source_tree(tmp_path / "source")
    fonts = project / "box_agent/assets/fonts"
    fonts.mkdir()
    for name in ("catalog.json", "NotoSansSC.ttf", "NotoSansCJKsc-Bold.otf"):
        (fonts / name).write_text("fixture " + name)
    runtime = tmp_path / "runtime"
    runtime.mkdir()

    build_runtime.copy_runtime_resources(project, runtime)

    copied = files(runtime)
    assert copied["skills/hyperframes-video-director/scripts/check_motion.py"] == (
        copied["skills/browser-use/scripts/check_motion.py"]
    )
    assert "skills/example/lib/renderer.cjs" in copied
    assert "skills/example/scripts/helper.py" in copied
    assert "skills/example/references/input.txt" in copied
    assert not (runtime / "experts").exists()
    assert (project / "box_agent/experts/example/package/agents/lead.md").is_file()
    assert not any("node_modules" in path or "__pycache__" in path for path in copied)
    assert not any(path.endswith((".pyc", ".pyo", ".DS_Store")) for path in copied)
    assert set(p.name for p in (runtime / "config").iterdir()) == build_runtime._RUNTIME_CONFIG_FILES
    assert copied["config/config-example.yaml"] == b"bundled config-example.yaml"
    assert copied["config/memory_block_default.md"] == b"bundled memory_block_default.md"
    assert copied["config/cloud_handoff.md"] == b"bundled cloud_handoff.md"
    assert copied["config/memory_block_memsense.md"] == b"bundled memory_block_memsense.md"
    for name in build_runtime._RUNTIME_ASSET_FILES:
        assert copied[f"assets/{name}"] == (project / "box_agent/assets" / name).read_bytes()
    assert "assets/fonts/catalog.json" in copied
    assert "assets/fonts/NotoSansSC.ttf" in copied
    assert copied["assets/fonts/NotoSansCJKsc-Bold.otf"] == b"fixture NotoSansCJKsc-Bold.otf"
    assert not any(path.startswith("skills/") and path.endswith((".otf", ".ttf")) for path in copied)
    assert (project / "box_agent/skills/example/node_modules/dependency/private.txt").is_file()


def test_resource_copy_succeeds_without_bundled_fonts(tmp_path):
    project = source_tree(tmp_path / "source")
    runtime = tmp_path / "runtime"

    build_runtime.copy_runtime_resources(project, runtime)

    assert (runtime / "assets/project_fonts.py").is_file()
    assert (runtime / "skills/_manifest.json").is_file()
    assert not (runtime / "assets/fonts").exists()


@pytest.mark.skipif(sys.platform == "win32", reason="source links require developer-mode privileges")
def test_resource_copy_refuses_a_link_outside_the_source_tree(tmp_path):
    project = source_tree(tmp_path / "source")
    foreign = tmp_path / "foreign"
    foreign.write_text("must not be packaged")
    (project / "box_agent/skills/external.txt").symlink_to(foreign)
    with pytest.raises(RuntimeError, match="contains a link"):
        build_runtime.copy_runtime_resources(project, tmp_path / "runtime")
    assert foreign.read_text() == "must not be packaged"


def test_windows_packaging_rejects_npm_success_without_the_native_renderer(tmp_path, monkeypatch):
    monkeypatch.setattr(build_runtime.shutil, "which", lambda name: "npm")
    monkeypatch.setattr(build_runtime.subprocess, "run", lambda cmd, **kwargs: CompletedProcess(cmd, 0))
    with pytest.raises(RuntimeError, match="@img/sharp-win32-x64"):
        build_runtime.install_ppt_design_dependencies(tmp_path, "win32", "x64")


@pytest.mark.parametrize("target", ["linux-x64", "darwin-arm64"])
def test_runtime_assembly_keeps_config_and_skills_beside_bin(tmp_path, monkeypatch, target):
    project = source_tree(tmp_path / "source")
    watermark = project / "box_agent/assets/watermark"
    watermark.mkdir()
    (watermark / "NotoSansSC-Regular.otf").write_bytes(b"watermark font")
    (watermark / "NotoSansSC-OFL.txt").write_text("watermark font notice")
    captured = []
    renderer_installs = []

    def fake_run(command, **kwargs):
        assert command[:3] == [sys.executable, "-m", "PyInstaller"]
        captured.extend(command)
        output = Path(command[command.index("--distpath") + 1]) / "box-agent-acp"
        output.mkdir(parents=True)
        (output / "box-agent-acp").write_bytes(b"frozen program")
        native = output / "_internal/box_agent/mcp_servers/native/panel_keyboard.swift"
        native.parent.mkdir(parents=True)
        native.write_text("native source")
        return CompletedProcess(command, 0)

    monkeypatch.setattr(build_runtime, "PROJECT_ROOT", project)
    monkeypatch.setattr(build_runtime, "require_supported_build_process", lambda *args: None)
    monkeypatch.setattr(build_runtime, "check_node_environment", lambda root: {})
    monkeypatch.setattr(build_runtime, "check_disk_space", lambda output: None)
    monkeypatch.setattr(build_runtime, "verify_entry_binary_arch", lambda *args, **kwargs: None)
    monkeypatch.setattr(build_runtime, "install_ppt_design_dependencies", lambda *args: renderer_installs.append(args))
    monkeypatch.setattr(build_runtime.subprocess, "run", fake_run)
    archive = build_runtime.build_runtime("test-version", tmp_path / "output", target=target)

    assets = [value for flag, value in zip(captured, captured[1:]) if flag == "--add-data"]
    if target.startswith("darwin"):
        vendor = Path("box_agent/_vendor/mac_cua")
        expected = [
            vendor / "manifest.json",
            vendor / "cua_api.md",
            vendor / "cua_images.py",
            vendor / "cua_adapter/cua_evidence.py",
            vendor / "cua_adapter/cua_repl.mjs",
        ]
        assert assets == [f"{project / path}{os.pathsep}{path.parent}" for path in expected]
    else:
        assert assets == []
    pairs = list(zip(captured, captured[1:]))
    assert ("--collect-data", "box_agent.mcp_servers") in pairs
    runtime = archive.parent / "box-agent-runtime"
    assert not renderer_installs  # This fixture has no presentation-design bundle.
    assert (runtime / "bin/box-agent-acp").read_bytes() == b"frozen program"
    assert verify_linux_runtime._verify_external_resources(runtime) == runtime / "config/config-example.yaml"
    with tarfile.open(archive) as handle:
        names = handle.getnames()
    assert "box-agent-runtime/skills/example/scripts/helper.py" in names
    assert "box-agent-runtime/config/system_prompt.md" in names
    assert "box-agent-runtime/assets/watermark/NotoSansSC-Regular.otf" in names
    assert "box-agent-runtime/assets/watermark/NotoSansSC-OFL.txt" in names
    assert not any(name.startswith("box-agent-runtime/experts") for name in names)
    assert "box-agent-runtime/bin/_internal/box_agent/mcp_servers/native/panel_keyboard.swift" in names
    assert not any("node_modules" in name or "__pycache__" in name for name in names)
    assert not any("bin/_internal/box_agent/skills" in name or "bin/_internal/box_agent/config" in name or "bin/_internal/box_agent/experts" in name for name in names)


@pytest.mark.parametrize("missing", ["config/config-example.yaml", "skills/_manifest.json"])
def test_linux_verifier_rejects_missing_external_resources(tmp_path, missing):
    runtime = payload(tmp_path / "runtime", "fixture")
    (runtime / missing).unlink()
    with pytest.raises(RuntimeError, match="missing"):
        verify_linux_runtime._verify_external_resources(runtime)


@pytest.mark.parametrize("name", ["config", "skills"])
def test_linux_verifier_rejects_duplicate_internal_resources(tmp_path, name):
    runtime = payload(tmp_path / "runtime", "fixture")
    (runtime / "bin/_internal/box_agent" / name).mkdir(parents=True)
    with pytest.raises(RuntimeError, match="duplicate internal"):
        verify_linux_runtime._verify_external_resources(runtime)


@pytest.mark.parametrize("exe_only", [True, False])
@pytest.mark.parametrize("missing", ["skills/_manifest.json", "config/config-example.yaml"])
def test_windows_install_rejects_missing_resources_before_touching_destination(tmp_path, exe_only, missing):
    source = payload(tmp_path / "source", "new")
    target = payload(tmp_path / "target", "old")
    before = files(target)
    (source / missing).unlink()
    with pytest.raises(ValueError, match="Incomplete runtime payload"):
        build_win_runtime._install_to(source, target, exe_only)
    assert files(target) == before


@pytest.mark.parametrize("old_layout", ["internal", "external"])
def test_windows_exe_only_replaces_bin_and_resources_together_and_keeps_stable_tools(tmp_path, old_layout):
    source = payload(tmp_path / "source", "new")
    target = payload(tmp_path / "target", "old")
    tool = target / "runtime/python/python.exe"
    tool.parent.mkdir(parents=True)
    tool.write_bytes(b"stable Python")
    (target / "skills/stale.md").write_text("old-only Skill")
    (target / "experts").mkdir()
    (target / "experts/stale.md").write_text("unrelated old resource")
    if old_layout == "internal":
        internal = target / "bin/_internal/box_agent"
        internal.mkdir(parents=True)
        for name in ("skills", "config"):
            (target / name).rename(internal / name)

    build_win_runtime._install_to(source, target, True)

    assert (target / "bin/box-agent-acp.exe").read_text() == "new"
    for name in build_runtime._RUNTIME_ASSET_FILES:
        assert (target / "assets" / name).read_text() == "new"
    assert (target / "assets/fonts/NotoSansSC.ttf").read_text() == "new"
    assert (target / "skills/_manifest.json").read_text() == "new"
    assert (target / "config/config-example.yaml").read_text() == "new"
    assert not (target / "skills/stale.md").exists()
    assert (target / "experts/stale.md").read_text() == "unrelated old resource"
    assert not (target / "bin/_internal/box_agent/skills").exists()
    assert json.loads((target / "manifest.json").read_text())["version"] == "new"
    assert tool.read_bytes() == b"stable Python"
    assert not list(tmp_path.glob(".box-agent-payload-*"))


def test_windows_exe_only_publish_failure_restores_old_bin_resources_and_version(tmp_path, monkeypatch):
    source = payload(tmp_path / "source", "new")
    target = payload(tmp_path / "target", "old")
    before = files(target)
    rename = Path.rename

    def fail_manifest(self, destination):
        if self.name == "manifest.json" and self.parent.name == "new":
            raise OSError("simulated manifest publication failure")
        return rename(self, destination)

    monkeypatch.setattr(Path, "rename", fail_manifest)
    with pytest.raises(OSError, match="publication failure"):
        build_win_runtime._replace_exe_only_payload(source, target)
    assert files(target) == before
    assert not list(tmp_path.glob(".box-agent-payload-*"))


@pytest.mark.parametrize("interruption", ["after_backup", "before_publish", "after_publish"])
def test_windows_exe_only_interruption_restores_previous_payload(tmp_path, monkeypatch, interruption):
    source = payload(tmp_path / "source", "new")
    target = payload(tmp_path / "target", "old")
    before = files(target)
    rename = Path.rename

    def interrupt_config(self, destination):
        if self == target / "config" and interruption == "after_backup":
            rename(self, destination)
            raise KeyboardInterrupt("interrupted after backing up config")
        if self.name == "config" and self.parent.name == "new" and interruption != "after_backup":
            if interruption == "after_publish":
                rename(self, destination)
            raise KeyboardInterrupt("interrupted while publishing config")
        return rename(self, destination)

    monkeypatch.setattr(Path, "rename", interrupt_config)
    with pytest.raises(KeyboardInterrupt, match="interrupted"):
        build_win_runtime._install_to(source, target, True)
    assert files(target) == before
    assert not list(tmp_path.glob(".box-agent-payload-*"))


def test_windows_exe_only_build_failure_keeps_the_published_payload(tmp_path, monkeypatch):
    runtime = payload(tmp_path / "output/box-agent-runtime", "old")
    stable = runtime / "runtimes/node/marker.txt"
    stable.parent.mkdir(parents=True)
    stable.write_text("stable Node")
    before = files(runtime)

    def failed_build(bin_dir, **kwargs):
        bin_dir.mkdir(parents=True)
        (bin_dir / "box-agent-acp.exe").write_bytes(b"partial build")
        raise RuntimeError("simulated build failure")

    monkeypatch.setattr(build_win_runtime, "_ensure_win", lambda: None)
    monkeypatch.setattr(build_win_runtime, "_install_runtime_extras", lambda: None)
    monkeypatch.setattr(build_win_runtime, "_load_build_dependencies", lambda: None)
    monkeypatch.setattr(build_win_runtime, "BUILD_TOOLS_CACHE", tmp_path / "cache", raising=False)
    monkeypatch.setattr(build_win_runtime, "_run_pyinstaller", failed_build)
    monkeypatch.setattr(build_win_runtime.sys, "argv", [
        "build_win_runtime.py", "--exe-only", "--no-tar", "--output", str(runtime.parent),
    ])
    with pytest.raises(RuntimeError, match="build failure"):
        build_win_runtime.main()
    assert files(runtime) == before
    assert not list(runtime.parent.glob(".box-agent-build-*"))


@pytest.mark.parametrize("rollback_failure", ["restore", "remove", "interrupt"])
def test_windows_exe_only_incomplete_rollback_retains_old_backup_and_stable_tools(
    tmp_path, monkeypatch, rollback_failure,
):
    source = payload(tmp_path / "source", "new")
    target = payload(tmp_path / "target", "old")
    stable_tools = ("runtime/python/python.exe", "runtimes/node/marker.txt")
    for relative in stable_tools:
        tool = target / relative
        tool.parent.mkdir(parents=True)
        tool.write_text("stable tool")
    rename = Path.rename
    remove = build_win_runtime._rmtree_with_retry

    def fail_publication_or_restore(self, destination):
        if self.name == "config" and self.parent.name == "new":
            raise OSError("simulated config publication failure")
        if self.name == "skills" and self.parent.name == "old":
            if rollback_failure == "restore":
                raise PermissionError("simulated old Skills restore failure")
            if rollback_failure == "interrupt":
                raise KeyboardInterrupt("interrupted while restoring old Skills")
        return rename(self, destination)

    def fail_rollback_removal(path, **kwargs):
        if rollback_failure == "remove" and path == target / "skills":
            raise PermissionError("simulated new Skills removal failure")
        return remove(path, **kwargs)

    monkeypatch.setattr(Path, "rename", fail_publication_or_restore)
    monkeypatch.setattr(build_win_runtime, "_rmtree_with_retry", fail_rollback_removal)
    with pytest.raises(RuntimeError, match="backup retained at") as exc_info:
        build_win_runtime._replace_exe_only_payload(source, target)

    backups = list(tmp_path.glob(".box-agent-payload-*/old"))
    assert len(backups) == 1
    backup = backups[0]
    assert str(backup) in str(exc_info.value)
    assert "simulated config publication failure" in str(exc_info.value)
    expected_error = KeyboardInterrupt if rollback_failure == "interrupt" else PermissionError
    assert isinstance(exc_info.value.__cause__, expected_error)
    assert "publication failure" in str(exc_info.value.__cause__.__context__)
    assert (backup / "bin/box-agent-acp.exe").read_text() == "old"
    assert (backup / "skills/_manifest.json").read_text() == "old"
    if rollback_failure == "remove":
        assert (backup / "config/config-example.yaml").read_text() == "old"
    for relative in stable_tools:
        assert (target / relative).read_text() == "stable tool"


def test_windows_exe_only_staging_failure_keeps_old_payload_and_cleans_temporary_files(
    tmp_path, monkeypatch,
):
    source = payload(tmp_path / "source", "new")
    target = payload(tmp_path / "target", "old")
    before = files(target)
    copytree = build_win_runtime.shutil.copytree

    def failed_copy(source_path, destination, *args, **kwargs):
        if source_path == source / "skills":
            raise OSError("simulated staging failure")
        return copytree(source_path, destination, *args, **kwargs)

    monkeypatch.setattr(build_win_runtime.shutil, "copytree", failed_copy)
    with pytest.raises(OSError, match="staging failure"):
        build_win_runtime._replace_exe_only_payload(source, target)
    assert files(target) == before
    assert not list(tmp_path.glob(".box-agent-payload-*"))


@pytest.mark.parametrize("expert_source", ["absent", "shadow_module"])
def test_resource_copy_does_not_require_expert_source_tree(tmp_path, expert_source):
    project = source_tree(tmp_path / "source")
    experts = project / "box_agent/experts"
    if expert_source == "absent":
        shutil.rmtree(experts)
    else:
        (experts / "catalog.json").unlink()
        (experts / "__init__.py").write_text("raise RuntimeError('shadow')")
    runtime = tmp_path / "runtime"
    build_runtime.copy_runtime_resources(project, runtime)
    assert not (runtime / "experts").exists()
    assert (runtime / "skills/_manifest.json").is_file()


@pytest.mark.skipif(sys.platform == "win32", reason="source links require developer-mode privileges")
def test_unpublished_expert_snapshot_is_not_traversed(tmp_path):
    project = source_tree(tmp_path / "source")
    foreign = tmp_path / "private.txt"
    foreign.write_text("must not be published")
    (project / "box_agent/experts/external.txt").symlink_to(foreign)
    runtime = tmp_path / "runtime"
    build_runtime.copy_runtime_resources(project, runtime)
    assert not (runtime / "experts").exists()
    assert foreign.read_text() == "must not be published"


@pytest.mark.parametrize("hide_stdlib_toml", [False, True])
def test_wheel_omits_expert_snapshots_and_keeps_expert_module(tmp_path, monkeypatch, hide_stdlib_toml):
    from setuptools import Distribution, find_namespace_packages
    from setuptools.command.build_py import build_py
    from setuptools.config.pyprojecttoml import load_file

    pyproject = Path(__file__).resolve().parents[1] / "pyproject.toml"
    if hide_stdlib_toml:
        # Initialize setuptools' version-compatible backend, then prohibit a
        # direct stdlib import by the caller (Python 3.10 has no tomllib).
        load_file(pyproject)
        monkeypatch.setitem(sys.modules, "tomllib", None)
    config = load_file(pyproject)
    options = config["tool"]["setuptools"]
    package = tmp_path / "source/box_agent"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("")
    (package / "experts.py").write_text("EXPERT_MODULE = True\n")
    snapshots = (
        "experts/catalog.json",
        "experts/example/package/.box-agent-plugin/plugin.json",
        "experts/example/package/skills/method/references/example.txt",
        "experts/example/package/skills/method/scripts/helper.py",
    )
    expected = ("skills/example/SKILL.md", "config/config-example.yaml")
    for relative in (*snapshots, *expected, "experts/example/package/__pycache__/helper.pyc"):
        target = package / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(relative)
    discovery = options["packages"]["find"]
    packages = find_namespace_packages(
        where=str(package.parent), include=discovery["include"], exclude=discovery["exclude"],
    )
    assert not any(name == "box_agent.experts" or name.startswith("box_agent.experts.") for name in packages)
    distribution = Distribution({
        "packages": packages, "package_dir": {"": str(package.parent)},
        "package_data": options["package-data"],
        "exclude_package_data": options["exclude-package-data"],
        "include_package_data": False,
    })
    distribution.script_name = str(package.parent / "setup.py")
    command = build_py(distribution)
    command.build_lib = str(tmp_path / "build")
    command.ensure_finalized()
    command.run()
    built = Path(command.build_lib) / "box_agent"
    for relative in expected:
        assert (built / relative).read_text() == relative
    assert (built / "experts.py").is_file()
    assert not (built / "experts").exists()
