"""Plugin usage: blender_render.py probe
If available, render a trusted local scene as a silent shot:
blender_render.py render PROJECT --blend media/scene.blend --start 1 --end 12 --fps 24 --out shots/take.mp4
Paths are project-relative. Frames are inclusive. No downloads or installation.
"""
import argparse
from collections.abc import Iterator
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile


BACKGROUND = ['--background', '--factory-startup', '--disable-autoexec']
PROBE = """import bpy
if bpy.app.background and bpy.context.scene and bpy.context.scene.render:
    print('BOX_AGENT_BLENDER_READY=' + '.'.join(map(str, bpy.app.version)))
"""


def candidates() -> Iterator[Path]:
    """Search installed applications and absolute PATH entries, never the task directory."""
    paths = []
    if sys.platform == 'darwin':
        for folder in (Path('/Applications'), Path.home() / 'Applications'):
            paths.extend(app / 'Contents/MacOS/Blender' for app in folder.glob('Blender*.app'))
    elif sys.platform == 'win32':
        folder = Path(os.environ.get('ProgramFiles', r'C:\Program Files')) / 'Blender Foundation'
        paths.extend(sorted(folder.glob('Blender */blender.exe'), reverse=True))
    else:
        paths.extend([Path('/usr/bin/blender'), Path('/usr/local/bin/blender')])
    name = 'blender.exe' if sys.platform == 'win32' else 'blender'
    paths.extend(Path(p) / name for p in os.get_exec_path() if Path(p).is_absolute())
    cwd = Path.cwd().resolve()
    for path in dict.fromkeys(paths):
        if not path.is_absolute() or not os.access(path, os.X_OK) or not path.is_file():
            continue
        # Some desktop hosts launch in the filesystem root, which contains every installation.
        if path.parent == cwd or (cwd.parent != cwd and path.resolve().is_relative_to(cwd)):
            continue
        yield path


def probe(project: Path | None = None) -> dict:
    reason = 'not_found'
    for binary in candidates():
        if project and binary.resolve().is_relative_to(project):
            continue
        reason = 'unusable'
        try:
            result = subprocess.run([str(binary), *BACKGROUND, '--python-exit-code', '1', '--python-expr', PROBE],
                                    cwd=binary.parent, timeout=15,
                                    stdin=subprocess.DEVNULL, capture_output=True,
                                    encoding='utf-8', errors='replace')
        except (OSError, subprocess.TimeoutExpired):
            continue
        version = re.search(r'^BOX_AGENT_BLENDER_READY=(\d+\.\d+\.\d+)$', result.stdout, re.MULTILINE)
        if not result.returncode and version:
            return {'available': True, 'binary': str(binary), 'version': version[1]}
    return {'available': False, 'reason': reason}


def project_file(root: Path, name: str, suffix: str) -> Path:
    path = (root / name).resolve()
    if (Path(name).is_absolute() or ':' in name or '..' in Path(name).parts
            or not path.is_relative_to(root) or path.suffix.lower() != suffix):
        raise ValueError(f'请使用工程内的相对路径 {suffix}')
    return path


def render(args: argparse.Namespace, binary: str) -> Path:
    from assemble import tool

    source = project_file(args.project, args.blend, '.blend')
    target = project_file(args.project, args.out, '.mp4')
    if not source.is_file():
        raise ValueError(f'找不到场景 {source}')
    if target.exists() or (args.project / args.out).is_symlink():
        raise ValueError('输出已存在，请换一个文件名')
    if not 0 <= args.start <= args.end or not 1 <= args.fps <= 120:
        raise ValueError('帧号须非负且首帧不晚于末帧，fps 须为 1 到 120 的整数')
    ffmpeg = tool('ffmpeg')
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent) as temp:
        stage = Path(temp)
        frames = str(args.start) if args.start == args.end else f'{args.start}..{args.end}'
        # Blender applies arguments in order. Override scene defaults after loading the file.
        subprocess.run([binary, *BACKGROUND, str(source),
                        '-o', str(stage / 'frame-######'), '-F', 'PNG', '-x', '1', '-j', '1', '-f', frames],
                       cwd=stage, stdin=subprocess.DEVNULL, stdout=sys.stderr, check=True)
        for i in range(args.start, args.end + 1):
            frame = stage / f'frame-{i:06d}.png'
            if not frame.is_file() or frame.is_symlink() or not frame.stat().st_size:
                raise ValueError(f'Blender 未生成第 {i} 帧，未导出片段')
        movie = stage / 'shot.mp4'
        subprocess.run([ffmpeg, '-nostdin', '-v', 'error', '-xerror', '-n',
                        '-framerate', str(args.fps), '-start_number', str(args.start), '-i', 'frame-%06d.png',
                        '-frames:v', str(args.end - args.start + 1), '-an', '-c:v', 'libx264',
                        '-crf', '15', '-preset', 'fast', '-pix_fmt', 'yuv420p', '-movflags', '+faststart',
                        str(movie)], cwd=stage, check=True)
        os.link(movie, target)
    return target


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest='mode', required=True)
    modes.add_parser('probe')
    shot = modes.add_parser('render')
    shot.add_argument('project', type=Path)
    for flag in ('blend', 'out', 'start', 'end', 'fps'):
        shot.add_argument('--' + flag, type=str if flag in ('blend', 'out') else int, required=True)
    args = parser.parse_args(argv)
    try:
        if args.mode == 'probe':
            print(json.dumps(probe(), ensure_ascii=False))
            return 0
        args.project = args.project.resolve(strict=True)
        status = probe(args.project)
        if not status['available']:
            print(json.dumps(status))
            print('本机 Blender 不可用，跳过渲染，改用现有制作方式。', file=sys.stderr)
            return 2
        print(render(args, status['binary']))
        return 0
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        print(str(exc), file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.dont_write_bytecode = True
    sys.exit(main())
