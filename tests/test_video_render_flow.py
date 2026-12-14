"""End-to-end checks for the director's one-command drawing and audio path."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest


SCRIPTS = Path(__file__).parents[1] / 'box_agent/skills/hyperframes-video-director/scripts'
PYTHON = os.getenv('BOX_AGENT_TEST_PYTHON')
pytestmark = pytest.mark.skipif(not (PYTHON and shutil.which('ffmpeg') and shutil.which('ffprobe')),
                                reason='requires the managed browser, Python and FFmpeg')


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

    # An unchanged contact must not suppress independent checks.
    wrong = run("wrong", "--check-only", "--size", "160", "90", movie="base", expected=1)
    assert "unexpected frame size" in wrong["issues"]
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
