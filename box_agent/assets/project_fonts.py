"""Resolve project, runtime and on-demand fonts for Python and HTML skills."""

from __future__ import annotations

import argparse
import base64
import hashlib
import io
import json
import os
import re
import struct
import sys
import tempfile
from http.client import HTTPException
from pathlib import Path
from urllib.parse import SplitResult, urlsplit
from urllib.request import HTTPRedirectHandler, build_opener, urlopen

_DEFAULT_FONTS = {
    "body": ("NotoSansSC.ttf", "NotoSansSC-Regular.otf"),
    "title": ("NotoSansSC.ttf", "NotoSansSC-Regular.otf"),
    "serif": ("NotoSerifSC.ttf", "NotoSansSC.ttf", "NotoSansSC-Regular.otf"),
}
_FONT_SUFFIXES = {".ttf", ".otf"}
_MAX_DOWNLOAD = 64 * 1024 * 1024
_PUBLIC_RESOURCE_BASE = "https://sta-volc.xiaohuanxiong.com/office-agent"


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
    return Path(__file__).resolve().parent / "fonts"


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


def _candidates(directory: Path, *, recursive: bool = False) -> list[Path]:
    if not directory.is_dir():
        return []
    return sorted(
        (path.resolve() for path in (directory.rglob("*") if recursive else directory.iterdir())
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
    except (OSError, TTLibError, KeyError, ValueError, struct.error, AssertionError):
        return None


def _match(
    fonts: dict[Path, tuple[str, str, int] | None], families: set[str],
    weight: int, style: str, text: str | None,
) -> Path | None:
    ranked = []
    for path, metadata in fonts.items():
        if metadata is None:
            continue
        actual, variant, actual_weight = metadata
        if families and actual.casefold() not in families:
            continue
        if not _supports_text(path, text):
            continue
        actual_style = "italic" if "italic" in variant else "oblique" if "oblique" in variant else "normal"
        ranked.append((actual_style != style, abs(actual_weight - weight), path))
    return min(ranked)[2] if ranked else None


def font_family(path: Path) -> str | None:
    """Read the actual typeface name for editable documents."""
    metadata = _metadata(path)
    return metadata[0] if metadata else None


def _family_names(face: dict) -> set[str]:
    aliases = face.get("aliases", [])
    names = [face["family"], *(aliases if isinstance(aliases, list) else [])]
    return {name.casefold() for name in names if isinstance(name, str)}


def _catalog_face(family: str, weight: int, style: str) -> dict | None:
    """Only the runtime catalog can supply paths or legacy URLs, never project text."""
    try:
        catalog = json.loads((bundled_font_dir() / "catalog.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    fonts = catalog.get("fonts") if isinstance(catalog, dict) else None
    if not isinstance(fonts, dict):
        return None
    faces = []
    for name, entry in fonts.items():
        for row in entry if isinstance(entry, list) else [entry]:
            if isinstance(row, str):
                row = {"url": row}
            if isinstance(row, dict) and isinstance(row.get("weight", 400), int):
                face = {**row, "family": name}
                if family.casefold() in _family_names(face):
                    faces.append(face)
    return min(
        faces,
        key=lambda face: (face.get("style", "normal") != style, abs(face.get("weight", 400) - weight)),
        default=None,
    )


def catalog_family(family: str) -> str | None:
    """Resolve a localized family name without downloading a font."""
    face = _catalog_face(family, 400, "normal")
    return face["family"] if face else None


def _cache_root() -> Path:
    home = Path(os.environ.get("BOX_AGENT_HOME") or Path.home() / ".box-agent").expanduser()
    return home / "cache" / "fonts"


def catalog_font_path(
    family: str, weight: int = 400, style: str = "normal", *, portable: bool = False,
) -> Path | None:
    """Publish a complete, readable font in the user's cache, never inside the app."""
    return _catalog_file(_catalog_face(family, weight, style), portable=portable)


def _font_origin(parsed: SplitResult) -> tuple[str, str, int]:
    if (parsed.scheme not in ("http", "https") or not parsed.hostname
            or parsed.username is not None or parsed.port == 0 or parsed.netloc.endswith(":")):
        raise ValueError("Invalid font resource origin")
    return parsed.scheme, parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80)


def _is_public_resource_base(base: str) -> bool:
    try:
        root, public = urlsplit(base), urlsplit(_PUBLIC_RESOURCE_BASE)
        return (
            _font_origin(root) == _font_origin(public)
            and root.path.rstrip("/") == public.path
            and not re.search(r"[?#\\\s]", base)
        )
    except ValueError:
        return False


def _resource_settings() -> tuple[str, str]:
    mode = os.environ.get("RACCOON_RESOURCE_MODE")
    base = os.environ.get("RACCOON_RESOURCE_BASE_URL")
    private = os.environ.get("RACCOON_PRIVATE_DEPLOYMENT") == "true"
    # An inherited default cannot relax a private host's policy. An explicit
    # empty address still clears the previous deployment on logout.
    if private and mode == "default":
        mode = None
    legacy = mode is None and base is None
    if legacy:
        base = os.environ.get("RACCOON_RUNTIME_CDN_BASE_URL")
    base = (base or "").strip()
    # Keep the same public cache key across legacy and current hosts.
    if not private and (legacy or mode == "default") and (not base or _is_public_resource_base(base)):
        return "default", _PUBLIC_RESOURCE_BASE
    return (mode if mode is not None else "configured-only", base.rstrip("/"))


def _catalog_url(face: dict, *, base: str, restricted: bool) -> str | None:
    relative = face.get("path")
    if relative is None:
        url = face.get("url")
        if not isinstance(url, str):
            return None
        # Older catalogs stored the complete public URL. Keep only its resource path
        # when the host supplies a different deployment.
        if not url.startswith(_PUBLIC_RESOURCE_BASE + "/agent-resources/fonts/"):
            parsed = urlsplit(url)
            if not restricted and parsed.scheme == "https" and parsed.hostname and parsed.username is None:
                return url
            return None
        relative = url.removeprefix(_PUBLIC_RESOURCE_BASE + "/")
    if not isinstance(relative, str) or not relative.startswith("agent-resources/fonts/"):
        return None
    if any(part in (".", "..") or not re.fullmatch(r"[\w.+@-]+", part, re.ASCII)
           for part in relative.split("/")):
        return None

    if not base:
        if restricted:
            return None
        base = _PUBLIC_RESOURCE_BASE
    root = urlsplit(base)
    if root.scheme != "https" and not (restricted and root.scheme == "http"):
        return None
    if (not root.hostname or root.username is not None or root.port == 0
            or re.search(r"[?#\\\s]", base)):
        return None
    if restricted and root.hostname.rstrip(".") == urlsplit(_PUBLIC_RESOURCE_BASE).hostname:
        return None
    if root.path.endswith("/agent-resources"):
        relative = relative.removeprefix("agent-resources/")
    return f"{base}/{relative}"


class _SameOriginFontRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, message, headers, url):
        if _font_origin(urlsplit(request.full_url)) != _font_origin(urlsplit(url)):
            raise ValueError("Font redirect outside the configured resource origin")
        return super().redirect_request(request, fp, code, message, headers, url)


def _catalog_file(face: dict | None, *, portable: bool) -> Path | None:
    if not face or (portable and (face.get("license") != "OFL-1.1" or not face.get("sha256"))):
        return None
    names = _family_names(face)
    mode, base = _resource_settings()
    if mode not in ("default", "configured-only"):
        # Offline and unknown policies cannot authorize a network request.
        return None
    restricted = mode == "configured-only"
    try:
        url = _catalog_url(face, base=base, restricted=restricted)
        if not url:
            return None
        digest = face.get("sha256", "")
        key = hashlib.sha256(f"{url}\0{digest}".encode()).hexdigest()
        directory = _cache_root() / key
        for suffix in _FONT_SUFFIXES:
            cached = directory / ("font" + suffix)
            if cached.is_file() and (font_family(cached) or "").casefold() in names:
                return cached
        fetch = build_opener(_SameOriginFontRedirect()).open if restricted else urlopen
        with fetch(url, timeout=8) as response:
            data = response.read(_MAX_DOWNLOAD + 1)
            expected = response.headers.get("Content-Length")
            if expected is not None and len(data) != int(expected):
                return None
        if len(data) > _MAX_DOWNLOAD or not data.startswith((b"OTTO", b"\x00\x01\x00\x00", b"true")):
            return None
        if digest and hashlib.sha256(data).hexdigest() != digest:
            return None
        suffix = ".otf" if data.startswith(b"OTTO") else ".ttf"
        directory.mkdir(parents=True, exist_ok=True)
        target = directory / ("font" + suffix)
        with tempfile.TemporaryDirectory(dir=directory) as staging:
            candidate = Path(staging) / target.name
            candidate.write_bytes(data)
            if (font_family(candidate) or "").casefold() not in names:
                return None
            candidate.replace(target)
        return target
    except (OSError, HTTPException, ValueError):
        return None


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
    except (OSError, TTLibError, KeyError, ValueError, struct.error, AssertionError):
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
    exact: bool = False,
) -> Path | None:
    """Prefer project files, then offline faces, then a catalog entry for a named family."""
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
    names = {family.casefold()} if family else set()
    local = {path: _metadata(path) for path in project_fonts}
    chosen = _match(local, names, weight, style, text)
    if chosen:
        return chosen
    bundled = bundled_font_dir()
    if family:
        runtime = {path: _metadata(path) for path in _candidates(bundled, recursive=True)}
        chosen = _match(runtime, names, weight, style, text)
        if chosen:
            return chosen
        # Resolve aliases only after an exact local miss. Reuse the inspected
        # files, including the same authorization filter, before trying the CDN.
        face = _catalog_face(family, weight, style)
        aliases = _family_names(face) - names if face else set()
        if aliases:
            for fonts in (local, runtime):
                chosen = _match(fonts, aliases, weight, style, text)
                if chosen:
                    return chosen
        chosen = _catalog_file(face, portable=portable)
        if chosen and _supports_text(chosen, text):
            return chosen
    if exact:
        return None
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
    licenses = set()
    if path.is_relative_to(bundled):
        stem = path.stem.removeprefix("canvas-").split("-", 1)[0]
        notices = (
            path.with_name(f"{stem}-OFL.txt"),
            path.with_name(f"{stem}-LICENSE.txt"),
            path.parent / "LICENSE",
        )
        licenses.add(next((notice for notice in notices if notice.is_file()), bundled / "OFL-1.1.txt"))
    if path.is_relative_to(_cache_root()) or len(faces) > 1:
        licenses.add(bundled / "OFL-1.1.txt")
    for license_path in sorted(licenses):
        if not license_path.is_file():
            continue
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
    parser.add_argument("--exact", action="store_true", help="Report a missing family instead of substituting a default")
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
    if args.exact and not args.family:
        parser.error("--exact requires --family")
    chosen = font_path(
        args.project, role=args.role, family=args.family, weight=args.weight, style=args.style,
        exact=args.exact,
        portable=args.css and not args.render_only, text=text if not args.css or args.single_face else None,
    )
    if chosen is None:
        if args.exact and _catalog_face(args.family, args.weight, args.style):
            parser.exit(3, "Catalog font unavailable for this use. Use an offline fallback.\n")
        parser.exit(1, "No local font was available.\n")
    if args.css:
        print(web_css(chosen, role=args.role, text=text))
    else:
        print(chosen)


if __name__ == "__main__":
    main()
