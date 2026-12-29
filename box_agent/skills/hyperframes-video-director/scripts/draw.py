"""Plugin usage: draw.py PROJECT --scene scene.json --frames 0 30 60 --out checks/preview
Render a trusted Canvas or WebGL2 shot offline. Paths are project-relative.
Use a new directory for 1-12 preview frames. For one PNG use --frame N.
With --frames, --focus X Y W H adds a detail view. Add --from-preview DIR to reuse saved frames.
The scene script returns a draw(t, frame) function. For final export use render.py.
"""
import argparse
import base64
from concurrent.futures import ThreadPoolExecutor
import errno
import filecmp
import json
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
BOOT = """async ({width, height, fps, duration, options, events, urls, script, cutouts, track}) => {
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
  let review;
  const observe = mod => review ||= mod.observe(canvas,images,cutouts);
  if (track && Object.keys(cutouts).length) observe(await import('/contact.js'));
  const contact = async ctx => {
    const mod = await import('/contact.js');
    return mod.default(ctx, track ? observe(mod).mark : undefined);
  };
  let overlap;
  const continuity = async ctx => (await import('/continuity.js')).default(ctx, () => { overlap = true; });
  const draw = await init({canvas,images,width,height,fps,duration,options,event,contact,continuity});
  if (typeof draw !== 'function') throw Error('初始化函数应返回逐帧绘图函数');
  await document.fonts.ready;
  let ctx;
  window.take = async i => {
    overlap = false;
    review?.reset();
    await draw(i / fps, i);
    ctx ||= canvas.getContext('2d') || canvas.getContext('webgl2') || canvas.getContext('webgl');
    if (!ctx || lost || ctx.isContextLost?.()) throw Error('无法使用画布或绘制上下文已丢失');
    if (canvas.width !== width || canvas.height !== height) throw Error('请勿改变主画布尺寸');
    const result = canvas.toDataURL('image/png').split(',')[1];
    if (!result || lost || ctx.isContextLost?.()) throw Error('读取画布失败');
    // Keep the full frame for the edit, but don't zoom a support hidden under the transition.
    return [result, overlap ? undefined : review?.regions];
  };
}"""


def read_scene(root, name, track=False):
    config, settings = scene_settings(local(root, name))
    script = local(root, config.get('script'))
    if not script.is_file() or script.suffix.lower() != '.js':
        raise ValueError('script 必须指向工程内独立的 .js 脚本')
    images = config.get('images', {})
    if not isinstance(images, dict) or not isinstance(settings['options'], dict):
        raise ValueError('images 与 options 都应为对象')
    layers = [dict(type='image', file=f) for f in images.values()]
    boxes = {}
    assets = scene_files(root, {'layers': layers}, cutouts=boxes if track else None)
    settings['track'] = track
    settings['cutouts'] = {k: boxes[v] for k, v in images.items() if v in boxes}
    for name in ('contact.js', 'continuity.js'):
        assets[HOST + name] = (Path(__file__).resolve().parents[1] / 'assets' / name, 'text/javascript')
    settings['urls'] = {k: layer['url'] for k, layer in zip(images, layers)}
    settings['script'] = config['script']
    return settings, 'export default ' + script.read_text(encoding='utf-8-sig'), assets


def check_space(directory):
    # Encoded frames stream to disk. Only stop for critically low space.
    if shutil.disk_usage(directory).free < 32 * 1024 * 1024:
        raise ValueError('可用空间不足 32 MiB。请腾出空间或将工程移到有余量的磁盘，再串行续做')


