"""Plugin usage: draw.py PROJECT --scene scene.json --frames 0 30 60 --out checks/preview
Render a trusted Canvas or WebGL2 shot offline. Paths are project-relative.
Use a new directory for 1-12 preview frames. For one PNG use --frame N.
The scene script returns a draw(t, frame) function. For final export use render.py.
"""
import argparse
import base64
from concurrent.futures import ThreadPoolExecutor
import errno
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unicodedata

sys.dont_write_bytecode = True
from playwright.sync_api import Error, sync_playwright
from motion import HOST, encode, local, scene_files
from scene_spec import scene_settings
from three import open_browser


HTML = '<meta charset="utf-8"><link rel="icon" href="data:,"><canvas></canvas>'
POLICY = "default-src 'none'; script-src 'self'; img-src 'self' data:; base-uri 'none'; form-action 'none'"
BOOT = """async ({width, height, fps, duration, options, events, urls, script}) => {
  const canvas = document.querySelector('canvas');
  canvas.width = width;
  canvas.height = height;
  let lost = false;
  for (const event of ['webglcontextlost','contextlost'])
    canvas.addEventListener(event, () => { lost = true; });
  const images = Object.create(null);
  await Promise.all(Object.entries(urls).map(async ([key, src]) => {
    const image = new Image();
    image.src = src;
    try { await image.decode(); }
    catch { throw Error('图片解码失败 ' + key); }
    images[key] = image;
  }));
  const event = id => {
    const found = events.find(e => e.id === id);
    if (!found) throw Error('events 中没有 ' + id);
    return found.time;
  };
  let init;
  try { init = (await import('/scene.js')).default; }
  catch (err) {
    if (!(err instanceof SyntaxError)) throw err;
    // A dynamic import hides the position. Parse once more as a script tag to find it.
    const line = await new Promise(done => {
      addEventListener('error', e => done(e.lineno), {once: true});
      const tag = document.createElement('script');
      tag.type = 'module';
      tag.src = '/scene.js?syntax';
      tag.onload = tag.onerror = () => done(0);
      document.head.append(tag);
    });
    throw SyntaxError(err.message + (line ? `，位于 ${script} 第 ${line} 行` : ''));
  }
  if (typeof init !== 'function') throw Error('脚本应为单个初始化函数表达式');
  const draw = await init({canvas,images,width,height,fps,duration,options,event});
  if (typeof draw !== 'function') throw Error('初始化函数应返回逐帧绘图函数');
  await document.fonts.ready;
  let ctx;
  window.take = async i => {
    await draw(i / fps, i);
    ctx ||= canvas.getContext('2d') || canvas.getContext('webgl2') || canvas.getContext('webgl');
    if (!ctx || lost || ctx.isContextLost?.()) throw Error('无法使用画布或绘制上下文已丢失');
    if (canvas.width !== width || canvas.height !== height) throw Error('请勿改变主画布尺寸');
    const result = canvas.toDataURL('image/png').split(',')[1];
    if (!result || lost || ctx.isContextLost?.()) throw Error('读取画布失败');
    return result;
  };
}"""


def read_scene(root, name):
    config, settings = scene_settings(local(root, name))
    script = local(root, config.get('script'))
    if not script.is_file() or script.suffix.lower() != '.js':
        raise ValueError('script 必须指向工程内独立的 .js 脚本')
    images = config.get('images', {})
    if not isinstance(images, dict) or not isinstance(settings['options'], dict):
        raise ValueError('images 与 options 都应为对象')
    layers = [dict(type='image', file=f) for f in images.values()]
    assets = scene_files(root, {'layers': layers})
    settings['urls'] = {k: layer['url'] for k, layer in zip(images, layers)}
    settings['script'] = config['script']
    return settings, 'export default ' + script.read_text(encoding='utf-8-sig'), assets


def check_space(directory):
    # Encoded frames stream to disk. Only stop for critically low space.
    if shutil.disk_usage(directory).free < 32 * 1024 * 1024:
        raise ValueError('可用空间不足 32 MiB。请腾出空间或将工程移到有余量的磁盘，再串行续做')


def preview_frames(stage, scene, indices, frame):
    from PIL import Image
    from review import sheet

    images = []
    bounds = (410, 230) if scene['width'] >= scene['height'] else (244, 380)
    for i in indices:
        path = stage / f'frame-{i:05}.png'
        path.write_bytes(frame(i))
        with Image.open(path) as image:
            image.thumbnail(bounds, Image.Resampling.LANCZOS)
            images.append((i, image.convert('RGB')))
    sheet(stage, images, scene)


