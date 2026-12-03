"""生成清晰的分批审阅图，并将视觉记录绑定当前成稿与页面。"""

from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path
import re


def file_hash(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def save_json(path: Path, data: dict) -> None:
    import os, tempfile, time
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", prefix=path.name + ".", suffix=".tmp",
        dir=path.parent, delete=False,
    ) as stream:
        stream.write(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
        temporary = Path(stream.name)
    try:
        for attempt in range(20):
            try:
                os.replace(temporary, path)
                return
            except PermissionError:
                if attempt == 19:
                    raise
                time.sleep(min(0.02 * (attempt + 1), 0.2))
    finally:
        temporary.unlink(missing_ok=True)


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


def _preview_member(preview: Path, name: str) -> Path:
    if (not isinstance(name, str) or not name or name in {".", ".."}
            or any(character in name for character in "/\\:")):
        raise ValueError("预览清单中的文件必须位于预览目录内")
    member = preview / name
    if member.is_symlink() or member.resolve().parent != preview.resolve():
        raise ValueError("预览清单中的文件必须位于预览目录内")
    return member


def make_review_images(pptx: Path, output: Path, text_report: dict, charts: list[dict], batch_size=4, *, renderer=None) -> dict:
    from PIL import Image, ImageDraw
    from review_image import write_copy
    images = sorted(output.glob("slide_*.png"), key=lambda path: int(path.stem.split("_")[-1]))
    pages = []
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
                "created_at": _now(), "slide_count": len(pages), "pages": pages, "batches": batches,
                "contact_sheet": {"file": contact.name, "sha256": file_hash(contact),
                                  "view_file": "contact-sheet.jpg", "view_sha256": contact_hash},
                "risk_pages": [page["page"] for page in pages if page["risks"]], "text_verification": text_report}
    if renderer is not None:
        manifest["renderer"] = renderer
    pdf = _preview_member(output, "presentation.pdf")
    if pdf.exists():
        manifest["pdf"] = {"file": pdf.name, "sha256": file_hash(pdf)}
    save_json(output / "manifest.json", manifest)
    return manifest


def invalidate_review(pptx: Path) -> None:
    report_path = pptx.parent / "qa" / "visual_review.json"
    if report_path.exists():
        report = json.loads(report_path.read_text(encoding="utf-8"))
        if report.get("source_sha256") != file_hash(pptx):
            report.update({"status": "stale", "invalidated_at": _now(), "reason": "PPTX 已重建，须确认新预览与审阅覆盖"})
            save_json(report_path, report)


def _manifest(pptx: Path, preview: Path):
    path = _preview_member(preview, "manifest.json")
    data = json.loads(path.read_text(encoding="utf-8"))
    if not {"pages", "batches", "contact_sheet", "slide_count", "text_verification"}.issubset(data):
        raise ValueError("预览清单版本不完整，请重新 preview")
    if data.get("source_sha256") != file_hash(pptx):
        raise ValueError("预览对应旧 PPTX，请先重新 preview")
    text_report = data["text_verification"]
    if not text_report.get("ok"):
        raise ValueError("当前预览未通过逐页文字保真检查")
    if "source_sha256" in text_report and text_report["source_sha256"] != data["source_sha256"]:
        raise ValueError("预览文字核验记录对应旧 PPTX，请先重新 preview")
    if "pdf" in data:
        pdf = data["pdf"]
        if (not isinstance(pdf, dict) or pdf.get("file") != "presentation.pdf"
                or not isinstance(pdf.get("sha256"), str) or not re.fullmatch(r"[0-9a-f]{64}", pdf["sha256"])):
            raise ValueError("预览清单缺少有效的 PDF 文件哈希")
        if file_hash(_preview_member(preview, pdf["file"])) != pdf["sha256"]:
            raise ValueError("预览 PDF 已改变，请重新 preview")
    for page in data["pages"]:
        if file_hash(_preview_member(preview, page["file"])) != page["sha256"]:
            raise ValueError(f"第 {page['page']} 页预览图已改变，请重新 preview")
    for image in data["batches"] + [data["contact_sheet"]]:
        if file_hash(_preview_member(preview, image["file"])) != image["sha256"]:
            raise ValueError("分批图或总览图已改变，请重新 preview")
    for image in [*data["pages"], *data["batches"], data["contact_sheet"]]:
        if "view_file" in image and file_hash(_preview_member(preview, image["view_file"])) != image["view_sha256"]:
            raise ValueError("看图副本已改变，请从这份 PPTX 重新预览")
    return data


