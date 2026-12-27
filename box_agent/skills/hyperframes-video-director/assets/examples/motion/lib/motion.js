// Absolute time in seconds. The easing on a key describes the approach to it.
import * as T from 'three';

const curves = {linear:x=>x, in:x=>x*x, out:x=>x*(2-x), smooth:x=>x*x*(3-2*x)};
const radians = T.MathUtils.degToRad;

// Consecutive "out" segments otherwise brake to zero at each waypoint and
// restart. Join velocities only on the same line with decreasing mean speed.
// Repeated positions (holds), reversals and corners keep their own easing.
function joinSlowdowns(rows) {
  const legs=rows.slice(1).map((row,i)=>{
    const dx=row.v[0]-rows[i].v[0], dz=row.v[1]-rows[i].v[1];
    const length=Math.hypot(dx,dz);
    return {row,dx,dz,length,speed:length/(row.t-rows[i].t)};
  });
  for (let i=1;i<legs.length;i++) {
    const a=legs[i-1], b=legs[i];
    if (b.row.ease!==curves.out || !(a.speed>b.speed && b.speed>0)) continue;
    if (a.dx*b.dx+a.dz*b.dz < (1-1e-9)*a.length*b.length) continue;
    if (a.row.ease===curves.linear) b.start=a.speed;
    if (a.row.ease===curves.out) a.end=b.start=(a.speed+b.speed)/2;
  }
  for (const {row,speed,start,end=0} of legs) {
    if (start===undefined && !end) continue;
    // Normalized progress goes from 0 to 1. Its endpoint derivatives,
    // multiplied by mean speed, give the shared entry and exit velocities.
    const ratio=end/speed, power=start===undefined ? 2 : (start-end)/(speed-end);
    row.ease=t=>ratio*t+(1-ratio)*(1-(1-t)**power);
  }
}

function track(name, keys, initial, valid=()=>true, join) {
  if (keys===undefined) keys=[[0,...initial]];
  if (!Array.isArray(keys) || !keys.length) throw Error(name+' needs at least one key');
  const n=initial.length;
  const rows=keys.map((row,i)=>{
    const label=name+'['+i+']';
    if (!Array.isArray(row) || ![n+1,n+2].includes(row.length) ||
        !row.slice(0,n+1).every(Number.isFinite) || !valid(row))
      throw Error(label+': expected [seconds, '+n+' values, optional easing]。'+
                  '缓动放在对应时间行的末尾。位置 [秒,X,Z]，机位 [秒,方位角,仰角,占比]，升降 [秒,高度]。'+
                  (name.endsWith('.lift')?'回弹用 lift 对象填 type、start、end、height、rebounds，可按帧自动安排接地。':''));
    if (row[0]<0 || (i && row[0]<=keys[i-1][0])) throw Error(label+': times must increase');
    const ease=row.length===n+1?'linear':row[n+1];
    if (typeof ease!=='string' || !Object.hasOwn(curves,ease))
      throw Error(label+': use linear, in, out or smooth');
    return {t:row[0],v:row.slice(1,n+1),ease:curves[ease]};
  });
  join?.(rows);
  return (t,travel)=>{
    let a=rows[0];
    if (t<=a.t) return a.v;
    for (let i=1;i<rows.length;i++) {
      const b=rows[i], f=b.ease(Math.min(1,(t-a.t)/(b.t-a.t)));
      const v=a.v.map((x,j)=>x+(b.v[j]-x)*f);
      travel?.(v[0]-a.v[0],v[1]-a.v[1]);
      if (t<=b.t) return v;
      a=b;
    }
    return a.v;
  };
}

// Measure the actual mesh, including nested transforms and repeated parts.
function vertices(root, visit) {
  root.updateWorldMatrix(true,true);
  const v=new T.Vector3(), matrix=new T.Matrix4();
  root.traverseVisible(mesh=>{
    if (!mesh.isMesh || mesh.material.visible===false) return;
    const count=mesh.isInstancedMesh ? mesh.count : 1;
    for (let i=0;i<count;i++) {
      if (mesh.isInstancedMesh) {
        mesh.getMatrixAt(i,matrix);
        matrix.premultiply(mesh.matrixWorld);
      } else matrix.copy(mesh.matrixWorld);
      for (let j=0;j<mesh.geometry.attributes.position.count;j++)
        visit(mesh.getVertexPosition(j,v).applyMatrix4(matrix),mesh,j);
    }
  });
}

