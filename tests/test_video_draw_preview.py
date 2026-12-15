"""Exercise the director's offline preview CLI with a real managed browser."""
import os
from pathlib import Path
import subprocess

from PIL import Image
import pytest


DRAW = Path(__file__).parents[1] / 'box_agent/skills/hyperframes-video-director/scripts/draw.py'
PYTHON = os.getenv('BOX_AGENT_TEST_PYTHON')
pytestmark = pytest.mark.skipif(not PYTHON, reason='requires managed Python and Chromium')


def project(root, before_draw=''):
    (root / 'shot.json').write_text('{"script":"scene.js","width":160,"height":90,"duration":2,"fps":12}')
    (root / 'scene.js').write_text("""({canvas}) => {
        const ctx = canvas.getContext('2d');
        let count = 0;
        return (t, i) => {
            """ + before_draw + """
            ctx.fillStyle = '#244570'; ctx.fillRect(0, 0, 160, 90);
            ctx.fillStyle = '#fdbb66'; ctx.fillRect(i * 5, 30, 24, 24);
        };
    }""")


def draw(root, out, *args, success=True, mode='--scene'):
    result = subprocess.run([PYTHON, DRAW, root, mode, 'shot.json', '--out', out, *args],
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == (0 if success else 2), result.stdout + result.stderr
    return result


def test_preview_keeps_single_frame_pixels_and_adds_a_labelled_sheet(tmp_path):
    project(tmp_path)
    frames = (0, 7, 23)
    result = draw(tmp_path, 'checks/a', '--frames', *map(str, frames))
    folder = tmp_path / 'checks/a'
    assert 'review-01.jpg' in result.stdout
    for i in frames:
        draw(tmp_path, f'{i}.png', '--frame', str(i))
        with Image.open(tmp_path / f'{i}.png') as single, Image.open(folder / f'frame-{i:05}.png') as preview:
            assert preview.size == single.size == (160, 90)
            assert preview.tobytes() == single.tobytes()
    with Image.open(folder / 'review-01.jpg') as sheet:
        # The labels are below the imagery and must remain readable on the dark board.
        assert sheet.width > 3 * 160
        assert sheet.crop((0, sheet.height - 24, sheet.width, sheet.height)).convert('L').getextrema()[1] > 160


def test_preview_initializes_once_in_requested_order_and_does_not_publish_partial_work(tmp_path):
    project(tmp_path, "if (i !== [9, 1, 4][count++]) throw Error('unexpected draw order');")
    draw(tmp_path, 'ordered', '--frames', '9', '1', '4')
    result = draw(tmp_path, 'broken', '--frames', '9', '2', success=False)
    assert 'unexpected draw order' in result.stderr
    assert not (tmp_path / 'broken').exists()


def test_preview_rejects_invalid_selections_and_preserves_existing_paths(tmp_path):
    project(tmp_path)
    for frames in [('0', '0'), ('-1',), ('24',), tuple(map(str, range(13))), ('0', '--frame', '2')]:
        draw(tmp_path, 'invalid', '--frames', *frames, success=False)
    draw(tmp_path, 'invalid', '--frames', '1', mode='--batch', success=False)
    assert not (tmp_path / 'invalid').exists()
    (tmp_path / 'existing').mkdir()
    marker = tmp_path / 'existing/keep.txt'
    marker.write_text('keep')
    for path in ('existing', 'preview.mp4', 'preview.png', '../escape'):
        draw(tmp_path, path, '--frames', '0', success=False)
    assert list(marker.parent.iterdir()) == [marker] and marker.read_text() == 'keep'


def test_preview_rejects_symlinks_outside_project(tmp_path):
    root = tmp_path / 'project'
    root.mkdir()
    project(root)
    try:
        (root / 'link').symlink_to(tmp_path, target_is_directory=True)
    except OSError:
        pytest.skip('directory symlinks unavailable')
    draw(root, 'link/escape', '--frames', '0', success=False)
    assert not (tmp_path / 'escape').exists()


def test_syntax_error_names_the_script_line(tmp_path):
    project(tmp_path)
    (tmp_path / 'scene.js').write_text("({canvas}) => {\n  return t => {\n  }\n  else {}\n}\n")
    result = draw(tmp_path, 'checks/bad', '--frames', '0', success=False)
    assert 'SyntaxError' in result.stderr and 'scene.js 第 4 行' in result.stderr


def test_slide_template_moves_each_page_and_blends_the_transition(tmp_path):
    template = DRAW.parents[1] / 'assets/slides.js'
    (tmp_path / 'scene.js').write_text(template.read_text(encoding='utf-8'), encoding='utf-8')
    Image.new('RGB', (320, 180), (220, 30, 30)).save(tmp_path / 'red.png')
    slides = ('[{"image":"red","title":"甲"},'
              '{"event":"next","colors":["#1e3cdc","#1e3cdc"],"glyph":"乙","transition":"wipe"}]')
    shot = ('{"script":"scene.js","width":160,"height":90,"duration":2,"fps":12,"images":{"red":"red.png"},'
            '"events":[{"id":"next","time":1}],"options":{"fade":0.5,"particles":"none","thread":false,'
            '"slides":' + slides + '}}')
    (tmp_path / 'shot.json').write_text(shot, encoding='utf-8')
    draw(tmp_path, 'checks/a', '--frames', '4', '6', '12', '18')

    def colour(frame):
        with Image.open(tmp_path / f'checks/a/frame-{frame:05}.png') as image:
            return image.convert('RGB').resize((1, 1), Image.Resampling.BOX).getpixel((0, 0))

    first, later, middle, second = map(colour, (4, 6, 12, 18))
    assert first[0] > 2 * first[2] and second[2] > 2 * second[0]
    # The first page keeps moving instead of holding a still frame.
    with Image.open(tmp_path / 'checks/a/frame-00004.png') as a, Image.open(tmp_path / 'checks/a/frame-00006.png') as b:
        assert a.tobytes() != b.tobytes()
    assert middle not in (later, second)
    (tmp_path / 'shot.json').write_text(shot.replace('"image":"red"', '"image":"blue"'), encoding='utf-8')
    result = draw(tmp_path, 'checks/b', '--frames', '0', success=False)
    assert 'blue' in result.stderr
