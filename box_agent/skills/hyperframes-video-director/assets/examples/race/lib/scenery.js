// Static scenery: wet road ribbon, kerbs, verges, armco, catch fence, boards, bridge,
// grandstand, forest terrain and the overcast sky.
import { mergeGeometries } from 'three/addons/utils/BufferGeometryUtils.js';
import { TRACK, ribbon, kerbGeometry, placeOnTrack, canvasTexture } from './track.js';

const NO_REFLECT = 1;          // layer kept out of the mirrored pass (flat on the mirror plane)

function hash2(x, z) { const s = Math.sin(x * 127.1 + z * 311.7) * 43758.5453; return s - Math.floor(s); }
function vnoise(x, z) {
  const xi = Math.floor(x), zi = Math.floor(z), xf = x - xi, zf = z - zi;
  const u = xf * xf * (3 - 2 * xf), v = zf * zf * (3 - 2 * zf);
  const a = hash2(xi, zi), b = hash2(xi + 1, zi), c = hash2(xi, zi + 1), d = hash2(xi + 1, zi + 1);
  return a + (b - a) * u + (c - a) * v + (a - b - c + d) * u * v;
}
function fbm(x, z) { let a = .5, s = 0; for (let i = 0; i < 4; i++) { s += a * vnoise(x, z); x = x * 2.03 + 11.7; z = z * 2.03 + 5.3; a *= .5; } return s; }
const sstep = (a, b, x) => { const t = Math.max(0, Math.min(1, (x - a) / (b - a))); return t * t * (3 - 2 * t); };