// A slab containing no visible vertices or triangles separates pieces even
// when their parent moves as one. Check once in the assembled rest pose.
function partGap(boxes,extent,parts) {
  let largest=0,axis,seams=0;
  for (const k of ['x','y','z']) {
    boxes.sort((a,b)=>a.min[k]-b.min[k]);
    let end=boxes[0].max[k], sum=0, count=0;
    for (const box of boxes) {
      const gap=box.min[k]-end;
      if (gap>extent*1e-6) {
        sum=parts ? sum+gap : Math.max(sum,gap);
        count++;
      }
      end=Math.max(end,box.max[k]);
    }
    if (sum>largest) { largest=sum; axis=k; seams=count; }
  }
  // Small seams are normal. Intentional gaps remain renderable.
  if (largest>extent*.025) {
    const label=parts ? seams+' 处部件间隙合计' : '最大部件间隙';
    const hint=parts ? '。同心逐层排列时可按顺序写 parts，给主体加 "stack":"'+
                       axis+'"，去掉各层的 at、step 和 mount' : '';
    return axis.toUpperCase()+' 轴方向的'+label+'约为整体最长边的 '+Math.round(100*largest/extent)+'%'+hint;
  }
}

function actor({scene,watch,film}, root, spec, groundY, support) {
  const {id,size=1,rollAxis}=spec;
  let {rollRadius}=spec;
  if (!root?.isObject3D || root.parent) throw Error(id+': return one unattached Object3D from build');
  if (!(Number.isFinite(size) && size>0)) throw Error(id+': size must be positive');
  if (rollRadius!==undefined && !(Number.isFinite(rollRadius) && rollRadius>0))
    throw Error(id+': rollRadius must be positive');
  if (rollAxis!==undefined && !['x','y','z'].includes(rollAxis))
    throw Error(id+': use x, y or z for the original rollAxis');

  // Keep the source pivot and hierarchy intact. Pose an independent outer group.
  // Three.js draws material arrays by geometry group. With none, the mesh
  // disappears from the image but would still determine size and contact.
  root.traverseVisible(mesh=>{
    if (mesh.isMesh && Array.isArray(mesh.material) && !mesh.geometry.groups.length)
      throw Error(id+': '+mesh.geometry.type+' has a material array without groups. '+
                  'Use a single material or geometry.addGroup(start,count,materialIndex).');
  });
  const bounds=new T.Box3(), pieces=[];
  vertices(root,(p,mesh,index)=>{
    if (!Number.isFinite(p.x) || !Number.isFinite(p.y) || !Number.isFinite(p.z))
      throw Error(id+': '+(mesh.name||mesh.geometry.type)+' vertex '+index+
                  ' is not finite. Check geometry and transforms in build() or the source model.');
    if (index===0) pieces.push(new T.Box3());
    pieces[pieces.length-1].expandByPoint(p);
    bounds.expandByPoint(p);
  });
  const original=bounds.getSize(new T.Vector3()).toArray();
  const extent=Math.max(...original), scale=size/extent;
  if (!Number.isFinite(scale) || scale<=0) throw Error(id+': no measurable mesh');
  const body=new T.Group(), offset=new T.Group();
  body.name=id;
  offset.scale.setScalar(scale);
  bounds.getCenter(offset.position).multiplyScalar(-scale);
  offset.add(root);
  body.add(offset);
  let radius=0, radial=0;
  vertices(body,p=>{
    radius=Math.max(radius,p.length());
    if (rollAxis) {
      p[rollAxis]=0;
      radial=Math.max(radial,p.length());
    }
  });
  root.traverse(node=>{ if (node.isMesh) node.castShadow=node.receiveShadow=true; });
  scene.add(body);
  watch(id,body,.01);

  const rest=[0,0];
  const path=spec.path===undefined ? ()=>rest : track(id+'.path',spec.path,rest,undefined,joinSlowdowns);
  const flatPath=!support && spec.path?.length>1 &&
    spec.path.every(([,x,z])=>x===spec.path[0][1] && z===spec.path[0][2]);
  const turn=track(id+'.turn',spec.turn,[0,0,0]);
  const lift=track(id+'.lift',spec.lift,[0],row=>row[1]>=0);
  const axis=new T.Vector3(), spin=new T.Quaternion(), angles=new T.Euler();
  // For a fixed axle, orient the source once, across the first moving segment.
  // Reversing along the line must reverse the spin, not flip the model.
  const alignment=new T.Quaternion();
  if (rollAxis) {
    rollRadius ??= radial;
    if (!rollRadius) throw Error(id+': no radial extent around rollAxis');
    const original=new T.Vector3();
    original[rollAxis]=1;
    path(Infinity,(dx,dz)=>{
      if (!axis.lengthSq() && (dx||dz)) axis.set(-dz,0,dx).normalize();
    });
    if (axis.dot(original)<0) axis.negate();
    if (axis.lengthSq()) alignment.setFromUnitVectors(original,axis);
  }
  function roll(dx,dz) {
    const distance=Math.hypot(dx,dz);
    if (distance) body.quaternion.premultiply(
      spin.setFromAxisAngle(axis.set(dz,0,-dx).normalize(),distance/rollRadius));
  }
  // Compare consecutive timeline frames, not consecutive preview seeks. A
  // separate turn during rolling can be intentional, so only flag the overlap.
  let at, floor=groundY, top;
  function turnsWhileRolling() {
    if (!rollRadius || !spec.turn || !at) return false;
    const prev=Math.max(0,at-1/film.fps);
    if (lift(prev)[0]>size*1e-5 || lift(at)[0]>size*1e-5) return false;
    const [x,z]=path(prev);
    const [nextX,nextZ]=path(at);
    if (Math.hypot(nextX-x,nextZ-z)<=size*1e-7) return false;
    const previous=turn(prev);
    return turn(at).some((angle,i)=>Math.abs(angle-previous[i])>1e-5);
  }
  function pose(t) {
    at=t;
    body.quaternion.setFromEuler(angles.set(...turn(t).map(radians))).premultiply(alignment);
    const [x,z]=path(t,rollRadius ? roll : undefined);
    // A supported actor follows the horizontal centre and the actual top
    // plane. Its own path and lift are offsets, not absolute world positions.
    if (support) floor=support.topAt(t);
    body.position.set(x+(support?.center.x??0),0,z+(support?.center.z??0));
    let low=Infinity, high=-Infinity;
    vertices(body,p=>{ low=Math.min(low,p.y); high=Math.max(high,p.y); });
    body.position.y=floor+lift(t)[0]-low;
    top=body.position.y+high;
  }
  function topAt(t) {
    // Camera fitting also samples individual actors outside the normal seek.
    if (at!==t) pose(t);
    return top;
  }
  function check(t,camera) {
    let outside=false;
    bounds.makeEmpty();
    vertices(body,p=>{
      bounds.expandByPoint(p);
      p.project(camera);
      if (!(Math.max(Math.abs(p.x),Math.abs(p.y),Math.abs(p.z))<=1)) outside=true;
    });
    const errors=[];
    if (outside) errors.push('out-of-frame: '+id+' mesh');
    if (!(Math.abs(bounds.min.y-floor-lift(t)[0])<=size*1e-5)) errors.push('ground clearance: '+id);
    return errors;
  }
  const dimensions={id,original,scaled:original.map(x=>x*scale)};
  const gap=pieces.length>1 ? partGap(pieces,extent,spec.parts) : undefined;
  // Observe actual frame poses, not camera motion, shutter samples or preflight
  // seeks. A move that returns to its starting pose must still be measurable.
  const last=new T.Vector3(), rotation=new T.Quaternion(), airborneStarts=[], landings=[];
  let travel=0, degrees=0, low=Infinity, high=-Infinity, airborne=false;
  const round=x=>Math.round(x*1e5)/1e5;
  let peakTilt, startAzimuth, lastMoveFrame=null;
  function measure(index,camera) {
    const gap=bounds.min.y-floor;
    if (low!==Infinity) {
      travel+=Math.hypot(body.position.x-last.x,body.position.z-last.z);
      const angle=rotation.angleTo(body.quaternion);
      if (angle>1e-7 || body.position.distanceToSquared(last)>(size*1e-7)**2) lastMoveFrame=index;
      if (angle>1e-7) degrees+=T.MathUtils.radToDeg(angle);
    }
    low=Math.min(low,gap);
    high=Math.max(high,gap);
    const clear=gap>size*1e-5;
    if (clear && !airborne) airborneStarts.push(index);
    if (airborne && !clear) landings.push(index);
    airborne=clear;
    last.copy(body.position);
    rotation.copy(body.quaternion);
    const result={id,travel:round(travel),rotationDeg:round(degrees),
                  clearance:[round(low),round(high)],landings,lastMoveFrame};
    if (airborneStarts.length) result.airborneStarts=airborneStarts;
    if (support) result.on=support.id;
    if (!rollRadius) {
      // Compare authored axes with gravity and the actual view, including
      // camera orbits. Euler signs alone do not say which side went down.
      const inverse=rotation.clone().invert();
      const eye=camera.position.clone().sub(body.position).applyQuaternion(inverse);
      result.endAzimuth=round(T.MathUtils.radToDeg(Math.atan2(eye.x,eye.z)));
      startAzimuth ??= result.endAzimuth;
      result.startAzimuth=startAzimuth;
      const up=new T.Vector3(0,1,0).applyQuaternion(inverse);
      const key=Math.abs(up.x)>Math.abs(up.z)?'x':'z';
      const angle=round(T.MathUtils.radToDeg(Math.asin(Math.min(1,Math.abs(up[key])))));
      if (angle>(peakTilt?.degrees??0)) {
        const lower=(up[key]>0?'-':'+')+key.toUpperCase();
        const tip=new T.Vector3();
        tip[key]=-Math.sign(up[key])*radius;
        tip.applyQuaternion(rotation).add(body.position).project(camera);
        const dx=tip.x-body.position.clone().project(camera).x;
        const side=Math.abs(dx)<.02?'centre':dx<0?'left':'right';
        peakTilt={lower,degrees:angle,frame:index,side};
      }
      if (peakTilt) result.peakTilt=peakTilt;
    }
    return result;
  }
  return {id,center:body.position,radius,rest,pose,check,measure,bounds,rollRadius,
          dimensions,turnsWhileRolling,gap,support,topAt,flatPath};
}

