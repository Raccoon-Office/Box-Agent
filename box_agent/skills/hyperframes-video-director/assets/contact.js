// All points use the caller's current Canvas coordinates. Nothing depends on a previous frame.
export default function contact(c, review) {
  function isolated(draw) {
    c.save();
    try { draw(); } finally { c.restore(); }
  }

  // Cover the visible canvas even under camera translation, zoom or rotation.
  function bounds() {
    const inv = c.getTransform().inverse();
    const {width, height} = c.canvas;
    const corners = [[0,0], [width,0], [0,height], [width,height]]
      .map(([x,y]) => inv.transformPoint({x,y}));
    const xs = corners.map(p => p.x), ys = corners.map(p => p.y);
    return [Math.min(...xs)-1, Math.min(...ys)-1, Math.max(...xs)+1, Math.max(...ys)+1];
  }

  // Exclude the foreground silhouette from all related passes, including reflections.
  function behind(foreground, draw) {
    const [left,top,right,bottom] = bounds();
    isolated(() => {
      // Clip each silhouette separately so overlapping blockers stay opaque.
      for (const part of Array.isArray(foreground) ? foreground : [foreground]) {
        const mask = new Path2D(part);
        mask.rect(left, top, right-left, bottom-top);
        c.clip(mask, 'evenodd');
      }
      draw();
    });
  }

  // Distort a snapshot of the receiving surface, never the foreground object.
  // Work locally, including when the caller has moved or flipped the camera.
  let buffer;
  function disturb(line, {time, depth, strength=4}) {
    if (![time,depth,strength].every(Number.isFinite) || depth<=0 || strength<0)
      throw Error('waves 需要时间 time、正数 depth 和非负 strength');
    if (!strength) return;
    const [left,top,right,bottom] = bounds();
    const x = Math.floor(Math.max(left,line[0][0]));
    const y = Math.floor(Math.max(top,Math.min(...line.map(p => p[1]))));
    const w = Math.ceil(Math.min(right,line.at(-1)[0])-x);
    const h = Math.ceil(Math.min(bottom,y+depth)-y);
    if (w<=0 || h<=0) return;
    const sx = Math.min(1, c.canvas.width/w), sy = Math.min(1, c.canvas.height/h);
    const bw = Math.ceil(sx*w), bh = Math.ceil(sy*h);
    if (!buffer || buffer.width!==bw || buffer.height!==bh) buffer=new OffscreenCanvas(bw,bh);
    const copy = buffer.getContext('2d');
    const m = c.getTransform().inverse();
    copy.setTransform(m.a*sx,m.b*sy,m.c*sx,m.d*sy,(m.e-x)*sx,(m.f-y)*sy);
    copy.globalCompositeOperation='copy';
    copy.drawImage(c.canvas,0,0);
    const area = new Path2D();
    for (const [u,v] of line) area.lineTo(u,v);
    for (let i=line.length-1; i>=0; i--) area.lineTo(line[i][0],line[i][1]+depth);
    isolated(() => {
      c.clip(area);
      c.filter='none';
      for (let i=0; i<bh; i++) {
        const row = y+i/sy;
        const wave = Math.sin(.52*row-3*time)+.6*Math.sin(1.8*row+4*time);
        const dx = strength * wave * Math.sin(Math.PI*(i+.5)/bh);
        c.drawImage(buffer,0,i,bw,1,x+dx,row,bw/sx,1/sy);
      }
    });
  }

  function surface(edge, paint, {reflection=0, stretch=1, waves}={}) {
    const [left,top,right,bottom] = bounds();
    const line = Number.isFinite(edge) ? [[left,edge], [right,edge]] : edge;
    if (!Array.isArray(line) || line.length < 2 || line.some((p,i) =>
        !Array.isArray(p) || p.length !== 2 || !p.every(Number.isFinite) || (i && p[0] <= line[i-1][0])))
      throw Error('surface 需要高度 y 或按 x 递增的 [[x,y], ...] 接触线');
    if (!(Number.isFinite(reflection) && reflection >= 0 && reflection <= 1 &&
          Number.isFinite(stretch) && stretch > 0)) throw Error('reflection 应在 0 到 1 之间，stretch 应为正数');

    if (review) {
      const ys = line.map(p => p[1]);
      review(c, line[0][0], Math.min(...ys), line.at(-1)[0], Math.max(...ys));
    }
    // Projection along local y about each segment y = m*x+b. Clip the image to
    // the receiving side so it cannot cover the object or leak above the edge.
    if (reflection) for (let i=1; i<line.length; i++) {
      const [x0,y0] = line[i-1], [x1,y1] = line[i];
      const m = (y1-y0)/(x1-x0), b = y0-m*x0;
      const lower = new Path2D(), far = Math.max(bottom,y0,y1);
      lower.moveTo(x0,y0); lower.lineTo(x1,y1);
      lower.lineTo(x1,far); lower.lineTo(x0,far);
      isolated(() => {
        c.clip(lower);
        c.globalAlpha *= reflection;
        c.transform(1, (1+stretch)*m, 0, -stretch, 0, (1+stretch)*b);
        paint();
      });
    }
    if (waves) disturb(line, waves);
    const upper = new Path2D(), near = Math.min(top, ...line.map(p => p[1]));
    upper.moveTo(line[0][0], near);
    for (const [x,y] of line) upper.lineTo(x,y);
    upper.lineTo(line.at(-1)[0], near);
    isolated(() => { c.clip(upper); paint(); });
  }

  // Events are sampled on a fixed clock. Project old world positions with the
  // current camera, even when the requested preview frames arrive out of order.
  function trail(t, {start=0, end=Infinity, step, life, at}, stamp) {
    if (![t,start,step,life].every(Number.isFinite) || !(step>0 && life>0 && end>=start))
      throw Error('trail 需要有效时间范围、正数 step 和 life（秒）');
    // Count ticks in the half-open lifetime [birth, birth + life).
    const tick = seconds => Math.floor((seconds-start)/step+1e-9);
    const first = Math.max(0, tick(t-life)+1), last = tick(Math.min(t,end));
    if (!Number.isSafeInteger(last) || last-first >= 10000)
      throw Error('单帧轨迹采样过密，请增大 step 或缩短 life');
    let newest;
    for (let i=first; i<=last; i++) {
      const time = start+i*step, age = Math.max(0,t-time);
      const point = at(time);
      if (point == null) continue; // no contact during this phase
      if (!Array.isArray(point) || !Number.isFinite(point[0]) || !Number.isFinite(point[1]))
        throw Error('trail 的 at(s) 应返回 [x,y]，离开表面时返回 null');
      const [x,y] = point;
      newest = point;
      isolated(() => stamp(x, y, age, i));
    }
    if (review && newest) {
      const [x,y] = newest;
      review(c, x-1, y-1, x+1, y+1);
    }
  }

  function shadow(x,y,rx,ry,{color='#000',opacity=.4}={}) {
    review?.(c, x-rx, y-ry, x+rx, y+ry);
    isolated(() => {
      c.translate(x,y); c.scale(rx,ry);
      const g = c.createRadialGradient(0,0,0,0,0,1);
      g.addColorStop(0,color); g.addColorStop(1,'transparent');
      c.fillStyle=g; c.globalAlpha*=opacity;
      c.fillRect(-1,-1,2,2);
    });
  }

  function ripple(x,y,age,{life=1,radius=50,aspect=.3,color='#fff',width=2}={}) {
    if (age<0 || age>=life) return;
    const u=age/life, r=radius*u*(2-u);
    review?.(c, x-r, y-r*aspect, x+r, y+r*aspect);
    isolated(() => {
      c.strokeStyle=color; c.globalAlpha*=1-u; c.lineWidth=width;
      const ring=new Path2D();
      ring.ellipse(x,y,r,r*aspect,0,0,2*Math.PI);
      c.stroke(ring);
    });
  }

  return {behind, surface, trail, shadow, ripple};
}

