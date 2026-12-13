// Procedural single-seater: lofted fuselage, wings, halo, wheels, rain light, and for the
// hero car a cockpit with steering wheel, shift lights, live display and gloved hands.
import * as THREE from 'three';
import { RoundedBoxGeometry } from 'three/addons/geometries/RoundedBoxGeometry.js';
import { canvasTexture } from './track.js';

// sections: [z, halfWidth, yBottom, yTop, centreX = 0, superellipse exponent = 2.6]
function loft(sections, radial = 28) {
  const pos = [], idx = [], n = sections.length;
  for (const [z, w, y0, y1, cx = 0, e = 2.6] of sections) {
    const yc = (y0 + y1) / 2, h = (y1 - y0) / 2;
    for (let j = 0; j < radial; j++) {
      const a = j / radial * Math.PI * 2, c = Math.cos(a), s = Math.sin(a);
      pos.push(cx + w * Math.sign(c) * Math.pow(Math.abs(c), 2 / e), yc + h * Math.sign(s) * Math.pow(Math.abs(s), 2 / e), z);
    }
  }
  for (let i = 0; i < n - 1; i++) for (let j = 0; j < radial; j++) {
    const a = i * radial + j, b = i * radial + (j + 1) % radial, c = a + radial, d = b + radial;
    idx.push(a, b, c, b, d, c);
  }
  const first = sections[0], last = sections[n - 1], c0 = pos.length / 3;
  pos.push(first[4] ?? 0, (first[2] + first[3]) / 2, first[0]);
  const c1 = pos.length / 3;
  pos.push(last[4] ?? 0, (last[2] + last[3]) / 2, last[0]);
  for (let j = 0; j < radial; j++) { idx.push(c0, (j + 1) % radial, j); idx.push(c1, (n - 1) * radial + j, (n - 1) * radial + (j + 1) % radial); }
  const g = new THREE.BufferGeometry();
  g.setAttribute('position', new THREE.Float32BufferAttribute(pos, 3));
  g.setIndex(idx); g.computeVertexNormals();
  return g;
}

function strut(parent, a, b, t, mat) {
  const d = new THREE.Vector3().subVectors(b, a), len = d.length();
  const m = new THREE.Mesh(new THREE.BoxGeometry(t, len, t * 2.2), mat);
  m.position.copy(a).addScaledVector(d, .5);
  m.quaternion.setFromUnitVectors(new THREE.Vector3(0, 1, 0), d.normalize());
  parent.add(m); return m;
}

function wheelGeometry(width, sx) {
  const R = .36, h = width / 2;
  const pts = [[R - .115, -h], [R - .03,-h],[R-.01,-h+.012],[R,-h+.027]];
  for (let i = 0; i < 6; i++) {
    const u = (h-.045)*(2*i/5-1);
    pts.push([R,u-.006],[R-.011,u-.004],[R-.011,u+.004],[R,u+.006]);
  }
  pts.push([R,h-.027],[R-.01,h-.012],[R-.03,h],[R-.115,h]);
  const tire = new THREE.LatheGeometry(pts.map(p => new THREE.Vector2(...p)), 80).rotateZ(Math.PI / 2);
  const rim = new THREE.CylinderGeometry(R - .105, R - .105, width - .03, 48).rotateZ(Math.PI / 2);
  const band = new THREE.RingGeometry(.247,.327,80).rotateY(Math.PI / 2);
  // The right wheel's parent group is mirrored. Undo that on the type only.
  const uv=band.attributes.uv;
  if(sx<0) for(let i=0;i<uv.count;i++) uv.setX(i,1-uv.getX(i));
  const cap = new THREE.CylinderGeometry(.07, .07, .03, 12).rotateZ(Math.PI / 2).translate(h + .008, 0, 0);
  return { tire, rim, band, cap };
}

// One annular print per side, including the inner face seen from the cockpit.
// The print turns with the axle and naturally blurs during exposure.
function tyreInk() {
  const map = canvasTexture(768,768,c=>{
    c.translate(384,384);
    c.fillStyle='#15161b'; c.fillRect(-384,-384,768,768);
    for(const [r,w,color] of [[300,4,'#8a96a5'],[321,9,'#2871cc'],[372,4,'#275c96']]){
      c.beginPath(); c.arc(0,0,r,0,2*Math.PI); c.strokeStyle=color; c.lineWidth=w; c.stroke();
    }
    c.fillStyle='#498dd4'; c.font='italic 900 38px Arial, sans-serif'; c.textAlign='center';
    for(let i=0;i<2;i++){
      c.rotate(Math.PI-.45);
      for(const glyph of 'FULL WET'){
        c.fillText(glyph,0,-333); c.rotate(.09);
      }
      c.rotate(-.27);
    }
  });
  return new THREE.MeshStandardMaterial({map, roughness:.48});
}

