"""Resolve configured Skill sources without moving or changing user directories."""

import json
import os
from pathlib import Path

from .config import Config
from .resource_paths import bundled_resource_dir
from .user_paths import box_agent_home, configured_box_agent_home, state_path

BUILTIN_SKILLS_ENV = "BOX_AGENT_BUILTIN_SKILLS_DIR"
_BUNDLED_GUI_SKILLS = ("browser-use", "computer-use", "office-gui-basics")


def host_plugin_skills_dir() -> Path | None:
    """The desktop selects the Agent registry or the legacy host-owned tree."""
    raw = os.environ.get("BOX_AGENT_PLUGIN_SKILLS_DIR")
    if raw is None:
        return None
    path = Path(raw.strip()).expanduser()
    if not raw.strip() or not path.is_absolute():
        raise ValueError("BOX_AGENT_PLUGIN_SKILLS_DIR must be an absolute directory")
    plugins = box_agent_home().resolve() / "plugins"
    if path == plugins / "packages":
        # The loader consults the registry, never recursively scans this tree.
        return path
    expected = plugins / "skills"
    if path.resolve() != expected:
        raise ValueError("Plugin Skills must be inside the active profile's plugin directory")
    return expected


def resolve_builtin_skills_dir(config: Config) -> Path:
    """Prefer a host's process-local source; retain legacy config lookup otherwise.

    The desktop passes this value only to its Agent child. Shared config.yaml
    remains unchanged, so another client or a downgraded app keeps its source.
    """
    override = os.environ.get(BUILTIN_SKILLS_ENV)
    if override is not None:
        skills_path = Path(override.strip()).expanduser()
        if not override.strip() or not skills_path.is_absolute():
            raise ValueError(f"{BUILTIN_SKILLS_ENV} must be an absolute directory")
    else:
        skills_path = Path(config.tools.skills_dir).expanduser()
    package = Config.get_package_dir().resolve()
    bundled = bundled_resource_dir("skills", package_dir=package).resolve()
    if skills_path.is_absolute():
        builtin = skills_path
    elif (
        bundled != package / "skills"
        and skills_path == Path("skills")
        and "skills_dir" not in config.tools.model_fields_set
    ):
        # Only the implicit default bypasses the legacy relative lookup.
        builtin = bundled
    else:
        packaged_candidate = package / skills_path
        if bundled != package / "skills" and skills_path.parts and skills_path.parts[0] == "skills":
            packaged_candidate = bundled.joinpath(*skills_path.parts[1:])
        candidates = [skills_path, Path("box_agent") / skills_path, packaged_candidate]
        if configured_box_agent_home() is not None:
            candidates = [packaged_candidate]
        builtin = candidates[0]
        for candidate in candidates:
            if candidate.exists():
                builtin = candidate.resolve()
                break
    if configured_box_agent_home() is not None:
        resolved = builtin.resolve()
        if not resolved.is_relative_to(bundled) and not resolved.is_relative_to(package):
            builtin = state_path("skills", resolved)
    return builtin


def bundled_gui_skill_dirs(builtin_dir: Path) -> tuple[Path, ...]:
    """Let an opted-in host use the GUI guides shipped with this runtime."""
    if os.environ.get("BOX_AGENT_PREFER_BUNDLED_GUI_SKILLS") != "1":
        return ()
    bundled = bundled_resource_dir("skills", package_dir=Config.get_package_dir()).resolve()
    if builtin_dir.resolve() == bundled:
        return ()
    return tuple(
        bundled / name for name in _BUNDLED_GUI_SKILLS
        if (bundled / name / "SKILL.md").is_file()
    )


def managed_builtin_skills_dir(config: Config) -> Path | None:
    """Only host-managed manifests opt into the additional read-only root.

    Legacy custom sources keep their behavior. Never make the user Skills
    directory or one of its ancestors read-only, even for a bad host config.
    """
    if not getattr(config.tools, "enable_skills", False):
        return None
    try:
        root = resolve_builtin_skills_dir(config).resolve()
        if state_path("skills").resolve().is_relative_to(root):
            return None
        manifest = root / "_manifest.json"
        if manifest.is_symlink():
            return None
        data = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, ValueError, RuntimeError):
        # A legacy missing/unreadable/custom source must not disable other tools.
        return None
    return root if isinstance(data, dict) and data.get("desktopManaged") is True else None
