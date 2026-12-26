"""Check contact geometry on actual frames in the offline Canvas renderer."""
import os
from pathlib import Path
import subprocess
import sys
from zipfile import ZipFile

from PIL import Image
import pytest

from tests.skill_bundles import requires_bundle


SCRIPTS = Path(__file__).parents[1] / 'box_agent/skills/hyperframes-video-director/scripts'
PYTHON = os.getenv('BOX_AGENT_TEST_PYTHON')
pytestmark = [
    pytest.mark.skipif(not PYTHON, reason='requires managed Python and Chromium'),
    requires_bundle("hyperframes-video-director")
]


def project(root, body):
    (root / 'scene.json').write_text('{"script":"shot.js","width":160,"height":120,"fps":10,"duration":2}')
    (root / 'shot.js').write_text("""async ({canvas, contact}) => {
        const c = canvas.getContext('2d'), fx = await contact(c);
        return (t, i) => {
            c.setTransform(1,0,0,1,0,0);
            c.fillStyle = '#000'; c.fillRect(0,0,160,120);
            """ + body + """
        };
    }""")


def render(root, out, *frames):
    cmd = [PYTHON, SCRIPTS / 'draw.py', root, '--scene', 'scene.json', '--out', out, '--frames']
    result = subprocess.run([*cmd, *map(str, frames)], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    return root / out


def test_surface_clips_at_contact_and_reflects_below_each_segment(tmp_path):
    project(tmp_path, """
        c.translate(10, 4);
        fx.surface([[0,50],[60,50],[100,70]], () => {
            c.fillStyle = 'red'; c.fillRect(0, 20, 100, 65);
            c.fillStyle = 'lime'; c.fillRect(0, 30, 100, 6);
        }, {reflection:.5, stretch:.5});
        c.fillStyle = 'blue'; c.fillRect(0, 98, 10, 6);
    """)
    folder = render(tmp_path, 'check', 0)
    with Image.open(folder / 'frame-00000.png') as im:
        pixels = im.convert('RGB')
        assert pixels.getpixel((40, 36)) == (0, 255, 0)
        # Same mark above a level surface and an inclined one. The inverted
        # copy begins at each local edge, not at the sprite's bounding box.
        assert pixels.getpixel((40, 62))[1] in (127, 128)
        assert pixels.getpixel((90, 77))[1] in (127, 128)
        assert pixels.getpixel((40, 77)) == (0, 0, 0)
        assert pixels.getpixel((14, 104)) == (0, 0, 255)


def test_past_positions_follow_the_surface_not_the_emitter_across_seeks(tmp_path):
    project(tmp_path, """
        c.translate(10*t, 0);
        fx.trail(t, {start:.2, end:.6, step:.2, life:.7, at:s=>[100*s,40]}, (x,y,age) => {
            c.fillStyle = 'white'; c.fillRect(x-2,y-2,4,4);
        });
    """)
    seq = render(tmp_path, 'seq', 10, 1, 6, 14)
    single = render(tmp_path, 'single', 6)
    assert (single / 'frame-00006.png').read_bytes() == (seq / 'frame-00006.png').read_bytes()
    for n, visible in [(1, set()), (6, {20,40,60}), (10, {40,60}), (14, set())]:
        with Image.open(seq / f'frame-{n:05}.png') as im:
            assert {x for x in (20,40,60,80,100) if im.getpixel((x+n,40))[0]} == visible


def test_foreground_masks_effects_and_rebuilt_project_keeps_contact_tools(tmp_path):
    project(tmp_path, """
        const post = new Path2D(); post.rect(65,0,20,120);
        fx.behind(post, () => {
            fx.surface(50, () => { c.fillStyle='red'; c.fillRect(50,20,50,70); });
            fx.ripple(75,60,t-.2,{life:.5, radius:48, color:'white'});
        });
        fx.shadow(20,99,14,6,{color:'white', opacity:.7});
    """)
    archive = tmp_path / 'source.zip'
    subprocess.run([sys.executable, SCRIPTS / 'package.py', tmp_path, '--scene', 'scene.json',
                    '--out', archive], check=True, capture_output=True)
    with ZipFile(archive) as z:
        z.extractall(tmp_path / 'fresh')
    folder = render(tmp_path / 'fresh', 'check', 0, 5, 9)
    for n in (0, 5, 9):
        with Image.open(folder / f'frame-{n:05}.png') as im:
            rgb = im.convert('RGB')
            assert rgb.getpixel((55, 35)) == (255, 0, 0)
            assert not rgb.crop((66,0,84,120)).getbbox()
            assert bool(rgb.crop((20,51,140,90)).getbbox()) == (n == 5)
            assert 90 < rgb.getpixel((20,99))[0] < 200


def test_overlapping_occluders_and_expiry_at_fractional_steps(tmp_path):
    project(tmp_path, """
        const a = new Path2D(), b = new Path2D();
        a.rect(10,0,40,20); b.rect(30,0,40,20);
        fx.behind([a,b], () => { c.fillStyle='white'; c.fillRect(0,0,100,20); });
        fx.trail(t, {step:.1, life:.1, at:s=>[100*s,40]}, (x,y) => {
            c.fillStyle = 'white'; c.fillRect(x-2,y-2,4,4);
        });
    """)
    out = render(tmp_path, 'check', 3)
    with Image.open(out / 'frame-00003.png') as im:
        rgb = im.convert('RGB')
        assert not rgb.crop((11,0,69,20)).getbbox()
        assert rgb.getpixel((75,10))[0] == rgb.getpixel((30,40))[0] == 255
        assert rgb.getpixel((20,40))[0] == 0


def test_disturbance_moves_only_reflected_light_and_repeats_on_seek(tmp_path):
    project(tmp_path, """
        c.translate(150,0); c.scale(-1,1);
        fx.surface([[15,50],[110,50]], () => {
            c.fillStyle = '#ffd4a2'; c.fillRect(46,15,20,36);
        }, {reflection:.8, waves:{depth:40, strength:8, time:t}});
    """)
    out = render(tmp_path, 'test', 0, 6, 9)
    with Image.open(out / 'frame-00000.png') as first, Image.open(out / 'frame-00009.png') as last:
        assert first.crop((0,0,160,50)).tobytes() == last.crop((0,0,160,50)).tobytes()
        assert first.crop((0,51,160,90)).tobytes() != last.crop((0,51,160,90)).tobytes()
        assert not last.convert('RGB').crop((0,90,160,120)).getbbox()
    check = render(tmp_path, 'again', 9)
    assert (check / 'frame-00009.png').read_bytes() == (out / 'frame-00009.png').read_bytes()


def test_transfer_only_marks_supported_intervals_and_reports_bad_inputs(tmp_path):
    project(tmp_path, """
        const bad = [
          () => fx.surface([[14,5],[12,6]], () => {}),
          () => fx.surface(25, () => {}, {stretch:0}),
          () => fx.surface(25, () => {}, {waves:{depth:10}}),
          () => fx.trail(t, {step:0, life:1}, () => {}),
          () => fx.trail(t, {step:Number.MIN_VALUE, life:1}, () => {}),
          () => fx.trail(t, {step:.1, life:1, at:s=>[NaN,0]}, () => {})
        ];
        for (const call of bad) {
            try { call(); } catch (e) { if (e instanceof TypeError) throw e; continue; }
            throw Error("invalid geometry went unnoticed");
        }
        fx.trail(t, {step:.1, life:1, at:s=>s>.15 && s<.35 ? null : [10+100*s,70]},
            (x,y) => { c.fillStyle='red'; c.fillRect(x,y,4,4); });
    """)
    out = render(tmp_path, 'steps', 4)
    with Image.open(out / 'frame-00004.png') as im:
        assert [im.getpixel((x,71))[0] for x in (11,21,31,41,51)] == [255,255,0,0,255]
