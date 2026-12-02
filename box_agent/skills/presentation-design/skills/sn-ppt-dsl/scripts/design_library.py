"""Index approved local design sources and retrieve small reference bundles."""

from __future__ import annotations

import argparse
from collections import Counter
from hashlib import sha256
from html import escape
import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import sys
from tempfile import NamedTemporaryFile
import unicodedata
from urllib.parse import quote, urlsplit, urlunsplit

import native_template_adapter
from repair import _archive_io_path


SCHEMA_VERSION = 1
KINDS = ("family", "layout", "theme", "reference")
STATUSES = ("reference_only", "native_template", "native_recipe")
PREVIEW_WEIGHTS = {"none": 0, "family_preview": 2, "exact_preview": 5}
PATH_FIELDS = ("preview_path", "source_path", "slot_schema_path")
LIST_FIELDS = ("roles", "scenarios", "image_use", "density", "tags")
CREATIVE_FIELDS = {"adaptation": "本任务如何演绎", "fit": "适用场景", "example_direction": "示例方向"}
ID_RE = re.compile(r"[a-z0-9][a-z0-9._-]{0,127}\Z")
IMAGE_SUFFIXES = (".png", ".jpg", ".jpeg", ".webp", ".gif")
ENV_INDEX = "BOX_AGENT_PPT_DESIGN_LIBRARY"
PROFILE_ENV = "BOX_AGENT_HOME"
PROFILE_POINTER = "ppt-design-library.json"
PROFILE_SCHEMA_VERSION = 1

# Role aliases also help recognize the requested visual job inside a free-text brief.
ROLE_ALIASES = {
    "cover": ("cover", "title", "封面", "扉页", "开场"),
    "agenda": ("agenda", "catalog", "目录", "议程"),
    "divider": ("divider", "section", "transition", "分隔", "章节", "过渡"),
    "data": ("data", "chart", "table", "evidence", "数据", "图表", "表格", "证据", "指标"),
    "comparison": ("comparison", "compare", "对比", "对照", "比较", "差异", "变动"),
    "process": ("process", "diagram", "flow", "rules", "流程", "步骤", "关系", "条件", "审批"),
    "image": ("image", "photo", "photo-led", "图片", "图文", "大图", "摄影", "主图"),
    "summary": ("summary", "closing", "ending", "结论", "总结", "收束", "结尾"),
    "body": ("body", "content", "正文", "内容"),
    "blank": ("blank", "空白"),
}
SCENARIO_ALIASES = {
    "engineering": ("engineering", "manufacturing", "technical", "drafting", "blueprint", "制造", "工程", "工位", "蓝图", "制图", "架构", "技术"),
    "business": ("business", "corporate", "operations", "review", "商务", "经营", "汇报", "复盘", "运营", "采购", "决策"),
    "research": ("research", "academic", "science", "scholarly", "学术", "研究", "科研", "论文", "实验"),
    "editorial": ("editorial", "magazine", "journal", "编辑", "杂志", "刊物", "人文"),
    "education": ("education", "teaching", "course", "培训", "教学", "教案", "课堂", "课程"),
    "launch": ("launch", "showcase", "pitch", "发布", "路演", "产品发布"),
    "nature": ("nature", "garden", "wildlife", "自然", "花园", "园艺", "野生"),
    "culture": ("culture", "art", "exhibition", "文化", "艺术", "展览", "文旅"),
    "festival": ("festival", "new year", "节日", "新年", "春节", "年会"),
}
IMAGE_ALIASES = {
    "hero": ("hero", "image-led", "主视觉", "大图", "主图", "全幅", "摄影"),
    "support": ("support", "supporting", "图文", "插图", "配图"),
    "diagram": ("diagram", "schematic", "示意", "结构图", "流程图"),
    "no_external_image": ("no_external_image", "no_image", "no image", "无图", "无需图片", "无照片", "无配图"),
    "fixed_art": ("fixed_art", "illustration", "固定装饰", "插画", "装饰", "背景"),
}
DENSITY_ALIASES = {
    "low": ("low", "sparse", "airy", "疏朗", "低密度", "留白"),
    "medium": ("medium", "balanced", "中密度", "适中"),
    "high": ("high", "dense", "高密度", "密集", "详细"),
}
FEATURES = {
    "roles": (ROLE_ALIASES, 5, "页面角色"),
    "scenarios": (SCENARIO_ALIASES, 8, "场景"),
    "image_use": (IMAGE_ALIASES, 3, "图片用途"),
    "density": (DENSITY_ALIASES, 2, "内容密度"),
}
ROLE_LABELS = {
    "cover": "封面", "agenda": "目录", "divider": "过渡", "data": "数据",
    "comparison": "对照", "process": "关系", "image": "图文", "summary": "总结",
    "body": "内容", "blank": "空白",
}


def read_object(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"无法读取 JSON {path.name}: {exc}") from exc
    if not isinstance(value, dict):
        raise ValueError(f"{path.name} 应为 JSON 对象")
    return value


def write_atomic(path: Path, data: bytes) -> None:
    path = _archive_io_path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    pending = None
    try:
        with NamedTemporaryFile(dir=path.parent, prefix=".ref-", delete=False) as handle:
            pending = Path(handle.name)
            handle.write(data)
        os.replace(pending, path)
    finally:
        if pending is not None:
            pending.unlink(missing_ok=True)