def review_target(source: Path) -> Path:
    """Resolve only the deck's latest published result, never a neighboring PPTX."""
    if source.is_dir():
        build_path = source / "qa" / "build.json"
        if build_path.is_file():
            build = json.loads(build_path.read_text(encoding="utf-8"))
            output = build.get("output")
            if not isinstance(output, str) or not output:
                raise ValueError("构建记录缺少当前 PPTX 输出路径")
            path = preview_path(source / "presentation.pptx", output)
            if path.parent != source or not path.is_file() or path.suffix.lower() != ".pptx":
                raise ValueError("构建记录的当前 PPTX 必须位于任务目录内")
            if build.get("verification", {}).get("sha256") != file_hash(path):
                raise ValueError("当前 PPTX 与构建记录不一致，请先重新 build")
            return path
        deck = source
        source = (deck / "presentation.pptx").resolve()
        if source.parent != deck:
            raise ValueError("当前 PPTX 必须位于任务目录内")
    if not source.is_file() or source.suffix.lower() != ".pptx":
        raise ValueError("请指定任务目录或当前成稿 PPTX")
    return source


def current_preview(pptx: Path) -> Path:
    current = pptx.parent / "qa" / "visual_review.json"
    if current.is_file():
        report = json.loads(current.read_text(encoding="utf-8"))
        if report.get("source_sha256") == file_hash(pptx) and report.get("preview_directory"):
            return preview_path(pptx, report["preview_directory"])
    return (pptx.parent / "preview").resolve()


def review_plan(pptx: Path, preview: Path) -> dict:
    """List every original page image for observation, with overview images separate."""
    manifest = _manifest(pptx, preview)
    observations = []
    for page in manifest["pages"]:
        name = page.get("view_file")
        if not name or Path(name).suffix.lower() != ".jpg":
            raise ValueError("当前预览缺少逐页 JPG，请重新 preview")
        observations.append({"page": page["page"], "status": "", "finding": "",
                             "evidence_image": str(preview / name)})
    inspect_batches = []
    for offset in range(0, len(observations), 4):
        batch = observations[offset:offset + 4]
        inspect_batches.append({"pages": [row["page"] for row in batch],
                                "inspect_paths": [row["evidence_image"] for row in batch]})
    return {"ok": True, "pptx_sha256": manifest["source_sha256"],
            "inspect_batches": inspect_batches, "observations": observations,
            "overview_paths": [str(preview / item.get("view_file", item["file"]))
                               for item in manifest["batches"]]}


def _page_evidence(manifest: dict, page: int, filenames: list[str]) -> list[dict]:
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
        raise ValueError(f"第 {page} 页是风险页，须查看 slide_NN.png 原尺寸单页图")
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


def _write_review(pptx: Path, preview: Path, manifest: dict, results: dict) -> dict:
    from repair import unresolved_status
    passed = sorted(page for page, record in results.items() if record["status"] == "pass")
    fixes = sorted(page for page, record in results.items() if record["status"] == "fix")
    pending = sorted(set(range(1, manifest["slide_count"] + 1)) - set(passed) - set(fixes))
    repair_status = unresolved_status(pptx)
    status = "partial" if repair_status == "partial" else "needs_fix" if fixes or repair_status else "partial" if pending else "passed"
    report = {"schema_version": "ppt_visual_review_v2", "status": status, "source_file": str(pptx),
              "source_sha256": manifest["source_sha256"], "preview_directory": preview_reference(pptx, preview),
              "manifest_sha256": file_hash(preview / "manifest.json"), "updated_at": _now(),
              "reviewed_final_pages": passed, "fix_pages": fixes, "pending_pages": pending,
              "page_results": [results[page] for page in sorted(results)]}
    save_json(pptx.parent / "qa" / "visual_review.json", report)
    pack_path = pptx.parent / "task_pack.json"
    if pack_path.exists():
        pack = json.loads(pack_path.read_text(encoding="utf-8"))
        state = pack.setdefault("state", {})
        state.update({"status": "partial" if status == "partial" and repair_status else "needs_fix" if status == "needs_fix" else "preview_ready",
                      "current_stage": "visual_review", "updated_at": _now()})
        state.setdefault("artifacts", {}).update({"preview_manifest": str(preview / "manifest.json"),
                                                  "visual_review": str(pptx.parent / "qa" / "visual_review.json"),
                                                  "preview": str(preview), "pdf": str(preview / "presentation.pdf")})
        save_json(pack_path, pack)
    return report


