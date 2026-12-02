"""Keep Office preview evidence and document cleanup scoped to the invocation."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import office_render
import review
import verify
from text_verification import compare_rendered_pages, extract_pdf_pages, numeric_tokens


@pytest.mark.parametrize(
    "rot_available, other_decks, matching_document",
    [
        (True, 0, True),
        pytest.param(False, 0, True, id="rot-unavailable-shared-empty-app"),
        (False, 1, True),
        (True, 1, False),
    ],
)
def test_powerpoint_worker_only_closes_its_document(
    tmp_path, monkeypatch, rot_available, other_decks, matching_document,
):
    class ComError(Exception):
        pass

    source = (tmp_path / "office-input.pptx").resolve()
    target = tmp_path / "presentation.pdf"
    opened_path = source if matching_document else tmp_path / "existing-user-deck.pptx"
    presentation = Mock(FullName=str(opened_path))
    presentations = Mock(Count=other_decks)
    presentations.Open.return_value = presentation
    app = Mock(Version="16.0", Presentations=presentations)
    client = Mock()
    client.DispatchEx.return_value = app
    client.GetActiveObject.return_value = app
    if not rot_available:
        client.GetActiveObject.side_effect = ComError()
    monkeypatch.setitem(sys.modules, "win32com", SimpleNamespace(client=client))
    monkeypatch.setitem(sys.modules, "pywintypes", SimpleNamespace(com_error=ComError))

    if matching_document:
        assert office_render.export_pdf(source, target) == "16.0"
        presentation.SaveCopyAs.assert_called_once_with(str(target), 32)
        presentation.Close.assert_called_once_with()
    else:
        with pytest.raises(RuntimeError, match="临时副本"):
            office_render.export_pdf(source, target)
        presentation.SaveCopyAs.assert_not_called()
        presentation.Close.assert_not_called()
    presentations.Open.assert_called_once_with(str(source), -1, 0, 0)
    if rot_available:
        client.DispatchEx.assert_not_called()
    else:
        client.DispatchEx.assert_called_once_with("PowerPoint.Application")
    app.Quit.assert_not_called()


@pytest.mark.skipif(os.name != "nt", reason="PowerPoint subprocess is Windows-only")
def test_timed_out_powerpoint_worker_cannot_return_a_partial_pdf(tmp_path, monkeypatch):
    source = tmp_path / "original.pptx"
    source.write_bytes(b"deck")
    working = tmp_path / "isolated"
    working.mkdir()

    def timeout(command, **options):
        assert Path(command[-2]).read_bytes() == source.read_bytes()
        assert Path(command[-2]) != source
        assert options["timeout"] == verify.RENDER_TIMEOUT
        Path(command[-1]).write_bytes(b"interrupted PDF")
        raise subprocess.TimeoutExpired(command, options["timeout"])

    runner = Mock(side_effect=timeout)
    monkeypatch.setattr(verify.subprocess, "run", runner)
    with pytest.raises(ValueError, match="超时"):
        verify._powerpoint_pdf(source, working, verify.file_hash(source))
    runner.assert_called_once()
    assert source.read_bytes() == b"deck"


def test_preview_reuse_records_actual_backend_and_invalidates_on_switch(tmp_path, monkeypatch):
    from PIL import Image

    source = tmp_path / "presentation.pptx"
    source.write_bytes(b"test source")
    output = tmp_path / "preview"
    render = Mock(side_effect=lambda *_: (tmp_path / "actual.pdf", "7.5"))
    office = Mock(side_effect=lambda *_: (tmp_path / "actual.pdf", "16.0"))
    (tmp_path / "actual.pdf").touch()
    monkeypatch.setattr(verify, "_libreoffice_pdf", render)
    monkeypatch.setattr(verify, "_powerpoint_pdf", office)
    monkeypatch.setattr(verify, "executable", lambda name: name)
    monkeypatch.setattr(verify, "verify_pptx", lambda _: {
        "slides": 1, "chart_verification": [], "sha256": verify.file_hash(source),
    })
    monkeypatch.setattr(verify, "pptx_text_pages", lambda _: [["数据 12.5%"]])
    monkeypatch.setattr(verify, "extract_pdf_pages", lambda *_, **__: ["数据 12.5%"])
    monkeypatch.setattr(verify.subprocess, "run", lambda argv, **_: Image.new(
        "RGB", (32, 18), "white",
    ).save(argv[-1] + "-1.png"))

    monkeypatch.delenv("BOX_AGENT_PPTX_RENDERER", raising=False)
    assert verify.preview_pptx(source, output)["renderer"]["backend"] == "libreoffice"
    assert verify.preview_pptx(source, output)["reused"] is True
    monkeypatch.setenv("BOX_AGENT_PPTX_RENDERER", "powerpoint")
    expected = {"backend": "powerpoint", "version": "16.0"}
    assert verify.preview_pptx(source, output)["renderer"] == expected
    assert json.loads((output / "manifest.json").read_text(encoding="utf-8"))["renderer"] == expected
    assert verify.preview_pptx(source, output)["reused"] is True
    render.assert_called_once()
    office.assert_called_once()


@pytest.fixture
def diagnostic_preview(tmp_path, monkeypatch):
    from PIL import Image

    source = tmp_path / "presentation.pptx"
    source.write_bytes(b"test source")
    pdf = tmp_path / "actual.pdf"
    pdf.write_bytes(b"rendered PDF fixture")
    rendered = ["实际 12", "阈值 +5"]

    def raster(args, **_):
        for page in range(1, 3):
            with Image.new("RGB", (32, 18), "white") as image:
                image.save(f"{args[-1]}-{page}.png")

    monkeypatch.setenv("BOX_AGENT_PPTX_RENDERER", "powerpoint")
    monkeypatch.setattr(verify, "_powerpoint_pdf", lambda *_: (pdf, "16.0"))
    monkeypatch.setattr(verify, "executable", lambda name: name)
    monkeypatch.setattr(verify, "verify_pptx", lambda _: {
        "slides": 2, "chart_verification": [], "sha256": verify.file_hash(source),
    })
    monkeypatch.setattr(verify, "pptx_text_pages", lambda _: [["实际 12"], ["阈值 +5"]])
    monkeypatch.setattr(verify, "extract_pdf_pages", lambda *_, **__: rendered)
    monkeypatch.setattr(verify.subprocess, "run", raster)
    return source, pdf, rendered


def test_preview_result_survives_retention_denial_during_temporary_cleanup(diagnostic_preview, monkeypatch):
    source, _, rendered = diagnostic_preview
    output = source.parent / "preview"
    original_rmtree = shutil.rmtree

    def deny_stage_cleanup(path, *args, **kwargs):
        if Path(path).name.startswith(".sn-ppt-preview-"):
            raise PermissionError("CHAT_REFERENCE_PROTECTED: retention scan incomplete")
        return original_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(shutil, "rmtree", deny_stage_cleanup)
    result = verify.preview_pptx(source, output)
    assert result["renderer"] == {"backend": "powerpoint", "version": "16.0"}
    assert result["source_sha256"] == verify.file_hash(source)
    assert (source.parent / "qa" / "visual_review.json").is_file()
    warning, = result["cleanup_warnings"]
    assert warning["code"] == "CHAT_REFERENCE_PROTECTED"
    assert Path(warning["directory"]).is_dir()
    previous = (output / "manifest.json").read_bytes()

    source.write_bytes(b"changed deck")
    rendered[1] = "阈值 5"
    with pytest.raises(ValueError, match=r"第 \[2\] 页实际渲染缺字或数值变化"):
        verify.preview_pptx(source, output)
    assert (output / "manifest.json").read_bytes() == previous


def deny_new_preview_move(monkeypatch, output, message="CHAT_REFERENCE_PROTECTED: preview move denied"):
    rename = Path.rename

    def deny_move(path, target):
        if Path(target) == output and path.name == "output" and path.parent.name.startswith(".sn-ppt-preview-"):
            raise PermissionError(message)
        return rename(path, target)

    monkeypatch.setattr(Path, "rename", deny_move)


def test_new_preview_publishes_verified_copy_and_preserves_move_protected_stage(diagnostic_preview, monkeypatch):
    source, pdf, _ = diagnostic_preview
    output = source.parent / "preview"
    deny_new_preview_move(monkeypatch, output)
    result = verify.preview_pptx(source, output)
    warning, = result["publication_warnings"]
    stage = Path(warning["retained_source"])
    assert warning["code"] == "CHAT_REFERENCE_PROTECTED" and warning["action"] == "verified_copy"
    assert Path(warning["destination"]) == output
    assert output.is_dir() and stage.is_dir()
    assert verify._manifest(source, output) == verify._manifest(source, stage)
    assert (output / "presentation.pdf").read_bytes() == (stage / "presentation.pdf").read_bytes() == pdf.read_bytes()
    assert (source.parent / "qa" / "visual_review.json").is_file()


def test_other_preview_move_permission_errors_still_fail(diagnostic_preview, monkeypatch):
    source, _, _ = diagnostic_preview
    output = source.parent / "preview"
    deny_new_preview_move(monkeypatch, output, "ordinary permission denial")
    with pytest.raises(PermissionError, match="ordinary permission denial"):
        verify.preview_pptx(source, output)
    assert not output.exists()
    assert not (source.parent / "qa" / "visual_review.json").exists()


def test_guard_denial_does_not_copy_over_an_existing_preview(diagnostic_preview, monkeypatch):
    source, _, _ = diagnostic_preview
    output = source.parent / "preview"
    verify.preview_pptx(source, output)
    before = {path.name: path.read_bytes() for path in output.iterdir()}
    source.write_bytes(b"new presentation")
    replace = Path.replace

    def deny_replacement(path, target):
        if path.name == "output" and Path(target) == output:
            raise PermissionError("CHAT_REFERENCE_PROTECTED: existing preview move denied")
        return replace(path, target)

    monkeypatch.setattr(Path, "replace", deny_replacement)
    with pytest.raises(PermissionError, match="existing preview move denied"):
        verify.preview_pptx(source, output)
    assert {path.name: path.read_bytes() for path in output.iterdir()} == before


def test_existing_preview_is_preserved_if_its_restore_move_is_denied(diagnostic_preview, monkeypatch):
    source, _, _ = diagnostic_preview
    output = source.parent / "preview"
    verify.preview_pptx(source, output)
    before = {path.name: path.read_bytes() for path in output.iterdir()}
    source.write_bytes(b"new presentation")
    replace = Path.replace

    def deny_preview_moves(path, target):
        if Path(target) == output:
            raise PermissionError("CHAT_REFERENCE_PROTECTED: preview destination move denied")
        return replace(path, target)

    monkeypatch.setattr(Path, "replace", deny_preview_moves)
    with pytest.raises(PermissionError, match="preview destination move denied"):
        verify.preview_pptx(source, output)
    preserved, = source.parent.glob(".sn-ppt-preview-*/previous")
    assert {path.name: path.read_bytes() for path in preserved.iterdir()} == before
    assert not output.exists()


@pytest.mark.parametrize("failure", ["corrupt copy", "source drift"])
def test_preview_copy_does_not_commit_on_verification_failure(diagnostic_preview, monkeypatch, failure):
    source, _, _ = diagnostic_preview
    output = source.parent / "preview"
    deny_new_preview_move(monkeypatch, output)
    normal_copy = shutil.copyfileobj

    def break_copy(original, target, *args, **kwargs):
        normal_copy(original, target, *args, **kwargs)
        path = Path(target.name)
        if path == output / "slide_01.png":
            if failure == "corrupt copy":
                target.seek(0)
                target.truncate()
                target.write(b"different bytes")
            else:
                source.write_bytes(b"different PPTX")

    monkeypatch.setattr(shutil, "copyfileobj", break_copy)
    message = "copy verification failed" if failure == "corrupt copy" else "PPTX 在预览发布期间已改变"
    with pytest.raises(ValueError, match=message):
        verify.preview_pptx(source, output)
    assert not (output / "manifest.json").exists()
    assert not (source.parent / "qa" / "visual_review.json").exists()
    stage, = source.parent.glob(".sn-ppt-preview-*/output")
    assert (stage / "manifest.json").is_file()


def test_preview_copy_leaves_a_destination_file_created_during_publication_untouched(diagnostic_preview, monkeypatch):
    source, _, _ = diagnostic_preview
    output = source.parent / "preview"
    collision = output / "slide_01.png"
    deny_new_preview_move(monkeypatch, output)
    original_open = Path.open

    def create_concurrent_file(path, mode="r", *args, **kwargs):
        if path == collision and mode == "xb":
            with original_open(path, "wb") as stream:
                stream.write(b"another writer's file")
        return original_open(path, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", create_concurrent_file)
    with pytest.raises(FileExistsError):
        verify.preview_pptx(source, output)
    assert collision.read_bytes() == b"another writer's file"
    assert not (output / "manifest.json").exists()
    stage, = source.parent.glob(".sn-ppt-preview-*/output")
    assert (stage / "manifest.json").is_file()


@pytest.mark.parametrize("failure", ["render", "text"])
def test_invalid_render_is_not_published_as_protected_copy(diagnostic_preview, monkeypatch, failure):
    source, _, rendered = diagnostic_preview
    output = source.parent / "preview"
    deny_new_preview_move(monkeypatch, output)
    if failure == "render":
        def fail_pdf(*_):
            raise ValueError("PowerPoint PDF rendering failed")
        monkeypatch.setattr(verify, "_powerpoint_pdf", fail_pdf)
        message = "PDF rendering failed"
    else:
        rendered[1] = "阈值 5"
        message = "实际渲染缺字或数值变化"
    with pytest.raises(ValueError, match=message):
        verify.preview_pptx(source, output)
    assert not output.exists()


def test_failed_text_validation_preserves_diagnostics_and_previous_preview(diagnostic_preview):
    source, pdf, rendered = diagnostic_preview
    output = source.parent / "preview"
    verify.preview_pptx(source, output)
    previous = {file: file.read_bytes() for file in output.iterdir()}
    review_receipt = source.parent / "qa" / "visual_review.json"
    previous[review_receipt] = review_receipt.read_bytes()

    source.write_bytes(b"changed deck")
    rendered[1] = "阈值 +   5"
    root = source.parent / "qa" / "diagnostics"
    first = None
    for _ in range(2):
        with pytest.raises(ValueError, match=r"第 \[2\] 页实际渲染缺字或数值变化") as failure:
            verify.preview_pptx(source, output)
        current = next(folder for folder in root.iterdir() if folder != first)
        assert str(current) in str(failure.value)
        details = json.loads((current / "diagnostic.json").read_text(encoding="utf-8"))
        assert details["source_sha256"] == verify.file_hash(source)
        assert details["renderer"] == {"backend": "powerpoint", "version": "16.0"}
        assert details["bad_pages"] == [2]
        assert details["text_checks"][0]["missing_numeric_tokens"] == {"+5": 1}
        assert (current / details["pdf"]).read_bytes() == pdf.read_bytes()
        assert details["images"] == [{"page": 1, "file": "slide_01.png"}, {"page": 2, "file": "slide_02.png"}]
        assert all((current / item["file"]).read_bytes().startswith(b"\x89PNG") for item in details["images"])
        assert not (current / "manifest.json").exists()
        with pytest.raises(FileNotFoundError, match=r"manifest\.json"):
            review.review_plan(source, current)
        with pytest.raises(FileNotFoundError, match=r"manifest\.json"):
            review.record_review(source, current, [2], "pass", "real review finding")
        with pytest.raises(ValueError, match="正式预览须使用诊断目录之外的路径"):
            verify.preview_pptx(source, current)
        first = current
    assert len(list(root.iterdir())) == 2
    assert all(file.read_bytes() == raw for file, raw in previous.items())


def test_failed_diagnostic_raster_does_not_mask_original_text_failure(diagnostic_preview, monkeypatch):
    source, pdf, rendered = diagnostic_preview
    rendered[1] = "阈值 5"

    def fail_raster(args, **_):
        raise subprocess.CalledProcessError(2, args)

    monkeypatch.setattr(verify.subprocess, "run", fail_raster)
    output = source.parent / "preview"
    with pytest.raises(ValueError, match=r"第 \[2\] 页实际渲染缺字或数值变化.*诊断保存失败") as failure:
        verify.preview_pptx(source, output)
    destination, = (source.parent / "qa" / "diagnostics").iterdir()
    details = json.loads((destination / "diagnostic.json").read_text(encoding="utf-8"))
    assert str(destination) in str(failure.value)
    assert details["bad_pages"] == [2] and details["images"] == []
    assert details["diagnostic_errors"][0].startswith("保存诊断页图：")
    assert (destination / details["pdf"]).read_bytes() == pdf.read_bytes()
    assert not output.exists()


def test_text_page_count_failure_still_saves_rendered_pages(diagnostic_preview):
    source, _, rendered = diagnostic_preview
    rendered.pop()
    with pytest.raises(ValueError, match="渲染文字页数不符.*诊断目录"):
        verify.preview_pptx(source, source.parent / "preview")
    destination, = (source.parent / "qa" / "diagnostics").iterdir()
    details = json.loads((destination / "diagnostic.json").read_text(encoding="utf-8"))
    assert details["bad_pages"] == []
    assert "渲染文字页数不符" in details["text_check_error"]
    assert len(details["images"]) == 2


def test_diagnostic_survives_an_unwritable_text_report(diagnostic_preview, monkeypatch):
    source, pdf, rendered = diagnostic_preview
    rendered[1] = "阈值 5"
    save = verify.save_json

    def fail_text_report(path, detail):
        if path.name == "rendered-text.json":
            raise PermissionError("fixture report write error")
        save(path, detail)

    monkeypatch.setattr(verify, "save_json", fail_text_report)
    with pytest.raises(ValueError, match=r"第 \[2\] 页实际渲染缺字或数值变化.*fixture report write error"):
        verify.preview_pptx(source, source.parent / "preview")
    destination, = (source.parent / "qa" / "diagnostics").iterdir()
    assert (destination / "presentation.pdf").read_bytes() == pdf.read_bytes()
    details = json.loads((destination / "diagnostic.json").read_text(encoding="utf-8"))
    assert details["diagnostic_errors"] == ["保存文字检查报告：fixture report write error"]


@pytest.mark.parametrize("preserve_layout,mode", [(False, "-raw"), (True, "-layout")])
def test_pdftotext_extraction_requests_and_decodes_utf8(monkeypatch, preserve_layout, mode):
    runner = Mock(return_value=SimpleNamespace(stdout="数据 12.5%\fāi\f"))
    monkeypatch.setattr(subprocess, "run", runner)
    assert extract_pdf_pages(
        "pdftotext", Path("presentation.pdf"), preserve_layout=preserve_layout,
    ) == ["数据 12.5%", "āi"]
    assert runner.call_args.args[0] == [
        "pdftotext", mode, "-enc", "UTF-8", "presentation.pdf", "-",
    ]
    assert runner.call_args.kwargs["encoding"] == "utf-8"


def test_office_layout_preserves_number_signs_and_month_labels():
    expected = [["2026-04", "120", "136", "+16", "−18"]]
    rendered = "2026-04    120    136    + 16    − 18"
    assert compare_rendered_pages(expected, [rendered], allow_spaced_signs=True)["ok"]
    for value in ("+ 17", "− 16", "+   16", "+\n16", "16"):
        wrong = rendered.replace("+ 16", value)
        assert not compare_rendered_pages(expected, [wrong], allow_spaced_signs=True)["ok"]
    wrong_month = rendered.replace("2026-04", "2026-05")
    assert not compare_rendered_pages(expected, [wrong_month], allow_spaced_signs=True)["ok"]


@pytest.mark.parametrize("office_layout", [False, True])
@pytest.mark.parametrize("blocks,rendered", [
    (["新版 03-09"], "新版 03 -09"),
    (["复核 2026-03-16"], "复核 2026 -03-16"),
    (["150", "+5"], "150+5"),
    (["150", "−8.25‰", "+1,234.50%"], "150−8.25‰+1,234.50%"),
])
def test_numeric_check_accepts_visible_signs_after_pdf_spacing_changes(blocks, rendered, office_layout):
    assert compare_rendered_pages([blocks], [rendered], allow_spaced_signs=office_layout)["ok"]


@pytest.mark.parametrize("blocks,rendered,missing", [
    (["150", "+5"], "150 5", "+5"),
    (["150", "+5"], "150-5", "+5"),
    (["150", "+5"], "150+6", "+5"),
    (["150", "+5"], "150+   5", "+5"),
    (["150", "+5"], "150+\n5", "+5"),
    (["150", "+5"], "150+\t5", "+5"),
    (["新版 03-09"], "新版 03 -90", "-09"),
    (["150", "+5.25"], "150+5,25", "+5.25"),
    (["150", "+5.25"], "150+5 .25", "+5.25"),
    (["−8.25‰"], "-8.25%", "-8.25‰"),
])
def test_numeric_check_rejects_changes_to_signs_values_and_punctuation(blocks, rendered, missing):
    report = compare_rendered_pages([blocks], [rendered], allow_spaced_signs=True)
    assert not report["ok"]
    assert report["pages"][0]["missing_numeric_tokens"] == {missing: 1}


def test_numeric_check_respects_token_counts_and_optional_inline_space():
    assert numeric_tokens("150+5.25+5.25") == {"150": 1, "+5.25": 2}
    assert numeric_tokens("150+ 5.25+5.25", allow_spaced_signs=True) == {"150": 1, "+5.25": 2}
    assert numeric_tokens("150+ 5.25+5.25") == {"150": 1, "5.25": 1, "+5.25": 1}
    report = compare_rendered_pages([["+5", "+5"]], ["+5 + 5"], allow_spaced_signs=True)
    assert report["ok"]
    report = compare_rendered_pages([["+5", "+5"]], ["+5 + 6"], allow_spaced_signs=True)
    assert not report["ok"] and report["pages"][0]["missing_numeric_tokens"] == {"+5": 1}


@pytest.mark.parametrize("blocks,rendered", [
    (["工位甲 1+2 工位乙 3+4"], "工位甲 1 +4 工位乙 3 +2"),
    (["工位甲", "1", "+2", "工位乙", "3", "+4"], "工位甲 1+4 工位乙 3+2"),
])
def test_adjacent_sign_rule_does_not_accept_reordered_numeric_content(blocks, rendered):
    report = compare_rendered_pages([blocks], [rendered], allow_spaced_signs=True)
    assert not report["ok"]
    assert report["pages"][0]["missing_numeric_tokens"]


@pytest.mark.parametrize("date", [
    "2026 -03 -16",
    "2026   -03  -16",
    "2026\n -\n03\n-\n16",
    "2026-\n03- \n 16",
])
def test_office_render_keeps_each_expected_iso_date_across_extraction_whitespace(date):
    blocks = ["2026-03-16 联合复核", "下一次复核日期", "2026-03-16", "库存变化 −5"]
    rendered = f"下一次复核日期\n{date}\n{date} 联合复核\n库存变化 − 5"
    assert compare_rendered_pages([blocks], [rendered], allow_spaced_signs=True)["ok"]


@pytest.mark.parametrize("changed", [
    "2027 -03 -16",
    "2026 -04 -16",
    "2026 -03 -17",
    "2026 -3 -16",
    "2026 -16 -03",
    "2026 +03 -16",
    "2026 −03 -16",
    "2026--03-16",
    "2026-03-16-17",
    "2026-03-16.5",
    "",
])
def test_office_iso_date_check_counts_only_complete_matching_dates(changed):
    blocks = ["2026-03-16 联合复核", "2026-03-16"]
    rendered = f"2026 -03 -16 联合复核\n{changed}"
    result = compare_rendered_pages([blocks], [rendered], allow_spaced_signs=True)
    assert not result["ok"]
    assert result["pages"][0]["missing_numeric_tokens"]["2026-03-16"] == 1


def test_office_iso_date_handling_does_not_relax_standalone_signed_values():
    expected = [["2026", "-03", "-16"]]
    split_signs = "2026\n-\n03\n-\n16"
    assert not compare_rendered_pages(expected, [split_signs], allow_spaced_signs=True)["ok"]

    expected = [["联合复核 2026-03-16", "库存变化 -5"]]
    wrong_sign = "联合复核 2026 -03 -16\n库存变化 + 5"
    assert not compare_rendered_pages(expected, [wrong_sign], allow_spaced_signs=True)["ok"]

    signed_lines = "联合复核 2026\n-03\n-16\n库存变化 -5"
    assert not compare_rendered_pages(expected, [signed_lines], allow_spaced_signs=True)["ok"]