def write_json(path: Path, value: dict) -> None:
    write_atomic(path, (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))


def normalize_id(value: str) -> str:
    if not isinstance(value, str) or not ID_RE.fullmatch(value):
        raise ValueError(f"无效的库 ID: {value!r}")
    return value


def required_text(record: dict, field: str) -> str:
    value = record.get(field)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"缺少 {field}: {record.get('id', '登记项')}")
    return value.strip()


def within(root: Path, value: str, *, file: bool = False, missing_ok: bool = False) -> Path:
    """Resolve a repository-relative record path without following links outside its approved root."""
    if not isinstance(value, str) or not value:
        raise ValueError("缺少源内相对路径")
    path = PurePosixPath(value.replace("\\", "/"))
    if path.is_absolute() or PureWindowsPath(value).drive or any(
        part == ".." or ":" in part for part in path.parts
    ):
        raise ValueError(f"路径必须位于已登记的源根目录内: {value!r}")
    candidate = (root / path).resolve()
    if (not candidate.is_relative_to(root) or (not missing_ok and not candidate.exists())
        or (file and candidate.exists() and not candidate.is_file())):
        raise ValueError(f"路径缺失或越过源根目录: {value!r}")
    return candidate


def relative_to(path: Path, directory: Path) -> str:
    try:
        return Path(os.path.relpath(path, directory)).as_posix()
    except ValueError:
        return path.as_posix()


def local_url(path: Path, directory: Path) -> str:
    relpath = relative_to(path, directory)
    return path.as_uri() if Path(relpath).is_absolute() else quote(relpath, safe="/")


def sanitize_source_url(value: str | None) -> str | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        url = urlsplit(value)
        if url.scheme not in ("https", "http") or not url.hostname:
            return None
        server = f"[{url.hostname}]" if ":" in url.hostname else url.hostname
        if url.port:
            server += f":{url.port}"
        return urlunsplit((url.scheme, server, url.path, "", ""))
    except ValueError:
        return None


def registrations(config: Path) -> dict[str, dict]:
    value = read_object(config)
    if value.get("schema_version", SCHEMA_VERSION) != SCHEMA_VERSION:
        raise ValueError("不支持的来源登记版本")
    rows = value.get("sources")
    if not isinstance(rows, list) or not rows:
        raise ValueError("sources 必须列出至少一个批准来源")
    result = {}
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("sources 中的每一项都必须是对象")
        source_id = normalize_id(required_text(row, "id"))
        if source_id in result:
            raise ValueError(f"重复的来源 ID: {source_id}")
        root = (config.parent / required_text(row, "root")).resolve()
        if not root.is_dir():
            raise ValueError(f"登记的源根目录不存在: {source_id}")
        result[source_id] = {
            **row,
            "id": source_id,
            "root": root,
            "name": required_text(row, "name"),
            "version": required_text(row, "version"),
            "license": required_text(row, "license"),
            "source_url": sanitize_source_url(row.get("source_url")),
        }
    return result


def file_path(source: dict, key: str, record: dict) -> Path | None:
    value = record.get(key)
    return within(source["root"], value, file=key != "source_path") if value else None


def image_valid(path: Path) -> bool:
    with path.open("rb") as handle:
        header = handle.read(12)
    signatures = {
        ".png": header.startswith(b"\x89PNG\r\n\x1a\n"),
        ".jpg": header.startswith(b"\xff\xd8\xff"),
        ".jpeg": header.startswith(b"\xff\xd8\xff"),
        ".webp": header[:4] == b"RIFF" and header[8:12] == b"WEBP",
        ".gif": header[:6] in (b"GIF87a", b"GIF89a"),
    }
    return signatures.get(path.suffix.casefold(), False)


def text_list(value: object, name: str) -> list[str]:
    if not isinstance(value, list) or any(not isinstance(v, str) or not v.strip() for v in value):
        raise ValueError(f"{name} 必须是非空字符串的数组")
    return list(dict.fromkeys(v.strip() for v in value))


def creative_guidance(record: dict) -> dict:
    hints = record.get("hints")
    if not isinstance(hints, dict) or "creative_guidance" not in hints:
        return {}
    guidance = hints["creative_guidance"]
    if not isinstance(guidance, dict) or set(guidance) - {"principles", *CREATIVE_FIELDS}:
        raise ValueError("creative_guidance 必须是使用已定义字段的对象")
    principles = guidance.get("principles", [])
    if not isinstance(principles, list) or len(principles) > 8:
        raise ValueError("creative_guidance.principles 须为最多八条的文本数组")
    for field, values, limit in [
        ("principles", principles, 240),
        *((field, [guidance[field]], 600) for field in CREATIVE_FIELDS if field in guidance),
    ]:
        for value in values:
            if (not isinstance(value, str) or not value.strip() or len(value) > limit
                or any(ord(char) < 32 and char not in "\r\n\t" for char in value)):
                raise ValueError(f"creative_guidance.{field} 须为不超过 {limit} 字的有效纯文本")
    return guidance


