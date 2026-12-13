// Two single-seaters chasing through a rainy Ardennes forest section.
// Shots: 0 low leading tracking shot, 1 cockpit of the chasing car (downshifts), 2 long-lens
// pan at the first corner, 3 crane-up from behind as the chaser gets ahead.
import { HDRLoader } from 'three/addons/loaders/HDRLoader.js';
import { EffectComposer } from 'three/addons/postprocessing/EffectComposer.js';
import { RenderPass } from 'three/addons/postprocessing/RenderPass.js';
import { UnrealBloomPass } from 'three/addons/postprocessing/UnrealBloomPass.js';
import { OutputPass } from 'three/addons/postprocessing/OutputPass.js';
import { makeDrive, smooth, clamp01 } from './lib/timeline.js';
import { buildCenterline, canvasTexture } from './lib/track.js';
import { buildScenery } from './lib/scenery.js';
import { buildCar, drawDisplay } from './lib/car.js';
import { makeRoadMaterial, makeMirror, makeRain, makeSpray, makeLensPass } from './lib/weather.js';

export async function create({ THREE: T, scene, camera, renderer, width, height, film, watch, random }) {
  const V = T.Vector3;
  const drive = makeDrive(film), D = film.drive;
  const [cut1, cut2, cut3] = film.cuts, DUR = film.duration;
  const mist=film.weather.fog ?? 1;
  if(!Number.isFinite(mist) || mist<0) throw Error('weather.fog must be non-negative');
  const fogColor = new T.Color(.34, .39, .44);
  scene.fog = new T.FogExp2(fogColor, 0.0062*mist);
  scene.background = fogColor.clone();
  renderer.shadowMap.enabled = false;
  renderer.toneMappingExposure = 1.0;
  camera.near = 0.05; camera.far = 4000;
  camera.layers.enable(1);

  // ---- circuit, scenery, environment ----------------------------------------------------------------
  const cl = buildCenterline(), N = cl.N;
  const mirror = makeMirror(T, renderer, scene, N, new V(0, 0, 0), Math.round(width / 2), Math.round(height / 2));
  const loader = new T.TextureLoader(), hdr = new HDRLoader();
  const [asphalt, bump, clouds, forest] = await Promise.all([
    loader.loadAsync('./media/asphalt.jpg'), loader.loadAsync('./media/asphalt-normal.jpg'),
    hdr.loadAsync('./media/cloud.hdr'), hdr.loadAsync('./media/forest.hdr')
  ]);
  for(const map of [asphalt,bump]){
    map.wrapS=map.wrapT=T.RepeatWrapping;
    map.anisotropy=Math.min(8,renderer.capabilities.getMaxAnisotropy());
  }
  asphalt.colorSpace=T.SRGBColorSpace;
  const roadMat = makeRoadMaterial(T, mirror, N, scene.fog, asphalt, bump);
  const scenery = buildScenery(T, cl, scene, random, roadMat, scene.fog);
  scenery.sky.material.uniforms.tClouds={value:clouds};
  forest.mapping=T.EquirectangularReflectionMapping;
  scene.environment=forest;
  scene.environmentIntensity=.29;
  scene.add(new T.HemisphereLight(0xc8d2de, 0x1c201e, .55));
  const key = new T.DirectionalLight(0xeef2f6, 1.25); key.position.set(-40, 100, -30); scene.add(key);

  // ---- car kinematics tables --------------------------------------------------------------------------
  const T0 = -4, T1 = DUR + .6, DT = 1 / 240, NT = Math.round((T1 - T0) / DT) + 1;
  const P = new V(), F = new V(), L = new V();
  function buildState(lead) {
    const s = new Float64Array(NT), d = new Float64Array(NT), px = new Float64Array(NT), py = new Float64Array(NT), pz = new Float64Array(NT);
    const fx = new Float32Array(NT), fy = new Float32Array(NT), fz = new Float32Array(NT), lx = new Float32Array(NT), ly = new Float32Array(NT), lz = new Float32Array(NT);
    const v = new Float32Array(NT), yaw = new Float32Array(NT), acc = new Float32Array(NT), dist = new Float32Array(NT), steer = new Float32Array(NT);
    const gear = new Uint8Array(NT), rpm = new Float32Array(NT);
    for (let i = 0; i < NT; i++) {
      const t = T0 + i * DT;
      s[i] = lead ? drive.sLead(t) : drive.sChase(t); d[i] = (lead ? drive.lineA : drive.lineB)(s[i]);
      cl.frameAt(s[i], d[i], 0, P, F, L);
      px[i] = P.x; py[i] = P.y; pz[i] = P.z; fx[i] = F.x; fy[i] = F.y; fz[i] = F.z; lx[i] = L.x; ly[i] = L.y; lz[i] = L.z;
    }
    const cross = new V(), a = new V(), b = new V();
    const lane = lead ? drive.lineA : drive.lineB;
    const speed = lead ? drive.vLead : drive.vChase;
    const axle = (u, dest) => cl.frameAt(u, lane(u), 0, dest);
    for (let i = 0; i < NT; i++) {
      // Tangent over the wheelbase, not a derivative of a single polyline vertex.
      v[i]=speed(T0+i*DT);
      if(i) dist[i]=dist[i-1]+Math.hypot(px[i]-px[i-1],py[i]-py[i-1],pz[i]-pz[i-1]);
      axle(s[i]+1.8, a); axle(s[i]-1.8, b);
      a.sub(b).normalize(); b.crossVectors(N,a).normalize();
      fx[i]=a.x; fy[i]=a.y; fz[i]=a.z; lx[i]=b.x; ly[i]=b.y; lz[i]=b.z;
    }
    for (let i = 0; i < NT; i++) {
      const i0 = Math.max(0,i-10), i1 = Math.min(NT-1,i+10), span = (i1-i0)*DT;
      a.set(fx[i1],fy[i1],fz[i1]); b.set(fx[i0],fy[i0],fz[i0]);
      yaw[i] = cross.crossVectors(a,b).dot(N)/span;   // positive = driver's right
      acc[i] = (v[i1]-v[i0])/span;
      steer[i] = Math.max(-.45,Math.min(.45,Math.atan(3.6*yaw[i]/Math.max(v[i],5))));
      const t = T0 + i*DT;
      gear[i] = lead ? drive.gearLead(t) : drive.gearChase(t);
      rpm[i] = drive.rpmOf(lead ? drive.vLead(t) : drive.vChase(t),gear[i]);
    }
    return { s, d, px, py, pz, fx, fy, fz, lx, ly, lz, v, yaw, acc, dist, steer, gear, rpm };
  }
  const A = buildState(true), B = buildState(false);
  const blank = () => ({ px: 0, py: 0, pz: 0, fx: 0, fy: 0, fz: 1, lx: 1, ly: 0, lz: 0, v: 0, yaw: 0, acc: 0, dist: 0, steer: 0, gear: 7, rpm: 0 });
  function sample(st, t, o) {
    const f = Math.max(0, Math.min(NT - 1.001, (t - T0) / DT)), i = Math.floor(f), u = f - i;
    for (const k of ['s', 'd', 'px', 'py', 'pz', 'fx', 'fy', 'fz', 'lx', 'ly', 'lz', 'v', 'yaw', 'acc', 'dist', 'steer', 'rpm']) o[k] = st[k][i] + (st[k][i + 1] - st[k][i]) * u;
    o.gear = st.gear[i];
    return o;
  }
  const {shifts,shiftTimes} = drive;
  // Body attitude from the same tables the audio uses: nose dive under braking, roll in corners,
  // and a damped nod on every downshift.
  function attitude(st, o, t, lead) {
    let pitch = Math.max(-.02, Math.min(.022, -o.acc * .00042));
    if (!lead) for (const ts of shiftTimes) { const x = t - ts; if (x > 0 && x < 1) pitch += .0045 * Math.exp(-x * 9) * Math.sin(x * 38); }
    const roll = -Math.max(-.03, Math.min(.03, o.yaw * o.v * .0011));
    return [pitch, roll];
  }

  // ---- cars -----------------------------------------------------------------------------------------
  const shadowMap = canvasTexture(128, 256, (c, w, h) => {
    c.clearRect(0, 0, w, h); c.save(); c.translate(w / 2, h / 2); c.scale(1, h / w);
    const g = c.createRadialGradient(0, 0, 4, 0, 0, w / 2); g.addColorStop(0, 'rgba(0,0,0,.95)'); g.addColorStop(.55, 'rgba(0,0,0,.72)'); g.addColorStop(1, 'rgba(0,0,0,0)');
    c.fillStyle = g; c.fillRect(-w, -w, w * 2, w * 2); c.restore();
  });
  const decals = await Promise.all([0,1].map(async i=>{
    const file=film.decals?.[i];
    if(!file) return null;
    if(!/^[^/\\]+\.(png|webp|jpg|jpeg)$/i.test(file)) throw Error('Use a local decal filename in media/');
    return new T.ImageLoader().loadAsync('./media/'+encodeURIComponent(file));
  }));
  const lead = buildCar(T, { main: film.paint[0], number:film.numbers?.[0], decal:decals[0], accent: 0xeeeeea, shadowMap });
  const chaser = buildCar(T, { main: film.paint[1], number:film.numbers?.[1], decal:decals[1], accent: 0xf2c61e,
    hero: true, shadowMap, cinema:film.quality==='cinema', rain:film.weather.rain>0 && film.weather.type!=='snow' });
  scene.add(lead.group, chaser.group);
  const glowTex = canvasTexture(64, 64, (c, w, h) => {
    const g = c.createRadialGradient(w / 2, h / 2, 1, w / 2, h / 2, w / 2); g.addColorStop(0, 'rgba(255,255,255,1)'); g.addColorStop(1, 'rgba(255,255,255,0)');
    c.fillStyle = g; c.fillRect(0, 0, w, h);
  });
  const glows = [lead, chaser].map(car => {
    const m = new T.Mesh(new T.PlaneGeometry(.9, 1.6), new T.MeshBasicMaterial({ map: glowTex, color: new T.Color(.18, .009, .006), transparent: true, blending: T.AdditiveBlending, depthWrite: false }));
    m.rotation.x = -Math.PI / 2; m.position.set(0, .02, -3.7); m.layers.set(1); m.renderOrder = 2; car.group.add(m); return m;
  });

  const basis = new T.Matrix4(), q1 = new T.Quaternion(), q2 = new T.Quaternion(), eul = new T.Euler();
  function applyCar(car, st, o, t, isLead) {
    car.group.position.set(o.px, o.py, o.pz);
    basis.makeBasis(L.set(o.lx, o.ly, o.lz), N, F.set(o.fx, o.fy, o.fz));
    car.group.quaternion.setFromRotationMatrix(basis);
    const [pitch, roll] = attitude(st, o, t, isLead);
    car.body.rotation.set(pitch, 0, roll);
    for (const w of car.wheels) { w.spin.rotation.x = o.dist / .36; if (w.front) w.pivot.rotation.y = -o.steer; }
    const on = (t * 4) % 1 < .5;                                   // rain light, 4 Hz
    car.rainMat.color.setRGB(on ? 3.2 : .1, on ? .1 : .008, on ? .07 : .008);
    return on;
  }

  // ---- cockpit display, shift lights and fingers (locked to the main frame time) ---------------------
  let lastKey = '';
  function updateCockpit(ft) {
    const g = drive.gearChase(ft), v = drive.vChase(ft), rpm = drive.rpmOf(v, g);
    const [thr, brk] = drive.pedals(ft, D.chase.brakeStart, shifts);
    let since = 9, down = false;
    for (const [ts,dir] of shifts) {
      const x=ft-ts;
      if (x>=0 && x<since) { since=x; down=dir<0; }
    }
    const flash = since < .1 ? 1 : 0, speed = Math.round(v * 3.6);
    const k = [g, speed, Math.round(rpm / 40), Math.round(thr * 24), Math.round(brk * 24), flash].join('|');
    if (k !== lastKey) {
      drawDisplay(chaser.ctx, 512, 320, { gear: g, speed, rpm, thr, brk, flash });
      chaser.tex.needsUpdate = true; lastKey = k;
    }
    const lit = Math.round(clamp01((rpm - 8500) / 3300) * 15);
    chaser.leds.forEach((m, i) => {
      const c = i < 5 ? [.2, 2.8, .55] : i < 10 ? [3.2, .26, .15] : [.35, 1.3, 3.4];
      m.material.color.setRGB(i < lit ? c[0] : .02, i < lit ? c[1] : .02, i < lit ? c[2] : .025);
    });
    const pull=since < .12 ? .012*Math.sin(Math.PI*since/.12) : 0;
    chaser.fingers[1].position.z = down ? pull : 0;
    chaser.fingers[0].position.z = down ? 0 : pull;
  }

  // ---- cameras ---------------------------------------------------------------------------------------
  const pa = blank(), pb = blank(), pos = new V(), tgt = new V(), mid = new V(), fwd = new V(), up = new V(0, 1, 0);
  const look = new T.Matrix4(), qBody = new T.Quaternion(), qCam = new T.Quaternion();
  const COCKPIT = { x: .035, y: .82, z: .22, pitch: -14 * Math.PI / 180 };      // helmet camera
  function cameraPose(time, o) {           // pure function of time; o.pos / o.tgt / o.fov / o.shot
    const shot = time < cut1 ? 0 : time < cut2 ? 1 : time < cut3 ? 2 : 3;
    sample(A, time, pa); sample(B, time, pb);
    o.shot = shot; o.roll = 0; o.body = shot === 1;
    mid.set((pa.px + pb.px) / 2, (pa.py + pb.py) / 2, (pa.pz + pb.pz) / 2);
    fwd.set(pb.fx, pb.fy, pb.fz);
    if (shot === 0) {
      const u = time / cut1;
      cl.frameAt(pa.s + 20 - 10.5 * smooth(u), -3.4, .55, pos);
      tgt.set(pa.px, pa.py, pa.pz).lerp(new V(pb.px, pb.py, pb.pz), .45 - .32 * u).addScaledVector(N, .45);
      o.fov = 27 - 1.5 * u; o.roll = -.02; o.near = .3;
    } else if (shot === 1) {
      basis.makeBasis(L.set(pb.lx, pb.ly, pb.lz), N, F.set(pb.fx, pb.fy, pb.fz));
      qBody.setFromRotationMatrix(basis);
      const [pitch, roll] = attitude(B, pb, time, false);
      qBody.multiply(q1.setFromEuler(eul.set(pitch, 0, roll)));
      pos.set(COCKPIT.x, COCKPIT.y, COCKPIT.z).applyQuaternion(qBody).add(new V(pb.px, pb.py, pb.pz));
      const glance = 19 * Math.PI / 180 * smooth((time - 4.85) / 1.35);   // the driver looks left at the car alongside
      o.quat.copy(qBody).multiply(q1.setFromEuler(eul.set(COCKPIT.pitch, Math.PI, 0, 'YXZ'))).multiply(q2.setFromAxisAngle(up, glance));
      o.fov = 59; o.near = .05;
    } else if (shot === 2) {
      const u = (time - cut2) / (cut3 - cut2);
      cl.frameAt(pb.s + 15 - 3 * u, -8.6, .9 + .5 * u, pos);        // moving with the cars on the inside of the corner
      tgt.copy(mid).addScaledVector(N, .5);
      o.fov = 30 - 3 * u; o.roll = .03; o.near = .3;
    } else {
      const u = (time - cut3) / (DUR - cut3);
      cl.frameAt(pb.s - 9 - 5 * u, -7.0 - .8 * u, 2.0 + 2.8 * smooth(u), pos);
      tgt.copy(mid).addScaledVector(fwd, 1.5).addScaledVector(N, .5);
      o.fov = 34 - 3 * u; o.roll = .025 * u; o.near = .3;
    }
    o.pos.copy(pos);
    if (shot !== 1) o.tgt.copy(tgt);
    return o;
  }
  const pose = { pos: new V(), tgt: new V(), quat: new T.Quaternion(), fov: 30, roll: 0, near: .3, shot: 0, body: false };
  const prev = { pos: new V(), tgt: new V(), quat: new T.Quaternion(), fov: 30, roll: 0, near: .3, shot: 0, body: false };
  const camVel = new V(), viewDir = new V(), displayCenter = new V();
  const wob = (t, a) => a * (Math.sin(t * 47.0) + .6 * Math.sin(t * 71.3 + 1.7));
  const SHOT = [
    { box: [36, 16, 36], ahead: 12, rain: .30, lens: .75, flow: [0, .10], spray: 1.0, near: 2.5 },
    { box: [28, 12, 28], ahead: 10, rain: .36, lens: 1.0, flow: [.03, .22], spray: .85, near: 5 },
    { box: [36, 16, 36], ahead: 12, rain: .30, lens: .85, flow: [0, .08], spray: 1.0, near: 2.5 },
    { box: [36, 18, 36], ahead: 12, rain: .30, lens: .70, flow: [.02, .12], spray: .9, near: 2.5 },
  ];

  // ---- weather ---------------------------------------------------------------------------------------
  const rain = makeRain(T, 7000, random, film.weather.type==='snow'); scene.add(rain.mesh);
  const emitters = [];
  for (const car of [0, 1]) {
    emitters.push({ car, x: .76, y: .10, z: -2.05, count: 240, period: 1.5, s0: .35, s1: 3.2, alpha: .15, up: 2.4, spread: 2.2, drag: .22, tau: .5 });
    emitters.push({ car, x: -.76, y: .10, z: -2.05, count: 240, period: 1.5, s0: .35, s1: 3.2, alpha: .15, up: 2.4, spread: 2.2, drag: .22, tau: .5 });
    emitters.push({ car, x: .80, y: .08, z: 1.55, count: 110, period: 1.0, s0: .25, s1: 1.9, alpha: .10, up: 1.6, spread: 1.6, drag: .25, tau: .4 });
    emitters.push({ car, x: -.80, y: .08, z: 1.55, count: 110, period: 1.0, s0: .25, s1: 1.9, alpha: .10, up: 1.6, spread: 1.6, drag: .25, tau: .4 });
    emitters.push({ car, x: 0, y: .35, z: -2.6, count: 420, period: 2.4, s0: .8, s1: 5.2, alpha: .12, up: 2.0, spread: 2.6, drag: .30, tau: .7 });
  }
  const spray = makeSpray(T, emitters, random, scene.fog); scene.add(spray.mesh);
  const sprayState = { car: -1, o: blank() };
  const stateAt = (car, t, o) => { sample(car ? B : A, t, o); o.ux = N.x; o.uy = N.y; o.uz = N.z; return o; };

  // ---- post chain ------------------------------------------------------------------------------------
  const composer = new EffectComposer(renderer, new T.WebGLRenderTarget(width, height, { type: T.HalfFloatType, samples: 4 }));
  composer.addPass(new RenderPass(scene, camera));
  composer.addPass(new UnrealBloomPass(new T.Vector2(width, height), .32, .55, 1.05));
  const lens = makeLensPass(T, width, height); composer.addPass(lens);
  composer.addPass(new OutputPass());

  // ---- monitors --------------------------------------------------------------------------------------
  watch('lead car', lead.group, .02, t => t < cut1, [scenery.bridge]);
  const cockpit = t => t >= cut1 && t < cut2;
  // Rear wing, rain light, airbox, driver, sidepods, tyres and nose. Side views can lose the tail.
  const landmarks = [[0,.93,-.45],[0,.76,.10],[-.28,.68,-1.10],[-.55,.42,-.63],[-.8,.46,-1.8],[-.44,.91,-2.35],[.44,.91,-2.35],[0,.34,-2.32],[.79,.50,1.8],[-.79,.50,1.8],[-.59,.42,.27],[0,.32,2.38]].map(([x,y,z])=>{
    const point=new T.Object3D(); point.position.set(x,y,z); lead.body.add(point);
    return point;
  });
  watch('lead car from cockpit', landmarks, .008, cockpit, [chaser.group], 4);
  for (const part of ['handL','handR','display','rimBottom']) {
    watch(part,chaser[part],.018,cockpit,chaser.cockpitShell);
  }
  watch('lead car', lead.group, .02, t => t >= cut2, [scenery.barriers]);
  watch('chaser', chaser.group, .02, t => t < cut1 || t >= cut2, [scenery.bridge, scenery.barriers]);

  const a = blank(), b = blank();
  function seek(t, frameTime = t) {
    sample(A, t, a); sample(B, t, b);
    const onA = applyCar(lead, A, a, t, true), onB = applyCar(chaser, B, b, t, false);
    glows[0].visible = onA; glows[1].visible = onB;
    cameraPose(t, pose);
    const S = SHOT[pose.shot], start = [0, cut1, cut2, cut3][pose.shot];
    cameraPose(Math.max(t - 1 / 240, start), prev);
    camVel.subVectors(pose.pos, prev.pos).multiplyScalar(240);
    if (pose.shot === 1) camVel.set(b.fx, b.fy, b.fz).multiplyScalar(b.v);
    camera.position.copy(pose.pos);
    if (pose.body) camera.quaternion.copy(pose.quat);
    else {
      camera.up.copy(up);
      camera.lookAt(pose.tgt);
      camera.rotateZ(pose.roll + wob(t, .0011));
    }
    const amp = pose.shot === 1 ? .0022 : pose.shot === 2 ? .0004 : .0016;
    camera.rotateX(wob(t, amp)); camera.rotateY(wob(t + 3.1, amp));
    camera.fov = pose.fov; camera.near = pose.near;
    camera.updateMatrixWorld(true);
    viewDir.set(0, 0, -1).transformDirection(camera.matrixWorld);
    chaser.helmet.visible = pose.shot !== 1;
    const wheelAngle = Math.max(-1.7, Math.min(1.7, -b.steer * 11.5));
    chaser.wheel.rotation.z = wheelAngle; chaser.poseArms(wheelAngle);
    updateCockpit(frameTime);

    // weather and lens follow the active shot
    const ru = rain.u;
    ru.uCam.value.copy(camera.position);
    ru.uCenter.value.copy(camera.position).addScaledVector(viewDir, S.ahead);
    ru.uBox.value.fromArray(S.box);
    ru.uRel.value.copy(ru.uFall.value).sub(camVel);
    ru.uTime.value = t; ru.uOpacity.value = S.rain * film.weather.rain;
    ru.uPixel.value = 2 * Math.tan(pose.fov * Math.PI / 360) / height;
    spray.u.uRight.value.setFromMatrixColumn(camera.matrixWorld, 0);
    spray.u.uUp.value.setFromMatrixColumn(camera.matrixWorld, 1);
    spray.u.uNear.value = S.near;
    spray.update(t, stateAt, S.spray * film.weather.spray);
    roadMat.uniforms.uCam.value.copy(camera.position);
    roadMat.uniforms.uTime.value = t;
    scenery.sky.position.copy(camera.position);
    scenery.sky.material.uniforms.uTime.value = t;
    const lu = lens.uniforms;
    if (pose.shot===1) {
      camera.updateProjectionMatrix();
      chaser.display.getWorldPosition(displayCenter).project(camera);
      lu.uPanel.value.set(.5+.5*displayCenter.x,.5+.5*displayCenter.y);
    }
    lu.uTime.value = t; lu.uFrame.value = Math.round(frameTime * film.fps);
    lu.uAmount.value = S.lens * film.weather.drops; lu.uFlow.value.fromArray(S.flow); lu.uDry.value = pose.shot === 1 ? 1 : 0;
  }

  const local = new V();
  function check(t) {
    const e = [];
    sample(A, t, a); sample(B, t, b);
    for (const [p, q] of [[a, b], [b, a]]) {                      // separation in each car's own frame
      const dx = q.px - p.px, dy = q.py - p.py, dz = q.pz - p.pz;
      const lat = dx * p.lx + dy * p.ly + dz * p.lz, lon = dx * p.fx + dy * p.fy + dz * p.fz;
      if (Math.abs(lat) < 2.08 && Math.abs(lon) < 5.45) e.push('cars overlap');
    }
    if (Math.abs(a.d) > 6.2 || Math.abs(b.d) > 6.2) e.push('car beyond the white line');
    const rpm = drive.rpmOf(drive.vChase(t), drive.gearChase(t));
    if (rpm < 3500 || rpm > 12300) e.push('chaser rpm out of range: ' + Math.round(rpm));
    if (t < D.chase.brakeStart + .3 && drive.gap(t) < 12) e.push('chaser too close before the braking zone');
    if (a.rpm < 3500 || a.rpm > 12300) e.push('lead rpm out of range');
    // Test physical clearance against the open tub in addition to camera rays.
    for (const knot of [chaser.handL,chaser.handR,chaser.rimBottom]) {
      knot.getWorldPosition(local);
      chaser.body.worldToLocal(local);
      if (Math.abs(local.x)+.034>.226 || local.y-.04<.30 || local.z+.032>.792) {
        e.push('cockpit clearance: '+(knot.name||'wheel rim'));
      }
    }
    const h = camera.position.dot(N);
    if (h < .3) e.push('camera below the road');
    return e;
  }

  seek(0, 0);
  return { seek, check, render() { mirror.render(camera); composer.render(); } };
}
