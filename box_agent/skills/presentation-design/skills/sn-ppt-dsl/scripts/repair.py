"""Track bounded, page-scoped repairs across PPTX builds and previews."""

from __future__ import annotations

import json
from hashlib import sha256
from pathlib import Path
import re

from render_scratch import pending_file
from review import file_hash, save_json, _now

MAX_ATTEMPTS = 2
ISSUE_KINDS = ("unspecified", "data_error", "missing_content", "text_overlap",
               "relation_error", "visual_polish")
CRITICAL_KINDS = frozenset({"data_error", "missing_content", "text_overlap", "relation_error"})


class RepairLimitError(ValueError):
    """Keep the existing deliverable and an actionable recovery receipt together."""

    def __init__(self, pptx: Path, page: int):
        ledger = load_ledger(pptx)
        super().__init__(exhausted_message(pptx, page, ledger))
        issue = ledger["issues"].get(str(page), {})
        next_action = "record_fix_with_issue_kind_then_critical_or_partial"
        if issue.get("status") == "awaiting_review":
            next_action = "inspect_pending_pages"
        elif _out_of_repairs(ledger, page):
            next_action = "deliver_partial"
        self.details = {
            "code": "repair_limit", "page": page, "deliverable": str(pptx),
            "published_sources": built_sources(pptx, [page])["pages"],
            "attempts_used": len(issue.get("attempts", [])), "max_attempts": MAX_ATTEMPTS,
            "issue_kind": issue.get("issue_kind", "unspecified"),
            "critical_used": bool(ledger.get("critical_repair")),
            "next_action": next_action,
        }


def archive_sources(pptx, base, digest, captured):
    directory = pptx.parent / "qa" / "built-sources"
    objects = directory / "objects"
    objects.mkdir(parents=True, exist_ok=True)
    files = {}
    for path, data in captured.items():
        key = sha256(data).hexdigest()
        dest = objects / (key + ".xml")
        if not dest.is_file() or file_hash(dest) != key:
            with pending_file(objects, ".xml") as tmp:
                tmp.write_bytes(data)
                tmp.replace(dest)
        files[path.relative_to(base).as_posix()] = key
    save_json(directory / (digest + ".json"), {"pptx_sha256": digest, "sources": files})
    return {k:v for k,v in files.items() if k.startswith("slides/")}, files.get("theme.xml")


def built_sources(pptx, pages=None):
    digest = file_hash(pptx)
    directory = pptx.parent / "qa" / "built-sources"
    manifest = directory / (digest + ".json")
    data = json.loads(manifest.read_text()) if manifest.is_file() else {}
    found = {}
    for name, key in data.get("sources", {}).items():
        match = re.fullmatch(r"slides/slide_(\d+)\.xml", name)
        if not match or data.get("pptx_sha256") != digest or not re.fullmatch(r"[0-9a-f]{64}",key):
            continue
        page = int(match[1])
        if pages is not None and page not in pages:
            continue
        src = directory / "objects" / (key + ".xml")
        if src.is_file() and file_hash(src) == key:
            found[page] = str(src)
    return {"pptx_sha256": digest, "pages": found,
            "unavailable_pages": sorted(set(pages or []) - set(found))}


def _out_of_repairs(ledger, page):
    issue = ledger["issues"].get(str(page), {})
    critical = ledger.get("critical_repair")
    return issue.get("status") == "exhausted" and bool(critical and critical.get("status") != "repairing")


def exhausted_message(pptx, page, ledger=None):
    ledger = ledger or load_ledger(pptx)
    if ledger["issues"].get(str(page), {}).get("status") == "awaiting_review":
        return (f"第 {page} 页的返修已构建，先 preview 并核对当前成品，按实际结果登记 pass 或 fix。"
                "不要重复构建或另建目录重试。")
    if _out_of_repairs(ledger, page):
        return (f"第 {page} 页仍有待修问题，普通返修与集中纠错均已用尽。"
                "保留当前成品，标明未解决的页码和问题，按 partial 交付可用内容。"
                "不要重复构建或将该页登记为 pass。")
    source = built_sources(pptx, [page])["pages"].get(page)
    hint = f" 已导出的本页 XML：{source}。" if source else ""
    return (f"第 {page} 页普通返修预算已用尽，上次成品仍在。对当前成品看图后立即登记："
            "review --status fix --issue-kind <data_error|missing_content|text_overlap|relation_error>，"
            "提供具体问题、当前图片证据和源文件。整册尚未使用集中纠错时，可对已登记且耗尽普通预算的"
            f"硬伤页运行 repair-start --critical --pages {page}；否则保留成品并说明问题（partial）。{hint}")