def validate_entry(source: dict, row: dict, *, verify_image: bool = True) -> dict:
    if not isinstance(row, dict):
        raise ValueError("entries 中的每一项都必须是对象")
    entry_id = normalize_id(required_text(row, "id"))
    kind, status = row.get("kind"), row.get("status")
    quality = row.get("preview_quality", "none")
    if kind not in KINDS or status not in STATUSES or quality not in PREVIEW_WEIGHTS:
        raise ValueError(f"kind、status 或 preview_quality 无效: {entry_id}")
    if bool(row.get("preview_path")) != (quality != "none"):
        raise ValueError(f"预览等级与预览文件不一致: {entry_id}")
    if not row.get("source_path") and kind == "family" and status == "native_template":
        row = {**row, "source_path": entry_id}
    required_text(row, "source_path")
    for key in PATH_FIELDS:
        path = file_path(source, key, row)
        if key == "preview_path" and path and (
            path.suffix.casefold() not in IMAGE_SUFFIXES or (verify_image and not image_valid(path))
        ):
            raise ValueError(f"预览必须指向实际的本地栅格图片: {entry_id}")
    result = {
        "id": entry_id, "source_id": source["id"], "kind": kind, "status": status,
        "title": required_text(row, "title"), "description": row.get("description", ""),
        "preview_quality": quality, "source_version": source["version"], "license": source["license"],
    }
    result.update({key: text_list(row.get(key, []), key) for key in LIST_FIELDS})
    result["roles"] = list(dict.fromkeys(canonical_role(name) for name in result["roles"]))
    for key in (*PATH_FIELDS, "capability", "slots", "variants", "hints", "series", "page_count"):
        if key in row:
            result[key] = row[key]
    if row.get("family_id") and row["family_id"] != entry_id:
        result["family_id"] = normalize_id(row["family_id"])
    if not isinstance(result["description"], str):
        raise ValueError(f"description 必须是文本: {entry_id}")
    creative_guidance(result)
    if status == "native_template" and kind == "layout" and (
        not row.get("slot_schema_path") or not row.get("source_path")
    ):
        raise ValueError(f"原生布局必须登记源文件和槽位: {entry_id}")
    return result


def source_child(root: Path, path: Path, *, file: bool = False) -> str:
    rel = path.relative_to(root).as_posix()
    within(root, rel, file=file)
    return rel


def legacy_roles(meta: dict) -> list[str]:
    page_type = str(meta.get("page_type", "")).casefold()
    roles = [next((k for k, aliases in ROLE_ALIASES.items() if page_type in aliases), "body")]
    layout = meta.get("layout", {})
    if not isinstance(layout, dict):
        layout = {}
    clue = " ".join(str(v) for v in (layout.get("category", ""), layout.get("custom_description", ""))).casefold()
    if meta.get("chart_num") or meta.get("table_num") or "图表" in clue:
        roles.append("data")
    if any(word in clue for word in ("对照", "对比", "比较", "contrast", "comparison")):
        roles.append("comparison")
    if any(word in clue for word in ("流程", "步骤", "路径", "关系", "process")):
        roles.append("process")
    if meta.get("image_num") and "不需要额外" not in clue:
        roles.append("image")
    return list(dict.fromkeys(roles))


def legacy_image_use(meta: dict) -> list[str]:
    layout = meta.get("layout", {})
    clue = str(layout.get("custom_description", "")) if isinstance(layout, dict) else ""
    fixed = ("固定" in clue and any(word in clue for word in ("图", "插画"))) or meta.get("has_background_image") is True
    if meta.get("image_num") and "不需要额外" not in clue:
        image_use = ["hero" if any(word in clue for word in ("大图", "大幅", "主体", "占满")) else "support"]
    else:
        image_use = ["no_external_image"] if meta else []
    return [*image_use, "fixed_art"] if fixed else image_use


def legacy_display_names(root: Path) -> dict[str, str]:
    names = {}
    script_dir = root / "templates" / "script"
    if not script_dir.is_dir():
        return names
    for script in sorted(script_dir.glob("gen-*.sh")):
        within(root, script.relative_to(root).as_posix(), file=True)
        # The generator is only read for its literal family name.
        for line in script.read_text(encoding="utf-8-sig").splitlines():
            match = re.fullmatch(r"""ruby\s+['"]?gen\.rb['"]?\s+['"]?([a-z0-9-]+)['"]?\s+['"]([^'"]+)['"]\s*""", line.strip())
            if match:
                names[match[1]] = match[2]
    return names


def preview_record(path: Path | None, root: Path, level: str) -> dict:
    return {"preview_path": source_child(root, path, file=True), "preview_quality": level} if path else {
        "preview_quality": "none",
    }


def legacy_user_layouts(root: Path, family: Path, family_entry: dict) -> list[dict]:
    manifest = family / "user" / "index.json"
    if not manifest.is_file():
        return []
    relatives = (manifest.relative_to(root).as_posix(), family.relative_to(root).as_posix() + "/user")
    user_root = within(root, relatives[1])
    entries = json.loads(within(root, relatives[0], file=True).read_text(encoding="utf-8-sig"))
    result = []
    for item in entries:
        source = within(user_root, item["html_content"], file=True)
        preview = within(user_root, item["image"], file=True, missing_ok=True) if item.get("image") else None
        if preview is not None and not preview.is_file():
            preview = None
        title = item.get("name", source.stem)
        result.append({
            "id": f'{family_entry["id"]}.user.{source.stem}', "family_id": family_entry["id"],
            "kind": "layout", "status": "reference_only",
            "title": f'{family_entry["title"]} · {title}',
            "description": "旧库 user 插页集登记项。",
            "roles": ["cover"] if "标题" in title else [],
            "scenarios": family_entry["scenarios"], "tags": ["插页", *family_entry["tags"]],
            "source_path": source_child(root, source, file=True), "series": "user",
            **preview_record(preview, root, "exact_preview"),
        })
    return result


