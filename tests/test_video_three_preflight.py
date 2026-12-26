"""Exercise scene-state checks and real image capture through the Three.js CLI."""
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import wave
from zipfile import ZipFile

from PIL import Image
import pytest

from tests.skill_bundles import requires_bundle


THREE = Path(__file__).parents[1] / 'box_agent/skills/hyperframes-video-director/scripts/three.py'
PYTHON = os.getenv('BOX_AGENT_TEST_PYTHON')
pytestmark = [
    pytest.mark.skipif(not (PYTHON and shutil.which('ffmpeg') and shutil.which('ffprobe')),
        reason='requires the managed browser, Python and FFmpeg'),
    requires_bundle("hyperframes-video-director")
]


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


def init_motion(tmp_path):
    root = tmp_path / 'move'
    result = subprocess.run([PYTHON, THREE, 'init', root, '--example', 'motion'],
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    return root


def test_motion_entry_survives_replaced_plan_and_stray_scripts(tmp_path):
    root = init_motion(tmp_path)
    plan = dict(width=160, height=90, duration=1, fps=8, samples=1,
                actors=[dict(id='box', path=[[0, 0, 0], [.75, 1, 0]])])
    (root / 'film.json').write_text(json.dumps(plan))
    stray = "throw Error('wrong director');"
    for name in ('scene.js', 'lib/motion.js'):
        (root / name).write_text(stray)

    preview = run(root, 'look', action='preview')
    movie = run(root, 'movie')
    for report in (preview, movie):
        assert report['entry'] == 'motion'
        assert report['subjectMotion'][0]['travel'] == 1
        assert any('scene.js' in issue['reason'] and 'lib/motion.js' in issue['reason']
                   for issue in report['findings'] if issue['level'] == 'warning')
    assert set(movie['projectFiles']) == {'film.json', 'lib/design.js', 'lib/director.json'}
    assert all((root / name).read_text() == stray for name in ('scene.js', 'lib/motion.js'))


def test_motion_default_and_explicit_custom_route(tmp_path):
    root = tmp_path / 'default'
    subprocess.run([PYTHON, THREE, 'init', root], check=True, capture_output=True)
    entry = root / 'lib/director.json'
    assert json.loads(entry.read_text()) == {'entry': 'motion'}
    assert not (root / 'scene.js').exists()
    entry.write_text('{"entry":"unknown"}')
    result = subprocess.run([PYTHON, THREE, 'preview', root], capture_output=True, text=True)
    assert result.returncode != 0 and 'director.json' in result.stderr
    # A copied script plus a changed marker must not replace the director,
    # even when the entire motion plan was rewritten in the meantime.
    entry.write_text('{"entry":"scene"}')
    project(root)
    switched = subprocess.run([PYTHON, THREE, 'preview', root, '--out', root / 'redirect'],
                              capture_output=True, text=True, timeout=45)
    assert switched.returncode != 0 and 'lib/director.json' in switched.stderr
    assert not (root / 'redirect/review.json').exists()
    entry.write_text('{"entry":"motion"}')
    missing = subprocess.run([PYTHON, THREE, 'preview', root], capture_output=True, text=True)
    assert missing.returncode != 0 and 'actors' in missing.stderr and 'make' in missing.stderr
    # An existing, explicitly custom project remains fully editable.
    custom = tmp_path / 'custom'
    custom.mkdir()
    project(custom, actors=[dict(id='extra', lift={'type': 'invalid'})])
    assert run(custom, 'custom', action='preview')['entry'] == 'scene'
    other = tmp_path / 'starter'
    subprocess.run([PYTHON, THREE, 'init', other, '--example', 'starter'], check=True, capture_output=True)
    assert (other / 'scene.js').is_file()


@pytest.mark.parametrize('nested', [False, True])
def test_public_video_entry_calls_the_installed_director_for_a_plain_plan(tmp_path, nested):
    root = tmp_path / 'video plugin'
    entry = root / 'hyperframes-video'
    director = (entry if nested else root) / 'hyperframes-video-director'
    shutil.copytree(THREE.parents[2] / entry.name, entry)
    shutil.copytree(THREE.parents[1], director)
    script = entry / 'scripts/make3d.py'
    plan = tmp_path / 'plan.json'
    plan.write_text(json.dumps(dict(width=160, height=90, duration=1, fps=8, samples=1,
                                    actors=[dict(id='item', parts=[dict(shape='box', size=[1, 1, 1])],
                                                 lift=dict(type='jump', start=0, end=.75, height=.5))],
                                    lockCamera=True)))
    (tmp_path / 'scene.js').write_text("throw Error('unrelated custom scene')")
    output = tmp_path / 'video.mp4'
    result = subprocess.run([PYTHON, script, plan, '--out', output, '--archive'],
                            cwd=tmp_path, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr
    report = json.loads((tmp_path / 'video-check/review.json').read_text())
    assert report['entry'] == 'motion' and report['framesChecked'] == 8
    assert report['subjectMotion'][0]['clearance'][1] == pytest.approx(.5)
    assert '160×90' in result.stdout and '8 fps' in result.stdout and '8 帧' in result.stdout
    assert '静音' in result.stdout and 'airborneStarts' in result.stdout
    assert 'film.json' in result.stdout and 'lib/director.json' in result.stdout
    with ZipFile(tmp_path / 'video-source.zip') as z:
        assert set(z.namelist()) == {'film.json', 'lib/director.json'}


def test_public_video_entry_accepts_its_own_preview_advice_and_explicit_make(tmp_path):
    script = THREE.parents[2] / 'hyperframes-video/scripts/make3d.py'
    plan = tmp_path / 'local plan.json'
    plan.write_text(json.dumps(dict(width=160, height=90, duration=1, fps=8, samples=1,
                                    actors=[dict(id='unit', parts=[dict(shape='box', size=[1, 1, 1])],
                                                 path=[[0, -1, 0], [.75, 1, 0]])],
                                    lockCamera=True)))
    output = tmp_path / 'video.mp4'
    wrong = subprocess.run([PYTHON, script, plan, '--out', output, '--archive', '--check-plan', '--draft'],
                           capture_output=True, text=True)
    assert wrong.returncode and not output.exists()
    assert not (tmp_path / 'video-source.zip').exists()
    # Follow the preview command from the diagnostic without changing executables.
    folder = tmp_path / 'look'
    draft = subprocess.run([PYTHON, script, 'init', folder, '--plan', plan, '--draft'],
                           capture_output=True, text=True, timeout=60)
    assert draft.returncode == 0, draft.stderr
    review = json.loads((folder / 'draft/review.json').read_text())
    assert review['entry'] == 'motion' and review['mode'] == 'draft'
    assert not (folder / 'scene.js').exists()
    assert '去掉 --draft' in wrong.stderr and 'init PROJECT --plan PLAN.json --draft' in wrong.stderr
    subprocess.run([PYTHON, script, 'make', plan, '--out', output, '--archive', '--check-plan'],
                   check=True, capture_output=True, text=True, timeout=60)
    encoded = json.loads((tmp_path / 'video-check/review.json').read_text())
    assert encoded['entry'] == 'motion' and encoded['framesChecked'] == 8
    assert output.is_file() and (tmp_path / 'video-source.zip').is_file()


def test_motion_collects_independent_part_errors_before_encoding(tmp_path):
    plan = tmp_path / 'plan.json'
    parts = [dict(shape='cone', size=[1, 1, 1]), dict(shape='box', size=[.5, 1, .04], radius=.1),
             dict(shape='cylinder', size=[.4, .4, .06], radius=.1)]
    plan.write_text(json.dumps(dict(actors=[dict(id='model', parts=parts)])))
    output = tmp_path / 'movie.mp4'
    result = subprocess.run([PYTHON, THREE, 'make', plan, '--out', output, '--archive'],
                            capture_output=True, text=True, timeout=60)
    assert result.returncode != 0
    for index, message in enumerate(['cone.size', '0.02', '0.03']):
        assert f'model.parts[{index}]' in result.stderr and message in result.stderr
    assert not output.exists() and not (tmp_path / 'movie-source.zip').exists()


def test_motion_make_validates_decoded_frames_and_reopens_from_archive(tmp_path):
    inputs = tmp_path / '素材'
    inputs.mkdir()
    asset = offset_model(inputs)
    Image.new('RGB', (8, 8), '#a47554').save(inputs / 'grain.jpg')
    (inputs / 'unrelated.txt').write_text('unrelated')
    plan = tmp_path / 'plan.json'
    conf = dict(width=160, height=90, duration=1, fps=8, samples=1,
                materials={'wood': {'maps': {'color': 'grain.jpg'}}},
                actors=[dict(id='import', model=asset.name, path=[[0, -1, 0]]),
                        dict(id='parts', parts=[
                            {'shape': 'box', 'size': [1, .5, .8], 'radius': .05, 'material': 'wood'},
                            {'shape': 'cylinder', 'size': [.2, .3, .25], 'at': [0, .4, 0], 'color': '#bb3355'},
                        ], path=[[0, 1, 0]], turn=[[0,0,0,0], [.75,0,90,0]])])
    plan.write_text(json.dumps(conf))
    output = tmp_path / 'new folder' / 'show.mp4'
    cmd = [PYTHON, THREE, 'make', plan, '--assets', inputs, '--out', output, '--archive']
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    # The original plan is the editable input. Do not leave a competing
    # working copy of the plan and its assets next to an archived delivery.
    assert not (output.parent / 'show-project').exists()
    assert json.loads(plan.read_text()) == conf
    review = output.parent / 'show-check'
    report = json.loads((review / 'review.json').read_text())
    assert output.stat().st_size and (review / 'review-01.jpg').is_file()
    assert report['mode'] == 'encoded' and report['status'] == 'inspect-images'
    assert report['framesChecked'] == report['stateFramesChecked'] == 8
    assert report['entry'] == 'motion' and report['subjectMotion'][1]['rotationDeg'] == pytest.approx(90)
    assert set(report['loadedMedia']) == {asset.name, 'grain.jpg'}
    saved = output.read_bytes()
    assert subprocess.run(cmd, capture_output=True).returncode != 0 and output.read_bytes() == saved
    unpacked = tmp_path / 'unpacked'
    with ZipFile(output.with_name('show-source.zip')) as z:
        assert set(z.namelist()) == set(report['projectFiles'])
        assert 'media/unrelated.txt' not in z.namelist()
        assert not any(name.endswith('.js') for name in z.namelist())
        z.extractall(unpacked)
    replay = run(unpacked, 'movie')
    assert replay['entry'] == 'motion' and replay['subjectMotion'] == report['subjectMotion']


def test_motion_make_archives_the_inputs_used_for_render(tmp_path):
    root = init_motion(tmp_path)
    (root / 'lib/design.js').write_text("import './extra.js'; export function decorate() {}")
    with wave.open(str(root / 'media/test track.wav'), 'wb') as audio:
        audio.setparams((1, 2, 48000, 0, 'NONE', ''))
        # One impulse in a one-second diagnostic track.
        audio.writeframes(bytes(48000) + struct.pack('<h', 16000) + bytes(47998))
    (root / 'media/unused.wav').write_bytes(b'unrelated')
    (root / 'lib/extra.js').write_text('// original')
    Image.new('RGB', (8, 8), '#997755').save(root / 'media/wood.png')
    plan = dict(width=160, height=90, fps=8, duration=1, samples=1,
                surface={'color': 'wood.png'}, audio=[{'file': 'test track.wav'}],
                references=[{'file': 'wood.png', 'time': 0}],
                actors=[dict(id='box', parts=[dict(shape='box', size=[1, .4, 1])],
                             path=[[0, -.6, 0], [.75, .6, 0]])])
    (root / 'film.json').write_text(json.dumps(plan))
    names = ['film.json', 'lib/director.json', 'lib/design.js', 'lib/extra.js',
             'media/wood.png', 'media/test track.wav']
    original = {name: (root / name).read_bytes() for name in names}
    # Edit the authoring directory between real browser preflight and encoding.
    edit = """
import sys
from pathlib import Path
sys.path.insert(0, sys.argv.pop(1))
import three
shoot = three.shoot
def edit_after_preflight(*args, **kwargs):
    result = shoot(*args, **kwargs)
    if kwargs.get('preflight'):
        root = Path(sys.argv[2])
        for name in ('film.json', 'lib/extra.js', 'media/wood.png', 'media/test track.wav'):
            (root / name).write_bytes(b'edited')
    return result
three.shoot = edit_after_preflight
three.main()
"""
    result = subprocess.run([PYTHON, '-B', '-c', edit, THREE.parent, 'make', root, '--archive',
                             '--out', tmp_path / 'item.mp4'],
                            capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr
    assert (root / 'film.json').read_bytes() == b'edited'
    with ZipFile(tmp_path / 'item-source.zip') as z:
        assert {name: z.read(name) for name in z.namelist()} == original
        z.extractall(tmp_path / 'unpacked')
    report = json.loads((tmp_path / 'item-check/review.json').read_text())
    replay = run(tmp_path / 'unpacked', 'movie')
    assert replay['audio'] == report['audio'] == 'aac'
    assert replay['framesChecked'] == report['framesChecked'] == 8
    assert replay['subjectMotion'] == report['subjectMotion']


def test_motion_make_rejects_transient_mix_options_before_changing_action(tmp_path):
    root = init_motion(tmp_path)
    for option in (['--music-file', 'track.wav'], ['--music']):
        result = subprocess.run([PYTHON, THREE, 'make', root, '--archive', *option,
                                 '--out', tmp_path / 'item.mp4'], capture_output=True, text=True, timeout=30)
        assert result.returncode and 'film.json' in result.stderr and 'audio' in result.stderr
        assert not list(tmp_path.glob('item*'))


def test_motion_make_archive_rejects_linked_inputs(tmp_path):
    root = init_motion(tmp_path)
    outside = tmp_path / 'outside.wav'
    outside.write_bytes(b'unrelated')
    try:
        (root / 'media/link.wav').symlink_to(outside)
    except OSError:
        pytest.skip('file symlinks unavailable')
    film = json.loads((root / 'film.json').read_text())
    (root / 'film.json').write_text(json.dumps(dict(film, audio=[{'file': 'link.wav'}])))
    result = subprocess.run([PYTHON, THREE, 'make', root, '--archive',
                             '--out', tmp_path / 'item.mp4'], capture_output=True, text=True, timeout=30)
    assert result.returncode and '不允许链接' in result.stderr
    assert not (tmp_path / 'item.mp4').exists() and not (tmp_path / 'item-source.zip').exists()


def test_motion_plan_with_explicit_shape_keeps_director_and_reopens(tmp_path):
    inputs = tmp_path / 'inputs'
    inputs.mkdir()
    Image.new('RGB', (4, 4), '#903039').save(inputs / 'paint.png')
    design = tmp_path / 'already here' / 'lib' / 'detail.js'
    design.parent.mkdir(parents=True)
    design.write_text("""
export async function build({THREE:T,studio,film}) {
  const maps = await studio.maps(film.materials.paint.maps);
  return new T.Mesh(new T.BoxGeometry(1,2,1), new T.MeshStandardMaterial(maps));
}
export async function create() { throw Error('wrong entry'); }
""")
    plan = tmp_path / 'plan.json'
    plan.write_text(json.dumps(dict(width=160, height=90, fps=8, duration=1, samples=1,
                                    materials=dict(paint=dict(maps=dict(color='paint.png'))),
                                    actors=[dict(id='part', path=[[0, 0, 0], [.75, 1, 0]])])))
    (tmp_path / 'design.js').write_text("throw Error('must not auto-load a sibling script');")
    cmd = [PYTHON, THREE, 'make', plan, '--assets', inputs, '--out', tmp_path / 'item.mp4', '--archive']
    missing = subprocess.run(cmd, capture_output=True, text=True)
    assert missing.returncode != 0 and '--design' in missing.stderr
    for invalid in [inputs / 'paint.png', tmp_path / 'absent.js']:
        assert subprocess.run([*cmd, '--design', invalid], capture_output=True).returncode != 0
    saved = design.read_bytes()
    proc = subprocess.run([*cmd, '--design', design], capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    report = json.loads((tmp_path / 'item-check/review.json').read_text())
    assert report['entry'] == 'motion' and report['subjectMotion'][0]['travel'] == 1
    assert report['subjectSizes'][0]['original'] == [1, 2, 1]
    root = tmp_path / 'copy'
    with ZipFile(tmp_path / 'item-source.zip') as z:
        assert set(z.namelist()) == {'film.json', 'lib/director.json', 'lib/design.js', 'media/paint.png'}
        assert z.read('lib/design.js') == saved == design.read_bytes()
        z.extractall(root)
    assert run(root, 'again')['subjectMotion'] == report['subjectMotion']
    existing = subprocess.run([PYTHON, THREE, 'init', design.parents[1], '--plan', plan],
                              capture_output=True, text=True)
    assert existing.returncode != 0 and '--design' in existing.stderr and saved == design.read_bytes()


def test_motion_color_map_saturation_preserves_other_channels_and_source(tmp_path):
    plan = tmp_path / 'plan.json'
    Image.new('RGB', (4, 4), '#eb5030').save(tmp_path / 'paint.png')
    Image.new('RGB', (4, 4), '#837cfa').save(tmp_path / 'detail.png')
    plan.write_text(json.dumps(dict(width=160, height=90, fps=8, duration=1, samples=1,
                                    surface=dict(color='paint.png', normal='detail.png', saturation=0, repeat=[4, 3]),
                                    lockCamera=True, actors=[dict(id='part', parts=[dict(shape='sphere', size=[.5])],
                                                                  path=[[0, -.5, 0], [.75, .5, 0]])])))
    root = tmp_path / 'shot'
    subprocess.run([PYTHON, THREE, 'init', root, '--plan', plan], check=True)
    (root / 'lib/design.js').write_text("""
export async function decorate({studio}, {ground}) {
  const {map,normalMap} = ground.material;
  const pixel = texture => {
    const ctx = document.createElement('canvas').getContext('2d');
    ctx.drawImage(texture.image,0,0);
    return ctx.getImageData(1,1,1,1).data;
  };
  const [r,g,b] = pixel(map);
  const orig = await studio.maps({color:'paint.png'});
  if (Math.max(r,g,b)-Math.min(r,g,b)>1 || r<10 || r>220 || pixel(orig.map)[0]!==235 ||
      pixel(normalMap)[2]!==250 || map.repeat.x!==4 || map.repeat.y!==3) throw Error('wrong texture');
  for (const bad of [{color:'paint.png', saturation:2}, {normal:'detail.png', saturation:0}]) {
    let ok=false;
    try { await studio.maps(bad); } catch(e) { ok=e.message.includes('saturation'); }
    if (!ok) throw Error('missing validation');
  }
}
""")
    report = run(root, 'final')
    assert report['entry'] == 'motion'
    assert (root / 'media/paint.png').read_bytes() == (tmp_path / 'paint.png').read_bytes()


def test_motion_parts_use_consistent_axis_finish_and_surface_inputs(tmp_path):
    plan = tmp_path / 'plan.json'
    Image.new('RGB', (4, 4), '#8080ff').save(tmp_path / 'n.png')
    Image.new('L', (4, 4), 192).save(tmp_path / 'r.png')
    settings = dict(width=160, height=112, fps=8, duration=1, samples=1,
                    surface=dict(color='#908080', normal='n.png', roughness='r.png', roughnessFactor=.6, metalness=0),
                    actors=[dict(id='cap', parts=[
                        dict(shape='cylinder', size=[.4, .4, .15], radius=.02,
                             color='#334488', clearcoat=.8, clearcoatRoughness=.12),
                        dict(shape='torus', size=[.45, .05], at=[0, .12, 0], count=2, step=[0, .12, 0])
                    ], path=[[0, -.25, 0], [.875, .25, 0]])])
    plan.write_text(json.dumps(settings))
    movie = tmp_path / 'item.mp4'
    result = subprocess.run([PYTHON, THREE, 'make', plan, '--out', movie, '--archive'],
                            cwd=tmp_path, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr
    root = tmp_path / 'editable'
    with ZipFile(tmp_path / 'item-source.zip') as z:
        z.extractall(root)
    report = json.loads((tmp_path / 'item-check/review.json').read_text())
    assert report['subjectSizes'][0]['original'] == pytest.approx([1, .365, 1], abs=1e-5)
    assert set(report['loadedMedia']) == {'n.png', 'r.png'}
    assert 'package.py' not in result.stdout and '成片 item.mp4' in result.stdout
    assert 'item-check/review-01.jpg' in result.stdout and 'item-source.zip' in result.stdout
    assert not (root / 'lib/design.js').exists()
    (root / 'lib/design.js').write_text("""
export function decorate({scene},{ground}) {
  if (ground.material.roughness!==.6 || ground.material.color.getHex()!==0x908080 ||
      !ground.material.normalMap || !ground.material.roughnessMap) throw Error('surface values missing');
  scene.onBeforeRender=()=>{
    let matches=0;
    scene.traverse(obj=>{
      if (obj.material?.clearcoat===.8 && obj.material.clearcoatRoughness===.12) matches++;
    });
    if (matches!==1) throw Error('finish missing');
  };
}
""")
    (root / 'timeline.json').write_text('unrelated')
    updated = tmp_path / 'updated.mp4'
    rerun = subprocess.run([PYTHON, THREE, 'make', root, '--out', updated, '--archive'],
                           cwd=tmp_path, capture_output=True, text=True, timeout=60)
    assert rerun.returncode == 0, rerun.stdout + rerun.stderr
    assert updated.stat().st_size and movie.is_file()
    with ZipFile(tmp_path / 'updated-source.zip') as z:
        assert z.read('lib/design.js') == (root / 'lib/design.js').read_bytes()
        assert set(z.namelist()) == set(report['projectFiles']) | {'lib/design.js'}


def test_motion_surface_accepts_untextured_material_and_rejects_unsafe_files(tmp_path):
    plan = tmp_path / 'plan.json'
    job = dict(width=160, height=90, duration=1, fps=8, samples=1,
               actors=[dict(id='basic', parts=[dict(shape='box', size=[1, .4, 1])],
                            path=[[0, -.6, 0], [.75, .6, 0]])])
    for i, val in enumerate(({'roughness': '../x.jpg'}, {'color': '#not-a-colour'}, {'roughness': 1.5})):
        plan.write_text(json.dumps(dict(job, surface=val)))
        output = tmp_path / f'bad-{i}.mp4'
        error = subprocess.run([PYTHON, THREE, 'make', plan, '--out', output],
                               capture_output=True, text=True, timeout=60)
        assert error.returncode and 'surface.' in error.stderr and not output.exists()
    plan.write_text(json.dumps(dict(job, surface=dict(color='#f1eada', roughness=.8))))
    movie = tmp_path / 'solid.mp4'
    result = subprocess.run([PYTHON, THREE, 'make', plan, '--out', movie],
                            capture_output=True, text=True, timeout=60)
    assert result.returncode == 0 and movie.is_file(), result.stdout + result.stderr
    root = tmp_path / 'solid-project'
    assert (root / 'film.json').exists() and not (root / 'lib/design.js').exists()
    assert run(root, 'again', action='preview')['entry'] == 'motion'


def test_motion_shape_hook_can_refine_one_part_based_actor_without_replacing_director(tmp_path):
    root = init_motion(tmp_path)
    actors = [dict(id=name, parts=[dict(shape='box', size=[1, .5, 1])],
                   path=[[0, x, 0], [.75, x, 1]]) for name, x in [('first', -1), ('second', 1)]]
    (root / 'film.json').write_text(json.dumps(dict(width=180, height=116, fps=8, duration=1,
                                                    samples=1, actors=actors)))
    # The unmodified example must not mask parts supplied in a plan.
    first = run(root, 'plain', action='preview')
    assert [a['original'] for a in first['subjectSizes']] == [[1, .5, 1], [1, .5, 1]]
    (root / 'lib/design.js').write_text("""
export async function build({THREE:T}, spec) {
  if (spec.id==='second') return new T.Mesh(new T.BoxGeometry(1,2,1), new T.MeshStandardMaterial());
}
""")
    (root / 'scene.js').write_text("throw Error('must not replace the director')")
    (root / 'lib/motion.js').write_text("throw Error('must not use a local solver')")
    refined = run(root, 'refined')
    assert refined['entry'] == 'motion'
    assert [a['original'] for a in refined['subjectSizes']] == [[1, .5, 1], [1, 2, 1]]
    assert [x['travel'] for x in refined['subjectMotion']] == [1, 1]
    assert set(refined['projectFiles']) == {'film.json', 'lib/director.json', 'lib/design.js'}


def test_motion_follows_measured_support_and_releases_relative_to_it(tmp_path):
    root = init_motion(tmp_path)
    settings = dict(width=160, height=136, duration=1, fps=12, samples=2, lockCamera=True,
                    groundY=.35, view=[[0, 10, 14, .92]], actors=[
                        dict(id='carrier', size=2, parts=[dict(shape='box', size=[4, 1, 3], at=[7, -6, 8])],
                             path=[[0, -1, 0], [1, 1, 0]], lift=[[0, 0], [.25, 2.5], [.5, 0]]),
                        dict(id='plate', on='carrier', size=1.6, parts=[dict(shape='box', size=[2, .5, 1])]),
                        dict(id='top', on='plate', size=.6, parts=[dict(shape='cylinder', size=[1, 1, 1])],
                             lift=[[0, 0], [.5, .6], [.75, 0]], turn=[[0, 0, 0, 0], [1, 0, 90, 0]])])
    (root / 'film.json').write_text(json.dumps(settings))
    # Measure the meshes independently of reported clearances, including shutter samples.
    (root / 'lib/design.js').write_text("""
export function decorate({THREE:T,scene}) {
  scene.onBeforeRender=()=>{
    const [base,plate,top]=['carrier','plate','top'].map(name=>
      new T.Box3().setFromObject(scene.getObjectByName(name),true));
    const x=base.getCenter(new T.Vector3()).x, t=(x+1)/2;
    const gap=Math.max(0,Math.min(1.2*t,1.8-2.4*t));
    for (const part of [plate,top])
      if (Math.abs(part.getCenter(new T.Vector3()).x-x)>1e-6) throw Error('missed horizontal motion');
    if (Math.abs(plate.min.y-base.max.y)>1e-6 || Math.abs(top.min.y-plate.max.y-gap)>1e-6)
      throw Error('misplaced stack');
  };
}
""")
    report = run(root, 'move')
    base, plate, top = report['subjectMotion']
    assert base['clearance'] == [0, 2.5]
    assert plate['on'] == 'carrier' and plate['clearance'] == [0, 0]
    assert top['on'] == 'plate' and top['clearance'] == [0, .6] and top['landings'] == [9]
    assert not any('bounds overlap' in f['reason'] for f in report['findings'])


def test_motion_keeps_a_supported_pair_together_in_default_lineup(tmp_path):
    root = init_motion(tmp_path)
    props = [dict(id=name, size=size) for name, size in [('left', 1), ('upper', .3), ('right', 1)]]
    props[1].update(on='left', lift=[[0, 0], [.5, .4], [1, 0]])
    settings = dict(width=192, height=104, duration=1, fps=10, samples=1, actors=props, view=[[0, 0, 0, .8]])
    (root / 'film.json').write_text(json.dumps(settings))
    report = run(root, 'lineup', action='preview')
    left, upper, right = report['subjectMotion']
    assert left['leftRank'] == upper['leftRank'] == [1, 1]
    assert right['leftRank'] == [3, 3]
    assert not any('bounds overlap' in f['reason'] for f in report['findings'])
    props[0]['on'] = 'upper'
    (root / 'film.json').write_text(json.dumps(settings))
    assert 'left.on' in failed_preview(root)


def test_motion_yaw_stays_upright_and_measures_both_viewpoints(tmp_path):
    root = init_motion(tmp_path)
    prop = dict(id='device', size=1, parts=[dict(shape='box', size=[1, .6, .5])],
                yaw=[[0, -70], [.75, 20, 'smooth']])
    film = dict(width=180, height=120, duration=1, fps=8, samples=1,
                actors=[prop], lockCamera=True, view=[[0, 20, 12, .85]])
    (root / 'film.json').write_text(json.dumps(film))
    report = run(root, 'turn')
    item, = report['subjectMotion']
    assert [item['startAzimuth'], item['endAzimuth']] == pytest.approx([90, 0])
    assert item['rotationDeg'] == 90 and 'peakTilt' not in item
    assert json.loads((root / 'film.json').read_text()) == film
    prop['turn'] = [[0, 90, 0, 0]]
    (root / 'film.json').write_text(json.dumps(film))
    bad = subprocess.run([PYTHON, THREE, 'preview', root], capture_output=True, text=True, timeout=30)
    assert bad.returncode and 'yaw' in bad.stderr and 'turn' in bad.stderr


def test_motion_surface_accepts_same_maps_as_parts_without_losing_inputs(tmp_path):
    plan = tmp_path / 'plan.json'
    Image.new('RGB', (4, 4), '#8a725f').save(tmp_path / 'tile.jpg')
    Image.new('RGB', (4, 4), '#333333').save(tmp_path / 'rough.png')
    material = dict(maps={'color': 'tile.jpg', 'roughness': 'rough.png'}, roughness=.9, repeat=[8, 8])
    film = dict(width=160, height=100, fps=8, duration=1, samples=1, surface=material,
                actors=[dict(id='cube', parts=[dict(shape='box', size=[1, 1, 1])], path=[[0, 0, 0], [1, .8, 0]])])
    plan.write_text(json.dumps(film))
    root = tmp_path / 'shot'
    cmd = [PYTHON, THREE, 'init', root, '--plan', plan]
    subprocess.run(cmd, capture_output=True, text=True, timeout=30, check=True)
    assert {x.name for x in (root / 'media').iterdir()} == {'tile.jpg', 'rough.png'}
    report = run(root, 'with-maps', action='preview')
    assert set(report['loadedMedia']) == {'tile.jpg', 'rough.png'}
    assert json.loads((root / 'film.json').read_text())['surface'] == material
    material['color'] = 'different.jpg'
    plan.write_text(json.dumps(film))
    bad = subprocess.run([PYTHON, THREE, 'init', tmp_path / 'ambiguous', '--plan', plan],
                         capture_output=True, text=True, timeout=30)
    assert bad.returncode and 'surface.maps.color' in bad.stderr


def test_motion_mount_places_repeated_details_on_the_actual_faces(tmp_path):
    root = init_motion(tmp_path)
    parts = [dict(shape='box', size=[2, 1, 1.5], at=[-3, 2, 1], rotate=[0, 35, 0], radius=.08)]
    for side in ('+X', '-X', '+Y', '-Y', '+Z', '-Z'):
        parts.append(dict(shape='cylinder', size=[.06, .06, .04],
                          mount={'part': 0, 'face': side, 'points': [[-.16, .1], [.16, .1]]}))
    film = dict(width=192, height=120, fps=8, duration=1, samples=1,
                actors=[dict(id='panel', parts=parts, yaw=[[0, 0], [.8, 50]])])
    (root / 'film.json').write_text(json.dumps(film))
    (root / 'lib/design.js').write_text("""
export function decorate({THREE:T,scene}) {
  scene.onBeforeRender=()=>{
    let panel, count=0;
    scene.getObjectByName('panel').traverse(obj=>{
      if (!obj.isMesh) return;
      if (!panel) { panel=obj; return; }
      const box=new T.Box3(), v=new T.Vector3();
      for (let i=0;i<obj.geometry.attributes.position.count;i++) {
        obj.getVertexPosition(i,v);
        box.expandByPoint(panel.worldToLocal(obj.localToWorld(v)));
      }
      const half=[1,.5,.75][Math.floor(count/4)];
      const axis='xyz'[Math.floor(count/4)], positive=count%4<2;
      const gap=positive ? box.min[axis]-half : -box.max[axis]-half;
      const centre=box.getCenter(v);
      if (Math.abs(gap)>1e-6 || Math.abs(Math.abs(centre[axis])-half-.02)>1e-6)
        throw Error('misplaced edge');
      if (count<4 && Math.abs(centre.y-.1)>1e-6) throw Error('wrong up direction');
      count++;
    });
    if (count!==12) throw Error('expected all mounted details');
  };
}
""")
    report = run(root, 'details')
    assert not any('part gap' in f['reason'] for f in report['findings'])
    parts[1]['mount']['points'] = [[.1, 4]]
    parts[2]['mount']['part'] = 2
    (root / 'film.json').write_text(json.dumps(film))
    errors = failed_preview(root)
    assert 'parts[1]' in errors and 'parts[2]' in errors and 'mount' in errors


def test_motion_new_plan_can_check_arrangement_before_spending_a_render(tmp_path):
    plan = tmp_path / 'plan.json'
    actors = [dict(id='stand', parts=[dict(shape='box', size=[1, .35, 1])]),
              dict(id='piece', size=.5, parts=[dict(shape='lathe', size=[1, 1],
                    profile=[[0, 0], [.4, 0], [.35, .6], [0, .6]])], lift=[[0, 0], [.5, .3], [1, 0]])]
    film = dict(width=160, height=112, duration=1, fps=8, samples=1, actors=actors)
    plan.write_text(json.dumps(film))
    item = tmp_path / 'set.mp4'
    cmd = [PYTHON, THREE, 'make', plan, '--out', item, '--archive']
    result = subprocess.run([*cmd, '--check-plan'], capture_output=True, text=True, timeout=30)
    assert result.returncode and not (tmp_path / 'set-check').exists() and not item.exists()
    assert all(x in result.stderr for x in ('"on":"stand"', '"layout":"row"', 'piece.parts[0]', 'profile'))
    assert json.loads(plan.read_text()) == film
    # Existing commands keep implicit side-by-side layout and the original profile.
    subprocess.run(cmd, check=True, capture_output=True, timeout=60)
    old = json.loads((tmp_path / 'set-check/review.json').read_text())
    assert [s['leftRank'] for s in old['subjectMotion']] == [[1, 1], [2, 2]]
    del actors[1]['parts'][0]['size']
    for mode in ('row', 'stack'):
        if mode == 'row':
            film['layout'] = 'row'
        else:
            del film['layout']
            actors[1]['on'] = 'stand'
        plan.write_text(json.dumps(film))
        subprocess.run([PYTHON, THREE, 'make', plan, '--check-plan', '--archive', '--out', tmp_path / f'{mode}.mp4'],
                       capture_output=True, check=True, timeout=60)
        report = json.loads((tmp_path / f'{mode}-check/review.json').read_text())
        if mode == 'row':
            assert report['subjectMotion'] == old['subjectMotion']
        else:
            assert report['subjectMotion'][1]['on'] == 'stand'


def test_motion_reports_a_flat_path_without_rejecting_a_stationary_hold(tmp_path):
    root = init_motion(tmp_path)
    actor = dict(id='unit', path=[[0, -2, 0], [.4, -2, 0, 'smooth'], [1, -2, 0]],
                 lift=[[0, 0], [.5, .5], [1, 0]])
    film = dict(width=160, height=120, fps=8, duration=1, samples=1,
                actors=[actor], lockCamera=True, focusAt=0)
    (root / 'film.json').write_text(json.dumps(film))
    report = run(root, 'hold', action='preview')
    assert report['subjectMotion'][0]['travel'] == 0
    issue, = [f for f in report['findings'] if 'unit.path' in f['reason']]
    assert issue['level'] == 'warning' and 'focusAt' in issue['reason']
    actor['path'][1][1] = -.5
    (root / 'film.json').write_text(json.dumps(film))
    back = run(root, 'back', action='preview')
    assert back['subjectMotion'][0]['travel'] > 0
    assert not any('unit.path' in f['reason'] for f in back['findings'])


def test_fixed_camera_can_centre_a_chosen_pose_while_fitting_the_full_path(tmp_path):
    root = init_motion(tmp_path)
    film = dict(width=224, height=120, duration=1, fps=12, samples=1, lockCamera=True,
                focusAt=.75, view=[[0, 32, 12, .81]], actors=[
                    dict(id='slider', path=[[0, -3.1, 1], [.75, 0, 0], [1, 0, 0]],
                         parts=[dict(shape='box', size=[1, 1, 1])])])
    (root / 'film.json').write_text(json.dumps(film))
    (root / 'lib/design.js').write_text("""
export function decorate({scene,camera}) {
  let matrix;
  scene.onBeforeRender=()=>{
    const state=camera.matrixWorld.elements.toString();
    if (matrix && matrix!==state) throw Error('camera moved');
    matrix=state;
    const centre=scene.getObjectByName('slider').position.clone();
    if (centre.x===0 && Math.abs(centre.project(camera).x)>1e-6)
      throw Error('selected pose is off centre');
  };
}
""")
    assert run(root, 'centred')['framesChecked'] == 12
    film['focusAt'] = 3
    (root / 'film.json').write_text(json.dumps(film))
    assert 'focusAt' in failed_preview(root)


def test_motion_plan_check_collects_camera_surface_and_shape_errors_before_render(tmp_path):
    plan = tmp_path / 'plan.json'
    prop = dict(id='case', parts=[dict(shape='cylinder', size=[.25, .5]),
                                  dict(shape='box', size=[1, 0, 1]),
                                  dict(shape='cylinder', size=[.5, .4, .2], radius=.02)])
    film = dict(width=160, height=120, fps=10, duration=1, samples=1, actors=[prop],
                view=[[0, 0, 10, .7], [1, 60, 20, .7]], lockCamera=True,
                lighting=dict(sun=2.5, rim=.8), surface=dict(color='#152739', size=[4, 4], maps=dict(scale=2)))
    plan.write_text(json.dumps(film))
    cmd = [PYTHON, THREE, 'make', plan, '--check-plan', '--archive', '--out', tmp_path / 'shot.mp4']
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    assert result.returncode and not (tmp_path / 'shot-check').exists()
    assert all(k in result.stderr for k in ('lockCamera', 'surface.size', 'surface.maps.scale',
                                            'case.parts[0].size', '顶半径', 'case.parts[1].size',
                                            'case.parts[2].radius'))
    assert 'lighting.sun' in result.stderr and 'lighting.rim' in result.stderr and '"intensity":2.5' in result.stderr
    film['lighting'] = dict(sun=dict(intensity=2.5), rim=dict(intensity=.8))
    film['surface'] = dict(color='#152739')
    film['lockCamera'] = False
    film['focusAt'] = .5
    prop['parts'][0]['size'] = [.25, .25, .5]
    prop['parts'][1]['size'] = [1, .25, 1]
    del prop['parts'][2]['radius']
    plan.write_text(json.dumps(film))
    retry = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    assert retry.returncode and 'focusAt' in retry.stderr and not (tmp_path / 'shot-check').exists()
    del film['focusAt']
    plan.write_text(json.dumps(film))
    subprocess.run(cmd, capture_output=True, check=True, timeout=60)
    assert (tmp_path / 'shot.mp4').is_file() and json.loads(plan.read_text()) == film


def test_motion_part_stack_uses_rotated_bounds_and_handles_repeated_layers(tmp_path):
    root = init_motion(tmp_path)
    base = dict(shape='box', size=[.8, .25, .6])
    plate = dict(shape='cylinder', size=[.32, .32, .125], count=4, radius=.02)
    tip = dict(shape='box', size=[.25, .4, .5], rotate=[0, 0, 90])
    prop = dict(id='assembly', stack='y', parts=[base, plate, tip], yaw=[[0, 0], [.7, 45]])
    film = dict(width=160, height=120, fps=10, duration=1, samples=1, actors=[prop])
    (root / 'film.json').write_text(json.dumps(film))
    vertical = run(root, 'vertical')
    assert vertical['subjectSizes'][0]['original'] == pytest.approx([.8, 1, .64])
    assert not any('part gap' in x['reason'] for x in vertical['findings'])
    prop['stack'] = 'x'
    (root / 'film.json').write_text(json.dumps(film))
    side = run(root, 'side', action='preview')
    assert side['subjectSizes'][0]['original'] == pytest.approx([.8 + 4*.64 + .4, .25, .64])
    assert not any('part gap' in x['reason'] for x in side['findings'])
    # Explicit offsets must never be silently replaced by automatic placement.
    plate['step'] = [0, .14, 0]
    (root / 'film.json').write_text(json.dumps(film))
    error = subprocess.run([PYTHON, THREE, 'preview', root, '--out', root / 'invalid'],
                           capture_output=True, text=True, timeout=60)
    assert error.returncode and 'stack' in error.stderr and 'step' in error.stderr
    prop.pop('stack')
    prop['parts'] = [plate]
    prop['lift'] = [[0, 0], [.5, .5], [.9, 0]]
    (root / 'film.json').write_text(json.dumps(film))
    gaps = run(root, 'gaps', action='preview')
    assert any('part gap' in x['reason'] and 'stack' in x['reason'] for x in gaps['findings'])


def test_motion_radial_gap_guides_local_repair_without_moving_other_parts(tmp_path):
    root = init_motion(tmp_path)
    ring = dict(shape='torus', size=[.75, .05], count=3, step=[.12, 0, 0],
                rotate=[0, 0, 90], at=[-.12, .1, 0])
    body = dict(shape='cylinder', size=[.4, .4, .8], rotate=[0, 0, 90], at=[0, .1, 0])
    hub = dict(shape='cylinder', size=[.1, .1, 1], rotate=[0, 0, 90], at=[0, .1, 0])
    prop = dict(id='unit', parts=[hub, ring, body], yaw=[[0, 0], [.7, 90]])
    film = dict(width=160, height=120, fps=10, duration=1, samples=1, actors=[prop])
    (root / 'film.json').write_text(json.dumps(film))
    report = run(root, 'original')
    gap, = [x for x in report['findings'] if 'radial gap' in x['reason']]
    assert gap['level'] == 'warning'
    assert all(t in gap['reason'] for t in ('unit.parts[1].size[0]', 'parts[2]', '0.3', '0.45'))
    assert json.loads((root / 'film.json').read_text()) == film
    ring['size'][0] = .45
    (root / 'film.json').write_text(json.dumps(film))
    fixed = run(root, 'fixed')
    assert fixed['subjectMotion'] == report['subjectMotion']
    assert not any('radial gap' in x['reason'] for x in fixed['findings'])
    # A separate failure has the opposite sign: the entire detail is buried.
    ring['size'][0] = .2
    (root / 'film.json').write_text(json.dumps(film))
    buried = run(root, 'buried', action='preview')
    note, = [x for x in buried['findings'] if 'radial occlusion' in x['reason']]
    assert note['level'] == 'warning' and 'unit.parts[1].size[0]' in note['reason'] and '0.45' in note['reason']
    # A partly inset ring is visible and can be intentional.
    ring['size'][0] = .38
    (root / 'film.json').write_text(json.dumps(film))
    inset = run(root, 'inset', action='preview')
    assert not any('radial' in x['reason'] for x in inset['findings'])
    # Do not prescribe a single shared radius for off-centre or partially supported copies.
    ring['size'][0] = .75
    for i, step in enumerate(([0, .12, 0], [.6, 0, 0])):
        ring['step'] = step
        (root / 'film.json').write_text(json.dumps(film))
        report = run(root, f'separate-{i}', action='preview')
        assert not any('radial gap' in x['reason'] for x in report['findings'])


def test_motion_plan_check_reports_between_frame_contacts_together(tmp_path):
    plan = tmp_path / 'plan.json'
    keys = [[0, 1], [.26, 0, 'in'], [.42, .3, 'out'], [.61, 0], [.73, .1], [.9, 0], [1, 0]]
    prop = dict(id='part', parts=[dict(shape='sphere', size=[.3])], lift=keys)
    film = dict(width=160, height=120, fps=10, duration=1, samples=1, actors=[prop])
    plan.write_text(json.dumps(film))
    cmd = [PYTHON, THREE, 'make', plan, '--check-plan', '--archive', '--out', tmp_path / 'shot.mp4']
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    assert result.returncode and not (tmp_path / 'shot-check').exists()
    assert all(k in result.stderr for k in ('part.lift', '0.26', '0.61', 'rebounds'))
    assert json.loads(plan.read_text()) == film
    # A hold contains a real contact frame. Don't reject it for starting between frames.
    prop['lift'] = [[0, 1], [.26, 0, 'in'], [.38, 0], [.5, .3, 'out'], [.8, 0, 'in']]
    plan.write_text(json.dumps(film))
    subprocess.run(cmd, capture_output=True, check=True, timeout=60)
    report = json.loads((tmp_path / 'shot-check/review.json').read_text())
    assert report['subjectMotion'][0]['landings'] == [3, 8]
    assert report['subjectMotion'][0]['airborneStarts'] == [0, 4]


def test_manual_preview_without_actors_reports_the_active_route(tmp_path):
    project(tmp_path)
    result = subprocess.run([PYTHON, THREE, 'preview', tmp_path], capture_output=True,
                            text=True, check=True, timeout=60)
    assert 'scene.js' in result.stdout and 'make plan.json' in result.stdout
    assert 'make film.json' not in result.stdout
    assert json.loads((tmp_path / 'preview/review.json').read_text())['entry'] == 'scene'


def test_manual_scene_with_actors_points_back_to_builtin_without_touching_the_scene(tmp_path):
    root = tmp_path / 'old scene'
    (root / 'media').mkdir(parents=True)
    project(root, duration=1, fps=8, actors=[dict(id='piece', model=offset_model(root / 'media').name,
                                                   path=[[0, -1, 0], [.75, 1, 0]])])
    saved = {p:p.read_bytes() for p in root.rglob('*') if p.is_file()}
    before = subprocess.run([PYTHON, THREE, 'preview', root], capture_output=True, text=True,
                            check=True, timeout=60)
    assert 'scene.js' in before.stdout and 'make film.json --assets media' in before.stdout
    assert json.loads((root / 'preview/review.json').read_text())['entry'] == 'scene'
    movie = tmp_path / 'recovered.mp4'
    refused = subprocess.run([PYTHON, THREE, 'make', root, '--out', movie], capture_output=True, text=True)
    assert refused.returncode and 'make film.json --assets media' in refused.stderr
    subprocess.run([PYTHON, THREE, 'make', 'film.json', '--assets', 'media', '--out', movie,
                    '--archive', '--check-plan'], cwd=root, capture_output=True, check=True, timeout=60)
    restored = json.loads((tmp_path / 'recovered-check/review.json').read_text())
    assert restored['entry'] == 'motion' and restored['subjectMotion'][0]['travel'] == 2
    assert 'scene.js' not in restored['projectFiles']
    assert all(p.read_bytes() == contents for p,contents in saved.items())


def test_motion_locked_camera_keeps_projected_background_still_over_a_jump(tmp_path):
    root = init_motion(tmp_path)
    settings = dict(width=160, height=90, duration=2, fps=12, samples=1, lockCamera=True,
                    actors=[dict(id='bead', parts=[dict(shape='sphere', size=[.5])],
                                 lift={'type': 'jump', 'start': .25, 'end': 1.75, 'height': 1.5})])
    (root / 'film.json').write_text(json.dumps(settings))
    (root / 'lib/design.js').write_text("""
export function decorate({scene,camera}) {
  let first;
  scene.onBeforeRender=()=>{
    const state=camera.matrixWorld.elements.toString();
    if (first && first!==state) throw Error('camera moved');
    first=state;
  };
}
""")
    report = run(root, 'jump')
    assert report['subjectMotion'][0]['clearance'] == [0, 1.5]
    assert report['subjectMotion'][0]['landings'] == [21]


def test_motion_freeze_warnings_distinguish_holding_from_subtle_movement(tmp_path):
    root = init_motion(tmp_path)
    conf = dict(width=160, height=90, duration=4, fps=12, samples=1, lockCamera=True,
                actors=[dict(id='piece', parts=[dict(shape='box', size=[1, 1, 1])],
                             path=[[1, -1, 0], [2, 1, 0], [3.8, 1.0002, 0]])])
    (root / 'film.json').write_text(json.dumps(conf))
    result = run(root, 'movie')
    warnings = [item for item in result['findings'] if item['reason'].startswith('possible freeze')]
    assert all(item['level'] == 'warning' for item in warnings)
    assert 'warnings' in result['verification']['needs_review']
    assert warnings[0]['sample']['poseChanges'] == 0
    assert warnings[-1]['sample']['poseChanges'] > 0
    assert result['subjectMotion'][0]['lastMoveFrame'] == 46


def test_motion_make_does_not_downgrade_or_publish_a_failed_job(tmp_path):
    plan = tmp_path / 'plan.json'
    data = dict(width=160, height=90, duration=1, fps=8, samples=1,
                actors=[dict(id='fixed', parts=[dict(shape='sphere', size=[.5])])])
    path = tmp_path / 'out.mp4'
    cmd = [PYTHON, THREE, 'make', plan, '--out', path, '--archive']
    for quality, error in [('cinema', '--review'), ('detail', 'no movement')]:
        plan.write_text(json.dumps(dict(data, quality=quality)))
        fail = subprocess.run(cmd, text=True, capture_output=True, timeout=60)
        assert fail.returncode != 0 and error in fail.stderr + fail.stdout
        assert not path.exists() and not (tmp_path / 'out-source.zip').exists()


def test_motion_compiles_jump_and_drop_with_frame_aligned_contacts(tmp_path):
    root = init_motion(tmp_path)
    assert not (root / 'scene.js').exists() and not (root / 'lib/motion.js').exists()
    jump = dict(type='jump', start=.25, end=1.25, height=.7)
    drop = dict(type='drop', start=0, end=2, height=1.2, rebounds=1, restitution=.5)
    film = dict(width=144, height=96, fps=12, duration=2.25, samples=1,
                actors=[dict(id='one', lift=jump, path=[[0,-1,0],[1,-2,0]],
                             turn=[[0,0,0,0],[1,0,90,0],[2,0,0,0]]),
                        dict(id='two', lift=drop, path=[[0,1,0]])])
    (root / 'film.json').write_text(json.dumps(film))
    (root / 'lib/design.js').write_text("""
export function build({film,THREE:T}, {id,lift}) {
  const expected=id==='one'?[[3,0],[9,.7],[15,0]]:[[0,1.2],[12,0],[18,.3],[24,0]];
  if (expected.length!==lift.length || expected.some(([i,h],k)=>
      i!==lift[k][0]*film.fps || Math.abs(h-lift[k][1])>1e-6)) throw Error('flight');
  return new T.Mesh(new T.BoxGeometry(),new T.MeshNormalMaterial());
}
""")
    draft = run(root, 'first', action='preview', extra=['--draft'])
    assert {3, 9, 12, 15, 18, 24} <= set(draft['sampleFrames'])
    movie = run(root, 'movie')
    assert movie['stateFramesChecked'] == 27
    first, second = movie['subjectMotion']
    assert first['id'] == 'one' and first['travel'] == 1
    assert first['rotationDeg'] == pytest.approx(180)
    assert first['clearance'] == [0, .7] and first['landings'] == [15]
    assert second['rotationDeg'] == 0 and second['landings'] == [12, 24]
    assert second['clearance'] == [0, 1.2]
    assert draft['subjectMotion'][0]['id'] == 'one'
    assert json.loads((root / 'film.json').read_text()) == film
    drop['rebounds'] = 50
    (root / 'film.json').write_text(json.dumps(film))
    result = subprocess.run([PYTHON, THREE, 'preview', root], capture_output=True, text=True, timeout=30)
    assert result.returncode != 0 and 'actors[1].lift' in result.stderr


def test_motion_distinguishes_fighting_custom_surfaces_from_a_flush_stage(tmp_path):
    root = init_motion(tmp_path)
    film = dict(width=160, height=120, fps=8, duration=1, samples=1,
                groundY=.3, lockCamera=True, actors=[dict(id='unit', path=[[0, -.5, 0], [.75, .5, 0]],
                                                          parts=[dict(shape='sphere', size=[.5])])])
    (root / 'film.json').write_text(json.dumps(film))
    (root / 'lib/design.js').write_text("""
export function decorate({THREE:T,scene,film}) {
  const top=new T.Mesh(new T.BoxGeometry(5,.2,5),new T.MeshNormalMaterial());
  top.name='slab';
  top.position.y=film.groundY-.1;
  scene.add(top);
  const layer=new T.Mesh(new T.PlaneGeometry(5,5),new T.MeshNormalMaterial());
  layer.name='panel';
  layer.rotation.x=-Math.PI/2;
  layer.position.y=film.groundY;
  scene.add(layer);
}
""")
    report = run(root, 'double', action='preview')
    issue, = [f for f in report['findings'] if 'coplanar' in f['reason']]
    assert issue['level'] == 'warning' and 'surface' in issue['reason']
    assert 'slab' in issue['reason'] and 'panel' in issue['reason']
    source = root / 'lib/design.js'
    colliding = source.read_text()
    for name, fix in [('offset', 'layer.material.polygonOffset=true; layer.material.polygonOffsetUnits=2;'),
                      ('blend', 'layer.material.transparent=true; layer.material.opacity=.3;'),
                      ('below', 'layer.position.y-=.21;'), ('hidden', 'layer.visible=false;')]:
        source.write_text(colliding.replace('scene.add(layer);', 'scene.add(layer);' + fix))
        ok = run(root, name, action='preview')
        assert not any('coplanar' in f['reason'] for f in ok['findings'])


def test_motion_keeps_flush_scenery_visible_above_the_default_floor(tmp_path):
    root = init_motion(tmp_path)
    film = dict(width=160, height=120, fps=12, duration=1, samples=1,
                actors=[dict(id='subject')], view=[[0, 10, 19, .55], [.9, 48, 27, .55]])
    (root / 'film.json').write_text(json.dumps(film))
    (root / 'lib/design.js').write_text("""
export function decorate({THREE:T,scene}, {ground}) {
  ground.material.color.set(0);
  ground.material.emissive.set(0x0000ff);
  const stage=new T.Mesh(new T.BoxGeometry(8,.15,8),new T.MeshBasicMaterial({color:0x00ff00}));
  stage.position.y=-.075;
  scene.add(stage);
}
export function build({THREE:T}) {
  return new T.Mesh(new T.BoxGeometry(),new T.MeshNormalMaterial());
}
""")
    report = run(root, 'look', action='preview')
    for i in report['sampleFrames']:
        with Image.open(root / f'look/frame-{i:05d}.jpg') as image:
            # The green stage covers the foreground. The blue floor must never bleed through.
            patch = image.crop((20, 102, 140, 116)).resize((1, 1))
            _, green, blue = patch.getpixel((0, 0))
            assert green > blue * 2, (i, green, blue)


def test_motion_spaces_unpositioned_subjects_without_changing_authored_positions(tmp_path):
    root = init_motion(tmp_path)
    film = dict(width=192,height=96,duration=1,fps=10,samples=1,
                actors=[dict(id='wide',size=1.25),dict(id='small',size=.6)],
                view=[[0,70,12,.8],[1,110,15,.85]])
    (root / 'film.json').write_text(json.dumps(film))
    report = run(root, 'lineup', action='preview')
    first, second = report['subjectSizes']
    # From +X the left side of the image is +Z.
    assert first['defaultPath'][0][2] > 0 > second['defaultPath'][0][2]
    assert abs(first['defaultPath'][0][1]) < 1e-6
    assert not any('bounds overlap' in f['reason'] for f in report['findings'])
    assert all(a['travel']==0 for a in report['subjectMotion'])
    assert [a['leftRank'] for a in report['subjectMotion']] == [[1,1],[2,2]]
    assert all(a['nearRank']==[1,2] for a in report['subjectMotion'])
    assert json.loads((root / 'film.json').read_text()) == film
    # Shift one of the actors towards a +X camera. No change of order.
    film['actors'][0]['path'] = [[0,-1,1]]
    film['actors'][1]['path'] = [[0,1,-1]]
    (root / 'film.json').write_text(json.dumps(film))
    staggered = run(root, 'staggered', action='preview')
    assert [a['nearRank'] for a in staggered['subjectMotion']] == [[2,2],[1,1]]
    assert all('supportRise' not in a for a in staggered['subjectMotion'])
    del film['actors'][1]['path']
    film['actors'][0]['path'] = [[0,0,0]]
    (root / 'film.json').write_text(json.dumps(film))
    explicit = run(root, 'chosen', action='preview')
    assert all('defaultPath' not in x for x in explicit['subjectSizes'])
    assert any('bounds overlap' in f['reason'] for f in explicit['findings'])


def test_motion_lowers_the_named_end_in_all_four_directions(tmp_path):
    root = init_motion(tmp_path)
    keys = [[0,0],[.5,30,'smooth'],[1,0]]
    actors = [dict(id=end, turn=dict(lower=end, keys=keys), path=[[0,i*1.5,0]])
              for i,end in enumerate(('+X','-X','+Z','-Z'))]
    film = dict(width=192, height=96, duration=1.25, fps=12, samples=1, actors=actors)
    (root / 'film.json').write_text(json.dumps(film))
    (root / 'lib/design.js').write_text("""
export function build({THREE:T}, {id}) {
  const mesh = new T.Mesh(new T.BoxGeometry(),new T.MeshNormalMaterial());
  const end = new T.Vector3();
  end[id[1].toLowerCase()] = id[0]==='+' ? 1 : -1;
  mesh.onBeforeRender = ()=>{
    const y = end.clone().transformDirection(mesh.matrixWorld).y;
    const up = new T.Vector3(0,1,0).transformDirection(mesh.matrixWorld).y;
    if (y>1e-6 || y<-.500001 || Math.abs(y*y+up*up-1)>1e-6)
      throw Error(id+' tilted in the wrong direction');
  };
  return mesh;
}
""")
    draft = run(root, 'look', action='preview', extra=['--draft'])
    assert 6 in draft['sampleFrames'] and 12 in draft['sampleFrames']
    assert [a['rotationDeg'] for a in draft['subjectMotion']] == pytest.approx([60]*4)
    for actor in draft['subjectMotion']:
        assert actor['peakTilt']['lower'] == actor['id']
        assert actor['peakTilt']['degrees'] == pytest.approx(30)
        assert actor['peakTilt']['frame'] == 6
    assert json.loads((root / 'film.json').read_text()) == film
    for turn in (dict(lower='+Y',keys=keys), dict(lower='+Z',keys=[[0]])):
        actors[1]['turn'] = turn
        (root / 'film.json').write_text(json.dumps(film))
        result = subprocess.run([PYTHON, THREE, 'preview', root], capture_output=True, text=True, timeout=30)
        assert result.returncode and 'actors[1].turn' in result.stderr


def test_motion_measures_the_lower_end_in_the_actual_view_for_raw_euler_keys(tmp_path):
    root = init_motion(tmp_path)
    actor = dict(id='housing', turn=[[0,0,0,0],[.5,-24,0,0],[1,0,20,0]])
    film = dict(width=160,height=90,fps=12,duration=1.25,samples=1,
                actors=[actor],view=[[0,90,12,.7],[.5,90,12,.7],[1,40,12,.7]])
    (root / 'film.json').write_text(json.dumps(film))
    report = run(root, 'right', action='preview')
    subject, = report['subjectMotion']
    assert subject['peakTilt'] == dict(lower='-Z',side='right',degrees=24,frame=6)
    assert subject['endAzimuth'] == pytest.approx(20)
    film['view'] = [[0,-90,12,.7]]
    (root / 'film.json').write_text(json.dumps(film))
    other, = run(root, 'left', action='preview', extra=['--draft'])['subjectMotion']
    assert other['peakTilt'] == dict(lower='-Z',side='left',degrees=24,frame=6)
    assert other['endAzimuth'] == pytest.approx(-110)


def test_motion_identifies_nonfinite_vertices_in_a_custom_shape(tmp_path):
    root = init_motion(tmp_path)
    (root / 'lib/design.js').write_text("""
export function build({THREE:T}) {
  const geo = new T.BoxGeometry();
  geo.attributes.position.setX(3, NaN);
  const mesh = new T.Mesh(geo,new T.MeshNormalMaterial());
  mesh.name = 'outer rim';
  return mesh;
}
""")
    message = failed_preview(root)
    assert all(text in message for text in ['sample','outer rim','vertex 3','finite','build'])


def test_motion_plan_copies_only_selected_inputs_and_keeps_cinema_review(tmp_path):
    source = tmp_path / '输入'
    source.mkdir()
    Image.new('RGB', (4, 4), '#444444').save(source / '石 板.png')
    (source / 'other.png').write_bytes(b'not requested')
    plan = tmp_path / 'plan.json'
    settings = dict(width=160, height=90, fps=12, duration=1, quality='cinema',
                    imageFallback={'reason':'offline', 'detail':'Local test only'},
                    actors=[dict(id='sample', path=[[0, 0, 0], [1, 2, 1]])],
                    surface={'color':'输入/石 板.png', 'repeat':[3, 3]})
    plan.write_text(json.dumps(settings))
    root = tmp_path / 'shot'
    cmd = [PYTHON, THREE, 'init', root, '--plan', plan, '--draft']
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=40)
    assert result.returncode == 0, result.stderr
    assert json.loads((root / 'film.json').read_text()) == settings
    assert (root / 'media/输入/石 板.png').read_bytes() == (source / '石 板.png').read_bytes()
    assert not (root / 'media/输入/other.png').exists()
    review = json.loads((root / 'draft/review.json').read_text())
    assert review['mode'] == 'draft' and review['quality'] == 'cinema'
    assert not (root / 'draft/visual.json').exists()
    assert subprocess.run(cmd, capture_output=True).returncode != 0


def test_motion_plan_collects_reference_and_audio_files_without_scanning_directories(tmp_path):
    plan = tmp_path / 'plan.json'
    image = tmp_path / 'match.png'
    Image.new('RGB', (4, 4), '#333333').save(image)
    audio = tmp_path / 'cue.wav'
    audio.write_bytes(b'only copied by init')
    (tmp_path / 'unrelated.wav').write_bytes(b'unrelated')
    settings = dict(actors=[dict(id='a', parts=[dict(shape='sphere', size=[.5])])],
                    references=[dict(file=image.name, time=0)], audio=[dict(file=audio.name, time=0)])
    root = tmp_path / 'shot'
    command = [PYTHON, THREE, 'init', root, '--plan', plan]
    for field in ('references', 'audio'):
        ref = settings[field][0]
        plan.write_text(json.dumps(dict(settings, **{field: [dict(ref, file='../'+ref['file'])]})))
        failed = subprocess.run(command, capture_output=True, text=True)
        assert failed.returncode and f'{field}[0].file' in failed.stderr and not root.exists()
    plan.write_text(json.dumps(settings))
    subprocess.run(command, capture_output=True, check=True)
    assert {f.name for f in (root / 'media').iterdir()} == {image.name, audio.name}
    assert (root / 'media/cue.wav').read_bytes() == audio.read_bytes()


def offset_model(tmp_path):
    # One off-centre, nested mesh. The stock placeholder must not be used.
    triangle = struct.pack('<9f', -1,0,0, 1,0,0, 0,1,0)
    doc = dict(asset={'version':'2.0'}, scene=0, scenes=[{'nodes':[0]}],
               nodes=[{'translation':[12,4,3], 'children':[1]}, {'mesh':0}],
               meshes=[{'primitives':[{'attributes':{'POSITION':0}}]}],
               accessors=[{'bufferView':0, 'componentType':5126, 'count':3, 'type':'VEC3',
                           'min':[-1,0,0], 'max':[1,1,0]}],
               bufferViews=[{'buffer':0, 'byteLength':len(triangle)}],
               buffers=[{'byteLength':len(triangle)}])
    header = json.dumps(doc).encode()
    header += b' ' * (-len(header) % 4)
    glb = (struct.pack('<4s4I', b'glTF', 2, 28+len(header)+len(triangle), len(header), 0x4E4F534A)
           + header + struct.pack('<II', len(triangle), 0x004E4942) + triangle)
    model = tmp_path / '部件.glb'
    model.write_bytes(glb)
    return model


def test_motion_archive_reopens_with_the_rendered_files_only(tmp_path):
    root = init_motion(tmp_path)
    model = offset_model(root / 'media')
    (root / 'lib/design.js').write_text("import './part.js';")
    (root / 'lib/part.js').write_text("export const ready = true;")
    (root / 'lib/old.js').write_text("throw Error('unrelated draft');")
    (root / 'media/old.png').write_bytes(b'unused')
    config = dict(width=160, height=90, duration=1, fps=8, samples=1,
                  actors=[dict(id='part', model=model.name, turn=[[0,0,0,0],[1,0,45,0]])])
    (root / 'film.json').write_text(json.dumps(config))
    report = run(root, 'movie')
    assert set(report['projectFiles']) == {'film.json','lib/design.js','lib/director.json',
                                           'lib/part.js','media/'+model.name}
    archive = tmp_path / 'source.zip'
    subprocess.run([PYTHON, THREE.with_name('package.py'), root, '--include', *report['projectFiles'],
                    '--out', archive], check=True, capture_output=True, timeout=20)
    copy = tmp_path / 'copy'
    with ZipFile(archive) as source:
        assert set(source.namelist()) == set(report['projectFiles'])
        source.extractall(copy)
    replay = run(copy, 'movie')
    assert replay['subjectMotion'] == report['subjectMotion']
    assert replay['loadedMedia'] == [model.name]


def test_motion_inspection_starts_from_supplied_geometry_and_reports_its_size(tmp_path):
    model = offset_model(tmp_path)
    root = tmp_path / 'inspect'
    result = subprocess.run([PYTHON, THREE, 'init', root, '--model', model, '--draft'],
                            capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr
    config = json.loads((root / 'film.json').read_text())
    assert len(config['actors']) == 1 and config['actors'][0]['model'] == model.name
    assert {'turn', 'path', 'lift'} <= config['actors'][0].keys()
    assert not (root / 'scene.js').exists() and not (root / 'lib/motion.js').exists()
    assert (root / 'lib/design.js').is_file()
    assert (root / 'media' / model.name).read_bytes() == model.read_bytes()
    report = json.loads((root / 'draft/review.json').read_text())
    assert report['loadedMedia'] == [model.name]
    assert report['subjectSizes'][0]['original'] == [2, 1, 0]
    assert report['subjectSizes'][0]['scaled'] == [1, .5, 0]
    # Before posing an unfamiliar object, the author must see what its axes mean.
    assert config['actors'][0]['turn'] == [[0, 0, 0, 0]]
    views = report['inspectionViews']
    assert [v['from'] for v in views] == ['+Z', '+X', '-Z', '-X']
    assert [v['left'] for v in views] == ['-X', '+Z', '+X', '-Z']
    assert [v['right'] for v in views] == ['+X', '-Z', '-X', '+Z']
    for i, v in enumerate(views):
        assert config['view'][i][1] == 90 * i
        assert v['frame'] == round(config['fps'] * config['view'][i][0])
        assert v['frame'] in report['sampleFrames']
    assert 'inspectionViews' in result.stdout
    # Moving only the camera must not be reported as subject motion.
    assert 'subjectMotion' in result.stdout
    assert report['subjectMotion'][0]['travel'] == report['subjectMotion'][0]['rotationDeg'] == 0
    config.update(width=160, height=90, samples=1, duration=5)
    config['actors'][0].update(turn=[[0,0,0,0]], lift=[[0,.3],[1,0,'in']])
    (root / 'film.json').write_text(json.dumps(config))
    next_report = run(root, 'next', action='preview')
    assert next_report['status'] == 'inspect-images'
    assert 'inspectionViews' not in next_report
    (root / 'lib/design.js').write_text("export function create() { throw Error('not the entry'); }")
    unused = run(root, 'unused', action='preview', extra=['--draft'])
    assert any(x['level'] == 'warning' and 'decorate' in x['reason'] and 'design.js' in x['reason']
               for x in unused['findings'])
    # A new model project keeps its chosen entry. Unmarked older projects
    # still resolve their custom module before the bundled director.
    (root / 'scene.js').write_text("export function create() { throw Error('custom entry'); }")
    assert run(root, 'pinned', action='preview', extra=['--draft'])['entry'] == 'motion'
    (root / 'lib/director.json').unlink()
    assert 'custom entry' in failed_preview(root)


def test_motion_distinguishes_file_imports_from_user_built_shapes(tmp_path):
    model = offset_model(tmp_path)
    root = tmp_path / 'imported'
    plan = tmp_path / 'plan.json'
    film = dict(width=160,height=90,fps=8,duration=1,samples=1,
                view=[[0,-30,10,.7],[1,40,15,.85]],
                actors=[dict(id='panel',model=model.name)])
    plan.write_text(json.dumps(film))
    subprocess.run([PYTHON, THREE, 'init', root, '--plan', plan], check=True, capture_output=True)
    design = root / 'lib/design.js'
    template = design.read_text()
    assert 'decorate(' in template and 'function build(' not in template
    report = run(root, 'still', action='preview')
    assert not any('build' in f['reason'] for f in report['findings'])
    # A model can re-export a separate animation program as the shape builder.
    # It is never called for assets loaded directly from a file.
    (root / 'lib/custom.js').write_text("""
export function build({THREE:T},spec) {
  if (spec.model) throw Error('do not run this on an imported model');
  return new T.Mesh(new T.BoxGeometry(),new T.MeshNormalMaterial());
}
""")
    design.write_text(template+"\nexport {build} from './custom.js';")
    unused = run(root, 'unused', action='preview')
    issue, = [f for f in unused['findings'] if 'build' in f['reason']]
    assert issue['level']=='warning' and 'actors' in issue['reason'] and 'path' in issue['reason']
    assert unused['subjectMotion']==report['subjectMotion']
    film['actors'].append(dict(id='block',lift=[[0,0],[.5,1]]))
    (root / 'film.json').write_text(json.dumps(film))
    mixed = run(root, 'mixed', action='preview')
    assert not any('build' in f['reason'] for f in mixed['findings'])
    assert mixed['subjectMotion'][1]['clearance']==[0,1]


def test_motion_plan_imports_an_offset_glb_and_samples_the_landing(tmp_path):
    model = offset_model(tmp_path)
    plan = tmp_path / 'plan.json'
    plan.write_text(json.dumps(dict(
        width=160, height=90, fps=24, duration=1, samples=1,
        lighting=dict(sun=dict(color='#fcaa63', position=[3,2,-4], intensity=4.7),
                      ambient=.18, exposure=.84, background='#352743'),
        actors=[dict(id='sheet', model='部件.glb', lift=[[0, .6], [.5, 0, 'in']])])))
    root = tmp_path / 'shot'
    result = subprocess.run([PYTHON, THREE, 'init', root, '--plan', plan, '--draft'],
                            capture_output=True, text=True, timeout=40)
    assert result.returncode == 0, result.stdout + result.stderr
    assert (root / 'media/部件.glb').read_bytes() == model.read_bytes()
    report = json.loads((root / 'draft/review.json').read_text())
    assert '部件.glb' in report['loadedMedia']
    assert 12 in report['sampleFrames'] and len(report['sampleFrames']) <= 12
    (root / 'lib/design.js').write_text("""
export function decorate({THREE:T,scene,renderer}, {sun, rim, ground}) {
  if (!sun.isDirectionalLight || !rim.isDirectionalLight || !ground.isMesh) throw Error('stage');
  if (sun.color.getHex()!==0xfcaa63 || sun.intensity!==4.7 || !sun.position.equals(new T.Vector3(3,2,-4))
      || scene.environmentIntensity!==.18 || renderer.toneMappingExposure!==.84
      || scene.background.getHex()!==0x352743) throw Error('lighting');
}
""")
    assert run(root, 'final')['stateFramesChecked'] == 24


@pytest.mark.parametrize('model', ['../item.glb', '/abs.glb', 'missing.glb', 'note.txt'])
def test_motion_plan_rejects_bad_sources_before_creating_project(tmp_path, model):
    plan = tmp_path / 'plan.json'
    (tmp_path / 'note.txt').write_text('unrelated')
    plan.write_text(json.dumps({'actors':[{'id':'part','model':model}]}))
    root = tmp_path / 'shot'
    result = subprocess.run([PYTHON, THREE, 'init', root, '--plan', plan],
                            capture_output=True, text=True, timeout=20)
    assert result.returncode and 'actors[0].model' in result.stderr
    assert not root.exists()


def test_motion_plan_can_select_an_asset_root_without_searching_or_overwriting(tmp_path):
    inputs = tmp_path / 'inputs'
    inputs.mkdir()
    output = tmp_path / 'output'
    output.mkdir()
    plan = output / 'plan.json'
    plan.write_text(json.dumps(dict(actors=[dict(id='part', model='shape.glb')])))
    (inputs / 'shape.glb').write_bytes(b'local model')
    project = output / 'project'
    command = [PYTHON, THREE, 'init', project, '--plan', plan]
    attempt = subprocess.run(command, capture_output=True, text=True)
    assert attempt.returncode and '--assets' in attempt.stderr and not project.exists()
    command.extend(['--assets', inputs])
    subprocess.run(command, check=True, capture_output=True)
    model = project / 'media/shape.glb'
    assert model.read_bytes() == b'local model'
    (inputs / 'shape.glb').write_bytes(b'changed')
    assert subprocess.run(command, capture_output=True).returncode != 0
    assert model.read_bytes() == b'local model'


def test_motion_explains_bad_decimals_without_changing_the_file(tmp_path):
    root = init_motion(tmp_path)
    config = root / 'film.json'
    original = '{"actors": [{"id": "subject", "path": [[0,-.28,.5]]}]}'
    config.write_text(original)
    for args in (['preview', root], ['init', tmp_path/'new', '--plan', config]):
        result = subprocess.run([PYTHON, THREE, *args], capture_output=True, text=True, timeout=30)
        assert result.returncode and 'film.json' in result.stderr and '-0.28' in result.stderr
    assert config.read_text() == original and not (tmp_path/'new').exists()


def test_motion_detects_undrawable_mesh_even_when_trim_is_visible(tmp_path):
    root = init_motion(tmp_path)
    design = root / 'lib/design.js'
    program = """
export function build({THREE:T}) {
  const main=new T.CylinderGeometry(.5,.5,.4,32);
  main.clearGroups();
  const body=new T.Mesh(main, [new T.MeshNormalMaterial()]);
  body.add(new T.Mesh(new T.TorusGeometry(.48,.01), new T.MeshNormalMaterial()));
  return body;
}
"""
    design.write_text(program)
    error = failed_preview(root)
    assert 'sample' in error and 'addGroup' in error and 'material' in error
    design.write_text(program.replace('main.clearGroups();', 'main.clearGroups(); main.addGroup(0,main.index.count,0);'))
    assert run(root, 'fixed', action='preview', extra=['--draft'])['status'] == 'inspect-images'


def test_motion_project_is_editable_and_invalid_tracks_identify_the_key(tmp_path):
    root = init_motion(tmp_path)
    settings = root / 'film.json'
    film = json.loads(settings.read_text())
    film.update(width=160, height=90, samples=1)
    settings.write_text(json.dumps(film))
    assert run(root, 'look', action='preview', extra=['--draft'])['status'] == 'inspect-images'
    film['actors'][0]['path'] = [[0, 0, 0], [0, 3, 0]]
    settings.write_text(json.dumps(film))
    assert 'path[1]' in failed_preview(root)


@pytest.mark.parametrize('width,height', [(96, 180), (180, 96)])
def test_motion_follows_rotating_offset_meshes_at_their_actual_height(tmp_path, width, height):
    root = init_motion(tmp_path)
    shutil.copyfile(THREE.parents[1] / 'assets/examples/motion/lib/motion.js', root / 'lib/motion.js')
    film = dict(width=width, height=height, fps=16, duration=1, samples=2, groundY=.25,
                view=[[0, 25, 7, .9], [1, -40, 30, .8]],
                actors=[dict(id='first', size=1.2, path=[[0, -3, 1], [1, 3, 1]],
                             turn=[[0, 0, 0, 0], [1, 0, 120, 90]], lift=[[0, .5], [.5, 0, 'in']]),
                        dict(id='other', size=.7, path=[[0, 0, -1], [1, 4, -1]], rollRadius=.5)])
    (root / 'film.json').write_text(json.dumps(film))
    (root / 'scene.js').write_text("""
import {direct} from './lib/motion.js';
export async function create(ctx) {
  const {THREE:T, scene, camera} = ctx;
  const meshes = [];
  const shot = await direct(ctx, () => {
    const holder = new T.Group();
    holder.position.set(7, -4, 3);
    const mesh = new T.Mesh(new T.BoxGeometry(3, 1, 2), new T.MeshNormalMaterial());
    mesh.position.set(5, .8, -2);
    mesh.scale.y = .4;
    meshes.push(mesh);
    holder.add(mesh);
    return holder;
  });
  shot.seek(.75);
  shot.seek(0);
  return {seek:shot.seek, check(t) {
    const issues = shot.check(t);
    for (const [i, mesh] of meshes.entries()) {
      const box = new T.Box3().setFromObject(mesh, true);
      const gap = i ? 0 : .5*(1-Math.min(1, 2*t)**2);
      if (Math.abs(box.min.y-.25-gap)>1e-6) issues.push('floor');
      if (Math.abs(box.getCenter(new T.Vector3()).x-(i ? 4*t : 6*t-3))>1e-6) issues.push('path');
      if (i && mesh.getWorldQuaternion(new T.Quaternion()).angleTo(
          new T.Quaternion().setFromAxisAngle(new T.Vector3(0,0,-1),8*t))>1e-5) issues.push('spin');
      for(let j=0;j<mesh.geometry.attributes.position.count;j++){
        const v=mesh.getVertexPosition(j,new T.Vector3()).applyMatrix4(mesh.matrixWorld).project(camera);
        if (Math.max(Math.abs(v.x),Math.abs(v.y))>.901 || Math.abs(v.z)>1) issues.push('cropped');
      }
    }
    return issues;
  }};
}
""")
    assert run(root, 'movie')['stateFramesChecked'] == 16


def test_motion_axle_aligns_to_travel_and_uses_scaled_radius(tmp_path):
    root = init_motion(tmp_path)
    shutil.copyfile(THREE.parents[1] / 'assets/examples/motion/lib/motion.js', root / 'lib/motion.js')
    actor = dict(id='roller', size=2, rollAxis='y', path=[[0,0,0],[.25,0,0],[.75,1.5,2],[1,0,0]])
    (root / 'film.json').write_text(json.dumps(dict(
        width=144, height=96, duration=1, fps=16, samples=1, actors=[actor])))
    (root / 'scene.js').write_text("""
import {direct} from './lib/motion.js';
export async function create(ctx) {
  const T=ctx.THREE;
  const mesh=new T.Mesh(new T.CylinderGeometry(1,1,4,64),new T.MeshNormalMaterial());
  mesh.position.x=5;
  const shot=await direct(ctx,()=>mesh);
  const body=ctx.scene.getObjectByName('roller');
  const v=(...args)=>new T.Vector3(...args);
  shot.seek(0);
  const initial=v(1,0,0).applyQuaternion(body.quaternion);
  shot.seek(.9);
  return {seek:shot.seek, check(t) {
    const issues=shot.check(t);
    const q=mesh.getWorldQuaternion(new T.Quaternion()), axis=v(.8,0,-.6);
    if (Math.abs(v(0,1,0).applyQuaternion(q).dot(axis))<.99999) issues.push('wrong axle');
    const spin=t<.25?0:t<=.75?10*(t-.25):20*(1-t);
    if (v(1,0,0).applyQuaternion(q).distanceTo(initial.clone().applyAxisAngle(axis,spin))>1e-5)
      issues.push('slipping');
    if (Math.abs(body.position.y-.5)>.001) issues.push('tumbling');
    return issues;
  }};
}
""")
    assert run(root, 'movie')['stateFramesChecked'] == 16


def test_continuous_slowdown_keeps_waypoints_stops_and_direction_changes(tmp_path):
    root = init_motion(tmp_path)
    shutil.copyfile(THREE.parents[1] / 'assets/examples/motion/lib/motion.js', root / 'lib/motion.js')
    path = [[0,0,0],[.5,2,1],[1,3.5,1.75,'out'],[1.8,4.5,2.25,'out'],
            [2,4.5,2.25],[2.5,3.5,1.75,'out'],[3,3.5,2.25,'out']]
    (root / 'film.json').write_text(json.dumps(dict(
        actors=[dict(id='part',path=path)],width=144,height=96,fps=8,duration=3,samples=1)))
    (root / 'scene.js').write_text("""
import {direct} from './lib/motion.js';
export async function create(ctx) {
  const T=ctx.THREE;
  const shot=await direct(ctx,()=>new T.Mesh(new T.BoxGeometry(),new T.MeshNormalMaterial()));
  const body=ctx.scene.getObjectByName('part');
  function at(t) { shot.seek(t); return body.position.clone(); }
  let last=at(0), speed=Infinity;
  for (let i=1;i<=180;i++) {
    const p=at(i/100), next=last.distanceTo(p)*100;
    if (next>speed+1e-6) throw Error('accelerated during slowdown at '+i);
    last=p; speed=next;
  }
  for (const [t,x,z] of [...ctx.film.actors[0].path,[1.9,4.5,2.25],[2.25,3.75,1.875],[2.75,3.5,2.125]]) {
    const p=at(t);
    if (Math.hypot(p.x-x,p.z-z)>1e-6) throw Error('missed key or changed turn at '+t);
  }
  return shot;
}
""")
    assert run(root, 'look', action='preview')['status'] == 'inspect-images'


def test_motion_draft_includes_motion_between_matching_key_poses(tmp_path):
    root = init_motion(tmp_path)
    settings = dict(width=160, height=90, fps=24, duration=1, samples=1,
                    actors=[dict(id='part', turn=[[i/6, 0, 360*i, 0] for i in range(6)])])
    (root / 'film.json').write_text(json.dumps(settings))
    out = run(root, 'first', action='preview', extra=['--draft'])
    assert {*range(0, 24, 4), 23} < set(out['sampleFrames'])
    assert len(out['sampleFrames']) <= 12


def test_motion_flags_scenery_above_the_contact_plane_only_along_the_path(tmp_path):
    root = init_motion(tmp_path)
    film = dict(width=160, height=90, fps=12, duration=1, samples=1, groundY=.4,
                actors=[dict(id='moving', path=[[0,-2,0],[1,2,0]])])
    (root / 'film.json').write_text(json.dumps(film))
    (root / 'lib/design.js').write_text("""
export function build({THREE:T}) {
  return new T.Mesh(new T.BoxGeometry(),new T.MeshNormalMaterial());
}
// Place a raised support along the path and one flush with the ground.
export function decorate({THREE:T,scene}) {
  for (const [x,y] of [[0,.4],[-1,.3]]) {
    const support=new T.Mesh(new T.BoxGeometry(.8,.2,1),new T.MeshNormalMaterial());
    support.position.set(x,y,0);
    scene.add(support);
  }
}
""")
    draft = run(root, 'look', action='preview', extra=['--draft'])
    issue, = [f for f in draft['findings'] if 'groundY' in f['reason']]
    assert issue['level'] == 'warning' and 'moving' in issue['reason']
    assert issue['spans'] == [[5, 7]]
    actor, = draft['subjectMotion']
    assert actor['supportRise'] == pytest.approx(.1)
    assert 'nearRank' not in actor and 'leftRank' not in actor


def test_motion_flags_extra_turn_only_during_grounded_rolling(tmp_path):
    root = init_motion(tmp_path)
    # Spin in flight, keep rolling after contact, then turn in place.
    path = [[0, -1, 0], [.75, 1, 0], [1, 1, 0]]
    lift = [[0, .5], [.25, 0]]
    turn = [[0, 0, 0, 0], [1, 180, 0, 0]]
    roller = dict(id='roller', rollAxis='x', path=path, turn=turn, lift=lift)
    film = dict(width=160, height=90, fps=12, duration=1, samples=1, actors=[roller])
    (root / 'film.json').write_text(json.dumps(film))
    report = run(root, 'movie')
    issue, = [f for f in report['findings'] if 'turn' in f['reason'] and 'roller' in f['reason']]
    assert issue['level'] == 'warning' and issue['spans'] == [[4, 9]]
    assert report['subjectMotion'][0]['travel'] == 2

    roller.pop('rollAxis')
    roller['rollRadius'] = .5
    (root / 'film.json').write_text(json.dumps(film))
    preview = run(root, 'look', action='preview')
    assert any('turn' in f['reason'] and 'roller' in f['reason'] for f in preview['findings'])
    roller['turn'] = [[0, 0, 0, 0], [.25, 45, 0, 0], [.75, 45, 0, 0], [1, 90, 0, 0]]
    (root / 'film.json').write_text(json.dumps(film))
    fixed = run(root, 'air')
    assert not any('turn' in f['reason'] for f in fixed['findings'])


def test_motion_warns_when_a_repeated_detail_is_detached_but_leaves_intentional_spacing(tmp_path):
    root = init_motion(tmp_path)
    config = dict(width=160, height=90, duration=1, fps=8, samples=1,
                  actors=[dict(id='unit', turn=[[0, 0, 0, 0], [.75, 0, 45, 0]])])
    (root / 'film.json').write_text(json.dumps(config))
    (root / 'lib/design.js').write_text("""
export function build({THREE:T},spec) {
  const root = new T.Group(), panel = new T.Group();
  root.add(new T.Mesh(new T.BoxGeometry(1,1,1), new T.MeshStandardMaterial()), panel);
  panel.position.z = .5;
  for (let x of [-.15,.15]) {
    const stud = new T.Mesh(new T.BoxGeometry(.2,.2,.1), new T.MeshStandardMaterial());
    stud.position.set(x,0,spec.offset ?? .5);
    panel.add(stud);
  }
  return root;
}
""")
    report = run(root, 'check')
    gap, = [x for x in report['findings'] if 'part gap' in x['reason']]
    assert gap['level'] == 'warning' and 'unit' in gap['reason'] and 'Z' in gap['reason']
    assert report['subjectSizes'][0]['original'] == pytest.approx([1, 1, 1.55])
    for offset in [.05, .052]:
        config['actors'][0]['offset'] = offset
        (root / 'film.json').write_text(json.dumps(config))
        close = run(root, f'close-{offset}', action='preview')
        assert not any('part gap' in x['reason'] for x in close['findings'])


def test_motion_overlap_and_radius_disagreements_are_reviewable_not_blocking(tmp_path):
    root = init_motion(tmp_path)
    film = dict(width=160, height=90, fps=12, duration=1, samples=1,
                actors=[dict(id='one', size=1, path=[[0,-2,0],[1,2,0]], rollRadius=.2),
                        dict(id='two', size=1, path=[[0,0,0]])])
    (root / 'film.json').write_text(json.dumps(film))
    report = run(root, 'movie')
    assert report['stateFramesChecked'] == 12 and report['status'] == 'inspect-images'
    warnings = [f for f in report['findings'] if f['level'] == 'warning']
    hit, = [f for f in warnings if 'bounds overlap: one / two' in f['reason']]
    assert any(a <= 6 <= b and a > 0 and b < 11 for a, b in hit['spans'])
    assert any('rollRadius' in f['reason'] and 'one' in f['reason'] for f in warnings)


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


def test_custom_tracking_draft_preserves_failure_and_points_to_motion_plan(tmp_path):
    project(tmp_path, seek="marker.position.x += 12;")
    result = subprocess.run([PYTHON, THREE, 'preview', tmp_path, '--draft'],
                            capture_output=True, text=True, timeout=30)
    assert result.returncode != 0 and '--plan plan.json --draft' in result.stdout
    report = json.loads((tmp_path / 'draft/review.json').read_text())
    assert report['status'] == 'repair' and 'preview_checks' in report['verification']['failed']
