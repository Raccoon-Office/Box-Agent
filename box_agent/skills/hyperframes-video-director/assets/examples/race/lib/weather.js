// Weather and wet-surface effects: planar mirror pass, road shader, rain streaks,
// tyre spray billboards and the lens-droplet post pass.
import * as THREE from 'three';
import { ShaderPass } from 'three/addons/postprocessing/ShaderPass.js';

const NO_REFLECT = 1;

// Mirrored camera about the road plane, rendered into a mip-mapped HDR target.
export function makeMirror(T, renderer, scene, N, P0, w, h) {
  const V = T.Vector3;
  const rt = new T.WebGLRenderTarget(w, h, {
    type: T.HalfFloatType, generateMipmaps: true,
    minFilter: T.LinearMipmapLinearFilter, magFilter: T.LinearFilter,
  });
  const cam = new T.PerspectiveCamera(); cam.layers.set(0);
  const texMat = new T.Matrix4(), plane = new T.Plane(), rot = new T.Matrix4();
  const camPos = new V(), view = new V(), look = new V(), target = new V();
  const q = new T.Vector4(), clip = new T.Vector4();
  function render(camera) {
    camPos.setFromMatrixPosition(camera.matrixWorld);
    rot.extractRotation(camera.matrixWorld);
    view.subVectors(P0, camPos).reflect(N).negate().add(P0);
    look.set(0, 0, -1).applyMatrix4(rot).add(camPos);
    target.subVectors(P0, look).reflect(N).negate().add(P0);
    cam.position.copy(view);
    cam.up.set(0, 1, 0).applyMatrix4(rot).reflect(N);
    cam.lookAt(target);
    cam.near = camera.near; cam.far = camera.far;
    cam.updateMatrixWorld();
    cam.projectionMatrix.copy(camera.projectionMatrix);
    texMat.set(.5, 0, 0, .5, 0, .5, 0, .5, 0, 0, .5, .5, 0, 0, 0, 1);
    texMat.multiply(cam.projectionMatrix).multiply(cam.matrixWorldInverse);
    // Oblique near plane: nothing below the road may leak into the reflection.
    plane.setFromNormalAndCoplanarPoint(N, P0).applyMatrix4(cam.matrixWorldInverse);
    clip.set(plane.normal.x, plane.normal.y, plane.normal.z, plane.constant);
    const e = cam.projectionMatrix.elements;
    q.x = (Math.sign(clip.x) + e[8]) / e[0]; q.y = (Math.sign(clip.y) + e[9]) / e[5]; q.z = -1; q.w = (1 + e[10]) / e[14];
    clip.multiplyScalar(2 / clip.dot(q));
    e[2] = clip.x; e[6] = clip.y; e[10] = clip.z + 1 - .003; e[14] = clip.w;
    cam.projectionMatrixInverse.copy(cam.projectionMatrix).invert();
    const prev = renderer.getRenderTarget();
    renderer.setRenderTarget(rt); renderer.clear(); renderer.render(scene, cam);
    renderer.setRenderTarget(prev);
  }
  return { rt, cam, texMat, render };
}

