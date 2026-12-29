"""Tool-output artifact detection with workspace changes as corroboration only."""

from __future__ import annotations

import json
import logging
import os
import re
import stat
from collections.abc import Iterator
from collections import OrderedDict
from dataclasses import replace
from pathlib import Path
from time import perf_counter
from typing import Any

from ...artifacts import (
    artifact_scan_root as _artifact_scan_root,
    make_artifact as _make_artifact,
)
from ...events import ArtifactEvent
from ...artifact_metadata import iter_metadata_records, read_metadata, retention_directory
from ...artifact_publication import (
    STAGING_DIRECTORY, SUFFIX, intermediate_fingerprints, is_intermediate, is_publication_sidecar,
)
from ..file_change_receipts import file_hash
from ..local_tool_exposure import PLANNING_TOOL_NAMES

# Only audited local tools can skip change discovery. Scripts, MCP and
# unknown extensions may still return a bare path with no write receipt.
_RECEIPT_TOOLS = frozenset({"apply_patch", "extract_email_attachment"})
_RESULT_ONLY_TOOLS = PLANNING_TOOL_NAMES | _RECEIPT_TOOLS | {
    "read_file", "read_email", "search_files", "glob", "grep", "query_jsonl",
    "validate_table", "verify_excel", "inspect_images", "read_image_attachment", "read_video",
    "get_skill", "list_skills", "search_skillhub", "tool_search", "web_search",
    "memory_read", "memory_search", "memory_managed_read", "memory_experience_search",
    "report_execution_result", "request_user_input", "request_user_decision",
    "search_connectors", "suggest_connectors", "sandbox_status",
    "job_list", "job_output", "job_kill", "sub_agent",
    "write_file", "staged_file_write", "edit_file", "append_file",
    "generate_image", "publish_artifact",
}

_log = logging.getLogger("box_agent.core")


# Regex to match file references like [foo.png] in tool output. Keep the
# candidate bounded: structured tool payloads such as web_search commonly use
# a top-level JSON array, and an unbounded match can otherwise consume the
# entire payload and misclassify it as one enormous filename.
_MAX_ARTIFACT_REF_CHARS = 512

_MAX_ARTIFACT_COMPONENT_BYTES = 255

_ARTIFACT_REF_RE = re.compile(
    r"\[([^\]\n]{1,512}\.\w{1,10})\]",
    re.IGNORECASE,
)


def _read_artifact_references(content: str) -> str:
    """Keep explicit reference lists on numbered read rows, excluding prose and headers."""
    if "[" not in content:
        return ""
    references = []
    for line in content.split("\n"):
        number, separator, body = line.partition("|")
        if separator and number.strip().isdigit() and body.lstrip().startswith("["):
            if not _ARTIFACT_REF_RE.sub("", body).strip():
                references.append(body)
    return "\n".join(references)


def _detect_artifacts(
    tool_call_id: str,
    tool_name: str,
    content: str,
    workspace_dir: str | None,
) -> list[ArtifactEvent]:
    """Scan tool output for file references that resolve under the session cwd."""
    if not workspace_dir or not content:
        return []
    references = list(_ARTIFACT_REF_RE.finditer(content))
    if not references:
        return []

    try:
        ws = Path(workspace_dir).resolve()
        out = _artifact_scan_root(workspace_dir)
    except (OSError, RuntimeError, ValueError):
        # Artifact discovery is best-effort and must never fail the tool call.
        return []
    if out is None:
        return []
    try:
        if not out.is_dir():
            return []
    except OSError:
        return []

    fingerprints = None
    artifacts: list[ArtifactEvent] = []
    seen_paths: set[Path] = set()
    for match in references:
        filename = match.group(1)
        try:
            if len(filename) > _MAX_ARTIFACT_REF_CHARS or any(
                len(os.fsencode(part)) > _MAX_ARTIFACT_COMPONENT_BYTES
                for part in Path(filename).parts
            ):
                continue
            candidate = (out / filename).resolve()
            candidate.relative_to(out)
            if candidate in seen_paths or not candidate.is_file():
                continue
            if fingerprints is None and _needs_fingerprints(candidate, workspace_dir):
                fingerprints = _publication_fingerprints(workspace_dir)
                if fingerprints is None:
                    return []
            if is_intermediate(candidate, fingerprints or {}, workspace_dir):
                continue
            artifact = _make_artifact(tool_call_id, candidate, ws)
        except (OSError, RuntimeError, UnicodeError, ValueError):
            # Invalid, overlong, racy, or otherwise unresolvable references are
            # ordinary false positives in arbitrary tool output.
            continue
        seen_paths.add(candidate)
        artifacts.append(artifact)

    return artifacts


