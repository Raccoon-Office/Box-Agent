"""Plugin usage: three.py make PLAN.json --out OUTPUT.mp4 [--archive] [--design FILE.js] for a detail motion plan.
Or: three.py init PROJECT [--example NAME | --model PART.glb | --plan PLAN.json] [--draft]
Use preview PROJECT --out NEW_DIRECTORY before render PROJECT --out NEW_DIRECTORY.
Cinema render also requires --review REVIEWED_PREVIEW. See references/three.md.
Use only for a Three.js project. Canvas drawing selects the host browser internally.
"""
import argparse
import base64
from contextlib import ExitStack
import io
import json
import math
import os
from pathlib import Path
import re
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

def read_settings(path):
    try:
        return json.loads(path.read_text(encoding='utf-8-sig'))
    except json.JSONDecodeError as exc:
        bad=re.match(r'(-?)\.(\d+)',exc.doc[exc.pos:exc.pos+30])
        reason=exc.msg
        if bad:
            fixed=f'{bad[1]}0.{bad[2]}'
            reason=f'JSON 小数点前要有数字，把 {bad[0]} 写成 {fixed}，同时检查其余小数'
        raise ValueError(f'{path.name} line {exc.lineno}, column {exc.colno}: {reason}') from None

def project_entry(project):
    # A motion project stays a motion project even if the author replaces
    # both film.json and the design module. Custom projects have their own
    # scene.js and no motion marker. Preserve that legacy layout.
    path=project/'lib/director.json'
    if not path.exists() and not path.is_symlink():
        return 'scene' if (project/'scene.js').is_file() else 'motion'
    if not path.is_file() or not path.resolve().is_relative_to(project.resolve()):
        raise ValueError('lib/director.json must be a file inside the project')
    config=read_settings(path)
    if not isinstance(config,dict) or config.get('entry')!='motion':
        raise ValueError('lib/director.json 是动作工程标记。请还原为 {"entry":"motion"}，'
                         '保留 film.json 的 actors 和 view。新计划直接用 make plan.json --out 新文件.mp4。')
    return 'motion'


def scene_route(project):
    assets='media' if (project/'media').is_dir() else '.'
    return ('当前入口为独立 scene.js。仅在 film.json 写 actors 不会自动启用内置编排。'
            '自定义或电影版工程继续用 preview 和 render。若为精细版整体运动且每个主体已填 model 或 parts，'
            '可在工程目录另行运行 three.py make film.json --assets '+assets+
            ' --out output/automatic.mp4 --archive --check-plan。仅制作精细版动作计划，不执行原场景脚本。')


def read_film(project,quality=None):
    f=read_settings(project/'film.json')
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
    if project_entry(project)=='motion':
        from actors import prepare_actions
        prepare_actions(f)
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

def stage_file(source,project,name):
    """Freeze each project input on first use, with the same path rules as the ZIP."""
    from package import collect
    dest=project/name
    if dest.is_file() and dest.resolve().is_relative_to(project):
        return
    files=collect(source,[name],exact=True)
    dest.parent.mkdir(parents=True,exist_ok=True)
    shutil.copyfile(files[Path(name).as_posix()],dest)


def stage_motion(source,project):
    # Python reads these outside the browser. Imported modules, textures and
    # models are staged by the route handler, without scanning user directories.
    stage_file(source,project,'film.json')
    for name in ('lib/director.json','lib/design.js'):
        if (source/name).exists() or (source/name).is_symlink():
            stage_file(source,project,name)
    film=read_settings(project/'film.json')
    for key in ('audio','references'):
        items=film.get(key,[])
        if not isinstance(items,list):
            raise ValueError(key+' must be a list')
        for item in items:
            if isinstance(item,dict) and isinstance(item.get('file'),str):
                path=Path(item['file'])
                if path.is_absolute() or '..' in path.parts:
                    raise ValueError(f'Expected a relative file under media/: {path}')
                stage_file(source,project,'media/'+path.as_posix())


