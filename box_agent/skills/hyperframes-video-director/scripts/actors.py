"""Local inputs and authored rigid-body actions for the Three.js director."""
import json
import math
import re
from pathlib import Path


def flight_keys(spec,fps,frames):
    """Expand a timed jump or drop. Successive flight times scale with
    restitution, and peak height scales with its square. Land on actual frames.
    """
    kind=spec.get('type')
    start,end=spec.get('start',0),spec.get('end')
    height=spec.get('height')
    count=spec.get('rebounds',0)
    ratio=spec.get('restitution',.5)
    if (kind not in ('jump','drop') or type(count)!=int or count<0
            or not all(type(x) in (int,float) and math.isfinite(x) for x in [start,end,height,ratio])
            or not (0<=start<end<=frames/fps and height>0 and 0<ratio<=1)):
        raise ValueError('expected type jump or drop, start < end, height > 0, '
                         'integer rebounds >= 0 and restitution in (0, 1]')
    first=round(start*fps)
    last=min(frames-1,round(end*fps))
    rising=kind=='jump'
    too_short='not enough frames for these rebounds; extend the action or reduce rebounds'
    if last-first<1+int(rising)+2*count:
        raise ValueError(too_short)
    # A drop starts at the apex. The first jump has an ascent as well.
    weights=[ratio**i for i in range(count+1)]
    step=(last-first)/(2*sum(weights)-int(not rising))
    cursor=first
    keys=[[first/fps,0 if rising else height]]
    for i,weight in enumerate(weights):
        if i or rising:
            cursor+=step*weight
            keys.append([round(cursor)/fps,height*weight**2,'out'])
        cursor+=step*weight
        keys.append([round(cursor)/fps,0,'in'])
    if any(a[0]>=b[0] for a,b in zip(keys,keys[1:])):
        raise ValueError(too_short)
    return keys


def tilt_keys(spec):
    """Rotate around the perpendicular axis to lower the requested end."""
    axes={'+X':(0,-1),'-X':(0,1),'+Z':(1,0),'-Z':(-1,0)}
    end=spec.get('lower')
    rows=spec.get('keys')
    if not isinstance(end,str) or end.upper() not in axes or not isinstance(rows,list) or not rows:
        raise ValueError('use lower +X, -X, +Z or -Z and keys [[seconds, degrees, optional easing], ...]')
    x,z=axes[end.upper()]
    result=[]
    for i,row in enumerate(rows):
        if (not isinstance(row,list) or len(row) not in (2,3)
                or type(row[1]) not in (int,float) or not math.isfinite(row[1])):
            raise ValueError(f'keys[{i}]: expected [seconds, degrees, optional easing]')
        result.append([row[0],x*row[1],0,z*row[1],*row[2:]])
    return result


def surface_inputs(value):
    """The ground can use scalar PBR values alongside file-backed channels."""
    if not isinstance(value,dict):
        raise ValueError('surface expects an object')
    maps=dict(value)
    params={}
    color=maps.get('color')
    if isinstance(color,str) and color.startswith('#'):
        if not re.fullmatch(r'#[0-9a-fA-F]{6}',color):
            raise ValueError('surface.color: specify #RRGGBB or an image path')
        params['color']=maps.pop('color')
    for name in ('roughness','metalness'):
        # A scalar factor can modulate an image without replacing its path.
        key=name+'Factor' if name+'Factor' in maps else name
        if key!=name and name in maps and not isinstance(maps[name],str):
            raise ValueError(f'surface.{name}: use a single value or an image with {key}')
        if key in maps and (key!=name or not isinstance(maps[key],str)):
            v=maps.pop(key)
            if type(v) not in (float,int) or not 0<=v<=1:
                raise ValueError(f'surface.{key}: specify 0 to 1 or an image path')
            params[name]=v
    nested=maps.pop('maps',{})
    if not isinstance(nested,dict):
        raise ValueError('surface.maps expects an object of texture paths')
    for key,value in nested.items():
        if key in maps:
            raise ValueError(f'surface.maps.{key}: specify this input only once')
        maps[key]=value
    return maps,params


