"""Plugin usage: motion.py PROJECT --scene FILE --out NEW_FILE
Render local image, text and chart layers to a silent MP4 or a PNG (--frame N).
Scene and output paths are relative to the project. For continuous drawing use draw.py.
"""
import argparse
import base64
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

from PIL import Image
from playwright.sync_api import Error, sync_playwright

from three import open_browser

ENGINE = Path(__file__).resolve().parents[1] / 'assets/motion.js'
HOST = 'https://motion.invalid/'


def local(root, name):
    if (not isinstance(name, str) or not name or ':' in name or '\0' in name
            or Path(name).is_absolute() or '..' in Path(name).parts):
        raise ValueError(f'需要工程内相对路径 {name!r}')
    path = (root / name).resolve()
    if not path.is_relative_to(root):
        raise ValueError(f'路径位于工程外 {name}')
    return path


def scene_files(root, scene, *, cutouts=None):
    assets = {}
    for layer in scene['layers']:
        if not isinstance(layer, dict):
            raise ValueError('layers 中每一项都应是对象')
        if layer.get('type') == 'image':
            path = local(root, layer.get('file'))
            if not path.is_file():
                raise ValueError(f'找不到工程图片 {layer["file"]}')
            with Image.open(path, formats=['JPEG', 'WEBP', 'PNG']) as im:
                if getattr(im, 'is_animated', False):
                    raise ValueError(f'请使用静态图片 {path.name}')
                mime = im.get_format_mimetype()
                if cutouts is not None and ('A' in im.getbands() or 'transparency' in im.info):
                    alpha = im.getchannel('A') if 'A' in im.getbands() else im.convert('RGBA').getchannel('A')
                    if alpha.getextrema()[0] < 255 and (box := alpha.getbbox()):
                        cutouts[layer['file']] = box
            url = HOST + str(len(assets))
            assets[url] = (path, mime)
            layer['url'] = url
    if 'fontFile' in scene:
        font = local(root, scene['fontFile'])
        if not font.is_file() or font.suffix.lower() not in ('.ttf', '.otf', '.woff', '.woff2'):
            raise ValueError('请检查 fontFile 的路径与字体格式')
        assets[HOST + 'font'] = (font, 'font/' + font.suffix[1:].lower())
    return assets


def encode(path, scene, frame):
    ff = os.getenv('HYPERFRAMES_FFMPEG_PATH') or shutil.which('ffmpeg')
    if not ff:
        raise ValueError('当前运行环境缺少 FFmpeg')
    cmd = [ff, '-nostdin', '-v', 'error', '-xerror', '-f', 'image2pipe', '-framerate',
           str(scene['fps']), '-vcodec', 'png', '-i', 'pipe:0', '-an',
           '-vf', 'format=rgb24,scale=out_color_matrix=bt709:out_range=tv,format=yuv420p,setsar=1',
           '-c:v', 'libx264', '-crf', '15', '-preset', 'fast', '-colorspace', 'bt709',
           '-color_primaries', 'bt709', '-color_trc', 'bt709', '-movflags', '+faststart', str(path)]
    with subprocess.Popen(cmd, stdin=subprocess.PIPE) as proc:
        with proc.stdin:
            for i in range(scene['frames']):
                proc.stdin.write(frame(i))
                if i % (scene['fps'] * 5) == 0:
                    print(f"frame {i}/{scene['frames']}", flush=True)
        if proc.wait():
            raise ValueError('FFmpeg 编码失败，未交付视频')


def render(args):
    root = args.project.resolve(strict=True)
    scene = json.loads(local(root, args.scene).read_text(encoding='utf-8-sig'))
    if not isinstance(scene, dict) or not isinstance(scene.get('layers'), list) or not scene['layers']:
        raise ValueError('镜头 JSON 需要非空 layers')
    for key, default in [('width', 1920), ('height', 1080), ('fps', 30), ('duration', 4)]:
        scene.setdefault(key, default)
    w, h, fps, duration = (scene[k] for k in ('width', 'height', 'fps', 'duration'))
    if any(type(v) != int or not 2 <= v <= 8192 or v % 2 for v in (w, h)):
        raise ValueError('宽高须为 2 至 8192 的偶数')
    if type(fps) != int or not 1 <= fps <= 120 or type(duration) not in (int, float) or not math.isfinite(duration):
        raise ValueError('fps 为 1 至 120 的整数，duration 为秒数')
    scene['frames'] = getattr(args, 'frames', None) or round(duration * fps)
    if scene['frames'] < 1:
        raise ValueError('片长不足一帧')
    out = local(root, args.out)
    if out.exists() or (root / args.out).is_symlink():
        raise ValueError('输出已存在，请使用新文件名')
    png = out.suffix.lower() == '.png'
    if not png and (out.suffix.lower() != '.mp4' or args.frame is not None):
        raise ValueError('输出使用 .mp4 或 .png，仅 PNG 可用 --frame')
    if png and not 0 <= (args.frame or 0) < scene['frames']:
        raise ValueError('帧号超出镜头时长')
    assets = scene_files(root, scene)

    def serve(route):
        url = route.request.url
        if url == HOST:
            route.fulfill(content_type='text/html', body='<meta charset="utf-8"><canvas></canvas>')
        elif url in assets:
            path, mime = assets[url]
            route.fulfill(path=str(path), content_type=mime)
        else:
            route.abort()

    out.parent.mkdir(exist_ok=True, parents=True)
    cache = Path.home() / '.box-agent/browsers'
    if Path(sys.executable).is_relative_to(cache.parent) and cache.is_dir():
        os.environ.setdefault('PLAYWRIGHT_BROWSERS_PATH', str(cache))
    with tempfile.TemporaryDirectory(dir=out.parent) as tmp, sync_playwright() as pw:
        browser, _ = open_browser(pw, software=False)
        try:
            page = browser.new_page(service_workers='block', accept_downloads=False)
            page.route('**/*', serve)
            page.goto(HOST)
            page.evaluate(ENGINE.read_text(encoding='utf-8'), [scene, png])

            def frame(i):
                data = page.evaluate('i=>window.take(i)', i)
                if not data:
                    raise ValueError(f'未能获取第 {i} 帧，请检查画幅和浏览器绘制状态')
                return base64.b64decode(data, validate=True)

            stage = Path(tmp) / out.name
            if png:
                stage.write_bytes(frame(args.frame or 0))
            else:
                encode(stage, scene, frame)
            # Link on the same volume, atomically refusing an existing destination.
            os.link(stage, out)
        finally:
            browser.close()
    print(out)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('project', type=Path)
    parser.add_argument('--scene', required=True, help='JSON relative to project')
    parser.add_argument('--out', required=True, help='New .mp4 or .png relative to project')
    parser.add_argument('--frame', type=int, help='Zero-based frame for PNG, default 0')
    try:
        render(parser.parse_args())
    except (ValueError, OSError, Error, RuntimeError) as exc:
        parser.error(str(exc))