def legacy_themes(root: Path, family: Path, entry: dict, preview: Path | None) -> list[dict]:
    output = []
    theme_folder = family / "themes"
    manifest = theme_folder / "themes.json"
    if manifest.is_file():
        path = within(root, manifest.relative_to(root).as_posix(), file=True)
        for variant in json.loads(path.read_text(encoding="utf-8-sig")):
            code = normalize_id(variant["code"])
            sources = [within(theme_folder.resolve(), name, file=True) for name in variant.get("css", [])]
            if sources:
                output.append((code, variant.get("name", code), sources[0]))
    theme_file = family / "theme.json"
    if theme_file.is_file():
        output.append(("palette", "生成主题", theme_file))
    return [{
        "id": f'{entry["id"]}.theme.{code}', "family_id": entry["id"], "kind": "theme",
        "status": "reference_only", "title": f'{entry["title"]} · {name}',
        "description": "旧主题注册。预览沿用同风格代表页，具体变体以源主题为准。",
        "source_path": source_child(root, path, file=True), "scenarios": entry["scenarios"],
        "tags": [name, *entry["tags"]], **preview_record(preview, root, "family_preview"),
    } for code, name, path in output]


def build_legacy_entries(source: dict, manifest: dict) -> list[dict]:
    root = source["root"]
    scope = within(root, source.get("scope", "templates/templates"))
    if not scope.is_dir():
        raise ValueError("旧模板目录不是目录")
    display_names = legacy_display_names(root)
    family_meta = manifest.get("families", {})
    rows = []
    for pack in sorted(scope.iterdir()):
        if not pack.is_dir() or not (pack / "htmls").is_dir():
            continue
        htmls = within(root, (pack / "htmls").relative_to(root).as_posix())
        slides = sorted(htmls.glob("*.html"), key=lambda p: (not p.stem.isdecimal(), len(p.stem), p.stem))
        if not slides:
            continue
        key = normalize_id(pack.name)
        family_id = f'{source["id"]}.{key}'
        hint = family_meta.get(key, {})
        title = hint.get("title") or display_names.get(key, key)
        tags = [key, *hint.get("tags", [])]
        scenarios = hint.get("scenarios", [])
        meta_path = pack / "tag_gen_results.json"
        metadata = read_object(within(root, meta_path.relative_to(root).as_posix(), file=True)) if meta_path.is_file() else {}
        png_folder = pack / "htmls_png"
        previews = {}
        if png_folder.is_dir():
            within(root, png_folder.relative_to(root).as_posix())
            for media in sorted(png_folder.iterdir()):
                if media.is_file() and media.stem.isdecimal() and media.suffix.casefold() in IMAGE_SUFFIXES:
                    previews.setdefault(media.stem, media)
        # Pick an actual numbered gallery page, never a fallback asset or a user insertion.
        family_preview = next(
            (previews[p.stem] for p in slides if p.stem in previews
             and "cover" in legacy_roles(metadata.get(p.stem, {}))),
            next((previews[p.stem] for p in slides if p.stem in previews), None),
        )
        layout_rows = []
        for page in slides:
            meta = metadata.get(page.stem, {})
            layout = meta.get("layout", {})
            description = (layout.get("custom_description", "") if isinstance(layout, dict) else "") or meta.get("usage", "")
            roles = legacy_roles(meta) if meta else []
            preview = previews.get(page.stem)
            page_scenarios = sorted(concepts(f'{description} {meta.get("usage", "")}', SCENARIO_ALIASES))
            layout_rows.append({
                "id": f"{family_id}.page.{page.stem}", "family_id": family_id,
                "kind": "layout", "status": "reference_only",
                "title": f'{title} · {ROLE_LABELS.get(roles[0], "页面") if roles else "页面"} {page.stem}',
                "description": description, "roles": roles, "scenarios": list(dict.fromkeys([*scenarios,*page_scenarios])),
                "image_use": legacy_image_use(meta),
                "density": [meta["element_density"]] if meta.get("element_density") else [],
                "tags": [*tags, *[meta[k] for k in ("style", "dominant_color") if meta.get(k)]],
                "hints": {"source": "legacy_advisory", **{
                    k: meta[k] for k in ("available_text_subpoint_range",
                        "available_text_subpoint_character_number", "image_num", "chart_num", "table_num")
                    if k in meta
                }} if meta else {},
                "source_path": source_child(root, page, file=True), "series": "htmls",
                **preview_record(preview or family_preview, root, "exact_preview" if preview else "family_preview"),
            })
        common_scenarios = Counter(s for row in layout_rows for s in row["scenarios"])
        family = {
            "id": family_id, "kind": "family", "status": "reference_only", "title": title,
            "description": hint.get("description", "用户积累的旧模板风格与页面样式。"),
            "roles": sorted({r for entry in layout_rows for r in entry["roles"]}),
            "scenarios": scenarios or [s for s, count in common_scenarios.most_common(3) if count > 1],
            "tags": tags, "image_use": hint.get("image_use", []),
            "density": hint.get("density", []), "source_path": source_child(root, pack),
            "page_count": len(layout_rows), **preview_record(family_preview, root, "family_preview"),
        }
        rows.extend([family, *layout_rows, *legacy_user_layouts(root, pack, family),
                     *legacy_themes(root, pack, family, family_preview)])
    return rows