def prepare_actions(film):
    # Leave existing map-only plans intact, including their cinema review stamp.
    film.pop('surfaceValues',None)
    if film.get('surface') is not None:
        maps,params=surface_inputs(film['surface'])
        if params or 'maps' in film['surface']:
            film['surface']=maps if maps.keys()-{'repeat','flipY'} else None
            if params:
                film['surfaceValues']=params
    actors=film.get('actors')
    if not isinstance(actors,list) or not actors:
        raise ValueError('Keep a non-empty actors list in film.json. 动作工程用 model 或 parts 描述主体，'
                         '用 path、lift、turn 和 view 编排，改好后用 make 工程目录 --out 新文件.mp4。'
                         'See references/actors.md.')
    for i,actor in enumerate(actors):
        if not isinstance(actor,dict):
            raise ValueError(f'actors[{i}]: expected an object')
        if 'parts' in actor and 'model' in actor:
            raise ValueError(f'actors[{i}]: choose parts or model, not both')
        if 'yaw' in actor:
            if 'turn' in actor:
                raise ValueError(f'actors[{i}]: specify yaw or turn, not both')
            rows=actor.pop('yaw')
            if not isinstance(rows,list) or not rows or any(
                    not isinstance(row,list) or len(row) not in (2,3) for row in rows):
                raise ValueError(f'actors[{i}].yaw: use [[seconds, degrees, optional easing], ...]')
            actor['turn']=[[t,0,degrees,0,*ease] for t,degrees,*ease in rows]
        for field in ('lift','turn'):
            spec=actor.get(field)
            if isinstance(spec,dict):
                try:
                    actor[field]=(flight_keys(spec,film['fps'],film['frames']) if field=='lift'
                                  else tilt_keys(spec))
                except ValueError as exc:
                    raise ValueError(f'actors[{i}].{field}: {exc}') from exc


# Same texture roles as studio.maps. Scalar material fields are removed by surface_inputs.
TEXTURES=('color','normal','roughness','metalness','ao','emissive')
DIMENSIONS={'box':'长,高,深','cylinder':'顶半径,底半径,高','cone':'底半径,高',
            'sphere':'半径','torus':'环中心线半径,管半径'}


def check_plan(settings,*,design=False):
    """Opt-in authoring hints for ambiguous or silently ignored instructions."""
    actors=settings['actors']
    bases=[a for a in actors if 'on' not in a]
    errors=[]
    if settings.get('lockCamera'):
        view=settings.get('view')
        if isinstance(view,list) and len(view)>1:
            errors.append('lockCamera 与多行 view 冲突。固定机位只保留一行 view；'
                          '需要运镜则去掉 lockCamera 和 focusAt。')
    elif 'focusAt' in settings:
        errors.append('focusAt 只用于固定机位。运镜请删掉 focusAt，固定机位请加 lockCamera 并只保留一行 view。')
    lighting=settings.get('lighting')
    if isinstance(lighting,dict):
        for lamp in ('sun','rim'):
            value=lighting.get(lamp)
            if type(value) in (int,float):
                errors.append(f'lighting.{lamp}: 单个数字不会改变灯光强度，写成 {{"intensity":{value}}}。')
    surface=settings.get('surface',{})
    maps,_=surface_inputs(surface)
    for key in maps:
        if key not in (*TEXTURES,'repeat','flipY','saturation'):
            field='surface.maps.' if key in surface.get('maps',{}) else 'surface.'
            errors.append(f'{field}{key}: 地面自动铺设，删掉此字段。调整纹理密度用 surface.repeat [横向次数,纵向次数]。')
    if len(bases)>1 and not any('path' in a for a in bases) and settings.get('layout')!='row':
        parent=json.dumps(bases[0].get('id'),ensure_ascii=False)
        errors.append('多个独立主体未指定位置，默认将分开放在地面。请按画面要求选一种写法。'
                      f'上下叠放时给上层主体加 "on":{parent}，lift 从下层顶面算起。'
                      '分开摆放时在顶层写 "layout":"row" 自动并排，或分别填 path。')
    fps=settings.get('fps',24)
    for i,actor in enumerate(actors):
        name=actor.get('id') or f'actors[{i}]'
        lift=actor.get('lift')
        if (type(fps)==int and 1<=fps<=120 and isinstance(lift,list) and
                all(isinstance(row,list) and len(row)>=2 and
                    all(type(v) in (int,float) and math.isfinite(v) for v in row[:2]) for row in lift)):
            # Only isolated minima need an exact sample. A held pose may
            # begin between frames while still showing the contact.
            missed=[t for before,(t,h,*_),after in zip(lift,lift[1:],lift[2:])
                    if before[1]>0 and h==0 and after[1]>0 and math.isfinite(t*fps)
                    and abs(t*fps-round(t*fps))>1e-5]
            if missed:
                errors.append(f'{name}.lift: {missed} 秒的瞬间接触落在两帧之间。'
                              f'改用 lift 对象填 type、start、end、height、rebounds 自动安排接地，'
                              f'或把接触时刻写成整数帧号除以 {fps} 的秒数。')
        for j,part in enumerate(actor.get('parts',[])):
            # A custom build() can interpret parts as its own shape data.
            shape=part.get('shape')
            if not design and isinstance(shape,str) and shape in DIMENSIONS:
                size=part.get('size')
                labels=DIMENSIONS[shape]
                if (not isinstance(size,list) or len(size)!=labels.count(',')+1 or
                        not all(type(x) in (float,int) and math.isfinite(x) and x>0 for x in size)):
                    errors.append(f'{name}.parts[{j}].size: {shape} 用正数数组 [{labels}]。')
                elif shape=='cylinder' and size[0]!=size[1] and part.get('radius'):
                    errors.append(f'{name}.parts[{j}].radius: 上下半径不等时去掉圆角 radius，保留 size。')
            if shape=='lathe' and 'size' in part:
                errors.append(f'{name}.parts[{j}]: lathe 只用 profile 定义尺寸。去掉此部件的 size。'
                              '每个点是 [半径,高度]，at 会额外平移整个轮廓，避免重复加高度。')
    if errors:
        raise ValueError('计划尚未渲染，请一次修正以下项目后重试原命令。\n'+'\n'.join(errors))