def _path(pptx: Path) -> Path:
    return pptx.parent / "qa" / "repair_ledger.json"


def attempts_exhausted(issue):
    return bool(issue and issue["status"] != "repairing" and len(issue["attempts"]) >= MAX_ATTEMPTS)


def load_ledger(pptx: Path) -> dict:
    path = _path(pptx)
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    return {"schema_version": "ppt_repair_ledger_v1", "max_attempts_per_page": MAX_ATTEMPTS,
            "issues": {}, "updated_at": _now()}


def _save(pptx: Path, ledger: dict) -> None:
    ledger["updated_at"] = _now()
    save_json(_path(pptx), ledger)


def _sources(pptx: Path, page: int, files: list[str] | None) -> dict[str, str]:
    if not files:
        raise ValueError("标记 fix 须提供 --source-file，绑定需修改的 XML 源文件")
    base = pptx.parent.resolve()
    expected = (base / "slides" / f"slide_{page:02}.xml").resolve()
    result = {}
    for raw in files:
        candidate = Path(raw)
        candidate = (candidate if candidate.is_absolute() else base / candidate).resolve()
        if not candidate.is_relative_to(base) or not candidate.is_file():
            raise ValueError(f"源文件不存在或不在任务目录内：{raw}")
        result[str(candidate)] = file_hash(candidate)
    if str(expected) not in result:
        raise ValueError(f"第 {page} 页须绑定 slides/slide_{page:02}.xml")
    return result


def record_issue(pptx: Path, page: int, finding: str, source_files: list[str] | None,
                 image_sha256: str, issue_kind: str | None = None) -> dict:
    kind = issue_kind or "unspecified"
    if kind not in ISSUE_KINDS:
        raise ValueError(f"未知问题类型：{kind}；可选值：{', '.join(ISSUE_KINDS)}")
    sources = _sources(pptx, page, source_files)
    ledger = load_ledger(pptx)
    key = str(page)
    issue = ledger["issues"].get(key, {"page": page, "attempts": []})
    if issue.get("status") == "repairing":
        raise ValueError(f"第 {page} 页返修尚未完成构建，不能再次记录检查结果")
    issue.update({"status": "exhausted" if len(issue["attempts"]) >= MAX_ATTEMPTS else "needs_fix",
                  "finding": finding.strip(), "issue_kind": kind, "source_files": sources,
                  "detected_pptx_sha256": file_hash(pptx),
                  "detected_image_sha256": image_sha256, "updated_at": _now()})
    ledger["issues"][key] = issue
    _save(pptx, ledger)
    return issue


def begin_repair(pptx: Path, pages: list[int] | None, *, critical: bool = False) -> dict:
    if not pages or len(set(pages)) != len(pages):
        raise ValueError("repair-start 须提供不重复的待修页码")
    ledger = load_ledger(pptx)
    if critical:
        return _begin_critical(pptx, pages, ledger)
    active_critical = ledger.get("critical_repair")
    if active_critical and active_critical.get("status") == "repairing":
        raise ValueError(f"正在进行第 {active_critical['pages']} 页集中硬伤纠错，先完成构建和复验后再开始普通返修")
    for page in pages:
        issue = ledger["issues"].get(str(page))
        if not issue or issue["status"] == "closed":
            raise ValueError(f"第 {page} 页没有待修问题")
        if len(issue["attempts"]) >= MAX_ATTEMPTS:
            raise RepairLimitError(pptx, page)
        if issue["status"] not in {"needs_fix"}:
            raise ValueError(f"第 {page} 页已有返修正在进行，先完成构建和复验")
    build_path = pptx.parent / "qa" / "build.json"
    build = json.loads(build_path.read_text(encoding="utf-8")) if build_path.is_file() else {}
    baseline = {}
    if build.get("verification", {}).get("sha256") == file_hash(pptx):
        baseline = build.get("slide_source_sha256") or {}
    for page in pages:
        issue = ledger["issues"][str(page)]
        before = {}
        for path in issue["source_files"]:
            relative = Path(path).resolve().relative_to(pptx.parent.resolve()).as_posix()
            asset_baseline = (build.get("page_asset_sha256") or {}).get(str(page), {})
            before[path] = baseline.get(relative, asset_baseline.get(relative, file_hash(Path(path))))
        issue["attempts"].append({"number": len(issue["attempts"]) + 1,
                                  "status": "started", "started_at": _now(),
                                  "before_pptx_sha256": file_hash(pptx),
                                  "before_source_sha256": before})
        issue["status"] = "repairing"
    _save(pptx, ledger)
    return {"ok": True, "pages": pages, "remaining_attempts":
            {str(page): MAX_ATTEMPTS - len(ledger["issues"][str(page)]["attempts"]) for page in pages}}


