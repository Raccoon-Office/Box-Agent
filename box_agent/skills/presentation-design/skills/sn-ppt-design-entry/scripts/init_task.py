#!/usr/bin/env python3
"""Create one portable PPT task directory from explicit user requirements."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shutil
import sys
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "sn-ppt-dsl" / "scripts"))
from temporary_stage import publish_new_directory, temporary_stage


IMAGE_SOURCES = ("auto", "provided", "none")
OUTPUT_FORMATS = ("xml_pptx", "static_html", "html_and_pptx", "dynamic_html")


def _locked_title_hashes(titles: list[str], pages: int) -> dict[str, str]:
    hashes = {}
    for value in titles:
        page, delimiter, title = value.partition(":")
        if (not delimiter or not re.fullmatch(r"[1-9][0-9]*", page) or int(page) > pages
                or not title or title != title.strip() or len(title.splitlines()) != 1):
            raise ValueError("锁定标题须为当前页数内的 页码:原题，原题为一行且首尾无空白")
        if page in hashes:
            raise ValueError(f"第 {page} 页只能锁定一个原题")
        hashes[page] = sha256(title.encode("utf-8")).hexdigest()
    return hashes


def init_task(workspace: Path, *, topic: str, pages: int, query: str, audience: str,
              language: str = "zh-Hans", depth: str = "standard", richness: str = "rich",
              sources: list[Path] | None = None, image_source: str = "auto",
              locked_titles: list[str] | None = None, output: str = "xml_pptx",
              static_postprocess: list[str] | None = None) -> dict:
    if os.name == "nt" and workspace.root and not workspace.drive:
        raise ValueError("Windows使用实际盘符工作目录，省略--workspace可使用当前目录")
    workspace = workspace.resolve(strict=True)
    if not workspace.is_dir() or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,39}", topic):
        raise ValueError("需要实际工作目录和1–40位英文、数字或下划线短主题")
    if type(pages) is not int or not 1 <= pages <= 200 or not query.strip() or not audience.strip():
        raise ValueError("需要1–200页、非空任务和受众")
    if depth not in {"draft", "standard", "deep"} or richness not in {"restrained", "rich", "high_creative"}:
        raise ValueError("执行深度或设计丰富度无效")
    if image_source not in IMAGE_SOURCES:
        raise ValueError("图片来源须为 auto、provided 或 none")
    if output not in OUTPUT_FORMATS:
        raise ValueError("输出格式须为 xml_pptx、static_html、html_and_pptx 或 dynamic_html")
    post_list = list(dict.fromkeys(static_postprocess or []))
    if any(item != "pptx" for item in post_list):
        raise ValueError("静态后处理仅支持 pptx")
    if post_list and output not in {"static_html", "html_and_pptx"}:
        raise ValueError("仅 static_html 或 html_and_pptx 支持 static_postprocess")
    title_hashes = _locked_title_hashes(locked_titles or [], pages)
    task_contract = {"authoring_mode": "semantic-pages-v1", "title_policy": "compact-v1"}
    if title_hashes:
        task_contract["locked_title_sha256"] = title_hashes
    files = []
    names = set()
    for item in sources or []:
        candidate = (workspace / item).resolve(strict=True) if not item.is_absolute() else item.resolve(strict=True)
        if not candidate.is_file() or not candidate.is_relative_to(workspace):
            raise ValueError("材料须是本工作区内的已提供文件")
        if candidate.name.casefold() in names:
            raise ValueError("材料文件名重复，请先用明确名称区分")
        names.add(candidate.name.casefold())
        files.append(candidate)
    parent = workspace / "ppt_decks"
    if parent.exists() and parent.resolve().parent != workspace:
        raise ValueError("ppt_decks须位于当前工作区内")
    parent.mkdir(exist_ok=True)
    deck_id = f"{topic}_{uuid4().hex[:8]}"
    target = parent / deck_id
    now = datetime.now(timezone.utc).isoformat()
    copied = [str(target / "inputs" / path.name) for path in files]
    image_suffixes = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".tif", ".tiff", ".svg"}
    images = [destination for source, destination in zip(files, copied) if source.suffix.lower() in image_suffixes]
    documents = [destination for source, destination in zip(files, copied) if source.suffix.lower() not in image_suffixes]
    choices_dict: dict[str, object] = {"execution_depth": depth, "output": output, "design_richness": richness}
    if post_list:
        choices_dict["static_postprocess"] = post_list
    pack = {
        "schema_version": "ppt_task_v2", "deck_id": deck_id, "deck_dir": str(target),
        "workspace_root": str(workspace), "ppt_mode": "dazzle" if output == "dynamic_html" else "dsl",
        "params": {"audience": audience, "page_count": pages, "language": language, "image_source": image_source},
        "request": {"query": query, "source_files": copied},
        "task_contract": task_contract,
        "choices": choices_dict,
        "state": {"status": "preparing", "current_stage": "entry", "completed_stages": [],
                  "research": {"required": depth != "draft", "executor": None, "mode": None},
                  "capabilities": {}, "artifacts": {}, "last_error": None, "updated_at": now},
        "created_at": now,
    }
    info = {
        "user_query": query,
        "user_assets": {"reference_images": images, "reference_image_captions": {},
                        "reference_docs": documents, "reference_docs_failed": []},
        "document_digest": {"topic_summary": "", "key_sections": [], "key_points": [],
                            "data_highlights": [], "conflicts": [], "open_questions": [],
                            "inherited_tables": [], "inherited_images": []},
        "raw_documents": None, "research_report": None,
    }
    cleanup_warnings = []
    publication_warnings = []
    retained: set[Path] = set()
    with temporary_stage(prefix=".prepare-", parent=parent, cleanup_warnings=cleanup_warnings,
                         retained=retained) as temporary:
        stage = temporary / "deck"
        stage.mkdir()
        for subdir in ("inputs", "slides", "drafts", "assets"):
            (stage / subdir).mkdir()
        for source in files:
            shutil.copyfile(source, stage / "inputs" / source.name)
        for name, value in (("task_pack.json", pack), ("info_pack.json", info)):
            (stage / name).write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        publish_new_directory(stage, target, commit_name="task_pack.json", retained=retained,
                              warnings=publication_warnings)
    return {"deck_dir": str(target), "task_pack": str(target / "task_pack.json"),
            "info_pack": str(target / "info_pack.json"), "source_files": copied,
            **({"cleanup_warnings": cleanup_warnings} if cleanup_warnings else {}),
            **({"publication_warnings": publication_warnings} if publication_warnings else {})}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", type=Path, default=Path.cwd())
    parser.add_argument("--topic", required=True)
    parser.add_argument("--pages", type=int, required=True)
    parser.add_argument("--query", required=True)
    parser.add_argument("--audience", required=True)
    parser.add_argument("--language", default="zh-Hans")
    parser.add_argument("--depth", choices=["draft", "standard", "deep"], default="standard")
    parser.add_argument("--richness", choices=["restrained", "rich", "high_creative"], default="rich")
    parser.add_argument("--image-source", choices=IMAGE_SOURCES, default="auto")
    parser.add_argument("--output", choices=OUTPUT_FORMATS, default="xml_pptx")
    parser.add_argument("--static-postprocess", action="append", choices=["pptx"], default=[])
    parser.add_argument("--locked-title", action="append", default=[], metavar="PAGE:TITLE",
                        help="用户明确要求保留的页标题，可重复")
    parser.add_argument("--source", action="append", type=Path, default=[])
    args = parser.parse_args()
    try:
        value = init_task(args.workspace, topic=args.topic, pages=args.pages, query=args.query,
                          audience=args.audience, language=args.language, depth=args.depth,
                          richness=args.richness, sources=args.source, image_source=args.image_source,
                          locked_titles=args.locked_title, output=args.output,
                          static_postprocess=args.static_postprocess)
        print(json.dumps({"ok": True, **value}, ensure_ascii=True))
        return 0
    except (OSError, ValueError) as error:
        print(json.dumps({"ok": False, "error": str(error)}, ensure_ascii=True), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
