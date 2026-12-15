"""Use the host's offline font library and authorized project fonts in Standard PPT."""

from textwrap import indent


def _replace_once(text: str, old: str, new: str) -> str:
    if text.count(old) != 1:
        raise ValueError(f"Standard PPT font overlay needs review: {old[:90]!r}")
    return text.replace(old, new, 1)


def apply(relative: str, data: bytes) -> bytes:
    if relative == "skills/sn-ppt-standard/scripts/install.sh":
        text = data.decode("utf-8")
        return _replace_once(text, 'PPT_FONT_DOWNLOADS="${PPT_FONT_DOWNLOADS:-1}"',
                             'PPT_FONT_DOWNLOADS="${PPT_FONT_DOWNLOADS:-0}"').encode()
    if relative == "skills/sn-ppt-dazzle/SKILL.md":
        text = data.decode("utf-8")
        if "Google Fonts" not in text:
            return data
        text = _replace_once(text, "ECharts、D3、Google Fonts。", "ECharts、D3。")
        text = _replace_once(text, "head（Google Fonts / CDN）", "head（项目字体 CSS / JS CDN）")
        text = _replace_once(text, "中文必须 Google Fonts 引入并放进所有显示中文的 font-family 链",
                             "检查项目字体 CSS 和所有显示中文的 font-family 链")
        text = _replace_once(
            text,
            "含中文必须 Google Fonts 引入中文字体（Noto Sans SC / Noto Serif SC / ZCOOL XiaoWei / Smiley Sans / LXGW WenKai 等按风格选）并放进所有显示中文的元素的 font-family 链",
            "先用 BOX_AGENT_PROJECT_FONTS 和托管 Python 生成 --css --text-file <当前演示文字清单>，"
            "在 HTML 中内联获准分发的本地字体并把 var(--font-sans) 设为 --font-body，图表也使用同一字体。"
            "标题需要衬线时可用 --role serif 生成 --font-serif，字体加载后再渲染",
        )
        return text.encode()
    if relative != "skills/sn-ppt-standard/scripts/font_bundle.py":
        return data
    text = data.decode("utf-8")
    text = _replace_once(
        text, 'def _font_source_dirs() -> list[Path]:',
        '''def _host_fonts() -> dict:
    from runpy import run_path

    helper = os.environ.get("BOX_AGENT_PROJECT_FONTS")
    return run_path(helper) if helper and Path(helper).is_file() else {}


def _font_source_dirs() -> list[Path]:''')
    text = _replace_once(
        text, '    values.extend(\n        (\n            Path.home() / ".fonts",',
        '''    host_fonts = _host_fonts()
    if host_fonts:
        values.append(host_fonts["bundled_font_dir"]())
    values.extend(
        (
            Path.home() / ".fonts",''')
    text = _replace_once(
        text, 'def _stage_family_faces(tool, family, custom, source_dirs, temporary_dir, characters_file, delivery):',
        '''def _stage_family_faces(tool, family, custom, source_dirs, temporary_dir, characters_file, delivery,
                        project_fonts=()):''')
    text = _replace_once(
        text, '        source = Path(face.source_names[0]) if custom else _find_source(face, source_dirs)',
        '''        supplied = custom or next((
            font for font in project_fonts
            if font["source_family"].casefold() == family.casefold() and font["style"] == face.style
            and (_declared_weight_range(face.weight) is not None or font["weight"] == face.weight)
            and _font_supports_face(font["source"], face)
        ), None)
        source = supplied["source"] if supplied else _find_source(face, source_dirs)''')
    text = _replace_once(
        text, '        outputs.append((face, source, metadata, provisional.read_bytes()))',
        '        outputs.append((face, source, metadata, provisional.read_bytes(), supplied))')
    text = _replace_once(text, '    source_dirs = _font_source_dirs()\n    if scan_named_families:',
        '''    host_fonts = _host_fonts()
    source_dirs = _font_source_dirs()
    directory = host_fonts["project_font_dir"](root) if host_fonts else root / "fonts"
    project_fonts = [font for font in custom_fonts.values() if font["source"].is_relative_to(directory)]
    if scan_named_families:''')
    text = _replace_once(
        text, '                    tool, family, custom, source_dirs, temporary_dir, characters_file, delivery,\n',
        '                    tool, family, custom, source_dirs, temporary_dir, characters_file, delivery, project_fonts,\n')
    text = _replace_once(
        text,
        '''            license_metadata = (
                {"license": "user-provided", "source": "user upload"}
                if custom else FONT_LICENSES[family]
            )
            for face, source, source_metadata, data in outputs:''',
        '''            for face, source, source_metadata, data, supplied in outputs:
                license_metadata = (
                    {"license": "user-provided", "source": "user upload"}
                    if supplied else FONT_LICENSES[family]
                )''')
    first = text.index('            for face, source, source_metadata, data, supplied in outputs:')
    end = text.index('    _atomic_write(fonts_dir / "OFL-1.1.txt"', first)
    records = text[first:end].replace('custom["source_family"] if custom', 'supplied["source_family"] if supplied')
    records = records.replace('if custom', 'if supplied').replace('bool(custom)', 'bool(supplied)')
    records = records.replace('str(custom.get(', 'str(supplied.get(')
    records = records.replace('                    family,\n', '                    f"{family} (user-provided)" if supplied else family,\n')
    return (text[:first] + records + text[end:]).encode()


