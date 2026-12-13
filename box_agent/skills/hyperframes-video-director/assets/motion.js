// Each frame is evaluated from its time. No wall clock or animation loop.
async ([scene, png]) => {
  const {width: W, height: H, duration, fps, frames} = scene;
  const canvas = document.querySelector('canvas');
  canvas.width = W; canvas.height = H;
  const g = canvas.getContext('2d', {alpha: png, willReadFrequently: true});
  g.imageSmoothingQuality = 'high';
  const background = scene.background ?? '#101820';
  const valid = (ok, message) => { if (!ok) throw Error(message); };
  const color = c => typeof c === 'string' && CSS.supports('color', c);
  valid(color(background), '请检查 background 颜色');
  valid(png || background !== 'transparent', '透明背景请导出 PNG');
  if (scene.fontFile) {
    const face = new FontFace('Project', 'url(/font)');
    document.fonts.add(await face.load());
  }
  const font = '"Project","PingFang SC","Microsoft YaHei","Noto Sans CJK SC",sans-serif';
  const clamp = t => Math.min(1, Math.max(0,t));
  const ease = t => t*t*(3-2*t);
  const at = (v,u) => Array.isArray(v) ? v[0]+(v[1]-v[0])*u : v;
  const num = Number.isFinite;
  const loaded = new Map();

  function prepare(l, index) {
    const {type, x=0, y=0, w=W, h=H, start=0, end=duration, fadeIn=0, fadeOut=0, reveal=0,
      rotation=0, opacity=1, scale=1, move=end-start, size=56, weight=600, align='left'} = l;
    const check = (ok, why) => valid(ok, 'layers['+index+'] '+why);
    check([w,h,size,weight,move].every(v=>num(v)&&v>0) && weight<=1000, '检查宽高、字号、字重和动作时长');
    check([start,end,fadeIn,fadeOut,reveal].every(v=>num(v)&&v>=0) && end<=duration && end>start, '检查起止秒数、淡入淡出和展开时间');
    const a = Math.round(start*fps), b = end === duration ? frames : Math.min(frames, Math.round(end*fps));
    check(b>a, '持续时间不足一帧');
    for (const [k,v] of Object.entries({x,y,scale,rotation,opacity})) {
      check(num(v) || (Array.isArray(v) && v.length===2 && v.every(num)), k+' 需要数值或首尾数值对');
    }
    check([opacity].flat().every(v=>v>=0&&v<=1) && [scale].flat().every(v=>v>0), '检查透明度、缩放值');
    const ink = l.color ?? '#ffffff';
    check(color(ink) && color(l.shadow ?? 'transparent'), '检查颜色');
    check(['left','center','right'].includes(align), 'align 需要 left、center 或 right');
    function label(text, left, top, width, height, side, fill) {
      const lines = text.split('\n');
      const select = n => { g.font = weight+' '+n+'px '+font; };
      select(size);
      const widest = Math.max(1,...lines.map(s=>g.measureText(s).width));
      const px = Math.floor(size*Math.min(1, (width*.97)/widest, height/(lines.length*size*1.28)));
      check(px>=Math.min(size,12), '文本框过小，请换行、缩短文案或扩大尺寸');
      const shift = {left:0,center:.5,right:1}[side];
      return () => {
        select(px);
        g.textBaseline = 'middle'; g.textAlign = side; g.fillStyle = fill;
        lines.forEach((s,j)=>g.fillText(s,left+width*shift,top+height/2+(j-(lines.length-1)/2)*px*1.28,width));
      };
    }
    let paint;
    if (type==='image') {
      const fit = l.fit ?? 'cover', im=loaded.get(l.url);
      check(['contain','cover'].includes(fit), 'fit 需要 contain 或 cover');
      const k=(fit==='cover'? Math.max:Math.min)(w/im.width,h/im.height);
      const iw=im.width*k, ih=im.height*k;
      paint=()=>{
        g.beginPath(); g.rect(0,0,w,h); g.clip();
        g.drawImage(im,(w-iw)/2,(h-ih)/2,iw,ih);
      };
    } else if (type==='text') {
      check(typeof l.text==='string' && l.text.trim(), '缺少 text');
      paint = label(l.text,0,0,w,h,align,ink);
    } else if (type==='bars') {
      const {values, labels, unit='', textColor='#ffffff'}=l;
      check(Array.isArray(values) && values.length && values.every(v=>num(v)&&v>=0), 'values 应为非负数列表');
      check(Array.isArray(labels) && labels.length===values.length && labels.every(s=>typeof s==='string' && s.trim()),'请为每个数据提供标签');
      const max=l.max??(Math.max(...values)||1), row=h/values.length;
      check(color(textColor) && num(max) && max>0 && max>=Math.max(...values), '检查图表目标值与文字颜色');
      const titles=values.map((v,j)=>label(labels[j],0,j*row,w*.21,row*.86,'right',textColor));
      const numbers=values.map((v,j)=>label(v+String(unit),w*.8,j*row,w*.20,row*.86,'left',textColor));
      paint=p=>values.forEach((v,j)=>{
        g.fillStyle=ink;
        g.fillRect(w*.24,(j+.28)*row,w*.53*v/max*p,.44*row);
        titles[j](); numbers[j]();
      });
    } else if (type==='path') {
      const {d, lineWidth=4, fill='transparent'}=l;
      check(typeof d==='string' && d.trim() && num(lineWidth) && lineWidth>0 && color(fill),'检查路径 d、线宽与填色');
      const svg=document.createElementNS('http://www.w3.org/2000/svg','path');
      svg.setAttribute('d',d);
      const length=svg.getTotalLength(), path=new Path2D(d);
      check(length>0,'路径为空');
      paint=p=>{
        g.fillStyle=fill;
        g.fill(path);
        if (p<=0) return;
        g.strokeStyle=ink; g.lineWidth=lineWidth; g.lineCap='round'; g.lineJoin='round';
        if (p<1) { g.setLineDash([length,length]); g.lineDashOffset=length*(1-p); }
        g.stroke(path);
      };
    } else if (type==='rect') {
      paint=()=>g.fillRect(0,0,w,h);
    } else if (type==='circle') {
      paint=()=>{g.beginPath(); g.ellipse(w/2,h/2,w/2,h/2,0,0,Math.PI*2); g.fill();};
    } else throw Error('未知图层类型 '+type);

    return i=>{
      if (i<a || i>=b) return;
      const elapsed=(i-a)/fps, remaining=(b-1-i)/fps;
      const u=clamp((i-a)/Math.max(1,Math.min(b-a,Math.round(move*fps))-1));
      const t=l.linear?u:ease(u), s=at(scale,t);
      const p=reveal?ease(clamp(elapsed/reveal)):1;
      g.save();
      g.translate(at(x,t)+w/2,at(y,t)+h/2);
      g.scale(s,s); g.rotate(at(rotation,t)*Math.PI/180);
      g.translate(-w/2,-h/2);
      g.globalAlpha=at(opacity,t)*(fadeIn?clamp(elapsed/fadeIn):1)*(fadeOut?clamp(remaining/fadeOut):1);
      g.fillStyle=ink;
      if (p<1 && type!=='bars' && type!=='path') { g.beginPath(); g.rect(0,0,w*p,h); g.clip(); }
      if (l.shadow) { g.shadowColor=l.shadow; g.shadowBlur=size*.15; g.shadowOffsetY=size*.05; }
      paint(p);
      g.restore();
    };
  }
  for (const layer of scene.layers) {
    if (layer.type!=='image' || loaded.has(layer.url)) continue;
    const img=new Image(); img.src=layer.url;
    try { await img.decode(); } catch { throw Error('无法读取图片 '+layer.file); }
    loaded.set(layer.url,img);
  }
  await document.fonts.ready;
  const layers=scene.layers.map(prepare);
  window.take=i=>{
    valid(i>=0 && i<frames,'帧号越界');
    g.clearRect(0,0,W,H); g.fillStyle=background; g.fillRect(0,0,W,H);
    layers.forEach(draw=>draw(i));
    valid(!g.isContextLost?.(), '第 '+i+' 帧的绘制上下文丢失，请重新渲染');
    const frame=canvas.toDataURL('image/png').split(',')[1];
    valid(!g.isContextLost?.(), '读取第 '+i+' 帧时绘制上下文丢失，请重新渲染');
    return frame;
  };
}