def resolve_route(url,project,entry=None,source=None):
    u=urlparse(url)
    if u.scheme!='https' or u.netloc!='studio.invalid':
        raise ValueError('External request blocked')
    name=unquote(u.path).lstrip('/')
    if name in ('runtime.js','studio.js','parts.js') or name.startswith('vendor/'):
        root=ASSETS
    elif name in ('scene.js','lib/motion.js') and (entry or project_entry(project))=='motion':
        # Motion plans use the plugin's director. A custom scene still owns
        # its entire module tree, including its own lib/motion.js.
        root=ASSETS/'examples/motion'
    elif (name=='lib/design.js' and (entry or project_entry(project))=='motion'
          and (project/'lib/director.json').is_file()
          and not (project/name).exists() and not (project/name).is_symlink()):
        # Declarative plans do not need a project script. A real design.js,
        # when supplied, still participates in dependency collection.
        root=ASSETS/'examples/motion'
        name='lib/imported.js'
    elif name=='scene.js' or name.startswith(('media/','lib/')):
        root=project
    elif name.lower().endswith(('.js','.mjs')):
        target='./lib/'+name
        raise ValueError(f'项目脚本 {name!r} 应放在 lib/ 下。移动文件并更新导入路径，'
                         f'从 scene.js 引用时用 {target!r}。')
    else:
        raise ValueError(f'项目资源 {name!r} 无法加载。请把素材放在 media/ 下并更新引用路径。')
    if source and root==project and Path(name).suffix[1:].lower() in MIME:
        stage_file(source,project,name)
    src=(root/name).resolve()
    if not src.is_relative_to(root) or not src.is_file() or src.suffix[1:].lower() not in MIME:
        if name.startswith('media/media/'):
            raise ValueError('Missing project file: '+name+'。素材路径已相对 media/，请检查是否重复写了目录。')
        hint=('。造型脚本用的贴图要在计划 materials 中声明，例如 '
              '{"materials":{"finish":{"maps":{"color":"图片.jpg"}}}}。文件名相对素材目录。'
              if entry=='motion' and name.startswith('media/') else '')
        raise ValueError('Missing/unsupported project file: '+name+hint)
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

