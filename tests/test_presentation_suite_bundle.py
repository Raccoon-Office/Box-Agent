"""The design presentation route ships exactly its working SN dependency closure."""

import hashlib
import json
from pathlib import Path
import re
import runpy
import subprocess
import sys

import pytest
import yaml

from tests.skill_bundles import requires_bundle


REPO = Path(__file__).resolve().parents[1]
SUITE = REPO / "box_agent/skills/presentation-suite"
MODULES = {"entry", "story", "tools", "standard", "dazzle", "doctor"}
NAMES = {f"sn-ppt-{name}" for name in MODULES}


@requires_bundle("presentation-suite")
def test_six_internal_methods_keep_independent_roots_and_no_unused_backends():
    paths = list((SUITE / "skills").glob("*/SKILL.md"))
    assert {path.parent.name for path in paths} == NAMES
    for path in paths:
        metadata = yaml.safe_load(path.read_text().split("---", 2)[1])
        assert metadata["metadata"]["user_visible"] is False
        assert metadata["metadata"]["allow_override"] is False
    assert not list(SUITE.rglob("workbench-runtime"))


@requires_bundle("presentation-suite")
def test_entry_routes_static_and_dynamic_without_missing_methods():
    entry = (SUITE / "skills/sn-ppt-entry/SKILL.md").read_text()
    for retired in ("web_html", "web_postprocess", "旧 `creative`", "恢复旧静态任务"):
        assert retired not in entry
    task_example = json.loads(re.findall(r"```json\n(.*?)\n```", entry, re.S)[0])
    assert task_example["choices"]["output"] == "static_html"
    assert task_example["ppt_mode"] == "standard"
    assert task_example["choices"]["static_postprocess"] == ["pptx"]
    assert "`dynamic_html` -> `sn-ppt-dazzle`" in entry
    assert "`static_html` -> `sn-ppt-standard`" in entry
    assert "ppt-fast" in entry
    assert "不承诺" in entry and "动画" in entry
    assert "pwd -P" in entry and "outline.md" in entry
    for path in (SUITE / "skills").rglob("*.md"):
        references = set(re.findall(r"sn-ppt-[a-z]+", path.read_text()))
        assert references <= NAMES, (path.relative_to(SUITE), references - NAMES)


@requires_bundle("presentation-suite")
def test_provenance_covers_every_file_and_records_integration_changes():
    source = json.loads((SUITE / "source.json").read_text())
    assert source["revision"] == "e82cdb296b880a79a50711bc2937bf70b2222dc3"
    assert source["modules"] == sorted(NAMES)
    assert "entry-two-outputs" in source["overlays"]
    assert "/Users/" not in json.dumps(source)
    actual = {p.relative_to(SUITE).as_posix() for p in SUITE.rglob("*")
              if p.is_file() and not {"__pycache__", "node_modules"}.intersection(p.parts)}
    assert actual == set(source["files"]) | {"source.json"}
    for relative, record in source["files"].items():
        data = (SUITE / relative).read_bytes()
        try:
            data.decode("utf-8")
        except UnicodeDecodeError:
            pass
        else:
            data = data.replace(b"\r\n", b"\n")
        assert hashlib.sha256(data).hexdigest() == record["sha256"], relative
        assert re.fullmatch(r"[a-f0-9]{64}", record["source_sha256"])


