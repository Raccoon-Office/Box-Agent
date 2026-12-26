"""Exercise the director's offline preview CLI with a real managed browser."""
import json
import os
from pathlib import Path
import subprocess

from PIL import Image
import pytest

from tests.skill_bundles import requires_bundle


DRAW = Path(__file__).parents[1] / 'box_agent/skills/hyperframes-video-director/scripts/draw.py'
PYTHON = os.getenv('BOX_AGENT_TEST_PYTHON')
pytestmark = [
    pytest.mark.skipif(not PYTHON, reason='requires managed Python and Chromium'),
    requires_bundle("hyperframes-video-director")
]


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
    old = root / 'cache'
    old.mkdir()
    Image.new('RGB', (160, 90)).save(tmp_path / 'frame-00000.png')
    (old / 'frame-00000.png').symlink_to(tmp_path / 'frame-00000.png')
    for source in ('link', 'cache'):
        draw(root, 'invalid', '--frames', '0', '--focus', '0', '0', '30', '30',
             '--from-preview', source, success=False)
    assert not (root / 'invalid').exists()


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


def slide_project(root, slides, **settings):
    (root / 'scene.js').write_bytes((DRAW.parents[1] / 'assets/slides.js').read_bytes())
    scene = dict(script='scene.js', width=360, height=640, duration=4, fps=30,
                 options=dict(slides=slides, particles='none', thread=False))
    (root / 'shot.json').write_text(json.dumps({**scene, **settings}))


def test_portrait_preserves_off_centre_subject_and_keeps_title_inside_frame(tmp_path):
    image = Image.new('RGB', (640, 360), '#162830')
    image.paste('red', (90, 65, 160, 175))
    image.save(tmp_path / 'wide.png')
    slide_project(tmp_path, [{'image': 'wide', 'title': '一座山城从清晨走到夜晚'}],
                  images={'wide': 'wide.png'})
    draw(tmp_path, 'preview', '--frames', '36', '88')
    positions = []
    for frame in (36, 88):
        with Image.open(tmp_path / f'preview/frame-{frame:05}.png') as result:
            red, _, blue = result.convert('RGB').split()
            mark = red.point(lambda x: 255 if x > 165 else 0).crop((0, 0, 360, 400)).getbbox()
            title = blue.point(lambda x: 255 if x > 150 else 0).getbbox()
            assert mark and mark[2] < 180
            assert title and 20 < title[0] < title[2] < 340
            positions.append(mark)
    # Check actual subject movement well after the title and opening fade.
    assert positions[0] != positions[1]


def test_transparent_slide_does_not_inherit_previous_page_or_frame(tmp_path):
    image = Image.new('RGBA', (320, 180))
    image.paste('red', (100, 10, 170, 90))
    image.save(tmp_path / 'sprite.png')
    slide_project(tmp_path, [{'colors': ['#005ee5', '#005ee5']}, {'image': 'icon'}],
                  width=320, height=180, images={'icon': 'sprite.png'})
    draw(tmp_path, 'sequence', '--frames', '45', '60', '72', '90')
    draw(tmp_path, 'single', '--frames', '90')
    assert (tmp_path / 'sequence/frame-00090.png').read_bytes() == (tmp_path / 'single/frame-00090.png').read_bytes()