export function buildScenery(T, cl, scene, random, roadMaterial, fog) {
  const V = T.Vector3, group = new T.Group(); scene.add(group);
  const sA = cl.s0, sB = cl.s0 + cl.length;
  const P = new V(), F = new V(), L = new V();
  const planeY = (x, z) => -TRACK.gradeX * x - TRACK.gradeZ * z;

  // Road surface (own shader, see weather.js) and its flat neighbours.
  const road = new T.Mesh(ribbon(cl, sA, sB, 2, -TRACK.runoff, TRACK.runoff), roadMaterial);
  road.layers.set(NO_REFLECT); group.add(road);
  const wornPaint = canvasTexture(256, 1024, (ctx, w, h) => {
    ctx.fillStyle = '#eeeeee'; ctx.fillRect(0,0,w,h);
    for (let i=0;i<9000;i++) {
      ctx.fillStyle = i%2 ? 'rgba(15,19,23,.17)' : 'rgba(200,202,195,.3)';
      ctx.fillRect(w*Math.pow(hash2(i,8),1.4), h*hash2(i,7), 1+hash2(i,1)*3, 1+hash2(i,2)*8);
    }
    for (let i=0;i<8;i++) {
      ctx.fillStyle='rgba(11,16,18,.35)'; ctx.fillRect(0,128*i,w,4);
    }
    for (let i=0;i<30;i++) {
      ctx.fillStyle='rgba(13,19,22,.09)';
      ctx.fillRect(10+Math.floor(hash2(i,6)*72),0,2+hash2(i,4)*8,h);
    }
  }, true);
  const kerbMat = new T.MeshStandardMaterial({ map: wornPaint, vertexColors: true, roughness: .32 });
  for (const [a, b, side] of [[322, 441, 1], [431, 492, -1], [506, 571, 1], [559, 610, -1], [615, 660, 1], [663, 730, -1], [720, 815, 1]]) {
    const m = new T.Mesh(kerbGeometry(cl, a, b, side), kerbMat); m.layers.set(NO_REFLECT); group.add(m);
  }
  const turf = canvasTexture(256, 256, (ctx, w, h) => {
    ctx.fillStyle = '#253526'; ctx.fillRect(0, 0, w, h);
    for (let i = 0; i < 7000; i++) {
      ctx.fillStyle = i % 2 ? 'rgba(127,142,75,.22)' : 'rgba(5,14,19,.5)';
      ctx.fillRect(hash2(i,1)*w, hash2(i,2)*h, 1, 2+hash2(i,3)*6);
    }
  }, true);
  turf.repeat.set(.125, .125);
  const grass = new T.MeshStandardMaterial({ map: turf, roughness: .96 });
  // Thin wet white edge, with a wider faded green paint strip beyond the kerb.
  for (const [a,b,sign] of [[420,500,-1],[498,592,1],[558,621,-1],[649,750,-1]]) {
    for (const [u,v,color] of [[7.29,7.45,0xcdd2ca],[7.45,8.35,0x1c6255]]) {
      const g = ribbon(cl, a, b, 1, sign > 0 ? u : -v, sign > 0 ? v : -u, .018, .018);
      const strip = new T.Mesh(g, new T.MeshStandardMaterial({ color, roughness:.42 }));
      strip.layers.set(NO_REFLECT); group.add(strip);
    }
  }
  for (const [d0, d1, l0, l1] of [[7.5, 13, -.015, -.015], [13, 22, -.015, -1.9], [-13, -7.5, -.015, -.015], [-22, -13, -1.9, -.015]]) {
    const m = new T.Mesh(ribbon(cl, sA, sB, 4, d0, d1, l0, l1), grass); m.layers.set(NO_REFLECT); group.add(m);
  }

  // Armco barriers with posts.
  const steel = new T.MeshStandardMaterial({ color: 0x8b9298, metalness: .78, roughness: .4, side: T.DoubleSide });
  const barriers = new T.Group(); group.add(barriers);
  const rail = d => [0, 1, 2, 3, 4, 5, 6].map(i => [d - Math.sign(d) * (i % 2 ? .06 : 0), .30 + i * .117]);
  for (const d of [TRACK.barrier, -TRACK.barrier]) {
    const g = ribbon(cl, sA, sB, 3, 0, 0, 0, 0, rail(d)); g.computeVertexNormals();
    const m = new T.Mesh(g, steel); m.name = 'armco'; barriers.add(m);
  }
  const dummy = new T.Object3D();
  const postCount = Math.floor((sB - sA) / 4) * 2;
  const posts = new T.InstancedMesh(new T.BoxGeometry(.1, 1.02, .1), steel, postCount);
  for (let i = 0, k = 0; i < postCount / 2; i++) for (const d of [TRACK.barrier + .07, -TRACK.barrier - .07]) {
    placeOnTrack(cl, dummy, sA + i * 4, d, .51, 'fwd'); dummy.updateMatrix(); posts.setMatrixAt(k++, dummy.matrix);
  }
  barriers.add(posts);

  // Catch fence on the outside of the two corners, with a wire texture that mips into a veil.
  const wire = canvasTexture(64, 64, (c, w, h) => {
    c.clearRect(0, 0, w, h); c.strokeStyle = 'rgba(196,202,208,.95)'; c.lineWidth = 2.6;
    for (let i = -w; i < w * 2; i += 16) { c.beginPath(); c.moveTo(i, 0); c.lineTo(i + h, h); c.stroke(); c.beginPath(); c.moveTo(i + h, 0); c.lineTo(i, h); c.stroke(); }
    c.lineWidth = 4; c.beginPath(); c.moveTo(0, 2); c.lineTo(w, 2); c.stroke();
  }, true);
  wire.repeat.set(1 / .32, 1 / .32);
  const fenceMat = new T.MeshLambertMaterial({ map: wire, transparent: true, side: T.DoubleSide, depthWrite: false });
  const fenceSpans = [[415, 600, 1], [580, 725, -1]];
  for (const [a, b, side] of fenceSpans) {
    const prof = side > 0 ? [[10.52, 1.0], [10.86, 3.8]] : [[-10.86, 3.8], [-10.52, 1.0]];
    const m = new T.Mesh(ribbon(cl, a, b, 4, 0, 0, 0, 0, prof), fenceMat); m.renderOrder = 2; group.add(m);
  }
  const fp = new T.InstancedMesh(new T.BoxGeometry(.09, 2.95, .09), steel, 48);
  for (let i = 0, k = 0; i < 48; i++) {
    const [a, b, side] = fenceSpans[i < 26 ? 0 : 1], s = a + (b - a) * (i < 26 ? i / 25 : (i - 26) / 21);
    placeOnTrack(cl, dummy, s, side * 10.69, 2.36, 'fwd'); dummy.updateMatrix(); fp.setMatrixAt(k++, dummy.matrix);
  }
  group.add(fp);

  // Segmented painted safety wall behind the outside of Les Combes.
  const wall = new T.InstancedMesh(new T.BoxGeometry(.75, 1.2, 1.56),
    new T.MeshStandardMaterial({ roughness: .42 }), 140);
  for (let i=0; i<140; i++) {
    const side = i < 86 ? 1 : -1;
    const s = i < 86 ? 416+i*1.36 : 506+(i-86)*1.36;
    placeOnTrack(cl, dummy, s, 9.92*side, .59, 'fwd');
    dummy.updateMatrix(); wall.setMatrixAt(i,dummy.matrix);
    wall.setColorAt(i,new T.Color(Math.floor(i/5)%2 ? 0xbc931e : 0x9c1820).multiplyScalar(.72+.25*hash2(i,1)));
  }
  wall.name = 'painted barrier'; barriers.add(wall);

  // Advertising boards with made-up names, and braking distance boards.
  const designs = [['#0d1b3a', '#ffffff', 'ARDENNES'], ['#b3121c', '#ffffff', 'KINETIC'], ['#e2b10f', '#141414', 'VIRAGE'],
                   ['#e9ecef', '#b3121c', 'HYDRO'], ['#101214', '#e2b10f', 'PADDOCK'], ['#0c6e73', '#ffffff', 'CIRCUIT']];
  const boardMats = designs.map(([bg, fg, text]) => {
    const map = canvasTexture(512, 96, (c, w, h) => {
      c.fillStyle = bg; c.fillRect(0, 0, w, h); c.fillStyle = fg;
      c.font = '900 62px "Helvetica Neue", Arial, sans-serif'; c.textAlign = 'center'; c.textBaseline = 'middle';
      c.fillText(text, w / 2, h / 2 + 3);
      c.fillRect(14, 8, w - 28, 4); c.fillRect(14, h - 12, w - 28, 4);
    });
    const face = new T.MeshStandardMaterial({ map, roughness: .45, metalness: .05 });
    const edge = new T.MeshStandardMaterial({ color: 0x1b1e21, roughness: .6 });
    return [edge, edge, edge, edge, face, face];
  });
  const boardGeo = new T.BoxGeometry(6, 1, .06);
  let bi = 0;
  for (let s = 112; s < 404; s += 8) {
    for (const side of [1, -1]) {
      const m = new T.Mesh(boardGeo, boardMats[Math.floor(bi++ / 8) % boardMats.length]);
      placeOnTrack(cl, m, s + (side > 0 ? 0 : 4), side * 10.95, 1.62, side > 0 ? 'right' : 'left'); group.add(m);
    }
  }
  const postMat = new T.MeshStandardMaterial({ color: 0x30353a, roughness: .7 });
  for (const [s, text] of [[280, '150'], [330, '100'], [380, '50']]) {
    const map = canvasTexture(256, 208, (c, w, h) => {
      c.fillStyle = '#e8eaec'; c.fillRect(0, 0, w, h); c.fillStyle = '#0c0d0e';
      c.font = '900 150px "Helvetica Neue", Arial, sans-serif'; c.textAlign = 'center'; c.textBaseline = 'middle';
      c.fillText(text, w / 2, h / 2 + 8);
    });
    const face = new T.MeshStandardMaterial({ map, roughness: .5 });
    const edge = new T.MeshStandardMaterial({ color: 0x9aa0a5, roughness: .6 });
    const b = new T.Mesh(new T.BoxGeometry(1.15, .92, .05), [edge, edge, edge, edge, face, edge]);
    placeOnTrack(cl, b, s, 8.7, 1.78, 'back'); group.add(b);
    for (const dx of [-.4, .4]) {
      const p = new T.Mesh(new T.BoxGeometry(.07, 1.35, .07), postMat);
      placeOnTrack(cl, p, s, 8.7 + dx, .67, 'back'); group.add(p);
    }
  }

  // Footbridge with a place-name banner; the cars pass under it as the film opens.
  const bridge = new T.Group(); placeOnTrack(cl, bridge, 5, 0, 0, 'fwd'); group.add(bridge);
  const concrete = new T.MeshStandardMaterial({ color: 0x4d5357, roughness: .82 });
  const banner = canvasTexture(2048, 160, (c, w, h) => {
    c.fillStyle = '#7d0f16'; c.fillRect(0, 0, w, h); c.fillStyle = '#f2f2f0';
    c.font = '900 112px "Helvetica Neue", Arial, sans-serif'; c.textAlign = 'center'; c.textBaseline = 'middle';
    c.fillText('SPA-FRANCORCHAMPS', w / 2, h / 2 + 6);
    c.fillRect(40, 10, w - 80, 5); c.fillRect(40, h - 15, w - 80, 5);
  });
  const part = (geo, mat, x, y, z) => { const m = new T.Mesh(geo, mat); m.position.set(x, y, z); bridge.add(m); return m; };
  for (const x of [-12.6, 12.6]) part(new T.BoxGeometry(1.3, 7.4, 2.2), concrete, x, 3.7, 0);
  part(new T.BoxGeometry(26.6, .9, 2.8), concrete, 0, 6.05, 0);
  for (const z of [-1.36, 1.36]) part(new T.BoxGeometry(26.6, 1.15, .08), concrete, 0, 7.05, z);
  part(new T.PlaneGeometry(25, 1.9), new T.MeshStandardMaterial({ map: banner, roughness: .55 }), 0, 6.05, 1.45);

  // Grandstand on the outside of the first corner.
  const stand = new T.Group(); group.add(stand);
  cl.frameAt(446, 19.5, 0, P, F, L); const A = P.clone();
  cl.frameAt(505, 19.5, 0, P, F, L); const B = P.clone();
  const X = B.clone().sub(A), len = X.length(); X.normalize();
  const Z = new V().crossVectors(X, cl.N);
  stand.quaternion.setFromRotationMatrix(new T.Matrix4().makeBasis(X, cl.N, Z));
  stand.position.copy(A).add(B).multiplyScalar(.5);
  const crowd = canvasTexture(512, 256, (c, w, h) => {
    c.fillStyle = '#161b21'; c.fillRect(0, 0, w, h);
    const cols = ['#c9ced3', '#8f2a2a', '#274a7a', '#d2a52a', '#2f6b4a', '#3a3f46', '#b8bcc2', '#6d1f24', '#1d2b45'];
    for (let row = 0; row < 9; row++) for (let x = -8; x < w; x += 21) {
      if (random() < .1) continue;
      const px = x + (row % 2) * 10 + random() * 4, py = row * 28 + random() * 5;
      c.fillStyle = cols[Math.floor(random() * cols.length)];
      c.fillRect(px, py + 9, 15, 19); c.fillRect(px + 3, py, 9, 9);
    }
    c.fillStyle = 'rgba(38,44,52,.5)'; c.fillRect(0, 0, w, h);      // wet, overcast crowd
  }, true);
  crowd.repeat.set(len / 13, 1);
  const dy = 5.4, dz = 9.4, sl = Math.hypot(dy, dz);
  const seats = new T.Mesh(new T.PlaneGeometry(len, sl), new T.MeshLambertMaterial({ map: crowd }));
  seats.position.set(0, 1.4 + dy / 2, -.6 - dz / 2); seats.rotation.x = -Math.atan2(dz, dy); stand.add(seats);
  const dark = new T.MeshStandardMaterial({ color: 0x23282d, roughness: .7 });
  const sp = (geo, mat, x, y, z) => { const m = new T.Mesh(geo, mat); m.position.set(x, y, z); stand.add(m); return m; };
  sp(new T.BoxGeometry(len + 2, .3, 12), dark, 0, 10.4, -5.6).rotation.x = .05;
  sp(new T.BoxGeometry(len, 9.4, .35), dark, 0, 4.7, -10.6);
  sp(new T.BoxGeometry(len, 1.4, .3), dark, 0, .7, -.3);
  for (let i = 0; i <= 8; i++) sp(new T.BoxGeometry(.35, 9.7, .35), dark, -len / 2 + i * len / 8, 4.85, -.3);

  const fascia = canvasTexture(1536, 88, (c,w,h) => {
    c.fillStyle='#15222b'; c.fillRect(0,0,w,h);
    for(let x=70;x<w;x+=512) {
      ['#080a0a','#ecbc26','#ac191f'].forEach((color,i) => {
        c.fillStyle=color; c.fillRect(x+i*23,19,23,50);
      });
      c.fillStyle='#dce1de'; c.font='bold 44px Arial'; c.fillText('LES COMBES', x+96,60);
    }
  });
  sp(new T.PlaneGeometry(len,1.9), new T.MeshLambertMaterial({map:fascia}),0,8.9,.2);

  // Rolling forest floor, kept below the road plane near the circuit.
  const c1 = cl.frameAt(479, -72, 0, new V(), F, L).clone(), c2 = cl.frameAt(621, 95, 0, new V(), F, L).clone();
  const distInfo = (x, z) => {
    const q = cl.nearest(x, z);
    cl.frameAt(q.s, 0, 0, P, F, L);
    const side = (x - P.x) * L.x + (z - P.z) * L.z;
    return { dist: q.dist, s: q.s, side };
  };
  const ground = (x, z) => {
    const d = distInfo(x, z).dist;
    return planeY(x, z) - .35 + sstep(17, 75, d) * (5 + 20 * fbm(x * .012, z * .012)) + sstep(70, 220, d) * 9;
  };
  const x0 = -260, x1 = 900, z0 = -230, z1 = 360, cell = 5;
  const nx = Math.round((x1 - x0) / cell), nz = Math.round((z1 - z0) / cell);
  const tp = [], tc = [], ti = [];
  for (let j = 0; j <= nz; j++) for (let i = 0; i <= nx; i++) {
    const x = x0 + i * cell, z = z0 + j * cell, y = ground(x, z), n = fbm(x * .05, z * .05);
    tp.push(x, y, z); tc.push(.055 + .05 * n, .095 + .07 * n, .05 + .03 * n);
  }
  for (let j = 0; j < nz; j++) for (let i = 0; i < nx; i++) {
    const a = j * (nx + 1) + i, b = a + 1, c = a + nx + 1, d = c + 1;
    ti.push(a, c, b, b, c, d);
  }
  const tg = new T.BufferGeometry();
  tg.setAttribute('position', new T.Float32BufferAttribute(tp, 3));
  tg.setAttribute('color', new T.Float32BufferAttribute(tc, 3));
  tg.setIndex(ti); tg.computeVertexNormals();
  group.add(new T.Mesh(tg, new T.MeshLambertMaterial({ vertexColors: true })));

  // Crossed, alpha-tested pine crowns. The same branch atlas is reused by all
  // instances; the stems lean differently and the tree line breaks into clumps.
  const needles = canvasTexture(384, 768, (ctx,w,h) => {
    ctx.lineCap='round';
    const stem = y => .5*w + 7*Math.sin(y*.007);
    ctx.strokeStyle='#24251e'; ctx.lineWidth=9; ctx.beginPath();
    for (let y=12;y<=h;y+=8) ctx.lineTo(stem(y),y);
    ctx.stroke();
    for(let i=0;i<580;i++) {
      const q=1-i/580, y=12+q*650, x=stem(y);
      const extent=(i%2 ? 1 : -1)*(6+156*Math.pow(q,.76))*(.32+.68*random());
      const drop=(12+random()*33)*q-6;
      const hue=135+random()*25, lum=7+random()*13+(1-q)*6;
      ctx.strokeStyle='hsl('+hue+', 23%, '+lum+'%)'; ctx.lineWidth=3.5;
      ctx.beginPath(); ctx.moveTo(x,y); ctx.quadraticCurveTo(x+extent*.43,y+drop+8,x+extent,y+drop); ctx.stroke();
      ctx.beginPath(); ctx.lineWidth=2.6;
      for (let j=0;j<50;j++) {
        const u=random(), px=x+u*extent, py=y+u*drop+Math.sin(u*Math.PI)*8;
        ctx.moveTo(px,py); ctx.lineTo(px+extent*.09,py+(random()-.35)*(1-u*.6)*33);
      }
      ctx.stroke();
    }
  });
  const treeGeo = mergeGeometries([0,Math.PI/2].map(a => new T.PlaneGeometry(6.6,15).translate(0,7.5,0).rotateY(a)));
  const trees = new T.InstancedMesh(treeGeo, new T.MeshLambertMaterial({
    map: needles, alphaTest:.41, side:T.DoubleSide,
  }), 3900);
  const col = new T.Color();
  let treeCount = 0;
  for (let tries=0; treeCount < trees.instanceMatrix.count && tries < 45000; tries++) {
    const x = x0 + random() * (x1 - x0), z = z0 + random() * (z1 - z0), q = distInfo(x, z);
    if (q.dist < 17.5 || q.dist > 125) continue;
    if (q.dist > 55 && random() > .4) continue;
    if (Math.hypot(x - c1.x, z - c1.z) < 64 || Math.hypot(x - c2.x, z - c2.z) < 78) continue;
    if (q.side > 0 && q.s > 428 && q.s < 532 && q.dist < 34) continue;
    const sy = .57 + random()*.67 + vnoise(x*.06,z*.06)*.44, sx = sy * (.78 + random() * .64);
    dummy.position.set(x, ground(x, z) - .4, z); dummy.rotation.set(0, random() * 6.283, .07*(random()-.5)); dummy.scale.set(sx, sy, sx);
    dummy.updateMatrix(); trees.setMatrixAt(treeCount, dummy.matrix);
    const v = .65 + random() * .83; col.setRGB(v*(.78+random()*.66), v, v*(.58+random()*.52)); trees.setColorAt(treeCount++, col);
  }
  trees.count = treeCount; group.add(trees);

  // Overcast sky dome that follows the camera.
  const sky = new T.Mesh(new T.SphereGeometry(1500, 40, 20), new T.ShaderMaterial({
    side: T.BackSide, depthWrite: false, fog: false,
    uniforms: { uFog: { value: fog.color }, uTime: { value: 0 }, uSun: { value: new V(-.35, .55, -.45).normalize() } },
    vertexShader: 'varying vec3 vD; void main(){ vD=position; gl_Position=projectionMatrix*modelViewMatrix*vec4(position,1.); }',
    fragmentShader: `
      uniform sampler2D tClouds; uniform vec3 uFog; uniform float uTime; uniform vec3 uSun; varying vec3 vD;
      float h21(vec2 p){ vec3 p3=fract(vec3(p.xyx)*.1031); p3+=dot(p3,p3.yzx+33.33); return fract((p3.x+p3.y)*p3.z); }
      float vn(vec2 p){ vec2 i=floor(p), f=fract(p); f=f*f*(3.-2.*f);
        return mix(mix(h21(i),h21(i+vec2(1,0)),f.x), mix(h21(i+vec2(0,1)),h21(i+vec2(1,1)),f.x), f.y); }
      float fbm(vec2 p){ float a=.5,s=0.; for(int i=0;i<5;i++){ s+=a*vn(p); p=p*2.02+vec2(9.1,4.3); a*=.5; } return s; }
      void main(){
        vec3 d=normalize(vD); float h=max(d.y,0.);
        vec2 q=d.xz/(h+.22)*1.1 + vec2(uTime*.015,0.);
        float n=fbm(q);
        vec3 col=mix(uFog*1.12, vec3(.21,.24,.28), pow(h,.55));
        vec2 uv = vec2(fract(.5+atan(d.z,d.x)/6.283185+.0006*uTime), .5+asin(h)/3.141593);
        vec3 clouds=texture2D(tClouds,uv).rgb;
        col=mix(col,clouds*vec3(.33,.32,.315),.65)*(.87+.30*n);
        col+=vec3(.34,.33,.31)*pow(max(dot(d,uSun),0.),5.)*(.4+.6*n);
        col=mix(col, uFog, smoothstep(.10,-.02,d.y));
        gl_FragColor=vec4(col,1.);
      }`,
  }));
  sky.frustumCulled = false; sky.renderOrder = -10; scene.add(sky);

  return { group, road, sky, bridge, barriers, ground, planeY };
}
