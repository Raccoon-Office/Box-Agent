"""Verify review summaries against real clips, including a rejected timeline."""
import json
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from tests.skill_bundles import requires_bundle

pytestmark = requires_bundle("hyperframes-video-director")


VERIFY = Path(__file__).parents[1] / 'box_agent/skills/hyperframes-video-director/scripts/verify.py'


@pytest.mark.skipif(not (shutil.which('ffmpeg') and shutil.which('ffprobe')), reason='requires FFmpeg')
def test_timeline_checks_are_not_a_visual_or_audio_sync_verdict(tmp_path):
    movie = tmp_path / 'test.mp4'
    subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'testsrc2=s=160x90:r=12:d=1',
                    '-f', 'lavfi', '-i', 'sine=d=1:r=48000', '-ac', '2',
                    '-c:v', 'libx264', '-c:a', 'aac', movie], check=True, timeout=15)
    timeline = tmp_path / 'timeline.json'
    for width in (160, 320):
        out = tmp_path / str(width)
        timeline.write_text(json.dumps(dict(width=width, height=90, fps=12, shots=[dict(duration=1)])))
        run = subprocess.run([sys.executable, VERIFY, movie, '--timeline', timeline, '--out', out],
                             capture_output=True, text=True, timeout=20)
        assert (run.returncode == 0) == (width == 160), run.stdout + run.stderr
        report = json.loads((out / 'review.json').read_text(encoding='utf-8'))
        checks = report['verification']
        assert {'video_decode', 'audio_decode'} <= set(checks['passed'])
        assert {'visual_motion', 'listening', 'audio_sync'} <= set(checks['needs_review'])
        assert 'timeline_specs' in checks['passed' if width == 160 else 'failed']
        assert bool(checks['failed']) == bool(report['errors']) == (width != 160)


@pytest.mark.skipif(not (shutil.which('ffmpeg') and shutil.which('ffprobe')), reason='requires FFmpeg')
@pytest.mark.parametrize('filters', [('-af', 'aselect=0'), ('-vf', 'select=0')])
def test_unpopulated_stream_is_not_a_successful_check(tmp_path, filters):
    movie = tmp_path / 'empty.mp4'
    subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'testsrc2=s=160x90:r=12:d=1',
                    '-f', 'lavfi', '-i', 'sine=d=1:r=48000', '-c:v', 'libx264', '-c:a', 'aac',
                    '-movflags', '+empty_moov+frag_keyframe', *filters, movie], check=True, timeout=15)
    run = subprocess.run([sys.executable, VERIFY, movie], capture_output=True, text=True, timeout=15)
    assert run.returncode and '成片检查失败' in run.stderr and 'Traceback' not in run.stderr
    if (tmp_path / 'review.json').exists():
        report = json.loads((tmp_path / 'review.json').read_text(encoding='utf-8'))
        assert report['status'] == 'repair' and report['verification']['failed']


@pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="requires FFmpeg")
@pytest.mark.parametrize("picture_start, sound_start, trim", [
    (0, .5, 0), (0, .5, .25), (0, .5, .75), (.5, 0, .25), (0, 0, .25),
])
def test_edit_preserves_source_clock_across_cuts(tmp_path, picture_start, sound_start, trim):
    # Flash and beep at 1 s in the original, regardless of which stream starts first.
    # A second early beep checks that seeking before the first picture keeps the leading audio.
    picture = (f"color=black:s=160x90:r=20:d={2-picture_start},"
               f"drawbox=color=white:t=fill:enable='eq(n,{(1-picture_start)*20})'")
    beep = f"between(t,{1-sound_start},{1.05-sound_start})"
    if picture_start:
        beep += "+between(t,0.30,0.35)"
    beep += f"+between(t,{1.85-sound_start},{1.90-sound_start})"
    sound = f"aevalsrc='0.5*sin(2*PI*1000*t)*({beep})':s=48000:d={2-sound_start}"
    src = tmp_path / "clip.mov"
    subprocess.run(["ffmpeg", "-v", "error", "-itsoffset", str(picture_start), "-f", "lavfi", "-i", picture,
                    "-itsoffset", str(sound_start), "-f", "lavfi", "-i", sound, "-vsync", "0",
                    "-c:v", "libx264", "-c:a", "pcm_s16le", src], check=True, timeout=15)
    tail = {"file": src.name, "duration": 0.25, "in": 1.75}
    shot = {"file": src.name, "duration": 1.25, "in": trim}
    # Original sound, muted picture with detached voice, then mute with no replacement.
    muted = {**shot, "mute": True}
    # The last 250 ms must still be available, even when one stream starts late.
    timeline = {"width": 160, "height": 90, "fps": 20, "shots": [shot, muted, muted, {**tail, "mute": True}],
                "audio": [{**shot, "role": "voice", "start": 1.25}, {**tail, "start": 3.75}]}
    (tmp_path / "timeline.json").write_text(json.dumps(timeline))
    subprocess.run([sys.executable, VERIFY.with_name("produce.py"), tmp_path,
                    "--out", tmp_path / "edit"], check=True, timeout=30)
    decode = ["ffmpeg", "-v", "error", "-i", tmp_path / "edit/video.mp4"]
    frames = subprocess.check_output([*decode, "-vf", "scale=1:1", "-pix_fmt", "gray", "-f", "rawvideo", "-"],
                                     timeout=15)
    samples = subprocess.check_output([*decode, "-ac", "1", "-ar", "48000", "-f", "u8", "-"], timeout=15)
    flash = round((1-trim)*20)
    assert len(frames) == 80
    assert [i for i, level in enumerate(frames) if level > 180] == [flash, flash+25, flash+50]
    # Each 20 fps frame contains 2400 samples. Ignore AAC ringing at both edges.
    audible = [i for i in range(80) if max(samples[i*2400+120:(i+1)*2400-120]) > 145]
    # The first two shots repeat the same audio. The tail beep is 100 ms into the last shot.
    events = [1, 1.85] + ([.30] if picture_start else [])
    indices = [round((t-trim)*20) for t in events if trim <= t < trim+1.25]
    expected = [base+i for base in (0, 25) for i in indices] + [75+2]
    assert audible == sorted(expected)


