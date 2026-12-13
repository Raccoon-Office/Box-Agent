import {RoomEnvironment} from 'three/addons/environments/RoomEnvironment.js';
import {RoundedBoxGeometry} from 'three/addons/geometries/RoundedBoxGeometry.js';

export async function create({THREE:T,scene,camera,renderer,width,height,watch,event}) {
  const room=new RoomEnvironment();
  const pmrem=new T.PMREMGenerator(renderer);
  scene.environment=pmrem.fromScene(room,.035).texture;
  room.dispose(); pmrem.dispose();
  scene.background=new T.Color(0x101a2d);
  scene.fog=new T.FogExp2(0x101a2d,.055);
  renderer.toneMappingExposure=1.2;
  const material=(color,metalness,roughness)=>new T.MeshStandardMaterial({color,metalness,roughness});
  const gold=material(0xffbe66,.92,.20), steel=material(0xb9ddea,.95,.145);
  const navy=material(0x0d2630,.55,.25), floor=material(0x102032,.32,.43);
  function put(parent,geo,mat,x=0,y=0,z=0) {
    const mesh=new T.Mesh(geo,mat);
    mesh.position.set(x,y,z);
    mesh.castShadow=mesh.receiveShadow=true;
    parent.add(mesh);
    return mesh;
  }
  const key=new T.DirectionalLight(0xffe6c6,3.2);
  key.position.set(-4,7,3); key.castShadow=true;
  key.shadow.mapSize.set(1024,1024); key.shadow.normalBias=.008;
  scene.add(key);
  const rim=new T.PointLight(0x79deff,30);
  rim.position.set(3,2,-2); scene.add(rim);
  put(scene,new T.BoxGeometry(290,.1,290),floor,0,-.06);
  put(scene,new RoundedBoxGeometry(6.88,.23,2.12,4,.09),navy,0,.15);
  put(scene,new RoundedBoxGeometry(6.8,.045,2.05,3,.02),gold,0,.092);
  const supports=[];
  for(const z of [-.85,.85]) {
    const pts=[[-3.2,.26],[-3.2,2.86],[-3.18,3.01],[-3.11,3.09],[-2.98,3.12],[2.98,3.12],[3.11,3.09],[3.18,3.01],[3.2,2.86],[3.2,.26]];
    const curve=new T.CatmullRomCurve3(pts.map(([x,y])=>new T.Vector3(x,y,z)));
    const frame=put(scene,new T.TubeGeometry(curve,140,.052,12),gold);
    frame.name='brass frame';
    supports.push(frame);
    for (const x of [-3.2,3.2]) put(scene,new T.CylinderGeometry(.1,.115,.105,24),steel,x,.31,z);
  }
  const pivots=[],balls=[],centers=[];
  const length=2.22, radius=.31;
  for(let i=0;i<5;i++){
    const pivot=new T.Group(); scene.add(pivot);
    pivot.position.set(2*radius*(i-2),3.12,0); pivots.push(pivot);
    for(const side of [-1,1]){
      const end=side*.85;
      const line=put(pivot,new T.CylinderGeometry(.007,.007,Math.hypot(length,end),8),gold,0,-length/2,end/2);
      line.rotation.x=Math.atan2(end,length);
      put(pivot,new T.SphereGeometry(.07,20,12),steel,0,0,end);
    }
    const b=put(pivot,new T.SphereGeometry(radius,56,36),i===0||i===4?gold:steel,0,-length);
    balls.push(b); centers.push(new T.Vector3());
    watch('ball-'+i,b,.055,()=>true,supports);
  }
  const first=event('impact1'), interval=event('impact2')-first;
  const fit=Math.max(1,1.66/(width/height));
  camera.fov=34;
  return {
    seek(t){
      // A wave propagates through the touching balls; only an outer ball swings.
      const s=Math.sin((t-first)*Math.PI/interval)*.7*Math.exp(-.036*t);
      pivots[0].rotation.z=Math.min(0,s);
      pivots[4].rotation.z=Math.max(0,s);
      const a=.23-.09*t;
      camera.position.set(Math.sin(a)*8.8*fit,3.28+.32*Math.cos(t),Math.cos(a)*8.8*fit);
      camera.lookAt(0,1.43,0);
    },
    check(t){
      balls.forEach((b,i)=>b.getWorldPosition(centers[i]));
      const problems=[];
      for(let i=1;i<5;i++) if(centers[i].distanceTo(centers[i-1])<radius*2-.0001) problems.push('overlap '+(i-1)+'/'+i);
      return problems;
    }
  };
}