def _begin_critical(pptx: Path, pages: list[int], ledger: dict) -> dict:
    from review import _manifest, _valid_page_evidence, preview_path

    pages = sorted(pages)
    digest = file_hash(pptx)
    previous = ledger.get("critical_repair")
    if previous:
        if (previous["status"] == "repairing" and previous["pages"] == pages
                and previous["baseline_pptx_sha256"] == digest):
            return {"ok": True, "pages": pages, "critical": True, "resumed": True,
                    "remaining_critical_repairs": 0}
        raise ValueError("本册已使用一次集中硬伤纠错；继续原绑定尝试的构建与复验，或交付 partial")
    if any(issue["status"] == "repairing" for issue in ledger["issues"].values()):
        raise ValueError("先完成正在进行的普通返修，再集中登记硬伤页")
    extra = sorted(set(source_changes(pptx, require_preview=True)) - set(pages))
    if extra:
        raise ValueError(f"还有未提交改动影响第 {extra} 页；先恢复这些改动，或单独普通 fix 后再登记集中纠错")
    report_path = pptx.parent / "qa" / "visual_review.json"
    build_path = pptx.parent / "qa" / "build.json"
    if not report_path.is_file() or not build_path.is_file():
        raise ValueError("集中纠错需要当前 PPTX 的预览、看图记录与构建源文件记录")
    report = json.loads(report_path.read_text(encoding="utf-8"))
    build = json.loads(build_path.read_text(encoding="utf-8"))
    if report.get("source_sha256") != digest or build.get("verification", {}).get("sha256") != digest:
        raise ValueError("集中纠错的证据与构建记录必须属于当前 PPTX")
    manifest = _manifest(pptx, preview_path(pptx, report["preview_directory"]),
                         require_text_verification=False)
    observations = {item["page"]: item for item in report.get("page_results", [])}
    prepared = {}
    for page in pages:
        issue = ledger["issues"].get(str(page))
        if (not issue or issue["status"] != "exhausted"
                or len(issue["attempts"]) < MAX_ATTEMPTS):
            raise ValueError(f"第 {page} 页须先完成两轮普通返修并登记仍存在的硬伤")
        if issue.get("issue_kind") not in CRITICAL_KINDS or not issue.get("finding", "").strip():
            raise ValueError(f"第 {page} 页须以 --issue-kind 登记具体硬伤；美化或未分类问题不使用集中纠错")
        observation = observations.get(page, {})
        if (issue.get("detected_pptx_sha256") != digest or observation.get("status") != "fix"
                or observation.get("finding") != issue["finding"]
                or observation.get("image_sha256") != issue.get("detected_image_sha256")
                or observation.get("image_sha256") != manifest["pages"][page - 1]["sha256"]
                or not _valid_page_evidence(observation, manifest)):
            raise ValueError(f"第 {page} 页须先看当前成品并以有效图片证据登记 fix")
        sources = _sources(pptx, page, list(issue["source_files"]))
        baseline = {}
        for path in sources:
            name = Path(path).relative_to(pptx.parent.resolve()).as_posix()
            before = (build.get("slide_source_sha256") or {}).get(name)
            if before is None:
                before = (build.get("page_asset_sha256") or {}).get(str(page), {}).get(name)
            if before is None and name == "theme.xml":
                before = build.get("theme_sha256")
            if before is None or issue["source_files"][path] not in {before, sources[path]}:
                raise ValueError(f"第 {page} 页源文件绑定须匹配当前成品的已导出源或当前工作稿；"
                                 "请对现有成品登记实际观察并绑定对应页面源文件")
            baseline[path] = before
        prepared[str(page)] = {"status": "started", "started_at": _now(),
                               "before_pptx_sha256": digest, "before_source_sha256": baseline,
                               "working_source_sha256": sources,
                               "issue_kind": issue["issue_kind"], "finding": issue["finding"],
                               "evidence_image_sha256": issue["detected_image_sha256"]}
    ledger["critical_repair"] = {"pages": pages, "baseline_pptx_sha256": digest,
                                 "status": "repairing", "started_at": _now()}
    for key, attempt in prepared.items():
        ledger["issues"][key].update(status="repairing", critical_attempt=attempt)
    _save(pptx, ledger)
    return {"ok": True, "pages": pages, "critical": True, "resumed": False,
            "remaining_critical_repairs": 0}


