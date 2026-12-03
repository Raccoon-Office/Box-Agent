#!/usr/bin/env python3
"""校验 SML 页面并通过本地渲染器生成可编辑演示文稿。"""

from __future__ import annotations

import argparse
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from urllib.parse import urlsplit
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parents[1]
VENDOR = ROOT / "vendor" / "doubao"
sys.path.insert(0, str(VENDOR / "scripts"))
import xml_lint
import outline_binding
from render_scratch import pending_file
from temporary_stage import temporary_stage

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


def load_source(path: Path, captured=None, selected_page=None, *,
                recipe_inputs=None) -> tuple[ET.Element, dict[int, Path], list[Path]]:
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
        if path.parent.name == "slides":
            expansion = read_recipe_inputs(path, captured=captured)
            if recipe_inputs is not None:
                recipe_inputs.update(expansion)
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
    expansion = read_recipe_inputs(path, selected_page, captured=captured)
    if recipe_inputs is not None:
        recipe_inputs.update(expansion)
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
            undisclosed_model = (record.get("model") is None
                                 and record.get("model_disclosed") is False
                                 and isinstance(record.get("generation_tool"), str)
                                 and bool(record["generation_tool"].strip()))
            if not (record.get("model") or undisclosed_model) or not prompt or not prompt_path.is_file() or not prompt_path.is_relative_to(assets):
                raise DeckError(f"{image['path']}：生图素材 {name} 缺少真实模型/工具记录或 assets/ 内的提示词文件")


def check_source(path: Path, report_path: Path, captured=None, selected_page=None) -> tuple[dict, dict]:
    path = path.resolve()
    snapshot = {} if captured is None else captured
    recipe_inputs = {}
    root, origins, files = load_source(path, snapshot, selected_page, recipe_inputs=recipe_inputs)
    deck = binding_directory(path)
    binding = outline_binding.validate_bound_pages(
        deck, snapshot, complete=path.is_dir() and selected_page is None,
    ) if deck is not None else None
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
    if binding is not None:
        payload["outline_binding"] = binding
    if recipe_inputs:
        payload["recipe_inputs_sha256"] = recipe_digests(deck, recipe_inputs)
    payload["source_sha256"] = hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    return payload, report


def binding_directory(source: Path) -> Path | None:
    if source.is_dir():
        return source
    if source.parent.name == "slides":
        return source.parent.parent
    return None


def read_recipe_inputs(source: Path, selected_page: Path | None = None, *,
                       captured: dict[Path, bytes] | None = None) -> dict[Path, bytes]:
    from recipes import validate_expansion

    if source.is_dir():
        return validate_expansion(source, selected_page, captured=captured)
    return validate_expansion(source.parent.parent, source, captured=captured)


def recipe_digests(deck: Path, inputs: dict[Path, bytes]) -> dict[str, str]:
    return {path.relative_to(deck).as_posix(): hashlib.sha256(data).hexdigest() for path, data in inputs.items()}


def verify_publication_inputs(source: Path, deck: Path, payload: dict, captured: dict) -> None:
    binding = outline_binding.validate_bound_pages(deck, captured, complete=source.is_dir())
    if binding != payload.get("outline_binding"):
        raise DeckError("构建期间大纲绑定已更改，请重新生成当前版本")
    current = recipe_digests(deck, read_recipe_inputs(source, captured=captured))
    if current != payload.get("recipe_inputs_sha256", {}):
        raise DeckError("构建期间配方内容已更改，请重新构建")
    if binding is not None or payload.get("recipe_inputs_sha256"):
        if any(path.read_bytes() != data for path, data in captured.items()):
            raise DeckError("构建期间页面或主题已更改，请重新构建")
        if source.is_dir():
            current_paths = set((deck / "slides").glob("slide_*.xml"))
            theme = deck / "theme.xml"
            if theme.exists():
                current_paths.add(theme)
            if current_paths != set(captured):
                raise DeckError("构建期间页面或主题文件列表已更改，请重新构建")


