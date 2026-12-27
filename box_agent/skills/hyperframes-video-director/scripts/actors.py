"""Local inputs and authored rigid-body actions for the Three.js director."""
import math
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


def prepare_actions(film):
    actors=film.get('actors')
    if not isinstance(actors,list) or not actors:
        raise ValueError('Keep a non-empty actors list in film.json. See references/actors.md.')
    for i,actor in enumerate(actors):
        if not isinstance(actor,dict):
            raise ValueError(f'actors[{i}]: expected an object')
        for field in ('lift','turn'):
            spec=actor.get(field)
            if isinstance(spec,dict):
                try:
                    actor[field]=(flight_keys(spec,film['fps'],film['frames']) if field=='lift'
                                  else tilt_keys(spec))
                except ValueError as exc:
                    raise ValueError(f'actors[{i}].{field}: {exc}') from exc


def motion_sources(settings,root):
    """Collect only explicitly named local models and floor maps."""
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

    for i,item in enumerate(actors):
        if 'model' in item:
            add(f'actors[{i}].model',item['model'],{'.glb'})
    surface=settings.get('surface',{})
    if not isinstance(surface,dict):
        raise ValueError('surface expects a texture map')
    for role in ('color','normal','roughness','metalness','ao','emissive'):
        if role in surface:
            add('surface.'+role,surface[role],{'.jpg','.jpeg','.png','.webp'})
    return sources
