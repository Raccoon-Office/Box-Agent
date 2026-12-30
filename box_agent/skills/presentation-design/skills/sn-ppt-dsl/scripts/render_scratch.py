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


def _render_fonts(project, faces, preview_fonts=None):
    # Desktop skills can be updated separately from the runtime.
    helper = os.environ.get("BOX_AGENT_PROJECT_FONTS")
    if not helper:
        source = Path(__file__).resolve()
        if len(source.parents) <= 5 or source.parents[4].name != "skills":
            return [], {}, {}
        helper = source.parents[5] / "assets" / "project_fonts.py"
    if not Path(helper).is_file():
        return [], {}, {}
    fonts = runpy.run_path(str(helper))
    runtime = fonts["bundled_font_dir"]()
    if project and not (project / "fonts").is_dir() and not (project / "materials/font-config.json").is_file():
        project = os.environ.get("BOX_AGENT_WORKSPACE_DIR") or project
    directories = [fonts["project_font_dir"](project), runtime]
    if "font_family" not in fonts:
        # Older desktop runtimes provide only the SC defaults.
        return directories, {"BOX_AGENT_PPT_BODY_FONT": "Noto Sans SC"}, {}
    defaults = {}
    for role in ("body", "title"):
        path = fonts["font_path"](project, role=role, exact=True)
        if path:
            directories.append(path.parent)
            defaults[f"BOX_AGENT_PPT_{role.upper()}_FONT"] = fonts["font_family"](path)
    aliases = {}
    for family, weight, style in sorted(faces):
        path = fonts["font_path"](project, family=family, weight=weight, style=style, exact=True)
        if not path:
            continue
        if not path.is_relative_to(runtime):
            directories.append(path.parent)
        if preview_fonts is not None:
            # Use only the runtime's fonts and its resolved catalog cache. Project uploads
            # and local system fonts are never copied into the disposable presentation.
            cache_root = fonts.get("_cache_root")
            if (path.resolve().is_relative_to(runtime.resolve())
                    or (cache_root and path.resolve().is_relative_to(cache_root().resolve()))):
                preview_fonts.add(path)
        actual = fonts["font_family"](path)
        if actual and actual.casefold() != family.casefold():
            aliases[family] = actual
    return directories, defaults, aliases


def preview_with_fonts(source, scratch, paths):
    """macOS Office uses native fonts and can choose a different fallback on each render."""
    if not paths:
        return source
    parents = Path(__file__).resolve().parents
    if len(parents) <= 4 or parents[4].name != "skills":
        return source
    helper = parents[4] / "presentation-suite/skills/sn-ppt-standard/scripts/export_pptx/lib/embed_fonts.py"
    if not helper.is_file():
        return source
    target = scratch / source.name
    try:
        writer = runpy.run_path(str(helper)).get("write_preview_copy")
        if writer and writer(source, target, paths):
            return target
    except (OSError, ImportError, ValueError, KeyError, SyntaxError) as exc:
        print(f"预览字体未载入，沿用原稿渲染：{exc}", file=sys.stderr)
    return source


def _office_font_aliases(profile, aliases):
    """Resolve names before LibreOffice picks a weight, in this render's fresh profile."""
    settings = ET.Element("oor:items", {"xmlns:oor": "http://openoffice.org/2001/registry"})
    path = "/org.openoffice.Office.Common/Font/Substitution"

    def property_value(parent, name, value):
        prop = ET.SubElement(parent, "prop", {"oor:name": name, "oor:op": "fuse"})
        ET.SubElement(prop, "value").text = value

    property_value(ET.SubElement(settings, "item", {"oor:path": path}), "Replacement", "true")
    for index, (requested, actual) in enumerate(aliases.items()):
        item = ET.SubElement(settings, "item", {"oor:path": path + "/FontPairs"})
        pair = ET.SubElement(item, "node", {"oor:name": f"_{index}", "oor:op": "replace"})
        property_value(pair, "ReplaceFont", requested)
        property_value(pair, "SubstituteFont", actual)
        property_value(pair, "Always", "true")
    user = profile / "user"
    user.mkdir(parents=True)
    ET.ElementTree(settings).write(user / "registrymodifications.xcu", encoding="utf-8", xml_declaration=True)


@contextmanager
def fontconfig_env(project=None, faces=(), *, office_profile=None, preview_fonts=None):
    """Use absolute font paths even in the renderer's private working directory."""
    template = Path(__file__).resolve().parents[1] / "assets/fonts/fonts.conf"
    config = ET.parse(template)
    directories, defaults, aliases = _render_fonts(project, faces, preview_fonts)
    if aliases and office_profile is not None:
        _office_font_aliases(office_profile, aliases)
    # A localized catalog alias may be absent from the font's own name table.
    # Keep the requested name in the editable deck and resolve it only for rendering.
    for requested, actual in aliases.items():
        alias = ET.SubElement(config.getroot(), "alias", binding="strong")
        ET.SubElement(alias, "family").text = requested
        ET.SubElement(ET.SubElement(alias, "prefer"), "family").text = actual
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