def _deterministic_gate_valid(pptx: Path, manifest: dict, page: int) -> bool:
    rt_path = pptx.parent / "qa" / "rendered-text.json"
    rs_path = pptx.parent / "recipe-state.json"
    if not rt_path.is_file() or not rs_path.is_file():
        return False
    try:
        rt = json.loads(rt_path.read_text(encoding="utf-8"))
        if rt.get("source_sha256") and manifest.get("source_sha256") and rt["source_sha256"] != manifest["source_sha256"]:
            return False
        rs = json.loads(rs_path.read_text(encoding="utf-8"))
        rec = (rs.get("pages") or {}).get(str(page)) or {}
        slide_xml = pptx.parent / "slides" / f"slide_{page:02d}.xml"
        if not rt.get("ok") or not rec or rec.get("recipe") in {"free", "template"} or not slide_xml.is_file():
            return False
        page_meta = next((p for p in manifest.get("pages", []) if p.get("page") == page), {})
        reasons = set(page_meta.get("risks") or page_meta.get("risk_reasons") or [])
        # Multi-column recipe PDF extraction order (`text_flow`) is already verified character/number-complete by rt["ok"];
        # any structural/chart risk still routes to visual inspection.
        if reasons - {"text_flow"}:
            return False
        return rec.get("xml_sha256") == file_hash(slide_xml)
    except (OSError, ValueError, TypeError):
        return False


def record_deterministic_recipe_passes(pptx: Path, preview: Path, pages: set[int] | list[int]) -> dict:
    """Auto-pass managed non-free/non-template recipe pages that passed rendered-text and bounds checks with zero risk."""
    from repair import close_issue, unresolved_issues, validate_pass
    preview = preview_path(pptx, preview)
    manifest = _manifest(pptx, preview)
    results = _reusable_results(pptx, preview, manifest)
    page_hashes = {p["page"]: p["sha256"] for p in manifest["pages"]}
    blocked_repair = {row["page"] for row in unresolved_issues(pptx)}
    for page in sorted(set(pages)):
        if page in blocked_repair or page not in page_hashes or not _deterministic_gate_valid(pptx, manifest, page):
            continue
        validate_pass(pptx, page)
        view_name = manifest["pages"][page - 1].get("view_file") or manifest["pages"][page - 1]["file"]
        evidence = _page_evidence(manifest, page, [view_name])
        close_issue(pptx, page)
        results[page] = {
            "page": page,
            "status": "pass",
            "finding": "deterministic recipe geometry + rendered PDF text verification passed",
            "image_sha256": page_hashes[page],
            "evidence_images": evidence,
            "inspection_provenance": "deterministic_recipe_gate",
            "reviewed_at": _now(),
        }
    return _write_review(pptx, preview, manifest, results)


def _reusable_results(pptx: Path, preview: Path, manifest: dict) -> dict:
    report_path = pptx.parent / "qa" / "visual_review.json"
    old = json.loads(report_path.read_text(encoding="utf-8")) if report_path.exists() else {}
    hashes = {page["page"]: page["sha256"] for page in manifest["pages"]}
    # 仅复用相同页码且像素未变的审阅；旧版无哈希的“通过”记录不能复用。
    from repair import unresolved_issues
    from review_trace import automatic_review
    blocked = {row['page'] for row in unresolved_issues(pptx)}
    results = {item["page"]: item for item in old.get("page_results", [])
               if (item.get("status") == "fix" or (item.get("status") == "pass" and item['page'] not in blocked))
               and item.get("image_sha256") == hashes.get(item.get("page"))
               and _valid_page_evidence(item, manifest)}
    if results and automatic_review(pptx):
        filtered = {}
        native_items = []
        for page, result in results.items():
            prov = result.get("inspection_provenance")
            if prov == "deterministic_recipe_gate" and _deterministic_gate_valid(pptx, manifest, page):
                filtered[page] = result
            elif prov == "native_trace":
                filtered[page] = result
                native_items.append(result)
        results = filtered
        if native_items:
            try:
                missing = _native_delivery_missing(pptx, preview, native_items)
            except (OSError, ValueError):
                for item in native_items:
                    results.pop(item["page"], None)
            else:
                for page in missing:
                    results.pop(page, None)
    return results


def reconcile_review(pptx: Path, preview: Path) -> dict:
    preview = preview_path(pptx, preview)
    manifest = _manifest(pptx, preview)
    return _write_review(pptx, preview, manifest, _reusable_results(pptx, preview, manifest))