// Small, elongated beads disturb the clear coat, not the underlying paint.
// Store the field in body coordinates so highlights move with the viewing angle.
function beadedPaint(paint) {
  const wet = paint.clone(), size = 512, data = new Uint8Array(size*size*4);
  for(let i=0;i<data.length;i+=4) {
    data[i]=data[i+1]=128; data[i+2]=data[i+3]=255;
  }
  let seed = 839;
  const rand=()=> (seed=(Math.imul(seed,1664525)+1013904223)>>>0)/4294967296;
  for(let i=0;i<1250;i++){
    const cx=rand()*size, cy=rand()*size, r=1.4+4*rand()**3, length=r*(1+1.7*rand());
    for(let y=Math.floor(cy-length);y<=cy+length;y++) for(let x=Math.floor(cx-r);x<=cx+r;x++){
      const u=(x-cx)/r, v=(y-cy)/length, d=u*u+v*v;
      if(d>1) continue;
      const k=((y+size)%size*size+(x+size)%size)*4;
      data[k]=128+u*115; data[k+1]=128+v*115; data[k+2]=128+127*Math.sqrt(1-.816*d);
    }
  }
  const map=new THREE.DataTexture(data,size,size);
  map.wrapS=map.wrapT=THREE.RepeatWrapping;
  map.magFilter=THREE.LinearFilter; map.minFilter=THREE.LinearMipmapLinearFilter;
  map.generateMipmaps=true; map.anisotropy=4; map.needsUpdate=true;
  wet.clearcoat=1; wet.clearcoatRoughness=.075;
  wet.clearcoatNormalMap=map; wet.clearcoatNormalScale.set(.75,.75);
  return wet;
}

export function drawDisplay(c, w, h, s) {
  c.fillStyle = '#05070a'; c.fillRect(0, 0, w, h);
  const segs = 26, x0 = 22, x1 = w - 22, y0 = 16, y1 = 44, sw = (x1 - x0) / segs;
  const lit = Math.round(Math.max(0, Math.min(1, (s.rpm - 6000) / 6000)) * segs);
  for (let i = 0; i < segs; i++) {
    const r = 6000 + 6000 * (i + .5) / segs;
    c.fillStyle = i < lit ? (r < 9600 ? '#35e06a' : r < 10800 ? '#f2d21e' : r < 11500 ? '#ff3b24' : '#4aa8ff') : '#161b21';
    c.fillRect(x0 + i * sw + 1.5, y0, sw - 3, y1 - y0);
  }
  if (s.flash > 0) { c.fillStyle = '#f2d21e'; c.fillRect(52, 62, 196, 214); }
  c.fillStyle = s.flash > 0 ? '#05070a' : '#f4f6f8';
  c.font = '900 214px "Helvetica Neue", Arial, sans-serif'; c.textAlign = 'center'; c.textBaseline = 'middle';
  c.fillText(String(s.gear), 150, 178);
  c.fillStyle = '#f4f6f8'; c.font = '900 92px "Helvetica Neue", Arial, sans-serif';
  c.fillText(String(s.speed), 352, 142);
  c.fillStyle = '#8e99a6'; c.font = '700 26px "Helvetica Neue", Arial, sans-serif';
  c.fillText('KM/H', 352, 204);
  c.fillText((s.rpm / 1000).toFixed(1) + 'k', 150, 296);
  const bar = (x, v, col) => { c.fillStyle = '#161b21'; c.fillRect(x, 66, 16, 230); c.fillStyle = col; c.fillRect(x, 66 + 230 * (1 - v), 16, 230 * v); };
  bar(438, s.brk, '#ff3b24'); bar(462, s.thr, '#35e06a');
}

