"""Plugin usage: three.py init PROJECT [--example NAME]
Use preview PROJECT --out NEW_DIRECTORY before render PROJECT --out NEW_DIRECTORY.
Cinema render also requires --review REVIEWED_PREVIEW. See references/three.md.
Use only for a Three.js project. Canvas drawing selects the host browser internally.
"""
import argparse
import base64
import io
import json
import math
import os
from pathlib import Path
import shutil
import subprocess as sp
import sys
import tempfile
from urllib.parse import urlparse, unquote

sys.dont_write_bytecode=True
ASSETS=Path(__file__).resolve().parents[1]/'assets'
PROFILES={'detail':dict(samples=4,crf=16), 'cinema':dict(samples=6,crf=14)}
HOST='https://studio.invalid'
HTML="""<!doctype html><meta charset="utf-8"><link rel="icon" href="data:,">
<script type="importmap">{"imports":{"three":"/vendor/three.module.min.js","three/addons/":"/vendor/addons/"}}</script>
<canvas></canvas>"""
MIME={'js':'text/javascript','mjs':'text/javascript','json':'application/json',
      'glb':'model/gltf-binary','gltf':'model/gltf+json','bin':'application/octet-stream',
      'hdr':'application/octet-stream','jpg':'image/jpeg','jpeg':'image/jpeg','png':'image/png',
      'svg':'image/svg+xml','webp':'image/webp','woff2':'font/woff2','ttf':'font/ttf'}

def read_film(project,quality=None):
    f=json.loads((project/'film.json').read_text(encoding='utf-8-sig'))
    mode=quality or f.get('quality','detail')
    if not isinstance(mode,str) or mode not in PROFILES:
        raise ValueError('quality must be detail or cinema')
    f['quality']=mode
    f.setdefault('losslessCapture',True)
    for k,v in dict(width=1920,height=1080,fps=30,duration=6,events=[],audio=[],cuts=[],review=[],
                    seed=1301,samples=PROFILES[mode]['samples'],shutter=.5).items():
        f.setdefault(k,v)
    for k in ['width','height']:
        if type(f[k])!=int or f[k]%2 or not 64<=f[k]<=8192:
            raise ValueError(k+' must be an even integer from 64 to 8192')
    for k,lo,hi in [('fps',1,120),('samples',1,16),('seed',0,2**32-1)]:
        if type(f[k])!=int or not lo<=f[k]<=hi:
            raise ValueError('Check '+k)
    if not 0<=f['shutter']<=1 or not math.isfinite(f['duration']) or f['duration']<=0:
        raise ValueError('Invalid duration or shutter')
    f['frames']=round(f['fps']*f['duration'])
    if not f['frames']:
        raise ValueError('Duration less than one frame')
    f['duration']=f['frames']/f['fps']
    for start,end in f.get("sharp",[]):
        if not 0<=start<end<=f['duration']+.5/f['fps']:
            raise ValueError("Check sharp time range")
    ids=set()
    for e in f['events']:
        if not e['id'] or e['id'] in ids or not 0<=e['time']<f['duration']:
            raise ValueError('Check event ID/time: '+str(e))
        ids.add(e['id'])
    if any(not 0<=t<=f['duration'] for t in f['review']+f.get('keyframes',[])):
        raise ValueError('Review time outside film')
    f['cutFrames']=sorted({round(t*f['fps']) for t in f['cuts']})
    if any(not 0<i<f['frames'] for i in f['cutFrames']):
        raise ValueError('Cut outside film')
    from compare import validate_references
    validate_references(project,f)
    return f

def tool(name):
    config=os.getenv('HYPERFRAMES_'+name.upper()+'_PATH')
    path=config or shutil.which(name)
    if not path or not Path(path).is_file():
        raise ValueError('Missing '+name+' in Raccoon video runtime')
    return path