export function makeRoadMaterial(T, mirror, N, fog, asphalt, bump) {
  return new T.ShaderMaterial({
    uniforms: {
      tRoad: { value: asphalt }, tBump: { value: bump }, tRefl: { value: mirror.rt.texture }, uTexMat: { value: mirror.texMat },
      uCam: { value: new T.Vector3() }, uTime: { value: 0 }, uN: { value: N },
      uFogColor: { value: fog.color }, uFogDensity: { value: fog.density },
      uAmb: { value: new T.Color(1.5, 1.6, 1.75) }, uGain: { value: 1.0 },
    },
    vertexShader: `
      attribute vec2 aDS; uniform mat4 uTexMat;
      varying vec3 vW; varying vec2 vDS; varying vec4 vRC;
      void main(){ vDS=aDS; vec4 w=modelMatrix*vec4(position,1.); vW=w.xyz; vRC=uTexMat*w; gl_Position=projectionMatrix*viewMatrix*w; }`,
    fragmentShader: `
      precision highp float;
      uniform sampler2D tRefl, tRoad, tBump; uniform vec3 uCam, uN, uFogColor, uAmb; uniform float uTime, uFogDensity, uGain;
      varying vec3 vW; varying vec2 vDS; varying vec4 vRC;
      float h21(vec2 p){ vec3 p3=fract(vec3(p.xyx)*.1031); p3+=dot(p3,p3.yzx+33.33); return fract((p3.x+p3.y)*p3.z); }
      float vn(vec2 p){ vec2 i=floor(p), f=fract(p); f=f*f*(3.-2.*f);
        return mix(mix(h21(i),h21(i+vec2(1,0)),f.x), mix(h21(i+vec2(0,1)),h21(i+vec2(1,1)),f.x), f.y); }
      float fbm(vec2 p){ float a=.5,s=0.; for(int i=0;i<4;i++){ s+=a*vn(p); p=p*2.07+vec2(13.1,7.7); a*=.5; } return s; }
      vec2 ripples(vec2 p, float t){
        vec2 acc=vec2(0.);
        for(int i=0;i<2;i++){
          vec2 q=p*(1.7+float(i)*1.4)+float(i)*13.7; vec2 id=floor(q), f=fract(q)-.5;
          float h=h21(id+float(i)*7.3), ph=fract(t*(.9+h*.7)+h*10.);
          vec2 dv=f-(vec2(h21(id+3.1),h21(id+7.7))-.5)*.5; float r=length(dv), rr=ph*.45;
          acc+=normalize(dv+1e-5)*sin((r-rr)*70.)*smoothstep(rr+.05,rr,r)*smoothstep(rr-.09,rr,r)*(1.-ph);
        }
        return acc;
      }
      void main(){
        vec3 Vv=uCam-vW; float dist=length(Vv); vec3 V=Vv/dist;
        float d=vDS.x, grain=vn(vW.xz*9.);
        vec3 alb=vec3(.034,.036,.040)*(.72+.56*fbm(vW.xz*.09))*(.88+.24*grain);
        vec2 roadUV=vDS*.23;
        vec3 gravel=texture2D(tRoad,roadUV).rgb;
        alb=mix(alb,gravel*vec3(1.25,1.55,1.82),.47);
        vec2 rough=texture2D(tBump,roadUV).xy-.5;
        float aa=fwidth(d)*1.2;
        float line=1.-smoothstep(.085-aa,.085+aa,abs(abs(d)-5.82));
        alb=mix(alb, vec3(.40,.41,.42)*(.8+.2*grain), line);
        float pud=smoothstep(.50,.68,fbm(vW.xz*.17+31.));
        vec2 g=vec2(vn(vW.xz*2.3+5.),vn(vW.xz*2.3-11.))-.5;
        vec2 rp=ripples(vW.xz,uTime)/(1.+dist*.05);
        vec2 nn=g*(.035+.085*(1.-pud))+rp*(.07+.2*pud);
        nn+=rough*.16*(1.-.85*pud);
        vec3 N=normalize(uN+vec3(nn.x,0.,nn.y));
        float ndv=max(dot(N,V),.001);
        float F=.03+.97*pow(1.-ndv,5.);
        F=(F*.6+.015)*(1.-pud)+F*pud;
        vec2 ruv=vRC.xy/vRC.w+nn*(.30/(1.+dist*.035));
        float lod=1.0+2.0*(1.-pud)+dist*.010;
        vec3 refl=vec3(0.); float ws=0.;
        for(int i=-3;i<=3;i++){
          float fi=float(i), w=1.-abs(fi)/4.;
          refl+=w*textureLod(tRefl, ruv+vec2(0.,fi*.0055*(.5+pud)), lod+abs(fi)*.45).rgb; ws+=w;
        }
        refl/=ws;
        vec3 col=alb*uAmb*(1.-F)+refl*F*uGain;
        vec2 cell=floor(vW.xz*13.); float hh=h21(cell), tt=uTime*(2.+hh*3.)+hh*17.;
        float fl=step(.988,h21(cell+floor(tt)*7.31))*(1.-fract(tt))*smoothstep(.34,0.,length(fract(vW.xz*13.)-.5));
        col+=vec3(.16)*fl/(1.+dist*.05);
        col=mix(col,uFogColor,1.-exp(-uFogDensity*uFogDensity*dist*dist));
        gl_FragColor=vec4(col,1.);
      }`,
  });
}