def validate_native_bindings(entries: list[dict], sources: dict[str, dict],
                             selected_ids: set[str] | None = None) -> None:
    native_rows = [row for row in entries if row["status"] == "native_template"]
    if selected_ids is not None:
        groups = {row["id"] for row in native_rows if row["id"] in selected_ids and row["kind"] == "family"}
        native_rows = [
            row for row in native_rows if row["id"] in selected_ids or row.get("family_id") in groups
        ]
    if not native_rows:
        return
    known_ids = {item["template_id"] for item in native_template_adapter.catalog()}
    captured = {}
    executable_families = set()
    families = []
    for row in native_rows:
        entry_id = row["id"]
        capability = row.get("capability")
        if row["kind"] == "family":
            if capability:
                raise ValueError(f"原生风格族只供分组，不能登记执行能力：{entry_id}")
            families.append(entry_id)
            continue
        if row["kind"] != "layout":
            raise ValueError(f"原生模板必须登记为风格族或布局：{entry_id}")
        template_id = capability.get("template_id") if isinstance(capability, dict) else None
        if not isinstance(template_id, str) or template_id not in known_ids:
            raise ValueError(f"原生布局 {entry_id} 的执行 ID 未登记在原生目录：{template_id!r}")
        actual = native_template_adapter.load(template_id, captured)
        source = sources[row["source_id"]]
        for key, expected, label in (
            ("source_path", actual.raw, "XML"),
            ("slot_schema_path", actual.schema_raw, "槽位"),
        ):
            path = file_path(source, key, row)
            if path is None or not path.is_file():
                raise ValueError(f"原生布局 {entry_id} 必须登记 {label} 文件")
            if sha256(_archive_io_path(path).read_bytes()).digest() != sha256(expected).digest():
                raise ValueError(f"原生布局 {entry_id} 的登记{label}与执行器 {template_id} 不一致")
        executable_families.add(row.get("family_id"))
    for entry_id in families:
        if entry_id not in executable_families:
            raise ValueError(f"原生风格族没有已验证的可执行布局：{entry_id}")


def count_records(entries: list[dict]) -> dict:
    return {
        "entries": len(entries),
        "by_kind": dict(Counter(row["kind"] for row in entries)),
        "by_status": dict(Counter(row["status"] for row in entries)),
        "by_preview": dict(Counter(row["preview_quality"] for row in entries)),
        "by_source": dict(Counter(row["source_id"] for row in entries)),
        "callable_native_templates": sum(
            row["status"] == "native_template" and row["kind"] == "layout" for row in entries
        ),
    }


def build_library(config: Path, output: Path, gallery: Path | None = None) -> dict:
    config, output = config.resolve(), output.resolve()
    source_map = registrations(config)
    entries, source_records = [], []
    for source_id, source in source_map.items():
        adapter = source.get("adapter", "manifest")
        manifest_path = source.get("manifest")
        manifest = read_object((config.parent / manifest_path).resolve()) if manifest_path else {}
        if adapter == "aipptx":
            rows = build_legacy_entries(source, manifest)
        elif adapter == "manifest" and isinstance(manifest.get("entries"), list):
            rows = manifest["entries"]
        else:
            raise ValueError(f"来源必须登记有效 adapter 和 manifest: {source_id}")
        # Legacy family fallbacks share a small handful of previews. Avoid rereading those files.
        checked_images = set()
        for row in rows:
            preview = row.get("preview_path") if isinstance(row, dict) else None
            entries.append(validate_entry(source, row, verify_image=preview not in checked_images))
            if preview:
                checked_images.add(preview)
        source_records.append({
            "id": source_id, "name": source["name"], "version": source["version"],
            "license": source["license"], "source_url": source["source_url"],
            "root": relative_to(source["root"], output.parent),
        })
    id_counts = Counter(entry["id"] for entry in entries)
    duplicates = [key for key, count in id_counts.items() if count > 1]
    if duplicates:
        raise ValueError(f"重复的条目 ID: {', '.join(duplicates[:8])}")
    families = {entry["id"] for entry in entries if entry["kind"] == "family"}
    orphans = {entry["family_id"] for entry in entries if entry.get("family_id") and entry["family_id"] not in families}
    if orphans:
        raise ValueError(f"family_id 指向未登记的风格: {', '.join(sorted(orphans))}")
    validate_native_bindings(entries, source_map)
    index = {
        "schema_version": SCHEMA_VERSION,
        "registration_path": relative_to(config, output.parent),
        "registration_sha256": sha256(config.read_bytes()).hexdigest(),
        "sources": source_records, "entries": sorted(entries, key=lambda entry: entry["id"]),
        "counts": count_records(entries),
    }
    write_json(output, index)
    if gallery is not None:
        write_gallery(gallery.resolve(), index, source_map)
    return {"ok": True, "index": str(output), "gallery": str(gallery.resolve()) if gallery else None, **index["counts"]}


