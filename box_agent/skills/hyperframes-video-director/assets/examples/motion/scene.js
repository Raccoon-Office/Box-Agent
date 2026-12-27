import {RoomEnvironment} from 'three/addons/environments/RoomEnvironment.js';
import * as design from './lib/design.js';
import {direct} from './lib/motion.js';
import {builder} from '/parts.js';

export async function create(ctx) {
  const {THREE:T, scene, camera, renderer, studio, film}=ctx;
  const pmrem=new T.PMREMGenerator(renderer), room=new RoomEnvironment();
  scene.environment=pmrem.fromScene(room,.025).texture;
  room.dispose(); pmrem.dispose();
  const light=film.lighting ?? {};
  scene.environmentIntensity=light.ambient ?? .48;
  renderer.toneMappingExposure=light.exposure ?? 1;
  scene.background=new T.Color(light.background ?? 0x394144);
  const fog=light.fog ?? .046;
  if (!Number.isFinite(fog) || fog<0) throw Error('lighting.fog must be a non-negative density');
  scene.fog=fog ? new T.FogExp2(scene.background,fog) : null;
  camera.fov=34;

  function source(name,color,intensity,position) {
    const options=light[name] ?? {};
    const lamp=new T.DirectionalLight(options.color ?? color,options.intensity ?? intensity);
    const xyz=options.position ?? position;
    if (!Array.isArray(xyz) || xyz.length!==3 || !xyz.every(Number.isFinite) || !Math.hypot(...xyz))
      throw Error('lighting.'+name+'.position needs a nonzero [x,y,z]');
    lamp.position.fromArray(xyz);
    return lamp;
  }
  const sun=source('sun',0xffe1bd,3.2,[-5,6,3]);
  sun.castShadow=true;
  sun.shadow.mapSize.set(2048,2048);
  sun.shadow.normalBias=.001;
  sun.shadow.bias=-.00004;
  Object.assign(sun.shadow.camera,{left:-6,right:6,bottom:-6,top:6,near:.1,far:25});
  const rim=source('rim',0xc7deff,1.65,[1,2,-3]);
  scene.add(sun,rim);

  const maps=film.surface ? await studio.maps(film.surface) : {};
  const ground=new T.Mesh(new T.PlaneGeometry(80,80),new T.MeshStandardMaterial({
    // Let flush scenery win the depth test without moving the contact plane.
    polygonOffset:true, polygonOffsetFactor:1, polygonOffsetUnits:2,
    color:film.groundColor ?? (maps.map?0xffffff:0x333c3f), roughness:maps.roughnessMap?1:.48,
    ...maps, ...film.surfaceValues
  }));
  ground.position.y=film.groundY ?? 0;
  ground.rotation.x=-Math.PI/2;
  ground.receiveShadow=true;
  scene.add(ground);

  await design.decorate?.(ctx,{sun,rim,ground});
  const notes=[];
  const buildParts=builder(ctx,notes);
  const shot=await direct(ctx,async spec=>{
    // GLBs are handled by direct(). An artist may refine just one shape
    // without losing its plan, the other parts or the shared motion solver.
    const shape=await design.build?.(ctx,spec);
    if (shape!=null) return shape;
    if (spec.parts!==undefined) return buildParts(spec);
    throw Error(spec.id+': specify model, parts or return a shape from lib/design.js build(ctx,spec)');
  });
  if (design.create && !design.decorate)
    notes.push('lib/design.js: create(ctx) is unused. Put scenery in decorate(ctx,{sun,rim,ground}).');
  if (design.build && film.actors.every(item=>item.model!==undefined))
    notes.push('lib/design.js: build() is unused because all actors load model files. '+
                'Set path, lift and turn in film.json actors to move them.');
  return notes.length ? {...shot,motionWarnings:()=>[...notes,...shot.motionWarnings()]} : shot;
}
