"""Use the host's offline font library and authorized project fonts in Standard PPT."""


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