def load_library(path: Path, *, check_native: bool = True) -> tuple[dict, dict[str, dict]]:
    path = path.resolve()
    index = read_object(path)
    if index.get("schema_version") != SCHEMA_VERSION or not isinstance(index.get("entries"), list):
        raise ValueError("不支持的设计库索引")
    registered = (path.parent / required_text(index, "registration_path")).resolve()
    if sha256(registered.read_bytes()).hexdigest() != index.get("registration_sha256"):
        raise ValueError("来源登记已变化，请重新构建设计库")
    sources = registrations(registered)
    if check_native:
        validate_native_bindings(index["entries"], sources)
    return index, sources


def normal(value: str) -> str:
    return unicodedata.normalize("NFKC", value).casefold()


def contains(statement: str, phrase: str) -> bool:
    if re.fullmatch(r"[a-z0-9 -]+", phrase):
        return bool(re.search(r"\b" + re.escape(phrase) + r"\b", statement))
    return phrase in statement


def concepts(statement: str, aliases: dict[str, tuple[str, ...]]) -> set[str]:
    statement = normal(statement)
    return {name for name, names in aliases.items() if any(contains(statement, keyword) for keyword in names)}


def canonical_role(value: str) -> str:
    value = normal(value.strip())
    return next((field for field, aliases in ROLE_ALIASES.items() if value in aliases), value)


def intent_from_brief(brief: str) -> tuple[dict, set[str]]:
    normalized = normal(brief)
    requested = {field: concepts(normalized, aliases) for field, (aliases, _, _) in FEATURES.items()}
    tokens = set(re.findall(r"[a-z0-9][a-z0-9-]{2,}", normalized))
    # Chinese briefs do not require inserted spaces. Index only short phrases so
    # a request such as “在图里表现正负变化” can match “正负变化”.
    for run in re.findall(r"[\u3400-\u9fff]{2,}", normalized[:360]):
        for size in (2, 3, 4):
            tokens.update(run[i:i + size] for i in range(len(run) - size + 1))
    return requested, tokens


def rank_entry(row: dict, wanted: dict, tokens: set[str], role: str | None) -> tuple[int, list[str]]:
    reasons = []
    relevance = 0
    for key, (mapping, weight, label) in FEATURES.items():
        if not wanted[key]:
            continue
        row_values = row.get(key, [])
        row_concepts = set(row_values) | concepts(" ".join(row_values), mapping)
        if key == "scenarios" and not row_values:
            row_concepts |= concepts(" ".join((row["title"], *row["tags"])), mapping)
        shared = wanted[key] & row_concepts
        if shared:
            relevance += min(len(shared), 2) * weight
            reasons.append(f'{label}匹配：{", ".join(sorted(shared))}')
        if key == "image_use":
            needs_hero = "hero" in wanted[key] and "no_external_image" not in wanted[key]
            needs_no_media = "no_external_image" in wanted[key] and "hero" not in wanted[key]
            if ((needs_hero and "no_external_image" in row_concepts and "hero" not in row_concepts)
                or (needs_no_media and "hero" in row_concepts and "no_external_image" not in row_concepts)):
                relevance -= 6
                reasons.append("参考的图片条件与简报有差异")
    if role:
        relevance += 7 if row["kind"] == "layout" else 3
        reasons.append(f'符合指定页角色：{ROLE_LABELS.get(role, role)}')
    title_terms = normal(" ".join((row["title"], *row.get("tags", []), row["description"])))
    terms = []
    for term in sorted(tokens, key=lambda item: (-len(item), item)):
        if contains(title_terms, term) and not any(term in prior for prior in terms):
            terms.append(term)
        if len(terms) == 3:
            break
    if terms:
        relevance += sum(4 if len(term) >= 3 else 2 for term in terms)
        reasons.append(f'标题、标签或说明匹配：{", ".join(terms)}')
    return relevance + PREVIEW_WEIGHTS[row["preview_quality"]], reasons


def entry_details(row: dict, source: dict, *, validate: bool = False) -> dict:
    if validate:
        row = validate_entry(source, row)
    result = dict(row)
    metadata = {"name": source["name"], "version": source["version"],
                "license": source["license"], "url": source["source_url"]}
    for field, suffix in (("preview_path", "preview_file"), ("source_path", "source_file"),
                          ("slot_schema_path", "slot_schema_file")):
        path = file_path(source, field, row)
        result[suffix] = str(path) if path else None
    return {**result, "source": metadata}