def current_source_status(pptx: Path, digest: str, unbuilt_pages: dict) -> dict:
    """Identify source drift without replacing the artifact's historical review."""
    from recipes import STATE as RECIPE_STATE, semantic_authoring_owner

    deck = pptx.parent
    report_path = deck / "qa" / "build.json"
    has_binding = (deck / outline_binding.STATE).exists()
    has_recipe = (deck / RECIPE_STATE).exists()
    try:
        semantic_owner = semantic_authoring_owner(pptx)
        if semantic_owner is not None and semantic_owner != deck:
            return {"status": "unverified", "changes": ["artifact_location", "build_proof"]}
        build = json.loads(report_path.read_text(encoding="utf-8")) if report_path.exists() else {}
        verification = build.get("verification", {}) if isinstance(build, dict) else None
        if not isinstance(verification, dict):
            raise ValueError("invalid build receipt")
    except (ValueError, OSError):
        return {"status": "unverified", "changes": ["build_proof"]}
    before_binding = build.get("outline_binding")
    before_recipe = build.get("recipe_inputs_sha256", {})
    managed = semantic_owner is not None or has_binding or has_recipe or before_binding is not None or bool(before_recipe)
    if verification.get("sha256") != digest:
        return {"status": "unverified", "changes": ["build_proof"]} if managed else {"status": "legacy", "changes": []}
    if semantic_owner is not None and (not isinstance(before_binding, dict) or not before_recipe):
        return {"status": "unverified", "changes": ["build_proof"]}

    changes = ["pages_or_assets"] if unbuilt_pages else []
    if has_binding or before_binding is not None:
        try:
            binding = outline_binding.read_binding(deck)
            if binding is None or not isinstance(before_binding, dict) or binding["revision"] != before_binding.get("revision"):
                changes.append("binding_revision")
            if isinstance(before_binding, dict):
                live = outline_binding.inspect_inputs(deck)
                for key, change in (("outline_sha256", "outline"), ("contract_sha256", "task_contract")):
                    if live[key] != before_binding.get(key) or binding is not None and binding[key] != live[key]:
                        changes.append(change)
                if binding is not None:
                    built_pages = build.get("slide_source_sha256", {})
                    receipts = {f"slides/slide_{int(number):02}.xml": value
                                for number, value in binding["page_sha256"].items()}
                    if receipts != built_pages:
                        changes.append("page_receipts")
        except (ValueError, OSError):
            return {"status": "unverified", "changes": [*changes, "outline_binding"]}
    if has_recipe or before_recipe:
        try:
            actual_recipe = recipe_digests(deck, read_recipe_inputs(deck))
            if actual_recipe != before_recipe:
                changes.append("recipe")
        except (ValueError, OSError):
            changes.append("recipe")
    if changes:
        return {"status": "stale", "changes": changes}
    return {"status": "current" if before_binding is not None or before_recipe else "legacy", "changes": []}


def run_renderer(payload: dict, output: Path | None,
                 cleanup_warnings: list[dict] | None = None) -> dict:
    with temporary_stage(prefix="sn-ppt-dsl-", cleanup_warnings=cleanup_warnings) as stage:
        source = stage / "payload.json"
        source.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        command = [find_node(), str(ROOT / "scripts" / "render.mjs"), str(source)]
        command += [str(output)] if output else ["--check"]
        env = os.environ.copy()
        env["FONTCONFIG_FILE"] = str(ROOT / "assets" / "fonts" / "fonts.conf")
        result = subprocess.run(command, encoding="utf-8", capture_output=True, timeout=180, env=env)
        if result.returncode:
            raise DeckError(result.stderr.strip() or result.stdout.strip() or "本地编译失败")
        return json.loads(result.stdout)


def check_pages(deck: Path, numbers: list[int]) -> dict:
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
            paths = by_number.get(number, [])
            if len(paths) != 1:
                raise DeckError("页面文件缺失" if not paths else "有多个文件使用同一页码")
            payload, report = check_source(deck, report_path, selected_page=paths[0])
            run_renderer(payload, None, cleanup_warnings=[])
            record.update(ok=True, warnings=report["summary"]["warning_count"],
                          source_sha256=payload["source_sha256"])
            if "outline_binding" in payload:
                record["outline_binding"] = payload["outline_binding"]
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


