"""Find holds and candidate discontinuities in a constant-rate edit. Inspect the frames."""
import argparse
from fractions import Fraction
import json
import math
from pathlib import Path, PureWindowsPath
import subprocess as sp
import sys

import numpy as np
from PIL import Image, ImageDraw, ImageFilter

sys.dont_write_bytecode=True
from verify import tool
import trajectory

def time_index(t,rate):
    if type(t) not in (float,int) or not math.isfinite(t) or t<0:
        raise ValueError('时间须为非负秒数')
    return math.ceil(t*rate-1e-6)

def box(roi,w,h):
    if not isinstance(roi,list) or len(roi)!=4 or not all(
        type(v) in (int,float) and 0<=v<=1 for v in roi):
        raise ValueError('roi 需要四个 0 到 1 的数')
    x,y,r,b=[round(v*d) for v,d in zip(roi,[w,h,w,h])]
    if r-x<4 or b-y<4:
        raise ValueError('检查矩形过小或坐标顺序错误')
    return x,y,r,b

def decode(movie,first,n,rate,w,h,crop=''):
    # Seek inside the preceding frame so timestamp rounding cannot skip the first one.
    cmd=[tool('ffmpeg'),'-v','error','-nostdin','-xerror','-ss',str(max(0,first-.25)/rate),
         '-protocol_whitelist','file','-i',str(movie),'-map','0:V:0','-an','-vsync','0','-frames:v',str(n),
         '-vf',f'{crop}scale={w}:{h}:flags=area','-pix_fmt','rgb24','-f','rawvideo','pipe:1']
    with sp.Popen(cmd,stdout=sp.PIPE) as proc:
        for _ in range(n):
            raw=proc.stdout.read(w*h*3)
            if len(raw)!=w*h*3:
                raise ValueError('抽帧不完整，请先核对片长和帧率')
            yield Image.frombytes('RGB',(w,h),raw)
        if proc.wait():
            raise ValueError('视频解码失败')

