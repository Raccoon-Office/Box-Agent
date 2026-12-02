import json
from pathlib import Path
import runpy
import shutil
import subprocess

import pytest

from box_agent.artifact_publication import delivery_scope, apply_delivery_policy
from box_agent.artifact_publication import write_metadata
from box_agent.tools.engine.artifact_results import (
    _detect_file_artifacts, _detect_tool_artifacts, _snapshot_workspace_signatures,
)

REPO = Path(__file__).resolve().parents[1]
FAST = REPO / "box_agent/skills/document-skills/pptx/scripts"


@pytest.mark.parametrize("reference", ["exact", "directory", "same-basename"])
@pytest.mark.parametrize("changed", [True, False])
def test_json_output_requires_changed_file_and_exact_path(tmp_path, reference, changed):
    folder = tmp_path / "nested"
    folder.mkdir()
    target = folder / "report.html"
    target.write_text("old", encoding="utf-8")
    before = _snapshot_workspace_signatures(str(tmp_path))
    if changed:
        target.write_text("new report", encoding="utf-8")
    path = {"exact": target, "directory": folder,
            "same-basename": tmp_path / target.name}[reference]
    events = _detect_tool_artifacts(
        "call", "bash", json.dumps({"html": str(path)}, ensure_ascii=False), None,
        before, _snapshot_workspace_signatures(str(tmp_path)), str(tmp_path),
    )
    assert [event.filename for event in events] == (
        [target.name] if changed and reference == "exact" else []
    )


def test_complete_output_discovers_split_path_without_including_other_changes(tmp_path):
    folder = tmp_path / "nested"
    folder.mkdir()
    before = _snapshot_workspace_signatures(str(tmp_path))
    for name in ("报告.pdf", "other.pdf"):
        (folder / name).write_text("report")
    after = _snapshot_workspace_signatures(str(tmp_path))
    evidence = tmp_path / "complete-output.txt"
    path = "nested/报告.pdf"
    evidence.write_text("x" * 65530 + "\n" + path + "\n" + "y" * 100000)
    events = _detect_file_artifacts("call", "execute_code", (evidence,), str(tmp_path), before, after)
    assert [event.filename for event in events] == ["报告.pdf"]


def test_unrelated_output_windows_skip_repeated_artifact_scans(tmp_path, monkeypatch):
    import box_agent.tools.engine.artifact_results as artifact_results

    before = _snapshot_workspace_signatures(str(tmp_path))
    for index in range(100):
        (tmp_path / f"report_{index}.pdf").write_text("report")
    after = _snapshot_workspace_signatures(str(tmp_path))
    calls = []

    def observe(*args, **kwargs):
        calls.append(1)
        raise AssertionError("unrelated output must not trigger artifact scans")

    monkeypatch.setattr(artifact_results, "_detect_changed_files", observe)
    monkeypatch.setattr(artifact_results, "_detect_regex_artifacts", observe)
    evidence = tmp_path / ".output.txt"
    evidence.write_text("ordinary diagnostic output\n" * 40000)
    assert _detect_file_artifacts("call", "execute_code", (evidence,), str(tmp_path), before, after) == []
    assert calls == []


def test_repeated_missing_references_do_not_repeat_file_scans(tmp_path, monkeypatch):
    import box_agent.tools.engine.artifact_results as artifact_results

    before = _snapshot_workspace_signatures(str(tmp_path))
    for index in range(100):
        (tmp_path / f"report_{index}.pdf").write_text("report")
    after = _snapshot_workspace_signatures(str(tmp_path))
    calls = []
    original_regex = artifact_results._detect_regex_artifacts

    def observe(*args, **kwargs):
        calls.append(1)
        return original_regex(*args, **kwargs)

    monkeypatch.setattr(artifact_results, "_detect_regex_artifacts", observe)
    evidence = tmp_path / ".output.txt"
    evidence.write_text("[missing.pdf]\n" * 75000)
    assert _detect_file_artifacts("call", "execute_code", (evidence,), str(tmp_path), before, after) == []
    assert len(calls) == 1


def test_unreadable_complete_output_does_not_break_artifact_detection(tmp_path):
    assert _detect_file_artifacts("call", "execute_code", (tmp_path / "missing",), str(tmp_path)) == []


def test_complete_output_does_not_follow_replaced_symlink(tmp_path):
    (tmp_path / "report.pdf").write_text("report")
    actual = tmp_path / "other.txt"
    actual.write_text("[report.pdf]")
    link = tmp_path / "output.txt"
    try:
        link.symlink_to(actual)
    except OSError:
        pytest.skip("Symlinks are unavailable")
    assert _detect_file_artifacts("call", "execute_code", (link,), str(tmp_path)) == []