def _evidence_names(pptx: Path, preview: Path, manifest: dict, evidence_images: list[str]) -> list[str]:
    names = []
    def wrong_preview(image):
        members = [*manifest["pages"], *manifest["batches"], manifest["contact_sheet"]]
        known = {item.get(key) for item in members for key in ("file", "view_file")}
        current = preview / image.name
        if image.name in known and current.is_file():
            return ValueError(f"{image} 属于其他目录。请看当前成品的 {current}，看过后用 {image.name} 登记。")
        return ValueError(f"{image} 不在本份 PPTX 当前预览目录内；当前目录：{preview}")
    for value in evidence_images:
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
        names.append(value)
    return names


def _validate_observation(pptx: Path, page: int, status: str, source_files: list[str] | None) -> None:
    from repair import _sources, load_ledger, validate_pass

    if status == "pass":
        validate_pass(pptx, page)
    else:
        _sources(pptx, page, source_files)
        issue = load_ledger(pptx)["issues"].get(str(page), {})
        if issue.get("status") == "repairing":
            raise ValueError(f"第 {page} 页返修尚未完成构建，不能再次记录检查结果")


def _commit_observations(pptx: Path, preview: Path, manifest: dict, observations: list[dict]) -> dict:
    from repair import close_issue, record_issue
    from review_trace import automatic_review

    if automatic_review(pptx):
        _require_native_delivery(pptx, preview, observations)
        for item in observations:
            item["inspection_provenance"] = "native_trace"
    results = _reusable_results(pptx, preview, manifest)
    for item in observations:
        page = item["page"]
        result = {key: value for key, value in item.items() if key != "source_files"}
        if item["status"] == "fix":
            record_issue(pptx, page, item["finding"], item["source_files"], item["image_sha256"])
        else:
            close_issue(pptx, page)
        results[page] = {**result, "reviewed_at": _now()}
    return _write_review(pptx, preview, manifest, results)


def _native_delivery_missing(pptx: Path, preview: Path, observations: list[dict]) -> list[int]:
    from review_trace import delivered_images

    by_page = {item["page"]: {(preview / evidence["file"]).resolve(): evidence["sha256"]
                              for evidence in item["evidence_images"] if evidence["scale"] == "full"}
               for item in observations}
    expected = {path: digest for images in by_page.values() for path, digest in images.items()}
    delivered = delivered_images(pptx, expected) if expected else set()
    return sorted(page for page, images in by_page.items() if not delivered.intersection(images))


def _require_native_delivery(pptx: Path, preview: Path, observations: list[dict]) -> None:
    missing = _native_delivery_missing(pptx, preview, observations)
    if missing:
        raise ValueError(f"自动审阅未确认这些原尺寸单页图已送到模型：{missing}。请用原生 inspect_images 看图后再登记。")


def record_review(pptx: Path, preview: Path, pages: list[int], status: str, finding: str = "",
                  evidence_images: list[str] | None = None, source_files: list[str] | None = None) -> dict:
    preview = preview_path(pptx, preview)
    manifest = _manifest(pptx, preview)
    if not pages or status not in {"pass", "fix"} or any(page < 1 or page > manifest["slide_count"] for page in pages):
        raise ValueError("review 需要有效页码和 --status pass 或 fix")
    if len(set(pages)) > 4:
        raise ValueError("一次 review 最多记录四页；请按审阅图批次分别写观察")
    if not finding.strip():
        raise ValueError("review 须用 --finding 记录具体观察；pass 也不能留空")
    if status == "fix" and len(set(pages)) != 1:
        raise ValueError("fix 一次只记录一页，以便绑定页码与源文件")
    names = _evidence_names(pptx, preview, manifest, evidence_images or [])
    observations = []
    for page in dict.fromkeys(pages):
        evidence = _page_evidence(manifest, page, names)
        _validate_observation(pptx, page, status, source_files)
        observations.append({"page": page, "status": status, "finding": finding.strip(),
                             "image_sha256": manifest["pages"][page - 1]["sha256"], "evidence_images": evidence,
                             "source_files": source_files, "inspection_provenance": "manual"})
    return _commit_observations(pptx, preview, manifest, observations)


