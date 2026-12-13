// A studio-lit tabletop orrery. The mechanism is decorative, not an ephemeris.
import { RoomEnvironment } from 'three/addons/environments/RoomEnvironment.js';
import { EffectComposer } from 'three/addons/postprocessing/EffectComposer.js';
import { RenderPass } from 'three/addons/postprocessing/RenderPass.js';
import { UnrealBloomPass } from 'three/addons/postprocessing/UnrealBloomPass.js';
import { OutputPass } from 'three/addons/postprocessing/OutputPass.js';

export async function create({THREE:T,scene,camera,renderer,width,height,random,event,ease,watch}) {
  const tau=2*Math.PI, V=T.Vector3;
  const room=new RoomEnvironment(), gen=new T.PMREMGenerator(renderer);
  scene.environment=gen.fromScene(room,.04).texture;
  room.dispose(); gen.dispose();
  scene.environmentIntensity=.46;
  renderer.toneMappingExposure=1.15;
  renderer.shadowMap.enabled=false;
  scene.background=new T.Color(0x050d18);
  const composer=new EffectComposer(renderer,new T.WebGLRenderTarget(width,height,{type:T.HalfFloatType,samples:4}));
  composer.addPass(new RenderPass(scene,camera));
  composer.addPass(new UnrealBloomPass(new T.Vector2(width,height),.225,.35,1.22));
  composer.addPass(new OutputPass());
  function group(parent,x=0,y=0,z=0) {
    const g=new T.Group(); parent.add(g); g.position.set(x,y,z); return g;
  }
  function mesh(parent,geo,mat,x=0,y=0,z=0){
    const m=new T.Mesh(geo,mat);m.position.set(x,y,z);parent.add(m);return m;
  }
  function cyl(p,r,h,y,mat,x=0,z=0,segments=128){
    return mesh(p,new T.CylinderGeometry(r,r,h,segments),mat,x,y,z);
  }
  function ring(p,r,tube,y,mat){
    const tor=mesh(p,new T.TorusGeometry(r,tube,10,192),mat,0,y);
    tor.rotation.x=-Math.PI/2;
    return tor;
  }
  const metal=(color,metalness,roughness)=>new T.MeshStandardMaterial({color,metalness,roughness});
  const gold=metal(0xe3a452,.92,.245), bright=metal(0xffdb8f,.86,.20), shadow=metal(0x704127,.9,.36);
  const glass=metal(0x073043,.47,.40), ink=metal(0x071521,.46,.43);
  const etched=new T.MeshBasicMaterial({color:0xd59751});
  const amber=new T.MeshBasicMaterial({color:new T.Color(2.2,1.02,.24)});
  // Procedural enamel bands on the planets and a granular incandescent surface.
  function stone(colors,storm,lumens=0) {
    const w=768,h=384, data=new Uint8Array(w*h*4);
    const tint=colors.map(c=>new T.Color(c)), color=new T.Color();
    for(let j=0;j<h;j++)for(let i=0;i<w;i++){
      const a=i*tau/w, b=Math.PI*(j/h-.5), x=Math.cos(a)*Math.cos(b),z=Math.sin(a)*Math.cos(b),y=Math.sin(b);
      const swirl=Math.sin(4*x+3*y+Math.sin(7*z-2*x))+Math.cos(6*z+4*y+Math.sin(3*x));
      const s=storm?y*44+Math.sin(x*3+z*2)*1.25+swirl*.45:swirl*2.2+Math.sin(y*13+x*5+z*9);
      const v=.51+.25*Math.sin(s)+.12*Math.sin(s*2.87+.53*Math.sin(15*x+7*z))+.06*Math.cos(11*s+z*3)+.055*(random()-.5);
      const l=Math.min(1,Math.max(0,v));
      color.copy(tint[0]).lerp(tint[1],Math.min(1,l*2)).lerp(tint[2],Math.max(0,2*l-1)).convertLinearToSRGB();
      const ix=(j*w+i)*4;
      data[ix]=color.r*255;data[ix+1]=color.g*255;data[ix+2]=color.b*255;data[ix+3]=255;
    }
    const map=new T.DataTexture(data,w,h);
    map.colorSpace=T.SRGBColorSpace;map.magFilter=T.LinearFilter;map.minFilter=T.LinearMipmapLinearFilter;
    map.wrapS=T.RepeatWrapping;map.generateMipmaps=true;map.needsUpdate=true;
    if(lumens) return new T.MeshBasicMaterial({map,color:new T.Color(lumens,lumens,lumens)});
    return new T.MeshStandardMaterial({map,roughness:.33,metalness:.22,bumpMap:map,bumpScale:.006});
  }
  function marks(p,r,count,w,h,d,y,mat) {
    const batch=new T.InstancedMesh(new T.BoxGeometry(1,1,1),mat,count);
    const dummy=new T.Object3D();
    for(let i=0;i<count;i++){
      const a=tau*i/count;
      dummy.rotation.y=a;
      dummy.position.set(r*Math.sin(a),y,r*Math.cos(a));
      dummy.scale.set(w,h,d*(i%10===0?2.4:i%5===0?1.55:1));
      dummy.updateMatrix();batch.setMatrixAt(i,dummy.matrix);
    }
    p.add(batch);
  }
  function gear(p,x,y,z,r,count,mat) {
    const g=group(p,x,y,z);
    cyl(g,r,.06,0,mat);
    marks(g,r,count,3.65*r/count,.062,r*.112,0,mat);
    cyl(g,r*.78,.068,0,ink);
    ring(g,r*.68,.012,.045,bright);
    for(let i=0;i<4;i++) mesh(g,new T.BoxGeometry(r*1.5,.06,.045),gold,0,.033).rotation.y=i*tau/8;
    cyl(g,r*.21,.12,.035,bright);cyl(g,.04,.15,.048,shadow);
    return g;
  }
  // The concentric scale, graduations and rotating drive are real geometry.
  const instrument=group(scene), clock=group(instrument);
  for(const [r,y,h,m] of [[3.74,-.66,.19,shadow],[3.86,-.54,.09,gold],[3.81,-.36,.29,ink],[3.87,-.17,.12,gold],[3.8,-.065,.14,glass],[3.27,.016,.06,ink],[2.19,.05,.07,glass],[1.31,.087,.07,ink]])cyl(instrument,r,h,y,m);
  for(const r of [3.81,3.68,3.36,3.26,3.19,2.61,2.20,1.32]) ring(instrument,r,.014,r<2.6?.098:.044,gold);
  marks(instrument,3.52,360,.012,.016,.125,.036,bright);
  marks(instrument,3.29,72,.021,.02,.06,.06,etched);
  marks(instrument,3.812,180,.036,.19,.035,-.36,gold);
  for(let i=0;i<12;i++){
    const axis=group(instrument);axis.rotation.y=tau*i/12;
    cyl(axis,.055,.033,.05,gold,0,3.52,8);
    const star=mesh(axis,new T.OctahedronGeometry(.115),bright,0,.095,2.94);
    star.scale.set(.54,.48,1.55);
    mesh(axis,new T.BoxGeometry(.008,.012,.45),gold,0,.085,2.43);
  }
  const drive=gear(clock,0,.18,0,.985,56,gold);
  const gears=[];
  for(let j=0;j<6;j++){
    const a=j*tau/6;
    gears.push(gear(clock,1.515*Math.cos(a),.18,1.515*Math.sin(a),.49,28,j%2?bright:gold));
  }
  cyl(clock,.32,1.53,.96,shadow);
  for(let j=0;j<9;j++)cyl(clock,.34-.015*j,.051,.34+.16*j,bright);
  // Illuminated core, meridians and supporting hoops.
  const core=group(instrument,0,1.98,0);
  const sun=mesh(core,new T.SphereGeometry(.696,96,64),stone([0xc43c0d,0xff9529,0xffdb70],false,2.05));
  const halo=group(core);halo.rotation.z=.34;
  for(let i=0;i<3;i++){
    const hoop=mesh(halo,new T.TorusGeometry(.823+i*.066,.012,10,180),bright);
    hoop.rotation.y=i*tau/6;hoop.rotation.x=.22;
  }
  ring(halo,.867,.018,0,gold);
  const lamp=new T.PointLight(0xffb65a,10,11,2);core.add(lamp);
  const wheel=group(instrument,0,1.98,0);
  wheel.rotation.y=-.16;
  const theta=Math.asin(1.98/4.23), arc=Math.PI+theta*2;
  for(const [radius,tube,mat] of [[4.23,.046,gold],[4.1,.011,bright]]){
    mesh(wheel,new T.TorusGeometry(radius,tube,14,224,arc),mat).rotation.z=-theta;
  }
  const indexMarks=new T.InstancedMesh(new T.BoxGeometry(1,1,1),gold,181);
  const pointer=new T.Object3D();
  for(let i=0;i<=180;i++){
    const a=-theta+arc*i/180;
    pointer.position.set(Math.cos(a)*4.16,Math.sin(a)*4.16,0);
    pointer.rotation.z=a;
    pointer.scale.set(i%5?.041:.102,.014,.023);pointer.updateMatrix();
    indexMarks.setMatrixAt(i,pointer.matrix);
  }
  wheel.add(indexMarks);
  for(const side of [-1,1])cyl(wheel,.11,.19,-1.904,bright,3.69*side,0,32);
  const key=new T.DirectionalLight(0xffe2b2,2.2);key.position.set(-2,5,4);scene.add(key);
  const edge=new T.DirectionalLight(0x8ccfff,1.25);edge.position.set(-4,5,-2.7);scene.add(edge);
  // Orbit, radius, height, phase, angular speed, paint.
  const specs=[
    [1.28,.139,1.94,.4,1.32,[0x682617,0xb84d20,0xffca79]],
    [1.80,.244,1.42,3.41,.76,[0x05233e,0x116774,0x93ddcd]],
    [2.51,.193,2.18,-1.37,.47,[0x44214c,0x953e36,0xfbbb73]],
    [2.95,.437,1.7,-1.92,.247,[0x173254,0x2872a1,0xcbdac8]]
  ];
  const bodies=specs.map(([r,size,h,phi,rate,colors],i)=>{
    const g=group(instrument), y=1.08-.18*i;
    ring(instrument,r,.009,.32+.045*i,i%2?bright:gold);
    const arm=mesh(g,new T.BoxGeometry(r,.051,.067),gold,r/2,y);
    const pole=cyl(g,.026,h-y,(h+y)/2,bright,r);
    cyl(g,.082,.105,y,gold,r);
    cyl(g,.069,.073,h-size-.022,gold,r);
    const center=group(g,r,h,0);
    const globe=mesh(center,new T.SphereGeometry(size,72,54),stone(colors,i===3));
    if(i===3){
      const rings=group(center);rings.rotation.z=.37;rings.rotation.x=.19;
      for(let b=0;b<13;b++) if(b!==8) ring(rings,.545+b*.022,b%3?.006:.012,0,b%4?gold:bright);
    }
    if(i===1) {
      const moon=group(center);moon.rotation.z=.42;ring(moon,.405,.006,0,bright);
      mesh(moon,new T.SphereGeometry(.065,22,16),bright,.405,0);
    }
    return {r,phi,rate,g,center,globe};
  });
  // Distant, blue velvet backdrop with sparse floating flecks.
  const sky=mesh(scene,new T.SphereGeometry(78,40,24),new T.ShaderMaterial({
    side:T.BackSide, depthWrite:false, vertexShader:`
      varying vec3 v; void main(){v=position;gl_Position=projectionMatrix*modelViewMatrix*vec4(position,1.);}`,
    fragmentShader:`varying vec3 v;
      void main(){
        vec3 d=normalize(v);
        float f=.5+.5*cos(d.x*4.+d.z*2.-.3);
        float g=exp(-5.*abs(d.y+.06));
        gl_FragColor=vec4(vec3(.0018,.005,.012)+vec3(.009,.048,.087)*(f*.55+g*.55),1.);
      }`}));
  const stars=group(scene);
  for(const [n,s,color] of [[1900,.021,0xd0ebff],[320,.042,0xffce8a],[150,.055,0x6ab9eb]]){
    const pts=[];
    for(let i=0;i<n;i++){
      const a=tau*random(), b=Math.acos(2*random()-1), r=9+random()*24;
      pts.push(r*Math.cos(a)*Math.sin(b),r*Math.cos(b),r*Math.sin(a)*Math.sin(b));
    }
    const geo=new T.BufferGeometry();geo.setAttribute('position',new T.Float32BufferAttribute(pts,3));
    stars.add(new T.Points(geo,new T.PointsMaterial({size:s,color,transparent:true,opacity:.72})));
  }
  const zenith=event('zenith'), reveal=event('reveal'), hero=bodies[3].center;
  const target=new V(), head=new V();
  watch('ringed globe',hero,.04,t=>t<zenith||t>=reveal);
  watch('sun',sun,.035,t=>t>=zenith);
  return {
    seek(t) {
      for(const b of bodies) {b.g.rotation.y=b.phi+b.rate*t;b.globe.rotation.y=-.48*t;}
      sun.rotation.y=.16*t;halo.rotation.y=.43*t;
      drive.rotation.y=.15*t;gears.forEach(g=>g.rotation.y=-.30*t+.056);
      stars.rotation.y=-.018*t;
      hero.getWorldPosition(head);
      if(t<zenith){
        const u=t/zenith;
        camera.fov=32;
        camera.position.set(head.x+2.25+u,head.y+.46+.8*u,head.z+3.17+1.9*u);
        target.copy(head).lerp(new V(0,1.98,0),.165+.072*u);
      }else if(t<reveal){
        const u=(t-zenith)/(reveal-zenith);
        camera.fov=37;
        camera.position.set(2.7*Math.sin(.84-1.12*u),8.75+.9*u,1.7+u*2.5);
        target.set(0,.85,0);
      }else{
        const u=(t-reveal)/(10-reveal), a=-.78+1.03*u;
        const r=10.25+6.65*ease(.0,1,u);
        camera.position.set(r*Math.sin(a),4.2+1.45*u,r*Math.cos(a));
        camera.fov=32;
        target.set(0,2.12+.30*u,0);
      }
      camera.lookAt(target);
    },
    check() {
      const errors=[];
      for(let i=0;i<bodies.length;i++){
        const p=bodies[i].center.getWorldPosition(new V());
        if(Math.abs(Math.hypot(p.x,p.z)-specs[i][0])>.001) errors.push('orbit drift '+i);
        for(let j=0;j<i;j++){
          const q=bodies[j].center.getWorldPosition(new V());
          if(p.distanceTo(q)<specs[i][1]+specs[j][1]) errors.push('planet overlap '+i+'/'+j);
        }
      }
      return errors;
    },
    render(){composer.render(0);}
  };
}
