"""Check the actual encoded media, return frame numbers and images for model review."""
import json
import subprocess as sp
from fractions import Fraction

import numpy as np
from PIL import Image, ImageDraw

def evenly_spaced(items,limit=12):
    ordered=sorted(items)
    if len(ordered)<=limit:
        return ordered
    return [ordered[round((len(ordered)-1)*i/(limit-1))] for i in range(limit)]

def action_frames(film,frame):
    """Sample authored poses as well as regular intervals, e.g. a brief landing."""
    actors=film.get('actors')
    if not isinstance(actors,list) or not actors:
        return []
    times=set()
    for actor in [*actors,film]:
        if not isinstance(actor,dict):
            continue
        for track in (('view',) if actor is film else ('path','lift','turn')):
            rows=actor.get(track)
            if not isinstance(rows,list):
                continue
            for row in rows:
                if (isinstance(row,list) and row and type(row[0]) in (int,float)
                        and 0<=row[0]<=film['duration']):
                    times.add(frame(row[0]))
    return evenly_spaced(times)

def check_indices(film,draft=False):
    n=film['frames']
    def frame(t):
        return max(0,min(n-1,round(t*film['fps'])))
    if draft:
        # Never displace a marked action with an incidental framing sample.
        key={0,n-1}
        key.update(frame(e['time']) for e in film['events'] if e.get('review'))
        if len(key)>12:
            return evenly_spaced(key)
        poses=action_frames(film,frame)
        for i in [*film['cutFrames'],*(frame(t) for t in film.get('keyframes',[])),*poses]:
            if len(key)<12:
                key.add(i)
        if poses:
            # Two key poses can look identical after a full rotation. Spend
            # remaining samples on the longest unobserved intervals.
            while len(key)<min(12,n):
                ordered=sorted(key)
                a,b=max(zip(ordered,ordered[1:]),key=lambda pair:pair[1]-pair[0])
                key.add((a+b)//2)
        elif len(key)<6:
            for i in range(8):
                if len(key)<12:
                    key.add(round((n-1)*i/7))
        return sorted(key)
    selected={round((n-1)*i/7) for i in range(8)}
    selected.update(action_frames(film,frame))
    selected.update(frame(ref['time']) for ref in film.get('references',[]))
    if film.get('quality')=='cinema':
        # Evaluate the interior of every shot, including very short inserts.
        bounds=[0,*film['cutFrames'],n]
        for start,end in zip(bounds,bounds[1:]):
            selected.add((start+end-1)//2)
    selected.update(frame(t) for t in film.get('keyframes',[]))
    selected.update(frame(t) for t in film['review'])
    for f in film['cutFrames']:
        selected.update((f-1,f))
    for event in film['events']:
        if event.get('review',False):
            f=frame(event['time'])
            selected.update((max(0,f-1),f,min(n-1,f+1)))
    return sorted(selected)

def sheet(out,images,film,*,cell=None,details=(),views=()):
    from math import ceil
    labels={v['frame']:v for v in views}
    cols=min(len(images),3) if cell else (4 if film['height']>film['width'] else 3)
    for j in range(0,len(images),12):
        batch=images[j:j+12]
        w,h=cell or ((248,384) if cols==4 else (416,234))
        height=ceil(len(batch)/cols)*(h+28)
        table=Image.new('RGB',(cols*(w+4),height+(252 if details else 0)),'#13181e')
        draw=ImageDraw.Draw(table)
        for i,(index,im) in enumerate(batch):
            x,y=i%cols*(w+4),i//cols*(h+28)
            table.paste(im,(x+(w+4-im.width)//2,y+(h-im.height)//2))
            if index in labels:
                axes=labels[index]
                baseline=y+h+13
                draw.text((x+7,baseline),'LEFT '+axes['left'],anchor='lm',fill='#ffcc55',font_size=16)
                draw.text((x+w//2,baseline),f"#{index}   from {axes['from']}",anchor='mm',fill='#e2ebf1',font_size=14)
                draw.text((x+w-6,baseline),axes['right']+' RIGHT',anchor='rm',fill='#ffcc55',font_size=16)
            else:
                draw.text((x+6,y+h+4),f'{index:05}   {index/film["fps"]:.3f} s',fill='#e2ebf1')
        for i,(index,im) in enumerate(details):
            width=table.width//len(details)
            scale=min((width-4)/im.width,224/im.height)
            crop=im.resize(tuple(max(1,round(v*scale)) for v in im.size),Image.Resampling.LANCZOS)
            table.paste(crop,(i*width+(width-crop.width)//2,height+(224-crop.height)//2))
            draw.text((i*width+6,height+228),f'DETAIL  #{index}   {index/film["fps"]:.3f} s',fill='#ffcc55')
        table.save(out/f'review-{1+j//12:02}.jpg', quality=93)

class Review:
    def __init__(self,film,out,preview=False,draft=False,project=None):
        self.film,self.out,self.preview=film,out,preview
        self.project=project
        self.draft=draft
        self.selected=set(check_indices(film,draft))
        self.images=[]
        self.issues={}
        self.previous=None
        self.hold=None
        self.motion=[]
        self.pose_changes=[]
        self.total=0
    def issue(self,reason,i,level='error'):
        e=self.issues.setdefault((level,reason),{'level':level,'reason':reason,'spans':[]})
        spans=e['spans']
        if spans and spans[-1][1]+1==i:
            spans[-1][1]=i
        else:
            spans.append([i,i])
    def measurements(self,index,samples):
        # Keep issue names stable for interval grouping. Only record actual captures.
        for reason,values in samples.items():
            item=self.issues.get(('error',reason))
            if item and 'sample' not in item:
                item['sample']=dict(frame=index,**values)
    def frame(self,index,image):
        self.total+=1
        image=image.convert('RGB')
        # Scene findings are known before decoding the MP4. Keep their boundary
        # frames at full size even when they fall between the planned samples.
        if index in self.selected or (not self.preview and any(
                index in span for note in self.issues.values() for span in note['spans'])):
            image.save(self.out/f'frame-{index:05}.jpg',quality=94)
        if index in self.selected:
            mini=image.copy()
            mini.thumbnail((410,230) if image.width>=image.height else (244,380), Image.Resampling.LANCZOS)
            self.images.append((index,mini))
        y=np.asarray(image.resize((96,54),Image.Resampling.BILINEAR).convert('L'),dtype=np.float32)
        if np.std(y)<1.1:
            self.issue('flat frame: check lighting, fade or blank canvas',index,'warning')
        if self.previous is not None:
            delta=float(np.abs(self.previous-y).mean())
            self.motion.append(delta)
            if not self.preview:
                if delta<.20:
                    if self.hold is None:
                        self.hold=index-1
                else:
                    self.end_hold(index-1)
                if delta>54 and index not in self.film['cutFrames']:
                    self.issue('abrupt brightness or camera change outside cut',index,'warning')
        self.previous=y
    def end_hold(self,i):
        if self.hold is not None and i-self.hold>=max(3,self.film['fps']*.65):
            reason='possible freeze through frame '+str(i)
            self.issue(reason,self.hold,'warning')
            # Keep the pixel warning independent of the intended motion.
            # Count only transitions within the decoded low-change interval.
            if len(self.pose_changes)>i:
                changes=sum(self.pose_changes[self.hold+1:i+1])
                self.issues['warning',reason]['sample']=dict(frame=self.hold,through=i,poseChanges=changes)
        self.hold=None
    def finish(self,meta):
        if self.film.get('quality')=='cinema':
            import cinema
            cinema.loaded(self.film,meta)
            if cinema.fingerprint(self.project,self.film)!=self.project_hash:
                raise ValueError('渲染期间工程已改变，请重新预览')
            meta.update(projectHash=self.project_hash,visualReview=self.visual)
        self.end_hold(self.film['frames']-1)
        expected=len(self.selected) if self.preview else self.film['frames']
        if self.total!=expected:
            self.issue(f'decoded {self.total} frames, expected {expected}',0)
        if self.motion and max(self.motion)<.15 and self.film.get('motion',True):
            self.issue('no movement detected: check seek(t), camera or occlusion',0)
        sheet(self.out,self.images,self.film,views=meta.get('inspectionViews',()))
        if not self.draft and self.film.get('references'):
            from compare import make_comparisons
            meta['comparisons']=make_comparisons(self.project,self.out,self.film)
            print('Inspect',len(meta['comparisons']),'compare-*.jpg reference pairs',flush=True)
        findings=list(self.issues.values())
        bad=any(x['level']=='error' for x in findings)
        data={'status':'repair' if bad else 'inspect-images','mode':'draft' if self.draft else 'preview' if self.preview else 'encoded',
              'framesChecked':self.total,'sampleFrames':sorted(self.selected),'fps':self.film['fps'],
              'peakFrameDelta':round(max(self.motion,default=0),3),'findings':findings,**meta}
        from verify import write_review
        checks={'preview_samples' if self.preview else 'decoded_frames':self.total==expected}
        if not self.preview and meta.get('audio'):
            checks['audio_decode']=True
        if bad:
            checks['preview_checks' if self.preview else 'encoded_checks']=False
        elif not self.preview:
            checks['media_specs']=True
        write_review(self.out/'review.json',data,checks,warnings=any(f['level']=='warning' for f in findings))
        print(self.out/'review.json',data['status'],flush=True)
        for item in findings[:10]:
            print(item['level'],item['reason'],item['spans'][:5],item.get('sample',''))
        print('Inspect',len(self.images),'samples in', (len(self.images)+11)//12,'review-*.jpg sheets',flush=True)
        if bad:
            if self.preview and not self.film.get('actors') and any(
                    item['reason'].startswith('out-of-frame:') for item in findings):
                print('手写跟拍反复出画时，可把整体运动写成动作表，由插件按网格接地、跟拍。'
                      '保留原工程和画质，用新目录 init shot --plan plan.json --draft，见 references/actors.md。')
            raise SystemExit('Review failed. See review.json and review-*.jpg, fix the project and retry.')

def verify(movie,review,ffmpeg,probe,audio):
    film=review.film
    result=json.loads(sp.check_output([probe,'-v','error','-show_streams','-of','json',str(movie)]))
    streams=result['streams']
    v=next(s for s in streams if s['codec_type']=='video')
    a=next((s for s in streams if s['codec_type']=='audio'),None)
    if (v['width'],v['height'],v['codec_name'],Fraction(v['avg_frame_rate']))!=(film['width'],film['height'],'h264',film['fps']):
        review.issue('unexpected size, codec or fps',0)
    if abs(float(v['duration'])-film['duration'])>.51/film['fps']:
        review.issue('incorrect video duration',0)
    if audio!=(a is not None) or a and (a['codec_name']!='aac' or abs(float(a['duration'])-film['duration'])>.065):
        review.issue('missing/unexpected audio or incorrect duration',0)
    if a:
        sp.run([ffmpeg,'-v','error','-xerror','-abort_on','empty_output','-nostdin',
                '-i',str(movie),'-map','0:a:0','-f','null','-'],check=True)
    # Keep only one frame in memory. All samples for delivery are from decoded H.264.
    size=(film['width'],film['height'])
    count=size[0]*size[1]*3
    cmd=[ffmpeg,'-nostdin','-v','error','-xerror','-i',str(movie),'-an','-vsync','0',
         '-vf','scale=flags=accurate_rnd+full_chroma_int','-pix_fmt','rgb24','-f','rawvideo','pipe:1']
    with sp.Popen(cmd,stdout=sp.PIPE) as proc:
        i=0
        while raw:=proc.stdout.read(count):
            if len(raw)!=count:
                raise ValueError('Truncated video frame')
            review.frame(i,Image.frombytes('RGB',size,raw))
            i+=1
        if proc.wait()!=0:
            raise ValueError('Could not decode video')
    return {'size':list(size),'seconds':float(v['duration']),'audio':a['codec_name'] if a else None}