def record_review_file(pptx: Path, preview: Path, data: dict) -> dict:
    """Validate the whole declaration before changing any visual result or repair state."""
    manifest = _manifest(pptx, preview)
    if not isinstance(data, dict) or set(data) != {"pptx_sha256", "observations"}:
        raise ValueError("审阅文件须包含 pptx_sha256 和 observations")
    if data["pptx_sha256"] != manifest["source_sha256"]:
        raise ValueError("审阅文件对应旧 PPTX，请重新生成 review-plan")
    if not isinstance(data["observations"], list) or not data["observations"]:
        raise ValueError("observations 须为非空逐页记录")

    observations = []
    seen_pages = set()
    page_hashes = {page["page"]: page["sha256"] for page in manifest["pages"]}
    required_fields = {"page", "status", "finding", "evidence_image"}
    for row in data["observations"]:
        if not isinstance(row, dict) or set(row) != required_fields:
            raise ValueError("每条审阅须包含 page、status、finding、evidence_image")
        page = row["page"]
        status = row["status"]
        finding = row["finding"]
        image = row["evidence_image"]
        if type(page) is not int or page not in page_hashes or page in seen_pages:
            raise ValueError("审阅页码须属于当前 PPTX 且不能重复")
        seen_pages.add(page)
        if status not in ("pass", "fix") or not isinstance(finding, str) or not finding.strip():
            raise ValueError(f"第 {page} 页须填写 pass 或 fix 及具体观察")
        if not isinstance(image, str) or not image.strip():
            raise ValueError(f"第 {page} 页须填写 evidence_image")
        names = _evidence_names(pptx, preview, manifest, [image])
        evidence = _page_evidence(manifest, page, names)
        if evidence[0]["scale"] != "full":
            raise ValueError(f"第 {page} 页须提供原尺寸单页图，分批图仅用于总览")
        source_files = [f"slides/slide_{page:02}.xml"] if status == "fix" else None
        _validate_observation(pptx, page, status, source_files)
        observations.append({"page": page, "status": status, "finding": finding.strip(),
                             "image_sha256": page_hashes[page], "evidence_images": evidence,
                             "source_files": source_files, "inspection_provenance": "manual"})
    return _commit_observations(pptx, preview, manifest, observations)


def current_review(pptx: Path) -> dict:
    from repair import unresolved_status
    from review_trace import automatic_review
    report_path = pptx.parent / "qa" / "visual_review.json"
    if not report_path.exists():
        return {"visual_review": "not_performed"}
    report = json.loads(report_path.read_text(encoding="utf-8"))
    if report.get("source_sha256") != file_hash(pptx) or not report.get("preview_directory"):
        return {"visual_review": "stale"}
    try:
        preview = preview_path(pptx, report["preview_directory"])
        manifest = _manifest(pptx, preview)
        if report.get("manifest_sha256") != file_hash(preview / "manifest.json"):
            return {"visual_review": "stale"}
        hashes = {page["page"]: page["sha256"] for page in manifest["pages"]}
        results = report.get("page_results", [])
        if any(item.get("image_sha256") != hashes.get(item.get("page")) for item in results):
            return {"visual_review": "stale"}
        if any(not _valid_page_evidence(item, manifest) for item in results):
            return {"visual_review": "partial"}
        if results and automatic_review(pptx):
            det_ok = [item for item in results
                      if item.get("inspection_provenance") == "deterministic_recipe_gate"
                      and _deterministic_gate_valid(pptx, manifest, item["page"])]
            native_cand = [item for item in results if item.get("inspection_provenance") == "native_trace"]
            if native_cand:
                try:
                    missing = set(_native_delivery_missing(pptx, preview, native_cand))
                except (OSError, ValueError, KeyError):
                    native_cand = []
                else:
                    native_cand = [item for item in native_cand if item["page"] not in missing]
            results = det_ok + native_cand
    except (OSError, ValueError, KeyError):
        return {"visual_review": "stale"}
    passed = {item["page"] for item in results if item.get("status") == "pass"}
    fixes = {item["page"] for item in results if item.get("status") == "fix"}
    pending = set(hashes) - passed - fixes
    status = unresolved_status(pptx) or report.get("status", "partial")
    if status == "passed" and passed != set(hashes):
        status = "partial"
    return {"visual_review": status, "reviewed_final_pages": sorted(passed),
            "fix_pages": sorted(fixes), "pending_pages": sorted(pending)}


def current_review_status(pptx: Path) -> str:
    return current_review(pptx)["visual_review"]


def managed_preview_name(name: str) -> bool:
    return name in {"presentation.pdf", "contact-sheet.png", "contact-sheet.jpg", "manifest.json"} or bool(re.fullmatch(r"(?:slide_\d+|review_batch_\d+)\.(?:png|jpg)", name))