// Project the racing number directly onto the curved sidepod, avoiding a
// floating billboard in the side and rear shots. The two flanks read upright.
function sideNumber(number, accent, decal) {
  const canvas = document.createElement('canvas');
  canvas.width = 512; canvas.height = 192;
  const c = canvas.getContext('2d');
  c.fillStyle = '#' + accent.toString(16).padStart(6, '0');
  for (const [x, direction] of [[12, 1], [500, -1]]) {
    c.beginPath();
    c.moveTo(x,117); c.lineTo(x+direction*111,117);
    c.lineTo(x+direction*151,75); c.lineTo(x,75); c.fill();
    c.fillRect(x,130,direction*85,11);
  }
  c.font='italic 900 160px Arial, sans-serif';
  c.textAlign='center'; c.textBaseline='middle'; c.lineWidth=12;
  c.strokeStyle='#101722'; c.strokeText(number, 256, 112);
  c.fillStyle='#f3f6f9'; c.fillText(number, 256, 112);
  if (decal) {
    c.clearRect(0,0,512,192);
    // Preserve a transparent border: clamped UVs outside the panel stay clear.
    const scale = Math.min(504/decal.width,184/decal.height);
    const w=decal.width*scale, h=decal.height*scale;
    c.drawImage(decal,(512-w)/2,(192-h)/2,w,h);
  }
  const texture = new THREE.CanvasTexture(canvas);
  texture.colorSpace = THREE.SRGBColorSpace; texture.anisotropy = 4;
  return new THREE.MeshStandardMaterial({ map:texture, alphaTest:.4, polygonOffset:true,
    polygonOffsetFactor:-1, polygonOffsetUnits:-1, roughness:.27 });
}
function sideDecal(pod, sx) {
  const geo = pod.geometry.clone(), pos = geo.getAttribute('position');
  const uv = new Float32Array(pos.count * 2);
  for (let i=0;i<pos.count;i++) {
    uv[2*i] = .5 - sx * (pos.getZ(i) + .16) / .72;
    uv[2*i+1] = (pos.getY(i) - .355) / .27 + .5;
  }
  geo.setAttribute('uv', new THREE.BufferAttribute(uv,2));
  return geo;
}

// Drop the centre of a wing and sweep back the outer sections.
function wing(width, thickness, chord, rise, sweep) {
  const g = new THREE.BoxGeometry(width, thickness, chord, 24, 1, 3);
  const a = g.getAttribute('position');
  for (let i=0;i<a.count;i++) {
    const u = 2*a.getX(i)/width;
    a.setY(i, a.getY(i) + rise*u*u);
    a.setZ(i, a.getZ(i) - sweep*u*u);
  }
  g.computeVertexNormals();
  return g;
}