def shoot(project,film,review,software,record,*,preflight=False,source=None):
    from playwright.sync_api import sync_playwright
    from PIL import Image
    problems=[]
    loaded=set()
    entry=project_entry(project)
    sources={'film.json'}
    if (project/'lib/director.json').is_file():
        sources.add('lib/director.json')
    if not preflight and entry=='motion':
        unused=[name for name in ('scene.js','lib/motion.js') if ((source or project)/name).is_file()]
        if unused:
            review.issue('内置编排已生效，未执行 '+', '.join(unused)+
                         '。动作和镜头请改 film.json，造型和布景用 lib/design.js。',0,'warning')
    def resolve(route):
        url=route.request.url
        if url==HOST+'/':
            route.fulfill(content_type='text/html',body=HTML)
            return
        try:
            file=resolve_route(url,project,entry,source)
            route.fulfill(content_type=MIME[file.suffix[1:].lower()],path=str(file))
            if file.is_relative_to(project/'media'):
                loaded.add(file.relative_to(project/'media').as_posix())
            if file==project/'scene.js' or file.is_relative_to(project/'lib'):
                sources.add(file.relative_to(project).as_posix())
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
            meta['entry']=entry
            meta['browser']=browser_name
            meta['captureSize']=[w,h]
            meta.update(quality=film['quality'],renderSize=[rw,rh],samples=samples,
                        captureFormat='png' if review.preview or film['losslessCapture'] else 'jpeg')
            if not preflight:
                print(browser_name,'Three.js',meta['revision'],meta['gpu'],film['quality'],f'{rw}x{rh}',flush=True)
            if not preflight and meta.get('subjectSizes'):
                print('主体尺寸 [X, Y, Z]，原始与缩放后',json.dumps(meta['subjectSizes'],ensure_ascii=False),flush=True)
                if any(isinstance(item, dict) and 'defaultPath' in item for item in meta['subjectSizes']):
                    print('所有主体都未填位置，已按中间机位从左到右分开。需要前后层次时，将上面的 defaultPath'
                          ' 分别写进每个主体的 path，调整 X 和 Z。需上下叠放时给上层主体填 on 指向下层 id。',flush=True)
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
                if entry=='motion' and not review.preview and r.get('subjectMotion'):
                    review.pose_changes.append(any(m['lastMoveFrame']==index for m in r['subjectMotion']))
                if review.preview:
                    review.frame(index,Image.open(io.BytesIO(data)))
                else:
                    record.write(data)
                    if index%film['fps']==0:
                        print(f"frame {index}/{film['frames']}",flush=True)
            fail_fast(film['frames']-1)
            if r.get('subjectMotion'):
                meta['subjectMotion']=r['subjectMotion']
                print('subjectMotion', '抽帧估计' if review.preview else '逐帧实测',
                      '水平路程、累计转角（度）、离地范围、落地帧。按要求核对是否漏掉位移或转动。',
                      json.dumps(meta['subjectMotion'],ensure_ascii=False),flush=True)
                if isinstance(r['subjectMotion'],list):
                    measurements=[m for m in r['subjectMotion'] if isinstance(m,dict)]
                    for item in measurements:
                        tilt=item.get('peakTilt')
                        if isinstance(tilt,dict) and tilt.get('side') in ('left','right','centre'):
                            side={'left':'画面左侧','right':'画面右侧','centre':'主体中线附近'}[tilt['side']]
                            print(f"{item.get('id')} 第 {tilt.get('frame')} 帧压低的是{side}的 {tilt.get('lower')} 端，"
                                  '相反一端正在抬高。请看这一帧确认方向。单轴倾斜反了就把角度取反，或改用 turn.lower。')
                            if entry=='motion':
                                print('这是倾斜。若想直立转向，改用 yaw 的 [秒,角度] 行代替 turn，保持 Y 轴向上。')
                    if entry=='motion' and len(film.get('view',[]))>1:
                        start,end=film['view'][0][1],film['view'][-1][1]
                        print(f'计划机位方位角从 {start:g}° 到 {end:g}°，净变化 {end-start:g}°。'
                              '若绕拍角度有误，改 view 的方位角，四分之一圈相差 90°，半圈相差 180°。')
                    if any('endAzimuth' in m for m in measurements):
                        print('startAzimuth 和 endAzimuth 是首尾相机相对主体的水平角。0° 看向原模型 +Z 面，'
                              '90° 看向 +X 面，−90° 看向 −X 面，±180° 看向 −Z 面。')
                    if any('nearRank' in m for m in measurements):
                        print('leftRank 和 nearRank 分别是从左、从近数的名次范围。[1,1] 表示始终第一。'
                              '对照要求检查前后次序，调整各自的 path 或 view。正面机位下，+Z 更近。')
                    if any(m.get('supportRise') for m in measurements):
                        print('supportRise 是中心下方布景高于物体底部的最大实测值。若发生穿插，'
                              '将支撑面相应降低，或把 groundY 设为实际台面高度，重新预览。')
            meta['loadedMedia']=sorted(loaded)
            if not review.preview:
                sources.update('media/'+name for name in loaded)
                meta['projectFiles']=sorted(sources)
            return meta
        finally:
            browser.close()

def encode(project,film,review,software,temp,music,*,source=None):
    from review import Review, verify
    from soundtrack import assemble
    ff=tool('ffmpeg')
    probe=tool('ffprobe')
    # Keep seeks, loaded assets and tentative findings out of the actual capture.
    checked=shoot(project,film,Review(film,review.out),software,None,preflight=True,source=source)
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
            meta=shoot(project,film,review,software,enc.stdin,source=source)
        finally:
            enc.stdin.close()
        if enc.wait():
            raise ValueError('FFmpeg could not encode video')
    # Sound and reference images are read in Python, outside the browser.
    sources=set(meta['projectFiles'])
    for entry in [*film['audio'],*film.get('references',[]),music]:
        if isinstance(entry,dict) and isinstance(entry.get('file'),str):
            path=(project/'media'/entry['file']).resolve()
            if path.is_relative_to(project/'media') and path.is_file():
                sources.add(path.relative_to(project).as_posix())
    meta['projectFiles']=sorted(sources)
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
    return meta