def source_changes(pptx: Path, *, require_preview: bool = False) -> dict:
    """Return the old hash for every changed page dependency in the managed deck."""
    qa = pptx.parent / "qa"
    if not pptx.is_file() or not (qa / "build.json").is_file():
        return {}
    build = json.loads((qa / "build.json").read_text(encoding="utf-8"))
    previous = build.get("slide_source_sha256") or {}
    if not previous or build.get("verification", {}).get("sha256") != file_hash(pptx):
        return {}
    if require_preview and not (qa / "visual_review.json").is_file():
        return {}
    slides = pptx.parent / "slides"
    current = {item.relative_to(pptx.parent).as_posix(): file_hash(item)
               for item in slides.glob("slide_*.xml")}
    changes = {}
    def note(page, key, old, retained=True):
        change = changes.setdefault(page, {"retained": True, "before": {}})
        change["retained"] &= retained
        change["before"][key] = old

    for name in sorted(set(previous) | set(current)):
        match = re.fullmatch(r"slides/slide_(\d+)\.xml", name)
        if match and previous.get(name) != current.get(name):
            note(int(match.group(1)), name, previous.get(name), name in previous and name in current)
    dependencies = {}
    for page, assets in (build.get("page_asset_sha256") or {}).items():
        for name, old in assets.items():
            dependencies.setdefault(name, []).append((int(page), old))
    if "theme_sha256" in build:
        for name in previous:
            match = re.fullmatch(r"slides/slide_(\d+)\.xml", name)
            if match:
                dependencies.setdefault("theme.xml", []).append((int(match.group(1)), build["theme_sha256"]))
    for name, references in dependencies.items():
        item = (pptx.parent / name).resolve()
        current_hash = file_hash(item) if item.is_relative_to(pptx.parent.resolve()) and item.is_file() else None
        for page, old in references:
            if current_hash != old:
                note(page, name, old)
    return changes


def _hash_or_none(path: str):
    file = Path(path)
    return file_hash(file) if file.is_file() else None


def _active_attempt(issue: dict) -> dict:
    critical = issue.get("critical_attempt")
    return critical if critical else issue["attempts"][-1]


def validate_build(pptx: Path) -> dict:
    """Prepare a ledger update in memory. A failed render or package check spends no implicit attempt."""
    ledger = load_ledger(pptx)
    changes = source_changes(pptx, require_preview=True)
    critical = ledger.get("critical_repair")
    if critical and critical["status"] == "repairing":
        if critical["baseline_pptx_sha256"] != file_hash(pptx):
            raise ValueError("集中纠错的基线 PPTX 已改变，须保留原绑定成品继续处理")
        extra = sorted(set(changes) - set(critical["pages"]))
        if extra:
            raise ValueError(f"集中纠错仅批准第 {critical['pages']} 页，实际还影响第 {extra} 页。"
                             "恢复范围外的源码或共用素材，再局部修复已批准页；范围外问题须单独普通 fix。"
                             "本次不能扩大集中纠错范围，无法局部修复时保留成品并交付 partial")
    for page, change in changes.items():
        if not change["retained"]:
            raise ValueError(f"第 {page} 页在预览后增删；请保留已确认的页序")
        key = str(page)
        issue = ledger["issues"].get(key)
        old = {str((pptx.parent / name).resolve()): value for name, value in change["before"].items()}
        if issue is None:
            issue = {"page": page, "attempts": [], "status": "needs_fix", "source_files": {},
                     "finding": "本页源文件已更新，须在新成品中核对画面",
                     "detected_pptx_sha256": file_hash(pptx)}
            ledger["issues"][key] = issue
        if issue["status"] != "repairing":
            if attempts_exhausted(issue):
                raise RepairLimitError(pptx, page)
            issue["attempts"].append({"number": len(issue["attempts"]) + 1, "status": "started",
                   "origin": "observed_source_change", "started_at": _now(),
                   "before_pptx_sha256": file_hash(pptx), "before_source_sha256": {}})
            issue["status"] = "repairing"
        issue["source_files"].update(old)
        _active_attempt(issue)["before_source_sha256"].update(old)
    for issue in ledger["issues"].values():
        if issue["status"] != "repairing":
            continue
        attempt = _active_attempt(issue)
        before = attempt["before_source_sha256"]
        if attempt["status"] != "started" or not any(_hash_or_none(path) != digest for path, digest in before.items()):
            raise ValueError(f"第 {issue['page']} 页绑定的源文件未修改，不能计作返修构建")
    return ledger


