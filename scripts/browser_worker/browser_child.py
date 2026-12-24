"""Remote filesystem binding for the native SubAgentTool write scope."""

from __future__ import annotations

from box_agent.tools.file.patch_parser import parse_patch

if __package__:
    from .browser_permissions import _remote_path
else:
    from browser_permissions import _remote_path


async def child_write_targets(
    session, name: str, arguments: dict, scopes: tuple[str, ...], pending: dict[str, tuple[str, ...]],
) -> list[str]:
    """Resolve symlinks on the executor, then bind the concrete outputs for this operation."""
    if name == "apply_patch":
        outputs = list(parse_patch(arguments["patch"]))
    elif name == "publish_artifact" and arguments.get("action") in {"commit", "abort"}:
        outputs = list(pending.get(arguments.get("write_id"), ()))
    else:
        key = "output_path" if name == "extract_email_attachment" else "path"
        outputs = [arguments[key]] if arguments.get(key) else []
    if not outputs or not scopes:
        raise ValueError("WRITE_SCOPE_VIOLATION: missing delegated output target.")
    rows = await session.resolve_paths([*scopes, *outputs])
    roots = [_remote_path(row["path"]) for row in rows[:len(scopes)]]
    targets = [row["path"] for row in rows[len(scopes):]]
    for target in targets:
        if not any(_remote_path(target).is_relative_to(root) for root in roots):
            raise ValueError(f"WRITE_SCOPE_VIOLATION: {target} is outside the delegated write scope.")
    return targets