@requires_bundle("presentation-suite")
def test_fonts_and_exporter_imports_remain_resolvable():
    fonts = REPO / "box_agent/assets/fonts"
    catalog = json.loads((fonts / "catalog.json").read_text())["fonts"]
    assert (fonts / "OFL-1.1.txt").is_file()
    assert not (SUITE / "fonts").exists()
    assert (SUITE / "THIRD_PARTY_NOTICES.md").is_file()
    font_helper = runpy.run_path(str(SUITE / "skills/sn-ppt-standard/scripts/font_bundle.py"))
    assert fonts in font_helper["_font_source_dirs"]()
    cdn = "https://sta-volc.xiaohuanxiong.com/office-agent/agent-resources/fonts/"
    for family, entry in catalog.items():
        faces = entry if isinstance(entry, list) else [entry]
        assert faces
        styles = set()
        for face in faces:
            assert face["url"].startswith(cdn)
            relative = face["url"].removeprefix(cdn)
            name = relative.rsplit("/", 1)[1]
            weight, style = face.get("weight", 400), face.get("style", "normal")
            assert type(weight) is int and 1 <= weight <= 1000
            assert style in {"normal", "italic", "oblique"}
            assert (weight, style) not in styles, family
            styles.add((weight, style))
            # r1 字族子目录中的字体只供按需下载，不随演示文稿打包。
            if re.fullmatch(r"presentation-r1/[\w-]+/[\w.-]+\.(ttf|otf)", relative):
                assert "bundledFile" not in face
                assert face["license"] in {"OFL-1.1", "Apache-2.0", "LicenseRef-DejaVu"}
            else:
                assert any(name in item.source_names for item in font_helper["FAMILY_FACES"][family])
                assert face["license"] == font_helper["FONT_LICENSES"][family]["license"] == "OFL-1.1"
            assert re.fullmatch("[0-9a-f]{64}", face["sha256"])
            if "bundledFile" in face:
                assert face["bundledFile"] == name
                assert hashlib.sha256((fonts / name).read_bytes()).hexdigest() == face["sha256"]
            else:
                assert not (fonts / name).exists()
    exporter = SUITE / "skills/sn-ppt-standard/scripts/export_pptx"
    assert (exporter / "package-lock.json").is_file()
    for module in exporter.rglob("*.mjs"):
        if "node_modules" in module.parts:
            continue
        for specifier in re.findall(r"(?:from\s*|import\s*\()['\"](\.[^'\"]+)['\"]", module.read_text()):
            assert (module.parent / specifier).is_file(), (module, specifier)
    for relative in ["skills/sn-ppt-standard/assets/vendor/echarts.min.js", "skills/sn-ppt-dazzle/scripts/render_deck.py"]:
        assert (SUITE / relative).is_file()


@requires_bundle("presentation-suite")
def test_static_echarts_notices_ship_with_original_sources_and_resolvable_paths():
    provenance = json.loads((SUITE / "source.json").read_text())
    notice = (SUITE / "THIRD_PARTY_NOTICES.md").read_text()
    license_root = "skills/sn-ppt-standard/assets/licenses/echarts-5.5.0"
    for relative in ("LICENSE", "NOTICE", "licenses/LICENSE-d3"):
        bundled = f"{license_root}/{relative}"
        assert (SUITE / bundled).is_file(), bundled
        record = provenance["files"][bundled]
        assert record["source_url"] == f"https://raw.githubusercontent.com/apache/echarts/5.5.0/{relative}"
        assert (SUITE / bundled).read_bytes() == (REPO / record["input_path"]).read_bytes()
        assert record["source_sha256"] == record["sha256"]
    assert "echarts-5.5.0/LICENSE" in notice
    assert "echarts-5.5.0/NOTICE" in notice
    assert "echarts-5.5.0/licenses/LICENSE-d3" in notice
    for relative in re.findall(r"`([^`]+)`", notice):
        assert (SUITE / relative).exists(), relative
    assert "sn-ppt-web" not in notice
    assert "does not grant a license to SN-owned code" in notice


@requires_bundle("presentation-suite")
def test_doctor_checks_the_shipped_static_and_dynamic_renderers(monkeypatch, capsys):
    namespace = runpy.run_path(str(SUITE / "skills/sn-ppt-doctor/ppt_doctor/check_environment.py"))
    main = namespace["main"]
    state = main.__globals__
    renderer_dirs = []
    export_dirs = []

    def browser_probe(directory):
        renderer_dirs.append(directory)
        return {"status": "available", "python_package": True, "browser_present": True, "launchable": True}

    def exporter_probe(directory):
        export_dirs.append(directory)
        return {"status": "available", "script_present": (directory / "html_to_pptx.mjs").is_file()}

    monkeypatch.setitem(state, "playwright_chromium_status", browser_probe)
    monkeypatch.setitem(state, "html_to_pptx_status", exporter_probe)
    monkeypatch.setitem(state, "_load_ppt_env", lambda _: {})
    monkeypatch.setitem(state, "_bundled_media", lambda *_: {})
    monkeypatch.setitem(state, "module_available", lambda _: True)
    monkeypatch.setitem(state, "node_version", lambda: "test-node")
    monkeypatch.setattr(sys, "argv", ["doctor"])
    assert main() == 0
    report = json.loads(capsys.readouterr().out)
    assert renderer_dirs == [SUITE / "skills/sn-ppt-standard"]
    assert export_dirs == [SUITE / "skills/sn-ppt-standard/scripts/export_pptx"]
    assert report["standard_html"]["status"] == "available"
    assert report["dynamic_renderer"] is True
    assert report["html_to_pptx"] is True
    assert "workbench_runtime" not in report
    assert "python_pptx" not in report


