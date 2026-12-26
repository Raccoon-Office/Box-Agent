"""Review the decoded edit, with cut boundaries, key actions and soundtrack checks."""
import argparse
from collections import Counter, deque
from fractions import Fraction
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess as sp
import sys

from PIL import Image, ImageChops, ImageDraw, ImageStat

def write_review(path,data,checks,*,warnings=False,mode='w'):
    # Summarize this run only. Frame changes and matching durations do not prove action or sync.
    needs=['visual_motion']
    if data.get('audio'):
        needs.extend(['listening','audio_sync'])
    if warnings:
        needs.append('warnings')
    data['verification']={'passed':[key for key,ok in checks.items() if ok],
                          'failed':[key for key,ok in checks.items() if not ok],
                          'needs_review':needs}
    with path.open(mode,encoding='utf-8') as report:
        json.dump(data,report,indent=2,ensure_ascii=False)
    print('verification',json.dumps(data['verification'],separators=(',',':')),flush=True)

def tool(name):
    path=os.getenv('HYPERFRAMES_'+name.upper()+'_PATH') or shutil.which(name)
    if not path:
        raise ValueError('缺少 '+name)
    return path

def pacing(shots,rate,bounds,holds,fast):
    # Describe the actual cut grid, never prescribe a shot count or reject a hold.
    lengths=[b-a for a,b in zip(bounds,bounds[1:])]
    notes=[]
    if fast and len(lengths)>=4:
        freq=Counter(lengths)
        if max(freq[k-1]+freq[k]+freq[k+1] for k in freq)>=len(lengths)*.6:
            notes.append('多数镜头等长。核对动作、节拍与景别是否也在重复')
        if lengths[-1]>2*sorted(lengths)[len(lengths)//2] and not shots[-1].get('allowHold'):
            notes.append('末镜比典型镜头长一倍以上。核对收束动作与留字时间')
    return dict(cutTimes=[round(i/rate,4) for i in bounds[1:-1]],
                shotSeconds=[round(i/rate,4) for i in lengths],
                lowChange=holds,reviewNotes=notes)

def representative(shot,first,stop,rate):
    if stop<=first:
        raise ValueError('镜头在时间线上不足一帧')
    intent=shot.get('intent',{})
    if not isinstance(intent,dict):
        raise ValueError('intent 应为对象')
    if 'at' not in intent:
        return (first+stop)//2
    t=intent['at']
    if type(t) not in (int,float) or not 0<=t<shot['duration']:
        raise ValueError('intent.at 须为镜头内的相对秒数，从 0 开始且小于本镜时长')
    return min(stop-1,first+round(t*rate))

def overview_entry(shot,index,rate,im,recent):
    entry=dict(shot=shot,frame=index,seconds=round(index/rate,6))
    thumb=im.resize((80,48),Image.Resampling.BOX)
    # Only flag visually close thumbnails. A returning subject may be intentional.
    if ImageStat.Stat(thumb.convert('L')).stddev[0]>=8:
        for other,prior in reversed(recent):
            if prior is not None and max(ImageStat.Stat(ImageChops.difference(thumb,prior)).mean)<=3:
                entry['similarTo']=other
                break
        recent.append((shot,thumb))
    else:
        recent.append((shot,None))
    return entry

def check(movie,timeline,out,overlay_warnings=()):
    if not movie.is_file():
        raise ValueError('未找到本地视频')
    if ((out/'review.json').exists() or (out/'review.json').is_symlink() or any(out.glob('review-*.jpg'))
            or (timeline and any(out.glob('overview-*.jpg')))):
        raise ValueError('检查报告已存在，请用 --out 指定新目录')
    out.mkdir(parents=True,exist_ok=True)
    config=json.loads(timeline.read_text(encoding='utf-8-sig')) if timeline else {}
    streams=json.loads(sp.check_output([tool('ffprobe'),'-v','error','-show_streams','-of','json',str(movie)]))['streams']
    v=next((s for s in streams if s['codec_type']=='video' and not s.get('disposition',{}).get('attached_pic')),None)
    a=next((s for s in streams if s['codec_type']=='audio'),None)
    if not v:
        raise ValueError('未找到视频轨道')
    try:
        rate=float(Fraction(v['avg_frame_rate']))
    except (ValueError,ZeroDivisionError):
        raise ValueError('视频帧率无效，请检查源文件是否含有可解码的画面') from None
    w,h=v['width'],v['height']
    problems=[]; warnings=list(overlay_warnings)
    expected=float(v.get('duration',0))
    shots=config.get('shots',[])
    if timeline:
        if not shots:
            raise ValueError('时间线没有镜头')
        expected=sum(float(s['duration']) for s in shots)
        if (w,h,rate)!=(config.get('width',1920),config.get('height',1080),config.get('fps',30)):
            problems.append('尺寸或帧率与时间线不一致')
        if not a or a['codec_name']!='aac' or a['sample_rate']!='48000' or a['channels']!=2:
            problems.append('合成结果未包含预期的立体声音轨')
        if v['codec_name']!='h264':
            problems.append('合成结果视频编码不符合预期')
    n=round(expected*rate)
    if n<1:
        raise ValueError('请先将源文件规范为有明确时长的 MP4')
    indices={0,n-1}
    bounds=[0]
    picks={}
    start=0
    for number,s in enumerate(shots,1):
        end=start+s['duration']
        bounds.append(round(end*rate))
        first,stop=bounds[-2:]
        try:
            picks[representative(s,first,stop,rate)]=number
        except ValueError as exc:
            raise ValueError(f'第 {number} 镜 {exc}') from exc
        indices.update([first,(first+stop)//2,stop-1])
        start=end
    if not shots:
        indices.update(round(i*(n-1)/11) for i in range(12))
    for t in config.get('review',[]):
        if not 0<=t<=expected:
            raise ValueError('review 中的时刻超出片长')
        f=round(t*rate)
        indices.update((f-1,f,f+1))
    for s in config.get('overlays',[]):
        indices.add(round((s.get('start',0)+s['duration']*.5)*rate))
    indices={min(n-1,max(0,i)) for i in indices}
    ff=[tool('ffmpeg'),'-nostdin','-v','error','-xerror','-i',str(movie)]
    peak=loudness=true_peak=None
    sound_starts=None
    if a:
        volume=[ff[0],'-nostdin','-hide_banner','-nostats','-xerror','-abort_on','empty_output',
                '-i',str(movie),'-map','0:a:0','-af']
        # Frame metadata records a return to sound, unlike the log line that
        # also closes trailing silence at EOF. Keep the original volume check
        # available on FFmpeg builds without these optional filters.
        detect='silencedetect=noise=-40dB:duration=0.1,ametadata=mode=print:key=lavfi.silence_end'
        res=sp.run([*volume,detect+',volumedetect','-f','null','-'],stderr=sp.PIPE,text=True)
        if res.returncode and 'No such filter' in res.stderr:
            res=sp.run([*volume,'volumedetect','-f','null','-'],stderr=sp.PIPE,text=True)
        elif not res.returncode:
            times=re.findall(r'^\[Parsed_ametadata_[^]]+\] lavfi\.silence_end=(\d+(?:\.\d+)?)$',res.stderr,re.M)
            sound_starts=[float(t) for t in times]
        if res.returncode:
            raise ValueError('音轨为空或解码失败')
        m=re.search(r'max_volume: ([-.0-9]+) dB',res.stderr)
        peak=float(m[1]) if m else None
        if peak is not None and peak<=-80:
            warnings.append('音轨近乎静音，请确认符合预期')
        if peak is not None and peak>=-0.1:
            warnings.append('音量接近上限，复查削波和瞬态余量')
        meter=sp.run([ff[0],'-nostdin','-hide_banner','-nostats','-xerror','-i',str(movie),
                     '-map','0:a:0','-af','ebur128=peak=true:framelog=verbose','-f','null','-'],
                     stderr=sp.PIPE,text=True)
        if not meter.returncode:
            summary=meter.stderr.rsplit('Summary:',1)[-1]
            level=re.search(r'\bI:\s+(-?\d+(?:\.\d+)?) LUFS',summary)
            tp=re.search(r'Peak:\s+(-?\d+(?:\.\d+)?) dBFS',summary)
            loudness=float(level[1]) if level else None
            true_peak=float(tp[1]) if tp else None
            if true_peak is not None and true_peak>0:
                warnings.append('真峰值超过 0 dB，调低混音增益并复测')
        else:
            warnings.append('当前 FFmpeg 未能测量综合响度和真峰值，已保留音量检查')
        if abs(float(a.get('start_time',0))-float(v.get('start_time',0)))>max(.05,1/rate):
            warnings.append('音画起点不同，请核对是否有意错开')
        if abs(float(a.get('duration',expected))-float(v.get('duration',expected)))>max(.1,1/rate):
            problems.append('声音和画面时长不一致')
    # Decode every video frame, but keep only the current sheet in memory.
    scale=min(480/w,320/h,1)
    sw,sh=max(2,round(w*scale)),max(2,round(h*scale))
    length=sw*sh*3
    cols=4 if sh>sw else 3
    sheet_count=0
    count=0
    items=[]
    overview=[]
    strip=[]
    recent=deque(maxlen=12)
    cuts=set(bounds[1:-1])
    low=[]
    details=[]
    bright=[0]*10+[255]*246
    active=0
    extent=None
    prior=hold=None
    def close_hold(end):
        nonlocal hold,active,extent
        if hold is not None and end-hold>=rate*.5:
            span=[round(hold/rate,4),round(end/rate,4)]
            low.append(span)
            # A moving detail can occupy much less than 0.5% of the frame.
            rect=extent.getbbox() if extent is not None else None
            roi=[round(i/d,5) for i,d in zip(rect,(sw,sh,sw,sh))] if rect else None
            details.append(dict(seconds=span,pairs=end-hold-1,activePairs=active,roi=roi))
        hold=None
        active=0
        extent=None
    def write_sheet(name,cells,columns):
        cw=max(sw+8,146)
        sheet=Image.new('RGB',(cw*columns,(sh+28)*math.ceil(len(cells)/columns)),'#111820')
        pen=ImageDraw.Draw(sheet)
        for pos,(label,im) in enumerate(cells):
            x,y=pos%columns*cw,pos//columns*(sh+28)
            sheet.paste(im,(x+(cw-sw)//2,y))
            pen.text((x+6,y+sh+4),label,fill='#ededed',font_size=15 if cw>=200 else 12)
        with (out/name).open('xb') as target:
            sheet.save(target,format='JPEG',quality=94)
        cells.clear()
    def flush_overview():
        name=f'overview-{len(overview)+1:02d}.jpg'
        overview.append(dict(file=name,shots=[entry for entry,_ in strip]))
        cells=[(f"#{entry['shot']:02d}    {entry['seconds']:.3f} s",im) for entry,im in strip]
        rows=math.ceil(len(cells)/cols)
        write_sheet(name,cells,math.ceil(len(cells)/rows))
        strip.clear()
    with sp.Popen(ff+['-map',f'0:{v["index"]}','-an','-vsync','0','-vf',
                      f'scale={sw}:{sh}:flags=accurate_rnd+full_chroma_int',
                      '-pix_fmt','rgb24','-f','rawvideo','pipe:1'],stdout=sp.PIPE) as proc:
        while raw:=proc.stdout.read(length):
            if len(raw)!=length:
                raise ValueError('视频解码到不完整的一帧')
            im=Image.frombytes('RGB',(sw,sh),raw)
            gray=im.convert('L')
            if prior is not None and count not in cuts:
                delta=ImageChops.difference(prior,gray)
                changed=sum(delta.histogram()[10:])
                if changed<sw*sh*.005:
                    if hold is None:
                        hold=count-1
                    if changed:
                        active+=1
                        mask=delta.point(bright)
                        extent=mask if extent is None else ImageChops.lighter(extent,mask)
                else:
                    close_hold(count)
            else:
                close_hold(count)
            prior=gray
            if count in indices:
                if ImageStat.Stat(im.convert('L')).stddev[0]<1:
                    warnings.append(f'第 {count} 帧接近纯色，请确认转场')
                items.append((f'{count:05d}    {count/rate:.3f} s',im))
                if len(items)==12:
                    sheet_count+=1
                    write_sheet(f'review-{sheet_count:02d}.jpg',items,cols)
            if count in picks:
                strip.append((overview_entry(picks[count],count,rate,im,recent),im))
                if len(strip)==12:
                    flush_overview()
            count+=1
        if proc.wait():
            raise ValueError('视频解码失败')
    close_hold(count)
    if items:
        sheet_count+=1
        write_sheet(f'review-{sheet_count:02d}.jpg',items,cols)
    if strip:
        flush_overview()
    if not count:
        problems.append('未解码出视频帧')
    elif count!=n and timeline:
        problems.append(f'实际 {count} 帧，时间线预期 {n} 帧')
    edit=pacing(shots,rate,bounds,low,config.get('pace')=='fast')
    edit['lowChangeDetails']=details
    if timeline:
        edit['overview']=overview
        similar=[(e['similarTo'],e['shot']) for page in overview for e in page['shots'] if 'similarTo' in e]
        print('每镜总览 overview-*.jpg',len(overview),'页，按观看尺寸核对视觉重点和信息推进')
        if similar:
            print('代表帧相近的镜号，核对是否有意重复',similar[:8])
    data=dict(status='repair' if problems else 'inspect-images',size=[w,h],fps=rate,framesChecked=count,
              edit=edit,integratedLufs=loudness,truePeakDb=true_peak,
              seconds=count/rate,audio=a['codec_name'] if a else None,peakDb=peak,sampleFrames=sorted(indices),
              sheets=sheet_count,errors=problems,warnings=warnings)
    if sound_starts is not None:
        data['soundAfterSilence']=sound_starts
        if sound_starts:
            print('静音后有声的时刻（秒），请对照动作复核',sound_starts[:12])
    checks={'video_decode':count>0}
    if a:
        checks['audio_decode']=True
    if timeline or (count and problems):
        checks['timeline_specs' if timeline else 'stream_durations']=not problems
    write_review(out/'review.json',data,checks,warnings=bool(warnings),mode='x')
    print(out/'review.json',data['status'],count,'frames',sheet_count,'sheets',warnings[:5])
    # Small moving subjects are normal. The full measurements stay in review.json.
    still=[d['seconds'] for d in details if d['activePairs']*2<d['pairs']]
    if still or edit['reviewNotes']:
        print('几乎静止的区间（秒），确认是否有意停留',still[:8],*edit['reviewNotes'])
    if problems:
        raise ValueError('，'.join(problems))

if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('movie',type=Path)
    parser.add_argument('--timeline',type=Path)
    parser.add_argument('--overlay-warning',action='append',default=[],help='附上合成时测得的叠加层边缘提示')
    parser.add_argument('--out',type=Path)
    args=parser.parse_args()
    try:
        check(args.movie,args.timeline,args.out or args.movie.parent,args.overlay_warning)
    except (ValueError,OSError,sp.CalledProcessError,KeyError,TypeError) as exc:
        sys.exit(f'成片检查失败 {exc}')