// A ray may hit both triangles of a single face. Count only distinct opaque
// supports without a depth bias (the studio floor already has one).
function sharedPlane(hits,epsilon) {
  const meshes=new Set();
  for (const {object,face,distance} of hits) {
    if (distance>hits[0].distance+epsilon) break;
    const m=Array.isArray(object.material)?object.material[face?.materialIndex]:object.material;
    if (!face || !m?.visible || m.transparent || !m.depthWrite || !m.depthTest ||
        (m.polygonOffset && (m.polygonOffsetFactor || m.polygonOffsetUnits))) continue;
    const n=face.normal.clone().applyNormalMatrix(new T.Matrix3().getNormalMatrix(object.matrixWorld));
    if (Math.abs(n.y)>.99999) meshes.add(object);
    if (meshes.size===2) return [...meshes].map(mesh=>mesh.name || mesh.geometry.type).sort().join(' / ');
  }
}

// World-aligned boxes can overlap even when surfaces do not. Flag the time
// for inspection without rejecting intentional contact or hollow shapes.
function motionWarnings(cast,scenery) {
  const notes=[];
  const down=new T.Raycaster();
  down.ray.direction.set(0,-1,0);
  for (let i=0;i<cast.length;i++) {
    const {id,bounds,center,rollRadius,radius}=cast[i];
    if (cast[i].flatPath)
      notes.push(id+'.path 的所有坐标相同，主体没有水平位移。需要平移时改变目标行的 X 或 Z。'+
                 '固定镜头的 focusAt 只控制居中时刻。若要原地静止可保留。');
    if (cast[i].gap)
      notes.push('part gap: '+id+' '+cast[i].gap+'。放大核对细节是否悬空，检查局部偏移或重复的父级变换。'+
                 '贴合 box 表面可用 parts 的 mount 指定 face 和 points。有意分离可保留。');
    if (cast[i].turnsWhileRolling())
      notes.push(id+': turn 与自动滚动叠加。若不需要打滑，贴地滚动期间保持 turn 不变，靠 path 控制滚动。');
    if (rollRadius && Math.abs(center.y-bounds.min.y-rollRadius)>.1*rollRadius)
      notes.push('check rollAxis and rollRadius: '+id+' support height differs by over 10%');
    // A custom surface can protrude above the declared floor. Sample the
    // centre column only. A hollow object may legitimately surround it.
    down.ray.origin.copy(center).setY(bounds.max.y);
    const height=bounds.max.y-bounds.min.y;
    const inside=height-radius*1e-4;
    down.far=scenery.length>1 ? height+radius*1e-5 : inside;
    const hits=down.far>0 ? down.intersectObjects(scenery,false) : [];
    const hit=hits.length && hits[0].distance<=inside && hits[0];
    if (hits.length>1 && scenery.length>1) {
      const pair=sharedPlane(hits,radius*1e-5);
      if (pair) notes.push('coplanar: '+pair+'。'+id+' 下方有两个不透明表面重合，可能闪烁或出现斑块。'+
                           '保留一层或错开高度。普通台面只需 surface 贴图，保留原动作和机位。');
    }
    cast[i].rise=hit ? hit.point.y-bounds.min.y : 0;
    if (hit)
      notes.push('check groundY: scenery inside the vertical range of '+id+' at its centre');
    for (let j=0;j<i;j++) {
      const other=cast[j];
      if (cast[i].support===other) continue; // Contact is checked against this exact top plane.
      if (['x','y','z'].every(k=>Math.min(bounds.max[k],other.bounds.max[k]) >
                                 Math.max(bounds.min[k],other.bounds.min[k])))
        notes.push('bounds overlap: '+other.id+' / '+id+' (check paths and timing)。'
          +'独立主体默认都落到地面。若需上下叠放，先写支撑物，再在上方主体中设 on 为支撑物 id，lift 从顶面算起。');
    }
  }
  return notes;
}

