"""Stateless post-deliverable convergence, visual-QA budget, external anti-bot
circuit-breaker, and closeout tool-reserve helpers for the tool execution engine.

All policy here belongs to the tool execution layer (``box_agent.tools.engine``)
so the stable kernel loop remains free of tool- or format-specific heuristics.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Iterable, Mapping, Set
import base64
import binascii
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import stat
import tempfile
from typing import Any, Final, Literal
from urllib.parse import unquote, urlparse

# Reserve this many tool calls on large runs (max_tool_calls >= 100) so multi-step
# closeout actions (export + artifact publication) receive an advance warning
# before the hard max_tool_calls ceiling rejects every remaining tool call.
TOOL_CALL_CLOSEOUT_RESERVE: Final[int] = 25
TOOL_CALL_CLOSEOUT_MIN_BUDGET: Final[int] = 100

# Post-deliverable verification/repair convergence thresholds.
# Keep 2 full QA -> repair cycles per deliverable file untouched for genuine bug
# fixes; nudge on entering round 3+. Instead of hard-capping total visual-QA calls
# or per-URL browser screenshots (which starves multi-page single-file decks and
# interactive SPA verification), hard-block only unchanged image SHA256 re-reads
# and consecutive identical browser screenshot frames.
DELIVERABLE_REPAIR_ROUND_LIMIT: Final[int] = 2
POST_DELIVERABLE_QA_SOFT_BASE: Final[int] = 8
POST_DELIVERABLE_QA_SOFT_PER_FILE: Final[int] = 4
POST_DELIVERABLE_BROWSER_DOM_SOFT_BASE: Final[int] = 12
POST_DELIVERABLE_BROWSER_DOM_SOFT_PER_FILE: Final[int] = 6
INSPECT_IMAGE_HASH_LIMIT: Final[int] = 2
INSPECT_GLOBAL_HASH_CALL_LIMIT: Final[int] = 4
MAX_UNDELIVERED_NATIVE_REFUNDS: Final[int] = 3
LOCAL_SCREENSHOT_STALE_HASH_LIMIT: Final[int] = 3
LOCAL_SCREENSHOT_MAX_INTERACTION_PROBES: Final[int] = 2
LOCAL_SCREENSHOT_MAX_RECOVERY_PROBES: Final[int] = 2
# Match ImageInspectionTool._MAX_IMAGE_BYTES (20 MiB); larger files use stat fallback.
_MAX_HASHED_IMAGE_BYTES: Final[int] = 20 * 1024 * 1024

# External anti-bot / 403 circuit breaker threshold per hostname.
BLOCKED_DOMAIN_CONSECUTIVE_LIMIT: Final[int] = 3

BlockedDomainOutcome = Literal["blocked", "clean", "ignore"]
PostDeliverableQAKind = Literal["none", "visual", "browser"]

_SCRATCH_PATH_PARTS: Final[frozenset[str]] = frozenset(
    {
        ".box-agent",
        ".box-agent-scratch",
        ".box-agent-staging",
        "browser-artifacts",
        "tmp",
        "scratch",
        "qa",
        "_qa",
        "__pycache__",
        "node_modules",
    }
)
_INPUT_ONLY_DIR_PARTS: Final[frozenset[str]] = frozenset(
    {
        "input",
        "inputs",
        "input_images",
        "attachments",
    }
)
_BOOKKEEPING_BASENAMES: Final[frozenset[str]] = frozenset(
    {
        "outline.md",
        "task_pack.json",
        "plan.md",
        "todo.md",
        "notes.md",
        "design-philosophy.md",
        "readme.md",
    }
)
_HELPER_PREFIXES: Final[tuple[str, ...]] = (
    "_",
    "test_",
    "probe_",
    "check_",
    "verify_",
    "qa_",
)
_VISUAL_DELIVERABLE_SUFFIXES: Final[frozenset[str]] = frozenset(
    {
        ".html",
        ".htm",
        ".css",
        ".svg",
        ".tex",
        ".pdf",
        ".pptx",
        ".docx",
        ".png",
        ".jpg",
        ".jpeg",
        ".webp",
        ".js",
        ".mjs",
    }
)
_NON_VISUAL_DELIVERABLE_SUFFIXES: Final[frozenset[str]] = frozenset(
    {
        ".xlsx",
        ".csv",
        ".md",
    }
)
_DELIVERABLE_SUFFIXES: Final[frozenset[str]] = (
    _VISUAL_DELIVERABLE_SUFFIXES | _NON_VISUAL_DELIVERABLE_SUFFIXES
)
_IMAGE_FILE_SUFFIXES: Final[frozenset[str]] = frozenset(
    {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".tiff", ".tif", ".svg"}
)
_STATE_CHANGING_MANAGED_BROWSER_TOOLS: Final[frozenset[str]] = frozenset(
    {
        "managed_browser_click",
        "managed_browser_close",
        "managed_browser_drag",
        "managed_browser_drop",
        "managed_browser_evaluate",
        "managed_browser_file_upload",
        "managed_browser_fill_form",
        "managed_browser_handle_dialog",
        "managed_browser_hover",
        "managed_browser_navigate_back",
        "managed_browser_press_key",
        "managed_browser_resize",
        "managed_browser_run_code",
        "managed_browser_select_option",
        "managed_browser_type",
    }
)
_BASELINE_SKIP_DIRS: Final[frozenset[str]] = _SCRATCH_PATH_PARTS | frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        ".venv",
        "venv",
        "dist",
        "build",
        "target",
        "vendor",
        "renders",
        "screenshots",
    }
)
# Token boundaries keep a failed path match from rescanning every suffix.
_USER_IMAGE_TOKEN_RE: Final = re.compile(
    r"""(?P<path>(?:[A-Za-z]:[\\/]|(?<![^\s'"`<>|*?()[\]{}:;，。！？、]))"""
    r"""[^\s'"`<>|*?()[\]{}:;，。！？、]+\.(?:png|jpe?g|webp|gif|bmp|tiff?|svg))(?![A-Za-z0-9_])""",
    re.IGNORECASE,
)
_URL_IN_COMMAND_RE: Final = re.compile(r"https?://[^\s'\"<>\\]+", re.IGNORECASE)


def _is_system_temp_path(candidate: Path) -> bool:
    raw = str(candidate)
    if raw.startswith(
        ("/tmp/", "/private/tmp/", "/var/folders/", "/private/var/folders/")
    ):
        return True
    try:
        sys_tmp = Path(tempfile.gettempdir()).resolve(strict=False)
        return candidate.is_relative_to(sys_tmp)
    except (OSError, ValueError):
        return False


def is_visual_deliverable_path(path: str | Path) -> bool:
    """Return whether ``path`` represents a visual/layout artifact subject to visual QA."""
    return Path(path).suffix.casefold() in _VISUAL_DELIVERABLE_SUFFIXES


def deliverable_display_name(path: str, workspace_dir: str | None = None) -> str:
    """Format a deliverable path relative to ``workspace_dir`` when inside it."""
    target = Path(path)
    if workspace_dir:
        ws = Path(workspace_dir).expanduser().resolve(strict=False)
        if target.is_relative_to(ws):
            return str(target.relative_to(ws))
    return target.name


def deliverable_target_path(
    tool_name: str,
    arguments: Mapping[str, Any],
    result: Any,
    workspace_dir: str | None = None,
) -> str | None:
    """Return canonical deliverable path when a committed output file is written."""
    if not bool(getattr(result, "success", False)):
        return None
    raw_output = getattr(result, "raw_output", None)
    raw_dict = raw_output if isinstance(raw_output, dict) else {}

    raw_path: Any = None
    if tool_name == "write_file":
        if raw_dict.get("temporary") is True or arguments.get("temporary") is True:
            return None
        state = raw_dict.get("transaction_state")
        if state is not None and state != "committed":
            return None
        if arguments.get("chunk_index") is not None and arguments.get("final") is not True:
            return None
        raw_path = raw_dict.get("path") or arguments.get("path")
    elif tool_name == "edit_file":
        raw_path = (
            raw_dict.get("path")
            or arguments.get("path")
            or arguments.get("file_path")
        )
    elif tool_name == "staged_file_write":
        action = str(arguments.get("action") or raw_dict.get("action") or "").casefold()
        if action != "commit":
            return None
        raw_path = raw_dict.get("path") or arguments.get("path")
    elif tool_name == "publish_artifact":
        action = str(arguments.get("action") or "publish").casefold()
        if action not in {"commit", "publish"}:
            return None
        raw_path = (
            raw_dict.get("abs_path")
            or raw_dict.get("path")
            or arguments.get("path")
        )
    elif tool_name == "generate_image":
        if (
            raw_dict.get("type") == "intermediate_asset"
            or arguments.get("publish_artifact") is False
        ):
            return None
        raw_path = (
            raw_dict.get("abs_path")
            or raw_dict.get("path")
            or arguments.get("output_path")
            or arguments.get("path")
        )
    else:
        return None

    if not isinstance(raw_path, str) or not raw_path.strip():
        return None
    path_str = raw_path.strip()

    resolved_workspace: Path | None = None
    if workspace_dir:
        resolved_workspace = Path(workspace_dir).expanduser().resolve(strict=False)

    raw_candidate = Path(path_str).expanduser()
    if not raw_candidate.is_absolute() and resolved_workspace is not None:
        candidate = resolved_workspace / raw_candidate
    else:
        candidate = raw_candidate
    normalized = candidate.resolve(strict=False)

    if resolved_workspace is not None and normalized.is_relative_to(resolved_workspace):
        rel_parts = tuple(
            part.casefold() for part in normalized.relative_to(resolved_workspace).parts
        )
    else:
        if _is_system_temp_path(raw_candidate) or _is_system_temp_path(normalized):
            return None
        rel_parts = tuple(part.casefold() for part in normalized.parts)

    if set(rel_parts) & (_SCRATCH_PATH_PARTS | _INPUT_ONLY_DIR_PARTS):
        return None
    basename_lower = normalized.name.casefold()
    if basename_lower in _BOOKKEEPING_BASENAMES or basename_lower.startswith(
        _HELPER_PREFIXES
    ):
        return None
    suffix_lower = normalized.suffix.casefold()
    if suffix_lower not in _DELIVERABLE_SUFFIXES:
        return None
    if suffix_lower in {".js", ".mjs"} and (
        set(rel_parts[:-1]) & {"scripts", "build", "src", "lib", "components", "modules"}
    ):
        return None
    return str(normalized)


def _host_is_non_external(host: str) -> bool:
    clean = host.strip().strip("[]").casefold().rstrip(".")
    if not clean:
        return True
    if clean == "localhost" or clean.endswith((".local", ".localhost")):
        return True
    try:
        addr = ipaddress.ip_address(clean)
        return not addr.is_global
    except ValueError:
        return False


def is_local_url(url: str) -> bool:
    """Return whether ``url`` targets loopback, private/non-global IP, or ``file:``."""
    try:
        parsed = urlparse(url.strip())
    except ValueError:
        return False
    if parsed.scheme == "file":
        return True
    if parsed.scheme not in {"http", "https"}:
        return False
    return _host_is_non_external(parsed.hostname or "")


def local_browser_page_key(url: str | None) -> str | None:
    """Normalize a local browser URL to ``(host:port, path)`` without query/hash."""
    if not isinstance(url, str) or not url.strip():
        return None
    if not is_local_url(url):
        return None
    try:
        parsed = urlparse(url.strip())
    except ValueError:
        return None
    if parsed.scheme == "file":
        norm_path = unquote(parsed.path or "")
        if len(norm_path) > 1:
            norm_path = norm_path.rstrip("/") or "/"
        return f"file://{norm_path}"
    host = (parsed.hostname or "").casefold().strip(".")
    if host == "localhost":
        host = "127.0.0.1"
    netloc = f"{host}:{parsed.port}" if parsed.port is not None else host
    norm_path = unquote(parsed.path or "/") or "/"
    if len(norm_path) > 1:
        norm_path = norm_path.rstrip("/") or "/"
    return f"{netloc}{norm_path}"


def _resolve_candidate_path(raw_path: str, resolved_ws: Path | None) -> Path | None:
    if "\x00" in raw_path:
        return None
    stripped = raw_path.strip()
    if not stripped or stripped.startswith(("http://", "https://", "data:")):
        return None
    if stripped.startswith("file://"):
        try:
            parsed = urlparse(stripped)
        except ValueError:
            return None
        stripped = parsed.path or ""
        if not stripped:
            return None
    try:
        cand = Path(stripped).expanduser()
        if not cand.is_absolute() and resolved_ws is not None:
            cand = resolved_ws / cand
        return cand.resolve(strict=False)
    except (OSError, ValueError, RuntimeError):
        return None


def file_signature(path: Path) -> tuple[int, int] | None:
    """Return ``(st_size, st_mtime_ns)`` for a regular file, or ``None``."""
    try:
        st = path.stat()
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode):
        return None
    return (st.st_size, st.st_mtime_ns)


def file_sha256(path: Path) -> str | None:
    """Return hex SHA256 for a bounded regular file (Python 3.10+ safe), or ``None``."""
    try:
        st = path.stat()
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode) or st.st_size > _MAX_HASHED_IMAGE_BYTES:
        return None
    digest = hashlib.sha256()
    try:
        with path.open("rb") as handle:
            while True:
                chunk = handle.read(65536)
                if not chunk:
                    break
                digest.update(chunk)
    except OSError:
        return None
    return digest.hexdigest()


def image_content_fingerprint(path: Path) -> str | None:
    """Return content SHA256 (or stat fallback for >64 MiB regular files), or ``None``."""
    sha = file_sha256(path)
    if sha is not None:
        return sha
    sig = file_signature(path)
    if sig is not None:
        return f"stat:{sig[0]}:{sig[1]}"
    return None


def is_state_changing_managed_browser_call(
    tool_name: str,
    arguments: Mapping[str, Any] | None = None,
) -> bool:
    """Return whether a browser action may change visible DOM/tab/history state."""
    if tool_name in _STATE_CHANGING_MANAGED_BROWSER_TOOLS:
        return True
    if tool_name == "managed_browser_tabs" and isinstance(arguments, Mapping):
        return str(arguments.get("action") or "").casefold() in {
            "select",
            "new",
            "close",
        }
    return False


def extract_inspected_image_fingerprints(
    result: Any,
    execution_result: Any = None,
    *,
    workspace_dir: str | None = None,
) -> tuple[dict[str, str], tuple[str, ...]]:
    """Extract ``(by_normcase_path, ordered_sha256s)`` actually read by ``inspect_images``."""
    resolved_ws = (
        Path(workspace_dir).expanduser().resolve(strict=False)
        if workspace_dir
        else None
    )
    by_path: dict[str, str] = {}
    ordered: list[str] = []
    blocks = getattr(result, "image_content", None)
    if not isinstance(blocks, list) or not blocks:
        blocks = getattr(execution_result, "image_content", None)
    if not isinstance(blocks, list):
        return by_path, ()

    for block in blocks:
        if not isinstance(block, Mapping) or block.get("type") != "input_image":
            continue
        raw_sha = block.get("source_file_sha256")
        if not isinstance(raw_sha, str) or len(raw_sha) != 64:
            continue
        ordered.append(raw_sha)
        src_path = block.get("source_path")
        if isinstance(src_path, str) and src_path.strip():
            by_path[os.path.normcase(src_path.strip())] = raw_sha
            cand = Path(src_path.strip()).expanduser()
            if not cand.is_absolute() and resolved_ws is not None:
                by_path[os.path.normcase(str(resolved_ws / cand))] = raw_sha
    return by_path, tuple(ordered)


def browser_screenshot_capture_key(
    arguments: Mapping[str, Any] | None = None,
) -> str:
    """Canonical key for screenshot capture target/options, ignoring output filename."""
    normalized: dict[str, Any] = {"fullPage": False}
    if isinstance(arguments, Mapping):
        for key, val in arguments.items():
            if key == "filename" or val is None:
                continue
            if key == "fullPage":
                normalized["fullPage"] = bool(val)
            else:
                normalized[str(key)] = val
    return json.dumps(
        normalized, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str
    )


def extract_browser_screenshot_sha256(
    result: Any,
    *,
    screenshot_target: Path | None = None,
    arguments: Mapping[str, Any] | None = None,
    workspace_dir: str | None = None,
) -> str | None:
    """Extract content SHA256 from a completed ``managed_browser_take_screenshot`` call."""
    del screenshot_target, arguments
    written_sha = getattr(result, "_written_file_sha256", None)
    if isinstance(written_sha, str) and len(written_sha) == 64:
        return written_sha

    raw_output = getattr(result, "raw_output", None)
    raw_dict = raw_output if isinstance(raw_output, Mapping) else {}
    for inline_blocks in (
        raw_dict.get("mcp_inline_images"),
        getattr(result, "image_content", None),
    ):
        if isinstance(inline_blocks, list) and inline_blocks:
            first = inline_blocks[0]
            data = first.get("data") if isinstance(first, Mapping) else None
            if isinstance(data, str) and data:
                try:
                    payload = base64.b64decode(data, validate=True)
                except (binascii.Error, ValueError):
                    payload = data.encode("utf-8")
                return hashlib.sha256(payload).hexdigest()

    # Fall back to disk only when persistence for THIS call was explicitly confirmed.
    browser_shot = raw_dict.get("browser_screenshot")
    confirmed_path = (
        browser_shot.get("path") if isinstance(browser_shot, Mapping) else None
    )
    if isinstance(confirmed_path, str) and confirmed_path.strip():
        resolved_ws = (
            Path(workspace_dir).expanduser().resolve(strict=False)
            if workspace_dir
            else None
        )
        cand = _resolve_candidate_path(confirmed_path, resolved_ws)
        if cand is not None:
            return image_content_fingerprint(cand)

    return None


def snapshot_preexisting_workspace_images(
    workspace_dir: str | None,
    *,
    max_entries: int = 512,
    max_depth: int = 2,
) -> dict[str, tuple[int, int]]:
    """Bounded breadth-first snapshot of workspace images present before a run."""
    if not workspace_dir:
        return {}
    try:
        root = Path(workspace_dir).expanduser().resolve(strict=False)
        if not root.is_dir():
            return {}
    except OSError:
        return {}

    found: dict[str, tuple[int, int]] = {}
    queue: deque[tuple[Path, int]] = deque([(root, 0)])
    scanned = 0
    while queue and scanned < max_entries:
        current_dir, depth = queue.popleft()
        try:
            with os.scandir(current_dir) as it:
                for entry in it:
                    scanned += 1
                    if scanned > max_entries:
                        break
                    name_low = entry.name.casefold()
                    try:
                        if entry.is_symlink():
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            if (
                                depth < max_depth
                                and not name_low.startswith(".")
                                and name_low not in _BASELINE_SKIP_DIRS
                            ):
                                queue.append((Path(entry.path), depth + 1))
                            continue
                        if Path(name_low).suffix in _IMAGE_FILE_SUFFIXES and not name_low.startswith(
                            _HELPER_PREFIXES
                        ):
                            st = entry.stat(follow_symlinks=False)
                            if stat.S_ISREG(st.st_mode):
                                norm = str(Path(entry.path).resolve(strict=False))
                                found[norm] = (st.st_size, st.st_mtime_ns)
                    except OSError:
                        continue
        except OSError:
            continue
    return found


def extract_user_referenced_image_paths(
    messages: Iterable[Any],
    workspace_dir: str | None = None,
) -> set[str]:
    """Extract normalized image paths mentioned in genuine user messages."""
    resolved_ws = (
        Path(workspace_dir).expanduser().resolve(strict=False)
        if workspace_dir
        else None
    )
    paths: set[str] = set()
    for msg in messages:
        if getattr(msg, "role", None) != "user":
            continue
        if getattr(msg, "source", "user") != "user":
            continue
        content = getattr(msg, "content", None)
        texts: list[str] = []
        if isinstance(content, str):
            texts.append(content)
        elif isinstance(content, list):
            for block in content:
                if not isinstance(block, Mapping):
                    continue
                if block.get("type") == "text" and isinstance(block.get("text"), str):
                    texts.append(block["text"])
                for key in ("image_url", "file_url", "resource", "source"):
                    val = block.get(key)
                    if isinstance(val, Mapping):
                        val = val.get("url") or val.get("uri") or val.get("path")
                    if isinstance(val, str):
                        cand = _resolve_candidate_path(val, resolved_ws)
                        if cand is not None and cand.suffix.casefold() in _IMAGE_FILE_SUFFIXES:
                            paths.add(str(cand))
        for text in texts:
            for matched in _USER_IMAGE_TOKEN_RE.finditer(text):
                cand = _resolve_candidate_path(matched.group("path"), resolved_ws)
                if cand is not None:
                    paths.add(str(cand))
    return paths


def extract_tool_generated_paths(
    tool_name: str,
    arguments: Mapping[str, Any],
    result: Any,
    workspace_dir: str | None = None,
) -> tuple[str, ...]:
    """Return canonical paths created or overwritten by a successful tool call."""
    if not bool(getattr(result, "success", False)):
        return ()
    raw_output = getattr(result, "raw_output", None)
    raw_dict = raw_output if isinstance(raw_output, Mapping) else {}

    if tool_name == "write_file":
        state = raw_dict.get("transaction_state")
        if state is not None and state != "committed":
            return ()
        if arguments.get("cancel") is True:
            return ()
        if arguments.get("chunk_index") is not None and arguments.get("final") is not True:
            return ()
    elif tool_name == "staged_file_write":
        action = str(arguments.get("action") or raw_dict.get("action") or "").casefold()
        if action != "commit":
            return ()
    elif tool_name == "publish_artifact":
        action = str(arguments.get("action") or "publish").casefold()
        if action not in {"publish", "commit"}:
            return ()
    elif tool_name not in {
        "edit_file",
        "append_file",
        "generate_image",
        "edit_image",
        "managed_browser_take_screenshot",
    } and raw_dict.get("type") not in {"artifact", "intermediate_asset"}:
        return ()

    resolved_ws = (
        Path(workspace_dir).expanduser().resolve(strict=False)
        if workspace_dir
        else None
    )
    browser_shot = raw_dict.get("browser_screenshot")
    confirmed_screenshot_path = (
        browser_shot.get("path") if isinstance(browser_shot, Mapping) else None
    )
    if tool_name == "managed_browser_take_screenshot":
        raw_values: tuple[Any, ...] = (
            confirmed_screenshot_path,
            raw_dict.get("path")
            if getattr(result, "_written_file_sha256", None)
            else None,
        )
    else:
        raw_values = (
            raw_dict.get("abs_path"),
            raw_dict.get("absolute_path"),
            raw_dict.get("output_path"),
            raw_dict.get("saved_path"),
            raw_dict.get("path"),
            arguments.get("path"),
            arguments.get("file_path"),
            arguments.get("output_path"),
        )
    candidates: list[str] = []
    for raw_val in raw_values:
        if isinstance(raw_val, str) and raw_val.strip():
            cand = _resolve_candidate_path(raw_val, resolved_ws)
            if cand is not None:
                norm_str = str(cand)
                if norm_str not in candidates:
                    candidates.append(norm_str)
    return tuple(candidates)


def _has_internal_scratch_dir(parts_lower: Iterable[str]) -> bool:
    """Return whether any path segment is a Box-Agent internal scratch/state directory."""
    return any(part.startswith(".box-agent") for part in parts_lower)


def _is_single_input_image_target(
    raw_path: str,
    *,
    resolved_ws: Path | None,
    known_input_paths: Set[str] = frozenset(),
    input_file_signatures: Mapping[str, tuple[int, int]] | None = None,
    preexisting_images: Mapping[str, tuple[int, int]] | None = None,
    generated_paths: Set[str] = frozenset(),
    run_started_ns: int | None = None,
) -> bool:
    norm = _resolve_candidate_path(raw_path, resolved_ws)
    if norm is None:
        return False
    norm_str = str(norm)
    if norm_str in generated_paths:
        return False

    in_workspace = resolved_ws is not None and norm.is_relative_to(resolved_ws)
    rel_parts = norm.relative_to(resolved_ws).parts if in_workspace else norm.parts
    parent_parts_low = {p.casefold() for p in rel_parts[:-1]}

    if parent_parts_low & _INPUT_ONLY_DIR_PARTS:
        return True

    if norm_str in known_input_paths:
        if input_file_signatures and norm_str in input_file_signatures:
            sig = file_signature(norm)
            return sig is not None and sig == input_file_signatures[norm_str]
        return True

    if preexisting_images is not None and norm_str in preexisting_images:
        sig = file_signature(norm)
        return sig is not None and sig == preexisting_images[norm_str]

    if resolved_ws is not None and not in_workspace:
        if norm.name.casefold().startswith(_HELPER_PREFIXES):
            return False
        if not _is_system_temp_path(norm):
            return not _has_internal_scratch_dir(parent_parts_low)
        sys_tmp_roots = {
            Path("/tmp").resolve(strict=False),
            Path(tempfile.gettempdir()).resolve(strict=False),
        }
        if (
            _is_system_temp_path(resolved_ws)
            and resolved_ws.parent not in sys_tmp_roots
            and norm.is_relative_to(resolved_ws.parent)
            and norm.parent != resolved_ws.parent
        ):
            sibling_parts_low = (
                p.casefold() for p in norm.relative_to(resolved_ws.parent).parts[:-1]
            )
            return not _has_internal_scratch_dir(sibling_parts_low)
        if run_started_ns is not None:
            ext_parts = norm.parts
            for tmp_root in sys_tmp_roots:
                if norm.is_relative_to(tmp_root):
                    ext_parts = norm.relative_to(tmp_root).parts
                    break
            if not _has_internal_scratch_dir(p.casefold() for p in ext_parts[:-1]):
                sig = file_signature(norm)
                if sig is not None and sig[1] + 50_000_000 < run_started_ns:
                    return True
        return False

    if (
        run_started_ns is not None
        and not (parent_parts_low & _SCRATCH_PATH_PARTS)
        and not norm.name.casefold().startswith(_HELPER_PREFIXES)
    ):
        sig = file_signature(norm)
        if sig is not None and sig[1] + 50_000_000 < run_started_ns:
            return True

    return False


def extract_non_input_inspect_paths(
    arguments: Mapping[str, Any],
    workspace_dir: str | None = None,
    *,
    known_input_paths: Set[str] = frozenset(),
    input_file_signatures: Mapping[str, tuple[int, int]] | None = None,
    preexisting_images: Mapping[str, tuple[int, int]] | None = None,
    generated_paths: Set[str] = frozenset(),
    run_started_ns: int | None = None,
) -> tuple[str, ...]:
    """Return deduplicated canonical paths in ``inspect_images`` that are not input assets."""
    raw_paths = arguments.get("image_paths") or arguments.get("paths")
    if not isinstance(raw_paths, list) or not raw_paths:
        return ()
    resolved_ws = (
        Path(workspace_dir).expanduser().resolve(strict=False)
        if workspace_dir
        else None
    )
    non_inputs: list[str] = []
    seen: set[str] = set()
    for item in raw_paths:
        if not isinstance(item, str) or not item.strip():
            continue
        if _is_single_input_image_target(
            item,
            resolved_ws=resolved_ws,
            known_input_paths=known_input_paths,
            input_file_signatures=input_file_signatures,
            preexisting_images=preexisting_images,
            generated_paths=generated_paths,
            run_started_ns=run_started_ns,
        ):
            continue
        norm = _resolve_candidate_path(item, resolved_ws)
        key = str(norm) if norm is not None else item.strip()
        if key not in seen:
            seen.add(key)
            non_inputs.append(key)
    return tuple(non_inputs)


def _inspect_targets_only_input_assets(
    arguments: Mapping[str, Any],
    workspace_dir: str | None = None,
    *,
    known_input_paths: Set[str] = frozenset(),
    input_file_signatures: Mapping[str, tuple[int, int]] | None = None,
    preexisting_images: Mapping[str, tuple[int, int]] | None = None,
    generated_paths: Set[str] = frozenset(),
    run_started_ns: int | None = None,
) -> bool:
    raw_paths = arguments.get("image_paths") or arguments.get("paths")
    if not isinstance(raw_paths, list):
        return False
    has_any = any(isinstance(item, str) and item.strip() for item in raw_paths)
    if not has_any:
        return False
    return not extract_non_input_inspect_paths(
        arguments,
        workspace_dir=workspace_dir,
        known_input_paths=known_input_paths,
        input_file_signatures=input_file_signatures,
        preexisting_images=preexisting_images,
        generated_paths=generated_paths,
        run_started_ns=run_started_ns,
    )


def classify_post_deliverable_qa_call(
    tool_name: str,
    arguments: Mapping[str, Any],
    *,
    browser_on_local_url: bool = False,
    workspace_dir: str | None = None,
    known_input_paths: Set[str] = frozenset(),
    input_file_signatures: Mapping[str, tuple[int, int]] | None = None,
    preexisting_images: Mapping[str, tuple[int, int]] | None = None,
    generated_paths: Set[str] = frozenset(),
    run_started_ns: int | None = None,
) -> PostDeliverableQAKind:
    """Classify a tool call into ``'visual'``, ``'browser'``, or ``'none'``."""
    if tool_name == "inspect_images":
        if _inspect_targets_only_input_assets(
            arguments,
            workspace_dir=workspace_dir,
            known_input_paths=known_input_paths,
            input_file_signatures=input_file_signatures,
            preexisting_images=preexisting_images,
            generated_paths=generated_paths,
            run_started_ns=run_started_ns,
        ):
            return "none"
        return "visual"
    if tool_name == "managed_browser_take_screenshot":
        return "visual" if browser_on_local_url else "none"
    if tool_name in {"managed_browser_snapshot", "managed_browser_evaluate"}:
        return "browser" if browser_on_local_url else "none"
    if tool_name == "managed_browser_navigate":
        url = arguments.get("url")
        return "browser" if isinstance(url, str) and is_local_url(url) else "none"
    return "none"


def is_post_deliverable_qa_call(
    tool_name: str,
    arguments: Mapping[str, Any],
    *,
    browser_on_local_url: bool = False,
    workspace_dir: str | None = None,
    known_input_paths: Set[str] = frozenset(),
    input_file_signatures: Mapping[str, tuple[int, int]] | None = None,
    preexisting_images: Mapping[str, tuple[int, int]] | None = None,
    generated_paths: Set[str] = frozenset(),
    run_started_ns: int | None = None,
) -> bool:
    """Return whether a tool call inspects/verifies a locally built artifact."""
    return (
        classify_post_deliverable_qa_call(
            tool_name,
            arguments,
            browser_on_local_url=browser_on_local_url,
            workspace_dir=workspace_dir,
            known_input_paths=known_input_paths,
            input_file_signatures=input_file_signatures,
            preexisting_images=preexisting_images,
            generated_paths=generated_paths,
            run_started_ns=run_started_ns,
        )
        != "none"
    )


def extract_qa_target_hints(
    tool_name: str,
    arguments: Mapping[str, Any],
    *,
    last_local_browser_url: str | None = None,
) -> tuple[str, ...]:
    """Extract lowercase filename/stem hints from a QA call for deliverable matching."""
    hints: list[str] = []
    if tool_name == "inspect_images":
        raw_paths = arguments.get("image_paths") or arguments.get("paths")
        if isinstance(raw_paths, list):
            for item in raw_paths:
                if isinstance(item, str) and item.strip():
                    p = Path(item.strip())
                    hints.extend((p.name.casefold(), p.stem.casefold()))
    elif tool_name.startswith("managed_browser_"):
        url = arguments.get("url") if tool_name == "managed_browser_navigate" else last_local_browser_url
        if isinstance(url, str) and url.strip():
            parsed_path = urlparse(url.strip()).path
            if parsed_path and parsed_path != "/":
                p = Path(parsed_path)
                hints.extend((p.name.casefold(), p.stem.casefold()))
    elif tool_name in {"bash", "execute_code"}:
        text = str(arguments.get("command") or arguments.get("code") or "").casefold()
        if text:
            hints.append(text)
    return tuple(h for h in hints if h)


def match_verified_deliverables(
    unverified_paths: Iterable[str],
    hints: tuple[str, ...],
    *,
    last_touched_deliverable: str | None = None,
) -> list[str]:
    """Select which unverified deliverables a QA step actually verified."""
    candidates = list(unverified_paths)
    if not candidates:
        return []
    if hints:
        matched: list[str] = []
        for path in candidates:
            p = Path(path)
            name_low = p.name.casefold()
            stem_low = p.stem.casefold()
            if any(
                h == name_low
                or (len(stem_low) >= 3 and (h == stem_low or stem_low in h))
                for h in hints
            ):
                matched.append(path)
        if matched:
            return matched
    if len(candidates) == 1:
        return candidates
    if last_touched_deliverable in candidates:
        return [last_touched_deliverable]
    return [candidates[-1]]


def post_deliverable_qa_soft_limits(visual_deliverable_count: int) -> tuple[int, int]:
    """Return ``(visual_soft_limit, browser_dom_soft_limit)`` for one-shot QA nudges."""
    n = max(0, visual_deliverable_count)
    return (
        POST_DELIVERABLE_QA_SOFT_BASE + n * POST_DELIVERABLE_QA_SOFT_PER_FILE,
        POST_DELIVERABLE_BROWSER_DOM_SOFT_BASE
        + n * POST_DELIVERABLE_BROWSER_DOM_SOFT_PER_FILE,
    )


def closeout_tool_reserve_guidance(
    remaining: int,
    limit: int,
    *,
    has_publish_artifact: bool = True,
) -> str:
    """One-shot warning before max_tool_calls hard-blocks export/publish tools."""
    publish_clause = (
        "、必要的最终导出、`publish_artifact` 登记及最终回复。"
        if has_publish_artifact
        else "、必要的最终导出与结果汇总回复。"
    )
    return (
        f"⚠️ 本任务工具调用额度仅剩 {remaining} 次（总上限 {limit} 次）。"
        "请立即停止补充检索与非阻塞的像素/视觉微调，优先把剩余额度留给核心校验"
        + publish_clause
    )


def deliverable_repair_convergence_guidance(
    display_path: str,
    repair_rounds: int,
    *,
    has_publish_artifact: bool = True,
) -> str:
    """One-shot nudge when one deliverable enters its 3rd+ QA-repair cycle."""
    closeout_action = (
        "执行必要的导出或 `publish_artifact` 后直接完成交付。"
        if has_publish_artifact
        else "完成必要的导出后直接给出最终总结。"
    )
    return (
        f"⚠️ 产物 `{display_path}` 已完成 {repair_rounds} 轮检验与修补。"
        "除非仍存在阻塞级硬伤（页面空白/报错崩溃、关键内容缺失、缺字乱码、文字严重裁切或重叠、核心交互失效），"
        "请停止继续做像素级或主观审美微调，" + closeout_action
    )


def visual_qa_budget_guidance(
    qa_calls: int,
    limit: int,
    *,
    has_publish_artifact: bool = True,
) -> str:
    """One-shot nudge when post-deliverable visual/browser QA calls accumulate."""
    publish_phrase = (
        "完成必要的最终导出与 `publish_artifact` 交付，"
        if has_publish_artifact
        else "完成必要的最终导出与结果交付，"
    )
    return (
        f"⚠️ 产物生成后的视觉/浏览器质检调用已达 {qa_calls} 次（软阈值 {limit} 次）。"
        "请基于当前已验证版本" + publish_phrase +
        "不要再围绕细微排版、色差或字距反复截图重修；次要已知差异在回复中简要说明即可。"
    )


def unchanged_image_inspect_budget_message(display_path: str, limit: int) -> str:
    """Synthetic error once an unchanged rendered image SHA256 is re-inspected past its cap."""
    return (
        f"Unchanged visual inspection limit reached for '{display_path}' "
        f"({limit} inspections of identical image content). "
        "The rendered image bytes have not changed since earlier inspections; reuse your "
        "prior visual findings, verify that your code/build step updated the rendered "
        "output before inspecting again, or finalize and publish now."
    )


def local_screenshot_stale_budget_message(limit: int) -> str:
    """Synthetic error once consecutive local browser screenshots produce identical bytes."""
    return (
        f"Local browser screenshot stagnation limit reached ({limit} consecutive "
        "screenshots with identical image content). "
        "The page visuals did not change; trigger a state-changing interaction, modify "
        "the deliverable, or navigate to a different page before taking another "
        "screenshot, or finalize and deliver now."
    )


def _external_hostname(url: str) -> str | None:
    cleaned = url.strip().rstrip(");,]")
    try:
        parsed = urlparse(cleaned)
    except ValueError:
        return None
    if parsed.scheme not in {"http", "https"}:
        return None
    host = (parsed.hostname or "").casefold().strip(".")
    if not host or _host_is_non_external(host):
        return None
    if host.startswith("www.") and len(host) > 4:
        host = host[4:]
    return host


def extract_blocked_external_domain(
    tool_name: str,
    arguments: Mapping[str, Any],
    result: Any,
) -> tuple[str | None, BlockedDomainOutcome]:
    """Classify whether an external web fetch hit anti-bot / 403 / CAPTCHA blocking.

    Returns ``(domain, outcome)`` where ``outcome`` is:
    - ``"blocked"``: confirmed anti-bot / 403 / 429 / CAPTCHA challenge on ``domain``;
    - ``"clean"``: successful non-challenge response on ``domain`` (resets counter);
    - ``"ignore"``: not an external domain or an unrelated error (timeout/404/5xx).
    """
    domain: str | None = None
    if tool_name in {"web_extract", "managed_browser_navigate"}:
        raw_url = arguments.get("url")
        if isinstance(raw_url, str):
            domain = _external_hostname(raw_url)
    elif tool_name == "bash":
        cmd = arguments.get("command")
        if isinstance(cmd, str) and ("curl " in cmd or "wget " in cmd):
            urls = [u.rstrip(");,]") for u in _URL_IN_COMMAND_RE.findall(cmd)]
            hosts = {_external_hostname(u) for u in urls} - {None}
            if len(hosts) == 1:
                domain = next(iter(hosts))
    if not domain:
        return None, "ignore"

    raw_output = getattr(result, "raw_output", None)
    if isinstance(raw_output, Mapping) and raw_output.get("status") == "verification_required":
        return domain, "blocked"

    success = bool(getattr(result, "success", False))
    content = str(getattr(result, "content", "") or "")
    error = str(getattr(result, "error", "") or "")
    combined_lower = f"{error}\n{content[:4096]}".casefold()

    if not success:
        failure_markers = (
            "web_verification_required",
            "403 forbidden",
            "http/1.1 403",
            "http/2 403",
            "http 403",
            "status 403",
            "status=403",
            "status: 403",
            "status_code=403",
            "error 403",
            "429 too many requests",
            "access denied",
            "verify you are human",
            "cf-chl",
            "cf-mitigated: challenge",
            "turnstile",
            "captcha",
            "browser_webview_request_rejected",
            "cloudflare",
            "bot detection",
            "pardon our interruption",
            "人机验证",
            "请完成安全验证",
        )
        if any(marker in combined_lower for marker in failure_markers):
            return domain, "blocked"
        return domain, "ignore"

    # WebExtractTool already validates HTTP status and anti-bot challenges before
    # returning success=True; never scan summarized article text for words like "403".
    if tool_name == "web_extract":
        return domain, "clean"

    if tool_name == "managed_browser_navigate":
        browser_challenge_markers = (
            "just a moment...",
            "attention required! | cloudflare",
            "verify you are human",
            "cf-chl",
            "pardon our interruption",
            "人机验证",
            "请完成安全验证",
        )
        if len(content) < 8192 and any(
            marker in combined_lower for marker in browser_challenge_markers
        ):
            return domain, "blocked"
        return domain, "clean"

    # bash curl/wget with exit 0: check explicit HTTP status lines or interstitial markers.
    curl_block_markers = (
        "http/1.1 403",
        "http/2 403",
        "http/1.1 429",
        "http/2 429",
        "cf-chl",
        "cf-mitigated: challenge",
        "verify you are human",
        "pardon our interruption",
        "just a moment...",
        "人机验证",
        "请完成安全验证",
    )
    if len(content) < 8192 and any(
        marker in combined_lower for marker in curl_block_markers
    ):
        return domain, "blocked"
    return domain, "clean"


def blocked_external_domain_guidance(domain: str, count: int) -> str:
    """One-shot guidance when an external site repeatedly blocks automated access."""
    return (
        f"⚠️ 外部站点 `{domain}` 已连续 {count} 次返回访问拦截或反爬/人机验证（403/Captcha）。"
        f"请停止继续换入口、改请求头或用浏览器重试 `{domain}`，不得尝试绕过人机验证；"
        "请立即改用其他公开可访问的数据源推进任务，并在最终回复中如实说明该站点的访问限制。"
    )
