"""Embed Standard PPT's existing, licensed web subsets in a PowerPoint file."""

import hashlib
import io
import json
from pathlib import Path
import re
import struct
import sys
from tempfile import TemporaryDirectory
from xml.etree import ElementTree as ET
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile

try:
    from fontTools.ttLib import TTFont, TTLibError
    from fontTools.ttLib.woff2 import haveBrotli
    from fontTools.varLib.instancer import instantiateVariableFont
except ImportError:
    haveBrotli = False


P = "http://schemas.openxmlformats.org/presentationml/2006/main"
R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
RELS = "http://schemas.openxmlformats.org/package/2006/relationships"
TYPES = "http://schemas.openxmlformats.org/package/2006/content-types"
PRESENTATION = "ppt/presentation.xml"
RELATIONSHIPS = "ppt/_rels/presentation.xml.rels"
CONTENT_TYPES = "[Content_Types].xml"
STYLES = ("regular", "bold", "italic", "boldItalic")


def _used_faces(deck: ZipFile) -> dict[str, set[int]]:
    """Inspect final slide and chart runs, after the exporter restored source names."""
    used = {}
    for name in deck.namelist():
        if not re.fullmatch(r"ppt/(slides/slide|charts/chart)\d+\.xml", name):
            continue
        for run in ET.fromstring(deck.read(name)).iter():
            bold = run.get("b") in ("true", "1")
            italic = run.get("i") in ("true", "1")
            for font in run:
                family = font.get("typeface")
                if family:
                    used.setdefault(family, set()).add(int(bold) + 2 * int(italic))
    return used


def _eot(ttf: bytes) -> bytes:
    """PowerPoint .fntdata uses an uncompressed EOT 2.0 header around TrueType."""
    with TTFont(io.BytesIO(ttf)) as font:
        os2 = font["OS/2"]
        names = bytearray()
        for name_id in (1, 2, 5, 4):
            value = (font["name"].getDebugName(name_id) or "").encode("utf-16-le")
            names.extend(struct.pack("<H", len(value)) + value + b"\0\0")
        names.extend(b"\0\0")  # Empty root string.
        header = struct.Struct("<IIII10sBBIHH7I16xH")
        return header.pack(
            header.size + len(names) + len(ttf), len(ttf), 0x20001, 0,
            font.getTableData("OS/2")[32:42], 1, os2.fsSelection & 1,
            os2.usWeightClass, os2.fsType, 0x504C,
            os2.ulUnicodeRange1, os2.ulUnicodeRange2, os2.ulUnicodeRange3, os2.ulUnicodeRange4,
            getattr(os2, "ulCodePageRange1", 0), getattr(os2, "ulCodePageRange2", 0),
            font["head"].checkSumAdjustment, 0,
        ) + names + ttf


def _powerpoint_face(data: bytes, face: dict, style: int) -> tuple[int, bytes] | None:
    with TTFont(io.BytesIO(data), recalcTimestamp=False) as font:
        if (font.flavor != "woff2" or "glyf" not in font or font["OS/2"].fsType & 0x306
                or font["name"].getBestFamilyName() != face.get("delivery_family")):
            return None
        # PowerPoint has four static slots. Pin every variable axis before saving.
        if "fvar" in font:
            axes = {axis.axisTag: axis.defaultValue for axis in font["fvar"].axes}
            if "wght" in axes:
                axes["wght"] = 700 if style & 1 else 400
            instantiateVariableFont(font, axes, inplace=True)
        os2 = font["OS/2"]
        bold = os2.usWeightClass >= 600
        italic = face.get("style") in ("italic", "oblique") and bool(style & 2)
        slot = int(bold) + 2 * int(italic)
        os2.fsSelection = (os2.fsSelection & ~0x61) | (0x20 if bold else 0) | int(italic)
        if not slot:
            os2.fsSelection |= 0x40
        font["head"].macStyle = (font["head"].macStyle & ~3) | slot
        family = face["source_family"]
        subfamily = ("Regular", "Bold", "Italic", "Bold Italic")[slot]
        full_name = f"{family} {subfamily}"
        base = re.sub("[^A-Za-z0-9-]", "", family)[:48] or "Font" + face["sha256"][:12]
        postscript = base + "-" + subfamily.replace(" ", "")
        values = {1: family, 2: subfamily, 3: postscript, 4: full_name,
                  6: postscript, 16: family, 17: subfamily}
        names = font["name"]
        names.names = [record for record in names.names if record.nameID not in values]
        for key, value in values.items():
            names.setName(value, key, 3, 1, 0x409)
        font.flavor = None
        output = io.BytesIO()
        font.save(output)
        return slot, _eot(output.getvalue())