export function buildCar(T, { main, accent, hero = false, shadowMap, decal, number = hero ? '27' : '84', cinema, rain }) {
  const V = T.Vector3;
  const group = new T.Group(), body = new T.Group(); group.add(body);
  const paint = new T.MeshPhysicalMaterial({ color: main, metalness: .15, roughness: .36, clearcoat: .5, clearcoatRoughness: .12 });
  const paint2 = new T.MeshPhysicalMaterial({ color: accent, metalness: .1, roughness: .4, clearcoat: .6, clearcoatRoughness: .1 });
  const carbon = new T.MeshStandardMaterial({ color: 0x0b0c0e, metalness: .15, roughness: .5 });
  const rubber = new T.MeshStandardMaterial({ color: 0x161618, roughness: .55, metalness: 0 });
  const rimMat = new T.MeshStandardMaterial({ color: 0x565c63, metalness: .3, roughness: .5 });
  const wetBand = tyreInk();
  const railPaint = cinema && hero && rain ? beadedPaint(paint) : paint;
  const add = (geo, mat, x = 0, y = 0, z = 0, parent = body, tag = '') => { const m = new T.Mesh(geo, mat); m.position.set(x, y, z); m.name = tag; parent.add(m); return m; };

  // The cockpit is open all the way down to the seat. Separate the tub into
  // a low floor, two bolsters, the aft engine cover and a forward bulkhead.
  const cockpitShell = [];
  const numberPaint = sideNumber(number, accent, decal);
  const shell = (g, mat, tag, x=0, y=0, z=0) => {
    const m = add(g, mat, x, y, z, body, tag);
    cockpitShell.push(m);
    return m;
  };
  const bolsters = new T.MeshStandardMaterial({ color: 0x181e25, roughness: .91 });
  const bright = new T.MeshStandardMaterial({ color: 0xaeb6c0, roughness: .22, metalness: .76 });
  const graphite = new T.MeshStandardMaterial({ color: 0x252930, roughness: .28, metalness: .45 });
  const pipe = (points, radius, mat, tag) => {
    const curve = new T.CatmullRomCurve3(points.map(p => new V(...p)));
    return shell(new T.TubeGeometry(curve, points.length * 4, radius, 8), mat, tag);
  };
  shell(loft([
    [-2.25,.10,.23,.45],[-1.85,.22,.14,.51],[-1.30,.36,.10,.56],
    [-.70,.43,.09,.66],[-.24,.39,.08,.67],[-.15,.31,.09,.62],
  ]), paint, 'engine-cover');
  shell(loft([
    [-1.93,.075,.38,.48],[-1.5,.115,.41,.61],[-.95,.16,.42,.78],
    [-.61,.185,.46,.95],[-.43,.18,.46,.96],[-.27,.16,.52,.90],[-.185,.13,.56,.76],
  ]), paint, 'spine');
  shell(loft([[-.19,.345,.08,.30,0,5],[.83,.325,.07,.265,0,5]],20), carbon, 'seat');
  shell(loft([
    [.81,.315,.13,.59,0,4],[.96,.318,.12,.608,0,4],[1.35,.294,.105,.55,0,4],
    [1.78,.216,.14,.46,0,3.8],[2.45,.154,.15,.32,0,4],[2.88,.104,.155,.25,0,3.4],[2.98,.08,.17,.215],
  ]), paint, 'fuselage');
  shell(new RoundedBoxGeometry(.51,.29,.045,2,.018), carbon, 'dash',0,.427,.815);
  shell(new RoundedBoxGeometry(.48,.045,.075,2,.021), bolsters, 'dash-pad',0,.583,.843);
  shell(loft([[-2.02,.57,.035,.10,0,9],[-1.34,.83,.035,.083,0,9],[.8,.865,.035,.082,0,9],[1.26,.42,.046,.084,0,8]],24), carbon, 'floor');
  for (const sx of [1,-1]) {
    const rail = [[-.27,.108,.13,.68,.348],[-.07,.082,.11,.67,.318],[.48,.066,.10,.621,.304],[.78,.07,.11,.60,.296],[.96,.065,.11,.59,.27]];
    const railGeo=loft(rail.map(([z,w,b,t,x]) => [z,w,b,t,sx*x,5]),20);
    if(railPaint!==paint) {
      const pos=railGeo.attributes.position, uv=[];
      for(let i=0;i<pos.count;i++) uv.push((pos.getX(i)+sx*pos.getY(i))/.22,pos.getZ(i)/.22);
      railGeo.setAttribute('uv',new T.Float32BufferAttribute(uv,2));
    }
    shell(railGeo,railPaint,'tub-side');
    pipe(rail.map(([z,w,b,t,x]) => [sx*(x-.026),t-.017,z]),.024,bolsters,'cockpit-padding');
    pipe(rail.map(([z,w,b,t,x]) => [sx*(x+.03),t-.003,z]),.005,paint2,'cockpit-trim');
    // A deep undercut below the cooling inlet leaves the carbon floor exposed.
    const pod = shell(loft([
      [-1.55,.125,.115,.24,sx*.366],[-1.12,.235,.12,.35,sx*.486,4],[-.52,.296,.15,.53,sx*.542,4],
      [.14,.304,.194,.566,sx*.552,4],[.57,.266,.26,.548,sx*.536,4],[.69,.24,.28,.52,sx*.526,4],
    ],24),paint,'sidepod');
    add(sideDecal(pod, sx), numberPaint, 0, 0, 0, body, 'race-number');
    shell(new RoundedBoxGeometry(.418,.194,.024,3,.011),carbon,'intake',sx*.53,.40,.69);
    shell(new RoundedBoxGeometry(.448,.021,.096,2,.01),paint2,'intake-lip',sx*.543,.506,.684);
    pipe([[sx*.46,.235,-1.42],[sx*.66,.329,-1.09],[sx*.805,.495,-.55],[sx*.834,.526,.16],[sx*.779,.512,.63]],.012,paint2,'side-stripe');
    for(let i=0;i<7;i++) {
      const z=-.185-i*.095;
      const vent=add(new T.BoxGeometry(.255,.011,.042),carbon,sx*.571,.552-i*.017,z,body,'cooling-fin');
      vent.rotation.y=sx*.30; vent.rotation.x=-.19;
    }
    const stalk = new V(sx*.61,.686,.805);
    strut(body,new V(sx*.33,.54,.80),stalk,.013,carbon);
    shell(new RoundedBoxGeometry(.148,.073,.083,3,.024),paint,'mirror-case',stalk.x,stalk.y,stalk.z).rotation.y=-sx*.23;
    shell(new RoundedBoxGeometry(.131,.052,.012,2,.005),graphite,'mirror',stalk.x+sx*.01,stalk.y,stalk.z-.04).rotation.y=-sx*.23;
    pipe([[sx*.218,.592,1.00],[sx*.192,.539,1.365],[sx*.137,.458,1.775],[sx*.086,.317,2.45],[sx*.043,.24,2.89]],.009,paint2,'nose-pinstripe');
    pipe([[sx*.172,.893,-.48],[sx*.137,.817,-.82],[sx*.101,.664,-1.30],[sx*.063,.512,-1.80]],.013,paint2,'engine-livery');
  }
  add(loft([[-1.83,.008,.425,.76],[-1.23,.009,.5,.835],[-.73,.011,.60,.888]],12),paint,0,0,0,body,'fin');
  add(new RoundedBoxGeometry(.23,.046,.082,2,.015),hero?paint2:carbon,0,1.001,-.42,body,'camera-pod');
  add(new RoundedBoxGeometry(.195,.128,.104,3,.045),carbon,0,.869,-.25,body,'airbox');

  // Front wing: four elements rising to the rear, with endplates.
  [[2.93, .082, .10], [2.81, .109, .18], [2.70, .136, .26], [2.60, .164, .34]].forEach(([z, y, r], i) => {
    add(wing(1.9, .016, .13, .026+i*.019, .12), i===3 ? paint : carbon, 0, y, z, body, 'front-wing').rotation.x = r;
  });
  for (const sx of [1, -1]) {
    add(new RoundedBoxGeometry(.022, .215, .515,2,.01), paint, sx*.949,.19,2.59,body,'front-wing-endplate');
    add(new T.BoxGeometry(.025,.025,.51), paint2, sx*.949,.253,2.59,body,'endplate-trim');
    add(new T.BoxGeometry(.019,.07,.415), carbon, sx*.645,.131,2.697,body,'wing-fence');
  }

  // Rear wing, beam wing and the blinking rain light.
  add(wing(1.04,.035,.32,.063,.028), carbon, 0,.805,-2.32,body,'rear-wing').rotation.x = .22;
  add(wing(1.04,.026,.21,.054,.024), paint, 0,.91,-2.50,body,'rear-wing-flap').rotation.x = .52;
  add(wing(1.04,.014,.033,.05,.025),paint2,0,.959,-2.588,body,'rear-trim');
  for (const sx of [1,-1]) {
    add(new RoundedBoxGeometry(.025,.546,.566,2,.011),paint,sx*.52,.727,-2.375,body,'rear-wing-endplate');
    add(new T.BoxGeometry(.027,.094,.55),carbon,sx*.52,.50,-2.375,body,'rear-wing-base');
    for(let i=0;i<3;i++) add(new T.BoxGeometry(.029,.017,.215),paint2,sx*.52,.758+i*.055,-2.50+i*.023,body,'wing-stripe').rotation.x=.18;
  }
  // Rear diffuser vanes give the ground effect floor a distinct trailing edge.
  for (let i=-3;i<=3;i++) {
    add(new T.BoxGeometry(.016,.172,.45),graphite,i*.161,.145,-2.047,body,'diffuser').rotation.x=.17;
  }
  add(new T.CylinderGeometry(.074,.074,.306,24).rotateX(Math.PI/2),bright,0,.518,-2.227,body,'exhaust');
  add(new T.CylinderGeometry(.064,.064,.012,24).rotateX(Math.PI/2),carbon,0,.518,-2.376,body,'exhaust-bore');
  add(new T.BoxGeometry(.92, .02, .17), carbon, 0, .43, -2.3, body, 'beam-wing');
  add(new T.BoxGeometry(.05, .42, .09), carbon, 0, .67, -2.12, body, 'wing-mount');
  const rainMat = new T.MeshBasicMaterial({ color: new T.Color(8, .3, .2) });
  const rainLight = add(new T.BoxGeometry(.075, .10, .03), rainMat, 0, .30, -2.31, body, 'rain-light');

  // Halo: two side tubes meeting at the front, with the centre pillar.
  for (const sx of [1, -1]) {
    const curve = new T.CatmullRomCurve3([[0, .89, .92], [.12 * sx, .915, .78], [.24 * sx, .915, .50], [.28 * sx, .895, .15], [.27 * sx, .83, -.2]].map(p => new V(...p)));
    add(new T.TubeGeometry(curve, 36, .011, 8), carbon, 0, 0, 0, body, 'halo');
  }
  add(new T.SphereGeometry(.021, 10, 8), carbon, 0, .89, .92, body, 'halo-joint');
  strut(body, new V(0, .555, 1.0), new V(0, .89, .92), .013, carbon).name = 'halo-pillar';

  // Driver helmet (hidden when the camera sits in the cockpit).
  const helmet = new T.Group(); body.add(helmet);
  add(new T.TorusGeometry(.133,.009,5,32).rotateX(Math.PI/2),paint,0,.746,.10,helmet,'helmet-band').scale.z=1.12;
  const helmetShell = add(new T.SphereGeometry(.135, 22, 16), paint2, 0, .70, .10, helmet, 'helmet'); helmetShell.scale.set(1, 1, 1.12);
  add(new T.SphereGeometry(.139, 18, 6, Math.PI / 2 - .95, 1.9, 1.18, .46), new T.MeshStandardMaterial({ color: 0x050608, metalness: .7, roughness: .1 }), 0, .70, .10, helmet, 'visor').scale.set(1, 1, 1.12);

  // Wheels with steering pivots on the front axle.
  const wheels = [];
  for (const [sx, z, w] of [[1, 1.80, .305], [-1, 1.80, .305], [1, -1.80, .405], [-1, -1.80, .405]]) {
    const pivot = new T.Group(); pivot.position.set(sx * (z > 0 ? .80 : .76), .36, z); group.add(pivot);
    const side = new T.Group(); side.scale.x = sx; pivot.add(side);
    const spin = new T.Group(); side.add(spin);
    const g = wheelGeometry(w,sx);
    // Six circumferential channels on the wet tyres remain legible in motion.
    add(g.tire, rubber, 0, 0, 0, spin, 'tire');
    add(g.rim, graphite, 0, 0, 0, spin, 'rim');
    add(g.band, wetBand, w/2+.0005, 0, 0, spin, 'tyre-band');
    add(g.band, wetBand, -w/2-.0005, 0, 0, spin, 'tyre-band').rotation.y=Math.PI;
    add(g.cap, bright, 0, 0, 0, spin, 'hub');
    const edge = new T.TorusGeometry(.234,.007,6,42).rotateY(Math.PI/2);
    add(edge, rimMat,w/2-.009,0,0,spin,'rim-edge');
    add(new T.CylinderGeometry(.044,.044,.019,6).rotateZ(Math.PI/2),paint2,w/2+.032,0,0,spin,'nut');
    for (let i=0;i<9;i++) {
      const a=i*Math.PI*2/9;
      const spoke=new T.BoxGeometry(.011,.157,.015);
      add(spoke,rimMat,w/2-.01,Math.cos(a)*.15,Math.sin(a)*.15,spin,'spoke').rotation.x=a+.14;
    }
    const duct=new T.CylinderGeometry(.17,.17,.064,28).rotateZ(Math.PI/2);
    add(duct,carbon,-w/2,0,0,side,'brake-duct');
    add(edge,graphite,-w/2+.009,0,0,spin,'rim-edge');
    add(new T.CylinderGeometry(.074,.074,.026,8).rotateZ(Math.PI/2),rimMat,-w/2-.033,0,0,side,'upright');
    wheels.push({ pivot, spin, front: z > 0 });
    const hub = new V(sx * (z > 0 ? .668 : .59), .36, z);
    // A pair of wishbones and pushrod must reach the chassis on the inside.
    for(const [dy, mountY] of [[.062,.417],[-.105,.205]]) {
      for (const dz of [-.395,.275]) {
        strut(body,hub.clone().add(new V(0,dy,0)),new V(sx*.123,mountY,z+dz),.017,carbon).name='suspension';
      }
    }
    strut(body,hub.clone().add(new V(0,-.12,.02)),new V(sx*.129,.458,z-.41),.018,graphite).name='pushrod';
  }

  // Soft contact shadow on the wet road.
  const shadow = new T.Mesh(new T.PlaneGeometry(2.9, 6.6), new T.MeshBasicMaterial({ map: shadowMap, transparent: true, depthWrite: false, opacity: .85, color: 0x000000 }));
  shadow.name = 'contact-shadow'; shadow.rotation.x = -Math.PI / 2; shadow.position.y = .012; shadow.layers.set(1); shadow.renderOrder = 1; group.add(shadow);

  const car = { group, body, wheels, rainLight, rainMat, helmet, shadow, cockpitShell };
  if (hero) Object.assign(car, buildCockpit(T, body, paint2, carbon, cinema));
  return car;
}

