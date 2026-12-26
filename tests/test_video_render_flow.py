"""End-to-end checks for the director's one-command drawing and audio path."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest

from tests.skill_bundles import requires_bundle


SCRIPTS = Path(__file__).parents[1] / 'box_agent/skills/hyperframes-video-director/scripts'
PYTHON = os.getenv('BOX_AGENT_TEST_PYTHON')
pytestmark = [
    pytest.mark.skipif(not (PYTHON and shutil.which('ffmpeg') and shutil.which('ffprobe')),
        reason='requires the managed browser, Python and FFmpeg'),
    requires_bundle("hyperframes-video-director")
]


def command(root, name, *extra, success=True):
    out = root / f'{name}.mp4'
    result = subprocess.run([PYTHON, str(SCRIPTS / 'render.py'), root, '--scene', 'shot.json',
                             '--video', out, '--contact', root / f'{name}.png', '--fps', '12',
                             '--duration', '1', '--size', '320', '180', *extra],
                            capture_output=True, text=True, timeout=60)
    assert (result.returncode == 0) is success, result.stdout + result.stderr
    return out


def mix(root, duration=1):
    wav = root / 'mix.wav'
    subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', f'sine=d={duration}:r=48000', wav],
                   check=True)
    return wav


def project(root):
    (root / 'shot.json').write_text('{"script":"scene.js","width":320,"height":180,"duration":1,"fps":12}')
    (root / 'scene.js').write_text("""async ({canvas}) => {
        const ctx=canvas.getContext('2d');
        return t=>{ctx.fillStyle='#132749';ctx.fillRect(0,0,320,180);
                   ctx.fillStyle='#ffcca8';ctx.fillRect(t*240,60,48,40)};
    }""")


def video_hash(path):
    return subprocess.check_output(['ffmpeg','-v','error','-i',path,'-map','0:v:0','-c:v','copy',
                                    '-f','hash','-'])


def test_edit_audio_without_running_a_second_draw_or_reencoding_picture(tmp_path):
    project(tmp_path)
    wav = mix(tmp_path)
    first = command(tmp_path, 'original', '--expect-motion', '0', '1')
    # A second execution of the drawing code must fail, but reuse should succeed.
    (tmp_path / 'scene.js').write_text("async () => {throw Error('unexpected render')}")
    second = command(tmp_path, '音频', '--reuse-video', first, '--mix', wav, '--expect-motion', '0', '1')
    assert video_hash(first) == video_hash(second)
    assert subprocess.check_output(['ffprobe','-v','error','-select_streams','a:0',
                                    '-show_entries','stream=codec_name','-of','csv=p=0',second]).strip()==b'aac'
    assert (tmp_path / '音频.png').stat().st_size > 0


def test_drawing_with_a_finished_mix_only_publishes_a_new_movie(tmp_path):
    project(tmp_path)
    wav = mix(tmp_path)
    out = command(tmp_path, 'film', '--mix', wav)
    original = out.read_bytes()
    (tmp_path / 'film.png').rename(tmp_path / 'saved.png')
    command(tmp_path, 'film', '--mix', wav, success=False)
    assert out.read_bytes() == original
    command(tmp_path, 'film', '--check-only', '--require-audio')
    assert out.read_bytes() == original


def test_wrong_duration_mix_preserves_previously_rendered_input(tmp_path):
    project(tmp_path)
    first = command(tmp_path, 'base')
    original = first.read_bytes()
    second = command(tmp_path, 'mismatch', '--reuse-video', first, '--mix', mix(tmp_path, .25), success=False)
    assert not second.exists() and first.read_bytes() == original


def test_silent_export_next_to_project_and_failed_render_leave_no_partial_result(tmp_path):
    root = tmp_path / 'film'
    root.mkdir()
    project(root)
    out = command(root, '../silent', '--silent')
    assert out.is_file() and (tmp_path / 'silent.png').is_file()
    (root / 'scene.js').write_text("async () => {throw Error('bad scene')}")
    failed = command(root, '../bad', '--silent', success=False)
    assert not failed.exists()


def test_scene_contract_and_review_reuse_without_probe_scripts(tmp_path):
    from PIL import Image

    project(tmp_path)
    wav = mix(tmp_path)

    def run(name, *options, movie=None, expected=0):
        result = subprocess.run(
            [PYTHON, str(SCRIPTS / "render.py"), tmp_path, "--scene", "shot.json",
             "--video", tmp_path / f"{movie or name}.mp4", "--contact", tmp_path / f"{name}.png",
             "--review-at", "0.5", "--expect-motion", "0", "1", *options],
            capture_output=True, text=True, timeout=60,
        )
        assert result.returncode == expected, result.stdout + result.stderr
        if name == "base":
            assert "picture.mp4" in result.stderr
        return json.loads(result.stdout)[-1]

    original = run("base", "--silent")
    assert original["fps"] == 12 and original["size"] == [320, 180] and original["duration"] == 1
    assert {5, 6, 7} <= set(original["contact_frames"])
    sheet = tmp_path / "base.png"
    assert hashlib.sha256(sheet.read_bytes()).hexdigest() == original["contact_id"]
    with Image.open(sheet) as image:
        assert image.height == (180 + 22) * 3
        assert image.crop((0, 180, 320, 202)).convert("L").getextrema()[1] > 160
    reviewed = run("mixed", "--mix", wav, "--reuse-video", tmp_path / "base.mp4")
    assert reviewed["contact_id"] == original["contact_id"]
    assert reviewed["audio_alignment"]["status"] == "inconclusive"  # periodic test tone
    assert reviewed["visual_review"] == "required" and reviewed["motion"][0]["moving"]
    assert set(original["verification"]["passed"]) >= {"size", "fps", "duration", "sampled_frame_difference"}
    assert "audio_decode" not in original["verification"]["passed"]
    assert {"mix_alignment", "visual_motion", "audio_sync"} <= set(reviewed["verification"]["needs_review"])
    assert "mix_alignment" not in reviewed["verification"]["passed"]

    # An unchanged contact must not suppress independent checks.
    wrong = run("wrong", "--check-only", "--size", "160", "90", movie="base", expected=1)
    assert "unexpected frame size" in wrong["issues"]
    assert "size" not in wrong["verification"]["passed"]
    assert "unexpected frame size" in wrong["verification"]["failed"]
    (tmp_path / "shot.json").write_text('{"width":640,"height":360,"duration":2,"fps":24}')
    mismatch = run("mismatch", "--check-only", movie="base", expected=1)
    assert {"unexpected frame size", "unexpected frame rate", "unexpected duration"} <= set(mismatch["issues"])
    (tmp_path / "shot.json").write_text('{"script":"scene.js","width":320,"height":180,"duration":1,"fps":12}')
    source = tmp_path / "scene.js"
    source.write_text(source.read_text().replace("#ffcca8", "#fc2929"))
    changed = run("changed", "--silent")
    assert changed["contact_id"] != original["contact_id"]


def test_render_log_keeps_diagnostics_and_a_failed_render_returns_the_error(tmp_path):
    project(tmp_path)
    log = tmp_path / "render.log"
    command(tmp_path, "one", "--render-log", log)
    original = log.read_bytes()
    assert b"picture.mp4" in original
    failed = command(tmp_path, "two", "--render-log", log, success=False)
    assert not failed.exists() and log.read_bytes() == original

    (tmp_path / "scene.js").write_text("async () => {throw Error('bad scene')}")
    result = subprocess.run(
        [PYTHON, SCRIPTS / "render.py", tmp_path, "--scene", "shot.json", "--video", failed,
         "--contact", tmp_path / "failed.png", "--render-log", tmp_path / "failed.log"],
        capture_output=True, text=True, timeout=60,
    )
    assert result.returncode and not failed.exists()
    assert "bad scene" in result.stderr and "bad scene" in (tmp_path / "failed.log").read_text()


def test_export_report_reuses_probe_and_keeps_visual_and_failure_checks(tmp_path):
    project(tmp_path)
    report = tmp_path / 'report.json'
    track = mix(tmp_path)
    movie = command(tmp_path, 'full', '--mix', track, '--report', report,
                    '--expect-motion', '0', '1', '--review-at', '0.5')
    row, = json.loads(report.read_text())
    assert not row['issues'] and row['visual_review'] == 'required'
    assert row['frames'] == 12 and row['pix_fmt'] == 'yuv420p'
    assert row['bytes'] == movie.stat().st_size
    assert row['audio_stream'] == {'codec_name': 'aac', 'sample_rate': '48000', 'channels': 1}
    assert row['motion'][0]['moving'] and {5, 6, 7} <= set(row['contact_frames'])
    original = report.read_bytes()
    command(tmp_path, 'again', '--report', report, success=False)
    assert report.read_bytes() == original and not (tmp_path / 'again.mp4').exists()
    failed = tmp_path / 'failed.json'
    command(tmp_path, 'bad', '--report', failed, '--codec', 'vp9', success=False)
    assert 'unexpected codec' in json.loads(failed.read_text())[0]['issues']


def sound_project(root, sound, time=0.5):
    """Flash the picture at the same named event that plays the sound."""
    project(root)
    (root / 'shot.json').write_text(json.dumps({
        'script': 'scene.js', 'width': 320, 'height': 180, 'duration': 1, 'fps': 12,
        'events': [{'id': 'hit', 'time': time, 'sound': 'hit', 'hz': 200}], **sound}))
    (root / 'scene.js').write_text("""({canvas, event}) => {
        const ctx = canvas.getContext('2d'), hit = event('hit');
        return t => { ctx.fillStyle = t < hit ? '#000' : '#fff'; ctx.fillRect(0, 0, 320, 180); };
    }""")


def first_sound(movie):
    raw = subprocess.check_output(['ffmpeg', '-v', 'error', '-i', movie, '-f', 's16le', '-ac', '1',
                                   '-ar', '48000', '-'])
    samples = memoryview(raw).cast('h')
    level = max(map(abs, samples))
    return next(i for i, value in enumerate(samples) if abs(value) > level / 5) / 48000


def export(root, name, *extra, success=True):
    report = root / f'{name}.json'
    movie = command(root, name, '--report', report, *extra, success=success)
    return movie, json.loads(report.read_text())[0] if report.exists() else None


def test_scene_event_drives_both_picture_and_sound(tmp_path):
    from PIL import Image

    sound_project(tmp_path, {})
    movie, row = export(tmp_path, 'film')
    assert not row['issues'] and row['audio_stream']['codec_name'] == 'aac'
    assert abs(first_sound(movie) - 0.5) < 0.03
    # The contact sheet brackets the sound: black before the event, white from it.
    frames = row['contact_frames']
    assert {5, 6, 7} <= set(frames) and 'audio_alignment' not in row
    with Image.open(tmp_path / 'film.png') as sheet:
        columns, cell = row['contact_columns'], (sheet.width // row['contact_columns'], 202)
        def brightness(frame):
            at = frames.index(frame)
            return sheet.convert('L').getpixel((at % columns * cell[0] + 160, at // columns * cell[1] + 90))
        assert brightness(5) < 40 and brightness(6) > 200

    # A sound-only change keeps the picture stream and the first film.
    (tmp_path / 'scene.js').write_text("async () => {throw Error('unexpected render')}")
    wav = mix(tmp_path)
    (tmp_path / 'shot.json').write_text((tmp_path / 'shot.json').read_text()[:-1]
                                        + ', "audio": [{"file": "mix.wav", "db": -30}]}')
    second, row = export(tmp_path, 'louder', '--reuse-video', movie)
    assert wav.is_file() and not row['issues'] and video_hash(second) == video_hash(movie)
    silent = command(tmp_path, 'nothing', '--reuse-video', movie, '--silent', success=False)
    assert not silent.exists()


def test_scene_sound_can_be_replaced_or_removed(tmp_path):
    sound_project(tmp_path, {})
    _, row = export(tmp_path, 'silent', '--silent')
    assert not row['audio'] and not row['issues']
    _, row = export(tmp_path, 'mixed', '--mix', mix(tmp_path))
    assert 'audio_alignment' in row and not row['issues']
    _, row = export(tmp_path, 'chosen', '--review-at', '0.25')
    assert {2, 3, 4} <= set(row['contact_frames']) and 7 not in row['contact_frames']


def test_missing_sound_file_fails_before_drawing_and_names_the_file(tmp_path):
    sound_project(tmp_path, {'audio': [{'file': 'media/none.wav'}]})
    result = subprocess.run([PYTHON, SCRIPTS / 'render.py', tmp_path, '--scene', 'shot.json',
                             '--video', tmp_path / 'a.mp4', '--contact', tmp_path / 'a.png'],
                            capture_output=True, text=True, timeout=60)
    assert result.returncode and 'media/none.wav' in result.stderr and 'picture.mp4' not in result.stderr
    assert not (tmp_path / 'a.mp4').exists()


def test_relative_outputs_are_reported_with_full_paths(tmp_path):
    project(tmp_path)
    result = subprocess.run([PYTHON, str(SCRIPTS / 'render.py'), '.', '--scene', 'shot.json',
                             '--video', 'final.mp4', '--contact', 'review.png'],
                            cwd=tmp_path, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr
    root = tmp_path.resolve()
    assert json.loads(result.stdout)[0]['contact'] == str(root / 'review.png')
    assert f'成片 {root / "final.mp4"}' in result.stderr and f'拼图 {root / "review.png"}' in result.stderr


def test_director_flags_unchanged_export_but_allows_intentional_still(tmp_path):
    project(tmp_path)
    (tmp_path / 'scene.js').write_text('() => () => {}')
    movie, row = export(tmp_path, 'frozen', success=False)
    assert movie.exists() and not row['motion'][0]['moving']
    assert any('change' in issue for issue in row['issues'])
    _, row = export(tmp_path, 'still', '--allow-still')
    assert not row['issues'] and row['warnings']
    _, row = export(tmp_path, 'must-move', '--allow-still', '--expect-motion', '0', '1', success=False)
    assert 'motion' in row['issues'][0]


def test_contact_includes_each_distinct_hit_and_prioritises_marked_events(tmp_path):
    project(tmp_path)
    path = tmp_path / 'shot.json'
    scene = json.loads(path.read_text())
    scene.update(duration=6, events=[{'time': n / 12, 'sound': 'tick'} for n in (4, 13, 23, 40, 49, 58, 66)])
    path.write_text(json.dumps(scene))
    def check(name, *extra):
        result = subprocess.run([PYTHON, SCRIPTS / 'render.py', tmp_path, '--scene', path.name,
                                 '--video', tmp_path / 'film.mp4', '--contact', tmp_path / f'{name}.png',
                                 *extra], capture_output=True, text=True, timeout=60)
        assert result.returncode == 0, result.stdout + result.stderr
        return set(json.loads(result.stdout)[0]['contact_frames']), result.stderr
    frames, _ = check('all')
    for event in scene['events']:
        frame = round(event['time'] * 12)
        assert {frame - 1, frame, frame + 1} <= frames
    scene['events'] = [{'time': i / 12, 'sound': 'tick'} for i in range(2, 63, 4)]
    scene['events'].append({'id': 'essential', 'time': 68 / 12, 'review': True})
    path.write_text(json.dumps(scene))
    stem = mix(tmp_path, duration=6)
    frames, log = check('dense', '--check-only', '--audio-cue', '1', stem)
    assert {11, 12, 13, 67, 68, 69} <= frames and '--review-at' in log
    assert len(frames) <= 5 + 3 * 12

    # A file cue should be visible too. The explicit opt-out belongs to the event only.
    scene.update(events=[{'time': 1, 'sound': 'hit', 'review': False}],
                 audio=[{'file': 'mix.wav', 'time': 2}])
    path.write_text(json.dumps(scene))
    frames, _ = check('file', '--check-only')
    assert {23, 24, 25} <= frames and 12 not in frames


def test_checker_failure_does_not_advertise_nonexistent_contact(tmp_path):
    project(tmp_path)
    movie = command(tmp_path, 'first')
    result = subprocess.run([PYTHON, SCRIPTS / 'render.py', tmp_path, '--scene', 'shot.json',
                             '--check-only', '--video', movie, '--contact', tmp_path / 'bad.png',
                             '--contact-samples', '4'], capture_output=True, text=True, timeout=60)
    assert result.returncode == 2 and '--contact-samples' in result.stderr
    assert not (tmp_path / 'bad.png').exists() and '拼图 ' not in result.stderr


def test_direct_export_reviews_contact_pixels_without_a_preview(tmp_path):
    project(tmp_path)
    (tmp_path / 'scene.js').write_text("""async ({canvas,contact}) => {
        const c=canvas.getContext('2d'), fx=await contact(c)
        return (t,i) => {
            const x=35+i*20
            c.fillStyle='#112233'; c.fillRect(0,0,320,180)
            if (i<4) fx.surface([[x-20,120],[x+20,120]],()=>{
                c.fillStyle='orange'; c.fillRect(x-20,70,40,70)
            })
        }
    }""")
    report = tmp_path / 'report.json'
    command(tmp_path, 'movie', '--silent', '--report', report)
    row = json.loads(report.read_text())[0]
    assert not row['issues']
    assert row['contact_id'] == hashlib.sha256((tmp_path / 'movie.png').read_bytes()).hexdigest()
    details = row['detail_frames']
    assert len({d[0] for d in details}) == len(details) == 3
    for frame,x,y,w,h in details:
        assert x < 35+frame*20 < x+w and y < 120 < y+h
    assert not list(tmp_path.rglob('*.regions.json'))


def test_detail_follows_support_on_wide_surface_at_marked_event(tmp_path):
    project(tmp_path)
    scene = json.loads((tmp_path / 'shot.json').read_text())
    scene['events'] = [{'id': 'touch', 'time': 1/3, 'review': True}]
    (tmp_path / 'shot.json').write_text(json.dumps(scene))
    (tmp_path / 'scene.js').write_text("""async ({canvas,contact}) => {
        const c=canvas.getContext('2d'), fx=await contact(c)
        return (t,i) => {
            const x=35+i*20
            c.fillStyle='#223344'; c.fillRect(0,0,320,180)
            fx.shadow(x,120,22,5)
            fx.surface(120,()=>{
                c.fillStyle='orange'; c.fillRect(x-20,70-3*Math.abs(i-4),40,50)
            })
        }
    }""")
    report = tmp_path / 'report.json'
    command(tmp_path, 'movie', '--silent', '--report', report)
    details = json.loads(report.read_text())[0]['detail_frames']
    assert [d[0] for d in details] == [3,4,5]
    for frame,x,y,w,h in details:
        assert w < 160 and x < 35+frame*20 < x+w and y < 120 < y+h


def test_overlap_keeps_cut_overview_but_uses_unobstructed_contact_frames(tmp_path):
    project(tmp_path)
    path = tmp_path / 'shot.json'
    scene = json.loads(path.read_text())
    scene['events'] = [{'id': 'cross', 'time': .5, 'review': True}]
    path.write_text(json.dumps(scene))
    (tmp_path/'scene.js').write_text("""async ({canvas,contact,continuity,event})=>{
        const c=canvas.getContext('2d'), fx=await contact(c), {cut}=await continuity(c)
        const shot=color=>t=>{
          c.fillStyle=color; c.fillRect(0,0,320,180)
          fx.shadow(80+t*160,120,20,6)
        }
        return t=>cut(t,event('cross'),shot('#abbbaa'),shot('#8899aa'),{
          duration:.5,
          mask:p=>{const m=new Path2D(); m.rect(0,0,320*p,180); return m},
          front:p=>{c.fillStyle='navy'; c.fillRect(320*p-40,0,80,180)}
        })
    }""")
    report = tmp_path / 'report.json'
    command(tmp_path, 'movie', '--silent', '--report', report)
    row = json.loads(report.read_text())[0]
    assert {5,6,7} <= set(row['contact_frames'])
    assert all(i <= 3 or i >= 9 for i,*_ in row['detail_frames'])