// Compare centres in camera space. A moving camera can reverse the apparent
// order of two stationary objects. Only accumulate frames shown in the review.
function measureCast(cast,camera,index) {
  const points=cast.length>1 && cast.map(({center})=>center.clone().applyMatrix4(camera.matrixWorldInverse));
  return cast.map((item,i)=>{
    const result=item.measure(index,camera);
    if (item.rise>0) item.maxRise=Math.max(item.maxRise??0,item.rise);
    if (item.maxRise) result.supportRise=Number(item.maxRise.toPrecision(5));
    if (points) {
      const point=points[i];
      const left=1+points.filter(p=>p.x/-p.z < point.x/-point.z-1e-6).length;
      const near=1+points.filter(p=>p.z > point.z+1e-6).length;
      for (const [key,n] of [['leftRank',left],['nearRank',near]]) {
        const [lo,hi]=item[key]??[n,n];
        result[key]=item[key]=[Math.min(lo,n),Math.max(hi,n)];
      }
    }
    return result;
  });
}

// Fit every subject's enclosing sphere against all four perspective planes.
// A fixed radius avoids zooming in and out as a rigid body turns.
function frame(camera, actors, home, [yaw,pitch,fill], aim=actors) {
  const a=radians(yaw), b=radians(pitch);
  const back=new T.Vector3(Math.sin(a)*Math.cos(b),Math.sin(b),Math.cos(a)*Math.cos(b));
  const right=new T.Vector3(Math.cos(a),0,-Math.sin(a));
  const up=new T.Vector3().crossVectors(back,right);
  const box=new T.Box3(), sphere=new T.Sphere();
  for (const {center,radius} of aim)
    box.union(sphere.set(center,radius).getBoundingBox(new T.Box3()));
  const focus=box.getCenter(new T.Vector3()), delta=new T.Vector3();
  // Track part of the travel in the frame as well as in the background.
  // Keep the offset bounded even for a long move, then fit the actual subjects.
  if (home) delta.subVectors(home,focus).multiplyScalar(.35);
  const limit=box.min.distanceTo(box.max)*.12;
  focus.addScaledVector(delta,1/Math.hypot(1,delta.length()/limit));
  const sy=fill*Math.tan(radians(camera.getEffectiveFOV()/2)), sx=sy*camera.aspect;
  let distance=0;
  for (const {center,radius} of actors) {
    delta.subVectors(center,focus);
    const fit=(axis,slope)=>Math.abs(delta.dot(axis))/slope+radius*Math.hypot(1,1/slope);
    distance=Math.max(distance,delta.dot(back)+Math.max(fit(right,sx),fit(up,sy),radius+2*camera.near));
  }
  camera.position.copy(focus).addScaledVector(back,distance);
  camera.lookAt(focus);
}

