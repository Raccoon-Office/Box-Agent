"""Verify the optional Blender boundary with controlled discovery and actual MP4 encoding."""
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess

from PIL import Image
import pytest

from tests.skill_bundles import requires_bundle

pytestmark = requires_bundle("hyperframes-video-director")


SCRIPTS = Path(__file__).parents[1] / 'box_agent/skills/hyperframes-video-director/scripts'


@pytest.fixture
def blender(monkeypatch):
    monkeypatch.syspath_prepend(str(SCRIPTS))
    spec = importlib.util.spec_from_file_location('blender_render', SCRIPTS / 'blender_render.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def scene(tmp_path):
    project = tmp_path / '设计 空间'
    (project / 'media').mkdir(parents=True)
    (project / 'media/模型 A.blend').write_bytes(b'test scene')
    return project


def args(scene):
    return ['render', str(scene), '--blend', 'media/模型 A.blend', '--start', '7', '--end', '9',
            '--fps', '24', '--out', 'shots/片段 一.mp4']


def test_ignores_relative_search_paths_and_project_executables(blender, scene, monkeypatch):
    monkeypatch.chdir(scene.parent)
    rogue = scene / ('blender.exe' if os.name == 'nt' else 'blender')
    rogue.touch(mode=0o755)
    monkeypatch.setenv('PATH', os.pathsep.join(['', '.', scene.name, str(scene)]))
    assert rogue not in list(blender.candidates())


def test_absolute_path_is_discoverable_from_a_desktop_launcher(blender, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path.anchor)
    binary = tmp_path / ('blender.exe' if os.name == 'nt' else 'blender')
    binary.touch(mode=0o755)
    monkeypatch.setenv('PATH', str(tmp_path))
    assert binary in list(blender.candidates())


def test_missing_blender_does_not_start_processes_or_create_outputs(blender, scene, monkeypatch, capsys):
    monkeypatch.setattr(blender, 'candidates', lambda: [])
    monkeypatch.setattr(subprocess, 'run', lambda *a, **kw: pytest.fail('unexpected process'))
    assert blender.main(['probe']) == 0
    assert json.loads(capsys.readouterr().out) == {'available': False, 'reason': 'not_found'}
    assert blender.main(args(scene)) != 0
    assert not (scene / 'shots').exists()


@pytest.mark.parametrize('failure', ['mismatch', 'timeout', 'bad exit'])
def test_an_unusable_binary_never_receives_a_scene(blender, scene, monkeypatch, failure):
    binary = scene.parent / 'Blender'
    monkeypatch.setattr(blender, 'candidates', lambda: [binary])

    def failed(cmd, **kw):
        assert cmd[:4] == [str(binary), '--background', '--factory-startup', '--disable-autoexec']
        assert cmd[4:-1] == ['--python-exit-code', '1', '--python-expr'] and 0 < kw['timeout'] <= 15
        assert 'bpy.context.scene.render' in cmd[-1] and str(scene) not in cmd[-1]
        if failure == 'timeout':
            raise subprocess.TimeoutExpired(cmd, 5)
        output = 'Blender 4.2.0' if failure == 'mismatch' else 'BOX_AGENT_BLENDER_READY=4.2.0'
        return subprocess.CompletedProcess(cmd, int(failure == 'bad exit'), output)

    monkeypatch.setattr(subprocess, 'run', failed)
    assert blender.probe() == {'available': False, 'reason': 'unusable'}
    assert blender.main(args(scene)) != 0
    assert not (scene / 'shots').exists()


@pytest.mark.skipif(not shutil.which('ffmpeg') or not shutil.which('ffprobe'), reason='requires FFmpeg')
@pytest.mark.parametrize('mode', ['success', 'single', 'missing frame', 'render failed', 'corrupt frame'])
def test_render_range_and_atomic_delivery(blender, scene, monkeypatch, mode):
    binary = scene.parent / 'Blender 4.5'
    monkeypatch.setattr(blender, 'candidates', lambda: [binary])
    run = subprocess.run
    command = args(scene)
    if mode == 'single':
        command[command.index('--end') + 1] = '7'

    def fake_blender(cmd, **kw):
        if cmd[0] != str(binary):
            return run(cmd, **kw)
        if '--python-expr' in cmd:
            return subprocess.CompletedProcess(cmd, 0, 'Blender 4.5.0\nBOX_AGENT_BLENDER_READY=4.5.0\nBlender quit')
        assert cmd[1:5] == ['--background', '--factory-startup', '--disable-autoexec',
                            str(scene / 'media/模型 A.blend')]
        assert cmd[-2:] == ['-f', '7' if mode == 'single' else '7..9']
        assert cmd[cmd.index('-j') + 1] == '1'
        assert cmd[cmd.index('-F') + 1] == 'PNG' and cmd[cmd.index('-x') + 1] == '1'
        if mode == 'render failed':
            raise subprocess.CalledProcessError(1, cmd)
        for n in range(7, 8 if mode == 'single' else 10):
            frame = Path(cmd[cmd.index('-o') + 1].replace('######', f'{n:06d}') + '.png')
            if n == 8 and mode == 'missing frame':
                continue
            if n == 8 and mode == 'corrupt frame':
                frame.write_bytes(b'not a PNG')
            else:
                Image.new('RGB', (96, 64), (n * 20, 60, 30)).save(frame)
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(subprocess, 'run', fake_blender)
    assert blender.probe() == {'available': True, 'binary': str(binary), 'version': '4.5.0'}
    result = blender.main(command)
    output = scene / 'shots/片段 一.mp4'
    if mode not in ('success', 'single'):
        assert result != 0 and not list(output.parent.iterdir())
        return
    assert result == 0
    info = run(['ffprobe', '-v', 'error', '-show_streams', '-of', 'json', str(output)],
               capture_output=True, check=True)
    stream, = json.loads(info.stdout)['streams']
    count = '1' if mode == 'single' else '3'
    assert (stream['codec_name'], stream['nb_frames'], stream['avg_frame_rate']) == ('h264', count, '24/1')
    original = output.read_bytes()
    assert blender.main(command) != 0 and output.read_bytes() == original


@pytest.mark.parametrize(('flag', 'value'), [
    ('--blend', '../foreign.blend'), ('--out', '../outside.mp4'),
    ('--start', '-1'), ('--end', '6'), ('--fps', '0'),
])
def test_invalid_requests_never_render(blender, scene, monkeypatch, flag, value):
    monkeypatch.setattr(blender, 'probe', lambda project: {'available': True, 'binary': 'never-run'})
    monkeypatch.setattr(subprocess, 'run', lambda *a, **kw: pytest.fail('unexpected process'))
    command = args(scene)
    command[command.index(flag) + 1] = value
    assert blender.main(command) != 0 and not (scene / 'shots').exists()