def resolve_route(url,project):
    u=urlparse(url)
    if u.scheme!='https' or u.netloc!='studio.invalid':
        raise ValueError('External request blocked')
    name=unquote(u.path).lstrip('/')
    if name in ('runtime.js','studio.js') or name.startswith('vendor/'):
        root=ASSETS
    elif name=='scene.js' or name.startswith(('media/','lib/')):
        root=project
    elif name.lower().endswith(('.js','.mjs')):
        target='./lib/'+name
        raise ValueError(f'项目脚本 {name!r} 应放在 lib/ 下。移动文件并更新导入路径，'
                         f'从 scene.js 引用时用 {target!r}。')
    else:
        raise ValueError(f'项目资源 {name!r} 无法加载。请把素材放在 media/ 下并更新引用路径。')
    src=(root/name).resolve()
    if not src.is_relative_to(root) or not src.is_file() or src.suffix[1:].lower() not in MIME:
        raise ValueError('Missing/unsupported project file: '+name)
    return src

def browser_candidates():
    # HyperFrames can run inside Electron. Playwright needs a Chromium binary.
    desktop=os.environ.get('RACCOON_ELECTRON_EXECUTABLE')
    seen={Path(desktop).resolve()} if desktop else set()
    for key in ('BOX_AGENT_PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH',
                'PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH','HYPERFRAMES_BROWSER_PATH'):
        raw=os.getenv(key)
        if not raw:
            continue
        path=Path(raw).resolve()
        if path in seen or not path.is_file() or not os.access(path,os.X_OK):
            continue
        name=path.stem.lower()
        if 'electron' in name or '小浣熊' in name or 'raccoon' in name:
            continue
        if key=='HYPERFRAMES_BROWSER_PATH' and not any(x in name for x in ('chrom','headless_shell','msedge')):
            continue
        seen.add(path)
        yield str(path)
    yield None   # Playwright-managed Chromium

def open_browser(pw,software):
    from playwright.sync_api import Error
    failures=[]
    for path in browser_candidates():
        try:
            browser=pw.chromium.launch(executable_path=path,headless=True,
                args=['--use-angle=swiftshader'] if software else ['--enable-gpu'])
            return browser,Path(path).name if path else 'playwright-managed'
        except Error as exc:
            failures.append(f"{Path(path).name if path else 'managed'} {str(exc).splitlines()[0][:210]}")
    raise RuntimeError('Chromium launch failed. Check the Raccoon Playwright runtime. '+' | '.join(failures))

def check_states(page,review,setup):
    """Isolated dry run. Only stop on issues reproduced by a real capture."""
    from playwright.sync_api import Error
    film=review.film
    checked=0
    try:
        while checked<film['frames']:
            end=min(checked+240,film['frames'])
            batch=page.evaluate('args=>window.checkStates(...args)',[checked,end])
            if batch is None:
                return 0
            for index,issues in batch:
                for reason in issues:
                    review.issue(reason,index)
            checked=end
        if not review.issues:
            return checked

        # Start a clean scene as in preview. Only probe a bounded number of
        # interval starts. Other frames still get the normal post-draw checks.
        starts={}
        for item in review.issues.values():
            for a,_ in item['spans']:
                starts.setdefault(a,set()).add(item['reason'])
        setup()
        confirmed={}
        for index in sorted({0,*sorted(starts)[:8]}):
            frame=page.evaluate('args=>window.capture(...args)',[index,film['samples'],'image/jpeg'])
            repeated=starts.get(index,set()).intersection(frame['issues'])
            if repeated:
                confirmed[index]=repeated
                review.measurements(index,{k:v for k,v in frame['samples'].items() if k in repeated})
                (review.out/f'frame-{index:05}.jpg').write_bytes(base64.b64decode(frame['data'],validate=True))
    except Error as exc:
        # Custom checks can require state from earlier draws. If seeking fails,
        # let the full sequential capture decide, including genuine script errors.
        print(f'Cannot verify in isolation, checking during capture: {exc}',flush=True)
        return checked

    if confirmed:
        findings=[]
        for item in review.issues.values():
            spans=[s for s in item['spans'] if item['reason'] in confirmed.get(s[0],())]
            if spans:
                findings.append(dict(item,spans=spans))
        report=dict(status='repair',mode='preflight',stateFramesChecked=checked,
                    fps=film['fps'],sampleFrames=sorted(confirmed),findings=findings)
        path=review.out/'review.json'
        from verify import write_review
        write_review(path,report,{'scene_preflight':False})
        for item in findings[:10]:
            print('error',item['reason'],item['spans'][:5],item.get('sample',''))
        raise SystemExit(f'Preflight failed before encoding. Inspect {path} and frame-*.jpg.')
    return checked