export async function direct(ctx,build) {
  const {film,camera,studio}=ctx;
  const {actors,groundY=0}=film;
  if (!Array.isArray(actors) || !actors.length) throw Error('film.actors needs at least one subject');
  if (!Number.isFinite(groundY)) throw Error('groundY must be finite');
  const view=track('view',film.view,[20,15,.78],k=>Math.abs(k[2])<90 && k[3]>0 && k[3]<=.96);
  const cast=[], names=new Map();
  const scenery=[];
  ctx.scene.traverseVisible(node=>{
    if (node.isMesh && node.material.visible!==false && node.material.opacity!==0) scenery.push(node);
  });
  for (const spec of actors) {
    if (typeof spec?.id!=='string' || !spec.id.trim() || names.has(spec.id))
      throw Error('actors need unique non-empty ids');
    const support=names.get(spec.on);
    if (spec.on!==undefined && !support)
      throw Error(spec.id+'.on: use the id of an earlier actor with a flat top. 先写支撑物，再写上方主体。');
    const model=spec.model===undefined ? await build(spec) : (await studio.model(spec.model)).root;
    const item=actor(ctx,model,spec,groundY,support);
    names.set(spec.id,item);
    cast.push(item);
  }
  // All paths omitted: show the cast side by side, left to right at the
  // middle view. A single authored path opts out so stacking remains possible.
  const bases=cast.filter(item=>!item.support);
  if (bases.length>1 && actors.every(a=>a.on!==undefined || a.path===undefined)) {
    const angle=radians(view(film.duration/2)[0]);
    const halfWidths=bases.map(item=>item.radius*1.05);
    let cursor=-halfWidths.reduce((sum,w)=>sum+w,0);
    bases.forEach((item,i)=>{
      cursor+=halfWidths[i];
      item.rest[0]=cursor*Math.cos(angle);
      item.rest[1]=-cursor*Math.sin(angle);
      item.dimensions.defaultPath=[[0,...item.rest]];
      cursor+=halfWidths[i];
    });
  }
  const home=new T.Vector3();
  const {focusAt}=film;
  if (focusAt!==undefined && (!film.lockCamera || !Number.isFinite(focusAt) || focusAt<0 || focusAt>film.duration))
    throw Error('focusAt needs lockCamera and a time in seconds within the film');
  if (film.lockCamera) {
    // Fit the full move once, including the expanded peaks and contacts.
    // The usual per-frame mesh checks still apply between authored poses.
    if (film.view?.length>1) throw Error('lockCamera needs a single view key');
    const coverage=[], samples=new Map();
    for (const [i,item] of cast.entries()) {
      const {path=[],lift=[],turn=[]}=actors[i];
      const times=new Set(samples.get(item.support)??[0,film.duration]);
      for (const key of [...path,...lift,...turn]) times.add(key[0]);
      samples.set(item,times);
      for (const t of times) {
        item.pose(t);
        coverage.push({center:item.center.clone(),radius:item.radius});
      }
    }
    // Aim at the chosen pose, but retain every other pose when fitting the lens.
    if (focusAt!==undefined) {
      for (const item of cast) item.pose(focusAt);
      coverage.push(...cast);
    }
    frame(camera,coverage,null,view(0),focusAt===undefined?coverage:cast);
  } else {
    for (const item of cast) {
      item.pose(0);
      home.add(item.center);
      item.pose(film.duration);
      home.add(item.center);
    }
    home.multiplyScalar(.5/cast.length);
  }
  return {
    subjectSizes:cast.map(item=>item.dimensions),
    measureMotion:index=>measureCast(cast,camera,index),
    motionWarnings:()=>motionWarnings(cast,scenery),
    seek(t) {
      for (const item of cast) item.pose(t);
      if (!film.lockCamera) frame(camera,cast,home,view(t));
    },
    check(t) { return cast.flatMap(item=>item.check(t,camera)); }
  };
}
