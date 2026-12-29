// All scene assets use paths relative to this project's media directory.
function media(file) {
  if(typeof file!=='string' || /[\\:\0]/.test(file) ||
      file.split('/').some(p=>!p || p==='.' || p==='..'))
    throw Error('Expected a file relative to media/: '+file);
  return '/media/'+file.split('/').map(encodeURIComponent).join('/');
}

function tuple(values,count,name) {
  if(!Array.isArray(values) || values.length!==count || !values.every(Number.isFinite))
    throw Error(name+' requires '+count+' finite numbers');
  return values;
}

export function createStudio(T,renderer) {
  async function model(file) {
    const source=media(file);
    if(!/\.glb$/i.test(file)) throw Error('Expected a GLB model: '+file);
    const {GLTFLoader}=await import('three/addons/loaders/GLTFLoader.js');
    const manager=new T.LoadingManager();
    const missing=[];
    // GLTFLoader may return a textureless scene after an image decoding error.
    manager.onError=url=>missing.push(url.slice(0,150));
    manager.setURLModifier(url=>{
      if(/^(blob|data):/.test(url)) return url;
      const resolved=new URL(url,location.href);
      if(resolved.origin!==location.origin || !resolved.pathname.startsWith('/media/')) {
        missing.push('GLB assets must be local to media/');
        throw Error('GLB assets must be local to media/');
      }
      return resolved.href;
    });
    let gltf;
    try {
      gltf=await new GLTFLoader(manager).loadAsync(source);
    } catch(error) {
      throw Error('Could not load '+file+': '+(error.message || 'check the GLB and its dependencies'));
    }
    if(missing.length) throw Error('Missing assets in '+file+': '+missing.join(', '));
    const {scene:root,animations:clips}=gltf;
    if(!root) throw Error('No default scene in '+file);
    function part(name) {
      const matches=[];
      root.traverse(node=>{
        if(name && (node.name===name || node.userData.name===name)) matches.push(node);
      });
      if(matches.length!==1) throw Error(file+' requires one part named '+name+', found '+matches.length);
      return matches[0];
    }
    function animation(id=0,{loop=false}={}) {
      const matches=Number.isInteger(id) ? [clips[id]].filter(Boolean) : clips.filter(c=>c.name===id);
      if(matches.length!==1) throw Error(file+' requires one clip '+id+', found '+matches.length);
      const [clip]=matches;
      const mixer=new T.AnimationMixer(root);
      const action=mixer.clipAction(clip).play();
      action.paused=true;
      return seconds=>{
        if(!Number.isFinite(seconds)) throw Error('Invalid animation time in '+file);
        const t=Math.max(0,seconds);
        // Sample the exact key time, including the last key and backwards seeks.
        action.time=loop && clip.duration>0 ? t%clip.duration : Math.min(clip.duration,t);
        mixer.update(0);
      };
    }
    return {root,clips,part,animation};
  }

  const textures=new T.TextureLoader();
  async function maps({repeat,flipY=true,saturation,...files}) {
    if (saturation!==undefined && (!files.color || !Number.isFinite(saturation) || saturation<0 || saturation>1))
      throw Error('saturation needs a color texture and a value from 0 to 1');
    if(repeat!==undefined && tuple(repeat,2,'repeat').some(x=>x<=0))
      throw Error('Texture repeat must be positive');
    if(typeof flipY!=='boolean') throw Error('flipY must be a boolean');
    const params={};
    if(!Object.keys(files).length) throw Error('Expected at least one texture');
    await Promise.all(Object.entries(files).map(async ([role,file])=>{
      if(!['color','normal','roughness','metalness','ao','emissive'].includes(role))
        throw Error('Unknown texture role: '+role);
      const url=media(file);
      let map;
      try { map=await textures.loadAsync(url); }
      catch { throw Error('Could not load '+role+' texture: '+file); }
      map.colorSpace=role==='color' || role==='emissive' ? T.SRGBColorSpace : T.NoColorSpace;
      // Tint the albedo once at load time. Keep the source pixels and data maps untouched.
      if (role==='color' && saturation!==undefined && saturation!==1) {
        const layer=document.createElement('canvas');
        layer.width=map.image.width;
        layer.height=map.image.height;
        const ctx=layer.getContext('2d');
        ctx.filter='saturate('+saturation+')';
        ctx.drawImage(map.image,0,0);
        map.image=layer;
        map.needsUpdate=true;
      }
      map.flipY=flipY;
      map.anisotropy=Math.min(8,renderer.capabilities.getMaxAnisotropy());
      if(repeat) {
        map.wrapS=map.wrapT=T.RepeatWrapping;
        map.repeat.set(...repeat);
      }
      params[role==='color' ? 'map' : role+'Map']=map;
    }));
    // Standard materials multiply these channels by black or zero by default.
    if(params.metalnessMap) params.metalness=1;
    if(params.emissiveMap) params.emissive=0xffffff;
    return params;
  }

  async function decal(parent,file,{size=[1,1],position=[0,0,0],rotation=[0,0,0],geometry,flipY=true}={}) {
    if(!parent?.isObject3D) throw Error('A decal needs a parent Object3D');
    tuple(position,3,'position');
    tuple(rotation,3,'rotation');
    if(!geometry && tuple(size,2,'size').some(x=>x<=0)) throw Error('Decal size must be positive');
    if(geometry && !geometry.attributes?.uv) throw Error('Decal geometry needs UV coordinates');
    const material=new T.MeshStandardMaterial({
      ...await maps({color:file,flipY}),transparent:true,depthWrite:false,roughness:.45,
      polygonOffset:true,polygonOffsetFactor:-1,polygonOffsetUnits:-1
    });
    const mesh=new T.Mesh(geometry || new T.PlaneGeometry(...size),material);
    mesh.position.set(...position);
    mesh.rotation.set(...rotation);
    parent.add(mesh);
    return mesh;
  }
  return {model,maps,decal};
}