@requires_bundle("presentation-suite")
def test_git_source_packaging_includes_all_vendored_resources():
    source = json.loads((SUITE / "source.json").read_text())
    paths = [str((SUITE / relative).relative_to(REPO)) for relative in source["files"]]
    checked = subprocess.run(["git", "check-ignore", "--no-index", "--stdin"], cwd=REPO,
                             input="\n".join(paths), text=True, capture_output=True, check=False)
    assert checked.returncode in (0, 1), checked.stderr
    assert not checked.stdout.strip(), checked.stdout


@requires_bundle("presentation-suite")
def test_dynamic_method_uses_box_native_tools_and_common_media_fallback():
    dynamic = (SUITE / "skills/sn-ppt-dazzle/SKILL.md").read_text()
    assert "inspect_images" in dynamic and "generate_image" in dynamic
    assert "vision_analyze" not in dynamic
    assert "capability-policy.md" in dynamic
    assert "BOX_AGENT_PROJECT_FONTS" in dynamic
    assert "Google Fonts" not in dynamic


@requires_bundle("presentation-suite")
def test_bundled_image_inspection_instructions_use_the_public_tool_arguments():
    contract = (SUITE / "skills/sn-ppt-standard/references/box-agent-tool-contract.md").read_text()
    assert "inspect_images(image_paths=[...], question=...)" in contract
    for path in (SUITE / "skills").rglob("*.md"):
        text = path.read_text()
        for arguments in re.findall(r"\binspect_images\(([^)]*)\)", text):
            assert set(re.findall(r"(\w+)\s*=", arguments)) == {"image_paths", "question"}, path
    assert "IMAGE_NATIVE_UNSUPPORTED" not in contract
    assert "`proxy`" not in contract


def _sync_function():
    namespace = runpy.run_path(str(REPO / "scripts/sync_presentation_suite.py"))
    return namespace["sync_suite"]


@pytest.fixture
def source_repo(tmp_path, monkeypatch):
    # Isolate git pinning/publication from the separately tested real content overlays.
    sync = _sync_function()
    monkeypatch.setitem(sync.__globals__, "_apply_integration_overlay", lambda _, data: data)
    monkeypatch.setitem(sync.__globals__, "_host_playwright_overlay", lambda _, data: data)
    monkeypatch.setitem(sync.__globals__, "_host_chromium_preparation_overlay", lambda _, data: data)
    monkeypatch.setitem(sync.__globals__, "_image_inspection_recovery_overlay", lambda _, data: data)
    monkeypatch.setitem(sync.__globals__, "_image_inspection_question_overlay", lambda _, data: data)
    monkeypatch.setitem(sync.__globals__, "_windows_compat_overlay", lambda _, data: data)
    monkeypatch.setitem(sync.__globals__, "_canvas_dimensions_overlay", lambda _, data: data)
    monkeypatch.setitem(sync.__globals__, "_runtime_fonts_overlay", lambda _, data: data)
    monkeypatch.setitem(sync.__globals__, "_background_job_tools_overlay", lambda _, data: data)
    repo = tmp_path / "upstream"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    for name in NAMES:
        path = repo / "skills" / name / "SKILL.md"
        path.parent.mkdir(parents=True)
        path.write_text(f"---\nname: {name}\ndescription: Pinned method\n---\nOriginal upstream body\n")
    for relative in ["webui/bundled/fonts/OFL-1.1.txt", "webui/THIRD_PARTY_NOTICES.md",
                     "skills/sn-ppt-standard/requirements.txt"]:
        path = repo / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("tracked resource\n")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=Fixture", "-c",
                    "user.email=fixture@example.invalid", "commit", "-qm", "fixture"], check=True)
    revision = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
    return sync, repo, revision


