"""Package a timeline and explicitly selected editable sources, without scanning directories."""
import argparse
import json
from pathlib import Path
import sys
from zipfile import ZipFile, BadZipFile, LargeZipFile

sys.dont_write_bytecode = True
from assemble import IMAGES, VIDEO, AUDIO, entries


def looks_like_cut(data):
    """Identify other rendered cuts among --include files, not shot plans or statistics."""
    shots = data.get('shots')
    return isinstance(shots, list) and any(
        isinstance(s, dict) and (
            ('duration' in s and ('file' in s or 'layers' in s)) or
            (isinstance(s.get('file'), str) and Path(s['file']).suffix.lower() in IMAGES | VIDEO.keys())
        ) for s in shots)


def collect(root, include, *, timelines=(), scene_dir=None):
    files = {}
    if root.is_symlink() or not root.is_dir():
        raise ValueError('请指定实际工程目录')
    root = root.resolve()

    def add(name, suffixes=None):
        if not isinstance(name, str) or not name or any(c in name for c in (':', '\\', '\0')):
            raise ValueError(f'需要用 / 分隔的工程内相对路径 {name!r}')
        rel = Path(name)
        if rel.is_absolute() or any(part.startswith('.') for part in rel.parts):
            raise ValueError(f'不允许绝对路径、隐藏文件或上级目录 {name}')
        path = root
        for part in rel.parts:
            path /= part
            if path.is_symlink() or not path.resolve().is_relative_to(root):
                raise ValueError(f'不允许链接或工程外路径 {name}')
        if not path.is_file():
            raise ValueError(f'文件缺失或不是普通文件 {name}')
        if suffixes and path.suffix.lower() not in suffixes:
            raise ValueError(f'引用的文件类型不匹配 {name}')
        files[rel.as_posix()] = path
        return path

    def layers(scene):
        for layer in entries(scene, 'layers'):
            if layer.get('type') == 'image':
                add(layer.get('file'), IMAGES)

    def font(data):
        if 'fontFile' in data:
            add(data['fontFile'], {'.ttf', '.otf', '.woff', '.woff2'})

    def scene(name, data):
        if not isinstance(data, dict) or ('script' not in data and not entries(data, 'layers')):
            raise ValueError(f'{name} 需要逐帧场景 script 或非空 layers')
        font(data)
        layers(data)
        if 'script' in data:
            add(data['script'], {'.js'})
            images = data.get('images', {})
            if not isinstance(images, dict):
                raise ValueError(f'{name} 的 images 应为对象')
            for image in images.values():
                add(image, IMAGES)

    def cut(data):
        if not isinstance(data, dict) or not entries(data, 'shots'):
            raise ValueError('时间线需要包含镜头')
        font(data)
        for key, formats in [('shots', IMAGES | VIDEO.keys()), ('overlays', {'.png'}),
                             ('audio', AUDIO.keys() | VIDEO.keys())]:
            for i, item in enumerate(entries(data, key), 1):
                if key != 'audio' and ('file' in item) == ('layers' in item):
                    raise ValueError(f'{key} 第 {i} 项必须且只能指定 file 或 layers')
                if key != 'audio' and 'layers' in item:
                    layers(item)
                    continue
                clip = add(item.get('file'), formats)
                if 'sourceScene' in item:
                    source = item['sourceScene']
                elif scene_dir is not None and key == 'shots' and clip.suffix.lower() in VIDEO:
                    source = f'{scene_dir}/{clip.stem}.json'
                else:
                    continue
                path = add(source, {'.json'})
                scene(source, json.loads(path.read_text(encoding='utf-8-sig')))

    timeline = root / 'timeline.json'
    if timeline.exists() or timeline.is_symlink():
        timelines = ['timeline.json', *timelines]
    if not timelines and not include:
        raise ValueError('未找到 timeline.json，请用 --include 列出独立场景与源文件')
    for name in dict.fromkeys([*timelines, *include]):
        path = add(name, {'.json'} if name in timelines else None)
        if path.suffix.lower() != '.json':
            continue
        try:
            data = json.loads(path.read_text(encoding='utf-8-sig'))
            if name in timelines or (isinstance(data, dict) and looks_like_cut(data)):
                cut(data)
            elif isinstance(data, dict) and (
                str(data.get('script', '')).lower().endswith('.js') or
                ('script' in data and 'images' in data) or
                (isinstance(data.get('layers'), list) and
                 any(isinstance(layer, dict) and 'type' in layer for layer in data['layers']))
            ):
                scene(name, data)
        except ValueError as exc:
            raise ValueError(f'{name} — {exc}') from exc
    return files


def package(root, include, out, *, timelines=(), scene_dir=None):
    files = collect(root, include, timelines=timelines, scene_dir=scene_dir)
    for name in sorted(files):
        print(name)
    if out is None:
        return
    if out.suffix.lower() != '.zip':
        raise ValueError('输出须为新 ZIP 文件')
    with out.open('xb') as stream:
        try:
            with ZipFile(stream, 'w') as archive:
                for name, path in sorted(files.items()):
                    archive.write(path, name)
            stream.flush()
            with ZipFile(out) as archive:
                bad = archive.testzip()
                if bad or set(archive.namelist()) != files.keys():
                    raise ValueError(f'ZIP 回读校验失败 {bad or "文件列表不符"}')
        except BaseException:
            stream.close()
            out.unlink(missing_ok=True)
            raise
    print(f'已校验 {len(files)} 个文件，工程包 {out}')


if __name__ == '__main__':
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument('project', type=Path)
    cli.add_argument('--include', nargs='+', default=[], action='extend')
    cli.add_argument('--timeline', nargs='+', default=[], action='extend', help='额外时间线，逐份核对依赖')
    cli.add_argument('--scene-dir', help='为每个视频镜头收集此目录内的同名场景 JSON')
    mode = cli.add_mutually_exclusive_group(required=True)
    mode.add_argument('--out', type=Path)
    mode.add_argument('--list', action='store_true', help='仅列出入包文件')
    args = cli.parse_args()
    try:
        package(args.project, args.include, args.out, timelines=args.timeline, scene_dir=args.scene_dir)
    except (OSError, ValueError, BadZipFile, LargeZipFile) as exc:
        sys.exit(f'打包失败 {exc}')