// The switch legends share a single faceplate. The screen and rotary knobs
// remain separate geometry so the text never overlaps the changing gear.
function faceplate(buttons) {
  const map=canvasTexture(960,448,(c,w,h)=>{
    c.fillStyle='#101419'; c.fillRect(0,0,w,h);
    c.fillStyle='#23282d';
    for(let y=0;y<h;y+=5) for(let x=(y%20)/2;x<w;x+=10) c.fillRect(x,y,5,4);
    c.translate(w/2,h/2); c.scale(4,4);
    c.fillStyle='#020508'; c.fillRect(-63,-52,126,79);
    c.strokeStyle='#8a9ca7'; c.lineWidth=.55; c.strokeRect(-63,-52,126,79);
    c.fillStyle='#eff4f5'; c.textAlign='center';
    c.font='bold 6px Arial, sans-serif';
    for(const [x,y,label] of buttons) c.fillText(label,x*1000,-y*1000-11);
    for(const x of [-35,0,35]){
      c.save(); c.translate(x,42); c.rotate(-2.1);
      for(let i=0;i<=12;i++){
        c.fillRect(-.45,-15,.9,i%3?1.3:2.1);
        c.rotate(.35);
      }
      c.restore();
    }
  });
  return new THREE.MeshStandardMaterial({map,roughness:.47});
}

