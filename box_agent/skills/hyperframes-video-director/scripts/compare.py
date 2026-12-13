"""Pair a local visual reference with the matching captured frame for inspection."""
from pathlib import Path, PureWindowsPath

from PIL import Image, ImageDraw, ImageOps


def _references(project, film):
    refs = film.get('references', [])
    if not isinstance(refs, list):
        raise ValueError('references must be a list of {file, time} entries')
    if not refs:
        return
    root = Path(project).resolve()
    media = (root / 'media').resolve()
    if not media.is_relative_to(root) or media == root:
        raise ValueError('Reference media directory must be inside the project')
    for i, ref in enumerate(refs):
        if not isinstance(ref, dict):
            raise ValueError(f'references[{i}] must contain file and time')
        name, t = ref.get('file'), ref.get('time')
        if type(t) not in (float, int) or not 0 <= t <= film['duration']:
            raise ValueError(f'references[{i}].time must be in seconds within the film')
        if not isinstance(name, str) or not name.strip() or '\0' in name:
            raise ValueError(f'references[{i}].file must name a local image')
        relative = PureWindowsPath(name)
        if relative.anchor or '..' in relative.parts or ':' in name:
            raise ValueError(f'Expected a relative reference path under media/: {name}')
        path = media.joinpath(*relative.parts).resolve()
        if not path.is_relative_to(media) or not path.is_file():
            raise ValueError(f'Missing reference or outside media/: {name}')
        yield name, t, path


def _read(path):
    try:
        with Image.open(path, formats=('JPEG', 'PNG', 'WEBP')) as image:
            if getattr(image, 'is_animated', False):
                raise ValueError(f'Expected a still image: {path.name}')
            image.load()
            return ImageOps.exif_transpose(image)
    except (OSError, SyntaxError, Image.DecompressionBombError) as exc:
        raise ValueError(f'Cannot read JPG, PNG or WebP image: {path.name}') from exc


def validate_references(project, film):
    for _, _, path in _references(project, film):
        _read(path).close()


def _pair(reference, frame, index, fps):
    panels = [reference, frame]
    for image in panels:
        image.thumbnail((880, 1040), Image.Resampling.LANCZOS)
    width = max(320, *(im.width for im in panels))
    height = max(im.height for im in panels)
    board = Image.new('RGB', (2 * width + 48, height + 66), '#121a22')
    draw = ImageDraw.Draw(board)
    for x, image, label in zip((16, width + 32), panels,
                               ('REFERENCE', f'FRAME {index:05d}    {index / fps:.3f} s')):
        draw.text((x, 12), label, fill='#edf2f7', font_size=20)
        draw.rectangle((x, 50, x + width - 1, 49 + height), fill='#26313b')
        rgba = image.convert('RGBA')
        board.paste(rgba, (x + (width - image.width) // 2, 50 + (height - image.height) // 2), rgba)
    return board


def make_comparisons(project, out, film):
    out = Path(out)
    jobs = []
    for number, (name, t, path) in enumerate(_references(project, film), 1):
        index = min(film['frames'] - 1, round(t * film['fps']))
        frame = out / f'frame-{index:05d}.jpg'
        target = out / f'compare-{number:02d}.jpg'
        if frame.is_symlink() or not frame.is_file():
            raise ValueError(f'Missing local review frame: {frame.name}')
        if target.exists() or target.is_symlink():
            raise FileExistsError(f'Comparison already exists: {target.name}')
        jobs.append((name, t, path, index, frame, target))
    result = []
    for name, t, path, index, frame, target in jobs:
        with _read(path) as ref, _read(frame) as rendered:
            board = _pair(ref, rendered, index, film['fps'])
        with target.open('xb') as stream:
            board.save(stream, format='JPEG', quality=94, subsampling=0)
        result.append(dict(file=name, time=t, frame=index, comparison=target.name))
    return result
