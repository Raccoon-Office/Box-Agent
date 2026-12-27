"""Local, frame-aligned assembly of video, stills, transparent titles and sound."""
import argparse
from functools import lru_cache
import json
import math
import os
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import tempfile

IMAGES={'.jpg','.jpeg','.png','.webp'}
VIDEO={'.mp4':'mov','.mov':'mov','.m4v':'mov','.webm':'matroska','.mkv':'matroska','.avi':'avi'}
AUDIO={'.wav':'wav','.mp3':'mp3','.m4a':'mov','.flac':'flac','.aac':'aac','.ogg':'ogg'}
RATE=48000
LIMITER='alimiter=attack=1:limit=0.94:level=0'


def tool(name):
    path=os.environ.get('HYPERFRAMES_'+name.upper()+'_PATH') or shutil.which(name)
    if not path:
        raise ValueError('找不到 '+name+'，请检查小浣熊视频运行环境')
    return path


def number(item,key,default=None,low=0):
    val=item.get(key,default)
    if type(val) not in (int,float) or not math.isfinite(val) or val<low:
        raise ValueError(f'请检查 {item.get("file","timeline.json")} 的 {key}')
    return val


def entries(data,key):
    seq=data.get(key,[])
    if not isinstance(seq,list) or not all(isinstance(x,dict) for x in seq):
        raise ValueError(key+' 应为对象数组')
    return seq


def source(root,item,cache):
    name=item.get('file')
    if not isinstance(name,str) or not name or Path(name).is_absolute():
        raise ValueError('file 应为工程内的相对路径')
    path=(root/name).resolve()
    if not path.is_relative_to(root) or not path.is_file():
        raise ValueError('找不到工程内的素材 '+name)
    if path not in cache:
        ext=path.suffix.lower()
        if ext in IMAGES:
            opt=['-f','image2','-pattern_type','none']
        elif ext in VIDEO or ext in AUDIO:
            opt=['-f',VIDEO.get(ext) or AUDIO[ext]]
        else:
            raise ValueError('不支持的素材格式 '+name)
        # Specify a local demuxer. A playlist should never open remote or nested inputs.
        opt=['-protocol_whitelist','file',*opt,'-i',str(path)]
        raw=subprocess.check_output([tool('ffprobe'),'-v','error','-show_streams',
                                     '-show_format','-of','json',*opt])
        info=json.loads(raw)
        streams={k:next((s for s in info['streams'] if s['codec_type']==k),None)
                 for k in ('video','audio')}
        cache[path]=dict(path=path,options=opt,ext=ext,length=info['format'].get('duration'),
                         origin=float(info['format'].get('start_time',0)),**streams)
    return cache[path]


def stream_delay(src,kind):
    # FFmpeg seeks relative to the container, not the first packet of each stream.
    stream=src[kind]
    if src['ext'] not in VIDEO or not stream or 'start_time' not in stream:
        return 0
    return max(0,float(stream['start_time'])-src['origin'])


def available(src,kind,offset):
    value=src[kind].get('duration') or src['length']
    if value in (None,'N/A'):
        return None
    seconds=float(value)-offset
    if src[kind].get('duration'):
        seconds+=stream_delay(src,kind)
    if seconds<=0:
        raise ValueError('素材起点 in 应小于源片长')
    return seconds


def fades(item,duration):
    a=number(item,'fadeIn',0)
    b=number(item,'fadeOut',0)
    if a+b>duration+1e-6:
        raise ValueError(item['file']+' 的淡入淡出时间超过可用时长')
    return a,b


