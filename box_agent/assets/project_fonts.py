"""Resolve local fonts for a single project. Also executable by HTML skills."""

from __future__ import annotations

import argparse
import base64
import hashlib
import io
import json
import os
import sys
from pathlib import Path

_DEFAULT_FONTS = {
    "body": ("NotoSansSC.ttf", "NotoSansSC-Regular.otf"),
    "title": ("NotoSansSC.ttf", "NotoSansSC-Regular.otf"),
    "serif": ("NotoSerifSC.ttf", "NotoSansSC.ttf", "NotoSansSC-Regular.otf"),
}
_FONT_SUFFIXES = {".ttf", ".otf"}


def _config(root: Path) -> dict:
    path = _project_path(root, "materials/font-config.json")
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    if not isinstance(value, dict):
        raise ValueError(f"expected a font configuration object in {path}")
    return value


def _project_path(root: Path, relative: str) -> Path:
    resolved = (root / relative).resolve()
    if not resolved.is_relative_to(root):
        raise ValueError("project font paths must be inside the project")
    return resolved


def bundled_font_dir() -> Path:
    here = Path(__file__).resolve().parent
    packaged = here / "fonts"
    if packaged.is_dir():
        return packaged
    return here.parent / "skills" / "presentation-suite" / "fonts"


def _root(project: str | Path | None) -> Path:
    return Path(project or os.environ.get("BOX_AGENT_WORKSPACE_DIR") or Path.cwd()).resolve()


def _font_dir(root: Path, config: dict) -> Path:
    directory = config.get("font_dir", "fonts")
    if not isinstance(directory, str) or not directory.strip() or Path(directory).is_absolute():
        raise ValueError("font_dir must be a directory relative to the project")
    return _project_path(root, directory)


def project_font_dir(project: str | Path | None = None) -> Path:
    root = _root(project)
    return _font_dir(root, _config(root))


def _candidates(directory: Path) -> list[Path]:
    if not directory.is_dir():
        return []
    return sorted(
        (path.resolve() for path in directory.iterdir()
         if path.suffix.lower() in _FONT_SUFFIXES and path.is_file()
         and path.resolve().is_relative_to(directory.resolve())),
        key=lambda path: (path.name.casefold(), path.name),
    )


def _registered_paths(root: Path, config: dict, *, portable: bool) -> dict[str, Path]:
    if portable and not config.get("license_acknowledged"):
        return {}
    paths = {}
    for item in config.get("fonts") or []:
        if not isinstance(item, dict) or not isinstance(item.get("source_path"), str):
            continue
        path = _project_path(root, item["source_path"])
        if path.suffix.lower() not in _FONT_SUFFIXES or not path.is_file():
            continue
        if portable and hashlib.sha256(path.read_bytes()).hexdigest() != item.get("sha256"):
            continue
        font_id = item.get("id")
        if isinstance(font_id, str):
            paths[font_id] = path
    return paths


def _metadata(path: Path) -> tuple[str, str, int] | None:
    """Inspect file metadata using the libraries already used by the renderers."""
    try:
        from fontTools.ttLib import TTFont, TTLibError
    except ImportError:
        try:
            from PIL import ImageFont

            family, style = ImageFont.truetype(str(path), size=16).getname()
        except (ImportError, OSError):
            return None
        return family, style.lower(), 700 if "bold" in style.lower() else 400

    try:
        with TTFont(path, lazy=True) as font:
            name = font["name"]
            family = name.getBestFamilyName()
            style = name.getBestSubFamilyName() or ""
            return (family, style.lower(), font["OS/2"].usWeightClass) if family else None
    except (OSError, TTLibError, KeyError, ValueError, UnicodeError):
        return None


def _match(
    paths: list[Path], family: str | None, weight: int, style: str, text: str | None,
) -> Path | None:
    ranked = []
    for path in paths:
        metadata = _metadata(path)
        if metadata is None or not _supports_text(path, text):
            continue
        actual, variant, actual_weight = metadata
        if family and actual.casefold() != family.casefold():
            continue
        actual_style = "italic" if "italic" in variant else "oblique" if "oblique" in variant else "normal"
        ranked.append((actual_style != style, abs(actual_weight - weight), path))
    return min(ranked)[2] if ranked else None


def _supports_text(path: Path, text: str | None) -> bool:
    if not text:
        return True
    try:
        from fontTools.ttLib import TTFont, TTLibError
    except ImportError:
        return True
    try:
        with TTFont(path, lazy=True) as font:
            cmap = font.getBestCmap() or {}
            return all(ord(char) in cmap for char in set(text) if char.isprintable())
    except (OSError, TTLibError, KeyError, ValueError):
        return False


def font_path(
    project: str | Path | None = None,
    *,
    role: str = "body",
    family: str | None = None,
    weight: int = 400,
    style: str = "normal",
    portable: bool = False,
    text: str | None = None,
) -> Path | None:
    """Return the actual font file. A missing local face leaves system fallback to the caller."""
    root = _root(project)
    config = _config(root)
    roles = config.get("roles") or {}
    selection = roles.get(role, {}) if isinstance(roles, dict) else {}
    if not isinstance(selection, dict):
        selection = {}
    directory = _font_dir(root, config)
    registered = _registered_paths(root, config, portable=portable)
    project_fonts = _candidates(directory)
    if portable:
        approved = set(registered.values())
        project_fonts = [path for path in project_fonts if path in approved]
    if not family and selection.get("kind") == "builtin":
        family = selection.get("family")
    if not family and selection.get("kind") == "custom":
        path = registered.get(selection.get("font_id"))
        if path and _metadata(path) and _supports_text(path, text):
            return path
    chosen = _match(project_fonts, family, weight, style, text)
    if chosen:
        return chosen
    bundled = bundled_font_dir()
    if family:
        chosen = _match(_candidates(bundled), family, weight, style, text)
        if chosen:
            return chosen
    for name in _DEFAULT_FONTS.get(role, _DEFAULT_FONTS["body"]):
        if (bundled / name).is_file():
            return bundled / name
    return None


