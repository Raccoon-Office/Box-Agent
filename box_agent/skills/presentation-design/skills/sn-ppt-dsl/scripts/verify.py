"""检查实际 PPTX 结构，并渲染成品以便检查字体与视觉效果。"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
import zipfile
from chart_verification import verify_charts
from render_scratch import cached_soffice_version, office_scratch, powerpoint_com_lock
from text_verification import compare_rendered_pages, extract_pdf_pages, pptx_text_pages
from review import _manifest, file_hash, make_review_images, managed_preview_name, reconcile_review, save_json
from temporary_stage import publish_new_directory, temporary_stage

NS = {"a": "http://schemas.openxmlformats.org/drawingml/2006/main", "p": "http://schemas.openxmlformats.org/presentationml/2006/main"}
RENDER_TIMEOUT = 120


def executable(name: str) -> str | None:
    supplied = os.environ.get("BOX_AGENT_" + name.upper())
    if supplied and Path(supplied).is_file():
        return str(Path(supplied).absolute())
    if name == "pdftotext" and os.environ.get("BOX_AGENT_PDFTOPPM"):
        raster = Path(os.environ["BOX_AGENT_PDFTOPPM"])
        sibling = raster.with_name("pdftotext" + raster.suffix)
        if sibling.is_file():
            return str(sibling.absolute())
    found = shutil.which(name)
    return str(Path(found).absolute()) if found else None


def verify_pptx(path: Path, expected_pages: int | None = None, expected_texts: list[list[str]] | None = None,
                expected_charts: list | None = None) -> dict:
    with zipfile.ZipFile(path) as archive:
        bad = archive.testzip()
        if bad:
            raise ValueError(f"PPTX 压缩包损坏：{bad}")
        names = archive.namelist()
        slides = sorted([name for name in names if re.fullmatch(r"ppt/slides/slide\d+\.xml", name)], key=lambda name: int(re.search(r"slide(\d+)", name).group(1)))
        if not slides or (expected_pages is not None and len(slides) != expected_pages):
            raise ValueError(f"PPTX 页数不符：实际 {len(slides)}，预期 {expected_pages}")
        presentation = ET.fromstring(archive.read("ppt/presentation.xml"))
        size = presentation.find("p:sldSz", NS)
        canvas = (int(size.get("cx")), int(size.get("cy")))
        pages = []
        for number, name in enumerate(slides):
            root = ET.fromstring(archive.read(name))
            text = "".join(root.itertext())
            # 核对实际写入的文字，避免富文本转换漏掉尾部或行内节点。
            if expected_texts:
                normalized = re.sub(r"[\s\ufeff\u2060]+", "", text)
                for expected in expected_texts[number]:
                    if re.sub(r"[\s\ufeff\u2060]+", "", expected) not in normalized:
                        raise ValueError(f"第 {number + 1} 页缺少源文字：{expected[:60]}")
            for transform in root.findall(".//a:xfrm", NS) + root.findall(".//p:xfrm", NS):
                offset, extent = transform.find("a:off", NS), transform.find("a:ext", NS)
                if offset is None or extent is None:
                    continue
                x, y = int(offset.get("x")), int(offset.get("y"))
                w, h = int(extent.get("cx")), int(extent.get("cy"))
                if min(x, y) < -12700 or x + w > canvas[0] + 12700 or y + h > canvas[1] + 12700:
                    raise ValueError(f"第 {number + 1} 页存在越出画布的实际 PPTX 元素")
            pages.append({"page": number + 1, "text_runs": len(root.findall(".//a:t", NS)), "pictures": len(root.findall(".//p:pic", NS)), "tables": len(root.findall(".//a:tbl", NS))})
        charts = [name for name in names if re.fullmatch(r"ppt/charts/chart\d+\.xml", name)]
        chart_check = verify_charts(archive, slides, expected_charts)
        for name in names:
            if name.endswith((".xml", ".rels")):
                ET.fromstring(archive.read(name))
    return {"ok": True, "file": str(path), "slides": len(slides), "native_charts": len(charts), "pages": pages,
            "chart_verification": chart_check, "sha256": file_hash(path), "visual_review": "not_performed"}


def review_targets(output, manifest):
    def target(item):
        name = item.get("view_file", item["file"])
        return {"pages": item["pages"] if "pages" in item else [item["page"]],
                "file": name, "inspect": str(output / name), "sha256": item.get("view_sha256", item["sha256"])}
    overview = manifest["contact_sheet"]
    return {"contact_sheet": str(output / overview.get("view_file", overview["file"])),
            "batches": [target(item) for item in manifest["batches"]],
            "risk_images": [target(item) for item in manifest["pages"] if item["page"] in manifest["risk_pages"]]}


def _powerpoint_pdf(path: Path, folder: Path, source_sha256: str) -> tuple[Path, str]:
    if os.name != "nt":
        raise ValueError("PowerPoint 预览仅支持安装了桌面 PowerPoint 的 Windows")
    python = os.environ.get("BOX_AGENT_OFFICE_PYTHON") or sys.executable
    source = folder / "office-input.pptx"
    pdf = folder / "presentation.pdf"
    # A unique input prevents COM from returning a document already opened by the user.
    shutil.copyfile(path, source)
    if file_hash(source) != source_sha256:
        raise ValueError("PPTX 在准备预览时已改变，请重新预览")
    worker = Path(__file__).with_name("office_render.py")
    try:
        with powerpoint_com_lock(timeout_seconds=RENDER_TIMEOUT):
            result = subprocess.run(
                [python, "-X", "utf8", str(worker), str(source), str(pdf)],
                encoding="utf-8", errors="replace", capture_output=True, timeout=RENDER_TIMEOUT,
            )
    except subprocess.TimeoutExpired as exc:
        # subprocess.run stops its own Python worker. PowerPoint may be shared with the user.
        raise ValueError("PowerPoint 预览超时，已结束预览子进程；未发布新预览") from exc
    if result.returncode or not pdf.is_file():
        raise ValueError(f"PowerPoint 无法渲染最终 PPTX：{result.stderr.strip() or result.stdout.strip()}")
    metadata = json.loads(result.stdout)
    version = metadata.get("version") if isinstance(metadata, dict) else None
    if not isinstance(version, str) or not version.strip():
        raise ValueError("PowerPoint 预览未报告实际渲染版本")
    return pdf, version


def _libreoffice_pdf(path: Path, folder: Path) -> tuple[Path, str]:
    office = executable("soffice")
    if not office:
        app = Path("/Applications/LibreOffice.app/Contents/MacOS/soffice")
        office = str(app) if app.exists() else None
    if not office:
        raise ValueError("LibreOffice 预览需要 soffice，PPTX 本身无需它即可生成")
    if os.name == "nt" and Path(office).suffix.lower() == ".exe" and Path(office).with_suffix(".com").is_file():
        office = str(Path(office).with_suffix(".com"))
    env = os.environ.copy()
    env["FONTCONFIG_FILE"] = str(Path(__file__).resolve().parents[1] / "assets" / "fonts" / "fonts.conf")
    with office_scratch() as scratch:
        profile = (scratch / "profile").as_uri()
        command = [office, f"-env:UserInstallation={profile}"]
        result = subprocess.run(
            [*command, "--headless", "--convert-to", "pdf", "--outdir", str(folder), str(path)],
            cwd=scratch, encoding="utf-8", errors="replace", capture_output=True, timeout=RENDER_TIMEOUT, env=env,
        )
        pdf = folder / (path.stem + ".pdf")
        if result.returncode or not pdf.is_file():
            raise ValueError(f"LibreOffice 无法渲染最终 PPTX：{result.stderr or result.stdout}")
        version = cached_soffice_version(office, command, env)
    if not version:
        raise ValueError("LibreOffice 预览未报告实际渲染版本")
    return pdf, version


def _raster_pages(raster: str, pdf: Path, folder: Path) -> list[Path]:
    subprocess.run([raster, "-png", "-r", "100", str(pdf), str(folder / "slide")],
                   check=True, capture_output=True, timeout=RENDER_TIMEOUT)
    return sorted(folder.glob("slide-*.png"), key=lambda item: int(item.stem.split("-")[-1]))


def _save_text_diagnostic(root: Path, pdf: Path, raster: str, folder: Path, page_count: int,
                          report: dict, report_error: str | None) -> tuple[Path | None, list[str]]:
    """Save failed rendering evidence outside the production preview namespace."""
    errors = [report_error] if report_error is not None else []
    try:
        root.mkdir(parents=True, exist_ok=True)
        destination = Path(tempfile.mkdtemp(prefix="text-", dir=root))
    except OSError as exc:
        return None, [*errors, f"创建诊断目录：{exc}"]

    failed_checks = [page for page in report["pages"] if not page["ok"]]
    details = {
        "schema": "ppt_preview_diagnostic_v1", "status": "rendered-text-failed",
        "source_sha256": report["source_sha256"], "renderer": report["renderer"],
        "bad_pages": [page["page"] for page in failed_checks], "text_checks": failed_checks,
        "pdf": None, "images": [],
    }
    if "error" in report:
        details["text_check_error"] = report["error"]
    try:
        shutil.copy2(pdf, destination / "presentation.pdf")
        details["pdf"] = "presentation.pdf"
    except OSError as exc:
        errors.append(f"保存诊断 PDF：{exc}")
    try:
        images = _raster_pages(raster, pdf, folder)
        if len(images) != page_count:
            errors.append(f"诊断页图数量与 PPTX 不一致：实际 {len(images)}，预期 {page_count}")
        for page, image in enumerate(images, 1):
            name = f"slide_{page:02}.png"
            shutil.copy2(image, destination / name)
            details["images"].append({"page": page, "file": name})
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        errors.append(f"保存诊断页图：{exc}")
    if errors:
        details["diagnostic_errors"] = errors[:]
    try:
        save_json(destination / "diagnostic.json", details)
    except OSError as exc:
        errors.append(f"保存诊断记录：{exc}")
    return destination, errors


def _preview_payload(source: Path, output: Path, manifest: dict, *, renderer: dict, reused: bool,
                     cleanup_warnings: list | None = None, publication_warnings: list | None = None) -> dict:
    review = reconcile_review(source, output)
    pending = set(review["pending_pages"]) | set(review["fix_pages"])
    todo = [page for page in manifest["pages"] if page["page"] in pending]
    return {
        "directory": str(output),
        "slides": manifest["slide_count"],
        **review_targets(output, manifest),
        "manifest": str(output / "manifest.json"),
        "risk_pages": manifest["risk_pages"],
        "source_sha256": manifest["source_sha256"],
        "visual_review": review["status"],
        "pending_pages": review["pending_pages"],
        "fix_pages": review["fix_pages"],
        "reviewed_pages": review["reviewed_final_pages"],
        "pages_to_inspect": [{"page": p["page"], "inspect": str(output / p.get("view_file", p["file"]))} for p in todo],
        "renderer": renderer,
        "reused": reused,
        **({"cleanup_warnings": cleanup_warnings} if cleanup_warnings else {}),
        **({"publication_warnings": publication_warnings} if publication_warnings else {}),
    }


def preview_pptx(path: Path, output: Path, batch_size: int = 4) -> dict:
    backend = os.environ.get("BOX_AGENT_PPTX_RENDERER", "libreoffice").strip().lower()
    if backend not in {"libreoffice", "powerpoint"}:
        raise ValueError("BOX_AGENT_PPTX_RENDERER 须为 libreoffice 或 powerpoint")
    output = output.resolve()
    path = path.resolve()
    source = path
    if source.is_relative_to(output):
        raise ValueError("预览须使用独立目录，不能包含输入 PPTX")
    diagnostics = (source.parent / "qa" / "diagnostics").resolve()
    if output.is_relative_to(diagnostics):
        raise ValueError("正式预览须使用诊断目录之外的路径")
    if output.is_dir():
        try:
            existing = _manifest(path, output)
        except (OSError, ValueError, KeyError, TypeError):
            pass
        else:
            prior_renderer = existing.get("renderer")
            if (isinstance(prior_renderer, dict) and prior_renderer.get("backend") == backend
                    and prior_renderer.get("version")):
                return _preview_payload(path, output, existing, renderer=prior_renderer, reused=True)
    raster = executable("pdftoppm")
    if not raster:
        raise ValueError("本地预览需要 Poppler（pdftoppm），PPTX 本身无需它即可生成")
    output.parent.mkdir(parents=True, exist_ok=True)
    structure = verify_pptx(path)
    cleanup_warnings = []
    publication_warnings = []
    retained: set[Path] = set()
    with temporary_stage(
        prefix=".sn-ppt-preview-", parent=output.parent, cleanup_warnings=cleanup_warnings,
        ignore_cleanup_errors=backend == "powerpoint", retained=retained,
    ) as folder:
        staged = folder / "output"
        staged.mkdir()
        source_sha256 = structure["sha256"]
        if backend == "powerpoint":
            pdf, version = _powerpoint_pdf(path, folder, source_sha256)
        else:
            pdf, version = _libreoffice_pdf(path, folder)
        renderer = {"backend": backend, "version": version}
        # 每页单独验收，数字和英文不能再绕过只统计中文的检查。
        extract = executable("pdftotext")
        office_layout = backend == "powerpoint"
        expected_text = pptx_text_pages(path)
        rendered_text = extract_pdf_pages(extract, pdf, preserve_layout=office_layout)
        try:
            text_report = compare_rendered_pages(expected_text, rendered_text, allow_spaced_signs=office_layout)
        except ValueError as exc:
            text_report = {"ok": False, "pages": [], "error": str(exc)}
        text_report["source_sha256"] = source_sha256
        text_report["renderer"] = renderer
        report_path = path.parent / "qa" / "rendered-text.json"
        if not text_report["ok"]:
            if file_hash(path) != source_sha256:
                raise ValueError("PPTX 在渲染期间已改变，请重新预览")
            bad_pages = [page["page"] for page in text_report["pages"] if not page["ok"]]
            message = text_report.get("error", f"第 {bad_pages} 页实际渲染缺字或数值变化")
            report_error = None
            try:
                save_json(report_path, text_report)
                message += f"，详情：{report_path}"
            except OSError as exc:
                report_error = f"保存文字检查报告：{exc}"
            destination, errors = _save_text_diagnostic(
                diagnostics, pdf, raster, folder, structure["slides"], text_report, report_error,
            )
            if destination is not None:
                message += f"；诊断目录：{destination}"
            if errors:
                message += f"；诊断保存失败：{'；'.join(errors)}"
            raise ValueError(message)
        save_json(report_path, text_report)
        images = _raster_pages(raster, pdf, folder)
        if len(images) != structure["slides"]:
            raise ValueError("渲染页数与 PPTX 不一致")
        shutil.copy2(pdf, staged / "presentation.pdf")
        from PIL import Image, ImageDraw
        thumbs = []
        for index, image in enumerate(images, 1):
            dest = staged / f"slide_{index:02}.png"
            shutil.copy2(image, dest)
            with Image.open(dest) as source:
                thumb = source.convert("RGB")
                thumb.thumbnail((480, 270))
                thumbs.append(thumb.copy())
        sheet = Image.new("RGB", (1000, ((len(thumbs) + 1) // 2) * 310), "#E9ECEF")
        draw = ImageDraw.Draw(sheet)
        for index, thumb in enumerate(thumbs):
            x, y = 10 + (index % 2) * 500, 10 + (index // 2) * 310
            sheet.paste(thumb, (x, y))
            draw.text((x, y + 276), str(index + 1), fill="black")
        sheet.save(staged / "contact-sheet.png")
        if file_hash(path) != source_sha256:
            raise ValueError("PPTX 在渲染期间已改变，请重新预览")
        manifest = make_review_images(
            path, staged, text_report, structure["chart_verification"], batch_size, renderer=renderer,
        )
        # 保留用户额外放入预览目录的文件，只替换本脚本管理的产物。
        if output.exists():
            for item in output.iterdir():
                if not managed_preview_name(item.name):
                    destination = staged / item.name
                    if item.is_dir() and not item.is_symlink():
                        shutil.copytree(item, destination, symlinks=True)
                    else:
                        shutil.copy2(item, destination, follow_symlinks=False)
            previous = folder / "previous"
            output.replace(previous)
            try:
                staged.replace(output)
            except OSError:
                try:
                    previous.replace(output)
                except OSError:
                    retained.add(folder)
                    raise
                raise
        else:
            def validate_source() -> None:
                if file_hash(path) != source_sha256:
                    raise ValueError("PPTX 在预览发布期间已改变，请重新预览")
                _manifest(path, staged)

            publish_new_directory(staged, output, commit_name="manifest.json", retained=retained,
                                  warnings=publication_warnings, validate=validate_source)
    return _preview_payload(path, output, manifest, renderer=renderer, reused=False,
                            cleanup_warnings=cleanup_warnings, publication_warnings=publication_warnings)