def active_preview(pptx: Path) -> Path:
    """Use the review's current preview, or a fresh path after a rebuild."""
    from review import _manifest, file_hash, preview_path
    report = pptx.parent / "qa" / "visual_review.json"
    if report.is_file():
        try:
            data = json.loads(report.read_text(encoding="utf-8"))
            preview = preview_path(pptx, data["preview_directory"])
            if data.get("source_sha256") == file_hash(pptx) and preview.is_dir():
                _manifest(pptx, preview)
                return preview
        except (OSError, ValueError, KeyError, TypeError):
            pass
    initial = pptx.parent / "preview"
    if not initial.exists():
        return initial
    prefix = file_hash(pptx)[:12]
    for number in range(1, 100):
        suffix = "" if number == 1 else f"-{number:02}"
        candidate = pptx.parent / "qa" / "previews" / f"pptx-{prefix}{suffix}"
        if not candidate.exists():
            return candidate
    raise DeckError("预览版本目录已满，请人工清理当前任务的旧预览")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["check", "build", "verify", "preview", "review", "review-plan", "review-file", "edit-start",
                                           "repair-start", "page-source", "export-html",
                                           "outline-hash", "freeze-outline", "bind-page"])
    parser.add_argument("input", type=Path, help="任务目录、XML 或最终 PPTX 的路径")
    parser.add_argument("--input", dest="review_input", type=Path, help="review-file 的逐页观察 JSON")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--report", type=Path)
    parser.add_argument("--expected-pages", type=int)
    parser.add_argument("--batch-size", type=int, choices=[2, 3, 4], default=4)
    parser.add_argument("--pages", nargs="+", type=int)
    parser.add_argument("--status", choices=["pass", "fix"])
    parser.add_argument("--finding", default="")
    parser.add_argument("--evidence-image", action="append", default=[])
    parser.add_argument("--source-file", action="append", default=[])
    parser.add_argument("--outline-sha256")
    parser.add_argument("--contract-sha256")
    parser.add_argument("--binding-revision")
    parser.add_argument("--page-source", type=Path)
    args = parser.parse_args()
    source = args.input.expanduser().resolve()
    try:
        if args.command == "export-html":
            import static_html

            deck_dir = source if source.is_dir() else source.parent
            pptx_file = deck_dir / "presentation.pptx"
            if not pptx_file.is_file():
                raise DeckError("export-html 需要已构建并完成 preview 的 presentation.pptx")
            expected_sha = hashlib.sha256(pptx_file.read_bytes()).hexdigest()
            with outline_binding.write_lock(deck_dir):
                result = static_html.export_static_html(deck_dir, expected_sha)
            print(json.dumps(result, ensure_ascii=False))
            return 0
        if args.command == "edit-start":
            from repair import begin_edit
            from review import review_target

            if args.output or args.report:
                raise DeckError("edit-start 读取当前任务和宿主用户请求，并保留原返修历史")
            with outline_binding.write_lock(source if source.is_dir() else source.parent):
                result = begin_edit(review_target(source))
            print(json.dumps(result, ensure_ascii=False))
            return 0
        if args.command == "build":
            from recipes import semantic_authoring_owner
            owner = semantic_authoring_owner(source)
            if owner is not None and source != owner:
                raise DeckError("语义页任务须以完整任务目录构建，不能从单页或嵌套目录绕过全册计划")
        if args.command in {"outline-hash", "freeze-outline", "bind-page"}:
            if args.command == "outline-hash":
                result = outline_binding.inspect_inputs(source)
            elif args.command == "freeze-outline":
                if not args.outline_sha256 or not args.contract_sha256:
                    raise DeckError("冻结需要已确认的 --outline-sha256 和 --contract-sha256")
                result = outline_binding.freeze_outline(source, args.outline_sha256, args.contract_sha256,
                                                        args.binding_revision)
            else:
                if not args.pages or len(args.pages) != 1 or not args.page_source or not args.binding_revision:
                    raise DeckError("提交页面需要单个 --pages 页码、--page-source 和 --binding-revision")
                result = outline_binding.bind_pages(source, args.binding_revision,
                                                    {args.pages[0]: args.page_source.expanduser().read_bytes()})
            print(json.dumps({"ok": True, **result}, ensure_ascii=False))
            return 0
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
            from repair import _archive_io_path, built_sources
            result = built_sources(source, args.pages)
            if args.pages:
                excerpts = {}
                for page, path in result["pages"].items():
                    root = read_xml(_archive_io_path(Path(path)))
                    lines = ["".join(node.itertext()).strip() for node in root.findall(".//{*}data//{*}p")]
                    text = "\n".join(line for line in lines if line)
                    excerpts[page] = text[:800] + ("…" if len(text) > 800 else "")
                result["visible_text_excerpt"] = excerpts
            print(json.dumps(result, ensure_ascii=False))
            return 0
        if args.command == "repair-start":
            from repair import begin_repair
            result = begin_repair(source, args.pages)
            print(json.dumps(result, ensure_ascii=False))
            return 0
        if args.command in {"review-plan", "review-file"}:
            from review import current_preview, record_review_file, review_plan, review_target

            if args.output or args.report:
                raise DeckError("审阅命令读取当前成稿和预览，并返回 JSON")
            if args.command == "review-plan":
                pptx = review_target(source)
                result = review_plan(pptx, current_preview(pptx))
            else:
                if not args.review_input:
                    raise DeckError("review-file 须提供 --input observations.json")
                observations = json.loads(args.review_input.read_text(encoding="utf-8-sig"))
                deck = source if source.is_dir() else source.parent
                with outline_binding.write_lock(deck):
                    pptx = review_target(source)
                    result = record_review_file(pptx, current_preview(pptx), observations)
                result = {"ok": True, **result}
            print(json.dumps(result, ensure_ascii=False))
            return 0
        if args.command in {"verify", "preview", "review"}:
            from verify import verify_pptx, preview_pptx
            from review import current_preview, current_review, record_review, preview_path
            result = verify_pptx(source, args.expected_pages)
            from repair import built_sources, source_changes
            try:
                changed = source_changes(source)
            except (ValueError, OSError, AttributeError):
                # A missing or unreadable input receipt does not invalidate an older visual observation.
                changed = {}
                result["current_source"] = {"status": "unverified", "changes": ["build_proof"]}
            else:
                result["current_source"] = current_source_status(source, result["sha256"], changed)
            if changed:
                result['unbuilt_pages'] = sorted(changed)
                result['editing_note'] = '以下审阅绑定当前 PPTX；未导出修改单列，不能用此结论确认修改后的画面。'
                result['published_sources'] = built_sources(source, sorted(changed))['pages']
            if args.command == "preview":
                preview = preview_path(source, args.output) if args.output else active_preview(source)
                result["preview"] = preview_pptx(source, preview, args.batch_size)
            elif args.command == "review":
                preview = preview_path(source, args.output) if args.output else current_preview(source)
                with outline_binding.write_lock(source.parent):
                    result.update(record_review(source, preview, args.pages, args.status,
                                                args.finding, args.evidence_image, args.source_file))
            effective_review = current_review(source)
            result["visual_review"] = effective_review["visual_review"]
            from repair import unresolved_issues
            result["repair_issues"] = unresolved_issues(source)
            if args.command != "review":
                result.update({"reviewed_final_pages": [], "fix_pages": [],
                               "pending_pages": list(range(1, result["slides"] + 1)), **effective_review})
            if args.command == "preview":
                save_json(args.report or source.parent / "qa" / "preview.json", result)
            if args.report:
                save_json(args.report, result)
            print(json.dumps(result, ensure_ascii=False))
            return 0
        base = source if source.is_dir() else source.parent
        report_path = (args.report or base / "qa" / "xml-lint.json").resolve()
        captured = {}
        payload, report = check_source(source, report_path, captured)
        input_proof = {key: payload[key] for key in ("outline_binding", "recipe_inputs_sha256") if key in payload}
        if args.command == "check":
            result = run_renderer(payload, None)
            result.pop("texts", None)
            result.update({"report": str(report_path), "summary": report["summary"], "source_sha256": payload["source_sha256"]})
            result.update(input_proof)
        else:
            output = (args.output or base / "presentation.pptx").resolve()
            if output.suffix.lower() != ".pptx":
                raise DeckError("输出文件扩展名必须是 .pptx，防止覆盖 XML 源文件")
            if source.is_dir() and input_proof and output.parent != source:
                raise DeckError("已绑定大纲或使用配方的任务须将 PPTX 直接导出到任务目录，以便核对当前源稿")
            output.parent.mkdir(parents=True, exist_ok=True)
            from repair import validate_build, record_build
            cleanup_warnings = []
            # 临时成品先验收，失败时保留用户上一份可用文件。
            with temporary_stage(prefix=".dsl-build-", parent=output.parent,
                                 cleanup_warnings=cleanup_warnings) as temp, ExitStack() as publication:
                pending = temp / output.name
                result = run_renderer(payload, pending, cleanup_warnings=cleanup_warnings)
                from verify import verify_pptx
                from chart_verification import source_charts
                result["verification"] = verify_pptx(pending, result["slides"], result.get("texts"), source_charts(payload))
                deck = binding_directory(source)
                if deck is not None:
                    publication.enter_context(outline_binding.write_lock(deck))
                repair_plan = validate_build(output)
                if source.is_dir():
                    from repair import archive_sources
                    result["slide_source_sha256"], result["theme_sha256"] = archive_sources(
                        output, base, result["verification"]["sha256"], captured)
                if deck is not None:
                    verify_publication_inputs(source, deck, payload, captured)
                pending.replace(output)
                from review import invalidate_review
                invalidate_review(output)
                record_build(output, repair_plan)
                result.pop("texts", None)
                result.update({"output": str(output), "source_sha256": payload["source_sha256"], "report": str(report_path)})
                result["verification"]["file"] = str(output)
                result.setdefault("slide_source_sha256", {})
                result.update(input_proof)
                if source.is_dir():
                    slide_nodes = [node for node in payload.get("children", []) if node["tag"] == "slide"]
                    result["page_asset_sha256"] = {}
                    for page, slide_node in enumerate(slide_nodes, 1):
                        assets = {}
                        stack = [slide_node]
                        while stack:
                            node = stack.pop()
                            if node["tag"] == "img":
                                asset_path = Path(node["asset"])
                                name = asset_path.relative_to(base).as_posix()
                                assets[name] = hashlib.sha256(asset_path.read_bytes()).hexdigest()
                            stack.extend(node.get("children", []))
                        result["page_asset_sha256"][str(page)] = assets
                save_json(base / "qa" / "build.json", result)
                if source.is_dir() and (source / "task_pack.json").exists():
                    pack = json.loads((source / "task_pack.json").read_text(encoding="utf-8"))
                    was_dsl = pack.get("ppt_mode") == "dsl"
                    # 历史任务完成 XML 构建后，后续恢复也必须指向同一生成流程；当前 DSL 静态/双格式任务保留输出契约。
                    pack["ppt_mode"] = "dsl"
                    choices = pack.setdefault("choices", {})
                    if choices.get("output") == "html_and_pptx" or (
                        was_dsl and choices.get("output") == "static_html"
                    ):
                        if choices.get("static_postprocess") != ["pptx"]:
                            choices.pop("static_postprocess", None)
                    else:
                        choices["output"] = "xml_pptx"
                        choices.pop("static_postprocess", None)
                    state = pack.setdefault("state", {})
                    state.setdefault("artifacts", {}).update({"pptx": str(output), "xml_pages": str(source / "slides"), "xml_qa": str(report_path)})
                    from repair import unresolved_status
                    state.update({"current_stage": "xml_pptx",
                                  "status": "needs_fix" if unresolved_status(output) else "rendered", "last_error": None})
                    save_json(source / "task_pack.json", pack)
            if cleanup_warnings:
                result.setdefault("cleanup_warnings", []).extend(cleanup_warnings)
        if report['applied_equivalences']:
            result['applied_equivalences'] = report['applied_equivalences']
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except (DeckError, ValueError, OSError, subprocess.SubprocessError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