def test_sync_uses_pinned_tracked_content_and_repeats_without_local_state(source_repo, tmp_path):
    sync, repo, revision = source_repo
    (repo / "skills/sn-ppt-entry/SKILL.md").write_text("uncommitted change")
    (repo / "skills/sn-ppt-entry/local.env").write_text("untracked sentinel")
    destination = tmp_path / "bundle"
    first = sync(repo, revision, destination)
    before = {p.relative_to(destination): p.read_bytes() for p in destination.rglob("*") if p.is_file()}
    second = sync(repo, revision, destination)
    after = {p.relative_to(destination): p.read_bytes() for p in destination.rglob("*") if p.is_file()}
    assert first == second and before == after
    assert "Original upstream body" in (destination / "skills/sn-ppt-entry/SKILL.md").read_text()
    assert not (destination / "skills/sn-ppt-entry/local.env").exists()
    assert not (destination / "skills/sn-ppt-web").exists()
    assert not (destination / "fonts").exists()
    assert (destination / "skills/sn-ppt-standard/requirements.txt").is_file()
    for relative in ("LICENSE", "NOTICE", "licenses/LICENSE-d3"):
        path = f"skills/sn-ppt-standard/assets/licenses/echarts-5.5.0/{relative}"
        record = first["files"][path]
        assert record["source_url"].endswith(f"/5.5.0/{relative}")
        assert (destination / path).read_bytes() == (REPO / record["input_path"]).read_text(encoding="utf-8").encode("utf-8")


@requires_bundle("presentation-suite")
def test_refresh_removes_only_fonts_that_already_moved_to_runtime(tmp_path):
    namespace = runpy.run_path(str(REPO / "scripts/sync_presentation_suite.py"))
    refresh = namespace["refresh_host_overlays"]
    source = json.loads((SUITE / "source.json").read_text())
    source["overlays"] = source["overlays"][:source["overlays"].index("runtime-fonts")]
    relative = "fonts/OFL-1.1.txt"
    original = (REPO / "box_agent/assets" / relative).read_bytes()
    file = tmp_path / relative
    file.parent.mkdir()
    for content in (b"unmigrated", original):
        source["files"] = {relative: {"sha256": hashlib.sha256(content).hexdigest()}}
        (tmp_path / "source.json").write_text(json.dumps(source))
        file.write_bytes(content)
        if content != original:
            with pytest.raises(ValueError, match="Missing matching runtime font"):
                refresh(tmp_path)
            assert file.read_bytes() == content
    updated = refresh(tmp_path)
    assert relative not in updated["files"] and not file.exists()
    assert refresh(tmp_path) == updated


def test_modified_license_input_preserves_previous_generated_bundle(source_repo, tmp_path, monkeypatch):
    sync, repo, revision = source_repo
    destination = tmp_path / "bundle"
    sync(repo, revision, destination)
    previous = (destination / "source.json").read_bytes()
    inputs = tmp_path / "license-inputs"
    for relative in ("LICENSE", "NOTICE", "licenses/LICENSE-d3"):
        target = inputs / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes((REPO / "scripts/presentation_suite_licenses/echarts-5.5.0" / relative).read_bytes())
    (inputs / "NOTICE").write_text("unreviewed license change")
    monkeypatch.setitem(sync.__globals__, "LICENSE_INPUT_DIR", inputs)
    with pytest.raises(ValueError, match="license input needs review"):
        sync(repo, revision, destination)
    assert (destination / "source.json").read_bytes() == previous


def test_sync_refuses_unmanaged_destination_without_touching_it(source_repo, tmp_path):
    sync, repo, revision = source_repo
    destination = tmp_path / "user-directory"
    destination.mkdir()
    sentinel = destination / "user.txt"
    sentinel.write_text("keep")
    with pytest.raises(ValueError, match="managed"):
        sync(repo, revision, destination)
    assert sentinel.read_text() == "keep"


def test_incomplete_revision_preserves_previous_generated_bundle(source_repo, tmp_path):
    sync, repo, revision = source_repo
    destination = tmp_path / "bundle"
    sync(repo, revision, destination)
    previous = (destination / "source.json").read_bytes()
    subprocess.run(["git", "-C", str(repo), "rm", "-q", "skills/sn-ppt-entry/SKILL.md"], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=Fixture", "-c",
                    "user.email=fixture@example.invalid", "commit", "-qm", "incomplete"], check=True)
    incomplete = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
    with pytest.raises(ValueError, match="missing required"):
        sync(repo, incomplete, destination)
    assert (destination / "source.json").read_bytes() == previous
    assert (destination / "skills/sn-ppt-entry/SKILL.md").is_file()


