"""A render's private Office profile lives in host scratch, outside the deck."""

from contextlib import contextmanager, suppress
import os
from pathlib import Path
import runpy
import secrets
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET


@contextmanager
def pending_file(directory, suffix):
    """Yield a closed staging file on the destination volume for a later rename."""
    with tempfile.NamedTemporaryFile(dir=directory, suffix=suffix, prefix=".ppt068-", delete=False) as stream:
        path = Path(stream.name)
    try:
        yield path
    finally:
        if path.exists():
            with suppress(OSError):
                path.unlink()


def _render_fonts(project, faces):
    # Desktop skills can be updated separately from the runtime.
    helper = os.environ.get("BOX_AGENT_PROJECT_FONTS")
    if not helper:
        source = Path(__file__).resolve()
        if len(source.parents) <= 5 or source.parents[4].name != "skills":
            return [], {}
        helper = source.parents[5] / "assets" / "project_fonts.py"
    if not Path(helper).is_file():
        return [], {}
    fonts = runpy.run_path(str(helper))
    runtime = fonts["bundled_font_dir"]()
    if project and not (project / "fonts").is_dir() and not (project / "materials/font-config.json").is_file():
        project = os.environ.get("BOX_AGENT_WORKSPACE_DIR") or project
    directories = [fonts["project_font_dir"](project), runtime]
    if "font_family" not in fonts:
        # Older desktop runtimes provide only the SC defaults.
        return directories, {"BOX_AGENT_PPT_BODY_FONT": "Noto Sans SC"}
    defaults = {}
    for role in ("body", "title"):
        path = fonts["font_path"](project, role=role, exact=True)
        if path:
            directories.append(path.parent)
            defaults[f"BOX_AGENT_PPT_{role.upper()}_FONT"] = fonts["font_family"](path)
    for family, weight, style in sorted(faces):
        path = fonts["font_path"](project, family=family, weight=weight, style=style, exact=True)
        if path and not path.is_relative_to(runtime):
            directories.append(path.parent)
    return directories, defaults


@contextmanager
def fontconfig_env(project=None, faces=()):
    """Use absolute font paths even in the renderer's private working directory."""
    template = Path(__file__).resolve().parents[1] / "assets/fonts/fonts.conf"
    config = ET.parse(template)
    directories, defaults = _render_fonts(project, faces)
    for folder in reversed(list(dict.fromkeys(directories))):
        if folder.is_dir():
            directory = ET.Element("dir")
            directory.text = str(folder.resolve())
            config.getroot().insert(0, directory)
    with pending_file(None, ".conf") as path:
        config.write(path, encoding="utf-8", xml_declaration=True)
        yield {**os.environ, **defaults, "FONTCONFIG_FILE": str(path)}


def reclaim(path: Path, token: str) -> None:
    if (path.is_symlink() or path.parent.resolve() != Path(tempfile.gettempdir()).resolve()
            or not path.name.startswith("ppt068-render-")):
        return
    marker = path / ".render-owner"
    if len(token) == 32 and not marker.is_symlink() and marker.read_text() == token:
        shutil.rmtree(path)


@contextmanager
def office_scratch():
    folder = Path(tempfile.mkdtemp(prefix="ppt068-render-"))
    token = secrets.token_hex(16)
    (folder / ".render-owner").write_text(token)
    try:
        yield folder
    finally:
        # The helper inherits host file protections. A denied delete leaves OS
        # scratch for the host to reclaim and cannot mark the render as failed.
        with suppress(OSError):
            # Windows locks a process's working directory until it exits.
            subprocess.Popen([sys.executable, __file__, str(folder), token],
                             cwd=folder.parent, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, close_fds=True,
                             start_new_session=os.name == "posix")


@contextmanager
def staging_directory(parent: Path):
    # Keep publication atomic even when the OS temp directory is on another volume.
    folder = Path(tempfile.mkdtemp(prefix=".sn-ppt-preview-", dir=parent))
    try:
        yield folder
    finally:
        with suppress(OSError):
            if not any(folder.iterdir()):
                folder.rmdir()
            # Keep interrupted exports here for preview recovery.


if __name__ == "__main__" and len(sys.argv) == 3:
    with suppress(OSError):
        reclaim(Path(sys.argv[1]), sys.argv[2])