def query_library(index_path: Path, *, brief: str, role: str | None, kind: str | None,
                  status: str | None, family: str | None, source_id: str | None,
                  preview: str | None, limit: int, all_layouts: bool) -> dict:
    index, sources = load_library(index_path, check_native=False)
    role = canonical_role(role) if role else None
    if family:
        normalize_id(family)
    wanted, tokens = intent_from_brief(brief)
    candidates = []
    for row in index["entries"]:
        if ((role and role not in {canonical_role(r) for r in row["roles"]})
            or (kind and row["kind"] != kind) or (status and row["status"] != status)
            or (family and row.get("family_id", row["id"]) != family)
            or (source_id and row["source_id"] != source_id)
            or (preview and row["preview_quality"] != preview)):
            continue
        score, reasons = rank_entry(row, wanted, tokens, role)
        candidates.append((score, reasons, row))
    candidates.sort(key=lambda item: (
        -item[0], -PREVIEW_WEIGHTS[item[2]["preview_quality"]],
        item[2]["kind"] != ("layout" if role else "family"),
        item[2]["status"] == "reference_only", item[2]["id"],
    ))
    families = {row["id"]: row for row in index["entries"] if row["kind"] == "family"}
    matches, seen = [], set()
    for score, reasons, row in candidates:
        family_id = row.get("family_id", row["id"])
        if family_id in seen and not (all_layouts or family):
            continue
        seen.add(family_id)
        representative = row
        family_row = families.get(family_id)
        if (family_row and not (role or kind or family or status or preview or all_layouts)
            and family_row["source_id"] == row["source_id"] and family_row.get("preview_path")):
            representative = family_row
        if representative is not row:
            reasons.append(f'同风格条目匹配：{row["id"]}')
        quality = representative["preview_quality"]
        if quality != "none":
            reasons.append("有本条目实际预览" if quality == "exact_preview" else "有同风格代表预览")
        result = entry_details(representative, sources[representative["source_id"]])
        matches.append({
            **result, "matched_entry_id": row["id"], "matched_preview_quality": row["preview_quality"],
            "score": score,
            "match_reasons": reasons or ["暂无直接的关键词命中或可核对预览"],
        })
        if len(matches) >= limit:
            break
    selected = {result[field] for result in matches for field in ("id", "matched_entry_id")}
    validate_native_bindings(index["entries"], sources, selected)
    return {"ok": True, "matched_entries": len(candidates), "matches": matches}


def detail(index_path: Path, entry_id: str) -> dict:
    normalize_id(entry_id)
    index, sources = load_library(index_path, check_native=False)
    for row in index["entries"]:
        if row["id"] == entry_id:
            try:
                source = sources[row["source_id"]]
            except KeyError:
                raise ValueError(f"条目来源未登记：{entry_id}") from None
            validate_native_bindings(index["entries"], sources, {entry_id})
            return entry_details(row, source, validate=True)
    raise ValueError(f"设计库没有条目 {entry_id}")


def safe_deck_target(deck: Path, entry_id: str) -> Path:
    deck = deck.resolve(strict=True)
    if not deck.is_dir():
        raise ValueError("任务路径应为已存在的目录")
    key = sha256(entry_id.encode("utf-8")).hexdigest()[:12]
    target = deck / "assets" / "design-ref" / key
    if _archive_io_path(target).resolve() != _archive_io_path(target):
        raise ValueError("任务内参考路径包含跳转，已取消复制")
    for name in ("reference.json", "reference.md", *(f"preview{ext}" for ext in IMAGE_SUFFIXES)):
        path = _archive_io_path(target / name)
        if path.resolve() != path:
            raise ValueError("参考资料目标文件包含跳转，已取消写入")
    return target


def markdown_literal(text: str) -> str:
    longest = max((len(run) for run in re.findall(r"`+", text)), default=0)
    fence = "`" * max(3, longest + 1)
    content = text if text.endswith("\n") else text + "\n"
    return f"{fence}text\n{content}{fence}\n"


def guidance_markdown(record: dict) -> str:
    guidance = creative_guidance(record)
    if not guidance:
        return ""
    principles = guidance.get("principles", [])
    lines = ["可借鉴的原则", *[f"• {item}" for item in principles], ""] if principles else []
    for field, label in CREATIVE_FIELDS.items():
        if field in guidance:
            lines.extend([label, guidance[field], ""])
    if not lines:
        return ""
    return "## 创意演绎提示\n\n" + markdown_literal("\n".join(lines))


def materialize(index_path: Path, entry_id: str, deck: Path) -> dict:
    picked = detail(index_path, entry_id)
    target = safe_deck_target(deck, entry_id)
    preview = Path(picked["preview_file"]) if picked.get("preview_file") else None
    source_file = Path(picked["source_file"])
    source_file_sha256 = (
        sha256(_archive_io_path(source_file).read_bytes()).hexdigest()
        if _archive_io_path(source_file).is_file() else None
    )
    destination = None
    preview_sha256 = None
    if preview:
        destination = target / f"preview{preview.suffix.casefold()}"
        image_bytes = _archive_io_path(preview).read_bytes()
        preview_sha256 = sha256(image_bytes).hexdigest()
        write_atomic(destination, image_bytes)
    result = {
        **picked, "preview_file": str(destination) if destination else None,
        "preview_sha256": preview_sha256, "source_file_sha256": source_file_sha256,
        "brief_file": str(target / "reference.md"), "record_file": str(target / "reference.json"),
    }
    source = picked["source"]
    state = {
        "reference_only": "提炼参考的构图、层级和配色原则，再按本任务的信息重新设计。",
        "native_template": "已登记原生填槽布局；使用条目能力信息和槽位合同。",
        "native_recipe": "已登记原生配方；使用条目能力信息和配方合同。",
    }[picked["status"]]
    if picked["source_id"] == "aipptx" and picked["status"] == "reference_only":
        state = "用户明确指定此自有模板时，转换并保留原样式，以任务内容填充版式。"
    if picked["kind"] == "family" and picked["status"] != "reference_only":
        state = "本风格族包含可调用条目；按 family ID 查询页面并核对该条目的能力与槽位。"
    original = "\n".join([
        f'稳定 ID：{picked["id"]}',
        f'来源：{source["name"]} · {source["version"]}', f'许可：{source["license"]}',
        f'预览：{picked["preview_quality"]}', f'来源路径：{picked["source_path"]}',
        "", picked["description"], "", state,
    ])
    title = re.sub(r"([\\`*_\[\]~])", r"\\\1", escape(" ".join(picked["title"].split()), quote=False))
    body = f"# {title}\n\n## 原始参考\n\n" + markdown_literal(original)
    if destination:
        body += f"\n[打开参考预览]({destination.name})\n"
    guidance = guidance_markdown(picked)
    write_atomic(target / "reference.md", (body + ("\n" + guidance if guidance else "")).encode("utf-8"))
    write_json(target / "reference.json", result)
    return {"ok": True, **result}