def plan(root,data,fps,width,height):
    shots,overlays,audio=[],[],[]
    cache={}
    elapsed=0
    stop=0
    for item in entries(data,'shots'):
        src=source(root,item,cache)
        if not src['video'] or src['ext'] in AUDIO:
            raise ValueError('镜头需要图片或视频 '+item['file'])
        start=stop
        elapsed+=number(item,'duration')
        stop=round(elapsed*fps)
        if stop<=start:
            raise ValueError('镜头短于一帧 '+item['file'])
        offset=number(item,'in',0)
        if item.get('fit','cover') not in ('contain','cover'):
            raise ValueError('fit 仅支持 contain 或 cover')
        if type(item.get('mute',False)) is not bool:
            raise ValueError('mute 请用 true 或 false')
        if src['ext'] in IMAGES:
            if offset:
                raise ValueError('静图无需设置 in')
            zoom=item.get('zoom',[1,1])
            if not isinstance(zoom,list) or len(zoom)!=2 or not all(
                    type(x) in (int,float) and 1<=x<=10 for x in zoom):
                raise ValueError('zoom 需要两个 1 至 10 之间的倍率')
        else:
            if 'zoom' in item:
                raise ValueError('zoom 只适用于静图')
            left=available(src,'video',offset)
            if left is not None and item['duration']>left+1/fps:
                raise ValueError(f'{item["file"]} 从 in 起只有 {left:.3f} 秒，短于镜头需求')
            if src['audio'] and not item.get('mute'):
                audio.append((src,item,start/fps,offset,(stop-start)/fps,'source'))
        shots.append((src,item,start,stop))
    if not shots:
        raise ValueError('shots 至少需要一个镜头')
    for item in entries(data,'overlays'):
        src=source(root,item,cache)
        v=src['video']
        if src['ext']!='.png' or not v or v['width']*height!=v['height']*width:
            raise ValueError('叠加层需为与画幅等比例的透明 PNG '+item['file'])
        at=number(item,'start',0)
        duration=number(item,'duration')
        first,end=round(at*fps),round((at+duration)*fps)
        if not first<end<=stop:
            raise ValueError('叠加层时间超出成片或不足一帧 '+item['file'])
        overlays.append((src,first,end,*fades(item,duration)))
    for item in entries(data,'audio'):
        src=source(root,item,cache)
        role=item.get('role','effect')
        if not src['audio'] or role not in ('effect','voice','music'):
            raise ValueError('需要声音轨，role 可用 effect、voice 或 music '+item['file'])
        start=number(item,'start',0)
        offset=number(item,'in',0)
        left=available(src,'audio',offset)
        duration=min(number(item,'duration',stop/fps),stop/fps-start)
        if left is not None:
            duration=min(left,duration)
        if duration<=0:
            raise ValueError('声音时长必须大于零且在片内 '+item['file'])
        audio.append((src,item,start,offset,duration,role))
    for _,item,_,_,duration,_ in audio:
        number(item,'db',0,-120)
        fades(item,duration)
    return shots,overlays,audio


def command():
    return [tool('ffmpeg'),'-nostdin','-v','error','-xerror','-n']


def render_shot(path,shot,overlays,w,h,fps):
    src,item,start,end=shot
    n=end-start
    still=src['ext'] in IMAGES
    args=command()
    if still:
        args+=['-framerate',str(fps)]
    else:
        args+=['-ss',str(item.get('in',0)),'-t',str(n/fps+1/fps)]
    args+=src['options']
    a,b=item.get('zoom',[1,1])
    zoom=(a,b)!=(1,1)
    # Larger 4:4:4 stills reduce integer crop jitter during slow camera moves.
    mul=2 if zoom and max(w,h)<=2560 else 1
    x,y=w*mul,h*mul
    cover=item.get('fit','cover')=='cover'
    mode='increase' if cover else 'decrease'
    fit=(f'crop={x}:{y}' if cover else f'pad={x}:{y}:(ow-iw)/2:(oh-ih)/2:black')
    vf=(f'[0:v:0]scale={x}:{y}:force_original_aspect_ratio={mode}:force_divisible_by=2:'
        f'flags=lanczos:out_color_matrix=bt709:out_range=tv,{fit},setsar=1,')
    if zoom:
        z=f'{a}+({b}-{a})*(1-cos(PI*on/{max(1,n-1)}))/2'
        vf+=f"format=yuv444p,zoompan=z='{z}':x='(iw-iw/zoom)/2':y='(ih-ih/zoom)/2':d={n}:s={w}x{h}:fps={fps},"
    elif still:
        vf+=f'tpad=stop_mode=clone:stop={n},'
    else:
        vf+=f'fps={fps}:start_time=0,tpad=stop_mode=clone:stop={fps},'
    graph=[vf+f'trim=end_frame={n},setpts=N/({fps}*TB),format=yuv420p[v0]']
    index=0
    for image,at,until,fade_in,fade_out in overlays:
        if until<=start or at>=end:
            continue
        index+=1
        args+=['-framerate',str(fps),*image['options']]
        count=min(end,until)-at
        layer=(f'[{index}:v:0]scale={w}:{h}:out_color_matrix=bt709:out_range=tv,format=yuva420p,'
               f'loop=loop={count-1}:size=1:start=0,')
        for typ,time in [('in',fade_in),('out',fade_out)]:
            if time:
                span=max(1,round(time*fps))
                begin=0 if typ=='in' else max(0,until-at-span)
                layer+=f'fade=t={typ}:s={begin}:n={span}:alpha=1,'
        skip=max(0,start-at)
        layer+=f'trim=start_frame={skip},setpts=(N+{max(0,at-start)})/({fps}*TB)[o{index}]'
        graph.extend([layer,f'[v{index-1}][o{index}]overlay=eof_action=pass:repeatlast=0[v{index}]'])
    args+=['-filter_complex',';'.join(graph),'-map',f'[v{index}]','-an','-frames:v',str(n),
           '-c:v','libx264','-crf','16','-preset','fast','-pix_fmt','yuv420p','-r',str(fps),
           '-colorspace','bt709','-color_trc','bt709','-color_primaries','bt709',str(path)]
    subprocess.run(args,check=True)
    frames=subprocess.check_output([tool('ffprobe'),'-v','error','-select_streams','v:0',
        '-show_entries','stream=nb_frames','-of','csv=p=0',str(path)]).strip()
    if frames!=str(n).encode():
        raise ValueError('镜头帧数不足，检查素材时长和起点 '+item['file'])


