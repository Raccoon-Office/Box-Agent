"""Evidence from the current project, plus the creator's own visual observations."""
import hashlib
import json
from pathlib import Path

SOURCES=('generated','user','library')
REASONS=('offline','unavailable','failed','user-disabled')

def filled(s):
    return isinstance(s,str) and bool(s.strip())

def plan(film):
    refs=film.get('references',[])
    assets=film.get('sceneAssets',[])
    fallback=film.get('imageFallback')
    if fallback is not None:
        if not isinstance(fallback,dict) or fallback.get('reason') not in REASONS or not filled(fallback.get('detail')):
            raise ValueError('imageFallback 需记录实际限制和替代方案，见 references/art.md')
    if not refs and not fallback:
        raise ValueError('电影版缺少概念图。先生成或复用目标图，填写 references。生图受限见 references/art.md')
    if not isinstance(assets,list) or (not assets and not fallback):
        raise ValueError('电影版缺少实体素材。请接入贴图或模型并填写 sceneAssets，见 references/art.md')
    if any(r.get('source') not in SOURCES for r in refs):
        raise ValueError('每张参考图都要写 source，取 generated、user 或 library')
    for a in assets:
        if (not isinstance(a,dict) or not filled(a.get('file')) or not filled(a.get('use'))
            or a.get('source') not in SOURCES):
            raise ValueError('sceneAssets 每项需有 file、source 和 use')
        if a['file'] in [r['file'] for r in refs]:
            raise ValueError('请把概念图和实际贴到物体上的素材分开')
    if fallback:
        print('电影版生图受限，请在交付时注明',fallback['reason'],fallback['detail'],flush=True)

def fingerprint(project,film):
    h=hashlib.sha256(json.dumps(film,sort_keys=True).encode())
    files=[project/'film.json',project/'scene.js']
    for directory in ('lib','media'):
        files.extend(sorted((project/directory).rglob('*')))
    for path in files:
        if not path.is_file(): continue
        if not path.resolve().is_relative_to(project):
            raise ValueError('电影版工程素材必须位于工程内')
        h.update(path.relative_to(project).as_posix().encode()+b'\0')
        with path.open('rb') as stream:
            while block:=stream.read(1024*1024):
                h.update(block)
    return h.hexdigest()

def loaded(film,meta):
    missing=[a['file'] for a in film.get('sceneAssets',[]) if a['file'] not in meta['loadedMedia']]
    if missing:
        raise ValueError('场景没有加载声明的素材，请检查模型和贴图绑定 '+', '.join(missing))
    meta.update(sceneAssets=film.get('sceneAssets',[]),imageFallback=film.get('imageFallback'),
                references=film.get('references',[]))

def images(folder,film):
    pairs=['compare-%02d.jpg'%(i+1) for i in range(len(film.get('references',[])))]
    sheets=sorted(p.name for p in folder.glob('review-*.jpg'))
    if not sheets or not all((folder/p).is_file() for p in pairs):
        raise ValueError('预览拼图或对照图缺失，请重新 preview')
    return pairs+sheets

def prepare(folder,film):
    notes={'images':images(folder,film),'comparison':['' for _ in film.get('references',[])],
           'materials':'','motionAndText':''}
    (folder/'visual.json').write_text(json.dumps(notes,ensure_ascii=False,indent=2),encoding='utf-8')
    print('看完对照图和拼图后填写',folder/'visual.json','再用 render --review 指向这个预览目录')

def check(folder,film,stamp):
    if not folder or not all((folder/n).is_file() for n in ['review.json','visual.json']):
        raise ValueError('先完成电影版 preview 和看图记录，再用 --review 指向预览目录')
    report=json.loads((folder/'review.json').read_text(encoding='utf-8'))
    if (report.get('mode')!='preview' or report.get('status')!='inspect-images'
        or report.get('quality')!='cinema' or report.get('projectHash')!=stamp):
        raise ValueError('当前工程与通过检查的电影版预览不一致，请重新 preview')
    notes=json.loads((folder/'visual.json').read_text(encoding='utf-8-sig'))
    pairs=notes.get('comparison')
    if (notes.get('images')!=images(folder,film) or not isinstance(pairs,list)
        or len(pairs)!=len(film.get('references',[])) or not all(map(filled,pairs))
        or not all(filled(notes.get(k)) for k in ('materials','motionAndText'))):
        raise ValueError('请查看所有预览图，逐项补齐 visual.json 的对照、材质和动作文字检查记录')
    return notes