def focus_pair(image, region):
    from PIL import Image, ImageDraw

    def fit(im, width):
        scale = min(width / im.width, 300 / im.height)
        size = tuple(max(1, round(v * scale)) for v in im.size)
        return im.resize(size, Image.Resampling.LANCZOS).convert('RGB')

    x, y, w, h = region
    overview = fit(image, 180)
    detail = fit(image.crop((x, y, x+w, y+h)), 420)
    sx, sy = overview.width / image.width, overview.height / image.height
    ImageDraw.Draw(overview).rectangle((x*sx, y*sy, (x+w-1)*sx, (y+h-1)*sy), outline='#ffcc55', width=2)
    pair = Image.new('RGB', (max(160, overview.width + detail.width + 8),
                             max(overview.height, detail.height)), '#13181e')
    pair.paste(overview, (0, (pair.height - overview.height) // 2))
    pair.paste(detail, (overview.width + 8, (pair.height - detail.height) // 2))
    return pair


def review_regions(scene, regions):
    """Keep at most three contact views. Do not zoom a stationary badge or credit."""
    positions = {}
    for group in regions.values():
        for r in group:
            if r['image'] is not None:
                positions.setdefault(r['image'], set()).add((round(r['left']), round(r['top'])))
    chosen = {}
    for i, group in regions.items():
        eligible = [r for r in group if r['image'] is None or len(positions[r['image']]) > 1]
        if eligible:
            chosen[i] = max(eligible, key=lambda r: (r['score'] > 0, r['image'] is None, r['score']))
    keys = sorted(chosen)
    if not keys:
        return []
    # Reuse the shot's existing review cues. With one impact, show the approach and release.
    marked = sorted({round(e['time'] * scene['fps']) for e in scene['events'] if e.get('review')} & chosen.keys())
    if len(marked) >= 3:
        keys = [marked[0], marked[len(marked)//2], marked[-1]]
    elif len(keys) > 3:
        # Sparse previews may omit the neighbours. Fill remaining slots across the shot.
        neighbours = [i+d for i in marked for d in (-1, 1) if i+d in chosen]
        spread = [keys[int(len(keys)*p)] for p in (.2, .5, .8)]
        keys = sorted(list(dict.fromkeys(marked + neighbours + spread))[:3])
    details = []
    for i in keys:
        r = chosen[i]
        cx = r['left'] + r['w']/2
        cy = r['top'] + r['h']*(.78 if r['image'] is not None else .5)
        w = min(scene['width'], max(64, scene['width']//6, round(r['w']*1.35), round(r['h']*.8)))
        h = min(scene['height'], max(48, round(w*.52) if r['score'] else scene['height']//5, round(r['h']*1.15)))
        x = min(scene['width']-w, max(0, round(cx-w/2)))
        y = min(scene['height']-h, max(0, round(cy-h/2)))
        details.append([i,x,y,w,h])
    hint = '请用 inspect_images 同看全景和局部，检查交界遮挡、支点和留下的痕迹。'
    if any(all(r['image'] is not None for r in regions[i]) for i in keys):
        hint += '有移动贴图未标注接触线。如需接触，优先用 await contact(ctx) 的 surface 和 trail。'
    print(hint, file=sys.stderr, flush=True)
    return details


def preview_frames(out, scene, indices, focus, *, frame=None, source=None, regions=None):
    from PIL import Image
    from review import sheet

    images = []
    bounds = (410, 230) if scene['width'] >= scene['height'] else (244, 380)
    with tempfile.TemporaryDirectory(dir=out.parent) as tmp:
        stage = Path(tmp)
        frames = []
        for i in indices:
            name = f'frame-{i:05}.png'
            if source is None:
                path = stage / name
                path.write_bytes(frame(i))
            else:
                path = local(source, name)
                if not path.is_file():
                    raise ValueError(f'原预览缺少 {name}')
            frames.append(path)
            with Image.open(path, formats=['PNG']) as image:
                if image.size != (scene['width'], scene['height']) or image.is_animated:
                    raise ValueError(f'{name} 应为与场景尺寸一致的单帧 PNG')
                if focus:
                    images.append((i, focus_pair(image, focus)))
                else:
                    image.thumbnail(bounds, Image.Resampling.LANCZOS)
                    images.append((i, image.convert('RGB')))
        # Compare original frames, not thumbnails that can hide small movements.
        if len(frames) > 1 and all(filecmp.cmp(frames[0], path, shallow=False) for path in frames[1:]):
            print('所选预览帧完全相同。若应有动作，请在返回的 (t, frame) => {...} 内按秒或帧号更新位置和读数，'
                  '初始化时还没有 t 和 frame。刻意停留或循环同相位可换时刻核对。', file=sys.stderr)
        details = []
        for i, x, y, w, h in review_regions(scene, regions or {}):
            with Image.open(stage / f'frame-{i:05}.png') as image:
                details.append((i, image.crop((x, y, x+w, y+h)).convert('RGB')))
        sheet(stage, images, scene, cell=images[0][1].size if focus else None, details=details)
        out.mkdir()
        for path in stage.iterdir():
            os.link(path, out / path.name)
    print(out / 'review-01.jpg', flush=True)


def render(args):
    root = args.project.resolve(strict=True)
    focus = getattr(args, 'focus', None)
    reuse = getattr(args, 'from_preview', None)
    export_regions = getattr(args, 'review_regions', False)
    track = export_regions or (bool(getattr(args, 'frames', None)) and not focus)
    regions = {}
    if reuse is not None:
        # Only read the clock and dimensions. The source project may have changed.
        _, scene = scene_settings(local(root, args.scene))
        source = local(root, reuse)
        if not source.is_dir():
            raise ValueError('--from-preview 需要已有的预览目录')
    else:
        scene, module, assets = read_scene(root, args.scene, track)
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
        if focus:
            x, y, w, h = focus
            if min(x, y) < 0 or min(w, h) < 1 or x+w > scene['width'] or y+h > scene['height']:
                raise ValueError('--focus 需要画面内的像素区域 X Y W H')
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
    if reuse is not None:
        return preview_frames(out, scene, indices, focus, source=source)
    with sync_playwright() as pw:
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
                    raw, region = page.evaluate('i => window.take(i)', i)
                except Error as exc:
                    raise ValueError(f'第 {i} 帧绘制失败 {exc}') from exc
                if errors:
                    raise ValueError(f'第 {i} 帧绘制失败 {errors[0]}')
                if region:
                    regions[i] = region
                return base64.b64decode(raw, validate=True)

            if indices:
                return preview_frames(out, scene, indices, focus, frame=frame, regions=regions)
            with tempfile.TemporaryDirectory(dir=out.parent) as tmp:
                stage = Path(tmp) / out.name
                if png:
                    stage.write_bytes(frame(args.frame or 0))
                else:
                    encode(stage, scene, frame)
                    if export_regions and (details := review_regions(scene, regions)):
                        with out.with_suffix('.regions.json').open('x', encoding='utf-8') as f:
                            json.dump(details, f)
                os.link(stage, out)
        finally:
            browser.close()
    print(out, flush=True)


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
    parser.add_argument('--focus', type=int, nargs=4, metavar=('X', 'Y', 'W', 'H'),
                        help='在 --frames 拼图中同时查看全景和固定局部，使用原图左上角像素坐标及宽高')
    parser.add_argument('--from-preview', metavar='DIR',
                        help='与 --focus 一起使用，复用工程内已有预览目录的 PNG，只输出新拼图')
    parser.add_argument('--software', action='store_true', help='Use software rendering if GPU is unavailable')
    parser.add_argument('--review-regions', action='store_true', help=argparse.SUPPRESS)
    try:
        args = parser.parse_args()
        if args.from_preview is not None and not args.focus:
            parser.error('--from-preview 需要 --focus')
        if args.focus and not (args.scene and args.frames):
            parser.error('--focus 仅用于 --scene 的 --frames 预览')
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
