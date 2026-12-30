#!/usr/bin/env python3
"""校验 SML 页面并通过本地渲染器生成可编辑演示文稿。"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from contextlib import suppress
from urllib.parse import urlsplit
import xml.etree.ElementTree as ET

from render_scratch import fontconfig_env, pending_file

ROOT = Path(__file__).resolve().parents[1]
VENDOR = ROOT / "vendor" / "doubao"
sys.path.insert(0, str(VENDOR / "scripts"))
import xml_lint

NAMESPACE = "https://www.larkoffice.com/sml/2.0"
ET.register_namespace("", NAMESPACE)
ET.register_namespace("svg", "http://www.w3.org/2000/svg")


class DeckError(ValueError):
    """携带可定位错误，禁止把不完整成品标为成功。"""


def save_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temp.replace(path)


def local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def read_xml(path: Path, captured=None) -> ET.Element:
    raw = path.read_bytes()
    if captured is not None:
        captured[path] = raw
    text = raw.decode("utf-8")
    if "<!DOCTYPE" in text or "<!ENTITY" in text:
        raise DeckError(f"{path}：页面源文件不支持 DTD 或外部实体")
    try:
        return ET.fromstring(text)
    except ET.ParseError as exc:
        raise DeckError(f"{path}：XML 解析失败：{exc}") from exc


def natural_key(path: Path) -> tuple:
    return tuple(int(part) if part.isdigit() else part for part in re.split(r"(\d+)", path.name))


def load_source(path: Path, captured=None, selected_page=None) -> tuple[ET.Element, dict[int, Path], list[Path]]:
    """目录中的逐页 XML 是修改基线，不引入第二种作者格式。"""
    origins: dict[int, Path] = {}
    if path.is_file():
        root = read_xml(path, captured)
        if local_name(root.tag) == "slide":
            deck = ET.Element(f"{{{NAMESPACE}}}presentation", {"width": "960", "height": "540"})
            deck.append(root)
            root = deck
        if local_name(root.tag) != "presentation":
            raise DeckError("输入必须是 presentation 或 slide XML")
        for node in root.iter():
            origins[id(node)] = path.parent
        return root, origins, [path]
    slide_dir = path / "slides"
    pages = [selected_page] if selected_page else sorted(slide_dir.glob("slide_*.xml"), key=natural_key)
    if not pages:
        raise DeckError(f"没有找到 {slide_dir}/slide_*.xml")
    root = ET.Element(f"{{{NAMESPACE}}}presentation", {"width": "960", "height": "540"})
    theme = path / "theme.xml"
    files = []
    if theme.exists():
        element = read_xml(theme, captured)
        if local_name(element.tag) != "theme":
            raise DeckError("theme.xml 的根元素必须是 theme")
        root.append(element)
        files.append(theme)
    for page in pages:
        element = read_xml(page, captured)
        if local_name(element.tag) != "slide":
            raise DeckError(f"{page}：逐页文件根元素必须是 slide")
        root.append(element)
        for node in element.iter():
            origins[id(node)] = page.parent
    outline = path / "outline.md"
    if outline.exists() and not selected_page:
        count = len(re.findall(r"^## 第\s*\d+\s*页", outline.read_text(encoding="utf-8"), re.M))
        if count and count != len(pages):
            raise DeckError(f"大纲要求 {count} 页，但 XML 只有 {len(pages)} 页")
    return root, origins, files + pages


def to_node(element: ET.Element, origins: dict[int, Path], address: str = "") -> dict:
    tag = local_name(element.tag)
    address = address or "/presentation"
    node = {"tag": tag, "attrs": dict(element.attrib), "text": element.text or "", "tail": element.tail or "", "path": address}
    if element.tag.startswith("{http://www.w3.org/2000/svg}"):
        # 独立 SVG 必须保留自己的命名空间，避免被误当成页面元素。
        raw = ET.tostring(element, encoding="unicode")
        raw = raw.replace("svg:", "").replace('xmlns:svg=', 'xmlns=')
        node["svg"] = raw
        return node
    if tag == "img":
        source = element.get("src", "")
        asset = Path(source).expanduser()
        # A drive-qualified local path also starts with a letter and a colon.
        if not source or (re.match(r"^[a-zA-Z][\w+.-]*:", source)
                          and (not asset.is_absolute() or "://" in source)):
            raise DeckError(f"{address}：img.src 必须是本地路径，不使用 URL 或飞书 file_token")
        asset = asset if asset.is_absolute() else origins[id(element)] / asset
        node["asset"] = str(asset.resolve())
    children = []
    counts: dict[str, int] = {}
    for child in element:
        name = local_name(child.tag)
        counts[name] = counts.get(name, 0) + 1
        children.append(to_node(child, origins, f"{address}/{name}[{counts[name]}]"))
    node["children"] = children
    return node


def find_node() -> str:
    configured = os.environ.get("BOX_AGENT_NODE")
    node = configured if configured and Path(configured).is_file() else shutil.which("node")
    if not node:
        raise DeckError("缺少 Node.js，请安装 Node.js 22 或 24 后运行 npm ci")
    return node


def check_image_sources(source: Path, payload: dict) -> None:
    """核对页面引用与素材来源，阻止程序场景画冒充生图或事实照片。"""
    images = []
    stack = [payload]
    while stack:
        item = stack.pop()
        if item["tag"] == "img":
            images.append(item)
        stack.extend(item.get("children", []))
    if not images:
        return

    deck = source if source.is_dir() else source.parent.parent if source.parent.name == "slides" else source.parent
    assets = (deck / "assets").resolve()
    manifest = assets / "sources.json"
    if not manifest.is_file():
        raise DeckError(f"引用了图片，但缺少素材来源清单：{manifest}")
    try:
        records = json.loads(manifest.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise DeckError(f"素材来源清单不是有效 JSON：{manifest}") from exc
    if not isinstance(records, list):
        raise DeckError("assets/sources.json 必须是数组")
    by_file = {}
    for record in records:
        if not isinstance(record, dict) or not isinstance(record.get("file"), str):
            raise DeckError("素材来源记录必须包含 file 字符串")
        name = record["file"]
        if name in by_file:
            raise DeckError(f"素材来源清单重复记录：{name}")
        by_file[name] = record

    permitted = {
        "fact_photo": {"user_provided", "web_search"},
        "scene_illustration": {"user_provided", "web_search", "image_generation"},
        "diagram": {"user_provided", "web_search", "programmatic_vector"},
        "icon": {"user_provided", "web_search", "programmatic_vector"},
    }
    for image in images:
        image_path = Path(image["asset"])
        try:
            name = image_path.relative_to(assets).as_posix()
        except ValueError as exc:
            raise DeckError(f"{image['path']}：图片必须位于当前任务的 assets/ 目录") from exc
        if not image_path.is_file():
            raise DeckError(f"{image['path']}：图片不存在：{image_path}")
        image["asset_sha256"] = hashlib.sha256(image_path.read_bytes()).hexdigest()
        record = by_file.get(name)
        if record is None:
            raise DeckError(f"{image['path']}：assets/sources.json 缺少 {name} 的来源记录")
        role = record.get("role")
        origin = record.get("origin")
        if role not in permitted or origin not in permitted[role]:
            raise DeckError(f"{image['path']}：{name} 的图片用途 {role!r} 与来源 {origin!r} 不相符")
        if origin == "web_search":
            url = str(record.get("source_url") or "")
            parsed = urlsplit(url)
            if parsed.scheme not in {"http", "https"} or not parsed.netloc or not record.get("license"):
                raise DeckError(f"{image['path']}：搜图素材 {name} 缺少有效来源页或许可")
        elif origin == "image_generation":
            prompt = str(record.get("prompt_file") or "")
            prompt_path = (deck / prompt).resolve()
            if not record.get("model") or not prompt or not prompt_path.is_file() or not prompt_path.is_relative_to(assets):
                raise DeckError(f"{image['path']}：生图素材 {name} 缺少模型或 assets/ 内的提示词文件")


def check_source(path: Path, report_path: Path, captured=None, selected_page=None) -> tuple[dict, dict]:
    root, origins, files = load_source(path, captured, selected_page)
    from xml_equivalence import normalize_chart_containers, normalize_shape_fill
    equivalents = normalize_chart_containers(root) + normalize_shape_fill(root)
    report = xml_lint.lint_xml(ET.tostring(root, encoding="unicode"), str(path))
    report['applied_equivalences'] = equivalents
    report["source_files"] = [str(file) for file in files]
    save_json(report_path, report)
    if report["summary"]["error_count"]:
        errors = report["document"]["errors"] + [issue for slide in report["slides"] for issue in slide["errors"]]
        messages = " ｜ ".join(issue["message"] for issue in errors[:2])
        raise DeckError(f"静态校验发现 {report['summary']['error_count']} 个错误：{messages}。详情：{report_path}")
    payload = to_node(root, origins)
    check_image_sources(path, payload)
    payload["source_sha256"] = hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    return payload, report


def run_renderer(payload: dict, output: Path | None, project: Path) -> dict:
    faces = set()
    pending = [payload]
    while pending:
        node = pending.pop()
        pending.extend(node.get("children", []))
        attrs = node.get("attrs", {})
        if attrs.get("fontFamily"):
            faces.add((attrs["fontFamily"], 700 if attrs.get("bold") in ("1", "true") else 400,
                       "italic" if attrs.get("italic") in ("1", "true") else "normal"))
    with pending_file(None, ".json") as source:
        source.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        command = [find_node(), str(ROOT / "scripts" / "render.mjs"), str(source)]
        command += [str(output)] if output else ["--check"]
        with fontconfig_env(project, faces) as env:
            result = subprocess.run(command, text=True, capture_output=True, timeout=180, env=env)
        if result.returncode:
            raise DeckError(result.stderr.strip() or result.stdout.strip() or "本地编译失败")
        return json.loads(result.stdout)


def check_pages(deck: Path, numbers: list[int], candidate: Path | None = None) -> dict:
    if not deck.is_dir() or any(n < 1 for n in numbers):
        raise DeckError("按页检查需要任务目录和正整数页码")
    by_number = {}
    for path in (deck / "slides").glob("slide_*.xml"):
        match = re.fullmatch(r"slide_(\d+)\.xml", path.name)
        if match:
            by_number.setdefault(int(match[1]), []).append(path)
    results = []
    for number in dict.fromkeys(numbers):
        record = {"page": number, "ok": False}
        report_path = deck / "qa" / f"slide_{number:02d}.json"
        before = report_path.stat().st_mtime_ns if report_path.is_file() else None
        try:
            paths = [candidate] if candidate is not None else by_number.get(number, [])
            if len(paths) != 1:
                raise DeckError("页面文件缺失" if not paths else "有多个文件使用同一页码")
            payload, report = check_source(deck, report_path, selected_page=paths[0])
            run_renderer(payload, None, deck)
            record.update(ok=True, warnings=report["summary"]["warning_count"])
        except (ValueError, OSError, subprocess.SubprocessError) as exc:
            record["error"] = str(exc)
            if report_path.is_file() and report_path.stat().st_mtime_ns != before:
                details = json.loads(report_path.read_text(encoding="utf-8"))
                groups = [details.get("document", {}), *details.get("slides", [])]
                findings = []
                for group in groups:
                    for issue in group.get("errors", []):
                        if len(findings) < 6:
                            findings.append({key: value for key, value in issue.items()
                                             if key in {"message", "code", "hint", "path", "object", "related_objects", "measurement"}})
                if findings:
                    record["diagnostics"] = findings
            else:
                details = {"page": number}
            details["check_error"] = str(exc)
            save_json(report_path, details)
        record["report"] = str(report_path)
        results.append(record)
    return {"ok": all(r["ok"] for r in results), "pages": results}


def submit_page(deck, number, data, patch):
    if number < 1 or not deck.is_dir():
        raise DeckError("submit 需要任务目录和一个正整数页码")
    slides = deck / "slides"
    slides.mkdir(exist_ok=True)
    matches = [p for p in slides.glob("slide_*.xml") if re.fullmatch(r"slide_0*" + str(number) + r"\.xml", p.name)]
    if len(matches) > 1:
        raise DeckError("有多个文件使用同一页码")
    target = matches[0] if matches else slides / f"slide_{number:02d}.xml"
    if target.is_symlink() or slides.resolve().parent != deck.resolve():
        raise DeckError("页面源需要位于本任务的 slides 目录内")
    before = target.read_bytes() if target.is_file() else None
    if patch:
        if before is None:
            raise DeckError("局部修改要求该页已有 XML")
        edits = json.loads(data)
        if not isinstance(edits, list) or not edits:
            raise DeckError("--patch 需要非空的 before/after 数组")
        text = before.decode("utf-8")
        changes = []
        for edit in edits:
            if not isinstance(edit, dict) or not all(isinstance(edit.get(k), str) for k in ("before", "after")):
                raise DeckError("每个替换需要字符串 before 和 after")
            match = edit["before"]
            if not match or text.count(match) != 1:
                raise DeckError("原文在目标页需要唯一匹配，请带上相邻文字或 XML 标签")
            start = text.index(match)
            changes.append((start, start + len(match), edit["after"]))
        end = len(text)
        for start, stop, after in sorted(changes, reverse=True):
            if stop > end:
                raise DeckError("替换范围重叠，请合并为一次替换")
            text = text[:start] + after + text[stop:]
            end = start
        data = text.encode("utf-8")
    pptx = deck / "presentation.pptx"
    if before != data and pptx.is_file():
        from repair import RepairLimitError, attempts_exhausted, load_ledger
        issue = load_ledger(pptx)["issues"].get(str(number))
        if attempts_exhausted(issue):
            limit = RepairLimitError(pptx, number)
            exported = limit.details["published_sources"].get(number)
            if exported and Path(exported).read_bytes() != data:
                return {"ok": False, "saved": False, "page": number, "source": str(target),
                        "error": str(limit), "exported_source": exported, **limit.details}
    with pending_file(slides, ".xml") as temporary:
        temporary.write_bytes(data)
        result = check_pages(deck, [number], temporary)
        if result["ok"]:
            if (target.read_bytes() if target.exists() else None) != before:
                raise DeckError("检查期间本页已被其他写入更新，请对当前页重新应用修改")
            temporary.replace(target)
        else:
            result["repair_hint"] = (
                "本次提交未保存，source 是目标路径。请按 diagnostics 修改刚提交的 XML 或生成它的脚本。"
                "若相同坐标仍报错，核对实际输出和共用页眉页脚。"
            )
        result["source"] = str(target)
        result["saved"] = result["ok"]
        return result


def active_preview(pptx: Path) -> Path:
    """Use the review's current preview, or a fresh path after a rebuild."""
    from review import _manifest, file_hash, preview_path
    report = pptx.parent / "qa" / "visual_review.json"
    if report.is_file():
        try:
            data = json.loads(report.read_text(encoding="utf-8"))
            preview = preview_path(pptx, data["preview_directory"])
            if data.get("source_sha256") == file_hash(pptx) and preview.is_dir():
                _manifest(pptx, preview, require_text_verification=False)
                return preview
        except (OSError, ValueError, KeyError, TypeError):
            pass
    initial = pptx.parent / "preview"
    prefix = file_hash(pptx)[:12]
    candidates = sorted((pptx.parent / "qa" / "previews").glob(f"pptx-{prefix}*"))
    for candidate in [initial, *candidates]:
        if candidate.is_dir():
            try:
                _manifest(pptx, candidate, require_text_verification=False)
                return candidate
            except (OSError, ValueError, KeyError, TypeError):
                pass
    if not initial.exists():
        return initial
    previews = pptx.parent / "qa" / "previews"
    candidate = previews / f"pptx-{prefix}"
    if not candidate.exists():
        return candidate
    return Path(tempfile.mkdtemp(prefix=f"pptx-{prefix}-", dir=previews))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["check", "submit", "build", "verify", "preview", "review", "repair-start", "page-source"])
    parser.add_argument("input", type=Path, help="任务目录、XML 或最终 PPTX 的路径")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--report", type=Path)
    parser.add_argument("--expected-pages", type=int)
    parser.add_argument("--source", type=Path, action="append", default=[], help="核对数字所用的原始文本或 Markdown")
    parser.add_argument("--numeric-dates", action="store_true")
    parser.add_argument("--batch-size", type=int, choices=[2, 3, 4], default=4)
    parser.add_argument("--pages", nargs="+", type=int)
    parser.add_argument("--patch", action="store_true", help="从 stdin 读取只应用于指定页的 before/after JSON")
    parser.add_argument("--status", choices=["pass", "fix"])
    parser.add_argument("--finding", default="")
    parser.add_argument("--evidence-image", action="append", default=[])
    parser.add_argument("--source-file", action="append", default=[])
    parser.add_argument("--issue-kind", choices=["data_error", "missing_content", "text_overlap", "relation_error", "visual_polish"],
                        help="review --status fix 的具体问题类型；硬伤纠错需绑定已登记问题")
    parser.add_argument("--critical", action="store_true", help="repair-start：开启整册唯一一次集中硬伤纠错")
    args = parser.parse_args()
    source = args.input.expanduser().resolve()
    try:
        if args.critical and args.command != "repair-start":
            raise DeckError("--critical 只用于 repair-start")
        if args.issue_kind and (args.command != "review" or args.status != "fix"):
            raise DeckError("--issue-kind 只用于 review --status fix")
        if args.command == "submit":
            if not args.pages or len(args.pages) != 1:
                raise DeckError("submit 用 --pages 指定一个页码；可在同一模型回复中批量提交")
            result = submit_page(source, args.pages[0], sys.stdin.buffer.read(), args.patch)
            print(json.dumps(result, ensure_ascii=False), file=sys.stdout if result["ok"] else sys.stderr)
            return 0 if result["ok"] else 1
        if args.command == "check" and args.pages:
            result = check_pages(source, args.pages)
            if args.report:
                output = args.report.resolve()
                if any(output == Path(item["report"]) for item in result["pages"] if "report" in item):
                    raise DeckError("汇总报告与单页详情须使用不同路径")
                save_json(output, result)
            print(json.dumps(result, ensure_ascii=False), file=sys.stdout if result["ok"] else sys.stderr)
            return 0 if result["ok"] else 1
        if args.command == "page-source":
            from repair import built_sources
            result = built_sources(source, args.pages)
            if args.pages:
                excerpts = {}
                for page, path in result["pages"].items():
                    root = read_xml(Path(path))
                    lines = ["".join(node.itertext()).strip() for node in root.findall(".//{*}data//{*}p")]
                    text = "\n".join(line for line in lines if line)
                    excerpts[page] = text[:800] + ("…" if len(text) > 800 else "")
                result["visible_text_excerpt"] = excerpts
            print(json.dumps(result, ensure_ascii=False))
            return 0
        if args.command == "repair-start":
            from repair import begin_repair
            result = begin_repair(source, args.pages, critical=args.critical)
            print(json.dumps(result, ensure_ascii=False))
            return 0
        if args.command in {"verify", "preview", "review"}:
            from verify import verify_pptx, preview_pptx
            from review import current_review_status, record_review, preview_path
            result = verify_pptx(source, args.expected_pages, sources=args.source, numeric_dates=args.numeric_dates)
            from repair import built_sources, source_changes
            changed = source_changes(source)
            if changed:
                result['unbuilt_pages'] = sorted(changed)
                result['editing_note'] = '以下审阅绑定当前 PPTX；未导出修改单列，不能用此结论确认修改后的画面。'
                result['published_sources'] = built_sources(source, sorted(changed))['pages']
            if args.command == "preview":
                preview = preview_path(source, args.output) if args.output else active_preview(source)
                result["preview"] = preview_pptx(source, preview, args.batch_size)
                if result["preview"].get("ok") is False:
                    result.update(ok=False, code=result["preview"].get("failure_code", "preview_failed"),
                                  visual_review="needs_text_verification", next_action="inspect_text_diagnostics")
                    save_json(args.report or source.parent / "qa" / "preview.json", result)
                    print(json.dumps(result, ensure_ascii=False), file=sys.stderr)
                    return 1
            elif args.command == "review":
                preview = preview_path(source, args.output) if args.output else active_preview(source)
                result.update(record_review(source, preview, args.pages, args.status,
                                            args.finding, args.evidence_image, args.source_file, issue_kind=args.issue_kind))
            result["visual_review"] = current_review_status(source)
            from repair import unresolved_issues
            result["repair_issues"] = unresolved_issues(source)
            if args.command in {"verify", "preview", "review"} and result["visual_review"] == "passed" and not result["repair_issues"]:
                from delivery import keep_reviewed
                report = json.loads((source.parent / "qa" / "visual_review.json").read_text(encoding="utf-8"))
                if report["source_sha256"] != result["sha256"]:
                    raise DeckError("工作稿在审阅与交付之间已变化，请使用本轮看过的版本")
                result["delivery_path"] = str(keep_reviewed(source, report["source_sha256"]))
            if args.command != "review":
                if result["visual_review"] in {"passed", "partial", "needs_fix"}:
                    review = json.loads((source.parent / "qa" / "visual_review.json").read_text(encoding="utf-8"))
                    result.update({key: review[key] for key in ("reviewed_final_pages", "fix_pages", "pending_pages")})
                else:
                    result.update({"reviewed_final_pages": [], "fix_pages": [], "pending_pages": list(range(1, result["slides"] + 1))})
            from repair import load_ledger
            ledger = load_ledger(source)
            result["repair_budget"] = {
                "max_ordinary_attempts_per_page": ledger.get("max_attempts_per_page", 2),
                "critical_repair_available": not bool(ledger.get("critical_repair")),
                "critical_repair": ledger.get("critical_repair"),
            }
            if result.get("delivery_path") and not changed:
                result["next_action"] = "publish"
                result["delivery_note"] = (
                    "delivery_path 已按逐页审阅版本校验文件指纹。以本回执的页数、图表数据和待办为准。"
                    "若用户另指定路径，原样复制到该路径后发布，避免覆盖无关文件。"
                    "补查只针对缺少证据的要求或新疑点，无需再解析中间报告或解压同一文件。"
                    "除非用户指定，字数、关键词出现页数和内部字段名都不作为验收条件。"
                )
            elif result.get("text_verification_failed_pages"):
                result["next_action"] = "repair_recorded_issues"
            elif result["pending_pages"]:
                result["next_action"] = "inspect_pending_pages"
            elif any(issue["status"] == "exhausted" for issue in result["repair_issues"]):
                result["next_action"] = "review_critical_eligibility" if not ledger.get("critical_repair") else "deliver_partial"
            elif result["repair_issues"] or result.get("unbuilt_pages"):
                result["next_action"] = "repair_recorded_issues"
            else:
                result["next_action"] = "deliver_partial"
            if result["next_action"] == "inspect_pending_pages":
                from review import _manifest
                preview = preview_path(source, args.output) if args.output else active_preview(source)
                if not (preview / "manifest.json").is_file():
                    result["next_action"] = "preview"
                else:
                    manifest = _manifest(source, preview, require_text_verification=False)
                    if not manifest["text_verification"]["ok"]:
                        result["next_action"] = "inspect_text_diagnostics"
                        result["preview"] = preview_pptx(source, preview, args.batch_size)
                    else:
                        from verify import text_verification_current
                        if not text_verification_current(manifest["text_verification"]):
                            result["next_action"] = "preview"
                        else:
                            pending = set(result["pending_pages"])
                            result["pages_to_inspect"] = [
                                {"page": page["page"], "inspect": str(preview / page.get("view_file", page["file"])),
                                 "risks": page["risks"]}
                                for page in manifest["pages"] if page["page"] in pending
                            ]
                            from verify import next_inspection, review_targets
                            targets = review_targets(preview, manifest)
                            result["batches"] = [batch for batch in targets["batches"] if pending.intersection(batch["pages"])]
                            result["risk_images"] = [image for image in targets["risk_images"] if pending.intersection(image["pages"])]
                            result["next_inspection"] = next_inspection(result["pages_to_inspect"], result["batches"])
            # Keep the current decision and outstanding pages visible even for long evidence reports.
            first = ("ok", "next_action", "visual_review", "delivery_path", "delivery_note", "next_inspection", "pending_pages", "fix_pages",
                     "unbuilt_pages", "reviewed_final_pages", "repair_issues", "slides", "native_charts")
            result = {**{key: result[key] for key in first if key in result}, **result}
            if args.command == "preview":
                save_json(args.report or source.parent / "qa" / "preview.json", result)
            if args.report:
                save_json(args.report, result)
            print(json.dumps(result, ensure_ascii=False))
            return 0
        base = source if source.is_dir() else source.parent
        report_path = (args.report or base / "qa" / "xml-lint.json").resolve()
        # validate_build needs the last successful build until the new PPTX is verified.
        if args.command == "build" and report_path == (base / "qa" / "build.json").resolve():
            report_path = base / "qa" / "xml-lint.json"
        captured = {} if args.command == "build" and source.is_dir() else None
        payload, report = check_source(source, report_path, captured)
        if args.command == "check":
            result = run_renderer(payload, None, base)
            result.pop("texts", None)
            result.update({"report": str(report_path), "summary": report["summary"], "source_sha256": payload["source_sha256"]})
        else:
            output = (args.output or base / "presentation.pptx").resolve()
            if output.suffix.lower() != ".pptx":
                raise DeckError("输出文件扩展名必须是 .pptx，防止覆盖 XML 源文件")
            output.parent.mkdir(parents=True, exist_ok=True)
            from repair import validate_build, record_build
            repair_plan = validate_build(output)
            # 临时成品先验收，失败时保留用户上一份可用文件。
            with pending_file(output.parent, ".pptx") as pending:
                result = run_renderer(payload, pending, base)
                from verify import verify_pptx
                from chart_verification import source_charts
                result["verification"] = verify_pptx(
                    pending, result["slides"], result.get("texts"), source_charts(payload),
                    sources=args.source, numeric_dates=args.numeric_dates,
                )
                if captured is not None:
                    from repair import archive_sources
                    result["slide_source_sha256"], result["theme_sha256"] = archive_sources(
                        output, base, result["verification"]["sha256"], captured)
                pending.replace(output)
            from review import invalidate_review
            invalidate_review(output)
            record_build(output, repair_plan)
            result.pop("texts", None)
            result.update({"output": str(output), "source_sha256": payload["source_sha256"], "report": str(report_path)})
            result["next_action"] = "preview"
            result["verification"]["file"] = str(output)
            result.setdefault("slide_source_sha256", {})
            if source.is_dir():
                slide_nodes = [node for node in payload.get("children", []) if node["tag"] == "slide"]
                result["page_asset_sha256"] = {}
                for page, slide_node in enumerate(slide_nodes, 1):
                    assets = {}
                    stack = [slide_node]
                    while stack:
                        node = stack.pop()
                        if node["tag"] == "img":
                            name = Path(node["asset"]).relative_to(base).as_posix()
                            assets[name] = node["asset_sha256"]
                        stack.extend(node.get("children", []))
                    result["page_asset_sha256"][str(page)] = assets
            save_json(base / "qa" / "build.json", result)
            if source.is_dir() and (source / "task_pack.json").exists():
                pack = json.loads((source / "task_pack.json").read_text(encoding="utf-8"))
                # 历史任务完成 XML 构建后，后续恢复也必须指向同一生成流程。
                pack["ppt_mode"] = "dsl"
                choices = pack.setdefault("choices", {})
                choices["output"] = "xml_pptx"
                choices.pop("static_postprocess", None)
                state = pack.setdefault("state", {})
                state.setdefault("artifacts", {}).update({"pptx": str(output), "xml_pages": str(source / "slides"), "xml_qa": str(report_path)})
                from repair import unresolved_status
                state.update({"current_stage": "xml_pptx",
                              "status": "needs_fix" if unresolved_status(output) else "rendered", "last_error": None})
                save_json(source / "task_pack.json", pack)
        if report['applied_equivalences']:
            result['applied_equivalences'] = report['applied_equivalences']
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except (DeckError, ValueError, OSError, subprocess.SubprocessError) as exc:
        error = {"ok": False, "error": str(exc)}
        if isinstance(getattr(exc, "details", None), dict):
            error.update(exc.details)
        if args.command == "build":
            prior = (args.output or (source if source.is_dir() else source.parent) / "presentation.pptx").resolve()
            if prior.is_file():
                from review import current_review_status, file_hash
                from repair import unresolved_issues, source_changes
                with suppress(OSError, ValueError, TypeError, KeyError):
                    error["last_export"] = {"file": str(prior), "sha256": file_hash(prior),
                                            "visual_review": current_review_status(prior),
                                            "unbuilt_pages": sorted(source_changes(prior)),
                                            "issues": unresolved_issues(prior)}
        print(json.dumps(error, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