def test_focus_reuses_the_same_pixels_and_never_draws_twice(tmp_path, monkeypatch):
    project(tmp_path, "if (i !== [1, 12][count++]) throw Error('redrawn');")
    flags = ('--frames', '1', '12', '--focus', '5', '30', '24', '24')
    draw(tmp_path, 'first', *flags)
    first = tmp_path / 'first'
    originals = {p.name: p.read_bytes() for p in first.iterdir()}
    with Image.open(first / 'review-01.jpg') as board:
        # The same location is filled by the square only in the first frame.
        width = board.width // 2
        for x, expected in [(0, (253, 187, 102)), (width, (36, 69, 112))]:
            close = board.getpixel((x + width - 80, board.height // 2))
            assert all(abs(a - b) < 8 for a, b in zip(close, expected))
            assert board.getpixel((x + 20, board.height // 2))[2] > 90
        assert board.height > 2 * 90
        assert board.crop((0, board.height - 24, board.width, board.height)).convert('L').getextrema()[1] > 160
    with Image.open(first / 'frame-00001.png') as source:
        assert source.size == (160, 90)
        assert source.getpixel((5, 30))[:3] == (253, 187, 102)
    (tmp_path / 'scene.js').unlink()
    monkeypatch.setenv('BOX_AGENT_PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH', str(tmp_path / 'no-browser'))
    draw(tmp_path, 'again', *flags, '--from-preview', 'first')
    assert {p.name: p.read_bytes() for p in first.iterdir()} == originals
    assert {p.name: p.read_bytes() for p in (tmp_path / 'again').iterdir()} == {
        'review-01.jpg': originals['review-01.jpg']}


def test_focus_rejects_bad_regions_modes_and_cached_frames(tmp_path):
    project(tmp_path)
    region = ('--focus', '0', '0', '80', '30')
    for box in [(-1, 0, 20, 5), (0, 0, 0, 5), (15, 8, 146, 1), (0, 75, 5, 16)]:
        draw(tmp_path, 'bad', '--frames', '1', '--focus', *map(str, box), success=False)
    draw(tmp_path, 'bad', '--frame', '1', *region, success=False)
    draw(tmp_path, 'bad', *region, mode='--batch', success=False)
    draw(tmp_path, 'bad', '--frames', '1', '--from-preview', 'old', success=False)
    draw(tmp_path, 'bad', '--frames', '1', *region, '--from-preview', '../old', success=False)
    old = tmp_path / 'old'
    old.mkdir()
    Image.new('RGB', (160, 90)).save(old / 'frame-00000.png')
    flags = ('--frames', '0', '1', *region, '--from-preview', 'old')
    draw(tmp_path, 'bad', *flags, success=False)
    Image.new('RGB', (90, 160)).save(old / 'frame-00001.png')
    draw(tmp_path, 'bad', *flags, success=False)
    assert not (tmp_path / 'bad').exists()


def sprite_project(root, motion='i * 7', draw='c.drawImage(images.item,-24,-18,48,36)'):
    cfg = dict(script='scene.js', width=240, height=144, fps=12, duration=2, images={'item':'part.png'})
    (root / 'shot.json').write_text(json.dumps(cfg))
    part = Image.new('RGBA', (48, 36))
    part.paste('#fa5030', (9, 6, 39, 28))
    part.save(root / 'part.png')
    (root / 'scene.js').write_text("""({canvas, images}) => {
        const c = canvas.getContext('2d')
        return (t,i) => {
          c.fillStyle='#1a2f48'; c.fillRect(0,0,240,144)
          c.save(); c.translate(32 + %s,72); c.scale(-1,1)
          %s
          c.restore()
        }
    }""" % (motion, draw))


def test_preview_includes_moving_cutout_even_without_helpers_and_skips_fixed_badge(tmp_path):
    sprite_project(tmp_path, motion='0')
    fixed = draw(tmp_path, 'fixed', '--frames', '0', '9', '18')
    assert '局部' not in fixed.stderr
    sprite_project(tmp_path)
    result = draw(tmp_path, 'moving', '--frames', '0', '9', '18')
    assert '局部' in result.stderr and 'surface' in result.stderr
    assert result.stdout.strip() == str(tmp_path / 'moving/review-01.jpg')
    with Image.open(tmp_path / 'moving/review-01.jpg') as auto, Image.open(tmp_path / 'fixed/review-01.jpg') as old:
        assert auto.height > old.height
        for i in range(3):
            band = auto.crop((i * auto.width // 3, old.height, (i + 1) * auto.width // 3, auto.height))
            assert sum(n for n,(r,g,_) in band.getcolors(band.width*band.height) if r>200 and g<130) > 800
    draw(tmp_path, 'single.png', '--frame', '9')
    with Image.open(tmp_path / 'single.png') as one, Image.open(tmp_path / 'moving/frame-00009.png') as many:
        assert one.tobytes() == many.tobytes()
    manual = draw(tmp_path, 'manual', '--frames', '0', '9', '--focus', '0', '0', '22', '20')
    assert 'surface' not in manual.stderr


def test_surface_review_tracks_rotated_contact_line_without_redrawing(tmp_path):
    project(tmp_path)
    (tmp_path / 'scene.js').write_text("""async ({canvas,contact}) => {
        const c=canvas.getContext('2d'), fx=await contact(c)
        let n=0
        return (t,i) => {
          if (i!==[8,0,3][n++]) throw Error("extra render")
          c.fillStyle='#081d32'; c.fillRect(0,0,160,90)
          c.save(); c.translate(130-10*i,47); c.rotate(Math.PI/6)
          fx.surface([[-14,5],[14,5]],()=>{
            c.fillStyle='red'; c.fillRect(-14,-12,28,26)
          }, {reflection:.4})
          c.restore()
        }
    }""")
    result = draw(tmp_path, 'a', '--frames', '8', '0', '3')
    assert '局部' in result.stderr and 'surface' not in result.stderr
    with Image.open(tmp_path / 'a/review-01.jpg') as sheet:
        assert sheet.height > 262
        for i in range(3):
            band = sheet.crop((i * sheet.width // 3, 262, (i + 1) * sheet.width // 3, sheet.height))
            assert sum(n for n,(r,g,_) in band.getcolors(band.width*band.height) if r>200 and g<50) > 800


def test_fixed_watermark_cannot_hide_moving_foreground(tmp_path):
    sprite_project(tmp_path)
    cfg = json.loads((tmp_path / 'shot.json').read_text())
    cfg['images']['badge'] = 'badge.png'
    (tmp_path / 'shot.json').write_text(json.dumps(cfg))
    badge = Image.new('RGBA', (100, 45))
    badge.paste('aqua', (1, 1, 99, 44))
    badge.save(tmp_path / 'badge.png')
    p = tmp_path / 'scene.js'
    p.write_text(p.read_text().replace('c.restore()', 'c.restore(); c.drawImage(images.badge,90,0)'))
    result = draw(tmp_path, 'a', '--frames', '2', '10', '18')
    assert '局部' in result.stderr


@pytest.mark.parametrize('body', [
    'fx.surface(65, ()=>c.fillRect(i*6,38,26,35))',
    'fx.trail(t,{step:1/12,life:.4,at:s=>[s*72+8,65]},(x,y)=>c.fillRect(x,y,6,4))',
])
def test_flat_contact_and_recent_marks_are_included(tmp_path, body):
    project(tmp_path)
    (tmp_path / 'scene.js').write_text("""async ({canvas,contact}) => {
        const c=canvas.getContext('2d'), fx=await contact(c)
        return (t,i) => {
          c.fillStyle='#23394b'; c.fillRect(0,0,160,90)
          c.fillStyle='#fd823a'
          %s
        }
    }""" % body)
    result = draw(tmp_path, 'a', '--frames', '2', '10', '20')
    assert '局部' in result.stderr


def test_sparse_preview_keeps_other_actions_when_only_one_marked_frame_is_present(tmp_path):
    project(tmp_path)
    path = tmp_path / 'shot.json'
    scene = json.loads(path.read_text())
    scene['events'] = [{'id': str(i), 'time': i/12, 'review': True} for i in (4, 18)]
    path.write_text(json.dumps(scene))
    (tmp_path / 'scene.js').write_text("""async ({canvas,contact}) => {
        const c=canvas.getContext('2d'), fx=await contact(c)
        return (t,i) => {
          c.fillStyle='#23394b'; c.fillRect(0,0,160,90)
          c.fillStyle=i<8 ? 'red' : 'blue'
          fx.surface([[50,65],[110,65]],()=>c.fillRect(50,38,60,35))
        }
    }""")
    draw(tmp_path, 'a', '--frames', '1', '5', '10', '15', '18', '22')
    with Image.open(tmp_path / 'a/review-01.jpg') as sheet:
        band = sheet.crop((0, 524, sheet.width, sheet.height))
        assert sum(n for n,(r,g,_) in band.getcolors(band.width*band.height) if r>200 and g<50) > 800


def test_joint_and_matching_cut_preserve_phase_when_seeking(tmp_path):
    project(tmp_path)
    (tmp_path / 'scene.js').write_text("""async ({canvas,continuity}) => {
        const c=canvas.getContext('2d'), {joint,cut}=await continuity(c)
        const shot = color => s => {
          c.fillStyle=color; c.fillRect(0,0,160,90)
          joint(40,40,Math.PI/2,()=>joint(16,0,-Math.PI/2,()=>{
            c.fillStyle='white'; c.fillRect(s*12,0,5,5)
          }))
        }
        return t => {
          cut(t,1,shot('red'),shot('blue'))
          c.fillStyle='lime'; c.fillRect(0,0,5,5)
        }
    }""")
    draw(tmp_path, 'shots', '--frames', '12', '6', '18')
    for i in (6, 12, 18):
        with Image.open(tmp_path / f'shots/frame-{i:05}.png') as frame:
            assert frame.getpixel((41+i,57))[:3] == (255,255,255)
            assert frame.getpixel((70,30))[:3] == ((255,0,0) if i<12 else (0,0,255))
            assert frame.getpixel((2,2))[:3] == (0,255,0)


def test_moving_foreground_reveals_second_action_without_black_or_freeze(tmp_path):
    project(tmp_path)
    (tmp_path / 'scene.js').write_text("""async ({canvas,continuity}) => {
        const c=canvas.getContext('2d'), {cut}=await continuity(c)
        const shot = color => s => {
          c.fillStyle=color; c.fillRect(0,0,160,90)
          c.fillStyle='white'; c.fillRect(0,s*48,160,4)
        }
        return t=>cut(t,1,shot('red'),shot('blue'),{
          duration:1,
          mask:p=>{const m=new Path2D(); m.rect(0,0,160*p,90); return m},
          front:p=>{c.fillStyle='lime'; c.fillRect(160*p-3,0,6,90)}
        })
    }""")
    draw(tmp_path, 'shots', '--frames', '15', '9', '12', '6', '18')
    for i in (6, 9, 12, 15, 18):
        with Image.open(tmp_path / f'shots/frame-{i:05}.png') as frame:
            for x in (10, 40, 80, 120, 150):
                delta = x-(i-6)*160/12
                expected = (0,255,0) if not delta else (0,0,255) if delta<0 else (255,0,0)
                assert frame.getpixel((x,20))[:3] == expected
                if delta:
                    assert frame.getpixel((x,4*i+1))[:3] == (255,255,255)


def test_preview_flags_identical_samples_without_rejecting_holds(tmp_path):
    frames = ('--frames', '0', '5', '9')
    project(tmp_path, 'i = 0;')
    result = draw(tmp_path, 'hold', *frames)
    assert '预览帧完全相同' in result.stderr
    assert (tmp_path / 'hold/review-01.jpg').is_file()
    assert '预览帧完全相同' not in draw(tmp_path, 'single', '--frames', '0').stderr

    project(tmp_path)
    assert '预览帧完全相同' not in draw(tmp_path, 'move', *frames).stderr