@pytest.mark.skipif(not (shutil.which('ffmpeg') and shutil.which('ffprobe')), reason='requires FFmpeg')
def test_review_reports_sound_after_silence_without_counting_audio_eof(tmp_path):
    movie = tmp_path / 'cues.mp4'
    sound = "aevalsrc='0.5*sin(2*PI*900*t)*(between(t,.35,.41)+between(t,.77,.82))':s=48000:d=1"
    subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'testsrc2=s=160x90:r=20:d=1',
                    '-f', 'lavfi', '-i', sound, '-c:v', 'libx264', '-c:a', 'aac', movie],
                   check=True, timeout=15)
    subprocess.run([sys.executable, VERIFY, movie], check=True, timeout=20)
    report = json.loads((tmp_path / 'review.json').read_text(encoding='utf-8'))
    assert report['soundAfterSilence'] == pytest.approx([.35, .77], abs=.005)
    assert 'audio_sync' in report['verification']['needs_review']


@pytest.mark.skipif(not (shutil.which('ffmpeg') and shutil.which('ffprobe')), reason='requires FFmpeg')
def test_edit_warns_on_clipped_overlay_strokes_but_accepts_full_width_bars(tmp_path):
    from PIL import Image, ImageDraw
    # A full-width band, with fully transparent (but nonzero RGB) pixels above it.
    band = Image.new('RGBA', (160, 90))
    draw = ImageDraw.Draw(band)
    draw.rectangle((0, 68, 159, 89), fill='#132029')
    for x in range(20, 80, 4):
        draw.line((x, 0, x, 1), fill=(255, 255, 255, 0))
    band.save(tmp_path / 'band.png')
    for x in range(20, 80, 4):
        draw.rectangle((x, 72, x+1, 95), fill='white')
    band.save(tmp_path / 'clipped.png')
    for angle in (90, 180, 270):
        band.rotate(angle, expand=True).resize((160, 90)).save(tmp_path / f'{angle}.png')
    subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'testsrc2=s=160x90:r=12:d=1',
                    '-c:v', 'libx264', tmp_path / 'test.mp4'], check=True, timeout=15)
    names = ['band.png', 'clipped.png', '90.png', '180.png', '270.png']
    overlays = [{'file': name, 'start': i/6, 'duration': 1/6} for i, name in enumerate(names)]
    edit = dict(width=160, height=90, fps=12, shots=[dict(file='test.mp4', duration=1)], overlays=overlays)
    (tmp_path / 'timeline.json').write_text(json.dumps(edit))
    out = tmp_path / 'out'
    subprocess.run([sys.executable, VERIFY.with_name('produce.py'), tmp_path, '--out', out],
                   check=True, timeout=25)
    report = json.loads((out / 'review.json').read_text(encoding='utf-8'))
    assert not report['errors'] and not report['verification']['failed']
    notes = [s for s in report['warnings'] if '叠加层' in s]
    assert len(notes) == 4
    for i, side in enumerate('下右上左', 2):
        assert any(f'第 {i} 个叠加层的{side}边缘' in s for s in notes)
    assert 'warnings' in report['verification']['needs_review']