# ── Workspace diff-based artifact detection ─────────────────────

# Bulky dependency, VCS, cache, and Box-Agent-internal directories are never
# useful artifact candidates. The limits keep a selected monorepo or data lake
# from turning every tool call into an unbounded recursive walk.
_IGNORE_DIRS = frozenset(
    {
        ".box-agent",
        ".box-agent-scratch",
        STAGING_DIRECTORY,
        ".git",
        ".hg",
        ".ipynb_checkpoints",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        ".svn",
        ".tox",
        ".venv",
        "__pycache__",
        "env",
        "node_modules",
        "venv",
    }
)
_ARTIFACT_SCAN_MAX_FILES_ENV = "BOX_AGENT_ARTIFACT_SCAN_MAX_FILES"
_ARTIFACT_SCAN_TIMEOUT_ENV = "BOX_AGENT_ARTIFACT_SCAN_TIMEOUT_SECONDS"
_DEFAULT_ARTIFACT_SCAN_MAX_FILES = 50_000
_DEFAULT_ARTIFACT_SCAN_TIMEOUT_SECONDS = 2.0
_WARNED_SCAN_LIMITS: set[tuple[str, str]] = set()


def _positive_env_number(name: str, default: int | float) -> int | float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw) if isinstance(default, float) else int(raw)
    except ValueError:
        return default
    return value if value > 0 else default


def _warn_scan_limit(root: Path, reason: str) -> None:
    key = (str(root), reason)
    if key in _WARNED_SCAN_LIMITS:
        return
    _WARNED_SCAN_LIMITS.add(key)
    _log.warning(
        "Artifact scan skipped for %s after reaching %s; explicit tool file paths remain available",
        root,
        reason,
    )


def _snapshot_workspace(workspace_dir: str, *, include_publication_metadata: bool = False) -> set[Path] | None:
    """Return a bounded recursive file snapshot rooted at the session cwd.

    An incomplete walk returns None, distinct from a valid empty snapshot, so
    callers can skip the entire pre/post diff. Structured and text-referenced
    tool outputs remain the fallback artifact-discovery path.
    Publication scans propagate read errors so callers cannot mistake unreadable
    provenance for an empty store; file/time limits still return None.
    """
    try:
        out = _artifact_scan_root(workspace_dir)
        if out is None or not out.is_dir():
            return set()
    except (OSError, RuntimeError, ValueError):
        return None

    max_files = int(
        _positive_env_number(
            _ARTIFACT_SCAN_MAX_FILES_ENV,
            _DEFAULT_ARTIFACT_SCAN_MAX_FILES,
        )
    )
    timeout_seconds = float(
        _positive_env_number(
            _ARTIFACT_SCAN_TIMEOUT_ENV,
            _DEFAULT_ARTIFACT_SCAN_TIMEOUT_SECONDS,
        )
    )
    deadline = perf_counter() + timeout_seconds
    files: set[Path] = set()

    def raise_scan_error(error: OSError) -> None:
        # os.walk otherwise silently returns a partial tree on access errors.
        raise error

    try:
        reserved = retention_directory().parent
        for current_root, dirnames, filenames in os.walk(
            out, topdown=True, onerror=raise_scan_error,
        ):
            if perf_counter() >= deadline:
                _warn_scan_limit(out, f"{timeout_seconds:g}s timeout")
                return None
            current = Path(current_root)
            # Reserved stores are excluded by directory, not by resolving
            # the global profile again for each ordinary workspace file.
            if not include_publication_metadata and current.is_relative_to(reserved):
                dirnames.clear()
                continue
            if include_publication_metadata and ".box-agent" in dirnames:
                # Read the validated store explicitly: os.walk must not follow
                # links, but the configured global profile may be relocated.
                for entry in iter_metadata_records(current):
                    if perf_counter() >= deadline:
                        _warn_scan_limit(out, f"{timeout_seconds:g}s timeout")
                        return None
                    files.add(entry)
                    if len(files) > max_files:
                        _warn_scan_limit(out, f"{max_files} file limit")
                        return None
            dirnames[:] = sorted(name for name in dirnames if name not in _IGNORE_DIRS)
            if current.name == ".box-agent":
                dirnames[:] = [name for name in dirnames if name == "artifact-metadata"]
                continue
            if current.name == "artifact-metadata" and current.parent.name == ".box-agent":
                dirnames[:] = [name for name in dirnames if name == "files"]
                continue
            for filename in sorted(filenames):
                if perf_counter() >= deadline:
                    _warn_scan_limit(out, f"{timeout_seconds:g}s timeout")
                    return None
                entry = current / filename
                if entry.name.startswith(".") and not (include_publication_metadata and is_publication_sidecar(entry)):
                    continue
                if entry.suffix == ".tmp":
                    continue
                if not entry.is_file():
                    continue
                files.add(entry)
                if len(files) > max_files:
                    _warn_scan_limit(out, f"{max_files} file limit")
                    return None
    except (OSError, RuntimeError):
        if include_publication_metadata:
            raise
        return None
    return files


