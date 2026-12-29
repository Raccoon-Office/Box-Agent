import * as THREE from 'three';
import { create } from '/scene.js';
import { createStudio } from '/studio.js';

const clamp = x => Math.max(0, Math.min(1, x));
const ease = (a,b,t) => { const x=clamp((t-a)/(b-a)); return x*x*(3-2*x); };
const vector = new THREE.Vector3();

export async function setup(film, width, height, outWidth=width, outHeight=height) {
  const canvas = document.querySelector('canvas');
  const renderer = new THREE.WebGLRenderer({canvas, antialias:true, preserveDrawingBuffer:true,
    powerPreference:'high-performance', alpha:false});
  const gl = renderer.getContext();
  const ext = gl.getExtension('WEBGL_debug_renderer_info');
  const gpu = ext ? gl.getParameter(ext.UNMASKED_RENDERER_WEBGL) : gl.getParameter(gl.RENDERER);
  renderer.setPixelRatio(1);
  renderer.setSize(width,height,false);
  renderer.toneMapping = THREE.ACESFilmicToneMapping;
  renderer.toneMappingExposure = 1;
  renderer.shadowMap.enabled = true;
  renderer.shadowMap.type = THREE.PCFSoftShadowMap;
  const scene = new THREE.Scene();
  const camera = new THREE.PerspectiveCamera(40,width/height,0.04,1000);
  camera.position.set(4,3,7);
  camera.lookAt(0,0,0);
  let seed = (film.seed ?? 1301) >>> 0;
  const random = () => (seed = (Math.imul(1664525,seed) + 1013904223) >>> 0) / 4294967296;
  const event = id => {
    const mark = film.events.find(m=>m.id===id);
    if (!mark) throw Error('Unknown event: '+id);
    return mark.time;
  };
  const monitors = [];
  const ray = new THREE.Raycaster();
  const origin = new THREE.Vector3();
  const projected = new THREE.Vector3();
  const watch = (name, object, margin=0.02, active=()=>true, blockers=[], minimum) => {
    const points=Array.isArray(object) ? object : [object];
    const required=minimum ?? points.length;
    if(!Number.isInteger(required) || required<1 || required>points.length ||
        !points.every(p=>p?.isObject3D) || !blockers.every(p=>p?.isObject3D))
      throw Error('Invalid visibility targets for '+name);
    monitors.push({name,points,margin,active,blockers,required});
  };
  const joints = [];
  function watchJoint(name, a, b, tolerance, active=()=>true) {
    if(typeof name!=='string' || !name.trim() || !Number.isFinite(tolerance) || tolerance<0 ||
       typeof active!=='function')
      throw Error('Invalid joint registration: expected a name, two anchors, a nonnegative tolerance and optional active(t)');
    if(!(a instanceof THREE.Object3D) || !(b instanceof THREE.Object3D) ||
       !a.parent || !b.parent || a.parent===b.parent || a.parent===scene || b.parent===scene)
      throw Error('Invalid joint registration: '+name+' requires two Object3D anchors attached to different parts below the scene root');
    const anchor = point => {
      const local=point.matrixAutoUpdate ? point.position.clone() : new THREE.Vector3().setFromMatrixPosition(point.matrix);
      if(!local.toArray().every(Number.isFinite)) throw Error('Invalid joint offset: '+name);
      return {point,part:point.parent,local,world:new THREE.Vector3()};
    };
    joints.push({name,a:anchor(a),b:anchor(b),tolerance,active});
  }
  function sampleAnchor({point,part,local,world}) {
    // audit() has refreshed the scene matrices. Detached branches can retain stale world positions.
    if(point.parent!==part || !world.setFromMatrixPosition(point.matrix).equals(local)) return false;
    let root=part;
    while(root && root!==scene) root=root.parent;
    if(!root) return false;
    world.setFromMatrixPosition(point.matrixWorld);
    return Number.isFinite(world.x) && Number.isFinite(world.y) && Number.isFinite(world.z);
  }
  const studio=createStudio(THREE,renderer);
  const ctx = {THREE,scene,camera,renderer,width,height,film,event,random,ease,clamp,watch,watchJoint,studio};
  const api = await create(ctx);
  if (typeof api?.seek!=='function') throw Error('create(ctx) must return {seek(t)}');
  await document.fonts.ready;
  const output = document.createElement('canvas');
  output.width=outWidth; output.height=outHeight;
  const mix = output.getContext('2d',{alpha:false});
  mix.imageSmoothingQuality='high';
  const resize=width!==outWidth || height!==outHeight;
  function draw(t, frameTime=t) {
    api.seek(t,frameTime);
    camera.updateProjectionMatrix();
    if(api.render) api.render(t); else renderer.render(scene,camera);
    if(gl.isContextLost()) throw Error('WebGL context lost');
  }
  function visible(object) {
    for(let p=object;p;p=p.parent) if(!p.visible) return false;
    return true;
  }
  function obstruction(name,object,margin,blockers) {
    if(!visible(object)) return {reason:'hidden: '+name};
    object.getWorldPosition(vector);
    if(blockers.length) {
      ray.far=origin.distanceTo(vector)-.001;
      ray.set(origin,vector.clone().sub(origin).normalize());
      const hit=ray.intersectObjects(blockers,true).find(h=>{
        const material=Array.isArray(h.object.material) ? h.object.material[h.face?.materialIndex] : h.object.material;
        return visible(h.object) && material?.visible!==false && !(material?.transparent && material.opacity===0);
      });
      if(hit) return {reason:'occluded: '+name+' by '+(hit.object.name||hit.object.type)};
    }
    const {x,y,z}=projected.copy(vector).project(camera);
    if(![x,y,z].every(Number.isFinite))
      return {reason:'out-of-frame: '+name, sample:{projection:'non-finite'}};
    if(Math.abs(z)>1 || Math.max(Math.abs(x),Math.abs(y))>1-2*margin)
      return {reason:'out-of-frame: '+name, sample:{screen:[(x+1)/2,(1-y)/2], depth:z, margin,
        world:vector.toArray(), cameraWorld:origin.toArray()}};
  }
  function audit(t) {
    scene.updateMatrixWorld(true);
    camera.updateMatrixWorld(true);
    const issues = [], notes = [], samples = Object.create(null);
    if (![...camera.matrixWorld.elements,...camera.projectionMatrix.elements].every(Number.isFinite))
      throw Error('Invalid camera at '+t);
    camera.getWorldPosition(origin);
    for(const {name,points,margin,active,blockers,required} of monitors) {
      if(!active(t)) continue;
      const blocked=points.map(p=>obstruction(name,p,margin,blockers)).filter(Boolean);
      const count=points.length-blocked.length;
      if(count<required) {
        const reason=blocked[0].reason+(points.length>1 ? ' ('+count+'/'+points.length+' visible)' : '');
        issues.push(reason);
        if(blocked[0].sample) samples[reason]=blocked[0].sample;
      }
      else if(count<points.length) notes.push('partial visibility: '+name+' ('+count+'/'+points.length+')');
    }
    for(const {name,a,b,tolerance,active} of joints) {
      const enabled=active(t);
      if(typeof enabled!=='boolean') throw Error('Invalid joint interval: '+name);
      if(!enabled) continue;
      if(!sampleAnchor(a) || !sampleAnchor(b)) {
        issues.push('invalid joint anchor: '+name);
        continue;
      }
      const gap=a.world.distanceTo(b.world);
      if(gap>tolerance) {
        const reason='joint gap > '+tolerance+': '+name;
        issues.push(reason);
        samples[reason]={gap:Number.isFinite(gap)?gap:null,worldA:a.world.toArray(),worldB:b.world.toArray()};
      }
    }
    const extra = api.check?.(t) ?? [];
    if (!Array.isArray(extra) || extra.some(x=>typeof x!=='string')) throw Error('check(t) must return string[]');
    if (typeof api.motionWarnings==='function') notes.push(...api.motionWarnings());
    return {issues:issues.concat(extra),notes,samples};
  }
  // Scan main-frame state in batches. A custom render() can still change it.
  window.checkStates = (start,end) => {
    if(!monitors.length && !joints.length && !api.check) return null;
    const suspect=[];
    for(let index=start;index<end;index++) {
      const t=index/film.fps;
      api.seek(t,t);
      camera.updateProjectionMatrix();
      const {issues}=audit(t);
      if(issues.length) suspect.push([index,issues]);
    }
    return suspect;
  };
  // Do not expose one camera cut in the previous shot's shutter interval.
  const cuts = [0,...film.cutFrames,film.frames];
  window.capture = (index, samples, encoding) => {
    const t=index/film.fps;
    const hi=cuts.findIndex(f=>f>index);
    const loTime=cuts[hi-1]/film.fps, hiTime=(cuts[hi]-.001)/film.fps;
    if(film.sharp?.some(([a,b])=>t>=a && t<b)) samples=1;
    if(samples===1) {
      draw(t);
      if(resize) {
        mix.globalAlpha=1;
        mix.drawImage(canvas,0,0,outWidth,outHeight);
      }
    }
    else {
      for(let i=0;i<samples;i++) {
        const dt=((i+.5)/samples-.5)*film.shutter/film.fps;
        draw(Math.max(loTime, Math.min(hiTime,t+dt)),t);
        mix.globalAlpha=1/(i+1);
        mix.drawImage(canvas,0,0,outWidth,outHeight);
      }
      api.seek(t,t);
      camera.updateProjectionMatrix();
    }
    const auditResult = audit(t);
    if (typeof api.measureMotion==='function') auditResult.subjectMotion=api.measureMotion(index);
    const data=(samples===1 && !resize ? canvas : output).toDataURL(encoding,.965);
    if(!data.startsWith('data:image/')) throw Error('Empty capture at '+index);
    return {data:data.split(',')[1],...auditResult};
  };
  const info={gpu,revision:THREE.REVISION};
  if (Array.isArray(api.subjectSizes)) info.subjectSizes=api.subjectSizes;
  return info;
}