// Rain streaks around the camera; slant follows the camera's own velocity.
export function makeRain(T, count, random, snow=false) {
  const geo = new T.InstancedBufferGeometry();
  geo.setAttribute('position', new T.Float32BufferAttribute([-.5, 0, 0, .5, 0, 0, .5, 1, 0, -.5, 1, 0], 3));
  geo.setIndex([0, 1, 2, 0, 2, 3]);
  const seed = new Float32Array(count * 3);
  for (let i = 0; i < seed.length; i++) seed[i] = random();
  geo.setAttribute('aSeed', new T.InstancedBufferAttribute(seed, 3));
  geo.instanceCount = count;
  const mat = new T.ShaderMaterial({
    transparent: true, depthWrite: false,
    defines: snow ? { SNOW: 1 } : {},
    uniforms: {
      uCenter: { value: new T.Vector3() }, uBox: { value: new T.Vector3(36, 18, 36) },
      uFall: { value: new T.Vector3(-1.2, snow ? -1.35 : -8.6, 1.0) }, uRel: { value: new T.Vector3(0, -1, 0) },
      uCam: { value: new T.Vector3() }, uTime: { value: 0 }, uLen: { value: 1 / 60 },
      uWidth: { value: snow ? .048 : .011 }, uPixel: { value: .001 }, uOpacity: { value: .34 },
      uColor: { value: new T.Color(.66, .70, .74) },
    },
    vertexShader: `
      attribute vec3 aSeed;
      uniform vec3 uCenter, uBox, uFall, uRel, uCam; uniform float uTime, uLen, uWidth, uPixel;
      varying float vA; varying vec2 vQ;
      void main(){
        vec3 p0=aSeed*uBox+uFall*uTime;
        #ifdef SNOW
          p0.xz+=.32*sin(uTime*vec2(1.2,.7)+aSeed.xz*32.);
          p0.y+=.11*cos(uTime*1.9+aSeed.y*19.);
        #endif
        vec3 r=mod(p0-uCenter+.5*uBox,uBox)-.5*uBox;
        vec3 head=uCenter+r, tail=head-uRel*uLen, toCam=uCam-head;
        float dc=length(toCam);
        vec3 side=normalize(cross(uRel,toCam));
        vec3 wp=mix(tail,head,position.y)+side*position.x*max(uWidth,dc*uPixel*1.25);
        #ifdef SNOW
          vec3 right=vec3(viewMatrix[0][0],viewMatrix[1][0],viewMatrix[2][0]);
          vec3 up=vec3(viewMatrix[0][1],viewMatrix[1][1],viewMatrix[2][1]);
          wp=head+(right*position.x+up*(position.y-.5))*uWidth*(.7+.95*aSeed.x);
        #endif
        vA=smoothstep(.5,2.5,dc)*(1.-smoothstep(uBox.x*.32,uBox.x*.5,length(r)));
        vQ=position.xy;
        gl_Position=projectionMatrix*viewMatrix*vec4(wp,1.);
      }`,
    fragmentShader: `
      uniform vec3 uColor; uniform float uOpacity; varying float vA; varying vec2 vQ;
      void main(){
        float a=(1.-abs(vQ.x)*2.)*smoothstep(0.,.3,vQ.y);
        #ifdef SNOW
          a=1.-smoothstep(.15,.5,length(vQ-vec2(0.,.5)));
        #endif
        gl_FragColor=vec4(uColor,a*uOpacity*vA);
      }`,
  });
  const mesh = new T.Mesh(geo, mat); mesh.frustumCulled = false; mesh.layers.set(NO_REFLECT); mesh.renderOrder = 6;
  return { mesh, u: mat.uniforms };
}