def _publication_records(root: Path) -> Iterator[Path]:
    """Find legacy sidecars and nested stores without statting ordinary files."""
    def raise_scan_error(error: OSError) -> None:
        raise error

    deadline = perf_counter() + float(_positive_env_number(
        _ARTIFACT_SCAN_TIMEOUT_ENV, _DEFAULT_ARTIFACT_SCAN_TIMEOUT_SECONDS,
    ))
    limit = int(_positive_env_number(_ARTIFACT_SCAN_MAX_FILES_ENV, _DEFAULT_ARTIFACT_SCAN_MAX_FILES))
    for directory, children, filenames in os.walk(root, onerror=raise_scan_error):
        if perf_counter() >= deadline:
            raise TimeoutError("publication metadata lookup timed out")
        if ".box-agent" in children:
            for record in iter_metadata_records(directory):
                if limit <= 0 or perf_counter() >= deadline:
                    raise OSError("publication metadata lookup exceeded its budget")
                limit -= 1
                yield record
        children[:] = [name for name in children if name not in _IGNORE_DIRS]
        for name in filenames:
            if not name.startswith(".") or not name.endswith(SUFFIX):
                continue
            marker = Path(directory) / name
            if is_publication_sidecar(marker) and marker.is_file():
                if limit <= 0 or perf_counter() >= deadline:
                    raise OSError("publication metadata lookup exceeded its budget")
                limit -= 1
                yield marker


def _publication_fingerprints(workspace_dir: str) -> dict[int, set[str]] | None:
    """Return None when publication provenance cannot be read safely."""
    try:
        records = list(_publication_records(Path(workspace_dir).resolve()))
        return intermediate_fingerprints(records, workspace_dir)
    except (OSError, RuntimeError) as exc:
        _log.warning("Artifact discovery skipped for %s: cannot read publication metadata: %s", workspace_dir, exc)
        return None


def _needs_fingerprints(path: Path, workspace_dir: str) -> bool:
    # Explicit publication overrides inherited suppression. Older intermediate
    # markers still need enrichment while their original bytes are available.
    return read_metadata(path, workspace_dir).get("type") != "artifact"


def _snapshot_workspace_signatures(
    workspace_dir: str,
) -> dict[Path, tuple[int, int]] | None:
    """Snapshot artifact paths plus stat signatures for revision detection."""
    files = _snapshot_workspace(workspace_dir)
    if files is None:
        return None
    signatures: dict[Path, tuple[int, int]] = {}
    for file_path in files:
        try:
            stat = file_path.stat()
        except OSError:
            return None
        signatures[file_path] = (stat.st_size, stat.st_mtime_ns)
    return signatures


def _detect_new_files(
    tool_call_id: str,
    pre_files: set[Path] | None,
    post_files: set[Path] | None,
    already_emitted: set[str],
    workspace_dir: str,
) -> list[ArtifactEvent]:
    """Create ArtifactEvents for files that appeared after tool execution."""
    if pre_files is None or post_files is None:
        return []
    new_files = post_files - pre_files
    if not new_files:
        return []

    ws = Path(workspace_dir).resolve()
    fingerprints = _publication_fingerprints(workspace_dir)
    if fingerprints is None:
        return []
    artifacts: list[ArtifactEvent] = []
    for fpath in sorted(new_files):
        if fpath.name.startswith(".") or fpath.name.startswith("~") or fpath.suffix == ".tmp":
            continue
        if str(fpath.resolve()) in already_emitted:
            continue
        if is_intermediate(fpath, fingerprints, workspace_dir):
            continue
        artifacts.append(_make_artifact(tool_call_id, fpath, ws))

    return artifacts


