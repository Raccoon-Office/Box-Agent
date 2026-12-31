"""生成清晰的分批审阅图，并将视觉记录绑定当前成稿与页面。"""

from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
import xml.etree.ElementTree as ET
from zipfile import ZipFile


def file_hash(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def save_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile("w", dir=path.parent, encoding="utf-8", delete=False) as stream:
        temporary = Path(stream.name)
        stream.write(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
    try:
        temporary.replace(path)
    finally:
        if temporary.exists():
            temporary.unlink()


def _now():
    return datetime.now(timezone.utc).isoformat()


def preview_path(pptx: Path, value: str | Path) -> Path:
    """Resolve preview paths relative to the deck, never the caller's cwd."""
    path = Path(value)
    return (path if path.is_absolute() else pptx.parent / path).resolve()


def preview_reference(pptx: Path, preview: Path) -> str:
    """Keep previews inside a deck portable when that deck is moved."""
    path = preview_path(pptx, preview)
    try:
        return path.relative_to(pptx.parent.resolve()).as_posix()
    except ValueError:
        return str(path)


def _page_contents(pptx: Path) -> list[str]:
    """Visible pixels alone miss edits to notes and chart data."""
    from chart_verification import NS, _relationships

    contents = []
    with ZipFile(pptx) as archive:
        presentation = "ppt/presentation.xml"
        slides = _relationships(archive, presentation)
        order = ET.fromstring(archive.read(presentation)).findall("{*}sldIdLst/{*}sldId")
        for item in order:
            slide = slides[item.attrib[f"{{{NS['r']}}}id"]]
            root = ET.fromstring(archive.read(slide))
            parts = [t.text for t in root.iterfind(".//{*}t")]
            for target in _relationships(archive, slide).values():
                if target.startswith(("ppt/notesSlides/", "ppt/charts/")) and target.endswith(".xml"):
                    parts.append(hashlib.sha256(archive.read(target)).hexdigest())
            contents.append(hashlib.sha256(json.dumps(parts).encode()).hexdigest())
    return contents


def make_review_images(pptx: Path, output: Path, text_report: dict, charts: list[dict], batch_size=4) -> dict:
    from PIL import Image, ImageDraw
    from review_image import write_copy
    images = sorted(output.glob("slide_*.png"), key=lambda path: int(path.stem.split("_")[-1]))
    pages = []
    try:
        contents = _page_contents(pptx)
    except (KeyError, ET.ParseError):
        # Incomplete optional parts prevent reuse across versions, not a fresh inspection.
        contents = []
    if len(contents) != len(images):
        contents = [None] * len(images)
    chart_pages = {chart["page"] for chart in charts}
    for index, path in enumerate(images, 1):
        risk = []
        if text_report["pages"][index - 1]["risk_fragments"]:
            risk.append("text_flow")
        if index in chart_pages:
            risk.append("chart_rendering")
        with Image.open(path) as image:
            dimensions = list(image.size)
            view = path.with_suffix(".jpg")
            view_hash = write_copy(image, view)
        pages.append({"page": index, "file": path.name, "sha256": file_hash(path),
                      "content_sha256": contents[index - 1],
                      "dimensions": dimensions, "risks": risk, "view_file": view.name, "view_sha256": view_hash})
    count = math.ceil(len(pages) / batch_size)
    sizes = [len(pages) // count + (index < len(pages) % count) for index in range(count)]
    batches = []
    offset = 0
    for number, size in enumerate(sizes, 1):
        members = pages[offset:offset + size]
        columns = 1 if size <= 2 else 2
        # 页码置于图片外；每个页面保留足够像素，避免长条图整体缩小。
        tile_width, tile_height, gap, label_height = 960, 540, 16, 28
        sheet = Image.new("RGB", (columns * (tile_width + gap) + gap,
                                  math.ceil(size / columns) * (tile_height + label_height + gap) + gap), "#E9ECEF")
        draw = ImageDraw.Draw(sheet)
        for index, page in enumerate(members):
            x = gap + index % columns * (tile_width + gap)
            y = gap + index // columns * (tile_height + label_height + gap)
            with Image.open(output / page["file"]) as image:
                thumbnail = image.convert("RGB")
                thumbnail.thumbnail((tile_width, tile_height))
                sheet.paste(thumbnail, (x, y + label_height))
            draw.text((x, y + 6), f"P{page['page']}", fill="black")
        name = f"review_batch_{number:02}.png"
        sheet.save(output / name)
        view = (output / name).with_suffix(".jpg")
        batches.append({"file": name, "pages": [page["page"] for page in members], "sha256": file_hash(output / name),
                        "view_file": view.name, "view_sha256": write_copy(sheet, view)})
        offset += size
    contact = output / "contact-sheet.png"
    with Image.open(contact) as image:
        contact_hash = write_copy(image, contact.with_suffix(".jpg"))
    manifest = {"schema_version": "ppt_preview_v1", "source_file": str(pptx), "source_sha256": file_hash(pptx),
                "created_at": _now(), "pdf_sha256": file_hash(output / "presentation.pdf"),
                "slide_count": len(pages), "pages": pages, "batches": batches,
                "contact_sheet": {"file": contact.name, "sha256": file_hash(contact),
                                  "view_file": "contact-sheet.jpg", "view_sha256": contact_hash},
                "risk_pages": [page["page"] for page in pages if page["risks"]], "text_verification": text_report}
    save_json(output / "manifest.json", manifest)
    return manifest


def invalidate_review(pptx: Path) -> None:
    report_path = pptx.parent / "qa" / "visual_review.json"
    if report_path.exists():
        report = json.loads(report_path.read_text(encoding="utf-8"))
        if report.get("source_sha256") != file_hash(pptx):
            report.update({"status": "stale", "invalidated_at": _now(), "reason": "PPTX 已重建，须确认新预览与审阅覆盖"})
            save_json(report_path, report)


def _manifest(pptx: Path, preview: Path, *, require_text_verification: bool = True):
    return manifest_for_digest(preview, file_hash(pptx), require_text_verification=require_text_verification)


def manifest_for_digest(preview: Path, source_sha256: str, *, require_text_verification: bool = True):
    path = preview / "manifest.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    if not {"pages", "batches", "contact_sheet", "slide_count", "text_verification"}.issubset(data):
        raise ValueError("预览清单版本不完整，请重新 preview")
    if data.get("source_sha256") != source_sha256:
        raise ValueError("预览对应旧 PPTX，请先重新 preview")
    count = data["slide_count"]
    if not isinstance(count, int) or count < 1 or [p["page"] for p in data["pages"]] != list(range(1, count + 1)):
        raise ValueError("预览页数或顺序不完整，请重新 preview")
    pdf = preview / "presentation.pdf"
    with pdf.open("rb") as stream:
        if stream.read(5) != b"%PDF-":
            raise ValueError("成品预览 PDF 不完整，请重新 preview")
    if "pdf_sha256" in data and file_hash(pdf) != data["pdf_sha256"]:
        raise ValueError("PDF 和预览清单不一致，请重新 preview")
    if require_text_verification and not data.get("text_verification", {}).get("ok"):
        raise ValueError("当前预览未通过逐页文字保真检查")
    if require_text_verification:
        from verify import text_verification_current
        if not text_verification_current(data["text_verification"]):
            raise ValueError("当前预览的文字核对版本已过期，请先重新 preview")
    for page in data["pages"]:
        if file_hash(preview / page["file"]) != page["sha256"]:
            raise ValueError(f"第 {page['page']} 页预览图已改变，请重新 preview")
    for image in data["batches"] + [data["contact_sheet"]]:
        if file_hash(preview / image["file"]) != image["sha256"]:
            raise ValueError("分批图或总览图已改变，请重新 preview")
    for image in [*data["pages"], *data["batches"], data["contact_sheet"]]:
        if "view_file" in image and file_hash(preview / image["view_file"]) != image["view_sha256"]:
            raise ValueError("看图副本已改变，请从这份 PPTX 重新预览")
    return data


def _page_evidence(manifest: dict, page: int, filenames: list[str], *, preview: Path = Path()) -> list[dict]:
    """Accept only current per-page or small-batch preview images for this page."""
    if not filenames:
        raise ValueError("review 须提供已查看的 --evidence-image；总览图不能作为逐页证据")
    allowed = {item["file"]: (item["sha256"], [item["page"]], "full")
               for item in manifest["pages"]}
    allowed.update({item["file"]: (item["sha256"], item["pages"], "batch")
                    for item in manifest["batches"] if 1 <= len(item["pages"]) <= 4})
    for item in manifest["pages"] + manifest["batches"]:
        if item["file"] in allowed and "view_file" in item:
            _, covered, scale = allowed[item["file"]]
            allowed[item["view_file"]] = (item["view_sha256"], covered, scale)
    evidence = []
    for filename in dict.fromkeys(filenames):
        if filename not in allowed:
            raise ValueError(f"{filename} 不是当前预览的单页图或至多四页审阅图")
        digest, covered, scale = allowed[filename]
        if page in covered:
            evidence.append({"file": filename, "sha256": digest, "scale": scale})
    if not evidence:
        raise ValueError(f"第 {page} 页没有对应的审阅图证据")
    if page in manifest["risk_pages"] and not any(item["scale"] == "full" for item in evidence):
        item = manifest["pages"][page - 1]
        image = preview / item.get("view_file", item["file"])
        raise ValueError(f"第 {page} 页是风险页，须查看原尺寸单页图 {image}，用实际看过的本稿单页图完整路径补充 --evidence-image。")
    return evidence


def _valid_page_evidence(item: dict, manifest: dict) -> bool:
    evidence = item.get("evidence_images")
    if not isinstance(evidence, list) or not evidence or not str(item.get("finding") or "").strip():
        return False
    try:
        expected = _page_evidence(manifest, item["page"], [part["file"] for part in evidence])
    except (KeyError, TypeError, ValueError):
        return False
    return evidence == expected


def valid_prior_view(item, current, pptx, origin, cache):
    """Validate the original viewing image and compare the same page in the same format."""
    if not origin:
        return False
    try:
        key = (origin["preview_directory"], origin["manifest_sha256"], origin["source_sha256"])
        if key not in cache:
            directory = preview_path(pptx, key[0])
            cache[key] = None
            if directory.is_relative_to(pptx.parent.resolve()) and file_hash(directory / "manifest.json") == key[1]:
                cache[key] = manifest_for_digest(directory, key[2], require_text_verification=False)
        older = cache[key]
        if not older or not _valid_page_evidence(item, older):
            return False
        text_report = older["text_verification"]
        if not text_report.get("ok") and not any(
                page.get("page") == item["page"] and page.get("ok") for page in text_report.get("pages", [])):
            return False
        index = item["page"] - 1
        before, after = older["pages"][index], current["pages"][index]
        return (before["page"] == after["page"] == item["page"]
                and before["sha256"] == after["sha256"] == item["image_sha256"]
                and before.get("risks") == after.get("risks"))
    except (OSError, ValueError, KeyError, TypeError, IndexError):
        return False


def _write_review(pptx: Path, preview: Path, manifest: dict, results: dict) -> dict:
    from repair import unresolved_status
    passed = sorted(page for page, record in results.items() if record["status"] == "pass")
    fixes = sorted(page for page, record in results.items() if record["status"] == "fix")
    pending = sorted(set(range(1, manifest["slide_count"] + 1)) - set(passed) - set(fixes))
    repair_status = unresolved_status(pptx, visual_review=True)
    status = "partial" if repair_status == "partial" else "needs_fix" if fixes or repair_status else "partial" if pending else "passed"
    text_failures = [page["page"] for page in manifest["text_verification"].get("pages", []) if not page["ok"]]
    if not manifest["text_verification"].get("ok"):
        status = "needs_fix" if fixes else "partial"
    report = {"schema_version": "ppt_visual_review_v2", "status": status, "source_file": str(pptx),
              "source_sha256": manifest["source_sha256"], "preview_directory": preview_reference(pptx, preview),
              "manifest_sha256": file_hash(preview / "manifest.json"), "updated_at": _now(),
              "reviewed_final_pages": passed, "fix_pages": fixes, "pending_pages": pending,
              "text_verification_failed_pages": text_failures,
              "page_results": [results[page] for page in sorted(results)]}
    save_json(pptx.parent / "qa" / "visual_review.json", report)
    pack_path = pptx.parent / "task_pack.json"
    if pack_path.exists():
        pack = json.loads(pack_path.read_text(encoding="utf-8"))
        state = pack.setdefault("state", {})
        state.update({"status": "reviewed" if status == "passed" else status,
                      "current_stage": "delivery" if status == "passed" else "visual_review", "updated_at": _now()})
        state.setdefault("artifacts", {}).update({"preview_manifest": str(preview / "manifest.json"),
                                                  "visual_review": str(pptx.parent / "qa" / "visual_review.json"),
                                                  "preview": str(preview), "pdf": str(preview / "presentation.pdf")})
        save_json(pack_path, pack)
    return report


def reconcile_review(pptx: Path, preview: Path, *, allow_diagnostic: bool = False) -> dict:
    preview = preview_path(pptx, preview)
    manifest = _manifest(pptx, preview, require_text_verification=not allow_diagnostic)
    report_path = pptx.parent / "qa" / "visual_review.json"
    old = json.loads(report_path.read_text(encoding="utf-8")) if report_path.exists() else {}
    hashes = {page["page"]: page["sha256"] for page in manifest["pages"]}
    # Cross-version reuse also requires evidence for content that may not affect the pixels.
    from repair import unresolved_issues
    issues = {row["page"]: row["status"] for row in unresolved_issues(pptx)}
    previous = {key: old.get(key) for key in ("preview_directory", "manifest_sha256", "source_sha256")}
    text_report = manifest["text_verification"]
    failed_text_pages = {page["page"] for page in text_report.get("pages", []) if not page.get("ok")}
    results, cache = {}, {}
    for item in old.get("page_results", []):
        page, status = item.get("page"), item.get("status")
        if (not text_report["ok"] and status == "pass"
                and (page in failed_text_pages or not text_report.get("pages"))):
            continue
        if status not in {"pass", "fix"} or item.get("image_sha256") != hashes.get(page):
            continue
        if status == "pass" and old.get("source_sha256") != manifest["source_sha256"]:
            current = manifest["pages"][page - 1]
            if not item.get("content_sha256") or item["content_sha256"] != current.get("content_sha256"):
                continue
            if item.get("risks") != current["risks"]:
                continue
        if page in issues and (status == "pass" or issues[page] == "awaiting_review"):
            continue
        origin = item.get("review_origin")
        if origin is None and _valid_page_evidence(item, manifest):
            results[page] = item
        elif status == "pass" and valid_prior_view(item, manifest, pptx, origin or previous, cache):
            results[page] = {**item, "review_origin": origin or previous}
    return _write_review(pptx, preview, manifest, results)


def record_review(pptx: Path, preview: Path, pages: list[int], status: str, finding: str = "",
                  evidence_images: list[str] | None = None, source_files: list[str] | None = None,
                  issue_kind: str | None = None) -> dict:
    from repair import close_issue, record_issue, validate_pass
    preview = preview_path(pptx, preview)
    manifest = _manifest(pptx, preview, require_text_verification=status != "fix")
    if not pages or status not in {"pass", "fix"} or any(page < 1 or page > manifest["slide_count"] for page in pages):
        raise ValueError("review 需要有效页码和 --status pass 或 fix")
    if len(set(pages)) > 4:
        raise ValueError("一次 review 最多记录四页；请按审阅图批次分别写观察")
    if not finding.strip():
        raise ValueError("review 须用 --finding 记录具体观察；pass 也不能留空")
    if status == "fix" and len(set(pages)) != 1:
        raise ValueError("fix 一次只记录一页，以便绑定页码与源文件")
    if issue_kind is not None and status != "fix":
        raise ValueError("--issue-kind 只用于记录具体待修问题")
    names = []
    def wrong_preview(image):
        members = [*manifest["pages"], *manifest["batches"], manifest["contact_sheet"]]
        known = {item.get(key) for item in members for key in ("file", "view_file")}
        current = preview / image.name
        if image.name in known and current.is_file():
            return ValueError(f"{image} 属于其他目录。请直接看 {current}，把同一个完整路径传给 --evidence-image。")
        return ValueError(f"{image} 不在本份 PPTX 当前预览目录内；当前目录：{preview}")
    for value in evidence_images or []:
        image = Path(value)
        if image.is_absolute():
            if image.resolve().parent != preview:
                raise wrong_preview(image)
            value = image.name
        elif len(image.parts) > 1:
            candidates = [image.resolve(), (pptx.parent / image).resolve(), (preview / image).resolve()]
            if not any(path.parent == preview and path.is_file() for path in candidates):
                raise wrong_preview(image)
            value = image.name
        elif image.name == value and (preview / image).is_file():
            # A bare name cannot identify the picture that the author opened if
            # previous exports have different images with exactly that name.
            current = preview / image
            current_hash = file_hash(current)
            folders = [pptx.parent / "preview", *(pptx.parent / "qa" / "previews").glob("pptx-*")]
            for folder in folders:
                other = folder / image
                if folder.resolve() != preview and other.is_file() and file_hash(other) != current_hash:
                    raise ValueError(f"{value} 在前后两稿中对应不同画面。请直接看 {current}，把这个完整路径传给 --evidence-image。")
        names.append(value)
    evidence_by_page = {page: _page_evidence(manifest, page, names, preview=preview) for page in set(pages)}
    for page in pages:
        if status == "pass":
            validate_pass(pptx, page)
        elif not source_files:
            raise ValueError("fix 须用 --source-file 绑定页面源文件")
    report = reconcile_review(pptx, preview, allow_diagnostic=status == "fix")
    results = {item["page"]: item for item in report["page_results"]}
    for page, evidence in evidence_by_page.items():
        if status == "fix":
            record_issue(pptx, page, finding, source_files, manifest["pages"][page - 1]["sha256"],
                         issue_kind=issue_kind)
        else:
            close_issue(pptx, page)
        results[page] = {"page": page, "status": status, "image_sha256": manifest["pages"][page - 1]["sha256"],
                         "content_sha256": manifest["pages"][page - 1].get("content_sha256"),
                         "risks": manifest["pages"][page - 1]["risks"],
                         "evidence_images": evidence, "finding": finding.strip(), "reviewed_at": _now()}
    return _write_review(pptx, preview, manifest, results)


def current_review_status(pptx: Path) -> str:
    from repair import unresolved_status
    report_path = pptx.parent / "qa" / "visual_review.json"
    if not report_path.exists():
        return "not_performed"
    report = json.loads(report_path.read_text(encoding="utf-8"))
    if report.get("source_sha256") != file_hash(pptx) or not report.get("preview_directory"):
        return "stale"
    try:
        preview = preview_path(pptx, report["preview_directory"])
        manifest = _manifest(pptx, preview, require_text_verification=False)
        if report.get("manifest_sha256") != file_hash(preview / "manifest.json"):
            return "stale"
        hashes = {page["page"]: page["sha256"] for page in manifest["pages"]}
        results = report.get("page_results", [])
        if any(item.get("image_sha256") != hashes.get(item.get("page")) for item in results):
            return "stale"
        cache = {}
        if any(not (valid_prior_view(item, manifest, pptx, item["review_origin"], cache)
                    if "review_origin" in item else _valid_page_evidence(item, manifest)) for item in results):
            return "partial"
        if report.get("status") == "passed" and {item["page"] for item in results if item.get("status") == "pass"} != set(hashes):
            return "partial"
    except (OSError, ValueError, KeyError):
        return "stale"
    if not manifest["text_verification"].get("ok"):
        return unresolved_status(pptx) or "partial"
    from verify import text_verification_current
    if not text_verification_current(manifest["text_verification"]):
        return "stale"
    return unresolved_status(pptx, visual_review=True) or report.get("status", "partial")


def managed_preview_name(name: str) -> bool:
    return name in {"presentation.pdf", "contact-sheet.png", "contact-sheet.jpg", "manifest.json"} or bool(re.fullmatch(r"(?:slide_\d+|review_batch_\d+)\.(?:png|jpg)", name))