def render(args):
    root = args.project.resolve(strict=True)
    scene, module, assets = read_scene(root, args.scene)
    out = local(root, args.out)
    if out.exists() or (root / args.out).is_symlink():
        raise ValueError('输出已存在，请使用新路径')
    png = out.suffix.lower() == '.png'
    indices = getattr(args, 'frames', None)
    if indices:
        if out.suffix.lower() in ('.png', '.mp4'):
            raise ValueError('--frames 的 --out 需要工程内的新目录')
        if len(indices) > 12 or len(set(indices)) != len(indices):
            raise ValueError('--frames 每次可预览 1 至 12 个不重复的帧号')
        if not all(0 <= i < scene['frames'] for i in indices):
            raise ValueError('帧号超出镜头时长')
    elif not png and (out.suffix.lower() != '.mp4' or args.frame is not None):
        raise ValueError('输出使用 .mp4 或 .png，仅 PNG 可用 --frame')
    if png and not 0 <= (args.frame or 0) < scene['frames']:
        raise ValueError('帧号超出镜头时长')
    errors = []

    def serve(route):
        url = route.request.url
        if url == HOST:
            route.fulfill(content_type='text/html', body=HTML, headers={'Content-Security-Policy': POLICY})
        elif url in (HOST + 'scene.js', HOST + 'scene.js?syntax'):
            route.fulfill(content_type='text/javascript', body=module)
        elif url in assets:
            path, mime = assets[url]
            route.fulfill(path=str(path), content_type=mime)
        else:
            errors.append('镜头只能读取声明的项目资源')
            route.abort()

    out.parent.mkdir(exist_ok=True, parents=True)
    if not png:
        check_space(out.parent)
    with tempfile.TemporaryDirectory(dir=out.parent) as tmp, sync_playwright() as pw:
        browser, _ = open_browser(pw, args.software)
        try:
            context = browser.new_context(service_workers='block', accept_downloads=False, offline=True)
            context.route('**/*', serve)
            page = context.new_page()
            page.on('pageerror', lambda err: errors.append(str(err)))
            page.on('console', lambda msg: errors.append(msg.text[:500]) if msg.type == 'error' else None)
            page.goto(HOST)
            page.evaluate(BOOT, scene)

            def frame(i):
                if indices or (not png and i % scene['fps'] == 0):
                    check_space(out.parent)
                try:
                    raw = page.evaluate('i => window.take(i)', i)
                except Error as exc:
                    raise ValueError(f'第 {i} 帧绘制失败 {exc}') from exc
                if errors:
                    raise ValueError(f'第 {i} 帧绘制失败 {errors[0]}')
                return base64.b64decode(raw, validate=True)

            if indices:
                preview_frames(Path(tmp), scene, indices, frame)
                out.mkdir()
                for path in Path(tmp).iterdir():
                    os.link(path, out / path.name)
            else:
                stage = Path(tmp) / out.name
                if png:
                    stage.write_bytes(frame(args.frame or 0))
                else:
                    encode(stage, scene, frame)
                os.link(stage, out)
        finally:
            browser.close()
    print(out / 'review-01.jpg' if indices else out, flush=True)


def render_batch(args):
    if args.frame is not None or getattr(args, 'frames', None):
        raise ValueError('--batch 输出 MP4，预览指定帧请用 --scene')
    root = args.project.resolve(strict=True)
    folder = local(root, args.out)
    if ((root / args.out).is_symlink() or (folder.exists() and not folder.is_dir())
            or folder.suffix.lower() in ('.png', '.mp4')):
        raise ValueError('--batch 的 --out 需要工程内的输出目录')
    names = set()
    shots = []
    for name in args.batch:
        source = local(root, name)
        if source.suffix.lower() != '.json' or not source.is_file():
            raise ValueError(f'请检查镜头 JSON 文件 {name}')
        target = folder / (Path(name).stem + '.mp4')
        key = unicodedata.normalize('NFC', target.name).casefold()
        if key in names:
            raise ValueError(f'镜头文件名重复 {target.name}，请区分文件名')
        names.add(key)
        if target.exists() or target.is_symlink():
            raise ValueError(f'输出已存在 {target}，仅列出未完成的镜头或换新输出目录')
        shots.append(argparse.Namespace(project=root, scene=name, frame=None,
                                        software=args.software, out=str(target.relative_to(root))))

    def run(shot):
        print(f'开始 {shot.scene}', flush=True)
        try:
            render(shot)
        except (ValueError, OSError, RuntimeError, Error) as exc:
            raise ValueError(f'{shot.scene} 失败，已完成片段保留。{exc}') from exc

    if args.jobs == 1:
        for shot in shots:
            run(shot)
    else:
        # Wait for this pair before scheduling any more work, including on errors.
        with ThreadPoolExecutor(max_workers=2) as pool:
            for i in range(0, len(shots), 2):
                list(pool.map(run, shots[i:i + 2]))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('project', type=Path)
    src = parser.add_mutually_exclusive_group(required=True)
    src.add_argument('--scene', help='工程内的单个镜头 JSON')
    src.add_argument('--batch', nargs='+', metavar='JSON', help='依次渲染多个镜头 JSON，保留已完成的片段')
    parser.add_argument('--jobs', type=int, choices=(1, 2), default=1, help='批量并发数，默认 1')
    parser.add_argument('--out', required=True, help='工程内的新 .png 或 .mp4 文件，--frames 或 --batch 时指定目录')
    preview = parser.add_mutually_exclusive_group()
    preview.add_argument('--frame', type=int)
    preview.add_argument('--frames', type=int, nargs='+', action='extend', metavar='N',
                         help='一次预览 1 至 12 个不同帧，--out 为工程内新目录，含原尺寸 PNG 和带帧号的拼图')
    parser.add_argument('--software', action='store_true', help='Use software rendering if GPU is unavailable')
    try:
        args = parser.parse_args()
        if args.batch:
            render_batch(args)
        elif args.jobs != 1:
            parser.error('--jobs 2 仅用于 --batch')
        else:
            render(args)
    except (ValueError, OSError, RuntimeError, Error) as exc:
        if getattr(exc.__cause__ or exc, 'errno', None) == errno.ENOSPC:
            parser.error(f'{exc}。请确认工程和系统临时目录所在磁盘的剩余空间，再串行续做')
        parser.error(str(exc))