def _receipt_signatures(workspace_dir: str, raw: dict) -> dict[Path, tuple[int, int]]:
    """Corroborate bare paths with committed bytes, never with arbitrary output text."""
    root = Path(workspace_dir).resolve()
    signatures = {}
    if raw.get("file_changes_version") != 2 or not isinstance(raw.get("file_changes"), list):
        return signatures
    for change in raw["file_changes"]:
        name = change.get("path") if isinstance(change, dict) else None
        if not isinstance(name, str) or not name:
            continue
        path = root / name
        try:
            if not path.is_relative_to(root) or path.resolve() != path:
                continue
            if _IGNORE_DIRS.intersection(path.relative_to(root).parts[:-1]) or not path.is_file():
                continue
            digest = change.get("after_sha256")
            if not digest or file_hash(path) != digest:
                continue
            info = path.stat()
            signatures[path] = (info.st_size, info.st_mtime_ns)
        except (OSError, RuntimeError, ValueError):
            continue
    return signatures


def _detect_changed_files(
    tool_call_id: str,
    pre_files: dict[Path, tuple[int, int]] | None,
    post_files: dict[Path, tuple[int, int]] | None,
    already_emitted: set[str],
    workspace_dir: str,
    *,
    content: str = "",
    changed_paths: set[Path] | None = None,
) -> list[ArtifactEvent]:
    """Report changed files only when this tool returned their exact paths.

    A shared-workspace diff is not evidence of who produced a file. Require
    the current result to name the absolute or workspace-relative path; never
    infer ownership from a directory, a nested basename, or a sidecar alone.
    """
    if not content or pre_files is None or post_files is None:
        return []
    changed_files = {
        path
        for path, signature in post_files.items()
        if pre_files.get(path) != signature
    }
    if not changed_files:
        return []

    ws = Path(workspace_dir).resolve()
    fingerprints = None
    artifacts: list[ArtifactEvent] = []
    for file_path in sorted(changed_files):
        try:
            relative = file_path.resolve().relative_to(ws).as_posix()
        except (OSError, RuntimeError, ValueError):
            continue
        paths = {str(file_path.resolve()), relative}
        if os.name == "nt":
            paths.add(relative.replace("/", "\\"))
            paths.add(file_path.resolve().as_posix())
            paths.update(json.dumps(path, ensure_ascii=False)[1:-1] for path in tuple(paths))
        if not any(
            re.search(r"(?<![\w./\\-])" + re.escape(path) + r"(?![\w./\\-])", content)
            for path in paths
        ):
            continue
        if (
            file_path.name.startswith(".")
            or file_path.name.startswith("~")
            or file_path.suffix == ".tmp"
        ):
            continue
        if fingerprints is None and _needs_fingerprints(file_path, workspace_dir):
            fingerprints = _publication_fingerprints(workspace_dir)
            if fingerprints is None:
                return []
        if is_intermediate(file_path, fingerprints or {}, workspace_dir):
            continue
        # Display deduplication must not hide this call's corroborated output
        # from bookkeeping (another parallel result may mention the same file).
        if changed_paths is not None:
            changed_paths.add(file_path)
        if str(file_path.resolve()) in already_emitted:
            continue
        artifacts.append(_make_artifact(tool_call_id, file_path, ws))
    return artifacts


