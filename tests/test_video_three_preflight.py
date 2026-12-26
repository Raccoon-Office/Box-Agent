"""Exercise scene-state checks and real image capture through the Three.js CLI."""
import json
import os
from pathlib import Path
import shutil
import subprocess

from PIL import Image
import pytest


THREE = Path(__file__).parents[1] / 'box_agent/skills/hyperframes-video-director/scripts/three.py'
PYTHON = os.getenv('BOX_AGENT_TEST_PYTHON')
pytestmark = pytest.mark.skipif(not (PYTHON and shutil.which('ffmpeg') and shutil.which('ffprobe')),
                                reason='requires the managed browser, Python and FFmpeg')


def project(root, *, seek='', render='', setup='', check='return [];', **options):
    film = dict(width=160, height=90, fps=24, duration=1, samples=1)
    film.update(options)
    (root / 'film.json').write_text(json.dumps(film))
    (root / 'scene.js').write_text("""
export function create({THREE:T, camera, scene, renderer, watch, watchJoint, film}) {
  camera.position.set(0, 0, 5);
  camera.lookAt(0, 0, 0);
  const marker = new T.Mesh(new T.BoxGeometry(), new T.MeshBasicMaterial({color:0xffcc44}));
  scene.add(marker);
  watch('marker', marker);
  let frame;
  """ + setup + """
  return {
    seek(t) {
      frame = Math.round(t * film.fps);
      marker.position.x = t / film.duration * 3 - 1.5;
      """ + seek + """
    },
    check() { """ + check + """ },
    render() {
      """ + render + """
      renderer.render(scene, camera);
    }
  };
}
""")


def run(root, output, *, action='render', success=True, extra=()):
    out = root / output
    result = subprocess.run([PYTHON, THREE, action, root, '--out', out, *extra],
                            capture_output=True, text=True, timeout=60)
    assert (result.returncode == 0) is success, result.stdout + result.stderr
    assert (out / 'video.mp4').exists() == (success and action == 'render')
    assert (out / 'review.json').is_file(), result.stdout + result.stderr
    report = json.loads((out / 'review.json').read_text(encoding='utf-8'))
    assert json.loads(next(line.split(' ', 1)[1] for line in result.stdout.splitlines()
                           if line.startswith('verification '))) == report['verification']
    assert 'visual_motion' in report['verification']['needs_review']
    return report


def failed_preview(tmp_path):
    out = tmp_path / 'invalid'
    failed = subprocess.run([PYTHON, THREE, 'preview', tmp_path, '--out', out],
                            capture_output=True, text=True, timeout=60)
    assert failed.returncode != 0 and not (out / 'review.json').exists()
    return (out / 'error.txt').read_text(encoding='utf-8')


def test_misplaced_module_identifies_path_and_recovers_with_official_preview(tmp_path):
    project(tmp_path, quality='cinema', review=[i / 24 for i in range(24)],
            imageFallback={'reason': 'offline', 'detail': 'Local test of relative imports.'})
    scene = tmp_path / 'scene.js'
    module = tmp_path / '轨迹 模块.mjs'
    module.write_text('export const ready = true;')
    scene.write_text(f'import "./{module.name}?rev=temporary";\n' + scene.read_text(), encoding='utf-8')
    message = failed_preview(tmp_path)
    assert f'./lib/{module.name}' in message and 'rev=temporary' not in message

    (tmp_path / 'lib').mkdir()
    module.rename(tmp_path / 'lib' / module.name)
    scene.write_text(scene.read_text(encoding='utf-8').replace('import "./', 'import "./lib/'), encoding='utf-8')
    draft = run(tmp_path, 'sample', action='preview', extra=['--draft'])
    assert draft['mode'] == 'draft' and 0 < draft['framesChecked'] <= 12
    assert not (tmp_path / 'sample/visual.json').exists()
    rejected = subprocess.run([PYTHON, THREE, 'render', tmp_path, '--review', tmp_path / 'sample',
                               '--out', tmp_path / 'incomplete'], capture_output=True, text=True, timeout=60)
    assert rejected.returncode != 0 and 'preview' in rejected.stderr
    assert not (tmp_path / 'incomplete/video.mp4').exists()
    preview = run(tmp_path, 'look', action='preview')
    assert preview['mode'] == 'preview' and preview['framesChecked'] == 24
    assert (tmp_path / 'look/visual.json').is_file()
    assert preview['renderSize'] == draft['renderSize'] and preview['samples'] == draft['samples']