def render_summary(meta,out):
    if meta['entry']=='motion':
        print('这是完整的内置动作工程。看过成片后可直接交付。'
              '需要归档时，按实际清单用 package.py --include，无需重做成片。')
        print('projectFiles',json.dumps(meta['projectFiles'],ensure_ascii=False))
    print(out/'video.mp4')


def display(path):
    return path.relative_to(Path.cwd()) if path.is_relative_to(Path.cwd()) else path


def deliver(project,out,target,archive,meta):
    """Publish only checked frames. The input and inspection remain available on failure."""
    if archive:
        from package import package
        package(project,meta['projectFiles'],display(archive),exact=True)
    with (out/'video.mp4').open('rb') as source, target.open('xb') as stream:
        try:
            shutil.copyfileobj(source,stream)
            stream.flush()
        except BaseException:
            stream.close()
            target.unlink(missing_ok=True)
            raise
    print('成片',display(target))
    print('可编辑工程',display(archive or project))
    report=read_settings(out/'review.json')
    width,height=report['size']
    print(f"逐帧预检和解码通过。H.264，{width}×{height}，{report['fps']} fps，"
          f"{report['framesChecked']} 帧，{report['seconds']:g} 秒，{report['audio'] or '静音'}。")
    if archive:
        print('ZIP 已回读，文件清单和完整性校验通过。解压后可用同一插件 make 工程目录 --out 新文件.mp4。')
        print('projectFiles',json.dumps(meta['projectFiles'],ensure_ascii=False))
    print('用 inspect_images 一次查看以下成片拼图。')
    print(*(display(p) for p in sorted([*out.glob('review-*.jpg'),*out.glob('compare-*.jpg')])),sep='\n')
    if any(m.get('airborneStarts') for m in report.get('subjectMotion',[])):
        print(f"帧号从 0 开始，每秒 {report['fps']} 帧。airborneStarts 是每次离开支撑面的首帧，"
              'landings 是重新接触的首帧，末次未落地则少一项。按这两列核对先后与重叠。')
    holds=[x.get('sample',{}) for x in report['findings']
           if x['reason'].startswith('possible freeze')]
    if holds:
        print('possible freeze 表示画面变化小。poseChanges 是这段内主体位姿发生变化的帧数。'
              '对照拼图确认停顿、停稳或微动符合要求，检查运动中途是否意外静止。')
        if all(x.get('poseChanges')==0 for x in holds):
            print('这些区间的主体实测静止。若符合要求的停留时间，确认画面后即可交付，保留停顿。')
    print('用 subjectMotion 的逐帧位姿核对动作，lastMoveFrame 是最后一次变化的帧号。'
          '用拼图看外形、材质和构图。压缩像素的轻微波动不能判定物体移动。'
          '达标后直接交付上述文件，无需重复验证、打包或改写脚本。')
    print('上述数据可直接作为验收依据。有明确缺陷才重做，保留可用版本，优先只改提示的计划字段，用新文件名导出。')
    if 'lib/design.js' in meta['projectFiles']:
        print('造型函数返回的网格会取代该主体的 parts。若自写脚本造成遮挡、悬空或光照问题，'
              '可以用完整的 parts 或 model 搭配 surface，去掉 --design 再出片。')


def fresh_folder(target,suffix):
    # Keep failed inspections and earlier edits intact on retries.
    base=target.with_name(target.stem+suffix)
    path=base
    i=1
    while path.exists() or path.is_symlink():
        i+=1
        path=base.with_name(base.name+f'-{i}')
    return path


