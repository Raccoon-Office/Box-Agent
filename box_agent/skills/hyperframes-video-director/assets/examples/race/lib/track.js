// The plan follows published Spa coordinates. A single artistic grade keeps the
// asphalt and the reflective plane coincident. This is not surveyed elevation.
import * as THREE from 'three';
import { kemmel } from './kemmel.js';

export const TRACK = {
  gradeX: -.024, gradeZ: .008,
  halfWidth: 6, runoff: 7.5, barrier: 10.5,
  pre: 350, end: 955,
};

export function buildCenterline() {
  // Local east/north metres at Spa, rotated so the incoming straight runs along
  // the +X axis. The sixth segment ends at the start of Les Combes (s = 430 m).
  const entry = 6, anchor = 430, [lon, lat] = kemmel[entry];
  const points = kemmel.map(([a, b]) => new THREE.Vector2((a-lon)*71000, (b-lat)*111230));
  const dir = points[5].clone().sub(points[4]).normalize();
  const route = points.map(p => new THREE.Vector2(p.dot(dir), p.cross(dir)));
  const metres = [0];
  for (let i = 1; i < route.length; i++) metres.push(metres[i-1] + route[i].distanceTo(route[i-1]));

  // Smooth the sampled, piecewise-linear outline before computing arc length.
  // Three box filters give rounded transitions without spline overshoot on straights.
  const radius = 10;
  const smooth = data => {
    const w = radius, out = [];
    let sum = 0;
    for (let i = 0; i < data.length; i++) {
      sum += data[i];
      if (i > 2*w) sum -= data[i-2*w-1];
      if (i >= 2*w) out.push(sum/(2*w+1));
    }
    return out;
  };
  const path = [];
  for (let i = 0, j = 1; i < metres.at(-1); i++) {
    while (i > metres[j]) j++;
    const u = (i-metres[j-1])/(metres[j]-metres[j-1]);
    path.push(route[j-1].clone().lerp(route[j], u));
  }
  const filtered = key => smooth(smooth(smooth(path.map(p => p[key]))));
  const xs = filtered('x'), zs = filtered('y'), arc = [0];
  for (let i = 1; i < xs.length; i++) arc.push(arc[i-1] + Math.hypot(xs[i]-xs[i-1], zs[i]-zs[i-1]));
  const pre = TRACK.pre, n = pre + TRACK.end;
  const start = arc[Math.round(metres[entry])-3*radius] - pre - anchor;
  if (start < 0 || start + n > arc.at(-1)) throw Error("Kemmel segment exceeds available coordinates");
  const x = [], z = [], th = [], k = [];
  // Keep the entry at x=580 m to align the surrounding terrain.
  for (let i = 0, j = 1; i <= n; i++) {
    const target = start + i;
    while (target > arc[j]) j++;
    const u = (target - arc[j-1]) / (arc[j]-arc[j-1]);
    x.push(580 + xs[j-1] + u*(xs[j]-xs[j-1]));
    z.push(zs[j-1] + u*(zs[j]-zs[j-1]));
  }
  function derivative(data, i) {
    const a = Math.max(i-1, 0), b = Math.min(i+1, n);
    return (data[b]-data[a])/(b-a);
  }
  for (let i = 0; i <= n; i++) th.push(Math.atan2(derivative(z,i), derivative(x,i)));
  for (let i = 0; i <= n; i++) k.push(derivative(th,i));
  const gx = TRACK.gradeX, gz = TRACK.gradeZ;
  const N = new THREE.Vector3(gx, 1, gz).normalize();
  const s0 = -pre, length = n;
  const c = { x: 0, z: 0, th: 0, k: 0 };
  const center = s => {
    const f = Math.max(0, Math.min(n - 1e-6, s - s0)), i = Math.floor(f), u = f - i;
    c.x = x[i] + (x[i + 1] - x[i]) * u; c.z = z[i] + (z[i + 1] - z[i]) * u;
    c.th = th[i] + (th[i + 1] - th[i]) * u; c.k = k[i] + (k[Math.min(n - 1, i + 1)] - k[i]) * u;
    return c;
  };
  const P = new THREE.Vector3(), F = new THREE.Vector3(), L = new THREE.Vector3();
  // Position at arc length s, lateral offset d (positive = driver's left) and height above the road.
  const frameAt = (s, d, lift, outP, outF, outL) => {
    const q = center(s), cx = Math.cos(q.th), sz = Math.sin(q.th);
    F.set(cx, -gx * cx - gz * sz, sz).normalize();
    L.crossVectors(N, F);
    outP.set(q.x, -gx * q.x - gz * q.z, q.z).addScaledVector(L, d).addScaledVector(N, lift);
    if (outF) outF.copy(F);
    if (outL) outL.copy(L);
    return outP;
  };
  // Distance from a world point to the centreline (2D), with the nearest arc length.
  const nearest = (px, pz) => {
    let best = 1e18, bs = 0;
    for (let i = 0; i <= n; i += 3) {
      const dx = px - x[i], dz = pz - z[i], q = dx * dx + dz * dz;
      if (q < best) { best = q; bs = s0 + i; }
    }
    return { dist: Math.sqrt(best), s: bs };
  };
  return { N, center, frameAt, nearest, s0, length, P, F, L };
}