@pytest.mark.parametrize(('url', 'detail'), [
    ('./表面 01.jpg?rev=temporary', '表面 01.jpg'),
    ('https://other.invalid/material.js?rev=temporary', 'External request blocked'),
])
def test_rejected_scene_requests_keep_asset_boundaries(tmp_path, url, detail):
    project(tmp_path)
    scene = tmp_path / 'scene.js'
    scene.write_text(f'await fetch("{url}");\n' + scene.read_text(), encoding='utf-8')
    message = failed_preview(tmp_path)
    assert detail in message and 'rev=temporary' not in message


def test_hidden_interval_between_preview_samples_stops_before_mixing(tmp_path):
    # An absent audio file would fail later during assembly.
    project(tmp_path, seek='marker.visible = frame < 4 || frame > 5;', audio=[{'file': 'missing.wav'}])
    preview = run(tmp_path, 'look', action='preview')
    assert preview['mode'] == 'preview' and not {4, 5}.intersection(preview['sampleFrames'])
    assert preview['verification']['passed'] == ['preview_samples']
    report = run(tmp_path, 'broken', success=False)
    assert report['verification']['failed'] == ['scene_preflight']
    assert not report['verification']['passed']
    assert report['mode'] == 'preflight' and report['status'] == 'repair'
    assert report['stateFramesChecked'] == 24
    assert report['findings'] == [{'level': 'error', 'reason': 'hidden: marker', 'spans': [[4, 5]]}]
    with Image.open(tmp_path / 'broken/frame-00004.jpg') as image:
        assert image.size == (160, 90)
        image.verify()


def test_joint_gap_between_independently_moving_parts_is_found_before_export(tmp_path):
    project(tmp_path, setup="""
      const other = new T.Group(), a = new T.Object3D(), b = new T.Object3D();
      scene.add(other); marker.add(a); other.add(b);
      watchJoint('hinge', a, b, 0.01);
    """, seek="""
      other.position.copy(marker.position);
      if (frame === 17) other.position.y += 0.1;
    """)
    report = run(tmp_path, 'joint', success=False)
    assert report['mode'] == 'preflight'
    assert any('hinge' in f['reason'] and f['spans'] == [[17, 17]] for f in report['findings'])
    assert report["findings"][0]["sample"]["gap"] == pytest.approx(.1)
    assert report["findings"][0]["sample"]["frame"] == 17


def test_one_custom_error_remains_one_interval_across_batches(tmp_path):
    project(tmp_path, duration=11, samples=2,
            check="return frame >= 239 && frame <= 241 ? ['readout mismatch'] : [];")
    report = run(tmp_path, 'readout', success=False)
    assert report['mode'] == 'preflight' and report['stateFramesChecked'] == 264
    assert report['findings'] == [{'level': 'error', 'reason': 'readout mismatch', 'spans': [[239, 241]]}]
    assert report['sampleFrames'] == [239]


def test_real_draw_can_resolve_state_suspicion_and_keep_partial_visibility_warning(tmp_path):
    project(tmp_path, setup="""
      const extra = new T.Object3D();
      scene.add(extra);
      watch('pair', [marker, extra], 0.02, () => true, [], 1);
    """, seek='marker.visible = frame !== 4; extra.visible = frame !== 8;',
            render='marker.visible = true;')
    report = run(tmp_path, 'fixed')
    assert report['mode'] == 'encoded' and report['status'] == 'inspect-images'
    assert 'warnings' in report['verification']['needs_review']
    assert report['verification']['passed'] == ['decoded_frames', 'media_specs']
    assert not report['verification']['failed']
    assert report['stateFramesChecked'] == 24
    assert report['framesChecked'] == 24
    assert any(f['level'] == 'warning' and 'pair' in f['reason'] and f['spans'] == [[8, 8]]
               for f in report['findings'])


def test_error_introduced_only_during_draw_still_fails_encoded_review(tmp_path):
    project(tmp_path, seek='marker.visible = true;', render='marker.visible = frame !== 17;')
    report = run(tmp_path, 'draw', success=False)
    assert report['mode'] == 'encoded' and report['status'] == 'repair'
    assert report['verification']['failed'] == ['encoded_checks']
    assert report['framesChecked'] == 24
    assert any(f['reason'] == 'hidden: marker' and f['spans'] == [[17, 17]] for f in report['findings'])