// Observe this shot's main 2D canvas only. Keep drawing, transforms and WebGL untouched.
export function observe(canvas, images, cutouts) {
  const {width, height} = canvas;
  const candidates = new Map();
  function mark(c, x0, y0, x1, y1, image=null) {
    if (c.canvas !== canvas || !c.globalAlpha) return;
    const m = c.getTransform();
    const corners = [[x0,y0],[x1,y0],[x1,y1],[x0,y1]].map(([x,y])=>m.transformPoint({x,y}));
    const xs = corners.map(p=>p.x), ys = corners.map(p=>p.y);
    const left = Math.max(0, Math.min(...xs)), right = Math.min(width, Math.max(...xs));
    const top = Math.max(0, Math.min(...ys)), bottom = Math.min(height, Math.max(...ys));
    const w = right-left, h = bottom-top;
    if (!(w>=0 && h>=0 && w+h>0)) return;
    // A foreground image is a fallback, never a claim that its lower edge is grounded.
    if (image !== null && (w*h < width*height*.002 || w*h > width*height*.7)) return;
    // Prefer a local support point over a landscape-wide surface. Keep different
    // images separate until we can distinguish a moving subject from a static logo.
    const score = w >= width*.9 ? 0 : (w+h)*c.globalAlpha;
    const best = candidates.get(image);
    if (!best || score > best.score) candidates.set(image,{image, score, left, top, w, h});
  }

  // A hand-drawn cutout can bypass surface(). Record its visible bounds, not its transparent padding.
  const sources = new Map(Object.entries(cutouts).map(([name, box])=>[images[name], {name,box}]));
  if (sources.size) {
    const get = canvas.getContext;
    canvas.getContext = function(...args) {
      const c = get.apply(this, args);
      if (!c) return c;
      delete canvas.getContext;
      if (args[0] !== '2d') return c;
      const paint = c.drawImage;
      c.drawImage = function(im, ...a) {
        paint.call(this, im, ...a);
        const item = sources.get(im);
        if (!item) return;
        const [sx,sy,sw,sh] = a.length===8 ? a.splice(0,4) : [0,0,im.naturalWidth,im.naturalHeight];
        const [x,y,w=sw,h=sh] = a;
        const [l,t,r,b] = item.box;
        const u = px=>x+w*Math.max(0,Math.min(1,(px-sx)/sw));
        const v = py=>y+h*Math.max(0,Math.min(1,(py-sy)/sh));
        if (sw && sh) mark(this,u(l),v(t),u(r),v(b),item.name);
      };
      return c;
    };
  }
  return {mark, reset() { candidates.clear(); }, get regions() { return [...candidates.values()]; }};
}