def test_upstream_route_drift_requires_review_before_overlay():
    overlay = _sync_function().__globals__["_apply_integration_overlay"]
    with pytest.raises(ValueError, match="needs review"):
        overlay("skills/sn-ppt-story/SKILL.md", b"unreviewed upstream routing changes")


@requires_bundle("presentation-suite")
def test_static_runtime_upgrade_requires_matching_license_review():
    overlay = _sync_function().__globals__["_apply_integration_overlay"]
    relative = "skills/sn-ppt-standard/assets/vendor/echarts.min.js"
    data = (SUITE / relative).read_bytes()
    assert overlay(relative, data) == data
    with pytest.raises(ValueError, match="ECharts runtime version needs review"):
        overlay(relative, data.replace(b'5.5.0', b'5.6.0'))


@requires_bundle("presentation-suite")
def test_completed_export_directory_refresh_is_idempotent(tmp_path):
    namespace = runpy.run_path(str(REPO / "scripts/sync_presentation_suite.py"))
    source = json.loads((SUITE / "source.json").read_text())
    # Model a completed production overlay chain, independent of local candidate markers.
    source["overlays"] = list(namespace["OVERLAYS"])
    paths = ("skills/sn-ppt-standard/scripts/export_pptx/html_to_pptx.mjs",
             "skills/sn-ppt-standard/references/box-agent-tool-contract.md")
    source["files"] = {relative: source["files"][relative] for relative in paths}
    bundle = tmp_path / "bundle"
    for relative in paths:
        target = bundle / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes((SUITE / relative).read_bytes())
    marker = bundle / "source.json"
    marker.write_text(json.dumps(source))
    before = {p.relative_to(bundle): p.read_bytes() for p in bundle.rglob("*") if p.is_file()}
    first = namespace["refresh_host_overlays"](bundle)
    second = namespace["refresh_host_overlays"](bundle)
    after = {p.relative_to(bundle): p.read_bytes() for p in bundle.rglob("*") if p.is_file()}
    assert first == second == source
    assert before == after


@pytest.mark.parametrize("relative", (
    "html_to_pptx.mjs", "lib/cli_guards.mjs", "lib/dom_extractor.mjs",
    "lib/image_downloader.mjs", "lib/pptx_builder.mjs",
    "test/test_export_contract_regression.mjs",
))
def test_export_directory_overlay_requires_review_on_upstream_drift(relative):
    namespace = runpy.run_path(str(REPO / "scripts/presentation_suite_overlays/export_page_directories.py"))
    path = "skills/sn-ppt-standard/scripts/export_pptx/" + relative
    with pytest.raises(ValueError, match="export page directory overlay needs review"):
        namespace["apply"](path, b"changed upstream source\n")


def test_export_directory_refresh_does_not_bless_unrecorded_local_edits(tmp_path, monkeypatch):
    namespace = runpy.run_path(str(REPO / "scripts/sync_presentation_suite.py"))
    relative = "skills/sn-ppt-standard/scripts/export_pptx/html_to_pptx.mjs"
    original = b"reviewed input\n"
    bundle = tmp_path / "bundle"
    target = bundle / relative
    target.parent.mkdir(parents=True)
    target.write_bytes(original + b"unrecorded local edit\n")
    export_index = namespace["OVERLAYS"].index("source-relative-pptx-page-directories")
    monkeypatch.setitem(namespace["refresh_host_overlays"].__globals__, "OVERLAYS", namespace["OVERLAYS"][:export_index + 1])
    record = {
        "name": namespace["BUNDLE_NAME"], "revision": namespace["PINNED_REVISION"],
        "overlays": namespace["OVERLAYS"][:export_index],
        "files": {relative: {"sha256": hashlib.sha256(original).hexdigest()}},
    }
    marker = bundle / "source.json"
    marker.write_text(json.dumps(record))
    before = marker.read_bytes(), target.read_bytes()
    with pytest.raises(ValueError, match="differs from its provenance"):
        namespace["refresh_host_overlays"](bundle)
    assert (marker.read_bytes(), target.read_bytes()) == before


def _image_recovery_overlay():
    return runpy.run_path(str(REPO / "scripts/presentation_suite_overlays/image_inspection_recovery.py"))