def _authorized_uploads(root: Path) -> dict[str, str]:
    """Honor changes to the project authorization since the preview was generated."""
    try:
        config = json.loads((root / "materials/font-config.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(config, dict) or not config.get("license_acknowledged"):
        return {}
    return {item["source_path"]: item["sha256"] for item in config.get("fonts") or []
            if isinstance(item, dict) and isinstance(item.get("source_path"), str) and item.get("sha256")}


def _subsets(root: Path, used: dict[str, set[int]]) -> dict[str, dict[int, bytes]]:
    directory = (root / "assets/fonts").resolve()
    if not directory.is_relative_to(root):
        return {}
    manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
    uploads = _authorized_uploads(root)
    candidates = {}
    for face in manifest["faces"]:
        if not isinstance(face, dict):
            continue
        if face.get("user_authorized"):
            if (face.get("license") != "user-provided" or not face.get("original_sha256")
                    or uploads.get(str(face.get("source_path"))) != face["original_sha256"]):
                continue
        elif face.get("license") != "OFL-1.1":
            continue
        family = face.get("source_family")
        path = face.get("path")
        if (not isinstance(family, str) or family not in used or not isinstance(path, str)
                or not re.fullmatch(r"assets/fonts/[^/\\]+\.woff2", path)):
            continue
        source = (root / path).resolve()
        if source.parent != directory:
            continue
        try:
            low, *high = map(int, str(face.get("weight", "")).split())
        except ValueError:
            continue
        slanted = face.get("style") in ("italic", "oblique")
        for style in sorted(used[family]):
            # Some display families are oblique by design. Never pass off a
            # dedicated italic face as upright when selecting the regular slot.
            if not style & 2 and face.get("style") == "italic":
                continue
            if not style & 1 and low >= 600:
                continue
            weight = 700 if style & 1 else 400
            distance = max(low - weight, weight - (high[0] if high else low), 0)
            rank = (slanted != bool(style & 2), distance)
            candidates.setdefault((family, style), []).append((rank, source, face))

    result = {}
    for (family, style), choices in candidates.items():
        for _, source, face in sorted(choices, key=lambda item: item[0]):
            try:
                data = source.read_bytes()
                if hashlib.sha256(data).hexdigest() != face.get("sha256"):
                    raise ValueError("subset differs from manifest")
                embedded = _powerpoint_face(data, face, style)
                if embedded:
                    slot, payload = embedded
                    result.setdefault(family, {}).setdefault(slot, payload)
                    break
            except (OSError, TTLibError, KeyError, ValueError, struct.error) as exc:
                print(f"[WARN] Cannot embed {family}: {exc}", file=sys.stderr)
    return result


def embed_fonts(root: Path, output: Path) -> None:
    if not haveBrotli:
        print("[WARN] WOFF2 support unavailable (fonttools[woff]). Keeping PPTX without embedded fonts.",
              file=sys.stderr)
        return
    _write_fonts(output, output, lambda deck: _subsets(root.resolve(), _used_faces(deck)), subset=True)


def write_preview_copy(source: Path, output: Path, paths: set[Path]) -> bool:
    """Use resolved static faces in a disposable renderer input only. Never alter the delivery."""
    if source.resolve() == output.resolve() or output.exists():
        return False
    try:
        from fontTools.ttLib import TTFont, TTLibError
    except ImportError:
        return False
    fonts = {}
    for path in sorted(paths):
        try:
            with TTFont(path, lazy=True) as font:
                if font.flavor is not None or "fvar" in font or font["OS/2"].fsType & 0x306:
                    continue
                family = font["name"].getBestFamilyName()
                os2 = font["OS/2"]
                slot = int(os2.usWeightClass >= 600) + 2 * int(bool(os2.fsSelection & 1))
                if family and slot not in fonts.get(family, {}):
                    payload = _eot(path.read_bytes())
                    fonts.setdefault(family, {})[slot] = payload
        except (OSError, KeyError, ValueError, TTLibError, struct.error, AssertionError):
            continue
    return bool(fonts) and _write_fonts(source, output, lambda deck: fonts, subset=False)


def _write_fonts(source: Path, output: Path, resolve, *, subset: bool) -> bool:
    # Only the standalone exporter owns the process-wide namespace registry.
    # The preview caller may still need its default namespace for the next page.
    if subset:
        xml = ET
        ET.register_namespace("p", P)
        ET.register_namespace("r", R)
        ET.register_namespace("a", "http://schemas.openxmlformats.org/drawingml/2006/main")
    else:
        # Preserve the original namespace declarations in the runtime's preview.
        from lxml import etree as xml

    def serialize(root, default=""):
        if subset and default:
            ET.register_namespace("", default)
        return xml.tostring(root, encoding="utf-8", xml_declaration=True)

    with TemporaryDirectory(dir=output.parent) as temp:
        target = Path(temp) / output.name
        with ZipFile(source) as deck:
            fonts = resolve(deck)
            if not fonts:
                return False
            presentation = xml.fromstring(deck.read(PRESENTATION))
            if presentation.find(f"{{{P}}}embeddedFontLst") is not None:
                return False
            rels = xml.fromstring(deck.read(RELATIONSHIPS))
            types = xml.fromstring(deck.read(CONTENT_TYPES))
            presentation.set("embedTrueTypeFonts", "1")
            if subset:
                presentation.set("saveSubsetFonts", "1")
            listing = xml.Element(f"{{{P}}}embeddedFontLst")
            # CT_Presentation places embedded fonts after notesSz and optional smartTags.
            position = max(i for i, el in enumerate(presentation)
                           if el.tag in (f"{{{P}}}notesSz", f"{{{P}}}smartTags"))
            presentation.insert(position + 1, listing)
            xml.SubElement(types, f"{{{TYPES}}}Default", Extension="fntdata", ContentType="application/x-fontdata")
            updates = {}
            for family, slots in fonts.items():
                entry = xml.SubElement(listing, f"{{{P}}}embeddedFont")
                xml.SubElement(entry, f"{{{P}}}font", typeface=family)
                for slot, payload in sorted(slots.items()):
                    number = len(updates) + 1
                    rid = f"rIdFont{number}"
                    path = f"fonts/font{number}.fntdata"
                    xml.SubElement(entry, f"{{{P}}}{STYLES[slot]}", {f"{{{R}}}id": rid})
                    xml.SubElement(rels, f"{{{RELS}}}Relationship", Id=rid, Type=f"{R}/font", Target=path)
                    updates[f"ppt/{path}"] = payload
            updates[PRESENTATION] = serialize(presentation)
            updates[RELATIONSHIPS] = serialize(rels, RELS)
            updates[CONTENT_TYPES] = serialize(types, TYPES)
            with ZipFile(target, "w", compression=ZIP_DEFLATED) as result:
                for item in deck.infolist():
                    if item.filename not in updates:
                        result.writestr(item, deck.read(item))
                for name, payload in updates.items():
                    result.writestr(name, payload, compress_type=ZIP_DEFLATED if subset else ZIP_STORED)
        target.replace(output)
        return True


if __name__ == "__main__":
    embed_fonts(Path(sys.argv[1]), Path(sys.argv[2]))
