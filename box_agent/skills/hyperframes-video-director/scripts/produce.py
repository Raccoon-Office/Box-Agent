"""Plugin usage: produce.py PROJECT --out NEW_DIRECTORY
Render the project's editable timeline.json with local assets and inspect the result.
Use --motion PLAN and --tracks TRACKS for project-relative motion and trajectory checks.
No video models, network services or eval.
"""
import argparse
from collections import defaultdict
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace

sys.dont_write_bytecode=True
import assemble

def write(path,data):
    path.write_text(json.dumps(data,indent=2,ensure_ascii=False),encoding='utf-8')

def validate_inputs(value):
    if isinstance(value,dict):
        if any(k in value for k in ('videoModel','video_model','prompt','generator','url')):
            raise ValueError('只接受本地 file 或可编辑 layers，禁止生视频模型')
        for item in value.values():
            validate_inputs(item)
    elif isinstance(value,list):
        for item in value:
            validate_inputs(item)

def plan(data,shots,fps,view_width=None):
    """Review stated choices before any assets exist. Don't infer meaning from cuts."""
    from verify import pacing, representative
    w,h=data.get('width',1920),data.get('height',1080)
    if any(type(n)!=int or not 2<=n<=8192 or n%2 for n in (w,h)):
        raise ValueError('画幅宽高应为 2 至 8192 的偶数')
    width=w if view_width is None else view_width
    if width<1:
        raise ValueError('--view-width 需要正整数')
    height=max(1,round(h*width/w))
    bounds=[0]
    elapsed=0
    rows=[]
    groups=defaultdict(list)
    for i,s in enumerate(shots,1):
        first=bounds[-1]
        elapsed+=assemble.number(s,'duration')
        stop=round(elapsed*fps)
        if first>=stop:
            raise ValueError(f'第 {i} 镜不足一帧')
        bounds.append(stop)
        note=s.get('intent',{})
        if not isinstance(note,dict):
            raise ValueError(f'第 {i} 镜 intent 应为对象')
        try:
            pick=representative(s,first,stop,fps)
        except ValueError as exc:
            raise ValueError(f'第 {i} 镜 {exc}') from exc
        row=dict(shot=i,start=round(first/fps,4),end=round(stop/fps,4),frames=stop-first,atFrame=pick)
        for key in ('focus','action','framing','gain'):
            if key in note:
                if not isinstance(note[key],str) or not note[key].strip():
                    raise ValueError(f'第 {i} 镜 {key} 应为非空文本')
                row[key]=note[key].strip()
        if 'box' in note:
            box=note['box']
            if not (isinstance(box,list) and len(box)==4 and
                    all(type(x) in (int,float) and 0<=x<=1 for x in box)
                    and box[0]<box[2] and box[1]<box[3]):
                raise ValueError(f'第 {i} 镜 box 应为左上右下四个递增的画幅比例')
            row['detailPx']=[round((box[2]-box[0])*width,1),round((box[3]-box[1])*height,1)]
        rows.append(row)
        for key in ('focus','action','framing','gain'):
            if key in row:
                groups[key,' '.join(row[key].casefold().split())].append(i)
    repeated=[]
    for (key,_),ids in groups.items():
        if len(ids)<2:
            continue
        total=sum(rows[j-1]['frames'] for j in ids)
        repeated.append(dict(field=key,value=rows[ids[0]-1][key],shots=ids,seconds=round(total/fps,3)))
    report=pacing(shots,fps,bounds,[],data.get('pace')=='fast')
    return dict(view=[width,height],seconds=round(bounds[-1]/fps,4),shots=rows,repeated=repeated,
                reviewNotes=report['reviewNotes'],basis='分镜自述与计划时间。重复项仅供对照，未测画面或声音')


