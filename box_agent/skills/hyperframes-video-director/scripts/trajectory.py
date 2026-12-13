"""Check rendered contact points against independent masks and motion limits."""
import argparse
import json
import math
from pathlib import Path

from PIL import Image, ImageChops


def finite(v):
    return type(v) in (int, float) and math.isfinite(v)


def read_mask(root, name, size):
    if (not isinstance(name, str) or not name or ':' in name or
            Path(name).is_absolute() or '..' in Path(name).parts):
        raise ValueError('mask 须为工程内 PNG 相对路径')
    path = (root / name).resolve()
    if not path.is_relative_to(root) or not path.is_file():
        raise ValueError(f'工程内找不到遮罩 {name}')
    with Image.open(path, formats=['PNG']) as mask:
        if mask.size != size or mask.is_animated:
            raise ValueError(f'{name} 须为与画面同尺寸的单帧 PNG')
        gray = mask.convert('L')
        if 'A' in mask.getbands() or 'transparency' in mask.info:
            gray = ImageChops.multiply(gray, mask.convert('RGBA').getchannel('A'))
        return gray


def track_report(track, idx, root, size, fps, frames=None):
    if not isinstance(track, dict) or not isinstance(track.get('points'), list):
        raise ValueError(f'第 {idx} 条轨迹需要 points 数组')
    name = track.get('name', str(idx))
    if set(track) - {'name', 'points', 'mask', 'maxStep', 'maxDrift'}:
        raise ValueError(f'{name} 存在未知轨迹参数')
    mask = read_mask(root, track['mask'], size) if 'mask' in track else None
    limits = {k: track[k] for k in ('maxStep', 'maxDrift') if k in track}
    if any(not finite(v) or v < 0 for v in limits.values()):
        raise ValueError(f'{name} 位移上限须为非负有限数')
    if mask is None and not limits:
        raise ValueError(f'{name} 至少设置 mask、maxStep 或 maxDrift 之一')

    issues = {}
    samples = pairs = 0
    last = -1
    prev = None
    for point in track['points']:
        if point is None:
            prev = None
            continue
        if not isinstance(point, list) or len(point) != 3 or not all(map(finite, point)):
            raise ValueError(f'{name} 需要 [帧号,x,y] 或 null')
        frame, x, y = point
        if type(frame) != int or frame <= last or (prev is not None and frame != last + 1):
            raise ValueError(f'{name} 第 {frame} 帧顺序错误或漏帧，仅在有意中断处加 null')
        if frames is not None and frame >= frames:
            raise ValueError(f'{name} 第 {frame} 帧超出成片范围')
        pos = (x, y)
        samples += 1
        if prev is None:
            anchor = pos
        else:
            pairs += 1
        failed = {}
        if not (0 <= x < size[0] and 0 <= y < size[1]):
            failed['outsideFrame'] = {}
        elif mask is not None and mask.getpixel((int(x), int(y))) < 128:
            failed['outsideMask'] = {}
        if prev is not None:
            for rule, limit in limits.items():
                d = math.dist(pos, prev if rule == 'maxStep' else anchor)
                if d > limit:
                    failed[rule] = dict(distance=d, limit=limit)
        for rule, details in failed.items():
            if rule not in issues:
                issues[rule] = dict(count=0, first=point, seconds=round(frame/fps, 6), **details)
            issues[rule]['count'] += 1
        prev, last = pos, frame
    if not samples or (limits and not pairs):
        raise ValueError(f'{name} 没有可检查的点或连续帧对')
    return dict(name=name, samples=samples, pairs=pairs, issues=issues,
                rules=[k for k in ('mask', 'maxStep', 'maxDrift') if k in track])


def check(plan, *, movie_size=None, movie_fps=None, frames=None):
    data = json.loads(plan.read_text(encoding='utf-8-sig'))
    if not isinstance(data, dict) or not isinstance(data.get('tracks'), list) or not data['tracks']:
        raise ValueError('需要非空 tracks 数组')
    size, fps = (data.get('width'), data.get('height')), data.get('fps')
    if any(type(v) != int or v <= 0 for v in size) or not finite(fps) or fps <= 0:
        raise ValueError('width、height 须为正整数，fps 须为正数')
    if movie_size is not None and movie_size != size:
        raise ValueError('轨迹尺寸与成片不一致，请转换到最终画幅')
    if movie_fps is not None and not math.isclose(movie_fps, fps, abs_tol=0.0001):
        raise ValueError('轨迹帧率与成片不一致，请按成片帧号记录')
    rows = [track_report(t, i, plan.parent, size, fps, frames) for i, t in enumerate(data['tracks'], 1)]
    return dict(ok=not any(r['issues'] for r in rows), tracks=rows)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('plan', type=Path)
    try:
        result = check(parser.parse_args().plan.resolve(strict=True))
        print(json.dumps(result, ensure_ascii=False, allow_nan=False))
    except (ValueError, OverflowError, OSError, RuntimeError, Image.DecompressionBombError) as exc:
        parser.error(str(exc))
    raise SystemExit(0 if result['ok'] else 1)