@lru_cache(maxsize=4)
def limiter_delay(ffmpeg,rate,limiter):
    # The attack window need not equal the delay. Measure a quiet stereo
    # impulse once per configuration, before AAC priming and padding.
    pulse=struct.pack('<ff',0.25,0.25)
    pcm=subprocess.check_output([ffmpeg,'-nostdin','-v','error','-f','f32le',
        '-ar',str(rate),'-ac','2','-i','pipe:0','-af',limiter,'-f','f32le','pipe:1'],
        input=pulse+bytes(len(pulse)*(rate//100)))
    frames=struct.iter_unpack('<ff',pcm)
    peak,delay=max(((abs(left),i) for i,(left,_) in enumerate(frames)),default=(0,0))
    if not peak:
        raise ValueError('未检测到限幅器的校准信号，请检查 FFmpeg 音频滤镜')
    return delay


def mix(path,listing,audio,length):
    args=command()+['-f','concat','-safe','1','-i',str(listing)]
    samples=round(length*RATE)
    graph=[f'anullsrc=r={RATE}:cl=stereo,atrim=end_sample={samples}[a0]']
    for i,(src,item,start,offset,duration,role) in enumerate(audio,1):
        # Seeking before the first video keyframe can discard leading audio.
        # In that interval decode from the start, then trim on the shared clock.
        prefix=0
        if offset<stream_delay(src,'video'):
            prefix=offset
        elif offset:
            args+=['-ss',str(offset)]
        args+=['-t',str(duration+prefix),*src['options']]
        clock=':first_pts=0' if src['ext'] in VIDEO else ''
        first=round(prefix*RATE)
        af=(f'[{i}:a:0]aresample={RATE}{clock},aformat=sample_fmts=fltp:channel_layouts=stereo,'
            f'atrim=start_sample={first}:end_sample={first+round(duration*RATE)},'
            f'asetpts=PTS-STARTPTS,volume={item.get("db",0)}dB,')
        fade_in,fade_out=fades(item,duration)
        if fade_in:
            af+=f'afade=t=in:d={fade_in},'
        if fade_out:
            af+=f'afade=t=out:st={duration-fade_out}:d={fade_out},'
        graph.append(af+f'adelay={round(start*RATE)}S:all=1[a{i}]')
    labels=''.join(f'[a{i}]' for i in range(len(audio)+1))
    delay=limiter_delay(args[0],RATE,LIMITER) if audio else 0
    pad=f'apad=pad_len={delay},' if delay else ''
    protect=f'{pad}{LIMITER},' if audio else ''
    graph.append(labels+f'amix=inputs={len(audio)+1}:duration=first:normalize=0,'
                 f'{protect}atrim=start_sample={delay}:end_sample={samples+delay},'
                 'asetpts=PTS-STARTPTS[mix]')
    args+=['-filter_complex',';'.join(graph),'-map','0:v:0','-map','[mix]','-c:v','copy',
           '-c:a','aac','-b:a','224k','-ar',str(RATE),'-ac','2','-movflags','+faststart',str(path)]
    subprocess.run(args,check=True)


def overlay_edges(path):
    # Inspect the actual transparent layer, not the footage underneath it.
    from PIL import Image, ImageChops
    edges=[]
    try:
        with Image.open(path,formats=['PNG']) as im:
            w,h=im.size
            if w*h>8192**2:
                return []
            boxes={'上':(0,0,w,1),'下':(0,h-1,w,h),'左':(0,0,1,h),'右':(w-1,0,w,h)}
            for side,box in boxes.items():
                # Premultiply alpha so hidden colors don't count. A solid band
                # crossing the edge has at most two transitions, unlike strokes.
                line=im.crop(box).convert('RGBA').convert('RGBa')
                shifted=ImageChops.offset(line,1,1)
                diff=ImageChops.difference(line,shifted)
                if any(sum(c.histogram()[48:])>=6 for c in diff.split()):
                    edges.append(side)
    except (OSError,ValueError,Image.DecompressionBombError):
        # A format understood by FFmpeg may be unreadable in Pillow.
        return []
    return edges


def overlay_warnings(overlays):
    seen={}
    sides={}
    for i,(src,*_) in enumerate(overlays,1):
        path=src['path']
        if path not in seen:
            seen[path]=overlay_edges(path)
        for side in seen[path]:
            sides.setdefault(side,[]).append(str(i))
    for side,ids in sides.items():
        numbers='、'.join(ids[:12])+(' 等' if len(ids)>12 else '')
        yield (f'第 {numbers} 个叠加层的{side}边缘有密集笔画或纹理，请确认字幕或标记是否被裁切。'
               '若有裁切，请将文字框移入画面或重绘叠加层')


def assemble(project,out,timeline=None,checks=()):
    timeline=timeline or project/'timeline.json'
    if not timeline.resolve().is_relative_to(project):
        raise ValueError('timeline.json 必须位于工程内')
    data=json.loads(timeline.read_text(encoding='utf-8-sig'))
    if not isinstance(data,dict):
        raise ValueError('timeline.json 应为对象')
    w,h,fps=(data.get(k,v) for k,v in [('width',1920),('height',1080),('fps',30)])
    if any(type(v)!=int or v%2 or not 2<=v<=8192 for v in (w,h)) or type(fps)!=int or not 1<=fps<=120:
        raise ValueError('宽高应为 2 至 8192 的偶数，fps 应为 1 至 120 的整数')
    if out.exists():
        raise ValueError('输出目录已存在，请更换 --out 编号')
    shots,overlays,audio=plan(project,data,fps,w,h)
    out.mkdir(parents=True)
    length=shots[-1][3]/fps
    with tempfile.TemporaryDirectory(dir=out) as tmp:
        root=Path(tmp)
        listing=root/'shots.txt'
        with listing.open('w',encoding='ascii') as seq:
            for i,shot in enumerate(shots,1):
                print(f'镜头 {i}/{len(shots)}',shot[1]['file'],flush=True)
                path=root/f'{i:05}.mp4'
                render_shot(path,shot,overlays,w,h,fps)
                # The container duration rounds up to milliseconds. Use actual
                # frame boundaries so concatenation never accumulates that drift.
                begin,end=shot[2:]
                microseconds=round(end*1_000_000/fps)-round(begin*1_000_000/fps)
                seq.write(f'file {path.name}\nduration {microseconds/1_000_000:.6f}\n')
        mix(root/'video.mp4',listing,audio,length)
        effects=[a for a in audio if a[-1]!='music']
        if len(effects)!=len(audio):
            mix(root/'effects.mp4',listing,effects,length)
            (root/'effects.mp4').rename(out/'effects.mp4')
        (root/'video.mp4').rename(out/'video.mp4')
    try:
        verify=[sys.executable,'-B',str(Path(__file__).with_name('verify.py'))]
        for note in overlay_warnings(overlays):
            verify+=['--overlay-warning',note]
        subprocess.run([*verify,str(out/'video.mp4'),'--timeline',str(timeline)],check=True)
        if (out/'effects.mp4').is_file():
            subprocess.run([*verify,str(out/'effects.mp4'),'--timeline',str(timeline),
                            '--out',str(out/'effects-review')],check=True)
        if checks:
            subprocess.run([sys.executable,'-B',str(Path(__file__).with_name('motion_check.py')),
                            str(out/'video.mp4'),*checks,'--out',str(out/'motion')],check=True)
    except BaseException:
        for name in ('video.mp4','effects.mp4'):
            if (out/name).is_file():
                (out/name).rename(out/('unverified-'+name))
        raise
    print(out/'video.mp4')


if __name__=='__main__':
    parser=argparse.ArgumentParser(description='用本地镜头、画面叠层与声音合成影片')
    parser.add_argument('project',type=Path)
    parser.add_argument('--out',required=True,type=Path)
    args=parser.parse_args()
    try:
        assemble(args.project.resolve(),args.out.resolve())
    except (ValueError,OSError) as exc:
        parser.error(str(exc))
    except subprocess.CalledProcessError as exc:
        raise SystemExit(f'{Path(exc.cmd[0]).name} 执行失败，退出码 {exc.returncode}，请检查上一条错误') from exc