def _detect_regex_artifacts(
    tool_call_id: str,
    tool_name: str,
    content: str,
    raw_output: Any,
    workspace_dir: str,
) -> tuple[list[ArtifactEvent], set[str]]:
    """Layer-1 (regex) artifacts for one tool result.

    Returns the regex-detected artifacts plus the set of absolute paths that
    should be excluded from the later diff layer (those already surfaced here,
    or carried on an artifact/intermediate-asset ``raw_output``).
    """
    regex_artifacts = _detect_artifacts(
        tool_call_id,
        tool_name,
        content,
        workspace_dir,
    )
    already = {a.abs_path for a in regex_artifacts}
    if isinstance(raw_output, dict) and raw_output.get("type") in (
        "artifact",
        "intermediate_asset",
    ):
        raw_type = raw_output["type"]
        workspace_root = Path(workspace_dir).resolve()
        raw_path: str | None = None
        for key in ("abs_path", "absolute_path", "path"):
            value = raw_output.get(key)
            if not isinstance(value, str) or not value.strip():
                continue
            try:
                candidate = Path(value).expanduser()
                if key != "path" and not candidate.is_absolute():
                    continue
                if not candidate.is_absolute():
                    candidate = (workspace_root / candidate).resolve()
                else:
                    candidate = candidate.resolve()
                candidate.relative_to(workspace_root)
                if candidate.is_file():
                    raw_path = str(candidate)
                    break
            except (OSError, RuntimeError, ValueError):
                continue
        if raw_path:
            already.add(raw_path)
            if raw_type == "intermediate_asset":
                regex_artifacts = [
                    artifact for artifact in regex_artifacts if artifact.abs_path != raw_path
                ]
                return regex_artifacts, already
            fingerprints = (_publication_fingerprints(workspace_dir)
                            if _needs_fingerprints(Path(raw_path), workspace_dir) else {})
            if fingerprints is None:
                return [], already
            if is_intermediate(Path(raw_path), fingerprints, workspace_dir):
                regex_artifacts = [
                    artifact for artifact in regex_artifacts if artifact.abs_path != raw_path
                ]
                return regex_artifacts, already
        raw_description = raw_output.get("description") or raw_output.get("alt_text")
        description = raw_description if isinstance(raw_description, str) else None
        if raw_path:
            try:
                normalized_artifact = _make_artifact(
                    tool_call_id,
                    Path(raw_path),
                    workspace_root,
                    description=description,
                )
            except (OSError, RuntimeError, ValueError):
                return regex_artifacts, already
            regex_artifacts = [
                artifact
                for artifact in regex_artifacts
                if artifact.abs_path != normalized_artifact.abs_path
            ]
            regex_artifacts.append(normalized_artifact)
    return regex_artifacts, already


def _bind_write_artifact(
    artifacts: list[ArtifactEvent], raw: dict, workspace_dir: str,
) -> tuple[list[ArtifactEvent], ArtifactEvent | None, bool]:
    """Match one Box-owned write to its discovered file without reassigning a newer version."""
    path = raw.get("abs_path") or raw.get("absolute_path") or raw.get("path")
    if not isinstance(path, str) or not path:
        return artifacts, None, False
    changes = raw.get("file_changes")
    expected = raw.get("sha256") or (changes and changes[0]["after_sha256"])
    try:
        workspace = Path(workspace_dir).resolve()
        target = (workspace / path).resolve()
        if changes and target != workspace / changes[0]["path"]:
            return [], None, True
        if not target.is_relative_to(workspace):
            return artifacts, None, False
        own = next((art for art in artifacts if Path(art.abs_path) == target), None)
        if not expected:
            return artifacts, own, own is None
        # make_artifact skips hashing very large files. Keep the verified
        # version on their events as well, so later registration can check it.
        actual = own.sha256 if own and own.sha256 else file_hash(target)
        if actual and expected.startswith(actual):
            if own is not None and not own.sha256:
                index = artifacts.index(own)
                own = replace(own, sha256=expected[:16])
                artifacts[index] = own
            return artifacts, own, False
    except (OSError, RuntimeError, ValueError):
        return [], None, True
    return [art for art in artifacts if Path(art.abs_path) != target], None, True


def _detect_tool_artifacts(
    tool_call_id: str,
    tool_name: str,
    content: str,
    raw_output: Any,
    pre_files: dict[Path, tuple[int, int]] | None,
    post_files: dict[Path, tuple[int, int]] | None,
    workspace_dir: str,
) -> list[ArtifactEvent]:
    """Discover only files identified by the current tool result.

    Layer 1 (regex): scan ``content`` for ``[filename.ext]`` references that
    resolve under the session cwd. Layer 2 accepts other exact output paths
    corroborated by a pre/post signature change. Workspace changes alone never
    establish task ownership, including files with publication sidecars.
    """
    regex_artifacts, already = _detect_regex_artifacts(
        tool_call_id, tool_name, content, raw_output, workspace_dir
    )
    diff_artifacts = _detect_changed_files(
        tool_call_id, pre_files, post_files, already, workspace_dir, content=content
    )
    return [*regex_artifacts, *diff_artifacts]