def apply_matplotlib_font(figure, project: str | Path | None = None) -> Path | None:
    """Apply the selected file to titles, ticks, legends and annotations before saving."""
    from matplotlib.text import Text

    for axes in figure.axes:
        axes.get_xticklabels()
        axes.get_yticklabels()
    labels = figure.findobj(match=Text)
    text = "".join(label.get_text() for label in labels if label.get_visible())
    chosen = font_path(project, text=text)
    if chosen:
        for label in labels:
            properties = label.get_fontproperties().copy()
            properties.set_file(chosen)
            label.set_fontproperties(properties)
    return chosen


def _web_payload(path: Path, text: str | None, alias: str) -> tuple[str, bytes]:
    if text:
        try:
            from fontTools import subset
        except ImportError:
            pass
        else:
            options = subset.Options()
            options.flavor = "woff"
            options.name_IDs = ["*"]
            with subset.load_font(path, options) as font:
                if "OS/2" not in font or not font["OS/2"].fsType & 0x100:
                    subsetter = subset.Subsetter(options=options)
                    subsetter.populate(text=text + "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz.,:%−-+ ")
                    subsetter.subset(font)
                    # The subset has a new family name; preserve the copyright and license entries.
                    for name in font["name"].names:
                        if name.nameID in (1, 3, 4, 6, 16, 21):
                            name.string = alias.replace(" ", "") if name.nameID == 6 else alias
                    output = io.BytesIO()
                    subset.save_font(font, output, options)
                    return "woff", output.getvalue()
    return ("otf" if path.suffix.lower() == ".otf" else "ttf"), path.read_bytes()


def _css_face(path: Path, name: str, text: str | None) -> tuple[str, str]:
    kind, payload = _web_payload(path, text, name)
    metadata = _metadata(path)
    family = name if kind == "woff" or not metadata else metadata[0]
    alias = json.dumps(family, ensure_ascii=False).replace("<", chr(92) + "3c ")
    encoded = base64.b64encode(payload).decode("ascii")
    return alias, (
        f"@font-face {{font-family:{alias};src:url('data:font/{kind};base64,{encoded}');"
        "font-display:block;}"
    )


def web_css(path: Path, *, role: str = "body", text: str | None = None) -> str:
    """Create portable CSS for an authoring template or an intermediate composition."""
    # A subset alias belongs to these source glyphs, not to another open deck.
    reference = f"{path.resolve()}\0{text or ''}".encode("utf-8")
    tag = hashlib.sha256(reference).hexdigest()[:12]
    alias, face = _css_face(path, f"Project Font {role} {tag}", text)
    faces = [face]
    stack = [alias]
    bundled = bundled_font_dir()
    fallback = bundled / "NotoSansSC.ttf"
    if path != fallback and fallback.is_file() and not _supports_text(path, text):
        alias, face = _css_face(fallback, f"Bundled Font {role} {tag}", text)
        if alias not in stack:
            faces.append(face)
            stack.append(alias)
    stack.append("serif" if role == "serif" else "sans-serif")
    variable = "--font-serif" if role == "serif" else "--font-title" if role == "title" else "--font-sans"
    license_path = bundled / "OFL-1.1.txt"
    if (path.is_relative_to(bundled) or len(faces) > 1) and license_path.is_file():
        license_text = license_path.read_text("utf-8").replace("*/", "* /")
        # Embed notices in the exported stylesheet.
        faces.insert(0, "/*\n" + license_text.replace("</", "< /") + "\n*/")
    families = ",".join(stack)
    selector = ".project-font" if role == "body" else f".project-font-{role}"
    faces.extend((f":root {{{variable}:{families};}}", f"{selector} {{font-family:{families};}}"))
    return "\n".join(faces) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", type=Path)
    parser.add_argument("--role", choices=_DEFAULT_FONTS, default="body")
    parser.add_argument("--family")
    parser.add_argument("--weight", type=int, default=400)
    parser.add_argument("--style", choices=("normal", "italic", "oblique"), default="normal")
    parser.add_argument("--css", action="store_true", help="Emit self-contained CSS using redistributable fonts")
    parser.add_argument("--text-file", type=Path, help="Text to cover, and retain in a web-font subset")
    parser.add_argument("--render-only", action="store_true", help="Generate CSS for a temporary render")
    parser.add_argument("--stdin", action="store_true", help="Read visible text from standard input")
    parser.add_argument("--single-face", action="store_true", help="Prefer a single file covering the requested text")
    args = parser.parse_args()
    if args.stdin and args.text_file:
        parser.error("choose --stdin or --text-file")
    text = (sys.stdin.buffer.read().decode("utf-8") if args.stdin
            else args.text_file.read_text("utf-8") if args.text_file else None)
    if args.render_only and not args.css:
        parser.error("--render-only requires --css")
    chosen = font_path(
        args.project, role=args.role, family=args.family, weight=args.weight, style=args.style,
        portable=args.css and not args.render_only, text=text if not args.css or args.single_face else None,
    )
    if chosen is None:
        parser.exit(1, "No local font was available.\n")
    if args.css:
        print(web_css(chosen, role=args.role, text=text))
    else:
        print(chosen)


if __name__ == "__main__":
    main()
