import {RoomEnvironment} from 'three/addons/environments/RoomEnvironment.js';
import {RoundedBoxGeometry} from 'three/addons/geometries/RoundedBoxGeometry.js';

export async function create({THREE:T,scene,camera,renderer,film,studio,watch,random,ease}) {
  const cinema=film.quality==='cinema', tau=Math.PI*2;
  const pmrem=new T.PMREMGenerator(renderer), room=new RoomEnvironment();
  scene.environment=pmrem.fromScene(room,.025).texture;
  room.dispose(); pmrem.dispose();
  scene.environmentIntensity=.48;
  const key=new T.DirectionalLight(0xffe3c4,2.35);
  key.position.set(-4,6,3); key.castShadow=true;
  const res=cinema?2048:1024;
  key.shadow.mapSize.set(res,res);
  Object.assign(key.shadow.camera,{left:-4,right:4,top:4,bottom:-4,near:.1,far:20});
  key.shadow.normalBias=.006; key.shadow.bias=-.0001;
  const rim=new T.PointLight(0xb1daff,42);
  rim.position.set(3,3,-2);
  scene.add(key,rim);
  const backdrop=0x16252a;
  scene.background=new T.Color(backdrop);
  scene.fog=new T.Fog(backdrop,11,22);
  const mat=(color,metalness,roughness,props)=>new T.MeshStandardMaterial({color,metalness,roughness,...props});
  const silver=mat(0xc8bda8,.91,.29), black=mat(0x171916,.63,.31);
  const brass=mat(0xc69251,.93,.27), dark=mat(0x060707,.33,.43);
  function put(parent,geo,m,x=0,y=0,z=0) {
    const item=new T.Mesh(geo,m);
    item.castShadow=item.receiveShadow=true;
    item.position.set(x,y,z); parent.add(item); return item;
  }
  const disc=(parent,r,h,m,x,y,z)=>put(parent,new T.CylinderGeometry(r,r,h,128),m,x,y,z);
  const box=(p,w,h,d,r,m,x,y,z)=>put(p,new RoundedBoxGeometry(w,h,d,4,r),m,x,y,z);
  const stage=mat(0x172421,.05,.66);
  put(scene,new T.PlaneGeometry(200,200),stage,0,-.21).rotation.x=-Math.PI/2;
  disc(scene,2.79,.19,stage,0,-.095,0);
  disc(scene,2.792,.009,brass,0,-.052,0);
  const pivot=new T.Group();
  scene.add(pivot);
  let focus;
  function knurl(p,r,h,m,n) {
    const ribs=new T.InstancedMesh(new T.BoxGeometry(r*2.6/n,h,.012),m,n);
    const pin=new T.Object3D();
    for(let i=0;i<n;i++){
      pin.rotation.y=i*tau/n;
      pin.position.set(r*Math.sin(pin.rotation.y),0,r*Math.cos(pin.rotation.y));
      pin.updateMatrix(); ribs.setMatrixAt(i,pin.matrix);
    }
    p.add(ribs);
  }
  function texture(n,paint,colour=true) {
    const c=document.createElement('canvas'); c.width=c.height=n;
    paint(c.getContext('2d'),n);
    const t=new T.CanvasTexture(c);
    if(colour) t.colorSpace=T.SRGBColorSpace;
    t.anisotropy=Math.min(8,renderer.capabilities.getMaxAnisotropy());
    return t;
  }
  async function rangefinder() {
    const body=new T.Group();
    const grain=texture(512,(g,n)=>{
      g.fillStyle='#777'; g.fillRect(0,0,n,n);
      for(let i=0;i<17500;i++){
        const v=55+Math.floor(random()*125);
        g.fillStyle='rgb('+[v,v,v].join(',')+')';
        g.beginPath(); g.ellipse(random()*n,random()*n,1+random()*2,1.3,random()*tau,0,tau); g.fill();
      }
    },false);
    grain.wrapS=grain.wrapT=T.RepeatWrapping; grain.repeat.set(3.2,1.3);
    const wrap=film.cover?mat(0xffffff,.04,.58,await studio.maps(film.cover)):
      mat(0x494541,.03,.68,{map:grain,bumpMap:grain,bumpScale:.02,roughnessMap:grain});
    box(body,3.58,2.06,1,.085,black,0,1.04,0);
    box(body,3.61,1.463,1.02,.082,wrap,0,.891,0);
    box(body,3.62,.16,1.03,.075,silver,0,.08,0);
    box(body,3.62,.51,1.03,.095,silver,0,1.878,0);
    const glass=mat(0x184453,.44,.17);
    for(const [x,w] of [[1.25,.63],[.61,.36],[-.72,.25]]) {
      box(body,w,.338,.071,.042,black,x,1.88,.524);
      box(body,w-.058,.28,.074,.036,glass,x,1.88,.528);
    }
    for(const [x,r,h] of [[-1.33,.29,.16],[-.72,.16,.1],[1.34,.35,.125]]) {
      const dial=disc(body,r,h,black,x,2.13+h/2,0);
      knurl(dial,r,h*.82,silver,cinema?88:52);
      disc(dial,r*.9,.022,silver,0,h/2,0);
      disc(dial,r*.32,.033,black,0,h/2,0);
    }
    box(body,.46,.074,.59,.025,black,.07,2.15,0);
    for(const x of [-.124,.264]) box(body,.088,.069,.57,.018,silver,x,2.198,0);
    const lens=new T.Group(); body.add(lens);
    lens.position.set(.17,.987,.51); lens.rotation.x=Math.PI/2;
    for(const [r,h,y,m] of [[.844,.082,.038,black],[.821,.075,.107,silver],[.762,.13,.201,black],
        [.723,.029,.28,brass],[.703,.393,.492,dark],[.68,.036,.703,silver],[.662,.082,.758,black]]) {
      disc(lens,r,h,m,0,y,0);
    }
    focus=disc(lens,.72,.239,black,0,.467,0);
    const grip=new T.Group(); grip.position.y=.033; focus.add(grip);
    knurl(grip,.72,.15,black,cinema?192:112);
    // The moving scale and thumb tab keep a black-on-black focus pull legible.
    const ivory=mat(0xeee0bc,.26,.44);
    for(let i=0;i<64;i++){
      const a=i*tau/64-.42, major=i%4===0;
      const tick=put(focus,new T.BoxGeometry(major?.014:.008,major?.054:.03,.006),ivory,
        .721*Math.sin(a),major?-.085:-.097,.721*Math.cos(a));
      tick.rotation.y=a;
    }
    box(lens,.007,.059,.021,.002,mat(0xd13717,.24,.48),.763,.227,0);
    box(focus,.215,.172,.153,.035,black,0,.015,.777);
    box(focus,.087,.012,.025,.004,brass,0,.102,.811);
    const type=texture(1024,(g,n)=>{
      g.translate(n/2,n/2); g.textAlign='center'; g.font='600 42px monospace'; g.fillStyle='#ece0c4';
      for(const [label,angle] of [['1 : 2   /   35 mm',0],['Ø  4 3   •   0 7 1 9',Math.PI]]){
        [...label].forEach((s,i)=>{g.save(); g.rotate(angle+(i-(label.length-1)/2)*.073); g.fillText(s,0,-418); g.restore();});
      }
    });
    const lettering=mat(0xffffff,.11,.48,{map:type,transparent:true,depthWrite:false});
    put(lens,new T.RingGeometry(.498,.656,128),lettering,0,.801,0).rotation.x=-Math.PI/2;
    for (const r of [.644,.505,.48,.447,.42]) {
      const ring=put(lens,new T.TorusGeometry(r,.009,8,128),r===.644?silver:black,0,.802,0);
      ring.rotation.x=Math.PI/2;
    }
    const blades=mat(0x173941,.81,.38);
    disc(lens,.412,.006,blades,0,.805,0);
    for(let i=0;i<9;i++) {
      const vane=put(lens,new T.RingGeometry(.163,.398,2,1,i*tau/9,tau/9-.018),i%2?black:blades,0,.812,0);
      vane.rotation.x=-Math.PI/2;
    }
    disc(lens,.162,.009,mat(0x010505,.04,.68),0,.813,0);
    if(cinema) {
      const edge=mat(0x233e49,.8,.18);
      for(let i=0;i<7;i++){
        const ring=put(lens,new T.TorusGeometry(.395-.009*i,.0026,5,128),edge,0,.816,0);
        ring.rotation.x=Math.PI/2;
      }
    }
    const coating=new T.MeshPhysicalMaterial({color:0x07485b,roughness:.092,metalness:.71,transparent:true,opacity:.43,
      clearcoat:.8,iridescence:cinema?.9:.32,iridescenceThicknessRange:[320,410]});
    const optic=put(lens,new T.SphereGeometry(.413,96,48),coating,0,.802,0);
    optic.scale.y=.29; optic.castShadow=false;
    watch('lens',optic,.08);
    for(const [x,y,r,m] of [[-.903,1.356,.082,mat(0xc34217,.4,.24)],[-.93,.655,.107,silver],[1.27,.962,.11,silver]]){
      const knob=disc(body,r,.054,m,x,y,.532); knob.rotation.x=Math.PI/2;
      if(m===silver) box(knob,.116,.008,.024,.003,black,0,.027,0);
    }
    const lever=box(body,.086,.415,.044,.021,silver,1.342,.782,.553);
    lever.rotation.z=.38;
    const pin=disc(body,.053,.029,black,1.27,.962,.571); pin.rotation.x=Math.PI/2;
    for(const sign of [-1,1]){
      const lug=disc(body,.085,.084,silver,1.84*sign,1.476,0);
      lug.rotation.z=Math.PI/2;
      const eye=put(body,new T.TorusGeometry(.097,.018,10,32),silver,1.928*sign,1.447,0);
      eye.rotation.y=.4*sign;
    }
    return body;
  }
  // Keep the supplied model's transforms intact, including off-centre origins.
  if(film.model!=null && film.cover!=null) throw Error('Use cover for the built-in camera only. For GLB edit a named part.');
  const model=film.model!=null?(await studio.model(film.model)).root:await rangefinder();
  const bounds=new T.Box3().setFromObject(model,true);
  const size=bounds.getSize(new T.Vector3()), center=bounds.getCenter(new T.Vector3());
  const scale=3.8/Math.max(size.x,size.y,size.z);
  if(!Number.isFinite(scale)||scale<=0) throw Error('Model has no measurable geometry');
  if(film.model) model.traverse(o=>{if(o.isMesh) o.castShadow=o.receiveShadow=true;});
  else {
    const contact=texture(128,(g,n)=>{
      g.filter='blur(6px)'; g.fillStyle='#000'; g.fillRect(13,15,n-26,n-30);
    });
    const foot=put(model,new T.PlaneGeometry(4.55,1.56),
      new T.MeshBasicMaterial({map:contact,transparent:true,opacity:.85,depthWrite:false}),0,.001,0);
    foot.rotation.x=-Math.PI/2; foot.castShadow=false;
  }
  const holder=new T.Group(); holder.add(model); pivot.add(holder);
  holder.scale.setScalar(scale); holder.position.set(-center.x,-bounds.min.y,-center.z).multiplyScalar(scale);

  const aim=size.y*scale/2, span=Math.hypot(size.x,size.z)*scale;
  const marker=new T.Object3D(); marker.position.y=aim; pivot.add(marker); watch('product',marker,.1);
  camera.fov=28;
  const v=Math.tan(camera.fov*Math.PI/360);
  // Bound perspective even for tall, flat and unusually proportioned replacement models.
  const frame=Math.max(span/camera.aspect,size.y*scale+.23*span);
  const distance=film.model?(frame/(1.84*v)+span*.5+aim*.23)/.87:frame/(1.81*v)+span*.24;
  scene.fog.near=distance+1; scene.fog.far=distance+12;
  const lock=film.events.find(e=>e.id==='focus')?.time ?? .43*film.duration;
  const turn=film.turnDegrees ?? [-44,28];
  if(!Array.isArray(turn)||turn.length!==2||!turn.every(Number.isFinite))
    throw Error('turnDegrees needs a start angle and an end angle');
  const [start,end]=turn.map(T.MathUtils.degToRad);
  return {seek(t){
    const u=t/film.duration, sweep=Math.sin(Math.PI*u);
    pivot.rotation.y=start+(end-start)*ease(0,1,t*film.fps/Math.max(1,film.frames-1));
    if(focus) focus.rotation.y=lock>0?-.66+1.08*ease(.375*lock,lock,t):.42;
    rim.position.x=3-4.3*u;
    const elevation=.23-.17*sweep, d=distance*(1.02-.15*sweep);
    camera.position.set(0,aim+d*Math.sin(elevation),d*Math.cos(elevation));
    camera.lookAt(0,aim,0);
  }};
}