def produce(project,out,shot,*,view_width=None,motion=None,tracks=None,hide_layers=None):
    config=project/'timeline.json'
    if not config.resolve().is_relative_to(project):
        raise ValueError('时间线必须位于工程内')
    data=json.loads(config.read_text(encoding='utf-8-sig'))
    if not isinstance(data,dict):
        raise ValueError('timeline.json 应为对象')
    validate_inputs(data)
    if out is not None and out.exists():
        raise ValueError('输出已存在，请换新编号')
    shots=assemble.entries(data,'shots')
    if not shots:
        raise ValueError('请至少提供一个镜头')
    if hide_layers and shot is None:
        raise ValueError('--hide-layers 只用于 --shot 单镜头对照')
    if shot is not None:
        if not 1<=shot<=len(shots):
            raise ValueError('镜头序号从 1 到镜头总数')
        data['shots']=shots=[shots[shot-1]]
        if hide_layers:
            layers=assemble.entries(shots[0],'layers')
            if not layers or any(not 1<=i<=len(layers) for i in hide_layers):
                raise ValueError('只能隐藏 layers 内的图层，序号从 1 开始并且不得超出范围')
            for i in hide_layers:
                layers[i-1]['opacity']=0
            print('仅生成对照片，本次隐藏图层',hide_layers)
        for field in ('overlays','audio','review'):
            data.pop(field,None)
    fps=data.get('fps',30)
    if type(fps)!=int or not 1<=fps<=120:
        raise ValueError('fps 应为 1 至 120 的整数')
    if out is None or any('intent' in s for s in shots):
        board=plan(data,shots,fps,view_width)
        if out is None:
            print(json.dumps(board,ensure_ascii=False,indent=2))
            return
        for item in board['repeated'][:6]:
            print('分镜对照',item['field'],item['value'],item['shots'][:16],item['seconds'],'s')
    checks=[]
    for key,name in [('--plan',motion),('--tracks',tracks)]:
        if name is not None:
            path=(project/name).resolve()
            if (Path(name).is_absolute() or not path.is_relative_to(project)
                    or path.suffix.lower()!='.json' or not path.is_file()):
                raise ValueError(f'动态检查文件应为工程内的 JSON 相对路径 {name}')
            checks.extend([key,str(path)])
    elapsed=0
    settings={k:data[k] for k in ('width','height','fps','fontFile') if k in data}
    # Only local clips, stills or explicit canvas layers are executable.
    with tempfile.TemporaryDirectory(prefix='compose-',dir=project) as temp:
        stage=Path(temp)
        for field,ext in [('shots','.mp4'),('overlays','.png')]:
            for i,item in enumerate(assemble.entries(data,field),1):
                if ('file' in item)==('layers' in item):
                    raise ValueError(f'{field} 第 {i} 项必须且只能指定 file 或 layers')
                duration=assemble.number(item,'duration')
                if field=='shots':
                    start=elapsed
                    elapsed+=duration
                else:
                    start=assemble.number(item,'start',0)
                frames=round((start+duration)*fps)-round(start*fps)
                if frames<1:
                    raise ValueError(f'{field} 第 {i} 项在时间线上不足一帧')
                if 'layers' not in item:
                    continue
                from motion import render, Error as BrowserError
                layers=assemble.entries(item,'layers')
                if ext=='.png' and any(
                    any(k in layer for k in ('start','end','fadeIn','fadeOut','reveal','move')) or
                    any(isinstance(layer.get(k),list) for k in ('x','y','scale','rotation','opacity'))
                    for layer in layers
                ):
                    raise ValueError('叠加层仅支持静态图层。淡入淡出写在 overlays 项上，位移动画放进 shots')
                scene=dict(settings,duration=duration,layers=item.pop('layers'),
                           background='transparent' if ext=='.png' else item.pop('background','#101820'))
                base=stage/f'{field}-{i:03}'
                write(base.with_suffix('.json'),scene)
                def rel(suffix):
                    return base.with_suffix(suffix).relative_to(project).as_posix()
                try:
                    render(SimpleNamespace(project=project,scene=rel('.json'),out=rel(ext),frame=None,frames=frames))
                except (BrowserError,RuntimeError,ValueError,OSError) as exc:
                    raise ValueError(f'{field} 第 {i} 项绘制失败 {exc}') from exc
                item['file']=rel(ext)
        write(stage/'cut.json',data)
        assemble.assemble(project,out,stage/'cut.json',checks)
    if shot is not None:
        print('单镜头试片，未混入全片字幕和外部音轨')

if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('project',type=Path)
    mode=parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--out',type=Path)
    mode.add_argument('--plan',action='store_true',help='只检查分镜及时间规划，不读取素材或渲染')
    parser.add_argument('--view-width',type=int,help='规划时估算指定显示宽度下的细节像素')
    parser.add_argument('--motion',help='导出后检查运动或遮挡，填写相对工程目录的计划 JSON 路径')
    parser.add_argument('--tracks',help='同时检查轨迹，填写相对工程目录的坐标 JSON 路径')
    parser.add_argument('--shot',type=int,help='Test one numbered shot without global audio or overlays')
    parser.add_argument('--hide-layers',nargs='+',type=int,help='仅制作单镜头对照片时隐藏的图层序号，从 1 开始')
    args=parser.parse_args()
    try:
        if args.plan and (args.shot is not None or args.motion is not None or args.tracks is not None):
            parser.error('--plan 仅检查整部作品的规划，不加 --shot、--motion 或 --tracks')
        if args.tracks is not None and args.motion is None:
            parser.error('导出时 --tracks 请与 --motion 一起使用')
        if not args.plan and args.view_width is not None:
            parser.error('--view-width 仅与 --plan 配合使用')
        produce(args.project.resolve(),args.out.resolve() if args.out else None,args.shot,
                view_width=args.view_width,motion=args.motion,tracks=args.tracks,hide_layers=args.hide_layers)
    except (ValueError,TypeError,KeyError,OSError,OverflowError,subprocess.CalledProcessError) as exc:
        sys.exit(f'合成失败 {exc}')