function raceSuit() {
  const map=canvasTexture(768,768,(c,w,h)=>{
    c.fillStyle='#1a2b44'; c.fillRect(0,0,w,h);
    c.fillStyle='#344666';
    for(let y=0;y<h;y+=4) for(let x=y%8;x<w;x+=8) c.fillRect(x,y,4,2);
    for(let x=16;x<w;x+=192){
      c.fillStyle='#111a2c'; c.fillRect(x-5,0,10,h);
      c.fillStyle='#8795ac';
      for(let y=0;y<h;y+=15) c.fillRect(x-1,y,2,8);
    }
    c.fillStyle='#536685';
    for(let x=52;x<w;x+=192) {
      c.beginPath(); c.moveTo(x,516); c.lineTo(x,112); c.lineTo(x+24,448); c.fill();
    }
  });
  return new THREE.MeshStandardMaterial({map,roughness:.85});
}

function buildCockpit(T, body, paint2, carbon, cinema) {
  const V = T.Vector3, tilt = 18 * Math.PI / 180, c = Math.cos(tilt), s = Math.sin(tilt);
  const column = new T.Group();
  column.position.set(0, .651, .69);
  column.quaternion.setFromRotationMatrix(new T.Matrix4().makeBasis(new V(-1, 0, 0), new V(0, c, s), new V(0, s, -c)));
  body.add(column);
  const wheel = new T.Group(); column.add(wheel);          // spins about the column (local Z)
  const add = (geo, mat, x, y, z, parent = wheel) => { const m = new T.Mesh(geo, mat); m.position.set(x, y, z); parent.add(m); return m; };
  const grip = new T.MeshStandardMaterial({ color: 0x101113, roughness: .8 });
  add(new RoundedBoxGeometry(.25, .12, .022, 3, .012), carbon, 0, 0, 0);
  for (const sx of [1, -1]) add(new RoundedBoxGeometry(.036, .135, .042, 3, .015), grip, sx * .135, -.005, .004);
  add(new T.BoxGeometry(.21, .02, .022), carbon, 0, .068, .004);
  const canvas = document.createElement('canvas'); canvas.width = 512; canvas.height = 320;
  const ctx = canvas.getContext('2d');
  const tex = new T.CanvasTexture(canvas); tex.colorSpace = T.SRGBColorSpace; tex.anisotropy = 8;
  const display = add(new T.PlaneGeometry(.122, .076), new T.MeshBasicMaterial({ map: tex, color: new T.Color(1.7, 1.7, 1.7) }), 0, .012, .0118);
  const leds = [];
  for (let i = 0; i < 15; i++) leds.push(add(new T.BoxGeometry(.0085, .007, .004), new T.MeshBasicMaterial({ color: 0x111417 }), -.084 + i * .012, .068, .016));
  // Raised bezels, marked rotary switches and a pair of shift paddles.
  const alloy = new T.MeshStandardMaterial({color:0x82949f, metalness:.64, roughness:.23});
  const btn = [0xd92b1e, 0x2fb65a, 0x2a6fe0, 0xe6c21a, 0xe8e8e8, 0xe07a1a];
  const buttons=[[-.085,.03,'PIT'],[.085,.03,'RAD'],[-.092,-.012,'BB−'],[.092,-.012,'BB+'],[-.07,-.04,'N'],[.07,-.04,'ACK']];
  add(new T.PlaneGeometry(.24,.112),faceplate(buttons),0,0,.0113);
  buttons.forEach(([x, y], i) => {
    add(new T.TorusGeometry(.0085,.00135,5,16),alloy,x,y,.016);
    add(new T.SphereGeometry(.0075,16,10), new T.MeshPhysicalMaterial({ color: btn[i], roughness: .36, clearcoat:.4 }), x, y, .016).scale.z=.6;
  });
  for (const x of [-.035, 0, .035]) {
    add(new T.TorusGeometry(.013,.0014,5,16),x===0?paint2:alloy,x,-.041,.014);
    add(new T.CylinderGeometry(.011, .011, .015, 14).rotateX(Math.PI / 2), grip, x, -.041, .017);
    add(new T.BoxGeometry(.002,.011,.002),alloy,x,-.037,.025).rotation.z=x*12;
  }

  const glove = new T.MeshStandardMaterial({ color: 0x283950, roughness: .77 });
  const fingerMat = new T.MeshStandardMaterial({ color: 0x0c121c, roughness: .9 });
  const sleeve = cinema ? raceSuit() : new T.MeshStandardMaterial({ color: 0x172438, roughness: .85 });
  const thread = new T.MeshStandardMaterial({ color: paint2.color, roughness: .82 });
  const piping = new T.MeshStandardMaterial({ color: 0x596880, roughness: .87 });
  const fingers = [], arms = [], palms = [];
  const pad = (size, r, mat, x, y, z, parent) => add(new RoundedBoxGeometry(...size,2,r),mat,x,y,z,parent);
  for (const sx of [1, -1]) {
    // The palm grips the outer edge. The thumb folds over the inboard side.
    const hand = pad([.057,.079,.044],.021,glove,sx*.151,-.004,.035);
    hand.name = sx < 0 ? 'hand-left' : 'hand-right';
    hand.rotation.z = sx*.14; palms.push(hand);
    const thumb = pad([.026,.052,.026],.012,glove,sx*.128,.018,.041);
    thumb.rotation.z = sx*.65;
    pad([.024,.026,.024],.011,piping,sx*.114,.033,.043).rotation.z=sx*.62;
    pad([.021,.005,.005],.002,thread,sx*.111,.035,.054).rotation.z=-sx*.67;
    pad([.003,.043,.0035],.0015,piping,sx*.129,.015,.054).rotation.z=sx*.62;
    // The finger tips travel with their paddle. The back of the hand and
    // the wrist stay on the grip, rather than sliding off on every shift.
    const f = new T.Group(); f.name = sx < 0 ? 'downshift' : 'upshift'; wheel.add(f); fingers.push(f);
    pad([.064,.104,.006],.003,carbon,sx*.11,.025,-.034,f);
    pad([.046,.017,.007],.003,thread,sx*.107,.079,-.033,f);
    pad([.015,.003,.002],.001,carbon,sx*.107,.079,-.0285,f);
    if (sx>0) pad([.003,.012,.002],.001,carbon,sx*.107,.079,-.0285,f);
    for (let i=0;i<4;i++) {
      const y = -.029+i*.019;
      pad([.058,.018,.026],.008,fingerMat,sx*.147,y,-.046,f);
      pad([.024,.018,.058],.009,glove,sx*(.171-.001*(i-1)**2),y,-.008,f);
      const knuckle = pad([.025,.017,.035],.008,fingerMat,sx*.169,y,.024);
      knuckle.rotation.y = sx*.29;
      pad([.023,.003,.009],.0015,piping,sx*.16,y,.055).rotation.z=-sx*.27;
    }
    for(const [y,mat] of [[-.018,thread],[-.027,piping]]) {
      pad([.038,.005,.005],.002,mat,sx*.148,y,.055).rotation.z=-sx*.34;
    }
    // The wrist is rigid in the grip's coordinates. Aim a fixed-length
    // forearm at the resting elbow so neither sleeve stretches in a turn.
    const arm = new T.Group(); arm.name = 'forearm'; column.add(arm);
    for (const [y,h,top,bottom,mat] of [
      [.161,.182,.045,.034,sleeve],[.031,.072,.036,.031,glove],
      [.058,.008,.038,.038,thread],[.071,.012,.037,.037,piping],
    ]) {
      const cloth=cinema && mat===sleeve;
      const shape=new T.CylinderGeometry(top,bottom,h,cloth?32:20,cloth?42:1);
      if(cloth) {
        const p=shape.attributes.position;
        for(let i=0;i<p.count;i++){
          const x=p.getX(i), z=p.getZ(i), t=p.getY(i);
          const fold=1+.032*Math.sin(184*t+72*x+40*z)+.017*Math.sin(321*t-98*z);
          p.setXYZ(i,x*fold,t,z*fold);
        }
        shape.computeVertexNormals();
      }
      add(shape,mat,0,y,0,arm);
    }
    // A rounded elbow and upper sleeve continue toward the driver's shoulder
    // even when the inside hand rises enough to bring the elbow into view.
    add(new T.SphereGeometry(.046,16,10),sleeve,0,.252,0,arm);
    const upper = add(new T.CylinderGeometry(.055,.045,1,16).translate(0,.5,0),sleeve,0,0,0,column);
    arms.push({ arm, upper, wrist: new V(sx*.149,-.026,.033),
      elbow: new V(sx*.178,-.248,.252), shoulder: new V(sx*.161,-.13,.475) });
  }
  const wristNow = new V(), dirNow = new V(), yAxis = new V(0, 1, 0);
  function poseArms(angle) {
    const c = Math.cos(angle), sn = Math.sin(angle);
    for (const a of arms) {
      wristNow.set(a.wrist.x*c - a.wrist.y*sn, a.wrist.x*sn + a.wrist.y*c, a.wrist.z);
      a.arm.position.copy(wristNow);
      a.arm.quaternion.setFromUnitVectors(yAxis, dirNow.subVectors(a.elbow,wristNow).normalize());
      a.upper.position.copy(wristNow).addScaledVector(dirNow,.252);
      dirNow.subVectors(a.shoulder,a.upper.position);
      a.upper.scale.y = dirNow.length();
      a.upper.quaternion.setFromUnitVectors(yAxis,dirNow.normalize());
    }
  }
  const rimBottom = new T.Object3D(); rimBottom.position.set(0,-.061,.013); wheel.add(rimBottom);
  poseArms(0);
  return { column, wheel, canvas, ctx, tex, leds, fingers, poseArms, display, rimBottom, handL:palms[1], handR:palms[0] };
}
