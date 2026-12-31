"""Resolve already-prepared file references without granting filesystem access."""
from __future__ import annotations

import os
from hashlib import sha256
from pathlib import Path
import re
import stat
from threading import Event
from typing import Any
from urllib.parse import unquote, urlsplit

from .tools.safety import validate_path_in_workspace


def normalize_file_inputs(
    prompt: list[Any], workspace_dir: str | Path, permission_engine=None,
    *, allow_full_access: bool = False, attachment_grants=None,
    resolved_paths: dict[str, str] | None = None, stopped: Event | None = None,
) -> list[dict[str, Any]]:
    """Validate all links before accepting input; tools recheck access when reading.

    Files outside the bound workspace require the session's existing read
    authorization. A URI is neither an upload instruction nor a permission grant.
    """
    files = []
    seen: set[str] = set()
    links = [block.model_dump(by_alias=True) if hasattr(block, "model_dump") else block
             for block in prompt]
    links = [block for block in links if isinstance(block, dict) and block.get("type") == "resource_link"]
    # Existing host limits: 20 uploads plus 500 explicit source selections.
    if len(links) > 520:
        raise ValueError("INVALID_INPUT_RESOURCE:too_many_files")
    for block in links:
        if stopped is not None and stopped.is_set():
            raise ValueError("INVALID_INPUT_RESOURCE:cancelled")
        uri, name = block.get("uri"), block.get("name")
        if (not isinstance(uri, str) or not uri or len(uri) > 16_384
                or not isinstance(name, str) or not name.strip() or len(name) > 1024
                or any(ord(char) < 32 for char in uri)
                or re.search(r"%(?![0-9a-fA-F]{2})", uri)):
            raise ValueError("INVALID_INPUT_RESOURCE:invalid_uri_or_name")
        try:
            parts = urlsplit(uri)
            if parts.scheme != "file" or parts.query or parts.fragment:
                raise ValueError("unsupported_uri")
            decoded = unquote(parts.path, encoding="utf-8", errors="strict")
            if "\x00" in decoded or "\\" in decoded or (os.name == "nt" and decoded.startswith("//")):
                raise ValueError("invalid_path")
            unc = parts.netloc not in {"", "localhost"}
            if unc:
                host = unquote(parts.netloc, encoding="utf-8", errors="strict")
                if (os.name != "nt" or host in {".", ".."} or re.search(r"[:@/\\?#\x00\s]", host)
                        or not re.match(r"^/(?!\.{1,2}/)[^/]+/.+", decoded)):
                    raise ValueError("unsupported_uri")
                path = Path(f"//{host}{decoded}")
            else:
                if os.name == "nt" and re.match(r"^/[a-zA-Z]:/", decoded):
                    decoded = decoded[1:]
                path = Path(decoded)
            if not path.is_absolute() or ".." in path.parts or (unc and not path.name):
                raise ValueError("invalid_path")
            if unc:
                # Do not contact an arbitrary host just to decide whether it is allowed.
                registered = attachment_grants.match_unc_attachment(path) if attachment_grants else None
                # The host can register either the literal ASCII server or its Unicode name.
                if registered is None and any(label.startswith("xn--") for label in host.lower().split(".")):
                    server = host.lower().encode("ascii").decode("idna")
                    path = Path(f"//{server}{decoded}")
                    registered = attachment_grants.match_unc_attachment(path) if attachment_grants else None
                if registered is not None:
                    path = registered
                elif not allow_full_access and not path.is_relative_to(workspace_dir):
                    raise ValueError("permission_denied")
            if (permission_engine is None and not allow_full_access
                    and validate_path_in_workspace(path, Path(workspace_dir))):
                raise ValueError("outside_session_workspace")
            path = path.resolve(strict=True)
            info = path.stat()
            # Session attachments use their normal exact-path grant. A bare workspace
            # or directory reference must still be a privately owned file.
            if not stat.S_ISREG(info.st_mode) or (
                info.st_nlink != 1 and not (
                    attachment_grants is not None and attachment_grants.has_attachment_file_grant(path)
                )
            ):
                raise ValueError("not_a_regular_owned_file")
            if permission_engine is not None:
                decision = permission_engine.check(
                    capability="filesystem.read", resource={"path": str(path)}, tool_name="input_resource",
                )
                if not decision.allowed:
                    raise ValueError("permission_denied")
            # Stream the version without loading file bodies into the prompt.
            if stopped is not None and stopped.is_set():
                raise ValueError("cancelled")
            with path.open("rb") as stream:
                before = os.fstat(stream.fileno())
                if not stat.S_ISREG(before.st_mode) or before.st_nlink != info.st_nlink:
                    raise ValueError("not_a_regular_owned_file")
                if (before.st_dev, before.st_ino) != (info.st_dev, info.st_ino):
                    opened = path.lstat()
                    if (path.resolve(strict=True) != path
                            or (opened.st_dev, opened.st_ino) != (before.st_dev, before.st_ino)):
                        raise ValueError("invalid_file_identity")
                digest = sha256()
                while True:
                    if stopped is not None and stopped.is_set():
                        raise ValueError("cancelled")
                    chunk = stream.read(1024 * 1024)
                    if not chunk:
                        break
                    digest.update(chunk)
                after = os.fstat(stream.fileno())
                current = path.lstat()
                if (not stat.S_ISREG(current.st_mode) or current.st_nlink != before.st_nlink
                        or path.resolve(strict=True) != path):
                    raise ValueError("not_a_regular_owned_file")
                # Editors may overwrite in place or atomically replace a regular
                # file. The digest describes only the bytes we actually saw.
                changed = (
                    (info.st_dev, info.st_ino) != (before.st_dev, before.st_ino)
                    or (after.st_dev, after.st_ino) != (current.st_dev, current.st_ino)
                    or (before.st_size, before.st_mtime_ns, before.st_ctime_ns)
                    != (after.st_size, after.st_mtime_ns, after.st_ctime_ns)
                )
        except (OSError, ValueError, RuntimeError) as exc:
            raise ValueError(f"INVALID_INPUT_RESOURCE:{exc}") from exc
        if resolved_paths is not None:
            resolved_paths[uri] = str(path)
        if str(path) in seen:
            continue
        seen.add(str(path))
        item = {"name": name, "path": str(path), "uri": path.as_uri(), "size": info.st_size}
        if info.st_nlink > 1:
            item["hardLinkCount"] = info.st_nlink
        item["version"] = {"algorithm": "sha256", "digest": digest.hexdigest()}
        if changed:
            item["version"]["changedDuringRead"] = True
        title = block.get("title")
        if title is not None:
            if not isinstance(title, str) or len(title) > 1024:
                raise ValueError("INVALID_INPUT_RESOURCE:invalid_title")
            item["title"] = title
        mime_type = block.get("mimeType")
        if mime_type is not None:
            if not isinstance(mime_type, str) or len(mime_type) > 256:
                raise ValueError("INVALID_INPUT_RESOURCE:invalid_mime_type")
            item["mimeType"] = mime_type
        files.append(item)
    return files


def verify_input_versions(files: list[dict[str, Any]], workspace_dir: str | Path, permission_engine=None,
                          *, allow_full_access: bool = False, attachment_grants=None,
                          unavailable: list[str] | None = None, stopped: Event | None = None) -> list[str]:
    """Recheck accepted files independently. Callers collecting unavailable paths can continue."""
    changed = []
    for item in files:
        if stopped is not None and stopped.is_set():
            break
        try:
            current, = normalize_file_inputs(
                [{"type": "resource_link", **item}], workspace_dir, permission_engine,
                allow_full_access=allow_full_access, attachment_grants=attachment_grants, stopped=stopped,
            )
        except (OSError, ValueError) as exc:
            if unavailable is None:
                raise ValueError("INPUT_RESOURCE_VERSION_UNAVAILABLE") from exc
            unavailable.append(item["path"])
            continue
        if (current["path"] != item["path"] or current["version"] != item.get("version")
                or item.get("version", {}).get("changedDuringRead")):
            changed.append(item["path"])
    return changed