def motion_sources(settings,root,*,design=False):
    """Collect explicitly referenced models and texture maps."""
    actors=settings.get('actors') if isinstance(settings,dict) else None
    if not isinstance(actors,list) or not actors or not all(isinstance(a,dict) for a in actors):
        raise ValueError('--plan expects a film with a non-empty actors list')
    if not root.is_dir():
        raise ValueError('--assets must be a local directory')
    sources={}

    def add(field,name,extensions):
        if (not isinstance(name,str) or any(c in name for c in '\\:\0')
                or any(part in ('','.','..') for part in name.split('/'))
                or Path(name).suffix.lower() not in extensions):
            raise ValueError(f'{field}: use a relative filename under the asset directory')
        source=(root/name).resolve()
        if not source.is_relative_to(root) or not source.is_file():
            raise ValueError(f'{field}: missing local file {name!r} under {root}. '
                             'Use --assets DIR to specify the input directory, e.g. --assets .')
        sources[name]=source

    def textures(field,maps):
        if not isinstance(maps,dict):
            raise ValueError(field+' expects a texture map')
        for role in TEXTURES:
            if role in maps:
                add(field+'.'+role,maps[role],{'.jpg','.jpeg','.png','.webp'})

    for i,item in enumerate(actors):
        if 'model' in item:
            add(f'actors[{i}].model',item['model'],{'.glb'})
        if not isinstance(item.get('parts',[]),list):
            raise ValueError(f'actors[{i}].parts must be a list')
        for j,part in enumerate(item.get('parts',[])):
            field=f'actors[{i}].parts[{j}]'
            if not isinstance(part,dict):
                raise ValueError(field+' must be an object')
            if 'material' in part:
                name=part['material']
                materials=settings.get('materials',{})
                if not isinstance(name,str) or not isinstance(materials,dict) or not isinstance(materials.get(name),dict):
                    raise ValueError(field+': use a name defined in materials')
                part=materials[name]
                field='materials.'+name
            textures(field+'.maps',part.get('maps',{}))
    if design:
        # A shape can reference a named material without any primitive parts.
        materials=settings.get('materials',{})
        if not isinstance(materials,dict):
            raise ValueError('materials expects an object of named materials')
        for name,item in materials.items():
            if not isinstance(item,dict):
                raise ValueError(f'materials.{name} expects an object')
            textures(f'materials.{name}.maps',item.get('maps',{}))
    maps,_=surface_inputs(settings.get('surface',{}))
    textures('surface',maps)
    if 'audio' in settings or 'references' in settings:
        from assemble import AUDIO,VIDEO,IMAGES
        for field,formats in [('audio',AUDIO.keys() | VIDEO.keys()),('references',IMAGES)]:
            entries=settings.get(field,[])
            if not isinstance(entries,list):
                raise ValueError(field+' must be a list')
            for i,entry in enumerate(entries):
                if isinstance(entry,dict) and 'file' in entry:
                    add(f'{field}[{i}].file',entry['file'],formats)
    return sources