def test_chunk_boundary_does_not_turn_a_partial_path_into_an_artifact(tmp_path):
    target = tmp_path / "report.pdf"
    before = _snapshot_workspace_signatures(str(tmp_path))
    target.write_text("report")
    after = _snapshot_workspace_signatures(str(tmp_path))
    evidence = tmp_path / "evidence.txt"
    evidence.write_text(" " * (65536 - len("report.pdf")) + "report.pdfx")
    assert _detect_file_artifacts("call", "execute_code", (evidence,), str(tmp_path), before, after) == []


def test_complete_output_keeps_intermediate_and_outside_files_private(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    intermediate = workspace / "draft.png"
    intermediate.write_bytes(b"private image")
    write_metadata(intermediate, {"type": "intermediate_asset"})
    outside = tmp_path / "outside.pdf"
    outside.write_bytes(b"outside")
    evidence = workspace / ".output.txt"
    evidence.write_text("x" * 70000 + f"\n[draft.png] [{outside}]\n" + "y" * 70000)
    assert _detect_file_artifacts("call", "execute_code", (evidence,), str(workspace)) == []


def published(root):
    # Exercise publication policy for explicitly returned paths, not ownership
    # inference from every file currently present in the workspace.
    content = " ".join(f"[{path.relative_to(root).as_posix()}]"
                       for path in root.rglob("*") if path.is_file() and not path.name.startswith("."))
    return {event.filename for event in _detect_tool_artifacts(
        "call", "bash", content, None, {}, _snapshot_workspace_signatures(str(root)), str(root))}


def test_scope_is_explicit_local_and_has_exact_delivery_membership(tmp_path):
    root = tmp_path / "unconventional-name"
    root.mkdir()
    (root / ".artifact-delivery.json").write_text('{"schema_version":1,"default":"intermediate"}')
    paths = [root / "renamed.png", root / "ordinary.html", root / "whole-deck.png", tmp_path / "standalone.png"]
    for file in paths:
        file.write_bytes(file.name.encode())
    write_metadata(paths[2], {"type": "artifact"})
    assert published(tmp_path) == {"whole-deck.png", "standalone.png"}
    assert delivery_scope(paths[0], root) == root
    assert delivery_scope(paths[3], root) is None
    assert delivery_scope(root, root) is None
    assert apply_delivery_policy({"type": "artifact", "path": "unconventional-name/renamed.png"}, str(tmp_path))["type"] == "intermediate_asset"


def test_scoped_work_file_stays_private_after_copy_outside_deck(tmp_path):
    root = tmp_path / "deck"
    root.mkdir()
    (root / ".artifact-delivery.json").write_text('{"schema_version":1,"default":"intermediate"}')
    (root / "figure.png").write_bytes(b"private picture")
    assert published(tmp_path) == set()
    shutil.copyfile(root / "figure.png", tmp_path / "renamed.png")
    assert published(tmp_path) == set()
    write_metadata(tmp_path / "renamed.png", {"type": "artifact"})
    assert published(tmp_path) == {"renamed.png"}


def test_fast_producer_declaration_and_explicit_deliveries(tmp_path):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node required")
    code = "const d=require(process.argv[1]),fs=require('fs'),p=require('path'),r=process.argv[2];" \
           "d.declareScope(r); for(const f of ['draft.html','image.png','index.html','final.pptx','overview.png']) fs.writeFileSync(p.join(r,f),f);" \
           "for(const f of ['index.html','final.pptx','overview.png']) d.publishArtifact(p.join(r,f));"
    subprocess.run([node, "-e", code, str(FAST / "artifact_delivery.js"), str(tmp_path)], check=True)
    assert published(tmp_path) == {"index.html", "final.pptx", "overview.png"}
    before = _snapshot_workspace_signatures(str(tmp_path))
    result = subprocess.run([node, str(FAST / "artifact_delivery.js"), "publish", str(tmp_path / "image.png")],
                            check=True, capture_output=True, text=True)
    events = _detect_tool_artifacts("publish", "bash", result.stdout, None, before,
                                    _snapshot_workspace_signatures(str(tmp_path)), str(tmp_path))
    assert [event.filename for event in events] == ["image.png"]


@pytest.mark.parametrize("deliver", [False, True])
def test_contact_sheet_requires_explicit_delivery_registration(tmp_path, deliver):
    from PIL import Image
    from tests.pptx_test_support import skip_unavailable_pptx_runtime

    node = shutil.which("node")
    if not node:
        pytest.skip("Node required")
    (tmp_path / ".artifact-delivery.json").write_text('{"schema_version":1,"default":"intermediate"}')
    images = tmp_path / "pages"
    images.mkdir()
    for n, color in enumerate(["red", "blue"]):
        Image.new("RGB", (32, 18), color).save(images / f"slide-{n}.png")
    out = tmp_path / "qa/contact.png"
    result = subprocess.run([node, str(FAST / "make_contact_sheet.js"), str(images), "--out", str(out),
                             *(["--publish-artifact"] if deliver else [])], capture_output=True, text=True)
    skip_unavailable_pptx_runtime(result)
    assert result.returncode == 0, result.stderr
    assert out.is_file()
    assert published(tmp_path) == ({"contact.png"} if deliver else set())