@requires_bundle("presentation-suite")
def test_image_recovery_refresh_preserves_rules_and_repeats_without_changes(tmp_path, monkeypatch):
    sync = runpy.run_path(str(REPO / "scripts/sync_presentation_suite.py"))
    overlay = _image_recovery_overlay()
    source = json.loads((SUITE / "source.json").read_text())
    recovery_end = sync["OVERLAYS"].index("bounded-image-inspection-recovery") + 1
    # Exercise the historical incremental update independently of later overlays
    # which add files and therefore require a complete source sync.
    monkeypatch.setitem(sync["refresh_host_overlays"].__globals__, "OVERLAYS", sync["OVERLAYS"][:recovery_end])
    source["overlays"] = sync["OVERLAYS"][:recovery_end - 1]
    source["files"] = {path: source["files"][path] for path in overlay["REPLACEMENTS"]}
    bundle = tmp_path / "bundle"
    expected = {}
    for relative, (old, new) in overlay["REPLACEMENTS"].items():
        expected[relative] = (SUITE / relative).read_text(encoding="utf-8").encode("utf-8")
        previous = expected[relative].decode().replace(new, old, 1).encode()
        target = bundle / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(previous)
        source["files"][relative]["sha256"] = hashlib.sha256(previous).hexdigest()
    marker = bundle / "source.json"
    marker.write_text(json.dumps(source))
    first = sync["refresh_host_overlays"](bundle)
    first_marker = marker.read_bytes()
    assert first["overlays"][-1] == "bounded-image-inspection-recovery"
    for relative, content in expected.items():
        assert (bundle / relative).read_bytes() == content
        assert b"visual_unverified" in content
        assert first["files"][relative]["sha256"] == hashlib.sha256(content).hexdigest()
        assert first["files"][relative]["source_sha256"] == source["files"][relative]["source_sha256"]
    assert sync["refresh_host_overlays"](bundle) == first
    assert marker.read_bytes() == first_marker
    # A later undocumented edit must still fail instead of being blessed.
    target.write_bytes(target.read_bytes() + b"unrecorded change\n")
    with pytest.raises(ValueError, match="differs from its provenance"):
        sync["refresh_host_overlays"](bundle)
    assert marker.read_bytes() == first_marker


@requires_bundle("presentation-suite")
def test_overlay_refresh_rejects_uncommitted_candidate_markers(tmp_path):
    sync = runpy.run_path(str(REPO / "scripts/sync_presentation_suite.py"))
    source = json.loads((SUITE / "source.json").read_text())
    source["overlays"] = [*sync["OVERLAYS"], "test-only-uncommitted-candidate:unpublished"]
    marker = tmp_path / "source.json"
    marker.write_text(json.dumps(source))
    before = marker.read_bytes()
    with pytest.raises(ValueError, match="requires a full sync"):
        sync["refresh_host_overlays"](tmp_path)
    assert marker.read_bytes() == before


@requires_bundle("presentation-suite")
def test_windows_overlay_requires_full_sync_without_blessing_missing_helpers(tmp_path):
    sync = runpy.run_path(str(REPO / "scripts/sync_presentation_suite.py"))
    source = json.loads((SUITE / "source.json").read_text())
    source["overlays"] = sync["OVERLAYS"][:sync["OVERLAYS"].index("native-windows-rendering")]
    marker = tmp_path / "source.json"
    marker.write_text(json.dumps(source))
    before = marker.read_bytes()
    with pytest.raises(ValueError, match="requires a full sync"):
        sync["refresh_host_overlays"](tmp_path)
    assert marker.read_bytes() == before


def test_full_sync_also_applies_image_recovery_policy(source_repo, tmp_path, monkeypatch):
    sync, repo, _ = source_repo
    overlay = _image_recovery_overlay()
    monkeypatch.setitem(sync.__globals__, "_image_inspection_recovery_overlay", overlay["apply"])
    for relative, (old, _) in overlay["REPLACEMENTS"].items():
        path = repo / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        prefix = path.read_text() if path.exists() else ""
        path.write_text(prefix + old + "\n")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=Fixture", "-c",
                    "user.email=fixture@example.invalid", "commit", "-qm", "recovery fixture"], check=True)
    revision = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
    destination = tmp_path / "regenerated"
    source = sync(repo, revision, destination)
    for relative in overlay["REPLACEMENTS"]:
        data = (destination / relative).read_bytes()
        assert b"visual_unverified" in data
        assert source["files"][relative]["sha256"] == hashlib.sha256(data).hexdigest()