// Tyre spray and diffuser mist. Each particle's position is a closed-form function of its
// birth time, so the cloud can be evaluated at any time without stepping a simulation.
export function makeSpray(T, emitters, random, fog) {
  const n = emitters.reduce((a, e) => a + e.count, 0);
  const geo = new T.InstancedBufferGeometry();
  geo.setAttribute('position', new T.Float32BufferAttribute([-1, -1, 0, 1, -1, 0, 1, 1, 0, -1, 1, 0], 3));
  geo.setIndex([0, 1, 2, 0, 2, 3]);
  const center = new Float32Array(n * 3), size = new Float32Array(n), alpha = new Float32Array(n), rot = new Float32Array(n);
  const aCenter = new T.InstancedBufferAttribute(center, 3), aSize = new T.InstancedBufferAttribute(size, 1);
  const aAlpha = new T.InstancedBufferAttribute(alpha, 1), aRot = new T.InstancedBufferAttribute(rot, 1);
  for (const a of [aCenter, aSize, aAlpha]) a.setUsage(T.DynamicDrawUsage);
  geo.setAttribute('aCenter', aCenter); geo.setAttribute('aSize', aSize); geo.setAttribute('aAlpha', aAlpha); geo.setAttribute('aRot', aRot);
  geo.instanceCount = n;
  const parts = [];
  for (const e of emitters) for (let i = 0; i < e.count; i++) {
    parts.push({ e, phase: (i + random()) / e.count, r1: random(), r2: random(), r3: random() });
    rot[parts.length - 1] = random() * 6.283;
  }
  const size0 = 128, data = new Uint8Array(size0 * size0 * 4);
  const hash = (x, y) => { const s = Math.sin(x * 127.1 + y * 311.7) * 43758.5453; return s - Math.floor(s); };
  const vn = (x, y) => {
    const xi = Math.floor(x), yi = Math.floor(y), xf = x - xi, yf = y - yi, u = xf * xf * (3 - 2 * xf), v = yf * yf * (3 - 2 * yf);
    const a = hash(xi, yi), b = hash(xi + 1, yi), c = hash(xi, yi + 1), d = hash(xi + 1, yi + 1);
    return a + (b - a) * u + (c - a) * v + (a - b - c + d) * u * v;
  };
  for (let y = 0; y < size0; y++) for (let x = 0; x < size0; x++) {
    let f = 0, amp = .5, fr = 4;                      // tileable enough at this scale
    for (let o = 0; o < 4; o++) { f += amp * vn(x / size0 * fr, y / size0 * fr); fr *= 2; amp *= .5; }
    const v = Math.max(0, Math.min(255, f * 255)), i = (y * size0 + x) * 4;
    data[i] = data[i + 1] = data[i + 2] = v; data[i + 3] = 255;
  }
  const noise = new T.DataTexture(data, size0, size0); noise.wrapS = noise.wrapT = T.RepeatWrapping;
  noise.magFilter = noise.minFilter = T.LinearFilter; noise.needsUpdate = true;
  const mat = new T.ShaderMaterial({
    transparent: true, depthWrite: false,
    uniforms: {
      uRight: { value: new T.Vector3() }, uUp: { value: new T.Vector3() }, uNear: { value: 3 },
      uColor: { value: new T.Color(.62, .66, .70) }, uFogColor: { value: fog.color }, uFogDensity: { value: fog.density },
      tNoise: { value: noise }, uOpacity: { value: 1 },
    },
    vertexShader: `
      attribute vec3 aCenter; attribute float aSize, aAlpha, aRot;
      uniform vec3 uRight, uUp; uniform float uNear, uFogDensity;
      varying vec2 vQ; varying float vA, vFog, vRot;
      void main(){
        float c=cos(aRot), s=sin(aRot);
        vec2 q=vec2(position.x*c-position.y*s, position.x*s+position.y*c);
        vec3 wp=aCenter+(uRight*q.x+uUp*q.y)*aSize*.5;
        vec4 mv=viewMatrix*vec4(wp,1.); float dist=length(mv.xyz);
        vA=aAlpha*smoothstep(uNear,uNear*3.,dist);
        vFog=1.-exp(-uFogDensity*uFogDensity*dist*dist);
        vQ=position.xy; vRot=aRot;
        gl_Position=projectionMatrix*mv;
      }`,
    fragmentShader: `
      uniform sampler2D tNoise; uniform vec3 uColor, uFogColor; uniform float uOpacity;
      varying vec2 vQ; varying float vA, vFog, vRot;
      void main(){
        float r=length(vQ); if(r>1.) discard;
        float n=texture2D(tNoise, vQ*.22+.5+vec2(vRot*.37,vRot*.71)).r;
        float a=smoothstep(1.,.2,r)*(.35+1.1*n)*vA*uOpacity;
        gl_FragColor=vec4(mix(uColor,uFogColor,vFog), a);
      }`,
  });
  const mesh = new T.Mesh(geo, mat); mesh.frustumCulled = false; mesh.layers.set(NO_REFLECT); mesh.renderOrder = 5;
  const st = { px: 0, py: 0, pz: 0, fx: 0, fy: 0, fz: 0, lx: 0, ly: 0, lz: 0, ux: 0, uy: 1, uz: 0, v: 0 };
  const wind = [-1.4, .25, .9];
  function update(t, stateAt, opacity) {
    for (let i = 0; i < n; i++) {
      const p = parts[i], e = p.e, P = e.period;
      let age = t - p.phase * P; age -= Math.floor(age / P) * P;
      stateAt(e.car, t - age, st);
      const sp = Math.min(1.15, st.v / 85), up = e.up * (.55 + .9 * p.r1), lat = (p.r2 - .5) * e.spread, back = (p.r3 - .5) * e.spread * .7;
      const k = e.tau * (1 - Math.exp(-age / e.tau)), drift = age * .5, drag = st.v * e.drag;
      const vx = st.fx * (drag + back) + st.ux * up + st.lx * lat, vy = st.fy * (drag + back) + st.uy * up + st.ly * lat, vz = st.fz * (drag + back) + st.uz * up + st.lz * lat;
      center[i * 3] = st.px + st.lx * e.x + st.fx * e.z + st.ux * e.y + vx * k + wind[0] * drift;
      center[i * 3 + 1] = st.py + st.ly * e.x + st.fy * e.z + st.uy * e.y + vy * k + wind[1] * drift;
      center[i * 3 + 2] = st.pz + st.lz * e.x + st.fz * e.z + st.uz * e.y + vz * k + wind[2] * drift;
      size[i] = (e.s0 + (e.s1 - e.s0) * Math.pow(age / P, .62)) * (.7 + .6 * p.r1) * (.75 + .35 * sp);
      alpha[i] = e.alpha * Math.pow(sp, 1.5) * Math.min(1, age / .05) * Math.pow(1 - age / P, 1.4) * opacity;
    }
    aCenter.needsUpdate = true; aSize.needsUpdate = true; aAlpha.needsUpdate = true;
  }
  return { mesh, u: mat.uniforms, update };
}

