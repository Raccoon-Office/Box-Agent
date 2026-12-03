"""Resolve the publication artifacts from the same verified deck and preview revision."""

import hashlib
import json
from pathlib import Path
import shutil
from uuid import uuid4

import review


def _review_snapshot(deck: Path) -> bytes | None:
    path = deck / "qa" / "visual_review.json"
    if path.resolve() != path or path.is_symlink():
        raise ValueError("视觉审阅记录必须位于任务目录内")
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def _task_output_contract(deck: Path) -> tuple[bool, bool]:
    pack_path = deck / "task_pack.json"
    if not pack_path.exists():
        return False, True
    if pack_path.is_symlink() or pack_path.resolve() != pack_path:
        raise ValueError("task_pack.json 必须位于任务目录内")
    pack = json.loads(pack_path.read_text(encoding="utf-8-sig"))
    choices = (pack.get("choices") or {}) if isinstance(pack, dict) else {}
    output_mode = choices.get("output") or "xml_pptx"
    postprocess = choices.get("static_postprocess") or []
    if output_mode == "html_and_pptx":
        return True, True
    if output_mode == "static_html":
        return True, ("pptx" in postprocess)
    return False, True


def publication_targets(deck: Path, expected_source_sha256: str) -> dict:
    """Return publish_artifact arguments and hashes for the checked publication set."""
    deck = deck.resolve(strict=True)
    pptx = deck / "presentation.pptx"
    if pptx.is_symlink() or pptx.resolve() != pptx or not pptx.is_file():
        raise ValueError("待发布 PPTX 必须是任务目录中的 presentation.pptx")
    if review.file_hash(pptx) != expected_source_sha256:
        raise ValueError("待发布 PPTX 与最终核验哈希不一致")

    snapshot = _review_snapshot(deck)
    preview = review.current_preview(pptx)
    if preview == deck or not preview.is_relative_to(deck):
        raise ValueError("待发布 PDF 的预览目录必须位于任务目录内")
    manifest_path = review._preview_member(preview, "manifest.json")
    manifest_hash = review.file_hash(manifest_path)
    manifest = review._manifest(pptx, preview)
    if manifest.get("source_sha256") != expected_source_sha256:
        raise ValueError("预览对应旧 PPTX，请先重新 preview")
    if snapshot is not None:
        record = json.loads(snapshot)
        if (record.get("source_sha256") == expected_source_sha256 and record.get("preview_directory")
                and record.get("manifest_sha256") != manifest_hash):
            raise ValueError("当前预览清单与视觉审阅核验哈希不一致")
    if "pdf" not in manifest:
        raise ValueError("当前预览清单缺少 PDF 哈希，请在新目录重新 preview 后再发布")
    pdf_record = manifest["pdf"]
    pdf = review._preview_member(preview, pdf_record["file"])

    if (_review_snapshot(deck) != snapshot or review.file_hash(manifest_path) != manifest_hash
            or review.file_hash(pptx) != expected_source_sha256 or review.file_hash(pdf) != pdf_record["sha256"]):
        raise ValueError("待发布文件或预览清单在核验期间已改变")

    want_html, want_pptx_and_pdf = _task_output_contract(deck)
    html_path: Path | None = None
    html_sha: str | None = None
    if want_html:
        import static_html

        html_receipt = static_html.export_static_html(deck, expected_source_sha256)
        html_path = deck / "present.html"
        if html_path.is_symlink() or html_path.resolve() != html_path or not html_path.is_file():
            raise ValueError("待发布 HTML 必须是任务目录中的 present.html")
        html_sha = html_receipt["html_sha256"]
        if html_receipt.get("source_pptx_sha256") != expected_source_sha256 or review.file_hash(html_path) != html_sha:
            raise ValueError("待发布 present.html 与当前已核验 PPTX 版本不一致")

    if want_html and want_pptx_and_pdf:
        key_raw = f"{expected_source_sha256}:{pdf_record['sha256']}:{html_sha}"
    elif want_html:
        key_raw = f"{expected_source_sha256}:{html_sha}:html_only"
    else:
        key_raw = f"{expected_source_sha256}:{pdf_record['sha256']}"
    delivery_key = hashlib.sha256(key_raw.encode("ascii")).hexdigest()
    deliveries_root = deck / "deliveries"
    if deliveries_root.exists() or deliveries_root.is_symlink():
        if deliveries_root.is_symlink() or deliveries_root.resolve() != deliveries_root or not deliveries_root.is_dir():
            raise ValueError("deliveries 目录禁止使用符号链接或非目录文件")
    else:
        deliveries_root.mkdir()
    delivery_dir = deliveries_root / delivery_key
    if delivery_dir.exists() or delivery_dir.is_symlink():
        if delivery_dir.is_symlink() or delivery_dir.resolve() != delivery_dir or not delivery_dir.is_dir():
            raise ValueError("交付快照目录禁止使用符号链接或非目录文件")
    else:
        delivery_dir.mkdir()

    def _stage_verified_copy(src: Path, dst: Path, expected_sha: str, label: str) -> None:
        if dst.exists():
            if dst.is_symlink() or dst.resolve() != dst or review.file_hash(dst) != expected_sha:
                raise ValueError(f"已发布 {label} 快照哈希冲突，拒绝覆写")
            return
        tmp = delivery_dir / f".staging-{dst.name}-{uuid4().hex[:8]}"
        try:
            shutil.copy2(src, tmp)
            if review.file_hash(tmp) != expected_sha:
                raise ValueError(f"待发布 {label} 在复制期间发生改变，拒绝发布未核验字节")
            if dst.exists():
                if dst.is_symlink() or dst.resolve() != dst or review.file_hash(dst) != expected_sha:
                    raise ValueError(f"已发布 {label} 快照哈希冲突，拒绝覆写")
            else:
                tmp.replace(dst)
        finally:
            if tmp.exists():
                tmp.unlink(missing_ok=True)

    publish_paths: list[Path] = []
    evidence: dict[str, dict] = {}
    if want_html and html_path is not None and html_sha is not None:
        pub_html = delivery_dir / "present.html"
        _stage_verified_copy(html_path, pub_html, html_sha, "HTML")
        publish_paths.append(pub_html)
        evidence["html"] = {"path": str(pub_html), "sha256": html_sha}

    if want_pptx_and_pdf:
        pub_pptx = delivery_dir / pptx.name
        pub_pdf = delivery_dir / pdf.name
        _stage_verified_copy(pptx, pub_pptx, expected_source_sha256, "PPTX")
        _stage_verified_copy(pdf, pub_pdf, pdf_record["sha256"], "PDF")
        publish_paths.extend([pub_pptx, pub_pdf])
        evidence["pptx"] = {"path": str(pub_pptx), "sha256": expected_source_sha256}
        evidence["pdf"] = {"path": str(pub_pdf), "sha256": pdf_record["sha256"]}

    evidence["preview_manifest"] = {"path": str(manifest_path), "sha256": manifest_hash}

    if (_review_snapshot(deck) != snapshot or review.file_hash(manifest_path) != manifest_hash
            or review.file_hash(pptx) != expected_source_sha256 or review.file_hash(pdf) != pdf_record["sha256"]):
        raise ValueError("待发布文件或预览清单在核验期间已改变")
    if want_pptx_and_pdf and (
        review.file_hash(delivery_dir / pptx.name) != expected_source_sha256
        or review.file_hash(delivery_dir / pdf.name) != pdf_record["sha256"]
    ):
        raise ValueError("待发布文件或预览清单在核验期间已改变")
    if want_html and html_sha is not None and review.file_hash(delivery_dir / "present.html") != html_sha:
        raise ValueError("待发布 HTML 在核验期间已改变")

    return {
        "publish_artifact_calls": [{"path": str(path), "action": "publish"} for path in publish_paths],
        "publication_evidence": evidence,
    }
