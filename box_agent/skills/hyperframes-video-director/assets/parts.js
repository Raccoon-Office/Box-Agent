// Static geometry only. Motion, framing and contact stay with the director.
import * as T from 'three';
import {RoundedBoxGeometry} from 'three/addons/geometries/RoundedBoxGeometry.js';

function vector(label,v,n) {
  if (!Array.isArray(v) || v.length!==n || !v.every(Number.isFinite))
    throw Error(label+' needs '+n+' finite numbers');
  return v;
}

// Keep planar cap UVs for photographs. Round only the two side rims.
function cylinder(top,bottom,height,radius) {
  if (!radius) return new T.CylinderGeometry(top,bottom,height,64);
  if (top!==bottom) throw Error('cylinder rounding needs equal ends; omit radius for tapered shapes');
  const limit=Math.min(top,height/2);
  if (!Number.isFinite(radius) || radius<0 || radius>=limit)
    throw Error('cylinder radius must be >= 0 and < '+limit+' for this size');
  const sides=64, steps=4;
  const geo=new T.CylinderGeometry(top-radius,top-radius,height,sides,2*steps+1);
  const {position,normal,uv}=geo.attributes;
  for (let row=0;row<=2*steps+1;row++) {
    const sign=row<=steps ? 1 : -1;
    const angle=Math.max(steps-row,row-steps-1)*Math.PI/(2*steps);
    const c=Math.cos(angle), s=Math.sin(angle);
    const r=top-radius+radius*c, y=sign*(height/2-radius+radius*s);
    for (let j=0;j<=sides;j++) {
      const i=row*(sides+1)+j, x=normal.getX(i), z=normal.getZ(i);
      position.setXYZ(i,x*r,y,z*r);
      normal.setXYZ(i,x*c,sign*s,z*c);
      uv.setY(i,.5+y/height);
    }
  }
  return geo;
}

function geometry({shape,size,radius=0,profile}) {
  if (shape==='lathe') {
    if (!Array.isArray(profile) || profile.length<2)
      throw Error('lathe needs a profile of [radius,y] pairs from bottom to top');
    return new T.LatheGeometry(profile.map(p=>{
      const [r,y]=vector('profile',p,2);
      if (r<0) throw Error('negative profile radius');
      return new T.Vector2(r,y);
    }),64);
  }
  const dims={box:3,cylinder:3,cone:2,sphere:1,torus:2}[shape];
  if (!dims) throw Error('shape must be box, cylinder, cone, sphere, torus or lathe');
  const [a,b,c]=vector(shape+'.size',size,dims);
  if (size.some(x=>x<=0)) throw Error('use positive dimensions, cone for a pointed tip');
  switch (shape) {
    case 'box':
      if (!Number.isFinite(radius) || radius<0 || radius>Math.min(...size)/2)
        throw Error('box radius must be between 0 and '+Math.min(...size)/2+' for this size');
      return radius ? new RoundedBoxGeometry(a,b,c,4,radius) : new T.BoxGeometry(a,b,c);
    case 'cylinder': return cylinder(a,b,c,radius);
    case 'cone': return new T.ConeGeometry(a,b,64);
    case 'sphere': return new T.SphereGeometry(a,48,32);
    case 'torus': return new T.TorusGeometry(a,b,16,64).rotateX(-Math.PI/2);
  }
}

async function material(studio,{color='#ffffff',metalness,roughness,clearcoat,clearcoatRoughness,maps}) {
  const options=maps ? await studio.maps(maps) : {};
  for (const [key,value] of Object.entries({metalness,roughness,clearcoat,clearcoatRoughness})) {
    if (value===undefined) continue;
    if (!Number.isFinite(value) || value<0 || value>1) throw Error(key+' must be between 0 and 1');
    options[key]=value;
  }
  const Material=clearcoat!==undefined || clearcoatRoughness!==undefined
    ? T.MeshPhysicalMaterial : T.MeshStandardMaterial;
  return new Material({color,roughness:options.roughnessMap?1:.4,...options});
}

// Work in the parent box's local frame. Cloning the face basis onto each
// detail avoids applying the rotated parent's transform or offset twice.
function mount(p,boxes,geo,mat) {
  if (['at','rotate','count','step'].some(k=>p[k]!==undefined))
    throw Error('mount uses points instead of at, rotate, count or step');
  const {part=0,face,points=[[0,0]]}=p.mount??{};
  const box=boxes.get(part);
  if (!box) throw Error('mount.part needs a previous single box index, starting at 0');
  if (typeof face!=='string' || !/^[+-][XYZ]$/.test(face))
    throw Error('mount.face needs +X, -X, +Y, -Y, +Z or -Z');
  if (!Array.isArray(points) || !points.length || points.length>256)
    throw Error('mount.points needs 1 to 256 [right, up] pairs');
  const axis=face[1].toLowerCase(), sign=face[0]==='+'?1:-1;
  const normal=new T.Vector3();
  normal[axis]=sign;
  const up=axis==='y' ? new T.Vector3(0,0,-sign) : new T.Vector3(0,1,0);
  const right=new T.Vector3().crossVectors(up,normal);
  const basis=new T.Matrix4().makeBasis(right,normal,up.clone().negate());
  const half=new T.Vector3(...box.part.size).multiplyScalar(.5);
  const limit=v=>Math.abs(half.dot(v))-(box.part.radius??0);
  geo.computeBoundingBox();
  for (const point of points) {
    const [x,y]=vector('mount point',point,2);
    if (Math.abs(x)>limit(right) || Math.abs(y)>limit(up))
      throw Error('mount point outside flat face: use offsets from its centre within ±'+
                  limit(right).toPrecision(4)+', ±'+limit(up).toPrecision(4));
    const mesh=new T.Mesh(geo,mat);
    mesh.setRotationFromMatrix(basis);
    mesh.position.copy(normal).multiplyScalar(half[axis]-geo.boundingBox.min.y)
        .addScaledVector(right,x).addScaledVector(up,y);
    box.mesh.add(mesh);
  }
}