def record_build(pptx: Path, prepared: dict | None = None) -> None:
    ledger = prepared if prepared is not None else load_ledger(pptx)
    if not ledger["issues"]:
        return
    digest = file_hash(pptx)
    for issue in ledger["issues"].values():
        if issue["status"] == "repairing":
            attempt = _active_attempt(issue)
            attempt.update({"status": "built", "built_at": _now(), "pptx_sha256": digest,
                            "after_source_sha256": {path: _hash_or_none(path) for path in issue["source_files"]}})
            issue["status"] = "awaiting_review"
        elif issue["status"] == "awaiting_review":
            # Any changed page would have entered a new attempt above. Its outstanding review
            # can be completed on the new package even when another page alone was rebuilt.
            _active_attempt(issue)["review_pptx_sha256"] = digest
    critical = ledger.get("critical_repair")
    if critical and critical["status"] == "repairing":
        critical.update(status="awaiting_review", built_pptx_sha256=digest, built_at=_now())
    _save(pptx, ledger)


def validate_pass(pptx: Path, page: int) -> None:
    ledger = load_ledger(pptx)
    if _out_of_repairs(ledger, page):
        raise RepairLimitError(pptx, page)
    issue = ledger["issues"].get(str(page))
    if not issue or issue["status"] == "closed":
        return
    attempt = _active_attempt(issue) if issue["attempts"] or issue.get("critical_attempt") else None
    if (issue["status"] != "awaiting_review" or not attempt or attempt["status"] != "built"
            or attempt.get("review_pptx_sha256", attempt["pptx_sha256"]) != file_hash(pptx)):
        raise ValueError(f"第 {page} 页仍有待修问题；须修改源文件、重建 PPTX 并预览后才能记 pass")


def close_issue(pptx: Path, page: int) -> None:
    ledger = load_ledger(pptx)
    issue = ledger["issues"].get(str(page))
    if issue and issue["status"] != "closed":
        issue["status"] = "closed"
        issue["resolved_pptx_sha256"] = file_hash(pptx)
        issue["resolved_at"] = _now()
        critical = ledger.get("critical_repair")
        if critical and all(ledger["issues"][str(number)]["status"] == "closed" for number in critical["pages"]):
            critical.update(status="closed", resolved_pptx_sha256=file_hash(pptx), resolved_at=_now())
        _save(pptx, ledger)


def unresolved_status(pptx: Path, *, visual_review: bool = False) -> str | None:
    issues = [issue for issue in load_ledger(pptx)["issues"].values() if issue["status"] != "closed"]
    if any(issue["status"] == "exhausted" for issue in issues):
        return "partial"
    # A rebuilt page still has an open repair until reviewed, but does not request another edit.
    if visual_review and issues and all(issue["status"] == "awaiting_review" for issue in issues):
        return "partial"
    return "needs_fix" if issues else None


def unresolved_issues(pptx: Path) -> list[dict]:
    """Return page, finding and spent attempts for an honest partial handoff."""
    return [{"page": issue["page"], "finding": issue["finding"],
             "status": issue["status"], "attempts_used": len(issue["attempts"]),
             "max_attempts": MAX_ATTEMPTS, "issue_kind": issue.get("issue_kind", "unspecified"),
             "critical_attempt": issue.get("critical_attempt")}
            for issue in load_ledger(pptx)["issues"].values() if issue["status"] != "closed"]