def test_custom_check_can_depend_on_data_created_by_render(tmp_path):
    project(tmp_path, setup='let result;', render='result = {ok: true};',
            check="return result.ok ? [] : ['invalid'];")
    report = run(tmp_path, 'late')
    assert report['stateFramesChecked'] == 0 and report['framesChecked'] == 24
    assert report['verification']['passed'] == ['decoded_frames', 'media_specs']
    assert report['mode'] == 'encoded' and not report['findings']


@pytest.mark.parametrize('initialize_at', [0, 2])
def test_suspicion_must_survive_real_draw_without_assuming_random_access(tmp_path, initialize_at):
    project(tmp_path, setup='let ready = false;',
            render=f"""
              if (frame === {initialize_at}) ready = true;
              if (frame === 4 && !ready && {initialize_at} > 0) throw Error('missing earlier draw');
            """,
            check="return frame === 4 && !ready ? ['not ready'] : [];")
    report = run(tmp_path, 'history')
    assert report['mode'] == 'encoded' and report['framesChecked'] == 24
    assert not report['findings']


def test_preview_measures_gap_and_projection_without_splitting_findings(tmp_path):
    project(tmp_path, setup="""
      const other = new T.Group(), a = new T.Object3D(), b = new T.Object3D();
      scene.add(other); marker.add(a); other.add(b);
      watchJoint('pivot', a, b, 0.01);
    """, seek="""
      marker.position.y = 3 + t;
      other.position.copy(marker.position);
      other.position.x += 0.2 + t;
    """)
    report = run(tmp_path, "look", action="preview", success=False)
    assert report['status'] == 'repair'
    joint, = [f for f in report['findings'] if 'pivot' in f['reason']]
    projection, = [f for f in report['findings'] if 'out-of-frame' in f['reason']]
    sample = joint['sample']
    assert sample['frame'] == 0 and sample['gap'] == pytest.approx(0.2)
    assert sample['worldA'] == pytest.approx([-1.5, 3, 0])
    assert sample['worldB'] == pytest.approx([-1.3, 3, 0])
    assert projection['sample']['screen'][1] < 0
    assert projection['sample']['margin'] == 0.02
    assert projection['sample']['world'] == pytest.approx([-1.5, 3, 0])
    assert projection['sample']['cameraWorld'] == pytest.approx([0, 0, 5])


def test_framing_sample_uses_world_positions_at_first_reproduced_frame(tmp_path):
    project(tmp_path, setup="""
      const stage = new T.Group(), rig = new T.Group();
      stage.position.set(.45, 0, 1.25);
      stage.scale.x = 2;
      rig.position.x = .3;
      scene.add(stage, rig);
      stage.add(marker);
      rig.add(camera);
    """, seek="""
      marker.position.set(frame === 7 || frame === 8 ? 3 : 0, .2, -.05);
      camera.position.x = 1.2 * t;
    """)
    report = run(tmp_path, 'tracking', success=False)
    assert report['mode'] == 'preflight'
    finding, = report['findings']
    assert finding['spans'] == [[7, 8]]
    sample = finding['sample']
    assert sample['frame'] == 7 and sample['screen'][0] > 1
    assert sample['world'] == pytest.approx([6.45, .2, 1.2])
    assert sample['cameraWorld'] == pytest.approx([.65, 0, 5])


def test_invalid_joint_registration_names_the_mismatched_anchors(tmp_path):
    project(tmp_path, setup="""
      const a = new T.Object3D(), b = new T.Object3D();
      marker.add(a, b);
      watchJoint('hinge', a, b, 0.01);
    """)
    out = tmp_path / 'invalid'
    result = subprocess.run([PYTHON, THREE, 'preview', tmp_path, '--out', out],
                            capture_output=True, text=True, timeout=30)
    assert result.returncode != 0
    message = (out / 'error.txt').read_text(encoding='utf-8')
    assert 'Invalid joint registration' in message and 'hinge' in message
    assert 'different parts' in message


def test_point_on_camera_plane_preserves_valid_review_json(tmp_path):
    project(tmp_path, seek="marker.position.copy(camera.position);")
    report = run(tmp_path, 'camera', action='preview', success=False)
    assert 'out-of-frame' in report['findings'][0]['reason']
    json.dumps(report, allow_nan=False)