@pytest.mark.parametrize("relative", [
    "skills/sn-ppt-standard/SKILL.md",
    "skills/sn-ppt-standard/references/box-agent-tool-contract.md",
])
def test_standard_instruction_overlays_reject_unreviewed_source(relative):
    with pytest.raises(ValueError, match="needs review"):
        _image_recovery_overlay()["apply"](relative, b"changed upstream policy\n")
    with pytest.raises(ValueError, match="needs review"):
        _sync_function().__globals__["_background_job_tools_overlay"](relative, b"changed upstream policy\n")


def _presentation_instruction_sources():
    overlay = runpy.run_path(str(REPO / "scripts/presentation_suite_overlays/host_chromium_preparation.py"))
    sources = {}
    for relative, replacements in overlay["REPLACEMENTS"].items():
        text = (SUITE / relative).read_text()
        for old, new in reversed(replacements):
            assert text.count(new) == 1, relative
            text = text.replace(new, old, 1)
        if relative == "skills/sn-ppt-standard/SKILL.md":
            text = text.replace("sub_agent(task, run_in_background)",
                                "sub_agent(title, task, skills, required_tools, files, write_scope, budget)")
            text = text.replace("在 `task` 中列出独占输出路径", "使用精确 `write_scope`")
            text = text.replace("路径、`task` 规则", "路径、`files/write_scope` 规则")
        sources[relative] = text.encode()
    return overlay, sources


@requires_bundle("presentation-suite")
def test_chromium_and_tool_refresh_is_reproducible_and_rejects_drift(tmp_path):
    sync = runpy.run_path(str(REPO / "scripts/sync_presentation_suite.py"))
    overlay, sources = _presentation_instruction_sources()
    files = {}
    for relative, data in sources.items():
        target = tmp_path / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        digest = hashlib.sha256(data).hexdigest()
        files[relative] = {"source_sha256": digest, "sha256": digest}
    marker = tmp_path / "source.json"
    marker.write_text(json.dumps({"name": sync["BUNDLE_NAME"], "revision": sync["PINNED_REVISION"],
        "overlays": sync["OVERLAYS"][:sync["OVERLAYS"].index("host-chromium-preparation")],
        "files": files}))
    first = sync["refresh_host_overlays"](tmp_path)
    for relative, data in sources.items():
        expected = (SUITE / relative).read_bytes()
        assert (tmp_path / relative).read_bytes() == expected
        assert first["files"][relative]["sha256"] == hashlib.sha256(expected).hexdigest()
        assert first["files"][relative]["source_sha256"] == hashlib.sha256(data).hexdigest()
    assert sync["refresh_host_overlays"](tmp_path) == first
    target.write_bytes(target.read_bytes() + b"unrecorded drift\n")
    with pytest.raises(ValueError, match="differs from its provenance"):
        sync["refresh_host_overlays"](tmp_path)
    for relative in sources:
        with pytest.raises(ValueError, match="needs review"):
            overlay["apply"](relative, b"unreviewed upstream source")


@requires_bundle("presentation-suite")
def test_full_sync_applies_chromium_and_tool_instructions(source_repo, tmp_path, monkeypatch):
    sync, repo, _ = source_repo
    overlay, sources = _presentation_instruction_sources()
    monkeypatch.setitem(sync.__globals__, "_host_chromium_preparation_overlay", overlay["apply"])
    monkeypatch.setitem(sync.__globals__, "_background_job_tools_overlay",
                        _sync_function().__globals__["_background_job_tools_overlay"])
    for relative, data in sources.items():
        target = repo / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=Fixture", "-c",
                    "user.email=fixture@example.invalid", "commit", "-qm", "Chromium fixture"], check=True)
    revision = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
    destination = tmp_path / "regenerated"
    result = sync(repo, revision, destination)
    assert "host-chromium-preparation" in result["overlays"]
    assert "background-job-tools" in result["overlays"]
    for relative in sources:
        expected = (SUITE / relative).read_bytes()
        assert (destination / relative).read_bytes() == expected
        assert result["files"][relative]["sha256"] == hashlib.sha256(expected).hexdigest()
