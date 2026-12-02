#!/usr/bin/env python3
"""Build self-contained static HTML players (present.html) and continue legacy HTML decks."""

from __future__ import annotations

import base64
import hashlib
import html
from html.parser import HTMLParser
from io import BytesIO
import json
import math
import mimetypes
from pathlib import Path
import re
import shutil
from uuid import uuid4
import xml.etree.ElementTree as ET
from zipfile import BadZipFile, ZipFile

import outline_binding
import review


_MIME_BY_SUFFIX = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".bmp": "image/bmp",
    ".svg": "image/svg+xml",
}

_SAFE_DATA_IMAGE_PREFIXES = (
    "data:image/png;base64,",
    "data:image/jpeg;base64,",
    "data:image/jpg;base64,",
    "data:image/webp;base64,",
    "data:image/gif;base64,",
    "data:image/svg+xml;base64,",
)

_CSS_HEX_ESCAPE_RE = re.compile(r"\\([0-9a-fA-F]{1,6})(?:\r\n|[ \t\r\n\f])?")
_CSS_CHAR_ESCAPE_RE = re.compile(r"\\([^\r\n\f0-9a-fA-F])")
_CSS_URL_RE = re.compile(r"""url\(\s*(['"]?)(.*?)\1\s*\)""", re.IGNORECASE | re.DOTALL)
_SML_NS = "https://www.larkoffice.com/sml/2.0"