def detail(movie,path,first,stop,peak,rate,roi,width,height):
    # Crop the source, not the low-resolution scan. Never cross the segment boundary.
    x,y,r,b=[round(v*d) for v,d in zip(roi,[width,height,width,height])]
    scale=min(352/(r-x),264/(b-y),1)
    w,h=round((r-x)*scale),round((b-y)*scale)
    n=min(4,stop-first)
    start=max(first,min(peak-2,stop-n))
    cell=max(112,w)
    sheet=Image.new('RGB',(cell*n,h+24),'#121619')
    pen=ImageDraw.Draw(sheet)
    crop=f'crop={r-x}:{b-y}:{x}:{y}:exact=1,'
    for i,im in enumerate(decode(movie,start,n,rate,w,h,crop)):
        sheet.paste(im,(i*cell+(cell-w)//2,0))
        pen.text((i*cell+5,h+4),f'{(start+i)/rate:.3f} s',
                 fill='#ffe16d' if start+i==peak else 'white')
    sheet.save(path,quality=95)

def segment(movie,out,index,part,rate,frames,width,height):
    first=time_index(part['start'],rate)
    stop=time_index(part['end'],rate)
    if stop>frames or stop-first<2:
        raise ValueError(f'第 {index} 段超出片长或不足两帧')
    allow_hold=part.get('allowHold',False)
    if not isinstance(allow_hold,bool):
        raise ValueError('allowHold 须为布尔值')
    roi=part.get('roi',[.15,.15,.85,.85])
    scale=min(416/width,320/height,1)
    w,h=round(width*scale),round(height*scale)
    x,y,r,b=box(roi,w,h)
    n=stop-first
    take={0,n//2,n-1}
    sheet=Image.new('RGB',(len(take)*w,h+24),'#121619')
    pen=ImageDraw.Draw(sheet)
    prior=None
    run=longest=moved=outside=offset=longest_end=0
    scores=[]
    for j,im in enumerate(decode(movie,first,n,rate,w,h)):
        if j in take:
            sheet.paste(im,(offset,0))
            pen.rectangle((x+offset,y,r-1+offset,b-1),outline='#ffe16d',width=1)
            pen.text((offset+5,h+4),f'{(first+j)/rate:.3f} s',fill='white')
            offset+=w
        gray=np.asarray(im.convert('L'),dtype=np.int16)
        if prior is not None:
            delta=np.abs(gray-prior)
            scores.append(float(delta[y:b,x:r].mean()))
            mask=delta>=10
            region=mask[y:b,x:r]
            changed=region.sum()
            if changed>=region.size*.005:
                moved+=1
                run=0
            else:
                run+=1
                if run>longest:
                    longest=run
                    longest_end=j
                rest=mask.size-region.size
                if rest and mask.sum()-changed>=rest*.005:
                    outside+=1
        prior=gray
    warnings=[]
    if not allow_hold:
        if not moved:
            warnings.append('整段检查区近乎静止')
        elif longest/rate>=.75:
            warnings.append('检查区持续停留')
        if warnings and outside*2>=n-1-moved:
            warnings.append('静止时变化主要在框外，核对字幕与边角装饰')
    peak=first+1+int(np.argmax(scores))
    ratio=max(scores)/max(1,float(np.median(scores)))
    if ratio>=3:
        warnings.append('局部变化突然增大，检查跳位、遮挡或有意的瞬间动作')
    hold=None
    if longest:
        hold=[round((first+i)/rate,3) for i in (longest_end-longest,longest_end)]
    filename=f'motion-{index:02d}.jpg'
    sheet.save(out/filename,quality=93)
    closeup=f'detail-{index:02d}.jpg'
    detail(movie,out/closeup,first,stop,peak,rate,roi,width,height)
    return dict(label=part.get('label',str(index)),start=part['start'],end=part['end'],
                roi=roi,samples=n,changedPairs=moved,outsideOnlyPairs=outside,
                allowHold=allow_hold,longestHold=hold,warnings=warnings,sheet=filename,
                peakTime=round(peak/rate,6),peakRatio=round(ratio,2),detailSheet=closeup)

def video_info(movie,reference=False):
    probe=sp.check_output([tool('ffprobe'),'-v','error','-protocol_whitelist','file',
        *(['-f','mov'] if reference else []),'-select_streams','V:0',
        '-show_entries','stream=width,height,avg_frame_rate,nb_frames',
        '-of','json',str(movie)])
    streams=json.loads(probe)['streams']
    if not streams or 'nb_frames' not in streams[0]:
        raise ValueError('先导出有明确帧数的固定帧率 MP4')
    v=streams[0]
    rate=Fraction(v['avg_frame_rate'])
    frames=int(v['nb_frames'])
    if rate<=0 or frames<1:
        raise ValueError('帧率无效')
    return dict(width=v['width'],height=v['height'],fps=rate,frames=frames)

def protected_jobs(spec,plan,movie,v,rate,frames):
    if not isinstance(spec,list) or not all(isinstance(p,dict) for p in spec):
        raise ValueError('protected 需要检查区域数组')
    checked=set()
    for part in spec:
        if set(part)-{'label','reference','roi','start','end'}:
            raise ValueError('protected 中有未知参数')
        name=part['reference']
        if (not isinstance(name,str) or PureWindowsPath(name).anchor or ':' in name
                or '..' in PureWindowsPath(name).parts or Path(name).suffix.lower()!='.mp4'):
            raise ValueError('reference 需要计划目录内的相对 MP4 路径')
        root=plan.resolve().parent
        ref=(root/name).resolve()
        if not ref.is_relative_to(root) or not ref.is_file() or ref.samefile(movie):
            raise ValueError('参考片须位于计划目录内，不能使用待测片本身')
        if ref not in checked:
            if video_info(ref,reference=True)!=v:
                raise ValueError('参考片和成片的尺寸、帧率和帧数必须一致')
            checked.add(ref)
        first,stop=(time_index(part[k],rate) for k in ('start','end'))
        if stop>frames or first>=stop:
            raise ValueError('protected 须覆盖成片内至少一帧')
        yield part,ref,first,stop,box(part['roi'],v['width'],v['height'])

def compare_region(movie,out,index,job,rate):
    part,ref,first,stop,(x,y,r,b)=job
    scale=min(640/(r-x),480/(b-y),1)
    w,h=max(4,round((r-x)*scale)),max(4,round((b-y)*scale))
    args=(first,stop-first,rate,w,h,f'crop={r-x}:{b-y}:{x}:{y}:exact=1,')
    limit=max(6,math.ceil(w*h*.002))
    peak=-1
    changed=0
    first_hit=None
    # Compare the same frame in two renders. Smoothing and the area floor suppress codec noise.
    pairs=zip(decode(ref,*args),decode(movie,*args),strict=True)
    for frame,(clean,final) in enumerate(pairs,first):
        expected,actual=(np.asarray(im.filter(ImageFilter.BoxBlur(1)),dtype=np.int16) for im in (clean,final))
        mask=np.max(np.abs(expected-actual),axis=2)>=32
        count=int(mask.sum())
        if count>=limit:
            changed+=1
            if first_hit is None:
                first_hit=round(frame/rate,6)
        if count>peak:
            peak,when=count,round(frame/rate,6)
            images=clean,final,Image.fromarray(mask).convert('RGB')
    cell=max(140,w)
    sheet=Image.new('RGB',(cell*3,h+24),'#121619')
    pen=ImageDraw.Draw(sheet)
    for j,(title,image) in enumerate(zip(('Reference','Output','Difference'),images)):
        sheet.paste(image,(cell*j+(cell-w)//2,0))
        pen.text((cell*j+4,h+4),f'{title}  {when:.3f}s',fill='white')
    filename=f'protected-{index:02d}.jpg'
    sheet.save(out/filename,quality=95)
    label=part.get('label',str(index))
    print('保护区',label,f'{changed}/{stop-first} 帧差异达阈值',when,'s',filename,
          '请复核遮挡或参考片对齐' if changed else '仅比较所选区域')
    return dict(part,label=label,samples=stop-first,changedFrames=changed,firstTime=first_hit,
                peakTime=when,peakPixels=peak,thresholdPixels=limit,scanSize=[w,h],sheet=filename)

def check(movie,plan,out,tracks=None):
    if not movie.is_file():
        raise ValueError('请提供本地成片')
    v=video_info(movie)
    rate=float(v['fps'])
    frames=v['frames']
    config=json.loads(plan.read_text(encoding='utf-8-sig')) if plan else {
        'segments':[dict(start=0,end=frames/rate)]}
    if not isinstance(config,dict):
        raise ValueError('需要检查计划对象')
    jobs=list(protected_jobs(config.get('protected',[]),plan,movie,v,rate,frames))
    parts=config.get('segments',[])
    if not isinstance(parts,list) or (not parts and not jobs) or not all(isinstance(p,dict) for p in parts):
        raise ValueError('segments 需要至少一个检查区间')
    paths = dict(status='not_checked')
    if tracks is not None:
        paths = trajectory.check(tracks.resolve(strict=True), movie_size=(v['width'],v['height']),
                                 movie_fps=rate, frames=frames)
        paths['status'] = 'passed' if paths['ok'] else 'issues'
    out.mkdir(parents=True,exist_ok=False)
    rows=[]
    for i,part in enumerate(parts,1):
        row=segment(movie,out,i,part,rate,frames,v['width'],v['height'])
        rows.append(row)
        print(row['label'],row['changedPairs'],'/',row['samples']-1,
              row['peakTime'],'s',row['detailSheet'],'，'.join(row['warnings']) or '请看对照帧')
    regions=[compare_region(movie,out,i,job,rate) for i,job in enumerate(jobs,1)]
    status='not_checked' if not regions else 'issues' if any(r['changedFrames'] for r in regions) else 'passed'
    data=dict(fps=rate,segments=rows,trajectory=paths,protected=dict(status=status,regions=regions))
    (out/'motion.json').write_text(json.dumps(data,ensure_ascii=False,indent=2),encoding='utf-8')
    if tracks is None:
        print('未检查轨迹。帧差无法判断遮挡或接触。有位置约束的动画请加 --tracks 指定逐帧坐标，详见 references/trajectory.md。实拍等按关键时刻看图。')
    else:
        for path in paths['tracks']:
            print('轨迹',path['name'],','.join(path['rules']),
                  json.dumps(path['issues'],ensure_ascii=False) if path['issues'] else '记录点满足所列约束')
        if not any('mask' in path['rules'] for path in paths['tracks']):
            print('未提供允许区域，未核对遮挡边界。')
    return 'issues' not in (paths['status'],status)

if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('movie',type=Path)
    p.add_argument('--plan',type=Path)
    p.add_argument('--tracks',type=Path,help='与成片同画幅、同帧率的轨迹计划，使用成片帧号')
    p.add_argument('--out',type=Path,required=True)
    args=p.parse_args()
    try:
        if not check(args.movie,args.plan,args.out,args.tracks):
            sys.exit('轨迹或保护区需要复核，请查看 motion.json 及对应时刻的成片')
    except (ValueError,KeyError,TypeError,ZeroDivisionError,OverflowError,RuntimeError,
            OSError,Image.DecompressionBombError,sp.CalledProcessError) as exc:
        p.error(f'动态检查失败 {exc}')