// Screen-space water on the lens: beaded drops that refract the frame, running drops with
// trails, plus a restrained grade, vignette and grain.
export function makeLensPass(T, width, height) {
  const pass = new ShaderPass({
    uniforms: {
      tDiffuse: { value: null }, uTime: { value: 0 }, uFrame: { value: 0 }, uAmount: { value: .8 },
      uFlow: { value: new T.Vector2(0, -.15) }, uDry: { value: 0 }, uPanel: { value: new T.Vector2(.5,.4) }, uRes: { value: new T.Vector2(width, height) },
      uVignette: { value: .34 }, uGrain: { value: .022 },
    },
    vertexShader: 'varying vec2 vUv; void main(){ vUv=uv; gl_Position=projectionMatrix*modelViewMatrix*vec4(position,1.); }',
    fragmentShader: `
      uniform sampler2D tDiffuse; uniform float uTime, uFrame, uAmount, uVignette, uGrain, uDry; uniform vec2 uRes, uFlow, uPanel;
      varying vec2 vUv;
      vec3 h32(vec2 p){ vec3 p3=fract(vec3(p.xyx)*vec3(.1031,.1030,.0973)); p3+=dot(p3,p3.yxz+33.33); return fract((p3.xxy+p3.yzz)*p3.zyx); }
      float h21(vec2 p){ vec3 p3=fract(vec3(p.xyx)*.1031); p3+=dot(p3,p3.yzx+33.33); return fract((p3.x+p3.y)*p3.z); }
      vec3 beads(vec2 p, float scale, float t, float dens){
        vec2 st=p*scale, id=floor(st), f=fract(st)-.5; vec3 h=h32(id);
        float life=fract(t*(.09+.13*h.z)+h.x*9.);
        float on=step(h.y,dens)*smoothstep(0.,.05,life)*smoothstep(1.,.8,life);
        vec2 c=(h.xy-.5)*.5; float r=(.06+.17*fract(h.z*57.3))*on;
        float dd=length(f-c), m=smoothstep(r,r*.45,dd);
        return vec3((f-c)/max(r,1e-4)*m, m);
      }
      vec3 runners(vec2 p, float t, vec2 flow){
        vec2 cs=vec2(1./7.,1./2.6), st=p/cs;
        float cid=floor(st.x), hc=h21(vec2(cid,3.7));
        st-=flow*t*(.3+.7*hc)-vec2(0.,hc*13.);
        vec2 id=floor(st), f=fract(st)-.5; vec3 h=h32(id+vec2(cid*1.37,9.1));
        float on=step(h.x,.6);
        vec2 q=f*cs; q.x+=sin(p.y*13.+h.y*6.283)*.024*(h.z-.5);
        float dir=flow.y>=0.?-1.:1., r=mix(.011,.028,h.z)*on;
        float dd=length(q*vec2(1.,.8)), m=smoothstep(r,r*.5,dd);
        float ty=q.y*dir;
        float tr=smoothstep(r*.42,r*.12,abs(q.x))*smoothstep(r*10.,r*.6,ty)*step(0.,ty)*on;
        float bd=smoothstep(.45,.15,abs(fract(ty*70.+h.x*5.)-.5))*tr;
        return vec3(q/max(r,1e-4)*m+vec2(0.,dir)*bd*.25, max(m,tr*.5));
      }
      void main(){
        vec2 p=vec2(vUv.x*uRes.x/uRes.y, vUv.y);
        // airflow keeps the middle of the lens clear over the steering wheel display
        float dry=uDry*(1.-smoothstep(.16,.30,length((vUv-uPanel)*vec2(uRes.x/uRes.y,1.1))));
        vec3 a=beads(p,13.,uTime,.42*uAmount);
        vec3 b=runners(p,uTime,uFlow);
        vec3 c=beads(p+3.7,24.,uTime*1.31+.5,.28*uAmount);
        vec2 n=(a.xy+b.xy*.9+c.xy*.6)*(1.-.92*dry);
        float m=clamp(a.z+b.z+c.z*.7,0.,1.)*min(uAmount*1.3,1.)*(1.-.92*dry);
        vec2 off=n*vec2(uRes.y/uRes.x,1.)*.038;
        vec3 col=texture2D(tDiffuse, vUv-off).rgb;
        float l=dot(col,vec3(.2126,.7152,.0722));
        float side=dot(n,vec2(-.6,.8));                       // light from the upper left
        col=mix(col,col*1.12+.012,m);
        col*=1.-.28*m*smoothstep(.25,.95,-side);              // dark crescent on the shadow side
        col+=vec3(.30,.32,.34)*m*smoothstep(.45,.95,side);    // bright crescent opposite
        col=mix(vec3(l),col,.93)*vec3(.97,1.,1.035);
        col*=1.-uVignette*smoothstep(.28,.86,length((vUv-.5)*vec2(1.12,1.)));
        col+=(h21(vUv*uRes+uFrame*17.13)-.5)*uGrain*(.04+l);
        gl_FragColor=vec4(max(col,0.),1.);
      }`,
  });
  return pass;
}