def main(argv=None,*,default_make=False):
    # Keep the shortcut and the director on the same grammar, including
    # explicit subcommands printed in --help and recovery instructions.
    ap=argparse.ArgumentParser(description=(
        '默认直接制作。PLAN.json --out NEW.mp4 --archive --check-plan。'
        '仅抽帧预览用 init PROJECT --plan PLAN.json --draft。' if default_make else None))
    options=dict(nargs='?',default='make') if default_make else {}
    ap.add_argument('action',choices=['make','init','preview','render'],**options)
    ap.add_argument('project',type=Path,help='For make, supply a plan JSON or motion project. Otherwise a project folder.')
    ap.add_argument('--archive',action='store_true',help='make: also save the loaded project files as a ZIP')
    ap.add_argument('--check-plan',action='store_true',help='make PLAN.json: check layout, dimensions and contact times before rendering')
    ap.add_argument('--example',choices=['starter','orrery','race','product','motion'])
    inputs=ap.add_mutually_exclusive_group()
    inputs.add_argument('--plan',type=Path,
                        help='Init a motion project from film JSON, copying its local GLBs and surface maps')
    inputs.add_argument('--model',type=Path,help='Init an editable motion project to inspect a local GLB')
    ap.add_argument('--design',type=Path,help='Explicit local build/decorate module for a motion plan, saved as lib/design.js')
    ap.add_argument('--assets',type=Path,help='Base directory for --plan inputs (default: beside the JSON)')
    ap.add_argument('--quality',choices=PROFILES,help='Set on init (default: detail), override for one preview/render')
    ap.add_argument('--out',type=Path)
    ap.add_argument('--review',type=Path,help='Cinema render: reviewed preview directory')
    ap.add_argument('--software',action='store_true')
    ap.add_argument('--draft',action='store_true',
                    help='Sample up to 12 frames on init or preview. Cinema render still requires a full preview.')
    group=ap.add_mutually_exclusive_group()
    group.add_argument('--music',action='store_true',help='Add the original race score and retain the effects-only version')
    group.add_argument('--music-file',help='Music filename relative to project/media')
    with ExitStack() as staging:
        args=ap.parse_intermixed_args(argv) if default_make else ap.parse_args(argv)
        execute(ap,args,staging)