// Strip of quads following the track. profile: [[d, lift], ...] ordered by increasing d.
export function ribbon(cl, s0, s1, step, d0, d1, lift = 0, lift1 = lift, profile = null) {
  const n = Math.max(1, Math.ceil((s1 - s0) / step));
  const prof = profile ?? [[d0, lift], [d1, lift1]], cols = prof.length;
  const pos = [], nor = [], ds = [], uv = [], idx = [];
  const P = new THREE.Vector3(), F = new THREE.Vector3(), L = new THREE.Vector3(), N = cl.N;
  for (let i = 0; i <= n; i++) {
    const s = s0 + (s1 - s0) * i / n;
    for (let c = 0; c < cols; c++) {
      cl.frameAt(s, prof[c][0], prof[c][1], P, F, L);
      pos.push(P.x, P.y, P.z); nor.push(N.x, N.y, N.z); ds.push(prof[c][0], s); uv.push(s, prof[c][1]);
    }
  }
  for (let i = 0; i < n; i++) for (let c = 0; c < cols - 1; c++) {
    const a = i * cols + c, b = a + 1, c2 = a + cols, d2 = c2 + 1;
    idx.push(a, c2, b, b, c2, d2);
  }
  const g = new THREE.BufferGeometry();
  g.setAttribute('position', new THREE.Float32BufferAttribute(pos, 3));
  g.setAttribute('normal', new THREE.Float32BufferAttribute(nor, 3));
  g.setAttribute('aDS', new THREE.Float32BufferAttribute(ds, 2));
  g.setAttribute('uv', new THREE.Float32BufferAttribute(uv, 2));
  g.setIndex(idx);
  return g;
}

// Red and yellow kerb, raised towards its outer edge.
export function kerbGeometry(cl, s0, s1, side) {
  const step = 0.75, pos = [], col = [], uv = [], idx = [];
  const red = new THREE.Color(0xa30f18), yel = new THREE.Color(0xd9a514);
  const P = new THREE.Vector3();
  const n = Math.round((s1 - s0) / step);
  for (let i = 0; i < n; i++) {
    const sa = s0 + i * step, c = (i >> 1) % 2 ? yel : red;
    // Sawtooth rise towards the outer edge; soften the end of each rib.
    for (const [offset, height] of [[0,.018], [.62,.065], [.75,.018]]) {
      const base = pos.length/3;
      for (const [d,lift] of [[5.92,.006],[7.30,height]]) {
        cl.frameAt(sa+offset, side*d, lift, P);
        pos.push(P.x,P.y,P.z);
        uv.push((d-5.92)/1.38,(sa+offset)/6);
        col.push(c.r,c.g,c.b);
      }
      if (!offset) continue;
      if (side > 0) idx.push(base-2,base,base-1,base-1,base,base+1);
      else idx.push(base-2,base-1,base,base-1,base+1,base);
    }
  }
  const g = new THREE.BufferGeometry();
  g.setAttribute('position', new THREE.Float32BufferAttribute(pos, 3));
  g.setAttribute('uv', new THREE.Float32BufferAttribute(uv, 2));
  g.setAttribute('color', new THREE.Float32BufferAttribute(col, 3));
  g.setIndex(idx); g.computeVertexNormals();
  return g;
}

// Put an object on the track: local +Z along `face`, local +Y = road normal.
// face: 'fwd', 'back', 'left' or 'right' (the direction local +Z points to).
export function placeOnTrack(cl, obj, s, d, lift, face) {
  const P = new THREE.Vector3(), F = new THREE.Vector3(), L = new THREE.Vector3();
  cl.frameAt(s, d, lift, P, F, L);
  const z = face === 'fwd' ? F : face === 'back' ? F.clone().negate() : face === 'left' ? L : L.clone().negate();
  const x = new THREE.Vector3().crossVectors(cl.N, z);
  obj.quaternion.setFromRotationMatrix(new THREE.Matrix4().makeBasis(x, cl.N, z));
  obj.position.copy(P);
  return obj;
}

export function canvasTexture(w, h, draw, repeat = false) {
  const c = document.createElement('canvas'); c.width = w; c.height = h;
  draw(c.getContext('2d'), w, h);
  const t = new THREE.CanvasTexture(c);
  t.colorSpace = THREE.SRGBColorSpace; t.anisotropy = 4;
  if (repeat) t.wrapS = t.wrapT = THREE.RepeatWrapping;
  return t;
}