def write_gallery(path: Path, index: dict, sources: dict) -> None:
    rows = []
    for row in index["entries"]:
        preview = file_path(sources[row["source_id"]], "preview_path", row)
        rows.append({
            **{k: row[k] for k in ("id", "title", "description", "kind", "status", "source_id",
                                  "roles", "scenarios", "tags", "image_use", "density", "preview_quality",
                                  "source_version", "license")},
            "family_id": row.get("family_id"), "preview_url": local_url(preview, path.parent) if preview else None,
            "source_name": sources[row["source_id"]]["name"],
            "adaptation": creative_guidance(row).get("adaptation", ""),
        })
    payload = json.dumps({"entries": rows, "counts": index["counts"]}, ensure_ascii=False, separators=(",", ":"))
    payload = payload.replace("<", "\\u003c").replace("&", "\\u0026")
    template = Path(__file__).with_name("design_library_gallery.html").read_text(encoding="utf-8")
    write_atomic(path, template.replace("/* INDEX_PAYLOAD */null", payload).encode("utf-8"))


def index_argument(args: argparse.Namespace) -> Path:
    value = args.index
    location = "--index"
    if value is None and os.getenv(ENV_INDEX):
        value = Path(os.environ[ENV_INDEX])
        location = ENV_INDEX
    if value is None:
        profile = Path(os.getenv(PROFILE_ENV) or Path.home() / ".box-agent").expanduser()
        pointer = profile / "config" / PROFILE_POINTER
        if not pointer.exists():
            raise ValueError(f"设计库未配置，请指定 --index、{ENV_INDEX} 或 {pointer}")
        settings = read_object(pointer)
        version = settings.get("schema_version")
        if type(version) is not int or version != PROFILE_SCHEMA_VERSION:
            raise ValueError(f"{pointer} 的 schema_version 必须为 {PROFILE_SCHEMA_VERSION}")
        index_field = settings.get("index")
        if not isinstance(index_field, str) or not index_field.strip():
            raise ValueError(f"{pointer} 必须指定非空的 index 路径")
        value = pointer.parent / Path(index_field.strip()).expanduser()
        location = str(pointer)
    index = Path(value).expanduser().resolve()
    if not _archive_io_path(index).is_file():
        raise ValueError(f"由 {location} 指定的设计库索引文件不存在或不可用：{index}")
    return index


def cli() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    build = commands.add_parser("build", help="构建或更新登记来源的本地索引")
    build.add_argument("--sources", type=Path, required=True)
    build.add_argument("--output", type=Path, required=True)
    build.add_argument("--gallery", type=Path)
    query = commands.add_parser("query", help="按简报与视觉用途检索设计")
    query.add_argument("--brief", default="")
    query.add_argument("--role")
    query.add_argument("--kind", choices=KINDS)
    query.add_argument("--status", choices=STATUSES)
    query.add_argument("--family")
    query.add_argument("--source", dest="source_id")
    query.add_argument("--preview", choices=PREVIEW_WEIGHTS)
    query.add_argument("--limit", type=int, default=6)
    query.add_argument("--all-layouts", action="store_true", help="允许同一风格返回多项")
    details = commands.add_parser("detail", help="查看精确条目及其使用能力")
    details.add_argument("--id", required=True)
    copy = commands.add_parser("materialize", help="把选中的参考图和说明取到任务目录")
    copy.add_argument("--id", required=True)
    copy.add_argument("--deck", required=True, type=Path)
    for command in (query, details, copy):
        command.add_argument(
            "--index", type=Path,
            help=f"索引 JSON；其次取 {ENV_INDEX}，然后取 {PROFILE_ENV}/config/{PROFILE_POINTER}"
                 "（未设置 profile 时用 ~/.box-agent）",
        )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = cli().parse_args(argv)
    try:
        if args.command == "build":
            result = build_library(args.sources, args.output, args.gallery)
        elif args.command == "query":
            if not 1 <= args.limit <= 100:
                raise ValueError("--limit 应在 1 到 100 之间")
            result = query_library(index_argument(args), brief=args.brief, role=args.role, kind=args.kind,
                                   status=args.status, family=args.family, source_id=args.source_id,
                                   preview=args.preview, limit=args.limit, all_layouts=args.all_layouts)
        elif args.command == "detail":
            result = {"ok": True, "entry": detail(index_argument(args), args.id)}
        else:
            result = materialize(index_argument(args), args.id, args.deck)
    except (OSError, ValueError, KeyError, TypeError, RuntimeError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