def _detect_artifacts_in_chunks(
    tool_call_id: str,
    tool_name: str,
    chunks: Iterator[str],
    workspace_dir: str,
    pre_files: dict[Path, tuple[int, int]] | None = None,
    post_files: dict[Path, tuple[int, int]] | None = None,
    already_emitted: set[str] | None = None,
    *,
    changed_paths: set[Path] | None = None,
) -> list[ArtifactEvent]:
    emitted = set(already_emitted or ())
    artifacts: list[ArtifactEvent] = []
    # Most output windows contain no file references. Resolve changed paths
    # once and avoid repeated workspace scans for those windows.
    candidates_by_file: dict[Path, set[str]] = {}
    if pre_files is not None and post_files is not None:
        root = Path(workspace_dir).resolve()
        for path, signature in post_files.items():
            if pre_files.get(path) == signature:
                continue
            try:
                resolved = path.resolve()
                relative = resolved.relative_to(root).as_posix()
            except (OSError, RuntimeError, ValueError):
                continue
            candidates = {str(resolved), relative}
            if os.name == "nt":
                candidates.add(relative.replace("/", "\\"))
                candidates.add(resolved.as_posix())
                candidates.update(json.dumps(value, ensure_ascii=False)[1:-1] for value in tuple(candidates))
            candidates_by_file[path] = candidates
    candidate_paths = {candidate for candidates in candidates_by_file.values() for candidate in candidates}
    candidate_pattern = re.compile("|".join(re.escape(path) for path in sorted(candidate_paths))) if candidate_paths else None
    overlap = 8192
    recent_references: OrderedDict[str, None] = OrderedDict()
    previous = ""
    current = next(chunks, "")
    while current:
        following = next(chunks, "")
        # Sentinels prevent false path boundaries at cuts.
        window = ("x" if previous else "") + previous + current
        if following:
            window += following[:overlap] + "x"
        references = []
        for match in _ARTIFACT_REF_RE.finditer(window):
            reference = match.group(1)
            if reference in recent_references:
                recent_references.move_to_end(reference)
                continue
            recent_references[reference] = None
            if len(recent_references) > 4096:
                recent_references.popitem(last=False)
            references.append(f"[{reference}]")
        found = []
        if references:
            found, _ = _detect_regex_artifacts(
                tool_call_id, tool_name, "\n".join(references), None, workspace_dir,
            )
        if candidate_pattern and candidate_pattern.search(window):
            matching = {
                path: post_files[path] for path, candidates in candidates_by_file.items()
                if any(candidate in window for candidate in candidates)
            }
            found.extend(_detect_changed_files(
                tool_call_id, pre_files, matching,
                emitted | {artifact.abs_path for artifact in found}, workspace_dir, content=window,
                changed_paths=changed_paths,
            ))
        for artifact in found:
            if artifact.abs_path not in emitted:
                emitted.add(artifact.abs_path)
                artifacts.append(artifact)
        previous = current[-overlap:]
        current = following
    return artifacts


def _detect_text_artifacts(
    tool_call_id: str, tool_name: str, text: str, workspace_dir: str,
    pre_files: dict[Path, tuple[int, int]] | None = None,
    post_files: dict[Path, tuple[int, int]] | None = None,
    already_emitted: set[str] | None = None,
    *,
    changed_paths: set[Path] | None = None,
) -> list[ArtifactEvent]:
    chunks = (text[offset:offset + 65536] for offset in range(0, len(text), 65536))
    return _detect_artifacts_in_chunks(
        tool_call_id, tool_name, chunks, workspace_dir, pre_files, post_files, already_emitted,
        changed_paths=changed_paths,
    )


def _detect_file_artifacts(
    tool_call_id: str, tool_name: str, evidence_files: tuple[Path, ...], workspace_dir: str,
    pre_files: dict[Path, tuple[int, int]] | None = None,
    post_files: dict[Path, tuple[int, int]] | None = None,
    already_emitted: set[str] | None = None,
    *,
    changed_paths: set[Path] | None = None,
) -> list[ArtifactEvent]:
    """Scan tool-owned complete output in bounded overlapping text windows."""
    emitted = set(already_emitted or ())
    artifacts: list[ArtifactEvent] = []
    for path in evidence_files:
        try:
            if path.is_symlink():
                continue
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
            descriptor = os.open(path, flags)
            try:
                if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                    continue
                stream = os.fdopen(descriptor, encoding="utf-8", errors="replace")
                descriptor = -1
            finally:
                if descriptor != -1:
                    os.close(descriptor)
            with stream:
                found = _detect_artifacts_in_chunks(
                    tool_call_id, tool_name, iter(lambda: stream.read(65536), ""),
                    workspace_dir, pre_files, post_files, emitted,
                    changed_paths=changed_paths,
                )
                artifacts.extend(found)
                emitted.update(artifact.abs_path for artifact in found)
        except (OSError, UnicodeError, ValueError):
            _log.warning("Unable to read complete tool output for artifact discovery")
    return artifacts