def execute(ap,args,staging):
    # The desktop sets explicit browser paths. A terminal invoking its bundled
    # Python can instead ask Playwright to choose the matching installed build.
    agent=Path.home()/'.box-agent'
    if Path(sys.executable).is_relative_to(agent) and (agent/'browsers').is_dir():
        os.environ.setdefault('PLAYWRIGHT_BROWSERS_PATH',str(agent/'browsers'))
    project=args.project.resolve()
    target=archive=original=None
    if args.action!='render' and (args.music or args.music_file is not None):
        ap.error('Use music options with render. 用 make 时请在 film.json 的 audio 中声明音轨，解压后即可直接重建。')
    if args.check_plan and (args.action!='make' or project.is_dir()):
        ap.error('--check-plan is for make PLAN.json')
    if args.action=='make':
        if args.draft:
            ap.error('制作 MP4 请去掉 --draft，成片自带检查拼图。'
                     '只要预览时另用 init PROJECT --plan PLAN.json --draft。')
        if not args.out or args.out.suffix.lower()!='.mp4':
            ap.error('make PLAN.json --out NEW.mp4 [--archive]')
        if args.model or args.plan or args.example or args.review or args.quality:
            ap.error('make uses the supplied plan directly. For a preview use init PROJECT --plan PLAN.json --draft.')
        target=args.out.absolute()
        if args.archive:
            archive=target.with_name(target.stem+'-source.zip')
        for path in (target,archive):
            if path and (path.exists() or path.is_symlink()):
                ap.error(f'{path} already exists. Choose a new --out path.')
        if project.is_dir():
            if not (project/'film.json').is_file():
                ap.error('make expects a motion plan JSON or a motion project with film.json.')
            if project_entry(project)!='motion':
                ap.error(scene_route(project))
            if archive:
                original=project
                work=staging.enter_context(tempfile.TemporaryDirectory(prefix='motion-project-'))
                project=Path(work).resolve()
                try:
                    stage_motion(original,project)
                except ValueError as exc:
                    ap.error(str(exc))
            args.action='render'
            args.out=fresh_folder(target,'-check')
        else:
            args.plan=project
            args.action='init'
            args.out=None
            if archive:
                # Keep one authoring source, the plan, and one portable copy,
                # the checked ZIP. Checks survive even when rendering fails.
                work=staging.enter_context(tempfile.TemporaryDirectory(prefix='motion-plan-'))
                project=Path(work).resolve()/'project'
            else:
                project=fresh_folder(target,'-project')
    elif args.archive:
        ap.error('--archive is for make only')
    if args.review and args.action!='render':
        ap.error('--review is for cinema render only')
    if args.action!='init' and args.example:
        ap.error('Use --example with init')
    if args.plan or args.model:
        if args.action!='init' or args.example not in (None,'motion'):
            ap.error('--plan and --model are for motion init only')
        args.example='motion'
    if args.design and (not args.plan or args.design.suffix.lower()!='.js' or not args.design.is_file()):
        ap.error('Use --design FILE.js with make PLAN.json or init PROJECT --plan PLAN.json')
    if args.assets and not args.plan:
        ap.error('Use --assets with --plan')
    if args.draft and args.action=='render':
        ap.error('Drafts are for init and preview only')
    if args.action=='init' and args.out and not args.draft:
        ap.error('Use --out with preview or render')
    if args.action=='init':
        if project.exists():
            ap.error('Use a new project directory. Existing projects will not be replaced. '
                     '已有动作工程用 make 工程目录。只有造型文件时用 make 计划.json --design 造型.js --out 新文件.mp4。')
        if args.out and args.out.exists():
            ap.error('Output directory already exists. Specify a new --out directory.')
        args.example=args.example or 'motion'
        example=ASSETS/'examples'/args.example
        try:
            settings=read_settings(args.plan or example/'film.json')
            sources={}
            if args.model or args.plan:
                from actors import check_plan,motion_sources
            if args.model:
                # Only the camera moves for inspection. Keep the original
                # model axes visible so authors can choose a side or tilt.
                settings['actors']=[dict(id='subject',model=args.model.name,size=1,
                                         path=[[0,0,0]],lift=[[0,0]],turn=[[0,0,0,0]])]
                settings['view']=[[settings['duration']*i/4,90*i,12,.92] for i in range(5)]
                settings['review']=[]
                sources=motion_sources(settings,args.model.parent.resolve())
            elif args.plan:
                sources=motion_sources(settings,(args.assets or args.plan.parent).resolve(),
                                       design=bool(args.design))
                if args.check_plan:
                    check_plan(settings,design=bool(args.design))
                if target:
                    if settings.get('quality','detail')!='detail':
                        raise ValueError('make handles detail. For cinema use init PROJECT --plan PLAN.json, '
                                         'full preview and render --review REVIEWED_DIRECTORY.')
                    if not args.design and not all('model' in a or a.get('parts') for a in settings['actors']):
                        raise ValueError('make: each actor needs a model or parts. 地面使用顶层 surface。'
                                         '有附件用 model，搭造型用 parts。已有造型函数加 --design 造型.js，'
                                         '所需贴图放计划的 materials 中。已有动作工程可直接 make 工程目录。')
        except (OSError,ValueError) as exc:
            ap.error(str(exc))
        if args.example=='motion':
            (project/'lib').mkdir(parents=True)
            (project/'lib/director.json').write_text('{"entry":"motion"}\n',encoding='utf-8')
            imported=all('model' in a for a in settings['actors'])
            ready=all('model' in a or 'parts' in a for a in settings['actors'])
            if args.design:
                shutil.copyfile(args.design,project/'lib/design.js')
            elif not target:
                template='imported.js' if ready else 'design.js'
                shutil.copyfile(example/'lib'/template,project/'lib/design.js')
        else:
            shutil.copytree(example,project,
                            ignore=shutil.ignore_patterns('__pycache__','*.pyc','.DS_Store'))
            print(project/'scene.js')
        (project/'media').mkdir(exist_ok=True)
        (project/'lib').mkdir(exist_ok=True)
        for name,source in sources.items():
            asset=project/'media'/name
            asset.parent.mkdir(parents=True,exist_ok=True)
            shutil.copyfile(source,asset)
        config=project/'film.json'
        settings['quality']=args.quality or settings.get('quality','detail')
        config.write_text(json.dumps(settings,indent=2,ensure_ascii=False)+'\n',encoding='utf-8')
        if not target:
            print(config)
        if args.example=='motion' and not target:
            print('编辑 film.json 的 actors。path 控制平移，turn 控制角度，lift 控制离地或编排跳跃、落下和回弹。'
                  'view 控制跟拍。布景放在 lib/design.js 的 decorate 中。'
                  '工程已选择内置接地和跟拍，添加 scene.js 不会切换入口。'
                  '直接 preview 或 render。见 references/actors.md。')
            if imported:
                print('所有主体均直接加载 model 文件。动作只写在 film.json 的 actors 中，'
                      '不会调用 lib/design.js 里的 build 或 seek。')
            elif args.design:
                print('造型已保存到 lib/design.js。后续修改此文件或重新用原计划和 --design 导出。')
            elif not ready:
                print('已有示意物。改 film.json 中的 actors，每个主体选择 parts 或 model，'
                      '地面用 surface。只有两者都不能表达的独立造型才用 lib/design.js 的 build。')
            if settings['quality']=='detail' and not args.draft:
                print('普通镜头填好后运行 three.py make',display(project),'--out output/name.mp4 --archive。')
        if target:
            args.action='render'
            if archive:
                args.out=fresh_folder(target,'-check')
        elif not args.draft:
            return
    if not (project/'film.json').is_file():
        ap.error(f'Expected film.json in {project}. From the project directory use "." as project.')
    from review import Review
    try:
        film=read_film(project,args.quality)
    except ValueError as exc:
        ap.error(str(exc))
    import cinema
    cinematic=film['quality']=='cinema'
    if not cinematic and project_entry(project)=='scene':
        if film.get('actors'):
            print(scene_route(project),flush=True)
        elif args.action=='preview':
            print('当前由独立 scene.js 控制动作。自定义工程可继续预览和渲染。若仅需整体运动或运镜，'
                  '保留此目录，在素材旁另写 plan.json，主体用 model 或 parts，台面用 surface，'
                  '直接运行 three.py make plan.json --out output/automatic.mp4 --archive --check-plan。',flush=True)
    if cinematic:
        if target:
            ap.error('Cinema requires full preview and render --review REVIEWED_DIRECTORY.')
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
            meta=shoot(project,film,review,args.software,None)
            if args.model:
                axes=['+Z','+X','-Z','-X']
                meta['inspectionViews']=[{'frame':round(film['view'][i][0]*film['fps']),
                                          'from':axis,'left':axes[i-1],'right':axes[(i+1)%4]}
                                         for i,axis in enumerate(axes)]
                print('inspectionViews 原始朝向，from 是机位，left 和 right 分别是画面左右两端',
                      json.dumps(meta['inspectionViews'],ensure_ascii=False))
            review.finish(meta)
            if args.model:
                print('此预览只展示原始朝向。普通新片下一步写 plan.json，保留原 model 文件名，直接 '
                      'make plan.json --out output/name.mp4 --archive。可在同一计划加 surface 贴图和 lighting。'
                      '倾斜用 turn.lower 和 turn.keys。固定轴滚动只填原模型的 rollAxis（x、y 或 z）'
                      '和直线 path，内置接地和旋转。无需改模型或自写脚本。')
            elif not cinematic and meta['entry']=='motion':
                print('核对主体、动作和镜头。满足要求时用 three.py make',display(project),
                      '--out output/name.mp4 --archive 直接交付，无需另建场景或重复预览。')
            if cinematic and not args.draft:
                cinema.prepare(out,film)
        else:
            with tempfile.TemporaryDirectory(dir=out) as tmp:
                meta=encode(project,film,review,args.software,Path(tmp),music,source=original)
            if target:
                deliver(project,out,target,archive,meta)
            else:
                render_summary(meta,out)
    except Exception as exc:
        (out/'error.txt').write_text(str(exc),encoding='utf-8')
        if target and args.design and all('model' in a or a.get('parts') for a in film['actors']):
            print('计划中的每个主体已有 model 或 parts。若错误来自自写脚本，可以先去掉 --design，'
                  '直接用原计划的造型和内置布景。地面贴图放在 surface。',file=sys.stderr)
        raise

if __name__=='__main__':
    main()