_SRCDOC_CSP = (
    '<meta http-equiv="Content-Security-Policy" '
    'content="default-src \'none\'; style-src \'unsafe-inline\'; img-src data:; font-src data:;" />'
)
_PLAYER_CSP = (
    '<meta http-equiv="Content-Security-Policy" '
    'content="default-src \'none\'; script-src \'unsafe-inline\'; style-src \'unsafe-inline\'; '
    'img-src data:; font-src data:; frame-src \'self\' data:; child-src \'self\' data:; connect-src \'none\';" />'
)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _safe_json_for_script(value: object) -> str:
    raw = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return (
        raw.replace("&", "\\u0026")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def _ensure_no_symlink_inside_deck(deck: Path, target: Path) -> None:
    current = target
    while True:
        if current.is_symlink():
            raise ValueError(f"任务目录内禁止符号链接资源：{target}")
        if current == deck:
            break
        if current.parent == current:
            raise ValueError(f"资源路径必须位于任务目录内：{target}")
        current = current.parent


def _safe_mkdir_inside_deck(deck: Path, *parts: str) -> Path:
    cur = deck
    for part in parts:
        if not part or part in {".", ".."} or "/" in part or "\\" in part:
            raise ValueError(f"无效的任务子目录名：{part!r}")
        cur = cur / part
        if cur.exists() or cur.is_symlink():
            if cur.is_symlink() or cur.resolve() != cur or not cur.resolve().is_relative_to(deck):
                raise ValueError(f"输出目录禁止使用符号链接：{cur}")
            if not cur.is_dir():
                raise ValueError(f"输出目录路径已被非目录文件占用：{cur}")
        else:
            cur.mkdir()
            if cur.is_symlink() or cur.resolve() != cur or not cur.resolve().is_relative_to(deck):
                raise ValueError(f"输出目录校验失败：{cur}")
    return cur


def _safe_output_file_inside_deck(deck: Path, parent_parts: tuple[str, ...], filename: str) -> Path:
    parent = _safe_mkdir_inside_deck(deck, *parent_parts) if parent_parts else deck
    target = parent / filename
    if target.exists() or target.is_symlink():
        if target.is_symlink() or target.resolve() != target or not target.resolve().is_relative_to(deck):
            raise ValueError(f"输出文件禁止使用符号链接：{target}")
    return target


def _resolve_local_ref(deck: Path, base_dir: Path, raw_ref: str, *, kind: str) -> Path:
    ref = raw_ref.strip()
    if not ref:
        raise ValueError(f"{kind} 路径不能为空")
    clean_ref = ref.split("#", 1)[0].split("?", 1)[0].strip()
    if not clean_ref:
        raise ValueError(f"{kind} 路径无效：{raw_ref!r}")
    lower = clean_ref.lower()
    if lower.startswith(("http://", "https://", "//", "javascript:", "vbscript:", "data:", "file:", "blob:")):
        raise ValueError(f"静态 HTML 不允许外部或可执行 URI（{kind}）：{raw_ref!r}")
    ref_path = Path(clean_ref)
    if ref_path.is_absolute() or clean_ref.startswith(("/", "\\")) or re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", clean_ref):
        raise ValueError(f"静态 HTML {kind} 必须使用任务目录内的相对路径：{raw_ref!r}")
    candidate = base_dir / ref_path
    resolved = candidate.resolve()
    if resolved == deck or not resolved.is_relative_to(deck):
        raise ValueError(f"静态 HTML {kind} 越出任务目录：{raw_ref!r}")
    probe = base_dir
    for part in ref_path.parts:
        probe = probe / part
        if probe.exists() and probe.is_symlink():
            raise ValueError(f"静态 HTML {kind} 禁止通过符号链接访问：{raw_ref!r}")
        probe_res = probe.resolve()
        if probe_res != deck and not probe_res.is_relative_to(deck):
            raise ValueError(f"静态 HTML {kind} 路径越界：{raw_ref!r}")
    _ensure_no_symlink_inside_deck(deck, resolved)
    if not resolved.is_file():
        raise ValueError(f"静态 HTML {kind} 文件不存在：{raw_ref!r}")
    return resolved


def _data_uri_for_file(path: Path, data: bytes) -> str:
    mime = _MIME_BY_SUFFIX.get(path.suffix.lower()) or mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    if not mime.startswith("image/") and mime not in {"font/woff2", "font/woff", "font/ttf", "application/font-woff"}:
        raise ValueError(f"不支持内联的资源类型：{path.name} ({mime})")
    encoded = base64.b64encode(data).decode("ascii")
    return f"data:{mime};base64,{encoded}"


def _unescape_css_text(css_text: str) -> str:
    def _hex_sub(m: re.Match[str]) -> str:
        cp = int(m.group(1), 16)
        if cp == 0 or cp > 0x10FFFF or 0xD800 <= cp <= 0xDFFF:
            return "\uFFFD"
        return chr(cp)

    without_comments = re.sub(r"/\*.*?\*/", "", css_text, flags=re.DOTALL)
    step1 = _CSS_HEX_ESCAPE_RE.sub(_hex_sub, without_comments)
    return _CSS_CHAR_ESCAPE_RE.sub(r"\1", step1)


def _inline_css_urls(css_text: str, *, deck: Path, css_dir: Path, captured: dict[str, bytes]) -> str:
    normalized_css = _unescape_css_text(css_text)
    if re.search(r"@import\b", normalized_css, re.IGNORECASE):
        raise ValueError("静态 HTML 样式表不支持外部或嵌套 @import，请合并到任务目录本地 CSS")

    def _replace(match: re.Match[str]) -> str:
        raw_target = match.group(2).strip()
        if not raw_target or raw_target.startswith("#"):
            return match.group(0)
        lower = raw_target.lower()
        if any(lower.startswith(prefix) for prefix in _SAFE_DATA_IMAGE_PREFIXES):
            return f'url("{raw_target}")'
        asset_path = _resolve_local_ref(deck, css_dir, raw_target, kind="CSS url()")
        rel_key = asset_path.relative_to(deck).as_posix()
        raw_bytes = captured.get(rel_key)
        if raw_bytes is None:
            raw_bytes = asset_path.read_bytes()
            captured[rel_key] = raw_bytes
        return f'url("{_data_uri_for_file(asset_path, raw_bytes)}")'

    rewritten = _CSS_URL_RE.sub(_replace, normalized_css)
    # Catch unclosed url( tokens such as url(https://... without closing paren.
    for tail_match in re.finditer(r"url\s*\(([^)]*)$", rewritten, re.IGNORECASE):
        raise ValueError(f"CSS url() 语法不完整：{tail_match.group(0)!r}")
    return rewritten


def _stage_verified_copy(src: Path, dst: Path, expected_sha: str, label: str, delivery_dir: Path) -> None:
    if dst.exists() or dst.is_symlink():
        if dst.is_symlink() or dst.resolve() != dst or review.file_hash(dst) != expected_sha:
            raise ValueError(f"已发布 {label} 快照哈希冲突，拒绝覆写")
        return
    tmp = delivery_dir / f".staging-{dst.name}-{uuid4().hex[:8]}"
    try:
        shutil.copy2(src, tmp)
        if tmp.is_symlink() or review.file_hash(tmp) != expected_sha:
            raise ValueError(f"待发布 {label} 在复制期间发生改变，拒绝发布未核验字节")
        if dst.exists() or dst.is_symlink():
            if dst.is_symlink() or dst.resolve() != dst or review.file_hash(dst) != expected_sha:
                raise ValueError(f"已发布 {label} 快照哈希冲突，拒绝覆写")
        else:
            tmp.replace(dst)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


def _extract_verified_pptx_metadata(pptx: Path, expected_sha256: str, slide_count: int) -> tuple[str, list[dict]]:
    """Extract slide titles, visible text lines, and speaker notes directly from verified presentation.pptx."""
    ns_a = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
    ns_p = "{http://schemas.openxmlformats.org/presentationml/2006/main}"
    raw_pptx = pptx.read_bytes()
    if _sha256_bytes(raw_pptx) != expected_sha256:
        raise ValueError("读取 PPTX 元数据时发现文件已改变")

    slides_meta: list[dict] = []
    deck_title = pptx.parent.name
    try:
        zf_ctx = ZipFile(BytesIO(raw_pptx))
    except BadZipFile:
        return deck_title, [
            {"page": page_no, "title": f"第 {page_no} 页", "text_lines": [], "notes": []}
            for page_no in range(1, slide_count + 1)
        ]
    with zf_ctx as zf:
        names = set(zf.namelist())
        for page_no in range(1, slide_count + 1):
            slide_member = f"ppt/slides/slide{page_no}.xml"
            lines: list[str] = []
            if slide_member in names:
                sroot = ET.fromstring(zf.read(slide_member))
                for p_el in sroot.iter(f"{ns_a}p"):
                    para = "".join(t_el.text or "" for t_el in p_el.iter(f"{ns_a}t")).strip()
                    if para and para not in lines:
                        lines.append(para)
            note_member = f"ppt/notesSlides/notesSlide{page_no}.xml"
            notes: list[str] = []
            if note_member in names:
                nroot = ET.fromstring(zf.read(note_member))
                for sp in nroot.findall(f".//{ns_p}sp"):
                    ph = sp.find(f".//{ns_p}ph")
                    if ph is not None and ph.get("type") in {"sldNum", "hdr", "ftr", "dt"}:
                        continue
                    for p_el in sp.findall(f".//{ns_a}p"):
                        nt = "".join(t_el.text or "" for t_el in p_el.iter(f"{ns_a}t")).strip()
                        if nt:
                            notes.append(nt)
            title = lines[0] if lines else f"第 {page_no} 页"
            if page_no == 1 and lines:
                deck_title = lines[0]
            slides_meta.append(
                {
                    "page": page_no,
                    "title": title,
                    "text_lines": lines[:28],
                    "notes": notes,
                }
            )
    return deck_title, slides_meta


def _inject_srcdoc_csp(html_doc: str, extra_style: str = "") -> str:
    style_block = ""
    if extra_style:
        escaped_css = extra_style.replace("</style", "<\\/style")
        style_block = f"<style>{escaped_css}</style>"
    head_inject = _SRCDOC_CSP + style_block
    if re.search(r"<head\b[^>]*>", html_doc, re.IGNORECASE):
        return re.sub(
            r"(<head\b[^>]*>)",
            lambda m: m.group(1) + head_inject,
            html_doc,
            count=1,
            flags=re.IGNORECASE,
        )
    return f'<!DOCTYPE html><html><head><meta charset="utf-8" />{head_inject}</head><body>{html_doc}</body></html>'


def _build_player_html(
    *,
    deck_title: str,
    slides: list[dict],
    mode: str,
    source_fingerprint: str,
    canvas_size: tuple[int, int] = (1600, 900),
) -> str:
    total = len(slides)
    deck_cw = max(1, int(canvas_size[0]))
    deck_ch = max(1, int(canvas_size[1]))
    escaped_title = html.escape(deck_title, quote=True)
    sections_html: list[str] = []
    for item in slides:
        pno = item["page"]
        active_cls = " is-active" if pno == 1 else ""
        stitle = html.escape(item.get("title") or f"Slide {pno}", quote=True)
        scw = max(1, int(item.get("canvas_width") or deck_cw))
        sch = max(1, int(item.get("canvas_height") or deck_ch))
        sr_lines = "\n".join(
            f"<p>{html.escape(line, quote=True)}</p>" for line in (item.get("text_lines") or [])
        )
        if "image_data_uri" in item:
            media_html = (
                f'<img class="slide-bitmap" src="{item["image_data_uri"]}" '
                f'alt="{stitle}" draggable="false" />'
            )
        else:
            escaped_srcdoc = html.escape(item["srcdoc"], quote=True)
            media_html = (
                f'<iframe class="legacy-slide-frame" sandbox="" '
                f'width="{scw}" height="{sch}" '
                f'title="{stitle}" srcdoc="{escaped_srcdoc}"></iframe>'
            )
        sections_html.append(
            f'<section class="slide-frame{active_cls}" data-slide="{pno}" '
            f'data-canvas-w="{scw}" data-canvas-h="{sch}" '
            f'style="--slide-w: {scw}px; --slide-h: {sch}px; --slide-w-num: {scw}; --slide-h-num: {sch};" '
            f'aria-label="第 {pno} 页：{stitle}">\n'
            f'  <div class="slide-canvas">{media_html}</div>\n'
            f'  <div class="sr-only">{sr_lines}</div>\n'
            f'</section>'
        )

    deck_meta_json = _safe_json_for_script(
        {
            "title": deck_title,
            "mode": mode,
            "source_sha256": source_fingerprint,
            "slide_count": total,
            "canvas": {"width": deck_cw, "height": deck_ch},
            "slides": [
                {
                    "page": s["page"],
                    "title": s.get("title") or f"第 {s['page']} 页",
                    "notes": s.get("notes") or [],
                    "canvas_width": max(1, int(s.get("canvas_width") or deck_cw)),
                    "canvas_height": max(1, int(s.get("canvas_height") or deck_ch)),
                }
                for s in slides
            ],
        }
    )
    joined_sections = "\n".join(sections_html)
    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
{_PLAYER_CSP}
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>{escaped_title}</title>
<style>
  :root {{
    --bg: #0b101b;
    --panel: #131b2e;
    --border: rgba(255, 255, 255, 0.12);
    --text: #eef2ff;
    --muted: #94a3b8;
    --accent: #38bdf8;
    --stage-w: {deck_cw};
    --stage-h: {deck_ch};
  }}
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  html, body {{ width: 100%; height: 100%; background: var(--bg); color: var(--text); font-family: system-ui, -apple-system, "PingFang SC", "Microsoft YaHei", sans-serif; overflow: hidden; }}
  .player-shell {{ display: grid; grid-template-rows: 1fr auto; width: 100vw; height: 100vh; }}
  .stage-wrap {{ position: relative; display: flex; align-items: center; justify-content: center; padding: 16px 24px; overflow: hidden; min-height: 0; }}
  .deck-stage {{ position: relative; width: min(calc(100vw - 48px), calc((100vh - 84px) * var(--stage-w) / var(--stage-h))); aspect-ratio: var(--stage-w) / var(--stage-h); background: #ffffff; border-radius: 8px; box-shadow: 0 20px 50px rgba(0, 0, 0, 0.55); overflow: hidden; }}
  .slide-frame {{ display: none; width: 100%; height: 100%; position: relative; }}
  .slide-frame.is-active {{ display: block; }}
  .slide-canvas {{ width: 100%; height: 100%; position: relative; overflow: hidden; background: #ffffff; }}
  .slide-bitmap {{ width: 100%; height: 100%; object-fit: contain; display: block; user-select: none; }}
  .legacy-slide-frame {{ width: var(--slide-w, {deck_cw}px); height: var(--slide-h, {deck_ch}px); border: 0; transform-origin: top left; transform: scale(var(--iframe-scale, 0.5)); display: block; background: #ffffff; }}
  .sr-only {{ position: absolute; width: 1px; height: 1px; padding: 0; margin: -1px; overflow: hidden; clip: rect(0, 0, 0, 0); white-space: nowrap; border: 0; }}
  .toolbar {{ display: flex; align-items: center; justify-content: space-between; gap: 12px; padding: 10px 20px; background: var(--panel); border-top: 1px solid var(--border); font-size: 13px; }}
  .toolbar-title {{ font-weight: 600; color: var(--text); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; max-width: 46vw; }}
  .toolbar-controls {{ display: flex; align-items: center; gap: 8px; }}
  .btn {{ background: rgba(255,255,255,0.07); color: var(--text); border: 1px solid var(--border); border-radius: 6px; padding: 5px 12px; font-size: 12px; cursor: pointer; }}
  .btn:hover {{ background: rgba(255,255,255,0.14); }}
  .btn:disabled {{ opacity: 0.4; cursor: default; }}
  .counter {{ font-variant-numeric: tabular-nums; min-width: 64px; text-align: center; color: var(--muted); }}
  .notes-drawer {{ display: none; position: fixed; right: 20px; bottom: 58px; width: min(440px, calc(100vw - 40px)); max-height: 42vh; overflow-y: auto; background: rgba(15, 23, 42, 0.96); border: 1px solid var(--border); border-radius: 10px; padding: 14px 16px; box-shadow: 0 12px 32px rgba(0,0,0,0.45); z-index: 30; }}
  .notes-drawer.is-open {{ display: block; }}
  .notes-drawer h3 {{ font-size: 12px; color: var(--accent); margin-bottom: 8px; letter-spacing: 0.04em; }}
  .notes-drawer p {{ font-size: 13px; line-height: 1.6; color: var(--text); margin-bottom: 8px; }}
  body.overview-mode {{ overflow-y: auto; height: auto; }}
  body.overview-mode .player-shell {{ display: block; height: auto; min-height: 100vh; }}
  body.overview-mode .stage-wrap {{ display: block; padding: 24px; overflow: visible; }}
  body.overview-mode .deck-stage {{ width: 100%; aspect-ratio: auto; background: transparent; box-shadow: none; display: grid; grid-template-columns: repeat(auto-fill, minmax(360px, 1fr)); gap: 20px; overflow: visible; }}
  body.overview-mode .slide-frame {{ display: block; aspect-ratio: var(--slide-w-num, {deck_cw}) / var(--slide-h-num, {deck_ch}); border-radius: 8px; overflow: hidden; border: 2px solid var(--border); cursor: pointer; }}
  body.overview-mode .slide-frame.is-active {{ border-color: var(--accent); }}
  body.overview-mode .toolbar {{ position: sticky; bottom: 0; z-index: 20; }}
  @media print {{
    html, body {{ overflow: visible; height: auto; background: #ffffff; }}
    .toolbar, .notes-drawer {{ display: none !important; }}
    .player-shell, .stage-wrap, .deck-stage {{ display: block; width: 100%; height: auto; padding: 0; box-shadow: none; aspect-ratio: auto; }}
    .slide-frame {{ display: block !important; width: 100%; aspect-ratio: var(--slide-w-num, {deck_cw}) / var(--slide-h-num, {deck_ch}); page-break-after: always; break-after: page; }}
  }}
</style>
</head>
<body>
<div class="player-shell">
  <main class="stage-wrap">
    <div class="deck-stage" id="deckStage">
{joined_sections}
    </div>
  </main>
  <footer class="toolbar">
    <div class="toolbar-title" id="slideTitle">{escaped_title}</div>
    <div class="toolbar-controls">
      <button type="button" class="btn" id="prevBtn" aria-label="上一页">上一页</button>
      <span class="counter" id="slideCounter">1 / {total}</span>
      <button type="button" class="btn" id="nextBtn" aria-label="下一页">下一页</button>
      <button type="button" class="btn" id="overviewBtn" aria-label="总览">总览 (G)</button>
      <button type="button" class="btn" id="notesBtn" aria-label="讲稿">讲稿 (N)</button>
    </div>
  </footer>
</div>
<aside class="notes-drawer" id="notesDrawer" aria-live="polite">
  <h3 id="notesHeading">演讲者备注</h3>
  <div id="notesBody"></div>
</aside>
<script id="deckMeta" type="application/json">{deck_meta_json}</script>
<script>
(function () {{
  const meta = JSON.parse(document.getElementById("deckMeta").textContent);
  const stageEl = document.getElementById("deckStage");
  const frames = Array.from(document.querySelectorAll(".slide-frame"));
  const counterEl = document.getElementById("slideCounter");
  const titleEl = document.getElementById("slideTitle");
  const prevBtn = document.getElementById("prevBtn");
  const nextBtn = document.getElementById("nextBtn");
  const notesBtn = document.getElementById("notesBtn");
  const overviewBtn = document.getElementById("overviewBtn");
  const notesDrawer = document.getElementById("notesDrawer");
  const notesBody = document.getElementById("notesBody");
  let index = 0;

  function updateScale() {{
    const activeInfo = (meta.slides && meta.slides[index]) || {{}};
    const activeW = Number(activeInfo.canvas_width || (meta.canvas && meta.canvas.width) || {deck_cw});
    const activeH = Number(activeInfo.canvas_height || (meta.canvas && meta.canvas.height) || {deck_ch});
    if (stageEl && !document.body.classList.contains("overview-mode") && activeW > 0 && activeH > 0) {{
      stageEl.style.setProperty("--stage-w", String(activeW));
      stageEl.style.setProperty("--stage-h", String(activeH));
    }}
    frames.forEach((frame, fIdx) => {{
      const sInfo = (meta.slides && meta.slides[fIdx]) || {{}};
      const cw = Number(sInfo.canvas_width || frame.dataset.canvasW || activeW);
      const ch = Number(sInfo.canvas_height || frame.dataset.canvasH || activeH);
      const box = frame.querySelector(".slide-canvas") || frame;
      const rect = box.getBoundingClientRect();
      if (rect.width > 0 && rect.height > 0 && cw > 0 && ch > 0) {{
        frame.style.setProperty("--iframe-scale", String(Math.min(rect.width / cw, rect.height / ch)));
      }}
    }});
  }}

  function render() {{
    const total = frames.length;
    frames.forEach((el, idx) => el.classList.toggle("is-active", idx === index));
    counterEl.textContent = (index + 1) + " / " + total;
    const info = meta.slides[index] || {{ title: meta.title, notes: [] }};
    titleEl.textContent = "第 " + (index + 1) + " 页 · " + info.title;
    prevBtn.disabled = index <= 0;
    nextBtn.disabled = index >= total - 1;
    notesBody.replaceChildren();
    const notes = info.notes && info.notes.length ? info.notes : ["（本页无备注）"];
    notes.forEach((line) => {{
      const p = document.createElement("p");
      p.textContent = line;
      notesBody.appendChild(p);
    }});
    updateScale();
  }}

  function go(nextIdx) {{
    if (nextIdx >= 0 && nextIdx < frames.length) {{
      index = nextIdx;
      render();
    }}
  }}

  prevBtn.addEventListener("click", () => go(index - 1));
  nextBtn.addEventListener("click", () => go(index + 1));
  notesBtn.addEventListener("click", () => notesDrawer.classList.toggle("is-open"));
  overviewBtn.addEventListener("click", () => {{
    document.body.classList.toggle("overview-mode");
    updateScale();
  }});
  frames.forEach((el, idx) => {{
    el.addEventListener("click", () => {{
      if (document.body.classList.contains("overview-mode")) {{
        document.body.classList.remove("overview-mode");
        go(idx);
      }}
    }});
  }});
  window.addEventListener("resize", updateScale);
  window.addEventListener("keydown", (ev) => {{
    if (ev.key === "ArrowRight" || ev.key === "PageDown" || ev.key === " ") {{
      ev.preventDefault();
      go(index + 1);
    }} else if (ev.key === "ArrowLeft" || ev.key === "PageUp") {{
      ev.preventDefault();
      go(index - 1);
    }} else if (ev.key === "Home") {{
      ev.preventDefault();
      go(0);
    }} else if (ev.key === "End") {{
      ev.preventDefault();
      go(frames.length - 1);
    }} else if (ev.key === "n" || ev.key === "N") {{
      notesDrawer.classList.toggle("is-open");
    }} else if (ev.key === "g" || ev.key === "G") {{
      document.body.classList.toggle("overview-mode");
      updateScale();
    }}
  }});
  render();
}})();
</script>
</body>
</html>
"""


def export_static_html(deck: Path, expected_source_sha256: str) -> dict:
    """Export verified self-contained <DECK_DIR>/present.html synced to presentation.pptx."""
    raw_deck = Path(deck)
    if raw_deck.is_symlink():
        raise ValueError("任务目录不能是符号链接")
    deck = raw_deck.resolve(strict=True)
    pptx = deck / "presentation.pptx"
    if pptx.is_symlink() or pptx.resolve() != pptx or not pptx.is_file():
        raise ValueError("待导出 HTML 的 PPTX 必须是任务目录中的 presentation.pptx")
    if review.file_hash(pptx) != expected_source_sha256:
        raise ValueError("待导出 HTML 的 PPTX 与核验哈希不一致")

    preview = review.current_preview(pptx)
    if preview == deck or not preview.is_relative_to(deck):
        raise ValueError("静态 HTML 依赖的预览目录必须位于任务目录内")
    _ensure_no_symlink_inside_deck(deck, preview)
    manifest_path = review._preview_member(preview, "manifest.json")
    manifest_hash = review.file_hash(manifest_path)
    manifest = review._manifest(pptx, preview)
    if manifest.get("source_sha256") != expected_source_sha256:
        raise ValueError("预览清单对应旧 PPTX，请先重新 preview 再导出 present.html")

    pages_records = sorted(manifest.get("pages") or [], key=lambda r: int(r["page"]))
    if not pages_records or [int(r["page"]) for r in pages_records] != list(range(1, len(pages_records) + 1)):
        raise ValueError("预览清单页序不完整，无法生成完整整册 present.html")

    deck_title, slides_meta = _extract_verified_pptx_metadata(pptx, expected_source_sha256, len(pages_records))
    slides_payload: list[dict] = []
    for rec, meta in zip(pages_records, slides_meta):
        img_path = review._preview_member(preview, rec["file"])
        img_bytes = img_path.read_bytes()
        if _sha256_bytes(img_bytes) != rec["sha256"]:
            raise ValueError(f"第 {rec['page']} 页预览图在核验期间已改变")
        slides_payload.append(
            {
                **meta,
                "image_data_uri": _data_uri_for_file(img_path, img_bytes),
            }
        )

    if review.file_hash(pptx) != expected_source_sha256 or review.file_hash(manifest_path) != manifest_hash:
        raise ValueError("PPTX 或预览清单在生成 present.html 期间已改变")

    html_path = _safe_output_file_inside_deck(deck, (), "present.html")
    receipt_path = _safe_output_file_inside_deck(deck, ("qa",), "static-html.json")
    html_bytes = _build_player_html(
        deck_title=deck_title,
        slides=slides_payload,
        mode="dsl_synced",
        source_fingerprint=expected_source_sha256,
    ).encode("utf-8")
    outline_binding._atomic_write(html_path, html_bytes)
    html_sha = _sha256_bytes(html_bytes)

    receipt = {
        "ok": True,
        "mode": "dsl_synced",
        "html": str(html_path),
        "html_sha256": html_sha,
        "source_pptx_sha256": expected_source_sha256,
        "manifest_path": str(manifest_path),
        "manifest_sha256": manifest_hash,
        "slide_count": len(slides_payload),
    }
    outline_binding._atomic_write(
        receipt_path,
        (json.dumps(receipt, ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
    )
    return receipt


def _is_image_asset_path(path: Path) -> bool:
    ext = path.suffix.lower()
    if ext in {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".tif", ".tiff", ".svg"}:
        return True
    guessed = mimetypes.guess_type(path.name)[0] or ""
    return guessed.startswith("image/")


def _decode_data_uri_image_item(data_uri: str) -> dict:
    header, _, b64_payload = data_uri.strip().partition(",")
    mime = header[5:].split(";", 1)[0].lower()
    try:
        raw_img = base64.b64decode(re.sub(r"\s+", "", b64_payload), validate=True)
    except Exception as exc:
        raise ValueError("静态 HTML 内联 data:image base64 数据损坏") from exc
    return {"kind": "data_uri", "mime": mime, "bytes": raw_img, "sha256": _sha256_bytes(raw_img)}


def _split_css_declarations(decl_text: str) -> list[tuple[str, str, bool]]:
    """Split CSS declarations on top-level ';' outside quotes and parentheses."""
    normalized = _unescape_css_text(decl_text)
    chunks: list[str] = []
    cur: list[str] = []
    in_quote: str | None = None
    paren_depth = 0
    i = 0
    n = len(normalized)
    while i < n:
        ch = normalized[i]
        if in_quote:
            cur.append(ch)
            if ch == "\\" and i + 1 < n:
                i += 1
                cur.append(normalized[i])
            elif ch == in_quote:
                in_quote = None
        else:
            if ch in ("'", '"'):
                in_quote = ch
                cur.append(ch)
            elif ch == "(":
                paren_depth += 1
                cur.append(ch)
            elif ch == ")":
                paren_depth = max(0, paren_depth - 1)
                cur.append(ch)
            elif ch == ";" and paren_depth == 0:
                chunks.append("".join(cur))
                cur = []
            else:
                cur.append(ch)
        i += 1
    if cur:
        chunks.append("".join(cur))

    parsed: list[tuple[str, str, bool]] = []
    for raw in chunks:
        if ":" not in raw:
            continue
        prop_raw, val_raw = raw.split(":", 1)
        prop = prop_raw.strip().lower()
        if not prop:
            continue
        val = val_raw.strip()
        important = False
        imp_m = re.search(r"!\s*important\s*$", val, flags=re.IGNORECASE)
        if imp_m:
            important = True
            val = val[: imp_m.start()].strip()
        parsed.append((prop, val, important))
    return parsed


def _urls_to_image_items(val: str, *, deck: Path, css_dir: Path) -> list[dict]:
    items: list[dict] = []
    for m in _CSS_URL_RE.finditer(val):
        raw_target = m.group(2).strip()
        if not raw_target or raw_target.startswith("#"):
            continue
        low = raw_target.lower()
        if any(low.startswith(prefix) for prefix in _SAFE_DATA_IMAGE_PREFIXES):
            items.append(_decode_data_uri_image_item(raw_target))
        else:
            asset_path = _resolve_local_ref(deck, css_dir, raw_target, kind="CSS url()")
            if _is_image_asset_path(asset_path):
                items.append({"kind": "file", "path": asset_path})
    return items


def _extract_css_declaration_images(decl_text: str, *, deck: Path, css_dir: Path) -> list[dict]:
    """Standalone helper for single-element declaration cascade evaluation."""
    node = _DomNode("div", {"style": decl_text}, None)
    styles = _compute_dom_styles(node, [], css_dir, deck)
    st = styles.get(id(node))
    if not st or st["display"] == "none" or st["visibility"] == "hidden":
        return []
    return st["images"]


class _DomNode:
    __slots__ = ("tag", "attrs", "classes", "elem_id", "parent", "children")

    def __init__(self, tag: str, attrs: dict[str, str], parent: _DomNode | None):
        self.tag = tag
        self.attrs = attrs
        self.classes = {tok for tok in attrs.get("class", "").lower().split() if tok}
        self.elem_id = attrs.get("id", "").strip()
        self.parent = parent
        self.children: list[_DomNode | str] = []


def _split_top_level_csv(text: str) -> list[str]:
    parts: list[str] = []
    cur: list[str] = []
    depth = 0
    in_q: str | None = None
    for ch in text:
        if in_q:
            cur.append(ch)
            if ch == in_q:
                in_q = None
        elif ch in ("'", '"'):
            in_q = ch
            cur.append(ch)
        elif ch in "([":
            depth += 1
            cur.append(ch)
        elif ch in ")]":
            depth = max(0, depth - 1)
            cur.append(ch)
        elif ch == "," and depth == 0:
            parts.append("".join(cur).strip())
            cur = []
        else:
            cur.append(ch)
    if cur:
        parts.append("".join(cur).strip())
    return [p for p in parts if p]


def _tokenize_complex_selector(sel: str) -> list[str] | None:
    """Split one selector into alternating [compound, combinator, compound, ...]."""
    # Pseudo-elements ::before/::after target generated boxes on the host element; strip them so host matches.
    cleaned = re.sub(r"::(?:before|after|first-line|first-letter|marker|backdrop)\b", "", sel, flags=re.IGNORECASE)
    cleaned = re.sub(r":(?:before|after|hover|focus|active|visited|link)\b", "", cleaned, flags=re.IGNORECASE).strip()
    if not cleaned:
        return None
    tokens: list[str] = []
    cur: list[str] = []
    depth = 0
    in_q: str | None = None
    i = 0
    n = len(cleaned)
    while i < n:
        ch = cleaned[i]
        if in_q:
            cur.append(ch)
            if ch == in_q:
                in_q = None
            i += 1
            continue
        if ch in ("'", '"'):
            in_q = ch
            cur.append(ch)
            i += 1
            continue
        if ch in "([":
            depth += 1
            cur.append(ch)
            i += 1
            continue
        if ch in ")]":
            depth = max(0, depth - 1)
            cur.append(ch)
            i += 1
            continue
        if depth == 0 and (ch in ">+~" or ch.isspace()):
            comp = "".join(cur).strip()
            if comp:
                tokens.append(comp)
                cur = []
            comb = " "
            while i < n and (cleaned[i].isspace() or cleaned[i] in ">+~"):
                if cleaned[i] in ">+~":
                    comb = cleaned[i]
                i += 1
            if tokens and i < n:
                tokens.append(comb)
            continue
        cur.append(ch)
        i += 1
    tail = "".join(cur).strip()
    if tail:
        tokens.append(tail)
    if not tokens or len(tokens) % 2 == 0:
        return None
    return tokens


def _selector_specificity(tokens: list[str]) -> tuple[int, int, int]:
    ids = 0
    cls_attrs = 0
    tags = 0
    for idx in range(0, len(tokens), 2):
        comp = tokens[idx]
        comp_no_not = re.sub(r":where\([^()]*\)", "", comp, flags=re.IGNORECASE)
        for not_m in re.finditer(r":(?:not|is|has)\(([^()]*)\)", comp_no_not, flags=re.IGNORECASE):
            sub_specs = [
                _selector_specificity(sub_toks)
                for sub_s in _split_top_level_csv(not_m.group(1))
                for sub_toks in [_tokenize_complex_selector(sub_s)]
                if sub_toks
            ]
            if sub_specs:
                bi, bc, bt = max(sub_specs)
                ids += bi
                cls_attrs += bc
                tags += bt
        stripped = re.sub(r":(?:not|is|where|has)\([^()]*\)", "", comp_no_not, flags=re.IGNORECASE)
        ids += len(re.findall(r"#[a-zA-Z0-9_-]+", stripped))
        cls_attrs += len(re.findall(r"\.[a-zA-Z0-9_-]+", stripped))
        cls_attrs += len(re.findall(r"\[[^\]]+\]", stripped))
        cls_attrs += len(re.findall(r":[a-zA-Z0-9_-]+", stripped))
        rem = re.sub(r"#[a-zA-Z0-9_-]+|\.[a-zA-Z0-9_-]+|\[[^\]]+\]|:[a-zA-Z0-9_-]+", "", stripped).strip()
        if rem and rem != "*":
            tags += 1
    return (ids, cls_attrs, tags)


def _compound_matches_node(comp: str, node: _DomNode) -> bool:
    work = comp.strip()
    if not work:
        return False
    # Handle :not(...), :is(...), :where(...)
    for m in list(re.finditer(r":(not|is|where)\(([^()]*)\)", work, flags=re.IGNORECASE)):
        fn = m.group(1).lower()
        inner_list = _split_top_level_csv(m.group(2))
        matched_any = any(
            _complex_selector_matches(sub_t, node)
            for s in inner_list
            for sub_t in [_tokenize_complex_selector(s)]
            if sub_t
        )
        if fn == "not" and matched_any:
            return False
        if fn in {"is", "where"} and not matched_any:
            return False
    work = re.sub(r":(?:not|is|where)\([^()]*\)", "", work, flags=re.IGNORECASE)

    if re.search(r":root\b", work, flags=re.IGNORECASE):
        if node.tag != "html":
            return False
        work = re.sub(r":root\b", "", work, flags=re.IGNORECASE)
    if re.search(r":empty\b", work, flags=re.IGNORECASE):
        if any((isinstance(c, _DomNode) or bool(c.strip())) for c in node.children):
            return False
        work = re.sub(r":empty\b", "", work, flags=re.IGNORECASE)
    if re.search(r":first-child\b", work, flags=re.IGNORECASE):
        if node.parent is None:
            return False
        elem_sibs = [c for c in node.parent.children if isinstance(c, _DomNode)]
        if not elem_sibs or elem_sibs[0] is not node:
            return False
        work = re.sub(r":first-child\b", "", work, flags=re.IGNORECASE)
    if re.search(r":last-child\b", work, flags=re.IGNORECASE):
        if node.parent is None:
            return False
        elem_sibs = [c for c in node.parent.children if isinstance(c, _DomNode)]
        if not elem_sibs or elem_sibs[-1] is not node:
            return False
        work = re.sub(r":last-child\b", "", work, flags=re.IGNORECASE)

    # Strip any remaining unknown pseudo-classes safely
    work = re.sub(r":[a-zA-Z0-9_-]+(?:\([^()]*\))?", "", work)

    # Attribute selectors
    for am in re.finditer(r"\[\s*([a-zA-Z0-9_:-]+)\s*(?:([~|^$*]?=)\s*(['\"]?)(.*?)\3)?\s*\]", work):
        ak = am.group(1).lower()
        op = am.group(2)
        av = am.group(4) or ""
        if ak not in node.attrs:
            return False
        actual = node.attrs[ak]
        if op == "=" and actual != av:
            return False
        if op == "~=" and av not in actual.split():
            return False
        if op == "|=" and actual != av and not actual.startswith(av + "-"):
            return False
        if op == "^=" and (not av or not actual.startswith(av)):
            return False
        if op == "$=" and (not av or not actual.endswith(av)):
            return False
        if op == "*=" and (not av or av not in actual):
            return False
    work = re.sub(r"\[[^\]]*\]", "", work)

    for id_m in re.finditer(r"#([a-zA-Z0-9_-]+)", work):
        if node.elem_id != id_m.group(1):
            return False
    for cls_m in re.finditer(r"\.([a-zA-Z0-9_-]+)", work):
        if cls_m.group(1).lower() not in node.classes:
            return False
    tag_rem = re.sub(r"[#.][a-zA-Z0-9_-]+", "", work).strip().lower()
    if tag_rem and tag_rem != "*" and node.tag != tag_rem:
        return False
    return True


def _complex_selector_matches(tokens: list[str], node: _DomNode) -> bool:
    def _match_at(tok_idx: int, cur_node: _DomNode | None) -> bool:
        if cur_node is None or not _compound_matches_node(tokens[tok_idx], cur_node):
            return False
        if tok_idx == 0:
            return True
        comb = tokens[tok_idx - 1]
        prev_idx = tok_idx - 2
        if comb == ">":
            return _match_at(prev_idx, cur_node.parent)
        if comb == " ":
            anc = cur_node.parent
            while anc is not None:
                if _match_at(prev_idx, anc):
                    return True
                anc = anc.parent
            return False
        if cur_node.parent is None:
            return False
        sibs = [c for c in cur_node.parent.children if isinstance(c, _DomNode)]
        pos = next((k for k, s in enumerate(sibs) if s is cur_node), -1)
        if pos <= 0:
            return False
        if comb == "+":
            return _match_at(prev_idx, sibs[pos - 1])
        if comb == "~":
            return any(_match_at(prev_idx, sibs[k]) for k in range(pos - 1, -1, -1))
        return False

    return _match_at(len(tokens) - 1, node)


def _parse_stylesheet_rules(css_text: str, css_dir: Path, start_order: int) -> tuple[list[dict], int]:
    normalized = _unescape_css_text(css_text)
    rules: list[dict] = []
    order = start_order

    def _walk(src: str) -> None:
        nonlocal order
        i = 0
        n = len(src)
        while i < n:
            open_idx = src.find("{", i)
            if open_idx == -1:
                break
            prelude = src[i:open_idx].strip()
            while ";" in prelude:
                _stmt, prelude = prelude.split(";", 1)
                prelude = prelude.strip()
            depth = 1
            j = open_idx + 1
            in_q: str | None = None
            while j < n and depth > 0:
                ch = src[j]
                if in_q:
                    if ch == "\\" and j + 1 < n:
                        j += 2
                        continue
                    if ch == in_q:
                        in_q = None
                else:
                    if ch in ("'", '"'):
                        in_q = ch
                    elif ch == "{":
                        depth += 1
                    elif ch == "}":
                        depth -= 1
                j += 1
            body = src[open_idx + 1 : max(open_idx + 1, j - 1)]
            low_pre = prelude.lower()
            if low_pre.startswith("@"):
                if low_pre.startswith(("@font-face", "@keyframes", "@-webkit-keyframes", "@counter-style")):
                    pass
                elif low_pre.startswith(("@media", "@supports", "@layer", "@container", "@scope")):
                    if not re.search(r"\bprint\b", low_pre) or re.search(r"\b(?:all|screen)\b", low_pre):
                        _walk(body)
            elif prelude:
                decls = _split_css_declarations(body)
                if decls:
                    for raw_sel in _split_top_level_csv(prelude):
                        toks = _tokenize_complex_selector(raw_sel)
                        if toks:
                            order += 1
                            rules.append(
                                {
                                    "tokens": toks,
                                    "specificity": _selector_specificity(toks),
                                    "order": order,
                                    "css_dir": css_dir,
                                    "decls": decls,
                                }
                            )
            i = j

    _walk(normalized)
    return rules, order


_CSS_NAMED_COLORS: dict[str, tuple[int, int, int]] = {
    "black": (0, 0, 0),
    "white": (255, 255, 255),
    "red": (255, 0, 0),
    "darkred": (139, 0, 0),
    "crimson": (220, 20, 60),
    "firebrick": (178, 34, 34),
    "maroon": (128, 0, 0),
    "indianred": (205, 92, 92),
    "lightcoral": (240, 128, 128),
    "salmon": (250, 128, 114),
    "tomato": (255, 99, 71),
    "orangered": (255, 69, 0),
    "coral": (255, 127, 80),
    "darkorange": (255, 140, 0),
    "orange": (255, 165, 0),
    "gold": (255, 215, 0),
    "yellow": (255, 255, 0),
    "lightyellow": (255, 255, 224),
    "khaki": (240, 230, 140),
    "olive": (128, 128, 0),
    "green": (0, 128, 0),
    "darkgreen": (0, 100, 0),
    "forestgreen": (34, 139, 34),
    "seagreen": (46, 139, 87),
    "mediumseagreen": (60, 179, 113),
    "limegreen": (50, 205, 50),
    "lime": (0, 255, 0),
    "lightgreen": (144, 238, 144),
    "teal": (0, 128, 128),
    "darkcyan": (0, 139, 139),
    "cyan": (0, 255, 255),
    "aqua": (0, 255, 255),
    "lightcyan": (224, 255, 255),
    "turquoise": (64, 224, 208),
    "steelblue": (70, 130, 180),
    "dodgerblue": (30, 144, 255),
    "deepskyblue": (0, 191, 255),
    "skyblue": (135, 206, 235),
    "lightblue": (173, 216, 230),
    "royalblue": (65, 105, 225),
    "blue": (0, 0, 255),
    "mediumblue": (0, 0, 205),
    "darkblue": (0, 0, 139),
    "navy": (0, 0, 128),
    "midnightblue": (25, 25, 112),
    "indigo": (75, 0, 130),
    "purple": (128, 0, 128),
    "rebeccapurple": (102, 51, 153),
    "blueviolet": (138, 43, 226),
    "slateblue": (106, 90, 205),
    "darkslateblue": (72, 61, 139),
    "violet": (238, 130, 238),
    "magenta": (255, 0, 255),
    "fuchsia": (255, 0, 255),
    "deeppink": (255, 20, 147),
    "hotpink": (255, 105, 180),
    "pink": (255, 192, 203),
    "brown": (165, 42, 42),
    "saddlebrown": (139, 69, 19),
    "sienna": (160, 82, 45),
    "chocolate": (210, 105, 30),
    "tan": (210, 180, 140),
    "wheat": (245, 222, 179),
    "beige": (245, 245, 220),
    "ivory": (255, 255, 240),
    "whitesmoke": (245, 245, 245),
    "aliceblue": (240, 248, 255),
    "ghostwhite": (248, 248, 255),
    "snow": (255, 250, 250),
    "silver": (192, 192, 192),
    "lightgray": (211, 211, 211),
    "lightgrey": (211, 211, 211),
    "gray": (128, 128, 128),
    "grey": (128, 128, 128),
    "darkgray": (169, 169, 169),
    "darkgrey": (169, 169, 169),
    "dimgray": (105, 105, 105),
    "dimgrey": (105, 105, 105),
    "slategray": (112, 128, 144),
    "slategrey": (112, 128, 144),
    "lightslategray": (119, 136, 153),
    "lightslategrey": (119, 136, 153),
    "darkslategray": (47, 79, 79),
    "darkslategrey": (47, 79, 79),
}

_INLINE_DEFAULT_TAGS = frozenset(
    {"span", "a", "strong", "b", "em", "i", "u", "small", "sub", "sup", "code", "label", "abbr", "cite", "q", "mark", "time"}
)


def _format_rgb(rgb: tuple[int, int, int]) -> str:
    return f"rgb({rgb[0]},{rgb[1]},{rgb[2]})"


def _blend_rgba(fg: tuple[int, int, int], alpha: float, bg: tuple[int, int, int]) -> tuple[int, int, int]:
    a = max(0.0, min(1.0, alpha))
    return (
        max(0, min(255, round(fg[0] * a + bg[0] * (1.0 - a)))),
        max(0, min(255, round(fg[1] * a + bg[1] * (1.0 - a)))),
        max(0, min(255, round(fg[2] * a + bg[2] * (1.0 - a)))),
    )


def _resolve_css_vars(raw_val: str, custom_props: dict[str, str], depth: int = 0) -> str:
    if "var(" not in raw_val or depth > 6:
        return raw_val

    def _repl(m: re.Match[str]) -> str:
        inner = m.group(1).strip()
        parts = _split_top_level_csv(inner)
        if not parts:
            return ""
        vname = parts[0].strip()
        fallback = ",".join(parts[1:]).strip() if len(parts) > 1 else ""
        if vname in custom_props:
            return _resolve_css_vars(custom_props[vname], custom_props, depth + 1)
        if fallback:
            return _resolve_css_vars(fallback, custom_props, depth + 1)
        return ""

    return re.sub(r"var\(([^()]*)\)", _repl, raw_val)


def _parse_css_color_value(
    raw: str,
    *,
    bg_rgb: tuple[int, int, int] = (248, 250, 252),
) -> tuple[int, int, int] | str | None:
    """Return (r, g, b), 'transparent', or None if not a recognized CSS color."""
    import colorsys

    s = (raw or "").strip().lower()
    if not s or s in {"none", "initial", "unset"}:
        return "transparent"
    if s == "transparent":
        return "transparent"
    if s == "currentcolor":
        return None
    if s in _CSS_NAMED_COLORS:
        return _CSS_NAMED_COLORS[s]
    if s.startswith("#"):
        hex_part = s[1:]
        if re.fullmatch(r"[0-9a-f]{3}", hex_part):
            return tuple(int(c * 2, 16) for c in hex_part)  # type: ignore[return-value]
        if re.fullmatch(r"[0-9a-f]{4}", hex_part):
            r, g, b, a = (int(c * 2, 16) for c in hex_part)
            if a < 13:
                return "transparent"
            return _blend_rgba((r, g, b), a / 255.0, bg_rgb)
        if re.fullmatch(r"[0-9a-f]{6}", hex_part):
            return (int(hex_part[0:2], 16), int(hex_part[2:4], 16), int(hex_part[4:6], 16))
        if re.fullmatch(r"[0-9a-f]{8}", hex_part):
            r = int(hex_part[0:2], 16)
            g = int(hex_part[2:4], 16)
            b = int(hex_part[4:6], 16)
            a = int(hex_part[6:8], 16)
            if a < 13:
                return "transparent"
            return _blend_rgba((r, g, b), a / 255.0, bg_rgb)
        return None

    m_rgb = re.fullmatch(r"rgba?\(([^()]+)\)", s)
    if m_rgb:
        inner = m_rgb.group(1).strip()
        alpha = 1.0
        if "/" in inner:
            c_part, a_part = inner.split("/", 1)
            toks = [t for t in re.split(r"[\s,]+", c_part.strip()) if t]
            a_str = a_part.strip()
            alpha = float(a_str[:-1]) / 100.0 if a_str.endswith("%") else float(a_str)
        else:
            toks = [t for t in re.split(r"[\s,]+", inner) if t]
            if len(toks) == 4:
                a_str = toks.pop()
                alpha = float(a_str[:-1]) / 100.0 if a_str.endswith("%") else float(a_str)
        if len(toks) != 3:
            return None
        try:
            chans = []
            for t in toks:
                if t.endswith("%"):
                    chans.append(max(0, min(255, round(float(t[:-1]) * 2.55))))
                else:
                    chans.append(max(0, min(255, round(float(t)))))
        except ValueError:
            return None
        if alpha < 0.05:
            return "transparent"
        rgb_t = (chans[0], chans[1], chans[2])
        return _blend_rgba(rgb_t, alpha, bg_rgb) if alpha < 0.999 else rgb_t

    m_hsl = re.fullmatch(r"hsla?\(([^()]+)\)", s)
    if m_hsl:
        inner = m_hsl.group(1).strip()
        alpha = 1.0
        if "/" in inner:
            c_part, a_part = inner.split("/", 1)
            toks = [t for t in re.split(r"[\s,]+", c_part.strip()) if t]
            a_str = a_part.strip()
            alpha = float(a_str[:-1]) / 100.0 if a_str.endswith("%") else float(a_str)
        else:
            toks = [t for t in re.split(r"[\s,]+", inner) if t]
            if len(toks) == 4:
                a_str = toks.pop()
                alpha = float(a_str[:-1]) / 100.0 if a_str.endswith("%") else float(a_str)
        if len(toks) != 3 or not toks[1].endswith("%") or not toks[2].endswith("%"):
            return None
        try:
            deg_s = re.sub(r"deg$", "", toks[0])
            h = (float(deg_s) % 360.0) / 360.0
            sat = max(0.0, min(1.0, float(toks[1][:-1]) / 100.0))
            lum = max(0.0, min(1.0, float(toks[2][:-1]) / 100.0))
        except ValueError:
            return None
        if alpha < 0.05:
            return "transparent"
        rf, gf, bf = colorsys.hls_to_rgb(h, lum, sat)
        rgb_t = (round(rf * 255), round(gf * 255), round(bf * 255))
        return _blend_rgba(rgb_t, alpha, bg_rgb) if alpha < 0.999 else rgb_t
    return None


def _extract_color_from_shorthand(val: str, *, bg_rgb: tuple[int, int, int]) -> tuple[int, int, int] | str | None:
    stripped = re.sub(r"url\([^()]*\)", " ", val, flags=re.IGNORECASE)
    stripped = re.sub(r"(?:repeating-)?(?:linear|radial|conic)-gradient\([^()]*\)", " ", stripped, flags=re.IGNORECASE)
    for fn_m in re.finditer(r"(?:rgba?|hsla?)\([^()]+\)", stripped, flags=re.IGNORECASE):
        parsed = _parse_css_color_value(fn_m.group(0), bg_rgb=bg_rgb)
        if parsed is not None:
            return parsed
    rem = re.sub(r"(?:rgba?|hsla?)\([^()]+\)", " ", stripped, flags=re.IGNORECASE)
    for tok in rem.split():
        clean_tok = tok.strip(",/")
        if clean_tok.lower() == "none":
            continue
        parsed = _parse_css_color_value(clean_tok, bg_rgb=bg_rgb)
        if parsed is not None:
            return parsed
    if val.strip().lower() in {"none", "transparent"}:
        return "transparent"
    return None


def _parse_css_length_px(
    raw: str | None,
    *,
    ref_px: float | None = None,
    font_px: float = 24.0,
    root_font_px: float = 24.0,
) -> tuple[float | None, bool]:
    """Return (resolved_px, is_unresolvable_non_auto)."""
    if raw is None:
        return None, False
    s = raw.strip().lower()
    if not s or s in {"auto", "none", "initial", "unset", "normal"}:
        return None, False
    if s == "0":
        return 0.0, False
    m = re.fullmatch(r"([+-]?(?:\d+(?:\.\d+)?|\.\d+))(px|pt|rem|em|%)?", s)
    if not m:
        return None, True
    num = float(m.group(1))
    unit = m.group(2) or "px"
    if unit == "px":
        return num, False
    if unit == "pt":
        return num * (4.0 / 3.0), False
    if unit == "rem":
        return num * root_font_px, False
    if unit == "em":
        return num * font_px, False
    if unit == "%":
        if ref_px is None:
            return None, True
        return num * ref_px / 100.0, False
    return None, True


def _parse_padding_shorthand(
    val: str,
    *,
    font_px: float,
    root_font_px: float,
) -> tuple[float, float, float, float] | None:
    toks = [t for t in val.split() if t]
    if not (1 <= len(toks) <= 4):
        return None
    vals: list[float] = []
    for t in toks:
        px, bad = _parse_css_length_px(t, ref_px=1600.0, font_px=font_px, root_font_px=root_font_px)
        if bad or px is None:
            return None
        vals.append(max(0.0, px))
    if len(vals) == 1:
        return (vals[0], vals[0], vals[0], vals[0])
    if len(vals) == 2:
        return (vals[0], vals[1], vals[0], vals[1])
    if len(vals) == 3:
        return (vals[0], vals[1], vals[2], vals[1])
    return (vals[0], vals[1], vals[2], vals[3])


def _compute_dom_styles(
    root: _DomNode,
    stylesheets: list[tuple[Path, str]],
    slide_dir: Path,
    deck: Path,
) -> dict[int, dict]:
    all_rules: list[dict] = []
    order = 0
    for css_dir, css_text in stylesheets:
        parsed_rules, order = _parse_stylesheet_rules(css_text, css_dir, order)
        all_rules.extend(parsed_rules)

    computed: dict[int, dict] = {}
    img_slots = ("background-image", "mask-image", "border-image-source", "list-style-image", "content")
    tracked_props = {
        "display",
        "visibility",
        "opacity",
        "position",
        "left",
        "top",
        "right",
        "bottom",
        "width",
        "height",
        "background-color",
        "background-gradient",
        "color",
        "font-size",
        "font-weight",
        "text-align",
        "padding",
        "padding-top",
        "padding-right",
        "padding-bottom",
        "padding-left",
        "margin",
        "margin-top",
        "border-color",
        "border-width",
        "border-style",
        "border-radius",
        "flex-direction",
        "justify-content",
        "align-items",
        "float",
        "transform",
        "column-count",
        *img_slots,
    }
    heading_default_px = {"h1": 44.0, "h2": 32.0, "h3": 26.0, "h4": 22.0, "h5": 19.0, "h6": 17.0}
    bold_default_tags = frozenset({"h1", "h2", "h3", "h4", "h5", "h6", "strong", "b", "th"})
    root_font_px = 24.0

    def _visit(
        node: _DomNode,
        *,
        inherited_visibility: str,
        inherited_color: tuple[int, int, int],
        inherited_color_explicit: bool,
        inherited_font_px: float,
        inherited_bold: bool,
        inherited_align: str,
        ancestor_bg_rgb: tuple[int, int, int],
        inherited_vars: dict[str, str],
    ) -> None:
        nonlocal root_font_px
        props: dict[str, tuple[tuple, str, Path]] = {}
        custom_vars_prio: dict[str, tuple[tuple, str]] = {}
        if "hidden" in node.attrs:
            props["display"] = ((0, -1, (0, 0, 0), -1), "none", slide_dir)
        if "bgcolor" in node.attrs and node.attrs["bgcolor"].strip():
            props["background-color"] = ((0, -1, (0, 0, 0), 0), node.attrs["bgcolor"].strip(), slide_dir)
        if "background" in node.attrs and node.attrs["background"].strip():
            bg_attr = node.attrs["background"].strip()
            props["background-image"] = ((0, -1, (0, 0, 0), 0), f'url("{bg_attr}")', slide_dir)

        def _apply_decls(
            decls: list[tuple[str, str, bool]],
            *,
            is_inline: int,
            spec: tuple[int, int, int],
            base_order: int,
            cdir: Path,
        ) -> None:
            for d_idx, (prop, val, is_imp) in enumerate(decls):
                prio = (1 if is_imp else 0, is_inline, spec, base_order * 1000 + d_idx)
                if prop.startswith("--"):
                    prev_v = custom_vars_prio.get(prop)
                    if prev_v is None or prio >= prev_v[0]:
                        custom_vars_prio[prop] = (prio, val)
                    continue
                targets: list[tuple[str, str]] = []
                low_val = val.lower()
                if prop == "background":
                    targets.append(("background-image", val if "url(" in low_val else "none"))
                    targets.append(("background-gradient", val if "gradient(" in low_val else "none"))
                    targets.append(("background-color", f"__shorthand__:{val}"))
                elif prop == "background-image":
                    targets.append(("background-image", val if "url(" in low_val else "none"))
                    targets.append(("background-gradient", val if "gradient(" in low_val else "none"))
                elif prop == "border":
                    targets.append(("border-color", f"__shorthand__:{val}"))
                    targets.append(("border-width", val))
                    targets.append(("border-style", val))
                elif prop == "mask" or prop == "-webkit-mask":
                    targets.append(("mask-image", val if "url(" in low_val else "none"))
                elif prop == "-webkit-mask-image":
                    targets.append(("mask-image", val))
                elif prop == "border-image":
                    targets.append(("border-image-source", val if "url(" in low_val else "none"))
                elif prop == "list-style":
                    targets.append(("list-style-image", val if "url(" in low_val else "none"))
                elif prop in tracked_props:
                    targets.append((prop, val))
                for t_prop, t_val in targets:
                    prev = props.get(t_prop)
                    if prev is None or prio >= prev[0]:
                        props[t_prop] = (prio, t_val, cdir)

        for rule in all_rules:
            if _complex_selector_matches(rule["tokens"], node):
                _apply_decls(
                    rule["decls"],
                    is_inline=0,
                    spec=rule["specificity"],
                    base_order=rule["order"],
                    cdir=rule["css_dir"],
                )

        raw_style = node.attrs.get("style", "")
        if raw_style.strip():
            order_inline = order + 100_000
            _apply_decls(
                _split_css_declarations(raw_style),
                is_inline=1,
                spec=(0, 0, 0),
                base_order=order_inline,
                cdir=slide_dir,
            )

        cur_vars = dict(inherited_vars)
        for vk, (_vp, vv) in custom_vars_prio.items():
            cur_vars[vk] = vv

        def _prop_str(name: str) -> str | None:
            if name not in props:
                return None
            return _resolve_css_vars(props[name][1], cur_vars).strip()

        default_disp = (
            "table"
            if node.tag == "table"
            else "table-row"
            if node.tag == "tr"
            else "table-cell"
            if node.tag in {"td", "th"}
            else "inline-block"
            if node.tag == "img"
            else "inline"
            if node.tag in _INLINE_DEFAULT_TAGS
            else "block"
        )
        disp_raw = _prop_str("display")
        disp_val = disp_raw.lower() if disp_raw else default_disp

        vis_raw = _prop_str("visibility")
        if vis_raw:
            vis_low = vis_raw.lower()
            vis_val = inherited_visibility if vis_low in {"inherit", "unset"} else vis_low
        else:
            vis_val = inherited_visibility

        op_raw = _prop_str("opacity")
        opacity_zero = False
        if op_raw:
            try:
                opacity_zero = float(op_raw) <= 0.01
            except ValueError:
                pass
        if opacity_zero:
            vis_val = "hidden"

        fs_raw = _prop_str("font-size")
        if fs_raw:
            parsed_fs, _bad_fs = _parse_css_length_px(
                fs_raw, ref_px=inherited_font_px, font_px=inherited_font_px, root_font_px=root_font_px
            )
            font_px = max(8.0, parsed_fs) if parsed_fs is not None else inherited_font_px
        elif node.tag in heading_default_px:
            font_px = heading_default_px[node.tag]
        else:
            font_px = inherited_font_px
        if node.tag == "html" and fs_raw:
            root_font_px = font_px

        fw_raw = (_prop_str("font-weight") or "").lower()
        if fw_raw in {"bold", "bolder"}:
            bold_val = True
        elif fw_raw in {"normal", "lighter"}:
            bold_val = False
        elif re.fullmatch(r"\d+", fw_raw):
            bold_val = int(fw_raw) >= 600
        elif node.tag in bold_default_tags:
            bold_val = True
        else:
            bold_val = inherited_bold

        ta_raw = (_prop_str("text-align") or "").lower()
        if ta_raw in {"left", "center", "right"}:
            align_val = ta_raw
        elif ta_raw == "start":
            align_val = "left"
        elif ta_raw == "end":
            align_val = "right"
        elif node.tag == "th" and not ta_raw:
            align_val = "left"
        else:
            align_val = inherited_align

        bg_raw = _prop_str("background-color")
        own_bg_rgb: tuple[int, int, int] | None = None
        if bg_raw:
            if bg_raw.startswith("__shorthand__:"):
                sh_parsed = _extract_color_from_shorthand(bg_raw[len("__shorthand__:") :], bg_rgb=ancestor_bg_rgb)
                if isinstance(sh_parsed, tuple):
                    own_bg_rgb = sh_parsed
            else:
                c_parsed = _parse_css_color_value(bg_raw, bg_rgb=ancestor_bg_rgb)
                if isinstance(c_parsed, tuple):
                    own_bg_rgb = c_parsed
        eff_bg_rgb = own_bg_rgb if own_bg_rgb is not None else ancestor_bg_rgb

        grad_raw = _prop_str("background-gradient")
        has_gradient = bool(grad_raw and grad_raw.lower() != "none" and "gradient(" in grad_raw.lower())

        col_raw = _prop_str("color")
        color_rgb = inherited_color
        color_explicit = inherited_color_explicit
        own_color_explicit = False
        if col_raw and col_raw.lower() not in {"inherit", "currentcolor"}:
            parsed_col = _parse_css_color_value(col_raw, bg_rgb=eff_bg_rgb)
            if isinstance(parsed_col, tuple):
                color_rgb = parsed_col
                color_explicit = True
                own_color_explicit = True

        border_rgb: tuple[int, int, int] | None = None
        border_width_px = 0.0
        bstyle_raw = (_prop_str("border-style") or "").lower()
        if "none" not in bstyle_raw and "hidden" not in bstyle_raw:
            bc_raw = _prop_str("border-color")
            if bc_raw:
                if bc_raw.startswith("__shorthand__:"):
                    sh_b = bc_raw[len("__shorthand__:") :]
                    if not re.search(r"\b(?:none|hidden)\b", sh_b, flags=re.IGNORECASE):
                        bc_p = _extract_color_from_shorthand(sh_b, bg_rgb=eff_bg_rgb)
                        if isinstance(bc_p, tuple):
                            border_rgb = bc_p
                            for tok in sh_b.split():
                                bw_p, bw_bad = _parse_css_length_px(tok, font_px=font_px, root_font_px=root_font_px)
                                if not bw_bad and bw_p is not None and bw_p > 0:
                                    border_width_px = bw_p
                                    break
                            if border_width_px == 0.0:
                                border_width_px = 1.0
                else:
                    bc_p = _parse_css_color_value(bc_raw, bg_rgb=eff_bg_rgb)
                    if isinstance(bc_p, tuple):
                        border_rgb = bc_p
                        bw_raw = _prop_str("border-width")
                        bw_p, _ = _parse_css_length_px(bw_raw, font_px=font_px, root_font_px=root_font_px)
                        border_width_px = bw_p if (bw_p is not None and bw_p > 0) else 1.0

        br_raw = _prop_str("border-radius")
        br_px = 0.0
        if br_raw:
            first_br = br_raw.split()[0]
            br_p, _ = _parse_css_length_px(first_br, ref_px=100.0, font_px=font_px, root_font_px=root_font_px)
            if br_p is not None and br_p > 0:
                br_px = br_p

        pad_tuple = (0.0, 0.0, 0.0, 0.0)
        pad_sh = _prop_str("padding")
        if pad_sh:
            parsed_pad = _parse_padding_shorthand(pad_sh, font_px=font_px, root_font_px=root_font_px)
            if parsed_pad is not None:
                pad_tuple = parsed_pad
        pt, pr, pb, pl = pad_tuple
        for side_name, idx_s in (("padding-top", 0), ("padding-right", 1), ("padding-bottom", 2), ("padding-left", 3)):
            s_raw = _prop_str(side_name)
            if s_raw:
                sp_px, sp_bad = _parse_css_length_px(s_raw, ref_px=1600.0, font_px=font_px, root_font_px=root_font_px)
                if not sp_bad and sp_px is not None:
                    vals_l = [pt, pr, pb, pl]
                    vals_l[idx_s] = max(0.0, sp_px)
                    pt, pr, pb, pl = vals_l[0], vals_l[1], vals_l[2], vals_l[3]

        mt_px = 0.0
        m_sh = _prop_str("margin")
        if m_sh:
            first_m = m_sh.split()[0] if m_sh.split() else ""
            mp_v, mp_bad = _parse_css_length_px(first_m, ref_px=1600.0, font_px=font_px, root_font_px=root_font_px)
            if not mp_bad and mp_v is not None and mp_v > 0:
                mt_px = mp_v
        mt_raw = _prop_str("margin-top")
        if mt_raw:
            mt_v, mt_bad = _parse_css_length_px(mt_raw, ref_px=1600.0, font_px=font_px, root_font_px=root_font_px)
            if not mt_bad and mt_v is not None:
                mt_px = max(0.0, mt_v)

        pos_val = (_prop_str("position") or "static").lower()
        flex_dir = (_prop_str("flex-direction") or "row").lower()
        justify_val = (_prop_str("justify-content") or "flex-start").lower()
        align_items_val = (_prop_str("align-items") or "stretch").lower()
        float_val = (_prop_str("float") or "none").lower()
        transform_val = (_prop_str("transform") or "none").lower()
        col_count_raw = (_prop_str("column-count") or "auto").lower()

        elem_images: list[dict] = []
        if disp_val != "none" and vis_val != "hidden":
            for slot in img_slots:
                if slot in props:
                    _p, sval, sdir = props[slot]
                    resolved_sval = _resolve_css_vars(sval, cur_vars)
                    if resolved_sval.strip().lower() != "none":
                        elem_images.extend(_urls_to_image_items(resolved_sval, deck=deck, css_dir=sdir))

        computed[id(node)] = {
            "display": disp_val,
            "visibility": vis_val,
            "images": elem_images,
            "bg_rgb": own_bg_rgb,
            "effective_bg_rgb": eff_bg_rgb,
            "has_gradient": has_gradient,
            "color_rgb": color_rgb,
            "color_explicit": color_explicit,
            "own_color_explicit": own_color_explicit,
            "font_px": font_px,
            "bold": bold_val,
            "text_align": align_val,
            "border_rgb": border_rgb,
            "border_width_px": border_width_px,
            "border_radius_px": br_px,
            "padding_px": (pt, pr, pb, pl),
            "margin_top_px": mt_px,
            "position": pos_val,
            "left_raw": _prop_str("left"),
            "top_raw": _prop_str("top"),
            "right_raw": _prop_str("right"),
            "bottom_raw": _prop_str("bottom"),
            "width_raw": _prop_str("width") or node.attrs.get("width"),
            "height_raw": _prop_str("height") or node.attrs.get("height"),
            "flex_direction": flex_dir,
            "justify_content": justify_val,
            "align_items": align_items_val,
            "float": float_val,
            "transform": transform_val,
            "column_count": col_count_raw,
        }
        if disp_val == "none":
            return
        for ch in node.children:
            if isinstance(ch, _DomNode):
                _visit(
                    ch,
                    inherited_visibility=vis_val,
                    inherited_color=color_rgb,
                    inherited_color_explicit=color_explicit,
                    inherited_font_px=font_px,
                    inherited_bold=bold_val,
                    inherited_align=align_val,
                    ancestor_bg_rgb=eff_bg_rgb,
                    inherited_vars=cur_vars,
                )

    _visit(
        root,
        inherited_visibility="visible",
        inherited_color=(15, 23, 42),
        inherited_color_explicit=False,
        inherited_font_px=24.0,
        inherited_bold=False,
        inherited_align="left",
        ancestor_bg_rgb=(248, 250, 252),
        inherited_vars={},
    )
    return computed


class _LegacySlideSanitizerAndExtractor(HTMLParser):
    """Sanitize legacy HTML slide for sandboxed srcdoc and build DOM for CSS-aware PPTX extraction."""

    _VOID_TAGS = frozenset(
        {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}
    )
    _DROP_SUBTREE_TAGS = frozenset(
        {"script", "iframe", "object", "embed", "applet", "base", "meta", "video", "audio", "portal", "noscript"}
    )
    _URL_BEARING_ATTRS = frozenset(
        {
            "src",
            "href",
            "xlink:href",
            "srcset",
            "imagesrcset",
            "poster",
            "background",
            "data",
            "action",
            "formaction",
            "ping",
            "cite",
            "manifest",
            "archive",
            "codebase",
            "dynsrc",
            "lowsrc",
        }
    )
    _HEADING_TAGS = frozenset({"h1", "h2", "h3", "h4", "h5", "h6"})
    _BLOCK_TEXT_TAGS = frozenset({"p", "li", "blockquote", "figcaption", "dt", "dd"})

    def __init__(self, *, deck: Path, slide_dir: Path, captured: dict[str, bytes]):
        super().__init__(convert_charrefs=False)
        self.deck = deck
        self.slide_dir = slide_dir
        self.captured = captured
        self.out: list[str] = []
        self._drop_depth = 0
        self._in_style = False
        self._style_buf: list[str] = []
        self._in_script = False
        self._script_buf: list[str] = []
        self.dynamic_chart_reasons: list[str] = []
        self.css_stylesheets: list[tuple[Path, str]] = []

        self.dom_html = _DomNode("html", {}, None)
        self.dom_body = _DomNode("body", {}, self.dom_html)
        self.dom_html.children.append(self.dom_body)
        self._dom_stack: list[_DomNode] = [self.dom_html, self.dom_body]
        # Map id(_DomNode) -> intrinsic image item from <img src/srcset> or <input type=image>
        self.intrinsic_images: dict[int, dict] = {}

    def handle_decl(self, decl: str) -> None:
        if decl.lower().startswith("doctype html"):
            self.out.append("<!DOCTYPE html>")

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if self._drop_depth > 0:
            if t not in self._VOID_TAGS:
                self._drop_depth += 1
            return
        if t in {"video", "audio", "object", "embed", "applet", "portal"}:
            raise ValueError(f"静态 HTML 页面包含不支持的外联或多媒体标签 <{t}>")
        if t in self._DROP_SUBTREE_TAGS:
            if t == "meta":
                attr_dict = {k.lower(): (v or "") for k, v in attrs}
                if "http-equiv" in attr_dict:
                    return
                if "charset" in attr_dict:
                    self.out.append('<meta charset="utf-8" />')
                return
            if t == "script":
                script_attrs = {k.lower(): (v or "") for k, v in attrs}
                src_v = script_attrs.get("src", "").strip()
                if src_v and re.search(
                    r"(?:echarts|chart(?:\.min|\.umd)?\.js|d3(?:\.v\d+|\.min)?\.js|plotly|highcharts|apexcharts|mermaid|vega|g2)",
                    src_v,
                    flags=re.IGNORECASE,
                ):
                    reason = f"<script src={Path(src_v).name or src_v}>"
                    if reason not in self.dynamic_chart_reasons:
                        self.dynamic_chart_reasons.append(reason)
                self._in_script = True
                self._script_buf = []
                self._drop_depth = 1
                return
            if t not in self._VOID_TAGS:
                self._drop_depth = 1
            return

        raw_attr_map = {k.lower(): (v if v is not None else "") for k, v in attrs}
        if t == "link":
            rel_tokens = {tok.lower() for tok in raw_attr_map.get("rel", "").split()}
            href = raw_attr_map.get("href", "").strip()
            if "stylesheet" in rel_tokens and href:
                css_file = _resolve_local_ref(self.deck, self.slide_dir, href, kind="stylesheet link")
                rel_key = css_file.relative_to(self.deck).as_posix()
                css_bytes = self.captured.get(rel_key)
                if css_bytes is None:
                    css_bytes = css_file.read_bytes()
                    self.captured[rel_key] = css_bytes
                css_str = css_bytes.decode("utf-8-sig")
                inlined = _inline_css_urls(
                    css_str,
                    deck=self.deck,
                    css_dir=css_file.parent,
                    captured=self.captured,
                )
                self.css_stylesheets.append((css_file.parent, css_str))
                safe_css = inlined.replace("</style", "<\\/style")
                self.out.append(f"<style>{safe_css}</style>")
            elif href:
                _resolve_local_ref(self.deck, self.slide_dir, href, kind="link href")
            return

        if t == "style":
            self._in_style = True
            self._style_buf = []
            self.out.append("<style>")
            return

        if t == "head":
            self.out.append("<head>")
            return

        if t == "html":
            self.dom_html.attrs.update(raw_attr_map)
            self.dom_html.classes = {tok for tok in raw_attr_map.get("class", "").lower().split() if tok}
            self.dom_html.elem_id = raw_attr_map.get("id", "").strip()
            node = self.dom_html
        elif t == "body":
            self.dom_body.attrs.update(raw_attr_map)
            self.dom_body.classes = {tok for tok in raw_attr_map.get("class", "").lower().split() if tok}
            self.dom_body.elem_id = raw_attr_map.get("id", "").strip()
            node = self.dom_body
        else:
            parent_node = self._dom_stack[-1]
            node = _DomNode(t, dict(raw_attr_map), parent_node)
            parent_node.children.append(node)
            if t not in self._VOID_TAGS:
                self._dom_stack.append(node)

        cleaned_attrs: list[str] = []
        for raw_k, raw_v in attrs:
            kl = raw_k.lower()
            if kl.startswith("on") or kl in {"srcdoc", "ping"}:
                continue
            val = raw_v or ""
            if kl in {"srcset", "imagesrcset"}:
                rewritten_candidates: list[str] = []
                for entry in val.split(","):
                    parts = entry.strip().split()
                    if not parts:
                        continue
                    url_part = parts[0]
                    desc_part = " ".join(parts[1:])
                    low_u = url_part.lower()
                    if any(low_u.startswith(p) for p in _SAFE_DATA_IMAGE_PREFIXES):
                        uri_val = url_part
                        if t == "img" and "src" not in raw_attr_map and not rewritten_candidates:
                            self.intrinsic_images[id(node)] = _decode_data_uri_image_item(uri_val)
                    else:
                        img_file = _resolve_local_ref(self.deck, self.slide_dir, url_part, kind=f"{t} {kl}")
                        rel_key = img_file.relative_to(self.deck).as_posix()
                        img_bytes = self.captured.get(rel_key)
                        if img_bytes is None:
                            img_bytes = img_file.read_bytes()
                            self.captured[rel_key] = img_bytes
                        if t == "img" and "src" not in raw_attr_map and not rewritten_candidates and _is_image_asset_path(img_file):
                            self.intrinsic_images[id(node)] = {"kind": "file", "path": img_file}
                        uri_val = _data_uri_for_file(img_file, img_bytes)
                    rewritten_candidates.append(f"{uri_val} {desc_part}".strip())
                if rewritten_candidates:
                    cleaned_attrs.append(f'{raw_k}="{html.escape(", ".join(rewritten_candidates), quote=True)}"')
                continue
            if t == "img" and kl == "src":
                low_v = val.strip().lower()
                if any(low_v.startswith(p) for p in _SAFE_DATA_IMAGE_PREFIXES):
                    clean_uri = val.strip()
                    self.intrinsic_images[id(node)] = _decode_data_uri_image_item(clean_uri)
                    cleaned_attrs.append(f'src="{html.escape(clean_uri, quote=True)}"')
                else:
                    img_file = _resolve_local_ref(self.deck, self.slide_dir, val, kind="img src")
                    rel_key = img_file.relative_to(self.deck).as_posix()
                    img_bytes = self.captured.get(rel_key)
                    if img_bytes is None:
                        img_bytes = img_file.read_bytes()
                        self.captured[rel_key] = img_bytes
                    if _is_image_asset_path(img_file):
                        self.intrinsic_images[id(node)] = {"kind": "file", "path": img_file}
                    cleaned_attrs.append(f'src="{_data_uri_for_file(img_file, img_bytes)}"')
                continue
            if kl == "style":
                val = _inline_css_urls(
                    val, deck=self.deck, css_dir=self.slide_dir, captured=self.captured
                )
            elif kl in self._URL_BEARING_ATTRS:
                low_v = val.strip().lower()
                if low_v and not low_v.startswith("#"):
                    if t == "a" and kl == "href" and low_v.startswith(("http://", "https://", "mailto:")):
                        pass
                    elif any(low_v.startswith(p) for p in _SAFE_DATA_IMAGE_PREFIXES):
                        if t == "input" and kl == "src" and raw_attr_map.get("type", "").lower() == "image":
                            self.intrinsic_images[id(node)] = _decode_data_uri_image_item(val.strip())
                    else:
                        asset_p = _resolve_local_ref(self.deck, self.slide_dir, val, kind=f"{t} {kl}")
                        rel_key = asset_p.relative_to(self.deck).as_posix()
                        a_bytes = self.captured.get(rel_key)
                        if a_bytes is None:
                            a_bytes = asset_p.read_bytes()
                            self.captured[rel_key] = a_bytes
                        if t == "input" and kl == "src" and raw_attr_map.get("type", "").lower() == "image" and _is_image_asset_path(asset_p):
                            self.intrinsic_images[id(node)] = {"kind": "file", "path": asset_p}
                        val = _data_uri_for_file(asset_p, a_bytes)
            cleaned_attrs.append(f'{raw_k}="{html.escape(val, quote=True)}"')

        attr_str = (" " + " ".join(cleaned_attrs)) if cleaned_attrs else ""
        if t in self._VOID_TAGS:
            self.out.append(f"<{t}{attr_str} />")
        else:
            self.out.append(f"<{t}{attr_str}>")

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in self._VOID_TAGS:
            self.handle_starttag(tag, attrs)
        else:
            self.handle_starttag(tag, attrs)
            self.handle_endtag(tag)

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if self._drop_depth > 0:
            if t not in self._VOID_TAGS:
                self._drop_depth -= 1
                if self._drop_depth == 0 and self._in_script:
                    script_src = "".join(self._script_buf)
                    if re.search(
                        r"(?:\b(?:echarts|chartjs|plotly|highcharts|apexcharts|mermaid|vega|vegaEmbed|d3)\b"
                        r"|\.setOption\s*\("
                        r"|\bgetContext\s*\("
                        r"|\bnew\s+Chart\s*\("
                        r"|\bChart\.register\b"
                        r"|\bcreateElement\s*\(\s*['\"]canvas['\"]"
                        r"|\bcreateElementNS\s*\([^\n]*svg)",
                        script_src,
                        flags=re.IGNORECASE,
                    ):
                        if "<script 动态图表>" not in self.dynamic_chart_reasons:
                            self.dynamic_chart_reasons.append("<script 动态图表>")
                    self._in_script = False
                    self._script_buf = []
            return
        if t in {"link", "meta"} or t in self._VOID_TAGS:
            return
        if t == "head":
            self.out.append("</head>")
            return
        if t == "style" and self._in_style:
            self._in_style = False
            raw_style_block = "".join(self._style_buf)
            inlined = _inline_css_urls(
                raw_style_block,
                deck=self.deck,
                css_dir=self.slide_dir,
                captured=self.captured,
            )
            self.css_stylesheets.append((self.slide_dir, raw_style_block))
            self.out.append(inlined.replace("</style", "<\\/style") + "</style>")
            self._style_buf = []
            return
        if t not in {"html", "body"}:
            for k in range(len(self._dom_stack) - 1, 1, -1):
                if self._dom_stack[k].tag == t:
                    del self._dom_stack[k:]
                    break
        self.out.append(f"</{t}>")

    def handle_data(self, data: str) -> None:
        if self._drop_depth > 0:
            if self._in_script and self._drop_depth == 1:
                self._script_buf.append(data)
            return
        if self._in_style:
            self._style_buf.append(data)
            return
        self.out.append(html.escape(data, quote=False))
        if self._dom_stack:
            self._dom_stack[-1].children.append(data)

    def handle_entityref(self, name: str) -> None:
        self.handle_data(html.unescape(f"&{name};"))

    def handle_charref(self, name: str) -> None:
        self.handle_data(html.unescape(f"&#{name};"))

    def extract_visible_slide_content(self, extra_stylesheets: list[tuple[Path, str]] | None = None) -> dict:
        sheets = [*(extra_stylesheets or []), *self.css_stylesheets]
        styles = _compute_dom_styles(self.dom_html, sheets, self.slide_dir, self.deck)

        headings: list[tuple[str, str]] = []
        heading_colors: list[tuple[tuple[int, int, int], bool]] = []
        blocks: list[str] = []
        styled_blocks: list[dict] = []
        tables: list[list[list[str]]] = []
        styled_tables: list[list[list[dict]]] = []
        notes: list[str] = []
        free_tokens: list[str] = []
        images: list[dict] = []
        unconvertible: list[str] = []
        positioned_items: list[dict] = []
        has_unpositioned_content = False

        def _add_unconv(label: str) -> None:
            if label not in unconvertible:
                unconvertible.append(label)

        def _is_note_node(n: _DomNode) -> bool:
            return (n.tag == "aside" and ("notes" in n.classes or "data-notes" in n.attrs)) or (
                "speaker-notes" in n.classes
            )

        html_st = styles.get(id(self.dom_html)) or {}
        body_st = styles.get(id(self.dom_body)) or {}
        vis_body_children = [
            c
            for c in self.dom_body.children
            if isinstance(c, _DomNode)
            and not _is_note_node(c)
            and (styles.get(id(c)) or {}).get("display") != "none"
        ]
        slide_root_node = self.dom_body
        is_explicit_slide_stage = False
        if len(vis_body_children) == 1 and vis_body_children[0].tag in {"div", "main", "section", "article"}:
            cand_node = vis_body_children[0]
            cand_st = styles.get(id(cand_node)) or {}
            if cand_st.get("position") not in {"absolute", "fixed"}:
                has_pos_grandchildren = any(
                    isinstance(gc, _DomNode)
                    and (styles.get(id(gc)) or {}).get("display") != "none"
                    and (styles.get(id(gc)) or {}).get("position") in {"absolute", "fixed"}
                    for gc in cand_node.children
                )
                stage_tokens = {"slide", "slide-root", "slide-canvas", "slide-container", "deck-slide", "canvas"}
                is_explicit_slide_stage = (
                    bool(cand_node.classes & stage_tokens)
                    or (cand_node.elem_id or "").lower() in stage_tokens
                    or has_pos_grandchildren
                )
                is_unstyled_wrapper = (
                    cand_st.get("width_raw") is None
                    and cand_st.get("height_raw") is None
                    and cand_st.get("border_rgb") is None
                    and cand_st.get("border_radius_px", 0.0) == 0.0
                )
                if is_explicit_slide_stage or is_unstyled_wrapper:
                    slide_root_node = cand_node
        root_st = styles.get(id(slide_root_node)) or body_st

        slide_bg_rgb: tuple[int, int, int] = (
            root_st.get("bg_rgb")
            or body_st.get("bg_rgb")
            or html_st.get("bg_rgb")
            or (248, 250, 252)
        )
        for bg_owner_st in (html_st, body_st, root_st):
            if bg_owner_st.get("has_gradient"):
                _add_unconv("CSS 渐变背景")

        explicit_canvas_w: float | None = None
        explicit_canvas_h: float | None = None
        dim_candidates = (root_st, body_st, html_st) if (slide_root_node is self.dom_body or is_explicit_slide_stage) else (body_st, html_st)
        for dim_st in dim_candidates:
            w_p, w_bad = _parse_css_length_px(dim_st.get("width_raw"), font_px=24.0, root_font_px=24.0)
            h_p, h_bad = _parse_css_length_px(dim_st.get("height_raw"), font_px=24.0, root_font_px=24.0)
            if not w_bad and not h_bad and w_p is not None and h_p is not None and w_p >= 320 and h_p >= 240:
                explicit_canvas_w = w_p
                explicit_canvas_h = h_p
                break
        if explicit_canvas_w is None or explicit_canvas_h is None:
            detected_wh = _detect_legacy_css_canvas(*(sheet_css for _sheet_dir, sheet_css in sheets))
            if detected_wh is not None:
                explicit_canvas_w = float(detected_wh[0])
                explicit_canvas_h = float(detected_wh[1])

        def _collect_visible_text(n: _DomNode) -> str:
            st = styles.get(id(n))
            if not st or st["display"] == "none":
                return ""
            parts: list[str] = []
            self_visible = st["visibility"] != "hidden"
            for ch in n.children:
                if isinstance(ch, str):
                    if self_visible:
                        parts.append(ch)
                elif ch.tag == "br":
                    if self_visible:
                        parts.append(" ")
                else:
                    sub = _collect_visible_text(ch)
                    if sub:
                        parts.append(sub)
            return " ".join("".join(parts).split()).strip()

        def _collect_visible_paragraphs(n: _DomNode) -> list[str]:
            st = styles.get(id(n))
            if not st or st["display"] == "none":
                return []
            paras: list[str] = []
            cur_inline: list[str] = []
            self_visible = st["visibility"] != "hidden"
            block_like = self._HEADING_TAGS | self._BLOCK_TEXT_TAGS | {"div", "section", "article", "header", "footer"}

            def _flush_inline() -> None:
                txt = " ".join("".join(cur_inline).split()).strip()
                cur_inline.clear()
                if txt:
                    paras.append(txt)

            for ch in n.children:
                if isinstance(ch, str):
                    if self_visible:
                        cur_inline.append(ch)
                elif ch.tag == "br":
                    if self_visible:
                        _flush_inline()
                elif ch.tag in block_like or (styles.get(id(ch)) or {}).get("display") == "block":
                    _flush_inline()
                    paras.extend(_collect_visible_paragraphs(ch))
                else:
                    sub = _collect_visible_text(ch)
                    if sub:
                        cur_inline.append(" " + sub + " ")
            _flush_inline()
            return paras

        def _node_own_images(n: _DomNode) -> list[dict]:
            st = styles.get(id(n))
            if not st or st["display"] == "none" or st["visibility"] == "hidden":
                return []
            out_imgs = list(st["images"])
            if id(n) in self.intrinsic_images:
                out_imgs.append(self.intrinsic_images[id(n)])
            return out_imgs

        def _record_node_images(n: _DomNode) -> None:
            images.extend(_node_own_images(n))

        def _check_layout_constraints(n: _DomNode) -> None:
            st = styles.get(id(n))
            if not st or st["display"] == "none":
                return
            if st["visibility"] != "hidden":
                if st.get("transform") and st["transform"] != "none":
                    _add_unconv("CSS Transform 变换")
                if st.get("float") in {"left", "right"}:
                    _add_unconv("CSS Float 浮动布局")
                if st.get("column_count") not in {"auto", "1", ""}:
                    _add_unconv("CSS 多栏布局")
                if st.get("has_gradient") and n not in {self.dom_html, self.dom_body, slide_root_node}:
                    _add_unconv("CSS 渐变色块")
                disp_v = st["display"]
                if disp_v in {"grid", "inline-grid"}:
                    vis_kids = [
                        c
                        for c in n.children
                        if isinstance(c, _DomNode)
                        and not _is_note_node(c)
                        and (styles.get(id(c)) or {}).get("display") != "none"
                    ]
                    if len(vis_kids) >= 2:
                        _add_unconv("CSS Grid 多维网格布局")
                elif disp_v in {"flex", "inline-flex"} and not st.get("flex_direction", "row").startswith("column"):
                    vis_kids = [
                        c
                        for c in n.children
                        if isinstance(c, _DomNode)
                        and not _is_note_node(c)
                        and (styles.get(id(c)) or {}).get("display") != "none"
                    ]
                    if len(vis_kids) >= 2:
                        _add_unconv("CSS Flex 横向分栏布局")

        def _walk_svg_or_canvas(n: _DomNode) -> None:
            st = styles.get(id(n))
            if not st or st["display"] == "none":
                return
            if st["visibility"] != "hidden":
                images.extend(st["images"])
                if n.tag == "canvas":
                    _add_unconv("<canvas>")
                elif n.tag in {"svg", "path", "rect", "circle", "ellipse", "line", "polyline", "polygon", "image", "use"}:
                    _add_unconv("<svg>")
            for ch in n.children:
                if isinstance(ch, _DomNode):
                    _walk_svg_or_canvas(ch)

        def _extract_table_data(tbl_node: _DomNode) -> tuple[list[list[str]], list[list[dict]]]:
            rows_out: list[list[str]] = []
            styled_rows_out: list[list[dict]] = []

            def _visit_t(n: _DomNode) -> None:
                st = styles.get(id(n))
                if not st or st["display"] == "none":
                    return
                _record_node_images(n)
                if n.tag == "tr":
                    row_cells: list[str] = []
                    s_cells: list[dict] = []
                    tr_bg = st.get("bg_rgb")
                    for ch in n.children:
                        if isinstance(ch, _DomNode) and ch.tag in {"th", "td"}:
                            cst = styles.get(id(ch))
                            if cst and cst["display"] != "none":
                                _record_node_images(ch)
                                for sub_c in ch.children:
                                    if isinstance(sub_c, _DomNode):
                                        _walk_media_only(sub_c)
                                c_txt = _collect_visible_text(ch)
                                row_cells.append(c_txt)
                                s_cells.append(
                                    {
                                        "text": c_txt,
                                        "is_header": ch.tag == "th",
                                        "bg_rgb": cst.get("bg_rgb") or tr_bg,
                                        "color_rgb": cst.get("color_rgb"),
                                        "color_explicit": bool(cst.get("own_color_explicit") and (cst.get("bg_rgb") is not None or tr_bg is not None)),
                                        "bold": bool(cst.get("bold")),
                                    }
                                )
                    if any(row_cells):
                        rows_out.append(row_cells)
                        styled_rows_out.append(s_cells)
                    return
                for ch in n.children:
                    if isinstance(ch, _DomNode):
                        _visit_t(ch)

            _visit_t(tbl_node)
            return rows_out, styled_rows_out

        def _walk_table(tbl_node: _DomNode) -> None:
            r_plain, r_styled = _extract_table_data(tbl_node)
            if r_plain:
                tables.append(r_plain)
                styled_tables.append(r_styled)

        def _walk_media_only(n: _DomNode) -> None:
            st = styles.get(id(n))
            if not st or st["display"] == "none":
                return
            _check_layout_constraints(n)
            if n.tag in {"svg", "canvas"}:
                _walk_svg_or_canvas(n)
                return
            _record_node_images(n)
            for ch in n.children:
                if isinstance(ch, _DomNode):
                    _walk_media_only(ch)

        def _collect_subtree_images(n: _DomNode) -> list[dict]:
            st = styles.get(id(n))
            if not st or st["display"] == "none":
                return []
            _check_layout_constraints(n)
            if n.tag in {"svg", "canvas"}:
                _walk_svg_or_canvas(n)
                return []
            found = _node_own_images(n)
            images.extend(found)
            for ch in n.children:
                if isinstance(ch, _DomNode):
                    found.extend(_collect_subtree_images(ch))
            return found

        def _validate_descendant_layouts(n: _DomNode) -> None:
            st = styles.get(id(n))
            if not st or st["display"] == "none":
                return
            _check_layout_constraints(n)
            if n.tag in {"svg", "canvas"}:
                _walk_svg_or_canvas(n)
                return
            for ch in n.children:
                if isinstance(ch, _DomNode):
                    if (styles.get(id(ch)) or {}).get("position") in {"absolute", "fixed"}:
                        _add_unconv("嵌套绝对定位复合元素")
                    else:
                        _validate_descendant_layouts(ch)

        def _walk_positioned_subtree(n: _DomNode, parent_styles: tuple[dict, ...]) -> None:
            st = styles.get(id(n))
            if not st or st["display"] == "none":
                return
            _check_layout_constraints(n)
            if _is_note_node(n):
                nt = _collect_visible_text(n)
                if nt:
                    notes.append(nt)
                return
            if n.tag in {"svg", "canvas"}:
                _walk_svg_or_canvas(n)
                return

            nested_pos = [
                ch
                for ch in n.children
                if isinstance(ch, _DomNode)
                and (styles.get(id(ch)) or {}).get("display") != "none"
                and (styles.get(id(ch)) or {}).get("position") in {"absolute", "fixed"}
            ]
            # Record headings/text for player search/text_lines too
            if n.tag in self._HEADING_TAGS:
                ht = _collect_visible_text(n)
                if ht:
                    headings.append((n.tag, ht))
                    heading_colors.append((st["color_rgb"], bool(st["color_explicit"])))

            if nested_pos and not _collect_direct_only_text(n, styles) and st.get("bg_rgb") is None and st.get("border_rgb") is None and id(n) not in self.intrinsic_images and not st["images"]:
                next_parents = (*parent_styles, st)
                for ch in n.children:
                    if isinstance(ch, _DomNode):
                        if (styles.get(id(ch)) or {}).get("position") in {"absolute", "fixed"}:
                            _walk_positioned_subtree(ch, next_parents)
                        elif (styles.get(id(ch)) or {}).get("display") != "none":
                            _add_unconv("绝对定位容器内混合非定位子元素")
                return

            if nested_pos:
                _add_unconv("嵌套绝对定位复合元素")
                return

            for ch in n.children:
                if isinstance(ch, _DomNode):
                    _validate_descendant_layouts(ch)

            if n.tag == "table":
                r_plain, r_styled = _extract_table_data(n)
                if r_plain:
                    tables.append(r_plain)
                    styled_tables.append(r_styled)
                    positioned_items.append(
                        {
                            "kind": "table",
                            "tag": n.tag,
                            "st": st,
                            "parent_styles": parent_styles,
                            "rows": r_plain,
                            "styled_rows": r_styled,
                        }
                    )
                return

            sub_imgs = _collect_subtree_images(n)
            paras = _collect_visible_paragraphs(n)
            for p_line in paras:
                if n.tag not in self._HEADING_TAGS:
                    blocks.append(p_line)
            if sub_imgs or paras or st.get("bg_rgb") is not None or st.get("border_rgb") is not None:
                positioned_items.append(
                    {
                        "kind": "box",
                        "tag": n.tag,
                        "st": st,
                        "parent_styles": parent_styles,
                        "paragraphs": paras,
                        "box_images": sub_imgs,
                    }
                )

        def _collect_direct_only_text(n: _DomNode, st_map: dict[int, dict]) -> str:
            st = st_map.get(id(n))
            if not st or st["display"] == "none" or st["visibility"] == "hidden":
                return ""
            return " ".join(ch.strip() for ch in n.children if isinstance(ch, str) and ch.strip()).strip()

        table_before_first_block = False
        table_insert_seqs: list[int] = []

        def _record_flow_block(
            text_val: str,
            node_st: dict,
            *,
            is_heading: bool = False,
            tag_name: str = "p",
            card_ctx: dict | None = None,
        ) -> int:
            seq_idx = len(styled_blocks)
            styled_blocks.append(
                {
                    "seq": seq_idx,
                    "text": text_val,
                    "is_heading": is_heading,
                    "tag": tag_name,
                    "color_rgb": node_st["color_rgb"],
                    "color_explicit": bool(node_st["color_explicit"]),
                    "bg_rgb": card_ctx["bg_rgb"] if card_ctx else None,
                    "border_rgb": card_ctx["border_rgb"] if card_ctx else None,
                    "border_radius_px": card_ctx["border_radius_px"] if card_ctx else 0.0,
                    "card_id": card_ctx["card_id"] if card_ctx else None,
                    "bold": bool(node_st["bold"]),
                    "font_px": float(node_st["font_px"]),
                    "text_align": node_st["text_align"],
                    "margin_top_px": float(node_st.get("margin_top_px", 0.0)),
                }
            )
            return seq_idx

        def _walk(n: _DomNode, active_card: dict | None = None) -> None:
            nonlocal has_unpositioned_content, table_before_first_block
            st = styles.get(id(n))
            if not st or st["display"] == "none":
                return
            _check_layout_constraints(n)
            if _is_note_node(n):
                nt = _collect_visible_text(n)
                if nt:
                    notes.append(nt)
                return
            if st.get("position") in {"absolute", "fixed"} and n not in {self.dom_html, self.dom_body}:
                _walk_positioned_subtree(n, ())
                return
            if n.tag in {"svg", "canvas"}:
                _walk_svg_or_canvas(n)
                return
            own_imgs = _node_own_images(n)
            if own_imgs:
                images.extend(own_imgs)
                if n not in {self.dom_html, self.dom_body, slide_root_node}:
                    has_unpositioned_content = True
            if n.tag == "table":
                has_unpositioned_content = True
                if not styled_blocks:
                    table_before_first_block = True
                table_insert_seqs.append(len(styled_blocks))
                _walk_table(n)
                return

            has_box_visual = (
                n not in {self.dom_html, self.dom_body, slide_root_node}
                and (st.get("bg_rgb") is not None or st.get("border_rgb") is not None)
            )
            cur_card = (
                {
                    "card_id": id(n),
                    "bg_rgb": st.get("bg_rgb") if st.get("bg_rgb") is not None else (active_card["bg_rgb"] if active_card else None),
                    "border_rgb": st.get("border_rgb") if st.get("border_rgb") is not None else (active_card["border_rgb"] if active_card else None),
                    "border_radius_px": st.get("border_radius_px", 0.0) or (active_card["border_radius_px"] if active_card else 0.0),
                }
                if has_box_visual
                else active_card
            )

            if n.tag in self._HEADING_TAGS:
                has_unpositioned_content = True
                for ch in n.children:
                    if isinstance(ch, _DomNode):
                        _walk_media_only(ch)
                ht = _collect_visible_text(n)
                if ht:
                    headings.append((n.tag, ht))
                    heading_colors.append((st["color_rgb"], bool(st["color_explicit"])))
                    _record_flow_block(ht, st, is_heading=True, tag_name=n.tag, card_ctx=cur_card)
                return

            child_blocks_or_pos = any(
                isinstance(ch, _DomNode)
                and (styles.get(id(ch)) or {}).get("display") != "none"
                and (
                    ch.tag in (self._HEADING_TAGS | self._BLOCK_TEXT_TAGS | {"table", "ul", "ol", "dl", "div", "section"})
                    or (styles.get(id(ch)) or {}).get("position") in {"absolute", "fixed"}
                )
                for ch in n.children
            )
            if n.tag in self._BLOCK_TEXT_TAGS or (has_box_visual and not child_blocks_or_pos):
                buf: list[str] = []
                self_vis = st["visibility"] != "hidden"
                for ch in n.children:
                    if isinstance(ch, str):
                        if self_vis:
                            buf.append(ch)
                    elif ch.tag == "br":
                        if self_vis:
                            buf.append(" ")
                    elif ch.tag in self._HEADING_TAGS or ch.tag in self._BLOCK_TEXT_TAGS or ch.tag in {"ul", "ol", "dl", "table"}:
                        flushed = " ".join("".join(buf).split()).strip()
                        if flushed:
                            has_unpositioned_content = True
                            blocks.append(flushed)
                            _record_flow_block(flushed, st, is_heading=False, tag_name=n.tag, card_ctx=cur_card)
                        buf = []
                        _walk(ch, active_card=cur_card)
                    else:
                        _walk_media_only(ch)
                        sub_t = _collect_visible_text(ch)
                        if sub_t:
                            buf.append(" " + sub_t + " ")
                tail_b = " ".join("".join(buf).split()).strip()
                if tail_b:
                    has_unpositioned_content = True
                    blocks.append(tail_b)
                    _record_flow_block(tail_b, st, is_heading=False, tag_name=n.tag, card_ctx=cur_card)
                return

            self_vis = st["visibility"] != "hidden"
            for ch in n.children:
                if isinstance(ch, str):
                    if self_vis:
                        tok = " ".join(ch.split()).strip()
                        if tok:
                            has_unpositioned_content = True
                            free_tokens.append(tok)
                            _record_flow_block(tok, st, is_heading=False, tag_name=n.tag, card_ctx=cur_card)
                else:
                    _walk(ch, active_card=cur_card)

        _walk(self.dom_html)
        real_positioned = [it for it in positioned_items if it["kind"] != "container_marker"]
        if real_positioned and has_unpositioned_content:
            _add_unconv("混合流式与绝对定位布局")

        body_pad_top = float((body_st.get("padding_px") or (0.0, 0.0, 0.0, 0.0))[0])
        root_pad_top = (
            float((root_st.get("padding_px") or (0.0, 0.0, 0.0, 0.0))[0])
            if slide_root_node is not self.dom_body
            else 0.0
        )
        root_margin_top = (
            float(root_st.get("margin_top_px", 0.0))
            if slide_root_node is not self.dom_body
            else 0.0
        )
        first_blk_mt = float(styled_blocks[0].get("margin_top_px", 0.0)) if styled_blocks else 0.0
        flow_top_offset_px = body_pad_top + root_pad_top + root_margin_top + first_blk_mt

        flow_vertical_center = any(
            st_c.get("display") in {"flex", "inline-flex"}
            and str(st_c.get("flex_direction") or "row").startswith("column")
            and st_c.get("justify_content") in {"center", "space-around", "space-evenly"}
            for st_c in (body_st, root_st)
        )
        col_flex_center_x = any(
            st_c.get("display") in {"flex", "inline-flex"}
            and str(st_c.get("flex_direction") or "row").startswith("column")
            and st_c.get("align_items") == "center"
            for st_c in (body_st, root_st)
        )
        flow_default_align = (
            "center"
            if col_flex_center_x and (root_st.get("text_align") in {None, "left"})
            else (root_st.get("text_align") or body_st.get("text_align") or "left")
        )

        return {
            "headings": headings,
            "heading_colors": heading_colors,
            "blocks": blocks,
            "styled_blocks": styled_blocks,
            "table_before_first_block": table_before_first_block,
            "table_insert_seqs": table_insert_seqs,
            "tables": tables,
            "styled_tables": styled_tables,
            "notes": notes,
            "free_tokens": free_tokens,
            "image_items": images,
            "positioned_items": real_positioned,
            "slide_bg_rgb": slide_bg_rgb,
            "body_color_rgb": root_st.get("color_rgb") or body_st.get("color_rgb") or (15, 23, 42),
            "body_color_explicit": bool(root_st.get("color_explicit") or body_st.get("color_explicit")),
            "flow_top_offset_px": flow_top_offset_px,
            "flow_vertical_center": flow_vertical_center,
            "flow_default_align": flow_default_align,
            "explicit_canvas_size": (explicit_canvas_w, explicit_canvas_h),
            "unconvertible_elements": unconvertible,
            "dynamic_chart_reasons": list(self.dynamic_chart_reasons),
        }


def _detect_legacy_css_canvas(*css_texts: str) -> tuple[int, int] | None:
    non_empty = [t for t in css_texts if t and t.strip()]
    if not non_empty:
        return None
    all_rules: list[dict] = []
    order = 0
    dummy_dir = Path(".")
    for css_text in non_empty:
        parsed_r, order = _parse_stylesheet_rules(css_text, dummy_dir, order)
        all_rules.extend(parsed_r)
    if not all_rules:
        return None

    syn_html = _DomNode("html", {}, None)
    syn_body = _DomNode("body", {}, syn_html)
    syn_html.children.append(syn_body)
    syn_slide = _DomNode("div", {"class": "slide", "id": "slide"}, syn_body)
    syn_body.children.append(syn_slide)

    inherited_vars: dict[str, str] = {}
    node_dims: dict[str, tuple[int, int]] = {}
    node_vars: dict[str, dict[str, str]] = {}
    for label, node in (("html", syn_html), ("body", syn_body), ("slide", syn_slide)):
        props_prio: dict[str, tuple[tuple, str]] = {}
        vars_prio: dict[str, tuple[tuple, str]] = {}
        for rule in all_rules:
            if _complex_selector_matches(rule["tokens"], node):
                for d_idx, (prop, val, is_imp) in enumerate(rule["decls"]):
                    prio = (1 if is_imp else 0, rule["specificity"], rule["order"] * 1000 + d_idx)
                    if prop.startswith("--"):
                        prev_v = vars_prio.get(prop)
                        if prev_v is None or prio >= prev_v[0]:
                            vars_prio[prop] = (prio, val)
                    elif prop in {"width", "height"}:
                        prev_p = props_prio.get(prop)
                        if prev_p is None or prio >= prev_p[0]:
                            props_prio[prop] = (prio, val)
        cur_vars = dict(inherited_vars)
        for vk, (_vp, vv) in vars_prio.items():
            cur_vars[vk] = vv
        inherited_vars = cur_vars
        node_vars[label] = cur_vars
        if "width" in props_prio and "height" in props_prio:
            w_res = _resolve_css_vars(props_prio["width"][1], cur_vars).strip()
            h_res = _resolve_css_vars(props_prio["height"][1], cur_vars).strip()
            w_px, w_bad = _parse_css_length_px(w_res, font_px=24.0, root_font_px=24.0)
            h_px, h_bad = _parse_css_length_px(h_res, font_px=24.0, root_font_px=24.0)
            if not w_bad and not h_bad and w_px is not None and h_px is not None and w_px >= 320 and h_px >= 240:
                node_dims[label] = (round(w_px), round(h_px))

    for label in ("slide", "body", "html"):
        if label in node_dims:
            return node_dims[label]

    merged_root_vars = node_vars.get("slide") or {}
    for w_var, h_var in (("--canvas-w", "--canvas-h"), ("--slide-w", "--slide-h"), ("--w", "--h")):
        if w_var in merged_root_vars and h_var in merged_root_vars:
            w_res = _resolve_css_vars(merged_root_vars[w_var], merged_root_vars).strip()
            h_res = _resolve_css_vars(merged_root_vars[h_var], merged_root_vars).strip()
            w_px, w_bad = _parse_css_length_px(w_res, font_px=24.0, root_font_px=24.0)
            h_px, h_bad = _parse_css_length_px(h_res, font_px=24.0, root_font_px=24.0)
            if not w_bad and not h_bad and w_px is not None and h_px is not None and w_px >= 320 and h_px >= 240:
                return (round(w_px), round(h_px))
    return None


def _extract_present_html_metadata(
    raw_present: str,
) -> tuple[str | None, dict[int, list[str]], dict[int, str], tuple[int, int] | None, dict[int, tuple[int, int]]]:
    deck_title: str | None = None
    notes_by_page: dict[int, list[str]] = {}
    titles_by_page: dict[int, str] = {}
    deck_canvas: tuple[int, int] | None = None
    slide_canvases: dict[int, tuple[int, int]] = {}
    meta_m = re.search(
        r"""<script[^>]+id=(["'])deckMeta\1[^>]*>(.*?)</script>""",
        raw_present,
        flags=re.IGNORECASE | re.DOTALL,
    )
    if meta_m:
        try:
            meta_obj = json.loads(meta_m.group(2).strip())
            if isinstance(meta_obj, dict):
                raw_t = meta_obj.get("title")
                if isinstance(raw_t, str) and raw_t.strip():
                    deck_title = raw_t.strip()
                c_obj = meta_obj.get("canvas")
                if isinstance(c_obj, dict):
                    cw_v = int(c_obj.get("width") or 0)
                    ch_v = int(c_obj.get("height") or 0)
                    if cw_v >= 200 and ch_v >= 200:
                        deck_canvas = (cw_v, ch_v)
                slides_arr = meta_obj.get("slides")
                if isinstance(slides_arr, list):
                    for idx, item in enumerate(slides_arr, 1):
                        if not isinstance(item, dict):
                            continue
                        pno = int(item.get("page") or idx)
                        stitle = item.get("title")
                        if isinstance(stitle, str) and stitle.strip():
                            titles_by_page[pno] = stitle.strip()
                        scw = int(item.get("canvas_width") or 0)
                        sch = int(item.get("canvas_height") or 0)
                        if scw >= 200 and sch >= 200:
                            slide_canvases[pno] = (scw, sch)
                        raw_notes = item.get("notes")
                        if isinstance(raw_notes, list):
                            clean_n = [str(n).strip() for n in raw_notes if str(n).strip()]
                            if clean_n:
                                notes_by_page[pno] = clean_n
                        elif isinstance(raw_notes, str) and raw_notes.strip():
                            notes_by_page[pno] = [ln.strip() for ln in raw_notes.splitlines() if ln.strip()]
        except Exception:
            pass
    if deck_canvas is None:
        deck_canvas = _detect_legacy_css_canvas(raw_present)
    if deck_canvas is None:
        if_m = re.search(
            r"""<iframe[^>]+width=["'](\d+)["'][^>]+height=["'](\d+)["']""",
            raw_present,
            flags=re.IGNORECASE,
        )
        if if_m:
            icw, ich = int(if_m.group(1)), int(if_m.group(2))
            if icw >= 200 and ich >= 200:
                deck_canvas = (icw, ich)
    if not deck_title:
        t_m = re.search(r"<title>(.*?)</title>", raw_present, flags=re.IGNORECASE | re.DOTALL)
        if t_m:
            unesc_t = html.unescape(t_m.group(1)).strip()
            if unesc_t:
                deck_title = unesc_t
    return deck_title, notes_by_page, titles_by_page, deck_canvas, slide_canvases


def _discover_legacy_slide_htmls(deck: Path) -> tuple[list[tuple[int, Path, bytes]], dict[str, bytes]]:
    """Return ([(page_no, base_dir, slide_html_bytes), ...], {disk_rel_path: disk_bytes})."""
    slides_dir = deck / "slides"
    if slides_dir.is_dir():
        _ensure_no_symlink_inside_deck(deck, slides_dir)
        by_num: dict[int, Path] = {}
        for item in sorted(slides_dir.glob("slide_*.html")):
            _ensure_no_symlink_inside_deck(deck, item)
            m = re.fullmatch(r"slide_(\d+)\.html", item.name)
            if not m:
                continue
            num = int(m.group(1))
            if num in by_num:
                raise ValueError(f"旧静态项目存在重复页码 HTML：{item.name}")
            by_num[num] = item
        if by_num:
            expected = list(range(1, len(by_num) + 1))
            if sorted(by_num) != expected:
                raise ValueError(f"旧静态项目 slides/slide_NN.html 页码不连续：{sorted(by_num)}")
            entries = []
            captured: dict[str, bytes] = {}
            for num in expected:
                p = by_num[num]
                raw = p.read_bytes()
                captured[p.relative_to(deck).as_posix()] = raw
                entries.append((num, p.parent, raw))
            return entries, captured

    present = deck / "present.html"
    if present.is_file():
        _ensure_no_symlink_inside_deck(deck, present)
        present_bytes = present.read_bytes()
        raw_present = present_bytes.decode("utf-8-sig")
        matches = re.findall(r"""<iframe[^>]+srcdoc=(["'])(.*?)\1""", raw_present, flags=re.IGNORECASE | re.DOTALL)
        if matches:
            entries = [
                (idx, deck, html.unescape(doc).encode("utf-8"))
                for idx, (_q, doc) in enumerate(matches, 1)
            ]
            return entries, {"present.html": present_bytes}
    raise ValueError("未找到旧静态 HTML 页面（需要 slides/slide_01.html..slide_NN.html 或可解包的 present.html）")


def _parse_speech_notes(deck: Path, slide_count: int, captured: dict[str, bytes]) -> dict[int, list[str]]:
    notes_by_page: dict[int, list[str]] = {}
    speech = deck / "speech.md"
    if speech.is_file():
        _ensure_no_symlink_inside_deck(deck, speech)
        s_raw = speech.read_bytes()
        captured["speech.md"] = s_raw
        text = s_raw.decode("utf-8-sig")
        chunks = re.split(
            r"^(?:#{1,6}\s*(?:第\s*0*(\d+)\s*(?:页\b|(?=\s|$|[｜|:：]))|Slide\s+0*(\d+)\b)|#{2,6}\s*0*(\d+)(?:\s*页\b|(?=\s|$|[｜|:：.\-—])))[^\n]*\n",
            text,
            flags=re.IGNORECASE | re.MULTILINE,
        )
        for idx in range(1, len(chunks) - 3, 4):
            pno = int(chunks[idx] or chunks[idx + 1] or chunks[idx + 2])
            body_sec = chunks[idx + 3]
            spoken_lines: list[str] = []
            skip_sub_level: int | None = None
            for raw_ln in body_sec.splitlines():
                stripped_ln = raw_ln.strip()
                if not stripped_ln:
                    continue
                sub_m = re.match(r"^(#{2,6})\s*(.+)$", stripped_ln)
                if sub_m:
                    cur_level = len(sub_m.group(1))
                    sub_heading = sub_m.group(2).strip()
                    if skip_sub_level is not None and cur_level > skip_sub_level:
                        continue
                    if re.search(
                        r"(?:参考资料|不朗读|sources?\b|not\s+spoken|references?\b)",
                        sub_heading,
                        flags=re.IGNORECASE,
                    ):
                        skip_sub_level = cur_level
                        continue
                    if re.search(
                        r"(?:讲述内容|讲稿|演讲[稿词]|spoken\s+script|speaker\s+notes?|script\b)",
                        sub_heading,
                        flags=re.IGNORECASE,
                    ):
                        skip_sub_level = None
                        continue
                    skip_sub_level = None
                    spoken_lines.append(sub_heading)
                    continue
                if skip_sub_level is None:
                    spoken_lines.append(stripped_ln)
            if spoken_lines:
                notes_by_page[pno] = spoken_lines
    notes_dir = deck / "notes"
    if notes_dir.is_dir():
        _ensure_no_symlink_inside_deck(deck, notes_dir)
        for pno in range(1, slide_count + 1):
            for candidate in (notes_dir / f"slide_{pno:02d}.md", notes_dir / f"slide_{pno:02d}.txt"):
                if candidate.is_file():
                    _ensure_no_symlink_inside_deck(deck, candidate)
                    c_raw = candidate.read_bytes()
                    captured[candidate.relative_to(deck).as_posix()] = c_raw
                    lines = [ln.strip() for ln in c_raw.decode("utf-8-sig").splitlines() if ln.strip()]
                    if lines:
                        notes_by_page[pno] = lines
    return notes_by_page


def _rel_luminance(rgb: tuple[int, int, int]) -> float:
    def _chan(c: int) -> float:
        v = c / 255.0
        return v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4

    return 0.2126 * _chan(rgb[0]) + 0.7152 * _chan(rgb[1]) + 0.0722 * _chan(rgb[2])


def _contrast_ratio(c1: tuple[int, int, int], c2: tuple[int, int, int]) -> float:
    l1, l2 = _rel_luminance(c1), _rel_luminance(c2)
    hi, lo = (l1, l2) if l1 >= l2 else (l2, l1)
    return (hi + 0.05) / (lo + 0.05)


def _auto_contrast_ink(
    color_rgb: tuple[int, int, int],
    *,
    explicit: bool,
    bg_rgb: tuple[int, int, int],
    muted: bool = False,
) -> tuple[int, int, int]:
    if explicit:
        return color_rgb
    if _contrast_ratio(color_rgb, bg_rgb) >= 4.2:
        return color_rgb
    dark_bg = _rel_luminance(bg_rgb) < 0.35
    if dark_bg:
        return (226, 232, 240) if muted else (255, 255, 255)
    return (71, 85, 105) if muted else (15, 23, 42)


def _visual_text_units(text: str) -> float:
    total = 0.0
    for ch in text:
        total += 1.0 if ord(ch) > 0x2E7F else 0.58
    return max(1.0, total)


def _emit_box_background_shape(
    data_el: ET.Element,
    *,
    shape_id: str,
    x: int,
    y: int,
    w: int,
    h: int,
    bg_rgb: tuple[int, int, int] | None,
    border_rgb: tuple[int, int, int] | None,
    border_width_px: float = 1.0,
    border_radius_px: float = 0.0,
) -> None:
    is_round = border_radius_px >= 3.0
    attrs = {
        "id": shape_id,
        "type": "round-rect" if is_round else "rect",
        "topLeftX": str(x),
        "topLeftY": str(y),
        "width": str(w),
        "height": str(h),
    }
    if is_round:
        attrs["presetHandlers"] = str(max(4, min(24, round(border_radius_px))))
    rect_el = ET.SubElement(data_el, f"{{{_SML_NS}}}shape", attrs)
    if bg_rgb is not None:
        fill_el = ET.SubElement(rect_el, f"{{{_SML_NS}}}fill")
        ET.SubElement(fill_el, f"{{{_SML_NS}}}fillColor", {"color": _format_rgb(bg_rgb)})
    if border_rgb is not None:
        ET.SubElement(
            rect_el,
            f"{{{_SML_NS}}}border",
            {"color": _format_rgb(border_rgb), "width": str(max(1, round(border_width_px)))},
        )


def _positioned_items_max_extent(positioned_items: list[dict]) -> tuple[float, float]:
    max_x = 0.0
    max_y = 0.0
    for it in positioned_items:
        st = it["st"]
        ox = 0.0
        oy = 0.0
        if st.get("position") != "fixed":
            for pst in it.get("parent_styles") or ():
                pfp = pst["font_px"]
                plx, _ = _parse_css_length_px(pst.get("left_raw"), ref_px=None, font_px=pfp, root_font_px=24.0)
                pty, _ = _parse_css_length_px(pst.get("top_raw"), ref_px=None, font_px=pfp, root_font_px=24.0)
                ox += plx or 0.0
                oy += pty or 0.0
        fp = st["font_px"]
        lx, _ = _parse_css_length_px(st.get("left_raw"), ref_px=None, font_px=fp, root_font_px=24.0)
        rx, _ = _parse_css_length_px(st.get("right_raw"), ref_px=None, font_px=fp, root_font_px=24.0)
        wx, _ = _parse_css_length_px(st.get("width_raw"), ref_px=None, font_px=fp, root_font_px=24.0)
        ty, _ = _parse_css_length_px(st.get("top_raw"), ref_px=None, font_px=fp, root_font_px=24.0)
        by, _ = _parse_css_length_px(st.get("bottom_raw"), ref_px=None, font_px=fp, root_font_px=24.0)
        hy, _ = _parse_css_length_px(st.get("height_raw"), ref_px=None, font_px=fp, root_font_px=24.0)
        cand_x = ox + (lx or 0.0) + (wx or 160.0) + (rx or 0.0)
        cand_y = oy + (ty or 0.0) + (hy or 60.0) + (by or 0.0)
        max_x = max(max_x, cand_x)
        max_y = max(max_y, cand_y)
    return max_x, max_y


def _infer_positioned_canvas_size(
    positioned_items: list[dict],
    explicit_canvas_size: tuple[float | None, float | None],
) -> tuple[float, float]:
    ew, eh = explicit_canvas_size
    if ew is not None and eh is not None:
        return (ew, eh)
    max_x, max_y = _positioned_items_max_extent(positioned_items)
    for cw, ch in ((1600.0, 900.0), (1920.0, 1080.0)):
        if max_x <= cw and max_y <= ch:
            return (ew or cw, eh or ch)
    return (ew or 1920.0, eh or 1080.0)


def _build_positioned_legacy_sml_element(
    *,
    page_no: int,
    slide_bg_rgb: tuple[int, int, int],
    positioned_items: list[dict],
    explicit_canvas_size: tuple[float | None, float | None],
    staged_img_by_idx: list[str],
    notes: list[str],
    font_scale_factor: float = 1.0,
    sml_canvas_w: int = 960,
    sml_canvas_h: int = 540,
) -> ET.Element:
    ET.register_namespace("", _SML_NS)
    slide = ET.Element(f"{{{_SML_NS}}}slide", {"id": f"legacy-slide-{page_no:02d}"})
    style_el = ET.SubElement(slide, f"{{{_SML_NS}}}style")
    style_fill = ET.SubElement(style_el, f"{{{_SML_NS}}}fill")
    ET.SubElement(style_fill, f"{{{_SML_NS}}}fillColor", {"color": _format_rgb(slide_bg_rgb)})
    data_el = ET.SubElement(slide, f"{{{_SML_NS}}}data")

    canvas_w, canvas_h = _infer_positioned_canvas_size(positioned_items, explicit_canvas_size)
    sx = float(sml_canvas_w) / canvas_w
    sy = float(sml_canvas_h) / canvas_h
    img_cursor = 0

    for idx_it, item in enumerate(positioned_items, 1):
        st = item["st"]
        cur_ox, cur_oy, cur_pw, cur_ph = 0.0, 0.0, canvas_w, canvas_h
        if st.get("position") != "fixed":
            for pst in item.get("parent_styles") or ():
                pfp = pst["font_px"]
                plx, pl_bad = _parse_css_length_px(pst.get("left_raw"), ref_px=cur_pw, font_px=pfp, root_font_px=24.0)
                prx, pr_bad = _parse_css_length_px(pst.get("right_raw"), ref_px=cur_pw, font_px=pfp, root_font_px=24.0)
                pwx, pw_bad = _parse_css_length_px(pst.get("width_raw"), ref_px=cur_pw, font_px=pfp, root_font_px=24.0)
                pty, pt_bad = _parse_css_length_px(pst.get("top_raw"), ref_px=cur_ph, font_px=pfp, root_font_px=24.0)
                pby, pb_bad = _parse_css_length_px(pst.get("bottom_raw"), ref_px=cur_ph, font_px=pfp, root_font_px=24.0)
                phy, ph_bad = _parse_css_length_px(pst.get("height_raw"), ref_px=cur_ph, font_px=pfp, root_font_px=24.0)
                if any((pl_bad, pr_bad, pw_bad, pt_bad, pb_bad, ph_bad)) or (plx is None and (prx is None or pwx is None)) or (pty is None and (pby is None or phy is None)):
                    raise ValueError(
                        f"旧静态 HTML 第 {page_no} 页嵌套绝对定位容器缺少明确坐标或尺寸，拒绝失真双格式导出"
                    )
                res_pw = pwx if pwx is not None else ((cur_pw - (plx or 0.0) - prx) if (plx is not None and prx is not None) else (cur_pw - (plx or 0.0)))
                res_ph = phy if phy is not None else ((cur_ph - (pty or 0.0) - pby) if (pty is not None and pby is not None) else (cur_ph - (pty or 0.0)))
                res_px = plx if plx is not None else (cur_pw - (prx or 0.0) - res_pw)
                res_py = pty if pty is not None else (cur_ph - (pby or 0.0) - res_ph)
                cur_ox += res_px
                cur_oy += res_py
                cur_pw = max(1.0, res_pw)
                cur_ph = max(1.0, res_ph)

        fp = st["font_px"]
        lx, l_bad = _parse_css_length_px(st.get("left_raw"), ref_px=cur_pw, font_px=fp, root_font_px=24.0)
        rx, r_bad = _parse_css_length_px(st.get("right_raw"), ref_px=cur_pw, font_px=fp, root_font_px=24.0)
        wx, w_bad = _parse_css_length_px(st.get("width_raw"), ref_px=cur_pw, font_px=fp, root_font_px=24.0)
        ty, t_bad = _parse_css_length_px(st.get("top_raw"), ref_px=cur_ph, font_px=fp, root_font_px=24.0)
        by, b_bad = _parse_css_length_px(st.get("bottom_raw"), ref_px=cur_ph, font_px=fp, root_font_px=24.0)
        hy, h_bad = _parse_css_length_px(st.get("height_raw"), ref_px=cur_ph, font_px=fp, root_font_px=24.0)

        if any((l_bad, r_bad, w_bad, t_bad, b_bad, h_bad)) or (lx is None and rx is None) or (ty is None and by is None):
            raise ValueError(
                f"旧静态 HTML 第 {page_no} 页包含缺少明确坐标或使用复杂动态长度表达式的绝对定位元素，拒绝失真双格式导出"
            )

        pt, pr, pb, pl = st.get("padding_px", (0.0, 0.0, 0.0, 0.0))
        pad_x = max(0, round(max(pl, pr) * sx))
        pad_y = max(0, round(max(pt, pb) * sy))
        scaled_font = max(8, min(42, round(fp * sy * font_scale_factor)))

        paras_for_est = item.get("paragraphs") or []
        if item["kind"] == "table":
            rows_t = item["rows"]
            col_c = max((len(r) for r in rows_t), default=1)
            est_w_sml = max(180, min(880, col_c * 140))
        elif paras_for_est:
            max_units = max(_visual_text_units(p) for p in paras_for_est)
            est_w_sml = min(896, max(72, round(max_units * scaled_font * 1.15) + pad_x * 2 + 20))
        else:
            est_w_sml = 180

        if wx is not None:
            sml_w = max(24, round(wx * sx))
        elif lx is not None and rx is not None:
            sml_w = max(24, round((cur_pw - lx - rx) * sx))
        else:
            avail_from_side = round((cur_ox + cur_pw) * sx) - round((cur_ox + (lx if lx is not None else rx or 0.0)) * sx) - 16
            sml_w = max(48, min(est_w_sml, avail_from_side))

        if lx is not None:
            sml_x = round((cur_ox + lx) * sx)
        else:
            sml_x = round((cur_ox + cur_pw - (rx or 0.0)) * sx) - sml_w

        inner_w_est = max(32, sml_w - pad_x * 2)
        cpl_est = max(3.0, (inner_w_est - 8) / max(1.0, scaled_font * 1.12))
        if item["kind"] == "table":
            est_h_sml = max(48, len(item["rows"]) * max(32, round(scaled_font * 1.7 + 14)))
        elif paras_for_est:
            wrapped_lines = sum(max(1, math.ceil(_visual_text_units(p) / cpl_est)) for p in paras_for_est)
            est_h_sml = max(28, round(wrapped_lines * scaled_font * 1.52) + pad_y * 2 + 10)
        else:
            est_h_sml = 120

        if hy is not None:
            raw_sml_h = max(20, round(hy * sy))
            sml_h = max(raw_sml_h, est_h_sml) if not paras_for_est else raw_sml_h
        elif ty is not None and by is not None:
            sml_h = max(20, round((cur_ph - ty - by) * sy))
        else:
            sml_h = est_h_sml

        if ty is not None:
            sml_y = round((cur_oy + ty) * sy)
        else:
            sml_y = round((cur_oy + cur_ph - (by or 0.0)) * sy) - sml_h

        if sml_x < 0 or sml_y < 0 or sml_x + sml_w > sml_canvas_w or sml_y + sml_h > sml_canvas_h:
            raise ValueError(
                f"旧静态 HTML 第 {page_no} 页绝对定位元素超出画布边界（x={sml_x}, y={sml_y}, w={sml_w}, h={sml_h} vs {sml_canvas_w}x{sml_canvas_h}），拒绝失真裁切导出"
            )

        own_bg = st.get("bg_rgb")
        own_border = st.get("border_rgb")
        eff_box_bg = own_bg if own_bg is not None else slide_bg_rgb

        if item["kind"] == "table":
            styled_rows = item["styled_rows"]
            col_count = max(len(r) for r in styled_rows)
            col_w = max(40, sml_w // col_count)
            widths = [col_w] * col_count
            widths[-1] = sml_w - col_w * (col_count - 1)
            row_h = max(28, sml_h // max(1, len(styled_rows)))
            tbl_el = ET.SubElement(
                data_el,
                f"{{{_SML_NS}}}table",
                {
                    "id": f"s{page_no:02d}-pos-tbl-{idx_it}",
                    "topLeftX": str(sml_x),
                    "topLeftY": str(sml_y),
                    "width": str(sml_w),
                    "height": str(row_h * len(styled_rows)),
                },
            )
            cols_el = ET.SubElement(tbl_el, f"{{{_SML_NS}}}colgroup")
            for w_col in widths:
                ET.SubElement(cols_el, f"{{{_SML_NS}}}col", {"width": str(w_col)})
            t_font = max(7, min(14, scaled_font))
            for r_idx, s_row in enumerate(styled_rows):
                tr_el = ET.SubElement(tbl_el, f"{{{_SML_NS}}}tr", {"height": str(row_h)})
                padded_r = (s_row + [{"text": "", "is_header": False, "bg_rgb": None, "color_rgb": None, "color_explicit": False, "bold": False}] * col_count)[:col_count]
                for cell_d in padded_r:
                    td_el = ET.SubElement(tr_el, f"{{{_SML_NS}}}td")
                    td_fill = ET.SubElement(td_el, f"{{{_SML_NS}}}fill")
                    default_cell_bg = (30, 41, 59) if (r_idx == 0 or cell_d["is_header"]) else (255, 255, 255)
                    c_bg = cell_d["bg_rgb"] or own_bg or default_cell_bg
                    ET.SubElement(td_fill, f"{{{_SML_NS}}}fillColor", {"color": _format_rgb(c_bg)})
                    c_ink = _auto_contrast_ink(
                        cell_d["color_rgb"] or (15, 23, 42),
                        explicit=cell_d["color_explicit"],
                        bg_rgb=c_bg,
                    )
                    c_el = ET.SubElement(
                        td_el,
                        f"{{{_SML_NS}}}content",
                        {
                            "fontFamily": "Noto Sans CJK SC",
                            "fontSize": str(t_font),
                            "bold": "true" if (r_idx == 0 or cell_d["is_header"] or cell_d["bold"]) else "false",
                            "color": _format_rgb(c_ink),
                        },
                    )
                    ET.SubElement(c_el, f"{{{_SML_NS}}}p").text = " ".join((cell_d["text"] or "-").split())
            continue

        box_imgs = item.get("box_images") or []
        paras = item.get("paragraphs") or []
        has_card_bg = (own_bg is not None and own_bg != slide_bg_rgb) or (own_border is not None)
        if has_card_bg:
            _emit_box_background_shape(
                data_el,
                shape_id=f"s{page_no:02d}-pos-bg-{idx_it}",
                x=sml_x,
                y=sml_y,
                w=sml_w,
                h=sml_h,
                bg_rgb=own_bg if own_bg is not None else slide_bg_rgb,
                border_rgb=own_border,
                border_width_px=max(1.0, st.get("border_width_px", 1.0) * sx),
                border_radius_px=st.get("border_radius_px", 0.0) * sx,
            )

        for _b_img in box_imgs:
            if img_cursor < len(staged_img_by_idx):
                rel_img = staged_img_by_idx[img_cursor]
                img_cursor += 1
                img_el = ET.SubElement(
                    data_el,
                    f"{{{_SML_NS}}}img",
                    {
                        "id": f"s{page_no:02d}-pos-img-{img_cursor}",
                        "src": f"../assets/{rel_img}",
                        "topLeftX": str(sml_x),
                        "topLeftY": str(sml_y),
                        "width": str(sml_w),
                        "height": str(sml_h),
                    },
                )
                ET.SubElement(img_el, f"{{{_SML_NS}}}crop", {"type": "rect"})

        if paras:
            inset_x = min(pad_x if has_card_bg else 0, max(0, (sml_w - 32) // 2))
            inset_y = min(pad_y if has_card_bg else 0, max(0, (sml_h - 20) // 2))
            tx = sml_x + inset_x
            ty_s = sml_y + inset_y
            tw = max(24, sml_w - inset_x * 2)
            th = max(20, sml_h - inset_y * 2)
            # Ensure text fits vertically inside explicit height when needed
            fit_font = scaled_font
            while fit_font > 8:
                cpl_f = max(2.5, (tw - 8) / max(1.0, fit_font * 1.12))
                need_lines = sum(max(1, math.ceil(_visual_text_units(p) / cpl_f)) for p in paras)
                if need_lines * (fit_font * 1.45) + 4 <= th:
                    break
                fit_font -= 1
            if hy is None and th < round(sum(max(1, math.ceil(_visual_text_units(p) / max(2.5, (tw - 8) / max(1.0, fit_font * 1.12)))) for p in paras) * fit_font * 1.52 + 8):
                th = min(sml_canvas_h - ty_s, round(sum(max(1, math.ceil(_visual_text_units(p) / max(2.5, (tw - 8) / max(1.0, fit_font * 1.12)))) for p in paras) * fit_font * 1.52 + 8))

            ink_rgb = _auto_contrast_ink(
                st["color_rgb"],
                explicit=bool(st["color_explicit"]),
                bg_rgb=eff_box_bg,
            )
            txt_id = f"slide-{page_no:02d}-page-title" if idx_it == 1 else f"s{page_no:02d}-pos-txt-{idx_it}"
            t_shape = ET.SubElement(
                data_el,
                f"{{{_SML_NS}}}shape",
                {
                    "id": txt_id,
                    "type": "text",
                    "topLeftX": str(tx),
                    "topLeftY": str(ty_s),
                    "width": str(tw),
                    "height": str(th),
                },
            )
            c_attrs = {
                "fontFamily": "Noto Sans CJK SC",
                "fontSize": str(fit_font),
                "bold": "true" if st.get("bold") else "false",
                "color": _format_rgb(ink_rgb),
                "verticalAlign": "middle" if (has_card_bg and len(paras) == 1) else "top",
                "textAlign": st.get("text_align", "left"),
            }
            c_node = ET.SubElement(t_shape, f"{{{_SML_NS}}}content", c_attrs)
            for p_str in paras:
                ET.SubElement(c_node, f"{{{_SML_NS}}}p").text = p_str

    if notes:
        note_el = ET.SubElement(slide, f"{{{_SML_NS}}}note")
        note_content = ET.SubElement(note_el, f"{{{_SML_NS}}}content")
        for nline in notes:
            if nline.strip():
                ET.SubElement(note_content, f"{{{_SML_NS}}}p").text = nline.strip()
    return slide


def _build_legacy_sml_element(
    *,
    page_no: int,
    title: str,
    subtitle: str,
    lines: list[str],
    styled_blocks: list[dict],
    tables: list[list[list[str]]],
    styled_tables: list[list[list[dict]]],
    image_rels: list[str],
    notes: list[str],
    slide_bg_rgb: tuple[int, int, int],
    title_color_info: tuple[tuple[int, int, int], bool],
    subtitle_color_info: tuple[tuple[int, int, int], bool],
    body_color_info: tuple[tuple[int, int, int], bool],
    title_align: str = "left",
    subtitle_align: str = "left",
    body_align: str = "left",
    title_card_style: dict | None = None,
    emit_header_title: bool = True,
    first_table_seq: int | None = None,
    flow_top_offset_px: float = 0.0,
    flow_vertical_center: bool = False,
    html_canvas_h: float = 900.0,
    title_font: int,
    body_font: int,
    cell_font: int,
    sml_canvas_w: int = 960,
    sml_canvas_h: int = 540,
) -> tuple[ET.Element, bool]:
    """Build one flow SML slide preserving cascaded colors, alignment, cover top offset, & styled cards."""
    ET.register_namespace("", _SML_NS)
    slide = ET.Element(f"{{{_SML_NS}}}slide", {"id": f"legacy-slide-{page_no:02d}"})
    style_el = ET.SubElement(slide, f"{{{_SML_NS}}}style")
    style_fill = ET.SubElement(style_el, f"{{{_SML_NS}}}fill")
    ET.SubElement(style_fill, f"{{{_SML_NS}}}fillColor", {"color": _format_rgb(slide_bg_rgb)})
    data_el = ET.SubElement(slide, f"{{{_SML_NS}}}data")

    bottom_limit = max(180, sml_canvas_h - 24)

    title_ink = _auto_contrast_ink(title_color_info[0], explicit=title_color_info[1], bg_rgb=slide_bg_rgb)
    sub_ink = _auto_contrast_ink(subtitle_color_info[0], explicit=subtitle_color_info[1], bg_rgb=slide_bg_rgb, muted=True)
    body_ink = _auto_contrast_ink(body_color_info[0], explicit=body_color_info[1], bg_rgb=slide_bg_rgb)

    clean_title = " ".join((title or f"第 {page_no} 页").split()).strip()
    title_chars_per_line = max(12, int(848 / (title_font * 1.12)))
    title_lines = max(1, math.ceil(len(clean_title) / title_chars_per_line))
    title_h = max(48, min(108, int(title_lines * (title_font * 1.55) + 14))) if emit_header_title else 0

    clean_sub = " ".join(subtitle.split()).strip() if (subtitle and emit_header_title) else ""
    sub_font = max(9, body_font)
    sub_h = 0
    if clean_sub:
        sub_cpl = max(20, int(848 / (sub_font * 1.12)))
        sub_lines = max(1, math.ceil(len(clean_sub) / sub_cpl))
        sub_h = max(32, min(76, int(sub_lines * (sub_font * 1.55) + 12)))

    # Compute initial Y preserving CSS padding-top / margin-top or flex vertical centering when space permits
    sy_flow = float(sml_canvas_h) / max(1.0, float(html_canvas_h))
    desired_top_y = max(22, round(flow_top_offset_px * sy_flow)) if flow_top_offset_px > 0 else 22
    header_stack_h = (title_h + 8 if emit_header_title else 0) + ((sub_h + 10) if clean_sub else 0)
    est_text_tbl_h = header_stack_h + (len(styled_blocks) * (body_font * 2 + 12)) + (len(tables) * 80)
    est_media_h = header_stack_h + (140 if image_rels else 0)
    est_stack_h = max(est_text_tbl_h, est_media_h, 48)
    if flow_vertical_center and desired_top_y <= 32 and not image_rels and not tables:
        desired_top_y = max(22, (sml_canvas_h - est_stack_h) // 2)
    if desired_top_y > 22:
        max_safe_top = max(22, bottom_limit - est_stack_h)
        start_y = min(desired_top_y, max_safe_top)
    else:
        start_y = 22

    used_page_title_id = False
    cursor_y = start_y
    if emit_header_title:
        t_has_card = bool(
            title_card_style
            and (
                (title_card_style.get("bg_rgb") is not None and title_card_style["bg_rgb"] != slide_bg_rgb)
                or title_card_style.get("border_rgb") is not None
            )
        )
        t_eff_bg = (
            (title_card_style["bg_rgb"] if title_card_style and title_card_style.get("bg_rgb") is not None else slide_bg_rgb)
            if t_has_card
            else slide_bg_rgb
        )
        if t_has_card and title_card_style is not None:
            _emit_box_background_shape(
                data_el,
                shape_id=f"s{page_no:02d}-title-card-bg",
                x=48,
                y=cursor_y,
                w=864,
                h=title_h,
                bg_rgb=t_eff_bg,
                border_rgb=title_card_style.get("border_rgb"),
                border_radius_px=float(title_card_style.get("border_radius_px") or 0.0),
            )
            title_ink = _auto_contrast_ink(title_color_info[0], explicit=title_color_info[1], bg_rgb=t_eff_bg)
        t_pad = 10 if t_has_card else 0
        title_el = ET.SubElement(
            data_el,
            f"{{{_SML_NS}}}shape",
            {
                "id": f"slide-{page_no:02d}-page-title",
                "type": "text",
                "topLeftX": str(48 + t_pad),
                "topLeftY": str(cursor_y + (4 if t_has_card else 0)),
                "width": str(864 - t_pad * 2),
                "height": str(max(28, title_h - (8 if t_has_card else 0))),
            },
        )
        used_page_title_id = True
        t_content = ET.SubElement(
            title_el,
            f"{{{_SML_NS}}}content",
            {
                "fontFamily": "Noto Sans CJK SC",
                "fontSize": str(title_font),
                "bold": "true",
                "color": _format_rgb(title_ink),
                "verticalAlign": "middle" if (t_has_card and title_lines == 1) else "top",
                "textAlign": title_align if title_align in {"left", "center", "right"} else "left",
            },
        )
        ET.SubElement(t_content, f"{{{_SML_NS}}}p").text = clean_title
        cursor_y += title_h + 8

    if clean_sub:
        sub_el = ET.SubElement(
            data_el,
            f"{{{_SML_NS}}}shape",
            {
                "id": f"s{page_no:02d}-subtitle",
                "type": "text",
                "topLeftX": "48",
                "topLeftY": str(cursor_y),
                "width": "864",
                "height": str(sub_h),
            },
        )
        s_content = ET.SubElement(
            sub_el,
            f"{{{_SML_NS}}}content",
            {
                "fontFamily": "Noto Sans CJK SC",
                "fontSize": str(sub_font),
                "color": _format_rgb(sub_ink),
                "verticalAlign": "top",
                "textAlign": subtitle_align if subtitle_align in {"left", "center", "right"} else "left",
            },
        )
        ET.SubElement(s_content, f"{{{_SML_NS}}}p").text = clean_sub
        cursor_y += sub_h + 10

    content_left = 48
    content_width = 556 if image_rels else 864
    if image_rels:
        media_avail_h = (bottom_limit - 2) - cursor_y
        if media_avail_h < 64:
            return slide, False
        n_imgs = len(image_rels)
        if n_imgs == 1:
            img_el = ET.SubElement(
                data_el,
                f"{{{_SML_NS}}}img",
                {
                    "id": f"s{page_no:02d}-img-1",
                    "src": f"../assets/{image_rels[0]}",
                    "topLeftX": "620",
                    "topLeftY": str(cursor_y),
                    "width": "292",
                    "height": str(min(240, media_avail_h)),
                },
            )
            ET.SubElement(img_el, f"{{{_SML_NS}}}crop", {"type": "rect"})
        else:
            cols = 2 if n_imgs >= 3 else 1
            rows_grid = math.ceil(n_imgs / cols)
            gap = 8
            cell_w = (292 - gap * (cols - 1)) // cols
            cell_h = (media_avail_h - gap * (rows_grid - 1)) // rows_grid
            if cell_h < 36:
                return slide, False
            for idx_img, rel_img in enumerate(image_rels):
                gx = 620 + (idx_img % cols) * (cell_w + gap)
                gy = cursor_y + (idx_img // cols) * (cell_h + gap)
                img_el = ET.SubElement(
                    data_el,
                    f"{{{_SML_NS}}}img",
                    {
                        "id": f"s{page_no:02d}-img-{idx_img + 1}",
                        "src": f"../assets/{rel_img}",
                        "topLeftX": str(gx),
                        "topLeftY": str(gy),
                        "width": str(cell_w),
                        "height": str(cell_h),
                    },
                )
                ET.SubElement(img_el, f"{{{_SML_NS}}}crop", {"type": "rect"})

    if tables and first_table_seq is not None:
        pre_table_blocks = [b for b in styled_blocks if int(b.get("seq", 0)) < first_table_seq]
        post_table_blocks = [b for b in styled_blocks if int(b.get("seq", 0)) >= first_table_seq]
    else:
        pre_table_blocks = []
        post_table_blocks = list(styled_blocks)

    block_seq_counter = 0

    def _emit_flow_block_segment(seg_blocks: list[dict], *, reserve_below_h: int = 0) -> bool:
        nonlocal cursor_y, block_seq_counter, used_page_title_id
        if not seg_blocks:
            return True
        seg_has_rich = any(
            (b.get("bg_rgb") is not None and b["bg_rgb"] != slide_bg_rgb)
            or b.get("border_rgb") is not None
            or b.get("is_heading")
            or (b.get("text_align") or "left") != (body_align or "left")
            for b in seg_blocks
        )
        if not seg_has_rich and reserve_below_h == 0:
            seg_lines = [" ".join((b.get("text") or "").split()).strip() for b in seg_blocks if " ".join((b.get("text") or "").split()).strip()]
            if not seg_lines:
                return True
            avail_h = bottom_limit - cursor_y
            if avail_h < 28:
                return False
            block_seq_counter += 1
            shp_id = f"slide-{page_no:02d}-page-title" if not used_page_title_id else f"s{page_no:02d}-body-{block_seq_counter}"
            used_page_title_id = True
            body_el = ET.SubElement(
                data_el,
                f"{{{_SML_NS}}}shape",
                {
                    "id": shp_id,
                    "type": "text",
                    "topLeftX": str(content_left),
                    "topLeftY": str(cursor_y),
                    "width": str(content_width),
                    "height": str(avail_h),
                },
            )
            b_content = ET.SubElement(
                body_el,
                f"{{{_SML_NS}}}content",
                {
                    "fontFamily": "Noto Sans CJK SC",
                    "fontSize": str(body_font),
                    "color": _format_rgb(body_ink),
                    "verticalAlign": "top",
                    "textAlign": body_align if body_align in {"left", "center", "right"} else "left",
                },
            )
            for line in seg_lines:
                ET.SubElement(b_content, f"{{{_SML_NS}}}p").text = line
            cursor_y = bottom_limit
            return True

        grouped_cards: list[list[dict]] = []
        for blk in seg_blocks:
            b_txt = " ".join((blk.get("text") or "").split()).strip()
            if not b_txt:
                continue
            norm_blk = {**blk, "text": b_txt}
            cid = norm_blk.get("card_id")
            if cid is not None and grouped_cards and grouped_cards[-1][0].get("card_id") == cid:
                grouped_cards[-1].append(norm_blk)
            else:
                grouped_cards.append([norm_blk])

        for grp in grouped_cards:
            block_seq_counter += 1
            head_blk = grp[0]
            has_bg = (head_blk.get("bg_rgb") is not None and head_blk["bg_rgb"] != slide_bg_rgb) or (
                head_blk.get("border_rgb") is not None
            )
            any_heading = any(g.get("is_heading") for g in grp)
            grp_font = min(max(body_font, title_font - 2), body_font + 2) if (any_heading and len(grp) == 1) else body_font
            inner_cpl = max(10, int((content_width - 28) / (grp_font * 1.15)))
            b_lines_n = sum(max(1, math.ceil(len(g["text"]) / inner_cpl)) for g in grp)
            bh = max(34 if has_bg else 26, int(b_lines_n * (grp_font * 1.55) + (16 if has_bg else 8)))
            if cursor_y + bh + reserve_below_h > bottom_limit + 6:
                return False
            eff_bg = (head_blk["bg_rgb"] if head_blk.get("bg_rgb") is not None else slide_bg_rgb) if has_bg else slide_bg_rgb
            if has_bg:
                _emit_box_background_shape(
                    data_el,
                    shape_id=f"s{page_no:02d}-card-bg-{block_seq_counter}",
                    x=content_left,
                    y=cursor_y,
                    w=content_width,
                    h=bh,
                    bg_rgb=eff_bg,
                    border_rgb=head_blk.get("border_rgb"),
                    border_radius_px=head_blk.get("border_radius_px", 0.0),
                )
            b_ink = _auto_contrast_ink(
                head_blk.get("color_rgb") or body_ink,
                explicit=bool(head_blk.get("color_explicit")),
                bg_rgb=eff_bg,
            )
            pad_in = 10 if has_bg else 0
            shp_id = f"slide-{page_no:02d}-page-title" if not used_page_title_id else f"s{page_no:02d}-card-txt-{block_seq_counter}"
            used_page_title_id = True
            t_el = ET.SubElement(
                data_el,
                f"{{{_SML_NS}}}shape",
                {
                    "id": shp_id,
                    "type": "text",
                    "topLeftX": str(content_left + pad_in),
                    "topLeftY": str(cursor_y + (4 if has_bg else 0)),
                    "width": str(content_width - pad_in * 2),
                    "height": str(max(22, bh - (8 if has_bg else 0))),
                },
            )
            grp_align = head_blk.get("text_align") or body_align or "left"
            tc_el = ET.SubElement(
                t_el,
                f"{{{_SML_NS}}}content",
                {
                    "fontFamily": "Noto Sans CJK SC",
                    "fontSize": str(grp_font),
                    "bold": "true" if (head_blk.get("bold") or any_heading) else "false",
                    "color": _format_rgb(b_ink),
                    "verticalAlign": "middle" if (has_bg and b_lines_n == 1) else "top",
                    "textAlign": grp_align if grp_align in {"left", "center", "right"} else "left",
                },
            )
            for g in grp:
                ET.SubElement(tc_el, f"{{{_SML_NS}}}p").text = g["text"]
            cursor_y += bh + 8
        return True

    if pre_table_blocks:
        if not _emit_flow_block_segment(pre_table_blocks, reserve_below_h=48 if tables else 0):
            return slide, False

    # Pre-collect secondary tables (>1st table or >6-col table) BEFORE sizing primary table
    secondary_table_lines: list[str] = []
    primary_tbl: list[list[str]] | None = None
    primary_styled_tbl: list[list[dict]] | None = None
    if tables:
        first_cols = max(len(r) for r in tables[0]) if tables[0] else 0
        if 1 <= first_cols <= 6:
            primary_tbl = tables[0]
            primary_styled_tbl = styled_tables[0] if styled_tables else None
            rest_tables = tables[1:]
        else:
            rest_tables = tables
        for tbl in rest_tables:
            for r in tbl:
                joined_row = " | ".join(" ".join(c.split()) for c in r if c and c.strip())
                if joined_row:
                    secondary_table_lines.append(joined_row)

    post_clean_lines = [" ".join((b.get("text") or "").split()).strip() for b in post_table_blocks if " ".join((b.get("text") or "").split()).strip()]
    body_cpl = max(12, int((content_width - 16) / (body_font * 1.15)))

    def _needed_body_height(b_lines: list[str]) -> int:
        if not b_lines:
            return 0
        est_wrapped = sum(max(1, math.ceil(len(ln) / body_cpl)) for ln in b_lines)
        return max(36, int(est_wrapped * (body_font * 1.55) + 16))

    extra_from_primary: list[str] = []
    if primary_tbl is not None:
        col_count = max(len(r) for r in primary_tbl)
        col_w = max(56, content_width // col_count)
        widths = [col_w] * col_count
        widths[-1] = content_width - col_w * (col_count - 1)
        row_heights: list[int] = []
        for row in primary_tbl:
            padded = (row + [""] * col_count)[:col_count]
            max_lines_in_row = 1
            for w, cell_txt in zip(widths, padded):
                cpl = max(4, int((w - 20) / (cell_font * 1.15)))
                max_lines_in_row = max(max_lines_in_row, math.ceil(max(1, len(cell_txt)) / cpl))
            row_heights.append(max(36, int(max_lines_in_row * (cell_font * 1.65) + 18)))
        tbl_h = sum(row_heights)
        pending_after_tbl = [*secondary_table_lines, *post_clean_lines]
        reserve_h = (_needed_body_height(pending_after_tbl) + 12) if pending_after_tbl else 0
        if cursor_y + tbl_h + reserve_h <= bottom_limit:
            tbl_el = ET.SubElement(
                data_el,
                f"{{{_SML_NS}}}table",
                {
                    "id": f"s{page_no:02d}-table",
                    "topLeftX": str(content_left),
                    "topLeftY": str(cursor_y),
                    "width": str(content_width),
                    "height": str(tbl_h),
                },
            )
            cols_el = ET.SubElement(tbl_el, f"{{{_SML_NS}}}colgroup")
            for w in widths:
                ET.SubElement(cols_el, f"{{{_SML_NS}}}col", {"width": str(w)})
            for r_idx, (row, rh) in enumerate(zip(primary_tbl, row_heights)):
                tr_el = ET.SubElement(tbl_el, f"{{{_SML_NS}}}tr", {"height": str(rh)})
                padded = (row + [""] * col_count)[:col_count]
                s_row_cells = (
                    (primary_styled_tbl[r_idx] + [{}] * col_count)[:col_count]
                    if (primary_styled_tbl and r_idx < len(primary_styled_tbl))
                    else [{}] * col_count
                )
                for cell_txt, cell_meta in zip(padded, s_row_cells):
                    td_el = ET.SubElement(tr_el, f"{{{_SML_NS}}}td")
                    td_fill = ET.SubElement(td_el, f"{{{_SML_NS}}}fill")
                    default_c_bg = (30, 41, 59) if r_idx == 0 else (255, 255, 255)
                    c_bg = cell_meta.get("bg_rgb") or default_c_bg
                    ET.SubElement(td_fill, f"{{{_SML_NS}}}fillColor", {"color": _format_rgb(c_bg)})
                    c_ink = _auto_contrast_ink(
                        (cell_meta.get("color_rgb") if cell_meta.get("bg_rgb") is not None else None)
                        or ((255, 255, 255) if r_idx == 0 else (15, 23, 42)),
                        explicit=bool(cell_meta.get("color_explicit")),
                        bg_rgb=c_bg,
                    )
                    c_el = ET.SubElement(
                        td_el,
                        f"{{{_SML_NS}}}content",
                        {
                            "fontFamily": "Noto Sans CJK SC",
                            "fontSize": str(cell_font),
                            "bold": "true" if (r_idx == 0 or cell_meta.get("bold")) else "false",
                            "color": _format_rgb(c_ink),
                        },
                    )
                    ET.SubElement(c_el, f"{{{_SML_NS}}}p").text = " ".join((cell_txt or "-").split())
            cursor_y += tbl_h + 12
        else:
            for r in primary_tbl:
                joined_row = " | ".join(" ".join(c.split()) for c in r if c and c.strip())
                if joined_row:
                    extra_from_primary.append(joined_row)

    table_fallback_blocks = [
        {
            "text": row_line,
            "is_heading": False,
            "color_rgb": body_color_info[0],
            "color_explicit": body_color_info[1],
            "bg_rgb": None,
            "border_rgb": None,
            "border_radius_px": 0.0,
            "card_id": None,
            "bold": False,
            "text_align": body_align,
        }
        for row_line in [*extra_from_primary, *secondary_table_lines]
    ]
    effective_post_blocks = [*table_fallback_blocks, *post_table_blocks]
    if not _emit_flow_block_segment(effective_post_blocks):
        return slide, False

    if notes:
        note_el = ET.SubElement(slide, f"{{{_SML_NS}}}note")
        note_content = ET.SubElement(note_el, f"{{{_SML_NS}}}content")
        for nline in notes:
            if nline.strip():
                ET.SubElement(note_content, f"{{{_SML_NS}}}p").text = nline.strip()
    return slide, True


def _write_legacy_sml_slide(
    *,
    stage_dir: Path,
    item: dict,
    image_rels: list[str],
    sml_canvas_w: int = 960,
    sml_canvas_h: int = 540,
) -> None:
    import dsl

    page_no = item["page"]
    positioned = item.get("positioned_items") or []
    if positioned:
        last_lint_errors: list[str] = []
        for scale_f in (1.0, 0.9, 0.8):
            candidate = _build_positioned_legacy_sml_element(
                page_no=page_no,
                slide_bg_rgb=item["slide_bg_rgb"],
                positioned_items=positioned,
                explicit_canvas_size=item["explicit_canvas_size"],
                staged_img_by_idx=image_rels,
                notes=item["notes"],
                font_scale_factor=scale_f,
                sml_canvas_w=sml_canvas_w,
                sml_canvas_h=sml_canvas_h,
            )
            deck_el = ET.Element(
                f"{{{_SML_NS}}}presentation",
                {"width": str(sml_canvas_w), "height": str(sml_canvas_h)},
            )
            deck_el.append(candidate)
            report = dsl.xml_lint.lint_xml(ET.tostring(deck_el, encoding="unicode"), f"legacy_slide_{page_no:02d}.xml")
            if report["summary"]["error_count"] == 0:
                xml_bytes = ET.tostring(candidate, encoding="utf-8", xml_declaration=True)
                (stage_dir / "slides" / f"slide_{page_no:02d}.xml").write_bytes(xml_bytes)
                return
            last_lint_errors = [
                str(iss.get("message") or iss.get("code") or "")
                for iss in (report.get("issues") or [])
                if iss.get("severity") == "error"
            ][:3]
        detail = "；".join(e for e in last_lint_errors if e) or "版面元素重叠或超出可编辑边界"
        raise ValueError(f"旧静态 HTML 第 {page_no} 页绝对定位版式无法保真转换为可编辑 PPTX（{detail}），拒绝静默改写版式")

    for title_font, body_font, cell_font in ((22, 13, 11), (20, 11, 10), (18, 10, 9), (16, 9, 8), (14, 8, 7), (13, 7, 7)):
        candidate, complete = _build_legacy_sml_element(
            page_no=page_no,
            title=item["title"],
            subtitle=item["subtitle"],
            lines=item["lines"],
            styled_blocks=item.get("styled_blocks") or [],
            tables=item["tables"],
            styled_tables=item.get("styled_tables") or [],
            image_rels=image_rels,
            notes=item["notes"],
            slide_bg_rgb=item["slide_bg_rgb"],
            title_color_info=item["title_color_info"],
            subtitle_color_info=item["subtitle_color_info"],
            body_color_info=item["body_color_info"],
            title_align=item.get("title_align") or "left",
            subtitle_align=item.get("subtitle_align") or "left",
            body_align=item.get("body_align") or "left",
            title_card_style=item.get("title_card_style"),
            emit_header_title=bool(item.get("emit_header_title", True)),
            first_table_seq=item.get("first_table_seq"),
            flow_top_offset_px=float(item.get("flow_top_offset_px") or 0.0),
            flow_vertical_center=bool(item.get("flow_vertical_center")),
            html_canvas_h=float((item.get("explicit_canvas_size") or (1600.0, 900.0))[1] or 900.0),
            title_font=title_font,
            body_font=body_font,
            cell_font=cell_font,
            sml_canvas_w=sml_canvas_w,
            sml_canvas_h=sml_canvas_h,
        )
        if not complete:
            continue
        deck_el = ET.Element(
            f"{{{_SML_NS}}}presentation",
            {"width": str(sml_canvas_w), "height": str(sml_canvas_h)},
        )
        deck_el.append(candidate)
        report = dsl.xml_lint.lint_xml(ET.tostring(deck_el, encoding="unicode"), f"legacy_slide_{page_no:02d}.xml")
        if report["summary"]["error_count"] == 0:
            xml_bytes = ET.tostring(candidate, encoding="utf-8", xml_declaration=True)
            (stage_dir / "slides" / f"slide_{page_no:02d}.xml").write_bytes(xml_bytes)
            return

    raise ValueError(f"第 {page_no} 页旧静态 HTML 正文或图片密度超出单页可编辑 PPTX 容量上限，拒绝静默删减内容")


def _stage_image_for_pptx(
    img_item: dict,
    *,
    page_no: int,
    sml_assets_dir: Path,
    sources_records: list[dict],
    file_cache: dict[Path, str],
) -> str:
    from PIL import Image

    if img_item["kind"] == "file":
        src_path: Path = img_item["path"]
        if src_path in file_cache:
            return file_cache[src_path]
        ext = src_path.suffix.lower()
        if ext in {".png", ".jpg", ".jpeg", ".webp"}:
            safe_name = f"legacy_p{page_no:02d}_{len(sources_records) + 1}{ext}"
            dst = sml_assets_dir / safe_name
            shutil.copy2(src_path, dst)
        elif ext in {".gif", ".bmp", ".tif", ".tiff"}:
            safe_name = f"legacy_p{page_no:02d}_{len(sources_records) + 1}.png"
            dst = sml_assets_dir / safe_name
            with Image.open(src_path) as im:
                im.convert("RGBA").save(dst, format="PNG")
        else:
            raise ValueError(f"旧静态 HTML 第 {page_no} 页包含暂不支持直接转换到 PPTX 的图片格式：{src_path.name}")
        file_cache[src_path] = safe_name
        sources_records.append(
            {
                "file": safe_name,
                "role": "fact_photo",
                "origin": "user_provided",
                "sha256": review.file_hash(dst),
            }
        )
        return safe_name

    mime = img_item["mime"]
    raw_bytes: bytes = img_item["bytes"]
    if mime == "image/svg+xml":
        raise ValueError(f"旧静态 HTML 第 {page_no} 页包含内联 SVG data URI 图片，请改用 PNG/JPG 位图以导出 PPTX")
    safe_name = f"legacy_p{page_no:02d}_{len(sources_records) + 1}.png"
    dst = sml_assets_dir / safe_name
    with Image.open(BytesIO(raw_bytes)) as im:
        im.convert("RGBA").save(dst, format="PNG")
    sources_records.append(
        {
            "file": safe_name,
            "role": "fact_photo",
            "origin": "user_provided",
            "sha256": review.file_hash(dst),
        }
    )
    return safe_name


def _rgb_to_hex(color_str: str, default: str = "0F172A") -> str:
    m = re.match(r"rgb\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*\)", (color_str or "").strip(), re.IGNORECASE)
    if not m:
        return default
    r, g, b = (max(0, min(255, int(m.group(i)))) for i in (1, 2, 3))
    return f"{r:02X}{g:02X}{b:02X}"


def _xml_esc(text: str) -> str:
    return html.escape(text or "", quote=True)


def _render_payload_ooxml_fallback(payload: dict, output_pptx: Path) -> dict:
    """Pure-Python OOXML .pptx packer for legacy HTML dual export when Node node_modules are absent or non-16:9."""
    emu = 12700
    pres_attrs = payload.get("attrs") or {}
    pres_w = max(200, round(float(pres_attrs.get("width", 960))))
    pres_h = max(200, round(float(pres_attrs.get("height", 540))))
    cx = pres_w * emu
    cy = pres_h * emu
    slide_nodes = [n for n in payload.get("children", []) if n.get("tag") == "slide"]
    slide_xmls: list[str] = []
    slide_rels_xmls: list[str] = []
    notes_xmls: dict[int, str] = {}
    media_entries: list[tuple[str, bytes, str]] = []  # (zip_name, bytes, ext)
    exts_seen: dict[str, str] = {}
    texts_per_slide: list[list[str]] = []

    for s_idx, s_node in enumerate(slide_nodes, 1):
        bg_hex = "F8FAFC"
        sp_chunks: list[str] = []
        rels_items: list[str] = [
            '<Relationship Id="rIdLayout" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slideLayout" Target="../slideLayouts/slideLayout1.xml"/>'
        ]
        next_shape_id = 2
        slide_texts: list[str] = []
        note_paras: list[str] = []

        for child in s_node.get("children", []):
            ctag = child.get("tag")
            if ctag == "style":
                for sub in child.get("children", []):
                    for fc in sub.get("children", []):
                        if fc.get("tag") == "fillColor":
                            bg_hex = _rgb_to_hex(fc.get("attrs", {}).get("color", ""), bg_hex)
            elif ctag == "note":
                for cnode in child.get("children", []):
                    for pnode in cnode.get("children", []):
                        if pnode.get("tag") == "p" and (pnode.get("text") or "").strip():
                            note_paras.append(pnode["text"].strip())
            elif ctag == "data":
                for elem in child.get("children", []):
                    etag = elem.get("tag")
                    ea = elem.get("attrs", {})
                    x = int(float(ea.get("topLeftX", 0))) * emu
                    y = int(float(ea.get("topLeftY", 0))) * emu
                    w = int(float(ea.get("width", 100))) * emu
                    h = int(float(ea.get("height", 40))) * emu
                    sid = next_shape_id
                    next_shape_id += 1

                    if etag == "shape":
                        stype = (ea.get("type") or "text").lower()
                        prst = "roundRect" if stype == "round-rect" else "rect"
                        fill_xml = "<a:noFill/>"
                        ln_xml = ""
                        for sub in elem.get("children", []):
                            if sub.get("tag") == "fill":
                                for fc in sub.get("children", []):
                                    if fc.get("tag") == "fillColor":
                                        f_hex = _rgb_to_hex(fc.get("attrs", {}).get("color", ""), "")
                                        if f_hex:
                                            fill_xml = f'<a:solidFill><a:srgbClr val="{f_hex}"/></a:solidFill>'
                            elif sub.get("tag") == "border":
                                ba = sub.get("attrs", {})
                                b_hex = _rgb_to_hex(ba.get("color", ""), "")
                                b_w = max(1, int(float(ba.get("width", 1)))) * emu
                                if b_hex:
                                    ln_xml = f'<a:ln w="{b_w}"><a:solidFill><a:srgbClr val="{b_hex}"/></a:solidFill></a:ln>'
                        c_el = next((c for c in elem.get("children", []) if c.get("tag") == "content"), None)
                        ca = (c_el or {}).get("attrs", {})
                        fsize = int(float(ca.get("fontSize", 14))) * 100
                        bold_attr = ' b="1"' if ca.get("bold") == "true" else ""
                        col_hex = _rgb_to_hex(ca.get("color", ""), "0F172A")
                        ta_map = {"center": "ctr", "right": "r", "left": "l"}
                        algn_val = ta_map.get((ca.get("textAlign") or "left").lower(), "l")
                        p_pr_xml = f'<a:pPr algn="{algn_val}"/>' if algn_val != "l" else ""
                        p_xmls = []
                        for pnode in (c_el or {}).get("children", []):
                            if pnode.get("tag") == "p":
                                ptxt = pnode.get("text") or ""
                                if ptxt.strip():
                                    slide_texts.append(ptxt.strip())
                                p_xmls.append(
                                    f'<a:p>{p_pr_xml}<a:r><a:rPr lang="zh-CN" sz="{fsize}"{bold_attr}>'
                                    f'<a:solidFill><a:srgbClr val="{col_hex}"/></a:solidFill></a:rPr>'
                                    f'<a:t>{_xml_esc(ptxt)}</a:t></a:r></a:p>'
                                )
                        if not p_xmls:
                            p_xmls.append("<a:p/>")
                        tx_box_attr = ' txBox="1"' if stype == "text" else ""
                        anchor_attr = ' anchor="ctr"' if (ca.get("verticalAlign") == "middle") else ""
                        sp_chunks.append(
                            f'<p:sp><p:nvSpPr><p:cNvPr id="{sid}" name="Shape {sid}"/><p:cNvSpPr{tx_box_attr}/><p:nvPr/></p:nvSpPr>'
                            f'<p:spPr><a:xfrm><a:off x="{x}" y="{y}"/><a:ext cx="{w}" cy="{h}"/></a:xfrm>'
                            f'<a:prstGeom prst="{prst}"><a:avLst/></a:prstGeom>{fill_xml}{ln_xml}</p:spPr>'
                            f'<p:txBody><a:bodyPr wrap="square"{anchor_attr}/><a:lstStyle/>{"".join(p_xmls)}</p:txBody></p:sp>'
                        )
                    elif etag == "img":
                        asset_file = Path(elem["asset"])
                        crop_node = next((c for c in elem.get("children", []) if c.get("tag") == "crop"), None)
                        if crop_node is not None:
                            from PIL import Image, ImageChops, ImageDraw, ImageOps

                            crop_attrs = crop_node.get("attrs") or {}
                            crop_type = (crop_attrs.get("type") or "rect").lower()
                            anchor = (crop_attrs.get("anchor") or "center").lower()
                            centering_map = {
                                "center": (0.5, 0.5),
                                "top": (0.5, 0.0),
                                "bottom": (0.5, 1.0),
                                "left": (0.0, 0.5),
                                "right": (1.0, 0.5),
                            }
                            px_w = max(1, round((float(ea.get("width", 100)) / 72.0) * 144.0))
                            px_h = max(1, round((float(ea.get("height", 40)) / 72.0) * 144.0))
                            with Image.open(asset_file) as src_im:
                                fitted = ImageOps.fit(
                                    src_im.convert("RGBA"),
                                    (px_w, px_h),
                                    method=Image.Resampling.LANCZOS,
                                    centering=centering_map.get(anchor, (0.5, 0.5)),
                                )
                            if crop_type in {"round-rect", "ellipse"}:
                                mask = Image.new("L", (px_w, px_h), 0)
                                draw = ImageDraw.Draw(mask)
                                if crop_type == "ellipse":
                                    draw.ellipse((0, 0, px_w - 1, px_h - 1), fill=255)
                                else:
                                    rad = min(
                                        px_w // 2,
                                        px_h // 2,
                                        max(1, round(float(crop_attrs.get("presetHandlers", 16)) * 2.0)),
                                    )
                                    draw.rounded_rectangle((0, 0, px_w - 1, px_h - 1), radius=rad, fill=255)
                                fitted.putalpha(ImageChops.multiply(fitted.getchannel("A"), mask))
                            buf_out = BytesIO()
                            fitted.save(buf_out, format="PNG")
                            raw_img = buf_out.getvalue()
                            ext = "png"
                        else:
                            raw_img = asset_file.read_bytes()
                            ext = asset_file.suffix.lower().lstrip(".") or "png"
                            if ext == "jpg":
                                ext = "jpeg"
                        mime = _MIME_BY_SUFFIX.get("." + ext, f"image/{ext}")
                        exts_seen[ext] = mime
                        media_idx = len(media_entries) + 1
                        media_name = f"image{media_idx}.{ext}"
                        media_entries.append((f"ppt/media/{media_name}", raw_img, ext))
                        rid = f"rIdImg{media_idx}"
                        rels_items.append(
                            f'<Relationship Id="{rid}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" Target="../media/{media_name}"/>'
                        )
                        sp_chunks.append(
                            f'<p:pic><p:nvPicPr><p:cNvPr id="{sid}" name="Picture {sid}"/><p:cNvPicPr/><p:nvPr/></p:nvPicPr>'
                            f'<p:blipFill><a:blip r:embed="{rid}"/><a:stretch><a:fillRect/></a:stretch></p:blipFill>'
                            f'<p:spPr><a:xfrm><a:off x="{x}" y="{y}"/><a:ext cx="{w}" cy="{h}"/></a:xfrm>'
                            f'<a:prstGeom prst="rect"><a:avLst/></a:prstGeom></p:spPr></p:pic>'
                        )
                    elif etag == "table":
                        colgroup = next((c for c in elem.get("children", []) if c.get("tag") == "colgroup"), None)
                        grid_cols = "".join(
                            f'<a:gridCol w="{int(float(col.get("attrs", {}).get("width", 100))) * emu}"/>'
                            for col in (colgroup or {}).get("children", [])
                            if col.get("tag") == "col"
                        )
                        tr_xmls = []
                        for tr in elem.get("children", []):
                            if tr.get("tag") != "tr":
                                continue
                            rh = int(float(tr.get("attrs", {}).get("height", 36))) * emu
                            tc_xmls = []
                            for td in tr.get("children", []):
                                if td.get("tag") != "td":
                                    continue
                                fill_hex = "FFFFFF"
                                for sub in td.get("children", []):
                                    if sub.get("tag") == "fill":
                                        for fc in sub.get("children", []):
                                            if fc.get("tag") == "fillColor":
                                                fill_hex = _rgb_to_hex(fc.get("attrs", {}).get("color", ""), fill_hex)
                                c_el = next((c for c in td.get("children", []) if c.get("tag") == "content"), None)
                                ca = (c_el or {}).get("attrs", {})
                                fsize = int(float(ca.get("fontSize", 11))) * 100
                                bold_attr = ' b="1"' if ca.get("bold") == "true" else ""
                                col_hex = _rgb_to_hex(ca.get("color", ""), "0F172A")
                                cell_ps = []
                                for pnode in (c_el or {}).get("children", []):
                                    if pnode.get("tag") == "p":
                                        ctxt = pnode.get("text") or ""
                                        if ctxt.strip():
                                            slide_texts.append(ctxt.strip())
                                        cell_ps.append(
                                            f'<a:p><a:r><a:rPr lang="zh-CN" sz="{fsize}"{bold_attr}>'
                                            f'<a:solidFill><a:srgbClr val="{col_hex}"/></a:solidFill></a:rPr>'
                                            f'<a:t>{_xml_esc(ctxt)}</a:t></a:r></a:p>'
                                        )
                                if not cell_ps:
                                    cell_ps.append("<a:p/>")
                                tc_xmls.append(
                                    f'<a:tc><a:txBody><a:bodyPr/><a:lstStyle/>{"".join(cell_ps)}</a:txBody>'
                                    f'<a:tcPr><a:solidFill><a:srgbClr val="{fill_hex}"/></a:solidFill></a:tcPr></a:tc>'
                                )
                            tr_xmls.append(f'<a:tr h="{rh}">{"".join(tc_xmls)}</a:tr>')
                        sp_chunks.append(
                            f'<p:graphicFrame><p:nvGraphicFramePr><p:cNvPr id="{sid}" name="Table {sid}"/>'
                            f'<p:cNvGraphicFramePr><a:graphicFrameLocks noGrp="1"/></p:cNvGraphicFramePr><p:nvPr/></p:nvGraphicFramePr>'
                            f'<p:xfrm><a:off x="{x}" y="{y}"/><a:ext cx="{w}" cy="{h}"/></p:xfrm>'
                            f'<a:graphic><a:graphicData uri="http://schemas.openxmlformats.org/drawingml/2006/table">'
                            f'<a:tbl><a:tblPr firstRow="1" bandRow="1"/><a:tblGrid>{grid_cols}</a:tblGrid>{"".join(tr_xmls)}</a:tbl>'
                            f'</a:graphicData></a:graphic></p:graphicFrame>'
                        )

        if note_paras:
            rels_items.append(
                f'<Relationship Id="rIdNotes" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/notesSlide" Target="../notesSlides/notesSlide{s_idx}.xml"/>'
            )
            np_xml = "".join(f'<a:p><a:r><a:rPr lang="zh-CN"/><a:t>{_xml_esc(np)}</a:t></a:r></a:p>' for np in note_paras)
            notes_xmls[s_idx] = (
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<p:notes xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
                'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" '
                'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main">'
                '<p:cSld><p:spTree><p:nvGrpSpPr><p:cNvPr id="1" name=""/><p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr><p:grpSpPr/>'
                f'<p:sp><p:nvSpPr><p:cNvPr id="2" name="Notes Placeholder"/><p:cNvSpPr/><p:nvPr><p:ph type="body" idx="1"/></p:nvPr></p:nvSpPr>'
                f'<p:spPr/><p:txBody><a:bodyPr/><a:lstStyle/>{np_xml}</p:txBody></p:sp>'
                '</p:spTree></p:cSld></p:notes>'
            )

        slide_xmls.append(
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<p:sld xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" '
            'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main">'
            f'<p:cSld><p:bg><p:bgPr><a:solidFill><a:srgbClr val="{bg_hex}"/></a:solidFill><a:effectLst/></p:bgPr></p:bg>'
            '<p:spTree><p:nvGrpSpPr><p:cNvPr id="1" name=""/><p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr>'
            f'<p:grpSpPr><a:xfrm><a:off x="0" y="0"/><a:ext cx="0" cy="0"/><a:chOff x="0" y="0"/><a:chExt cx="0" cy="0"/></a:xfrm></p:grpSpPr>'
            f'{"".join(sp_chunks)}</p:spTree></p:cSld></p:sld>'
        )
        slide_rels_xmls.append(
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            f'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">{"".join(rels_items)}</Relationships>'
        )
        texts_per_slide.append(slide_texts)

    default_exts = "".join(f'<Default Extension="{ext}" ContentType="{mime}"/>' for ext, mime in sorted(exts_seen.items()))
    slide_overrides = "".join(
        f'<Override PartName="/ppt/slides/slide{i}.xml" ContentType="application/vnd.openxmlformats-officedocument.presentationml.slide+xml"/>'
        for i in range(1, len(slide_xmls) + 1)
    )
    notes_overrides = "".join(
        f'<Override PartName="/ppt/notesSlides/notesSlide{i}.xml" ContentType="application/vnd.openxmlformats-officedocument.presentationml.notesSlide+xml"/>'
        for i in sorted(notes_xmls)
    )
    pres_rels = [
        '<Relationship Id="rIdMaster1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slideMaster" Target="slideMasters/slideMaster1.xml"/>',
        '<Relationship Id="rIdTheme1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/theme" Target="theme/theme1.xml"/>',
    ]
    sld_ids = []
    for i in range(1, len(slide_xmls) + 1):
        pres_rels.append(
            f'<Relationship Id="rIdSlide{i}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slide" Target="slides/slide{i}.xml"/>'
        )
        sld_ids.append(f'<p:sldId id="{255 + i}" r:id="rIdSlide{i}"/>')

    with ZipFile(output_pptx, "w") as zf:
        zf.writestr(
            "[Content_Types].xml",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            f'{default_exts}'
            '<Override PartName="/ppt/presentation.xml" ContentType="application/vnd.openxmlformats-officedocument.presentationml.presentation.main+xml"/>'
            '<Override PartName="/ppt/slideMasters/slideMaster1.xml" ContentType="application/vnd.openxmlformats-officedocument.presentationml.slideMaster+xml"/>'
            '<Override PartName="/ppt/slideLayouts/slideLayout1.xml" ContentType="application/vnd.openxmlformats-officedocument.presentationml.slideLayout+xml"/>'
            '<Override PartName="/ppt/theme/theme1.xml" ContentType="application/vnd.openxmlformats-officedocument.theme+xml"/>'
            f'{slide_overrides}{notes_overrides}</Types>',
        )
        zf.writestr(
            "_rels/.rels",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="ppt/presentation.xml"/>'
            "</Relationships>",
        )
        zf.writestr(
            "ppt/presentation.xml",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<p:presentation xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" '
            'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main">'
            '<p:sldMasterIdLst><p:sldMasterId id="2147483648" r:id="rIdMaster1"/></p:sldMasterIdLst>'
            f'<p:sldIdLst>{"".join(sld_ids)}</p:sldIdLst>'
            f'<p:sldSz cx="{cx}" cy="{cy}"/>'
            '<p:notesSz cx="6858000" cy="9144000"/></p:presentation>',
        )
        zf.writestr(
            "ppt/_rels/presentation.xml.rels",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            f'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">{"".join(pres_rels)}</Relationships>',
        )
        zf.writestr(
            "ppt/slideMasters/slideMaster1.xml",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<p:sldMaster xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" '
            'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main">'
            '<p:cSld><p:spTree><p:nvGrpSpPr><p:cNvPr id="1" name=""/><p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr><p:grpSpPr/></p:spTree></p:cSld>'
            '<p:clrMap bg1="lt1" tx1="dk1" bg2="lt2" tx2="dk2" accent1="accent1" accent2="accent2" accent3="accent3" accent4="accent4" accent5="accent5" accent6="accent6" hlink="hlink" folHlink="folHlink"/>'
            '<p:sldLayoutIdLst><p:sldLayoutId id="2147483649" r:id="rIdLayout1"/></p:sldLayoutIdLst></p:sldMaster>',
        )
        zf.writestr(
            "ppt/slideMasters/_rels/slideMaster1.xml.rels",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rIdLayout1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slideLayout" Target="../slideLayouts/slideLayout1.xml"/>'
            '<Relationship Id="rIdTheme1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/theme" Target="../theme/theme1.xml"/>'
            "</Relationships>",
        )
        zf.writestr(
            "ppt/slideLayouts/slideLayout1.xml",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<p:sldLayout xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" '
            'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" type="blank">'
            '<p:cSld name="Blank"><p:spTree><p:nvGrpSpPr><p:cNvPr id="1" name=""/><p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr><p:grpSpPr/></p:spTree></p:cSld>'
            "</p:sldLayout>",
        )
        zf.writestr(
            "ppt/slideLayouts/_rels/slideLayout1.xml.rels",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rIdMaster1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slideMaster" Target="../slideMasters/slideMaster1.xml"/>'
            "</Relationships>",
        )
        zf.writestr(
            "ppt/theme/theme1.xml",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<a:theme xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" name="Office Theme">'
            '<a:themeElements><a:clrScheme name="Office">'
            '<a:dk1><a:srgbClr val="0F172A"/></a:dk1><a:lt1><a:srgbClr val="FFFFFF"/></a:lt1>'
            '<a:dk2><a:srgbClr val="1E293B"/></a:dk2><a:lt2><a:srgbClr val="F8FAFC"/></a:lt2>'
            '<a:accent1><a:srgbClr val="2563EB"/></a:accent1><a:accent2><a:srgbClr val="0891B2"/></a:accent2>'
            '<a:accent3><a:srgbClr val="10B981"/></a:accent3><a:accent4><a:srgbClr val="F59E0B"/></a:accent4>'
            '<a:accent5><a:srgbClr val="6366F1"/></a:accent5><a:accent6><a:srgbClr val="EC4899"/></a:accent6>'
            '<a:hlink><a:srgbClr val="2563EB"/></a:hlink><a:folHlink><a:srgbClr val="7C3AED"/></a:folHlink>'
            '</a:clrScheme><a:fontScheme name="Office">'
            '<a:majorFont><a:latin typeface="Calibri"/><a:ea typeface="Noto Sans CJK SC"/><a:cs typeface=""/></a:majorFont>'
            '<a:minorFont><a:latin typeface="Calibri"/><a:ea typeface="Noto Sans CJK SC"/><a:cs typeface=""/></a:minorFont>'
            '</a:fontScheme><a:fmtScheme name="Office">'
            '<a:fillStyleLst>'
            '<a:solidFill><a:schemeClr val="phClr"/></a:solidFill>'
            '<a:solidFill><a:schemeClr val="phClr"/></a:solidFill>'
            '<a:solidFill><a:schemeClr val="phClr"/></a:solidFill>'
            '</a:fillStyleLst>'
            '<a:lnStyleLst>'
            '<a:ln w="6350"><a:solidFill><a:schemeClr val="phClr"/></a:solidFill></a:ln>'
            '<a:ln w="12700"><a:solidFill><a:schemeClr val="phClr"/></a:solidFill></a:ln>'
            '<a:ln w="19050"><a:solidFill><a:schemeClr val="phClr"/></a:solidFill></a:ln>'
            '</a:lnStyleLst>'
            '<a:effectStyleLst>'
            '<a:effectStyle><a:effectLst/></a:effectStyle>'
            '<a:effectStyle><a:effectLst/></a:effectStyle>'
            '<a:effectStyle><a:effectLst/></a:effectStyle>'
            '</a:effectStyleLst>'
            '<a:bgFillStyleLst>'
            '<a:solidFill><a:schemeClr val="phClr"/></a:solidFill>'
            '<a:solidFill><a:schemeClr val="phClr"/></a:solidFill>'
            '<a:solidFill><a:schemeClr val="phClr"/></a:solidFill>'
            '</a:bgFillStyleLst></a:fmtScheme>'
            '</a:themeElements></a:theme>',
        )
        for i, (sxml, srxml) in enumerate(zip(slide_xmls, slide_rels_xmls), 1):
            zf.writestr(f"ppt/slides/slide{i}.xml", sxml)
            zf.writestr(f"ppt/slides/_rels/slide{i}.xml.rels", srxml)
        for i, nxml in notes_xmls.items():
            zf.writestr(f"ppt/notesSlides/notesSlide{i}.xml", nxml)
            zf.writestr(
                f"ppt/notesSlides/_rels/notesSlide{i}.xml.rels",
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                f'<Relationship Id="rIdSlide" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slide" Target="../slides/slide{i}.xml"/>'
                "</Relationships>",
            )
        for zip_path, raw_b, _ext in media_entries:
            zf.writestr(zip_path, raw_b)
    return {"slides": len(slide_xmls), "texts": texts_per_slide}


def _can_use_node_renderer() -> bool:
    import dsl

    if not (dsl.ROOT / "node_modules" / "pptxgenjs").is_dir():
        return False
    try:
        dsl.find_node()
        return True
    except Exception:
        return False


def _build_legacy_pptx_to_stage(
    parsed_slides: list[dict],
    *,
    stage_temp: Path,
    deck_canvas: tuple[int, int],
    cleanup_warnings: list[dict],
) -> tuple[Path, str]:
    import dsl
    from verify import verify_pptx

    sml_root = stage_temp / "sml_deck"
    (sml_root / "slides").mkdir(parents=True, exist_ok=True)
    (sml_root / "assets").mkdir(parents=True, exist_ok=True)
    (sml_root / "qa").mkdir(parents=True, exist_ok=True)

    cw, ch = max(1, int(deck_canvas[0])), max(1, int(deck_canvas[1]))
    sml_w = 960
    sml_h = 540 if abs((cw / ch) - (16.0 / 9.0)) < 0.005 else max(240, min(1920, round(960.0 * ch / cw)))

    sources_records: list[dict] = []
    file_cache: dict[Path, str] = {}
    expected_pic_counts: list[int] = []
    for item in parsed_slides:
        page_no = item["page"]
        unconv = item.get("unconvertible_elements") or []
        if unconv:
            raise ValueError(
                f"旧静态 HTML 第 {page_no} 页包含无法保真转换为可编辑 PPTX 的图形元素（{', '.join(unconv)}），拒绝双格式静默降级"
            )
        img_rels = [
            _stage_image_for_pptx(
                img_item,
                page_no=page_no,
                sml_assets_dir=sml_root / "assets",
                sources_records=sources_records,
                file_cache=file_cache,
            )
            for img_item in (item.get("image_items") or [])
        ]
        expected_pic_counts.append(len(img_rels))
        _write_legacy_sml_slide(
            stage_dir=sml_root,
            item=item,
            image_rels=img_rels,
            sml_canvas_w=sml_w,
            sml_canvas_h=sml_h,
        )
    if sources_records:
        (sml_root / "assets" / "sources.json").write_text(
            json.dumps(sources_records, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    pending_pptx = stage_temp / "pending_presentation.pptx"
    if (sml_w, sml_h) == (960, 540):
        payload, _report = dsl.check_source(sml_root, sml_root / "qa" / "xml-lint.json")
        if _can_use_node_renderer():
            rendered = dsl.run_renderer(payload, pending_pptx, cleanup_warnings=cleanup_warnings)
        else:
            rendered = _render_payload_ooxml_fallback(payload, pending_pptx)
    else:
        root_el, origins, _files = dsl.load_source(sml_root)
        root_el.attrib["width"] = str(sml_w)
        root_el.attrib["height"] = str(sml_h)
        from xml_equivalence import normalize_chart_containers, normalize_shape_fill

        normalize_chart_containers(root_el)
        normalize_shape_fill(root_el)
        report = dsl.xml_lint.lint_xml(ET.tostring(root_el, encoding="unicode"), str(sml_root))
        if report["summary"]["error_count"]:
            errors = report["document"]["errors"] + [iss for s in report["slides"] for iss in s["errors"]]
            msgs = " ｜ ".join(iss["message"] for iss in errors[:2])
            raise ValueError(f"非 16:9 画布静态校验失败：{msgs}")
        payload = dsl.to_node(root_el, origins)
        rendered = _render_payload_ooxml_fallback(payload, pending_pptx)

    verified = verify_pptx(pending_pptx, rendered["slides"], rendered.get("texts"))
    for idx, page_stat in enumerate(verified.get("pages") or []):
        if page_stat.get("pictures", 0) < expected_pic_counts[idx]:
            raise ValueError(
                f"第 {idx + 1} 页导出 PPTX 图片数量（{page_stat.get('pictures', 0)}）少于 HTML 页面图片数量（{expected_pic_counts[idx]}）"
            )

    # Hard completeness check: verify zero visible HTML text items were dropped on any slide!
    import zipfile

    ns_a = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
    with zipfile.ZipFile(pending_pptx) as zf_chk:
        for idx, item in enumerate(parsed_slides):
            s_xml_name = f"ppt/slides/slide{idx + 1}.xml"
            if s_xml_name not in zf_chk.namelist():
                raise ValueError(f"导出 PPTX 缺少第 {idx + 1} 页 XML（{s_xml_name}）")
            s_root = ET.fromstring(zf_chk.read(s_xml_name))
            slide_norm_text = " ".join(
                " ".join((t_el.text or "").split())
                for t_el in s_root.findall(f".//{ns_a}t")
                if (t_el.text or "").strip()
            )
            for req_txt in item.get("expected_texts") or ():
                norm_req = " ".join((req_txt or "").split()).strip()
                if norm_req and norm_req not in slide_norm_text:
                    raise ValueError(
                        f"旧静态 HTML 第 {idx + 1} 页导出 PPTX 时丢失可见文本（缺失：{norm_req[:60]!r}），拒绝交付不完整文件"
                    )
    return pending_pptx, verified["sha256"]


def _verify_captured_legacy_sources(
    deck: Path,
    captured_files: dict[str, bytes],
    expected_slide_rels: list[str] | None,
) -> None:
    for rel, before_bytes in captured_files.items():
        live_path = deck / rel
        if live_path.is_symlink() or not live_path.is_file() or live_path.read_bytes() != before_bytes:
            raise ValueError(f"旧静态源文件在构建期间发生变化：{rel}")
    if expected_slide_rels is not None:
        slides_dir = deck / "slides"
        if not slides_dir.is_dir() or slides_dir.is_symlink():
            raise ValueError("旧静态源文件目录 slides/ 在构建期间发生变化")
        current_rels = [
            p.relative_to(deck).as_posix()
            for p in sorted(slides_dir.glob("slide_*.html"))
            if re.fullmatch(r"slide_\d+\.html", p.name)
        ]
        if current_rels != expected_slide_rels:
            raise ValueError("旧静态页面列表在构建期间发生变化")


def rebuild_legacy_static_deck(deck: Path, *, export_pptx: bool | None = None) -> dict:
    """Continue or rebuild a legacy static HTML deck in place without discarding HTML slides."""
    from temporary_stage import temporary_stage

    raw_deck = Path(deck)
    if raw_deck.is_symlink():
        raise ValueError("任务目录不能是符号链接")
    deck = raw_deck.resolve(strict=True)
    if not deck.is_dir():
        raise ValueError("旧静态项目续作需要存在的任务目录")

    pack_path = deck / "task_pack.json"
    pack: dict | None = None
    prev_pack_bytes: bytes | None = None
    if pack_path.exists() or pack_path.is_symlink():
        _ensure_no_symlink_inside_deck(deck, pack_path)
        prev_pack_bytes = pack_path.read_bytes()
        pack = json.loads(prev_pack_bytes.decode("utf-8-sig"))

    if export_pptx is None:
        choices = (pack or {}).get("choices") or {}
        post = choices.get("static_postprocess") or []
        want_pptx = choices.get("output") == "html_and_pptx" or ("pptx" in post)
    else:
        want_pptx = bool(export_pptx)

    slide_entries, captured_files = _discover_legacy_slide_htmls(deck)
    expected_slide_rels: list[str] | None = (
        sorted(k for k in captured_files if k.startswith("slides/slide_") and k.endswith(".html"))
        if any(k.startswith("slides/slide_") for k in captured_files)
        else None
    )
    present_meta_title: str | None = None
    present_meta_notes: dict[int, list[str]] = {}
    present_meta_titles: dict[int, str] = {}
    present_meta_canvas: tuple[int, int] | None = None
    present_meta_slide_canvases: dict[int, tuple[int, int]] = {}
    if "present.html" in captured_files:
        (
            present_meta_title,
            present_meta_notes,
            present_meta_titles,
            present_meta_canvas,
            present_meta_slide_canvases,
        ) = _extract_present_html_metadata(captured_files["present.html"].decode("utf-8-sig"))

    workspace_css_sheets: list[tuple[Path, str, str]] = []  # (css_dir, raw_css, inlined_css)
    for css_rel_cand in ("base.css", "slides/base.css"):
        cand_path = deck / css_rel_cand
        if cand_path.exists() or cand_path.is_symlink():
            _ensure_no_symlink_inside_deck(deck, cand_path)
            if cand_path.is_file():
                css_raw = cand_path.read_bytes()
                captured_files[css_rel_cand] = css_raw
                raw_s = css_raw.decode("utf-8-sig")
                inlined_s = _inline_css_urls(
                    raw_s,
                    deck=deck,
                    css_dir=cand_path.parent,
                    captured=captured_files,
                )
                workspace_css_sheets.append((cand_path.parent, raw_s, inlined_s))

    workspace_canvas = _detect_legacy_css_canvas(*(raw_s for _cdir, raw_s, _inl in workspace_css_sheets))
    default_deck_canvas = workspace_canvas or present_meta_canvas or (1600, 900)
    base_css_raw_str = workspace_css_sheets[0][1] if workspace_css_sheets else ""
    base_css_dir = workspace_css_sheets[0][0] if workspace_css_sheets else deck
    base_css_text = workspace_css_sheets[0][2] if workspace_css_sheets else ""

    deck_title = present_meta_title or deck.name
    outline_titles: dict[int, str] = {}
    outline_path = deck / "outline.md"
    if outline_path.exists() or outline_path.is_symlink():
        _ensure_no_symlink_inside_deck(deck, outline_path)
        outline_raw = outline_path.read_bytes()
        captured_files["outline.md"] = outline_raw
        outline_text = outline_raw.decode("utf-8-sig")
        h1 = re.search(r"^#\s+(.+)$", outline_text, re.MULTILINE)
        if h1:
            deck_title = h1.group(1).strip()
        try:
            outline_titles = outline_binding.page_titles(outline_text)
        except Exception:
            pass

    speech_notes = _parse_speech_notes(deck, len(slide_entries), captured_files)
    raw_slide_records: list[tuple[int, str, dict, tuple[int, int] | None]] = []

    for page_no, slide_base_dir, raw_bytes in slide_entries:
        raw_html = raw_bytes.decode("utf-8-sig")
        parser = _LegacySlideSanitizerAndExtractor(
            deck=deck,
            slide_dir=slide_base_dir,
            captured=captured_files,
        )
        parser.feed(raw_html)
        parser.close()
        inject_base = bool(base_css_text and "base.css" not in raw_html)
        extra_css = base_css_text if inject_base else ""
        sanitized = _inject_srcdoc_csp("".join(parser.out), extra_style=extra_css)

        extra_sheets = [(base_css_dir, base_css_raw_str)] if (inject_base and base_css_raw_str) else []
        extracted_dom = parser.extract_visible_slide_content(extra_stylesheets=extra_sheets)

        chart_blockers = list(extracted_dom.get("dynamic_chart_reasons") or [])
        if "<canvas>" in (extracted_dom.get("unconvertible_elements") or []) and "<canvas>" not in chart_blockers:
            chart_blockers.append("<canvas>")
        if chart_blockers:
            raise ValueError(
                f"旧静态 HTML 第 {page_no} 页包含依赖脚本绘图的动态图表或画布（{', '.join(chart_blockers)}）；"
                "沙箱静态 HTML 禁用脚本后图表将变为空白，请先将图表固化为静态图片或迁移到原生图表管线"
            )

        ew, eh = extracted_dom["explicit_canvas_size"]
        meta_sc = present_meta_slide_canvases.get(page_no)
        if ew is not None and eh is not None:
            slide_explicit_sc: tuple[int, int] | None = (round(ew), round(eh))
        elif meta_sc is not None:
            slide_explicit_sc = meta_sc
        else:
            slide_explicit_sc = None
        raw_slide_records.append((page_no, sanitized, extracted_dom, slide_explicit_sc))

    explicit_unique = {sc for _p, _s, _d, sc in raw_slide_records if sc is not None}
    if workspace_canvas is not None:
        shared_unspecified_canvas = workspace_canvas
    elif present_meta_canvas is not None:
        shared_unspecified_canvas = present_meta_canvas
    elif len(explicit_unique) == 1:
        shared_unspecified_canvas = next(iter(explicit_unique))
    else:
        unspec_positioned: list[dict] = []
        for _p, _s, dom_rec, sc in raw_slide_records:
            if sc is None and dom_rec.get("positioned_items"):
                unspec_positioned.extend(dom_rec["positioned_items"])
        if unspec_positioned:
            inf_w, inf_h = _infer_positioned_canvas_size(unspec_positioned, (None, None))
            shared_unspecified_canvas = (round(inf_w), round(inf_h))
        else:
            shared_unspecified_canvas = default_deck_canvas

    player_slides: list[dict] = []
    parsed_for_pptx: list[dict] = []
    resolved_slide_canvases: list[tuple[int, int]] = []

    for page_no, sanitized, extracted_dom, slide_explicit_sc in raw_slide_records:
        slide_cw, slide_ch = slide_explicit_sc if slide_explicit_sc is not None else shared_unspecified_canvas
        resolved_slide_canvases.append((slide_cw, slide_ch))

        headings = [txt for _tag, txt in extracted_dom["headings"] if txt]
        heading_colors = extracted_dom.get("heading_colors") or []
        raw_sblocks = [sb for sb in (extracted_dom.get("styled_blocks") or []) if (sb.get("text") or "").strip()]
        default_align = extracted_dom.get("flow_default_align") or "left"

        promoted_seqs: set[int] = set()
        title_align = default_align
        subtitle_align = default_align
        title_card_style: dict | None = None
        emit_header_title = True

        if (
            raw_sblocks
            and raw_sblocks[0].get("is_heading")
            and not extracted_dom.get("table_before_first_block")
        ):
            t_blk = raw_sblocks[0]
            title = t_blk["text"]
            promoted_seqs.add(int(t_blk["seq"]))
            title_align = t_blk.get("text_align") or default_align
            title_color_info = (t_blk["color_rgb"], bool(t_blk["color_explicit"]))
            if t_blk.get("bg_rgb") is not None or t_blk.get("border_rgb") is not None:
                title_card_style = {
                    "bg_rgb": t_blk.get("bg_rgb"),
                    "border_rgb": t_blk.get("border_rgb"),
                    "border_radius_px": t_blk.get("border_radius_px", 0.0),
                }
            if (
                len(raw_sblocks) > 1
                and raw_sblocks[1].get("is_heading")
                and raw_sblocks[1].get("bg_rgb") is None
                and raw_sblocks[1].get("border_rgb") is None
                and (not extracted_dom.get("table_insert_seqs") or extracted_dom["table_insert_seqs"][0] > int(raw_sblocks[1]["seq"]))
            ):
                sub_blk = raw_sblocks[1]
                subtitle = sub_blk["text"]
                promoted_seqs.add(int(sub_blk["seq"]))
                subtitle_align = sub_blk.get("text_align") or default_align
                subtitle_color_info = (sub_blk["color_rgb"], bool(sub_blk["color_explicit"]))
            else:
                subtitle = ""
                subtitle_color_info = (extracted_dom["body_color_rgb"], extracted_dom["body_color_explicit"])
        else:
            ext_title = outline_titles.get(page_no) or present_meta_titles.get(page_no)
            title = ext_title or (headings[0] if headings else f"第 {page_no} 页")
            subtitle = ""
            if raw_sblocks and ext_title is None:
                # Slide begins with non-heading block or table before first heading: emit blocks in exact DOM order without duplicating headings[0]!
                emit_header_title = False
            title_color_info = (
                heading_colors[0]
                if heading_colors
                else (extracted_dom["body_color_rgb"], extracted_dom["body_color_explicit"])
            )
            subtitle_color_info = (extracted_dom["body_color_rgb"], extracted_dom["body_color_explicit"])

        body_color_info = (extracted_dom["body_color_rgb"], extracted_dom["body_color_explicit"])
        filtered_styled_blocks = [sb for sb in raw_sblocks if int(sb["seq"]) not in promoted_seqs]
        body_lines = [sb["text"] for sb in filtered_styled_blocks if sb.get("text")]
        tbl_seqs = extracted_dom.get("table_insert_seqs") or []
        first_table_seq = int(tbl_seqs[0]) if tbl_seqs else None

        expected_texts: list[str] = []
        if extracted_dom.get("positioned_items"):
            for p_it in extracted_dom["positioned_items"]:
                if p_it.get("kind") == "table":
                    for t_row in p_it.get("rows") or ():
                        for t_cell in t_row:
                            if t_cell and t_cell.strip():
                                expected_texts.append(t_cell)
                else:
                    for p_para in p_it.get("paragraphs") or ():
                        if p_para and p_para.strip():
                            expected_texts.append(p_para)
        else:
            if emit_header_title and (headings or outline_titles.get(page_no) or present_meta_titles.get(page_no)):
                expected_texts.append(title)
            if subtitle:
                expected_texts.append(subtitle)
            for sb in filtered_styled_blocks:
                if sb.get("text"):
                    expected_texts.append(sb["text"])
            for tbl_plain in extracted_dom["tables"]:
                for t_row in tbl_plain:
                    for t_cell in t_row:
                        if t_cell and t_cell.strip():
                            expected_texts.append(t_cell)

        notes = extracted_dom["notes"] or speech_notes.get(page_no) or present_meta_notes.get(page_no, [])

        player_slides.append(
            {
                "page": page_no,
                "title": title,
                "srcdoc": sanitized,
                "text_lines": [title, *([subtitle] if subtitle else []), *body_lines[:20]],
                "notes": notes,
                "canvas_width": slide_cw,
                "canvas_height": slide_ch,
            }
        )
        parsed_for_pptx.append(
            {
                "page": page_no,
                "title": title,
                "subtitle": subtitle,
                "lines": body_lines,
                "styled_blocks": filtered_styled_blocks,
                "tables": extracted_dom["tables"],
                "styled_tables": extracted_dom.get("styled_tables") or [],
                "image_items": extracted_dom["image_items"],
                "positioned_items": extracted_dom.get("positioned_items") or [],
                "slide_bg_rgb": extracted_dom["slide_bg_rgb"],
                "title_color_info": title_color_info,
                "subtitle_color_info": subtitle_color_info,
                "body_color_info": body_color_info,
                "title_align": title_align,
                "subtitle_align": subtitle_align,
                "body_align": default_align,
                "title_card_style": title_card_style,
                "emit_header_title": emit_header_title,
                "first_table_seq": first_table_seq,
                "flow_top_offset_px": float(extracted_dom.get("flow_top_offset_px") or 0.0),
                "flow_vertical_center": bool(extracted_dom.get("flow_vertical_center")),
                "explicit_canvas_size": (float(slide_cw), float(slide_ch)),
                "unconvertible_elements": extracted_dom["unconvertible_elements"],
                "expected_texts": expected_texts,
                "notes": notes,
            }
        )

    deck_canvas = resolved_slide_canvases[0] if resolved_slide_canvases else default_deck_canvas
    if want_pptx and len(set(resolved_slide_canvases)) > 1:
        raise ValueError(
            f"旧静态项目各页画布尺寸不一致（{sorted(set(resolved_slide_canvases))}），无法导出单一画布尺寸的可编辑 PPTX"
        )

    source_manifest = {
        rel: _sha256_bytes(data)
        for rel, data in sorted(captured_files.items())
    }
    legacy_sources_sha256 = _sha256_bytes(
        json.dumps(source_manifest, sort_keys=True, separators=(",", ":")).encode("utf-8")
    )

    html_path = _safe_output_file_inside_deck(deck, (), "present.html")
    pptx_target_path = _safe_output_file_inside_deck(deck, (), "presentation.pptx") if want_pptx else None
    html_bytes = _build_player_html(
        deck_title=deck_title,
        slides=player_slides,
        mode="legacy_html",
        source_fingerprint=legacy_sources_sha256,
        canvas_size=deck_canvas,
    ).encode("utf-8")
    html_sha = _sha256_bytes(html_bytes)

    qa_root_existed_before = (deck / "qa").exists()
    qa_stage_root = _safe_mkdir_inside_deck(deck, "qa")
    qa_static_json = _safe_output_file_inside_deck(deck, ("qa",), "static-html.json")
    qa_pub_json = _safe_output_file_inside_deck(deck, ("qa",), "publication-plan.json")
    deliveries_root_existed_before = (deck / "deliveries").exists()

    def _atomic_write_win_safe(target: Path, data: bytes) -> None:
        import os as _os
        import time

        last_err: PermissionError | None = None
        attempts = 4 if _os.name == "nt" else 1
        for attempt in range(attempts):
            try:
                outline_binding._atomic_write(target, data)
                return
            except PermissionError as exc:
                last_err = exc
                if attempt + 1 < attempts:
                    time.sleep(0.04 * (attempt + 1))
        assert last_err is not None
        raise last_err

    def _restore_or_unlink(target: Path | None, prev_bytes: bytes | None) -> None:
        if target is None:
            return
        try:
            if prev_bytes is not None:
                if target.is_file():
                    try:
                        if target.read_bytes() == prev_bytes:
                            return
                    except OSError:
                        pass
                _atomic_write_win_safe(target, prev_bytes)
            else:
                target.unlink(missing_ok=True)
        except OSError:
            pass

    cleanup_warnings: list[dict] = []
    with temporary_stage(prefix=".legacy-html-pptx-", parent=qa_stage_root, cleanup_warnings=cleanup_warnings) as stage_temp:
        pending_html = stage_temp / "pending_present.html"
        pending_html.write_bytes(html_bytes)

        pending_pptx: Path | None = None
        pending_pptx_bytes: bytes | None = None
        pptx_sha: str | None = None
        if want_pptx:
            pending_pptx, pptx_sha = _build_legacy_pptx_to_stage(
                parsed_for_pptx,
                stage_temp=stage_temp,
                deck_canvas=deck_canvas,
                cleanup_warnings=cleanup_warnings,
            )
            pending_pptx_bytes = pending_pptx.read_bytes()

        # Verify zero TOCTOU mutations BEFORE writing any delivery or overwriting workspace artifacts!
        _verify_captured_legacy_sources(deck, captured_files, expected_slide_rels)

        key_material = f"legacy:{legacy_sources_sha256}:{html_sha}:{pptx_sha or 'html_only'}"
        delivery_key = hashlib.sha256(key_material.encode("ascii")).hexdigest()
        cand_delivery_dir = deck / "deliveries" / delivery_key
        delivery_existed_before = cand_delivery_dir.exists()
        prev_pub_html = (cand_delivery_dir / "present.html").read_bytes() if (cand_delivery_dir / "present.html").is_file() else None
        prev_pub_pptx = (
            (cand_delivery_dir / "presentation.pptx").read_bytes()
            if (cand_delivery_dir / "presentation.pptx").is_file()
            else None
        )
        prev_html_bytes = html_path.read_bytes() if html_path.is_file() else None
        prev_pptx_bytes = (
            pptx_target_path.read_bytes() if (pptx_target_path is not None and pptx_target_path.is_file()) else None
        )
        prev_qa_static_bytes = qa_static_json.read_bytes() if qa_static_json.is_file() else None
        prev_qa_pub_bytes = qa_pub_json.read_bytes() if qa_pub_json.is_file() else None

        delivery_dir: Path | None = None
        pptx_path: Path | None = None
        try:
            delivery_dir = _safe_mkdir_inside_deck(deck, "deliveries", delivery_key)
            pub_html = delivery_dir / "present.html"
            _stage_verified_copy(pending_html, pub_html, html_sha, "HTML", delivery_dir)
            publish_calls = [{"path": str(pub_html), "action": "publish"}]
            evidence: dict[str, dict] = {
                "html": {"path": str(pub_html), "sha256": html_sha},
                "legacy_sources": {"sha256": legacy_sources_sha256, "files": source_manifest},
            }

            if want_pptx and pending_pptx is not None and pptx_sha is not None and pptx_target_path is not None:
                pub_pptx = delivery_dir / "presentation.pptx"
                _stage_verified_copy(pending_pptx, pub_pptx, pptx_sha, "PPTX", delivery_dir)
                publish_calls.append({"path": str(pub_pptx), "action": "publish"})
                evidence["pptx"] = {"path": str(pub_pptx), "sha256": pptx_sha}

            if review.file_hash(pub_html) != html_sha or (
                want_pptx and pptx_sha is not None and review.file_hash(delivery_dir / "presentation.pptx") != pptx_sha
            ):
                raise ValueError("待发布静态交付副本在核验期间发生改变")

            # Final TOCTOU check immediately before atomic commit to workspace artifacts
            _verify_captured_legacy_sources(deck, captured_files, expected_slide_rels)

            _atomic_write_win_safe(html_path, html_bytes)
            if want_pptx and pending_pptx_bytes is not None and pptx_target_path is not None:
                _atomic_write_win_safe(pptx_target_path, pending_pptx_bytes)
                pptx_path = pptx_target_path

            receipt = {
                "ok": True,
                "mode": "legacy_html",
                "ready_to_publish": True,
                "canvas": {"width": deck_canvas[0], "height": deck_canvas[1]},
                "html": str(html_path),
                "html_sha256": html_sha,
                "pptx": str(pptx_path) if pptx_path else None,
                "pptx_sha256": pptx_sha,
                "legacy_sources_sha256": legacy_sources_sha256,
                "slide_count": len(player_slides),
                "publish_artifact_calls": publish_calls,
                "publication_evidence": evidence,
            }
            _atomic_write_win_safe(
                qa_static_json,
                (json.dumps(receipt, ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
            )
            _atomic_write_win_safe(
                qa_pub_json,
                (
                    json.dumps(
                        {"publish_artifact_calls": publish_calls, "publication_evidence": evidence},
                        ensure_ascii=False,
                        indent=2,
                    )
                    + "\n"
                ).encode("utf-8"),
            )

            if pack is not None:
                state = pack.setdefault("state", {})
                artifacts = state.setdefault("artifacts", {})
                artifacts["html"] = str(html_path)
                if pptx_path is not None:
                    artifacts["pptx"] = str(pptx_path)
                state.update(status="ready_to_publish", last_error=None)
                _atomic_write_win_safe(
                    pack_path,
                    (json.dumps(pack, ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
                )
        except Exception:
            _restore_or_unlink(html_path, prev_html_bytes)
            _restore_or_unlink(pptx_target_path, prev_pptx_bytes)
            _restore_or_unlink(qa_static_json, prev_qa_static_bytes)
            _restore_or_unlink(qa_pub_json, prev_qa_pub_bytes)
            if pack is not None:
                _restore_or_unlink(pack_path, prev_pack_bytes)
            if delivery_dir is not None:
                if delivery_existed_before:
                    _restore_or_unlink(delivery_dir / "present.html", prev_pub_html)
                    _restore_or_unlink(delivery_dir / "presentation.pptx", prev_pub_pptx)
                else:
                    shutil.rmtree(delivery_dir, ignore_errors=True)
                    if not deliveries_root_existed_before and (deck / "deliveries").is_dir():
                        try:
                            (deck / "deliveries").rmdir()
                        except OSError:
                            pass
            raise

    if not qa_root_existed_before and not any(qa_stage_root.iterdir()):
        try:
            qa_stage_root.rmdir()
        except OSError:
            pass

    return receipt
