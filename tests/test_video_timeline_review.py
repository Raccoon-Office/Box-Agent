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
