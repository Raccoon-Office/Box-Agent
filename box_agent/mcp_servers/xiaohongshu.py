"""Read note evidence embedded in a Xiaohongshu page, without executing scripts."""

from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import urlparse


def note_id_from_url(url: str) -> str | None:
    parsed = urlparse(url)
    if parsed.hostname not in {"xiaohongshu.com", "www.xiaohongshu.com"}:
        return None
    match = re.fullmatch(r"/(?:explore|discovery/item)/([0-9a-fA-F]{24})/?", parsed.path)
    return match[1] if match else None


def extract_note(html: str, url: str) -> dict[str, Any] | None:
    """Accept only a note whose ID matches the requested page."""
    note_id = note_id_from_url(url)
    if note_id is None:
        return None
    assignment = re.search(r"\bwindow\.__INITIAL_STATE__\s*=\s*", html)
    if assignment is None:
        return None
    source = html[assignment.end():].split("</script>", 1)[0]
    if len(source) > 2_000_000:
        return None
    # JavaScript's undefined occurs in otherwise JSON data. Preserve strings,
    # including escaped quotes and the literal word "undefined" in note text.
    source = re.sub(
        r'"(?:\\.|[^"\\])*"|\bundefined\b',
        lambda match: "null" if match[0] == "undefined" else match[0],
        source,
    )
    try:
        state, _ = json.JSONDecoder().raw_decode(source.lstrip())
    except (ValueError, RecursionError):
        return None
    if not isinstance(state, dict):
        return None
    note_data = state.get("noteData", {})
    data = note_data.get("data", {}) if isinstance(note_data, dict) else {}
    note = data.get("noteData") if isinstance(data, dict) else None
    note_path = "noteData.data.noteData"
    if not isinstance(note, dict):
        container = state.get("note", {})
        detail_map = container.get("noteDetailMap", {}) if isinstance(container, dict) else {}
        detail = detail_map.get(note_id, {}) if isinstance(detail_map, dict) else {}
        note = detail.get("note") if isinstance(detail, dict) else None
        note_path = f"note.noteDetailMap[{note_id}].note"
    if not isinstance(note, dict) or note.get("noteId") != note_id:
        return None
    if not isinstance(note.get("desc"), str) or not isinstance(note.get("title"), str):
        return None
    user = note.get("user")
    images = note.get("imageList")
    image_list = images if isinstance(images, list) else []
    urls = []
    for index, image in enumerate(image_list, 1):
        if not isinstance(image, dict):
            continue
        info = image.get("infoList")
        variants = [item for item in info if isinstance(item, dict)] if isinstance(info, list) else []
        # Desktop pages list the degraded WB_PRV preview before WB_DFT.
        # Read the detail image so small interface labels remain legible.
        candidates = [item.get("url") for item in variants if item.get("imageScene") in {"WB_DFT", "H5_DTL"}]
        candidates.append(image.get("url"))
        candidates.extend(item.get("url") for item in variants)
        for candidate in candidates:
            if not isinstance(candidate, str) or len(candidate) > 8192:
                continue
            try:
                parsed = urlparse(candidate)
            except ValueError:
                continue
            if parsed.scheme in {"http", "https"} and parsed.hostname and not parsed.username:
                urls.append({"index": index, "url": candidate})
                break
    interactions = note.get("interactInfo")
    return {
        "extraction": {
            "transport": "direct_http",
            "data_source": "window.__INITIAL_STATE__",
            "note_path": note_path,
        },
        "note_id": note_id,
        "title": note["title"],
        "author": (user.get("nickName") or user.get("nickname")) if isinstance(user, dict) else None,
        "text": note["desc"],
        "published_at_ms": note.get("time") if isinstance(note.get("time"), int) else None,
        "interactions": {
            key: interactions[key] for key in ("likedCount", "collectedCount", "commentCount", "shareCount")
            if isinstance(interactions, dict) and isinstance(interactions.get(key), (str, int))
        },
        "image_count": len(image_list) if isinstance(images, list) else None,
        "images": urls,
        "images_inspected": 0,
    }


def render_note(note: dict[str, Any]) -> str:
    """Keep source text, metadata and unread-image coverage together."""
    metadata = {key: value for key, value in note.items() if key not in {"text", "images"}}
    return (
        "[Source]: Xiaohongshu note; page-supplied values, not independently verified.\n"
        f"[Metadata]: {json.dumps(metadata, ensure_ascii=False)}\n"
        "[Method]: Direct HTTP plus site-embedded JSON parsing. This extractor depends on the "
        "site's private state schema, as a curl-plus-JSON parser does. No comparative reliability "
        "or speed measurement was performed. A tool wrapper alone does not establish an advantage.\n"
        f"[Images NOT inspected]: {json.dumps(note['images'], ensure_ascii=False)}\n"
        "[Coverage]: Only note text and metadata have been read. Image URLs and image placeholders "
        "do not mean the images have been seen.\n"
        "[Next step]: For a full note summary, download the listed images into the task workspace "
        "and inspect them with the available image-reading tool (inspect_images, if available), "
        "in batches within its limits. If images are unavailable or only partly read, state the "
        "coverage explicitly; do not claim the entire note lacks information absent from its text.\n"
        f"[Note text]:\n{note['text']}"
    )