// The bounding boxes of a ring and its core overlap even across empty space.
// Only suggest a shared edit if every copy surrounds the same straight wall.
function radialGaps(id,rings,cores,notes) {
  for (const [index,copies] of rings) {
    const [major,tube]=copies[0].part.size;
    let wall, buried=true;
    for (const ring of copies) {
      let nearest;
      for (const core of cores) {
        const [r,bottom,h]=core.part.size;
        if (r!==bottom || Math.abs(core.axis.dot(ring.axis))<1-1e-9) continue;
        const delta=ring.centre.clone().sub(core.centre);
        const y=delta.dot(core.axis);
        if (Math.abs(y)>h/2-(core.part.radius??0) ||
            delta.addScaledVector(core.axis,-y).length()>r*1e-6) continue;
        if (!nearest || r>nearest.part.size[0]) nearest=core;
      }
      if (!nearest || (wall && wall.index!==nearest.index)) { wall=null; break; }
      wall=nearest;
      // Stay inside the inscribed 64-sided wall and clear of the rounded end caps.
      const [r,,height]=wall.part.size;
      const y=ring.centre.clone().sub(wall.centre).dot(wall.axis);
      if (major+tube>=r*Math.cos(Math.PI/64) || Math.abs(y)+tube>=height/2-(wall.part.radius??0))
        buried=false;
    }
    if (!wall) continue;
    const radius=wall.part.size[0], gap=major-tube-radius;
    if (!buried && gap<=major*.025) continue;
    const fmt=n=>Number(n.toPrecision(8));
    const issue=buried ? 'radial occlusion: 圆环完全藏在同轴柱体内' :
                         'radial gap: 圆环与同轴柱体的径向间隙为 '+fmt(gap)+'（局部尺寸）';
    notes.push(issue+'。若应贴合 parts['+wall.index+'] 外壁，只改 '+id+'.parts['+index+
               '].size[0] 为 '+fmt(radius+tube)+'（柱半径 + 管半径）。有意分离或隐藏时保留。');
  }
}

export function builder({film,studio},notes=[]) {
  const cache=new Map();
  return async ({id,parts,stack})=>{
    if (stack!==undefined && !['x','y','z'].includes(stack))
      throw Error(id+'.stack: use x, y or z');
    let edge=0;
    if (!Array.isArray(parts) || !parts.length) throw Error(id+': expected non-empty parts');
    const group=new T.Group(), errors=[], boxes=new Map(), rings=new Map(), cores=[];
    for (const [index,p] of parts.entries()) {
      try {
        const {at=[0,0,0],rotate=[0,0,0],count=1,step,material:name}=p;
        if (!Number.isInteger(count) || count<1 || count>256) throw Error('count must be 1 to 256');
        if (stack && ['at','step','mount'].some(key=>p[key]!==undefined))
          throw Error('stack automatically aligns all parts; omit at, step and mount or remove stack');
        const origin=new T.Vector3(...vector('at',at,3));
        const spacing=new T.Vector3(...vector('step',count>1 && !stack?step:[0,0,0],3));
        const rotation=vector('rotate',rotate,3).map(T.MathUtils.degToRad);
        const geo=geometry(p);
        if (name!==undefined) {
          if (typeof name!=='string' || !Object.hasOwn(film.materials??{},name))
            throw Error('unknown material '+name+'; define it in film.materials');
          if (!cache.has(name)) cache.set(name,await material(studio,film.materials[name]));
        }
        const mat=name===undefined ? await material(studio,p) : cache.get(name);
        if (p.mount!==undefined) {
          mount(p,boxes,geo,mat);
          continue;
        }
        for (let j=0;j<count;j++) {
          const mesh=new T.Mesh(geo,mat);
          mesh.rotation.set(...rotation);
          if (stack) {
            // Each rotated mesh has its own local origin, including asymmetric profiles.
            const bounds=new T.Box3().setFromObject(mesh,true);
            bounds.getCenter(mesh.position).negate();
            mesh.position[stack]=edge-bounds.min[stack];
            edge+=bounds.max[stack]-bounds.min[stack];
          } else mesh.position.copy(origin).addScaledVector(spacing,j);
          group.add(mesh);
          if (p.shape==='box' && count===1) boxes.set(index,{part:p,mesh});
          if (p.shape==='torus' || p.shape==='cylinder') {
            const axis=new T.Vector3(0,1,0).applyQuaternion(mesh.quaternion);
            const piece={index,part:p,centre:mesh.position,axis};
            if (p.shape==='cylinder') cores.push(piece);
            else {
              if (!rings.has(index)) rings.set(index,[]);
              rings.get(index).push(piece);
            }
          }
        }
      } catch (e) {
        errors.push(id+'.parts['+index+']: '+e.message);
      }
    }
    if (errors.length) throw Error(errors.join('\n'));
    radialGaps(id,rings,cores,notes);
    return group;
  };
}