def use_runtime_fonts(relative: str, data: bytes) -> bytes:
    """Keep shared offline faces in the runtime, including on the next upstream sync."""
    if relative == "skills/sn-ppt-standard/references/box-agent-tool-contract.md":
        return _replace_once(data.decode(),
            "字体 manifest 的源字体映射用于 PPTX 文本；接收机器仍需安装源字体，浏览器 WOFF2 并未嵌入 PPTX。",
            "标准 PPTX 保留源字体名，自动嵌入实际使用且允许嵌入的 TrueType 字体子集。"
            "首次使用按需字体时需联网，下载失败时用随包中文字体。"
            "未嵌入的字体和编辑新增的字符仍可能依赖接收端字体。").encode()
    if relative == "THIRD_PARTY_NOTICES.md":
        return _replace_once(data.decode(),
            "45 allow-listed OFL/open-source presentation fonts for offline installation,\n"
            "  stored in `fonts/`. The bundled license text is retained at both\n"
            "  `fonts/OFL-1.1.txt` and",
            "The runtime supplies 36 offline presentation fonts and 9 on-demand OFL fonts.\n"
            "  The license text for exported subsets is retained in").encode()
    if relative == "skills/sn-ppt-standard/scripts/font_bundle.py":
        text = data.decode()
        start = text.index("    for parent in Path(__file__).resolve().parents:\n        candidate = parent / \"fonts\"")
        legacy = text.index("    values.extend(", start)
        end = text.index("    result: list[Path] = []", legacy)
        text = text[:start] + '''    host_fonts = _host_fonts()
    if host_fonts:
        values.append(host_fonts["bundled_font_dir"]())
    else:
''' + indent(text[legacy:end], "    ") + text[end:]
        text = _replace_once(text, '    helper = os.environ.get("BOX_AGENT_PROJECT_FONTS")', '''
    helper = os.environ.get("BOX_AGENT_PROJECT_FONTS")
    parents = Path(__file__).resolve().parents
    if not helper and len(parents) > 5 and parents[4].name == "skills":
        helper = parents[5] / "assets/project_fonts.py"'''.lstrip("\n"))
        text = _replace_once(text, 'Face(("SmileySans-Oblique.ttf",), "100 900", "oblique")',
                             'Face(("SmileySans-Oblique.ttf",), "400", "oblique")')
        text = _replace_once(text, "def _font_source_dirs() -> list[Path]:", '''def _builtin_family(name: str) -> str:
    if name in FAMILY_FACES:
        return name
    lookup = _host_fonts().get("catalog_family")
    return (lookup(name) if lookup else None) or name


def _font_source_dirs() -> list[Path]:''')
        text = _replace_once(text, 'family = str(selection.get("family") or "")',
                             'family = _builtin_family(str(selection.get("family") or ""))')
        text = _replace_once(text, "    for family in _family_candidates(value):",
                             "    for candidate in _family_candidates(value):\n        family = _builtin_family(candidate)")
        text = _replace_once(text, "if _family_available(family, source_dirs) and re.search(", "if re.search(")
        text = _replace_once(text,
            '        source = supplied["source"] if supplied else _find_source(face, source_dirs)',
            '''        try:
            source = supplied["source"] if supplied else _find_source(face, source_dirs)
        except FileNotFoundError:
            resolve = _host_fonts().get("catalog_font_path")
            source = resolve(family, int(face.weight.split()[0]), face.style, portable=True) if resolve else None
            if not source or not _font_supports_face(source, face):
                raise''')
        text = _replace_once(text, "                records.append(",
            '''                source_name = source.name if supplied or source.name in face.source_names else face.source_names[0]
                records.append(''')
        text = _replace_once(text, '"source": source.name,', '"source": source_name,')
        text = _replace_once(text, 'notice["files"].append(source.name)', 'notice["files"].append(source_name)')
        return text.encode()
    if relative == "skills/sn-ppt-standard/scripts/export_pptx/lib/pptx_builder.mjs":
        text = data.decode()
        text = _replace_once(text, "  return mapping;\n}", '''  const hasSubsets = manifest.faces.some(face =>
    face?.path && mapping.has(face.delivery_family) && (face.license === 'OFL-1.1' || face.user_authorized));
  return { mapping, hasSubsets };
}''')
        text = _replace_once(text, "if (!existsSync(path)) return mapping;",
                             "if (!existsSync(path)) return { mapping };")
        text = text.replace("    return mapping;", "    return { mapping };")
        text = _replace_once(text, "const sourceFontFamilies = readSourceFontFamilies(deckDir);",
                             "const { mapping: sourceFontFamilies, hasSubsets } = readSourceFontFamilies(deckDir);")
        return _replace_once(text, "  _currentGradientHandler = null;\n\n  return { successCount",
            '''  _currentGradientHandler = null;
  if (hasSubsets) {
    const { execFileSync } = await import('node:child_process');
    const python = process.env.BOX_AGENT_PYTHON || (process.platform === 'win32' ? 'python' : 'python3');
    const script = fileURLToPath(new URL('./embed_fonts.py', import.meta.url));
    execFileSync(python, [script, deckDir, outputPath], {
      windowsHide: true, timeout: 60000, stdio: ['ignore', 'inherit', 'inherit'],
    });
  }

  return { successCount''').encode()
    if relative == "skills/sn-ppt-standard/scripts/install.sh":
        text = data.decode()
        start = text.index("SUITE_FONTS_DIR=")
        end = text.index("NORMALIZE_VENV=", start)
        text = text[:start] + text[end:]
        start = text.index("  log \"3) OFL 字体包")
        end = text.index("  # 优先复用宿主", start)
        return (text[:start] + '''  local helper="${BOX_AGENT_PROJECT_FONTS:-$HERE/../../../../../assets/project_fonts.py}"
  if [ -f "$helper" ] && [ -d "$(dirname "$helper")/fonts" ]; then
    log "3) 直接使用 Runtime 字体，无需安装到用户目录"
    return 0
  fi
  mkdir -p "$FONTS_DIR"
''' + text[end:]).encode()
    return data
