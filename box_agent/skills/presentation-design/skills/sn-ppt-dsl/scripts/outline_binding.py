"""Bind editable page sources to one approved outline and task contract."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
import unicodedata
from uuid import uuid4
import xml.etree.ElementTree as ET


STATE = Path("qa/outline-binding.json")
SCHEMA = "ppt_outline_binding_v1"
IDENTITY = ("revision", "outline_sha256", "contract_sha256")
OUTLINE_PAGE = re.compile(r"^## 第[ \t]*(\d+)[ \t]*页([^\r\n]*)", re.M)
PAGE_FILE = re.compile(r"slide_(\d+)\.xml")
DIGEST = re.compile(r"[0-9a-f]{64}")
COMPACT_TITLE_POLICY = "compact-v1"
TITLE_MARKER = re.compile(r"(?:slide-[0-9]+-)?page-title")


def _json_bytes(value: dict) -> bytes:
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")


def _atomic_write(path: Path, data: bytes) -> None:
    temporary = None
    try:
        with NamedTemporaryFile(dir=path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(data)
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


@contextmanager
def write_lock(deck: Path) -> Iterator[None]:
    """Serialize cooperating freeze, page submission and publication commands."""
    directory = deck / STATE.parent
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / ".outline-binding.lock").open("a+b") as stream:
        if os.name == "nt":
            from msvcrt import LK_LOCK, LK_UNLCK, locking

            stream.seek(0)
            locking(stream.fileno(), LK_LOCK, 1)
            try:
                yield
            finally:
                stream.seek(0)
                locking(stream.fileno(), LK_UNLCK, 1)
        else:
            from fcntl import LOCK_EX, LOCK_UN, flock

            flock(stream.fileno(), LOCK_EX)
            try:
                yield
            finally:
                flock(stream.fileno(), LOCK_UN)


def _outline_pages(outline: str) -> Iterator[tuple[int, str]]:
    for number, tail in OUTLINE_PAGE.findall(outline):
        title = ""
        if tail.startswith((" ", "\t", "：", ":")):
            title = tail.lstrip(" \t")
            if title.startswith(("：", ":")):
                title = title[1:].lstrip(" \t")
            title = re.sub(r"[ \t]+#+[ \t]*$", "", title).strip()
        yield int(number), title


def page_titles(outline: str) -> dict[int, str]:
    """Read visible headings in the colon and older space-separated formats."""
    return {page: title for page, title in _outline_pages(outline) if title}


def _task_pack(deck: Path) -> dict:
    pack_path = deck / "task_pack.json"
    pack = json.loads(pack_path.read_text(encoding="utf-8")) if pack_path.exists() else {}
    if not isinstance(pack, dict) or not isinstance(pack.get("choices", {}), dict):
        raise ValueError("task_pack.json 的任务约束无效")
    return pack


def _uses_compact_titles(contract: object) -> bool:
    return isinstance(contract, dict) and contract.get("title_policy") == COMPACT_TITLE_POLICY


def uses_compact_titles(deck: Path) -> bool:
    return _uses_compact_titles(_task_pack(deck).get("task_contract"))


def _validate_compact_titles(headings: list[tuple[int, str]], contract: dict) -> None:
    locks = contract.get("locked_title_sha256", {})
    allowed = {str(page) for page, _ in headings}
    if not isinstance(locks, dict) or any(
        page not in allowed or not isinstance(value, str) or not DIGEST.fullmatch(value)
        for page, value in locks.items()
    ):
        raise ValueError("locked_title_sha256 须为大纲页码到完整原题 SHA-256 的映射")
    errors = []
    for page, title in headings:
        locked = locks.get(str(page))
        if not title:
            errors.append(f"第 {page} 页缺少标题，使用‘## 第 N 页：标题’")
        elif locked is not None:
            if sha256(title.encode("utf-8")).hexdigest() != locked:
                errors.append(f"第 {page} 页标题与锁定原题不符，须保留完整原文")
        else:
            units = sum(2 if unicodedata.east_asian_width(char) in {"W", "F", "A"} else 1
                        for char in title if not unicodedata.combining(char))
            if units > 36:
                errors.append(f"第 {page} 页标题 {units / 2:g} 等宽字，超过 18")
    if errors:
        raise ValueError("；".join(errors) + "。普通标题宜为 4–12 字，完整主张放入「核心信息」和"
                         "页面 subtitle/takeaway；用户锁定原题保留原文。")


def _inputs(deck: Path) -> dict:
    if not deck.is_dir():
        raise ValueError("大纲绑定需要任务目录")
    outline = (deck / "outline.md").read_bytes()
    headings = list(_outline_pages(outline.decode("utf-8-sig")))
    pages = [page for page, _ in headings]
    if not pages or pages != list(range(1, len(pages) + 1)):
        raise ValueError("大纲须按顺序使用连续的‘## 第 N 页’标题")
    pack = _task_pack(deck)
    contract = {key: pack[key] for key in ("deck_id", "params", "request", "task_contract") if key in pack}
    if _uses_compact_titles(contract.get("task_contract")):
        _validate_compact_titles(headings, contract["task_contract"])
    # Build itself updates output selection and phase metadata.
    contract["choices"] = {
        key: value for key, value in pack.get("choices", {}).items()
        if key not in {"output", "static_postprocess"}
    }
    return {
        "outline_sha256": sha256(outline).hexdigest(),
        "contract_sha256": sha256(_json_bytes(contract)).hexdigest(),
        "page_numbers": pages,
    }


def read_binding(deck: Path) -> dict | None:
    """Return only persisted state. Legacy directories never acquire a receipt here."""
    path = deck / STATE
    try:
        state = json.loads(path.read_bytes())
    except FileNotFoundError:
        return None
    if not isinstance(state, dict) or state.get("schema_version") != SCHEMA:
        raise ValueError("大纲绑定记录格式无效")
    revision = state.get("revision")
    pages = state.get("page_numbers")
    receipts = state.get("page_sha256")
    if not isinstance(revision, str) or not re.fullmatch(r"[0-9a-f]{32}", revision):
        raise ValueError("大纲绑定修订无效")
    if (not isinstance(pages, list) or not pages or any(type(page) is not int for page in pages)
            or pages != list(range(1, len(pages) + 1))):
        raise ValueError("大纲绑定页序无效")
    allowed = {str(page) for page in pages}
    if (not isinstance(receipts, dict)
            or any(not isinstance(state.get(key), str) or not DIGEST.fullmatch(state[key]) for key in IDENTITY[1:])
            or any(key not in allowed or not isinstance(value, str) or not DIGEST.fullmatch(value)
                   for key, value in receipts.items())):
        raise ValueError("大纲绑定记录内容无效")
    return state


def inspect_inputs(deck: Path) -> dict:
    current = read_binding(deck)
    return {**_inputs(deck), "binding_revision": current["revision"] if current else None}


def freeze_outline(deck: Path, outline_sha256: str, contract_sha256: str,
                   previous_revision: str | None = None) -> dict:
    """Persist an explicitly approved fingerprint, without signing existing pages."""
    if not deck.is_dir():
        raise ValueError("冻结大纲需要任务目录")
    with write_lock(deck):
        current = read_binding(deck)
        if previous_revision != (current["revision"] if current else None):
            raise ValueError("大纲绑定修订已过期，请重新读取后再确认")
        inputs = _inputs(deck)
        if outline_sha256 != inputs["outline_sha256"] or contract_sha256 != inputs["contract_sha256"]:
            raise ValueError("大纲或任务约束与已确认指纹不符，请重新确认")
        if current and all(current[key] == value for key, value in inputs.items()):
            return current
        state = {"schema_version": SCHEMA, "revision": uuid4().hex, **inputs, "page_sha256": {}}
        _atomic_write(deck / STATE, _json_bytes(state))
        return state


def _require_current_inputs(deck: Path, state: dict) -> dict:
    inputs = _inputs(deck)
    if any(state[key] != value for key, value in inputs.items()):
        raise ValueError("大纲或任务约束已更改，当前页面绑定已过期，请重新确认并提交受审页面")
    return {key: state[key] for key in IDENTITY}


def validate_free_title(slide: ET.Element, page: int, expected: str) -> None:
    title_id = f"slide-{page:02d}-page-title"
    body = slide.find("{*}data")
    shapes = [] if body is None else [
        shape for shape in body.findall(".//{*}shape") if TITLE_MARKER.fullmatch(shape.get("id", ""))
    ]
    if len(shapes) != 1 or shapes[0].get("id") != title_id:
        raise ValueError(f"第 {page} 页自由稿须有且仅有一个 id='{title_id}' 的原生文字标题")
    paragraphs = shapes[0].findall("{*}content/{*}p")
    parts = ["".join(para.itertext()).strip() for para in paragraphs]
    remaining = expected
    for part in parts:
        remaining = remaining.lstrip()
        if not remaining.startswith(part):
            break
        remaining = remaining[len(part):]
    else:
        if any(parts) and not remaining.strip():
            return
    raise ValueError(f"第 {page} 页自由稿的 {title_id} 与批准大纲不符，应为 {expected!r}")


def bind_pages(deck: Path, revision: str, pages: Mapping[int, bytes], *,
               generated: bool = False,
               validate_write: Callable[[], None] | None = None,
               write_metadata: Callable[[], None] | None = None) -> dict:
    """Submit staged sources under an explicit dispatch revision; do not infer one."""
    if not deck.is_dir() or not revision or not pages:
        raise ValueError("提交页面需要任务目录、派工修订和至少一页源文件")
    with write_lock(deck):
        state = read_binding(deck)
        if state is None or state["revision"] != revision:
            raise ValueError("页面派工修订已过期，拒绝覆盖当前页面")
        _require_current_inputs(deck, state)
        if any(type(page) is not int or page not in state["page_numbers"] for page in pages):
            raise ValueError("提交页面不在已批准的大纲页序中")
        titles = (page_titles((deck / "outline.md").read_text(encoding="utf-8-sig"))
                  if not generated and uses_compact_titles(deck) else None)
        for page, data in pages.items():
            text = data.decode("utf-8")
            if "<!DOCTYPE" in text or "<!ENTITY" in text:
                raise ValueError(f"第 {page} 页不支持 DTD 或外部实体")
            try:
                element = ET.fromstring(text)
            except ET.ParseError as exc:
                raise ValueError(f"第 {page} 页 XML 解析失败：{exc}") from exc
            if element.tag.rsplit("}", 1)[-1] != "slide":
                raise ValueError(f"第 {page} 页 XML 根元素必须是 slide")
            if titles is not None:
                validate_free_title(element, page, titles.get(page, ""))
        directory = deck / "slides"
        if directory.resolve().parent != deck.resolve():
            raise ValueError("slides/ 必须位于当前任务目录")
        if validate_write is not None:
            validate_write()
        directory.mkdir(exist_ok=True)
        for page, data in pages.items():
            _atomic_write(directory / f"slide_{page:02}.xml", data)
            state["page_sha256"][str(page)] = sha256(data).hexdigest()
        if write_metadata is not None:
            write_metadata()
        _require_current_inputs(deck, state)
        # If a write fails before this receipt, subsequent checks fail closed.
        _atomic_write(deck / STATE, _json_bytes(state))
        return {"binding_revision": revision, "pages": sorted(pages)}


def validate_bound_pages(deck: Path, captured: Mapping[Path, bytes], *, complete: bool) -> dict | None:
    state = read_binding(deck)
    if state is None:
        return None
    identity = _require_current_inputs(deck, state)
    pages = []
    for path, data in captured.items():
        if path.parent != deck / "slides":
            continue
        match = PAGE_FILE.fullmatch(path.name)
        if match is None:
            raise ValueError(f"无效的已绑定页面文件：{path.name}")
        page = int(match[1])
        if path.name != f"slide_{page:02}.xml" or page not in state["page_numbers"]:
            raise ValueError(f"第 {page} 页不符合已批准的页序或标准文件名")
        if state["page_sha256"].get(str(page)) != sha256(data).hexdigest():
            raise ValueError(f"第 {page} 页与当前大纲的提交记录不符，请按当前派工修订重新提交")
        pages.append(page)
    if not pages or complete and sorted(pages) != state["page_numbers"]:
        raise ValueError("已绑定页面未完整覆盖批准的大纲")
    return identity