def shoot(project,film,review,software,record,*,preflight=False):
    from playwright.sync_api import sync_playwright
    from PIL import Image
    problems=[]
    loaded=set()
    def resolve(route):
        url=route.request.url
        if url==HOST+'/':
            route.fulfill(content_type='text/html',body=HTML)
            return
        try:
            file=resolve_route(url,project)
            route.fulfill(content_type=MIME[file.suffix[1:].lower()],path=str(file))
            if file.is_relative_to(project/'media'):
                loaded.add(file.relative_to(project/'media').as_posix())
        except (ValueError,OSError) as exc:
            problems.append(str(exc))
            route.abort()
    def log(msg):
        if msg.type=='error' or 'shader error' in msg.text.lower():
            problems.append(msg.text[:1200])
    def fail_fast(index):
        if problems:
            raise ValueError('Scene error at frame '+str(index)+': '+' | '.join(problems[:3]))
    # Legacy --draft selects fewer timestamps but never lowers the image quality.
    w,h=film['width'],film['height']
    samples=film['samples']
    supersample=film['quality']=='cinema' and max(w,h)<=2560
    rw,rh=(w*3//2,h*3//2) if supersample else (w,h)
    with sync_playwright() as pw:
        browser,browser_name=open_browser(pw,software)
        try:
            context=browser.new_context(viewport={'width':w,'height':h},service_workers='block',accept_downloads=False)
            context.route('**/*',resolve)
            page=context.new_page()
            page.on('pageerror',lambda err: problems.append(str(err)))
            page.on('console',log)
            setup="""async ([film,rw,rh,w,h])=>Promise.race([
                import('/runtime.js').then(m=>m.setup(film,rw,rh,w,h)),
                new Promise((_,bad)=>setTimeout(()=>bad(Error('Scene creation timed out')),90000))
            ])"""
            def load_scene():
                page.goto(HOST+'/')
                return page.evaluate(setup,[film,rw,rh,w,h])
            try:
                meta=load_scene()
            except Exception:
                fail_fast(0)
                raise
            meta['browser']=browser_name
            meta['captureSize']=[w,h]
            meta.update(quality=film['quality'],renderSize=[rw,rh],samples=samples,
                        captureFormat='png' if review.preview or film['losslessCapture'] else 'jpeg')
            print(browser_name,'Three.js',meta['revision'],meta['gpu'],film['quality'],f'{rw}x{rh}',flush=True)
            fail_fast(0)
            if preflight:
                return check_states(page,review,load_scene)
            indices=sorted(review.selected) if review.preview else range(film['frames'])
            for index in indices:
                fmt='image/'+meta['captureFormat']
                r=page.evaluate('args=>window.capture(...args)',[index,samples,fmt])
                fail_fast(index)
                for issue in r['issues']:
                    review.issue(issue,index)
                review.measurements(index,r['samples'])
                for note in r['notes']:
                    review.issue(note,index,'warning')
                data=base64.b64decode(r['data'],validate=True)
                if review.preview:
                    review.frame(index,Image.open(io.BytesIO(data)))
                else:
                    record.write(data)
                    if index%film['fps']==0:
                        print(f"frame {index}/{film['frames']}",flush=True)
            fail_fast(film['frames']-1)
            meta['loadedMedia']=sorted(loaded)
            return meta
        finally:
            browser.close()

def encode(project,film,review,software,temp,music):
    from review import Review, verify
    from soundtrack import assemble
    ff=tool('ffmpeg')
    probe=tool('ffprobe')
    # Keep seeks, loaded assets and tentative findings out of the actual capture.
    checked=shoot(project,film,Review(film,review.out),software,None,preflight=True)
    generated=None
    if film.get('soundtrack')=='race':
        generated=temp/'tracks'
        # Only the bundled generator is executable. Project files are inputs.
        cmd=[sys.executable,'-B',str(ASSETS/'examples/race/tools/make_audio.py'),
             '--project',str(project),'--out',str(generated)]
        if music and 'generated' in music:
            cmd.append('--music')
        sp.run(cmd,check=True)
    audio=assemble(film,project,temp,ff,generated)
    full_mix=assemble(film,project,temp,ff,generated,music) if music else None
    stage=temp/'encoded.mp4'
    cmd=[ff,'-nostdin','-v','error','-f','image2pipe','-framerate',str(film['fps']),'-vcodec',
         'png' if film.get('losslessCapture') else 'mjpeg','-i','pipe:0']
    if audio:
        cmd+=['-i',str(audio),'-map','0:v','-map','1:a','-c:a','aac','-b:a','256k']
    crf=PROFILES[film['quality']]['crf']
    # Decode legacy JPEG captures to RGB first. Otherwise the bundled FFmpeg
    # can treat full-range JPEG chroma as limited-range video during conversion.
    cmd+=['-vf','format=rgb24,scale=out_color_matrix=bt709:out_range=tv,format=yuv420p,setsar=1',
          '-c:v','libx264','-crf',str(crf),'-preset','fast','-colorspace','bt709','-color_primaries','bt709',
          '-color_trc','bt709','-movflags','+faststart',str(stage)]
    with sp.Popen(cmd,stdin=sp.PIPE) as enc:
        try:
            meta=shoot(project,film,review,software,enc.stdin)
        finally:
            enc.stdin.close()
        if enc.wait():
            raise ValueError('FFmpeg could not encode video')
    meta.update(verify(stage,review,ff,probe,audio is not None),crf=crf,stateFramesChecked=checked)
    if full_mix:
        combined=temp/'combined.mp4'
        sp.run([ff,'-nostdin','-v','error','-i',str(stage),'-i',str(full_mix),'-map','0:v:0',
                '-map','1:a:0','-c:v','copy','-c:a','aac','-b:a','256k','-movflags','+faststart',str(combined)],check=True)
        sp.run([ff,'-nostdin','-v','error','-xerror','-i',str(combined),'-map','0:a:0','-f','null','-'],check=True)
        info=json.loads(sp.check_output([probe,'-v','error','-show_streams','-of','json',str(combined)]))
        a=next(s for s in info['streams'] if s['codec_type']=='audio')
        if a['codec_name']!='aac' or abs(float(a['duration'])-film['duration'])>.065:
            raise ValueError('Music mix has wrong format or duration')
        meta.update(audio='aac',alternate='effects.mp4' if audio else 'silent.mp4')
    review.finish(meta)
    if full_mix:
        stage.rename(review.out/meta['alternate'])
        stage=combined
    if generated:
        generated.rename(review.out/'tracks')
    stage.rename(review.out/'video.mp4')
    print(review.out/'video.mp4')

def main():
    ap=argparse.ArgumentParser()
    ap.add_argument('action',choices=['init','preview','render'])
    ap.add_argument('project',type=Path)
    ap.add_argument('--example',choices=['starter','orrery','race','product'])
    ap.add_argument('--quality',choices=PROFILES,help='Set on init (default: detail), override for one preview/render')
    ap.add_argument('--out',type=Path)
    ap.add_argument('--review',type=Path,help='Cinema render: reviewed preview directory')
    ap.add_argument('--software',action='store_true')
    ap.add_argument('--draft',action='store_true',
                    help='Sample up to 12 frames on init or preview. Cinema render still requires a full preview.')
    group=ap.add_mutually_exclusive_group()
    group.add_argument('--music',action='store_true',help='Add the original race score and retain the effects-only version')
    group.add_argument('--music-file',help='Music filename relative to project/media')
    args=ap.parse_args()
    # The desktop sets explicit browser paths. A terminal invoking its bundled
    # Python can instead ask Playwright to choose the matching installed build.
    agent=Path.home()/'.box-agent'
    if Path(sys.executable).is_relative_to(agent) and (agent/'browsers').is_dir():
        os.environ.setdefault('PLAYWRIGHT_BROWSERS_PATH',str(agent/'browsers'))
    project=args.project.resolve()
    if args.review and args.action!='render':
        ap.error('--review is for cinema render only')
    if args.action!='init' and args.example:
        ap.error('Use --example with init')
    if args.action!='render' and (args.music or args.music_file is not None):
        ap.error('Use music options with render')
    if args.draft and args.action=='render':
        ap.error('Drafts are for init and preview only')
    if args.action=='init' and args.out and not args.draft:
        ap.error('Use --out with preview or render')
    if args.action=='init':
        if project.exists():
            ap.error('Use a new project directory. Existing projects will not be replaced.')
        if args.out and args.out.exists():
            ap.error('Output directory already exists. Specify a new --out directory.')
        shutil.copytree(ASSETS/'examples'/(args.example or 'starter'),project,
                        ignore=shutil.ignore_patterns('__pycache__','*.pyc','.DS_Store'))
        (project/'media').mkdir(exist_ok=True)
        (project/'lib').mkdir(exist_ok=True)
        config=project/'film.json'
        settings=json.loads(config.read_text(encoding='utf-8'))
        settings['quality']=args.quality or 'detail'
        config.write_text(json.dumps(settings,indent=2,ensure_ascii=False)+'\n',encoding='utf-8')
        print(project/'scene.js',project/'film.json',sep='\n')
        if not args.draft:
            return
    if not all((project/file).is_file() for file in ['film.json','scene.js']):
        ap.error(f'Expected film.json and scene.js in {project}. From the project directory use "." as project.')
    from review import Review
    film=read_film(project,args.quality)
    import cinema
    cinematic=film['quality']=='cinema'
    if cinematic:
        cinema.plan(film)
        stamp=cinema.fingerprint(project,film)
        if args.action=='render':
            notes=cinema.check(args.review,film,stamp)
    elif args.review:
        ap.error('--review requires cinema quality')
    music=None
    if args.music:
        if film.get('soundtrack')!='race':
            ap.error('The bundled score requires the race example. For other scenes use --music-file.')
        music={'generated':'score.wav','db':film.get('musicDb',-4)}
    elif args.music_file is not None:
        music={'file':args.music_file,'db':film.get('musicDb',-4),'duration':film['duration'],'fade':.2}
    out=(args.out or project/('draft' if args.draft else args.action)).resolve()
    if out.exists():
        ap.error('Output directory already exists. Specify a new --out directory.')
    out.mkdir(parents=True)
    preview=args.action!='render'
    review=Review(film,out,preview,args.draft,project=project)
    if cinematic:
        review.project_hash=stamp
        review.visual=None if preview else notes
    try:
        if preview:
            review.finish(shoot(project,film,review,args.software,None))
            if cinematic and not args.draft:
                cinema.prepare(out,film)
        else:
            with tempfile.TemporaryDirectory(dir=out) as tmp:
                encode(project,film,review,args.software,Path(tmp),music)
    except Exception as exc:
        (out/'error.txt').write_text(str(exc),encoding='utf-8')
        raise

if __name__=='__main__':
    main()
