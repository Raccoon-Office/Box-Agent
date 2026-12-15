// 图片幻灯片模板。原样复制为 film/film.js，内容只写在 scene.json 的 options 里。
// 每页一张图：缓推缓移，文字分层入场，页间转场，粒子和底部主题线贯穿全片。
async ({canvas, images, width, height, fps, duration, options, event}) => {
  const o = {fade: 0.8, transition: 'fade', color: '#f2cf86', ink: '#fffaf0', shade: '#120a06',
    particles: 'sparks', thread: true, align: 'left',
    font: '"Noto Serif SC","Source Han Serif SC","Songti SC","STSong","SimSun","Noto Sans CJK SC","PingFang SC","Microsoft YaHei",serif',
    ...options};
  const slides = o.slides;
  if (!Array.isArray(slides) || !slides.length) throw Error('options.slides 至少需要一页');
  const starts = slides.map((s, i) => s.event ? event(s.event) : i * duration / slides.length);
  starts.forEach((t, i) => {
    if (i ? t <= starts[i - 1] + o.fade : t !== 0) throw Error('第一页从 0 开始，之后每页开始时刻递增且间隔大于 fade');
  });
  slides.forEach((s, i) => {
    if (s.image && !images[s.image]) throw Error(`第 ${i + 1} 页的 image 不在 scene.json 的 images 中：${s.image}`);
  });
  const ends = starts.map((t, i) => i + 1 < starts.length ? starts[i + 1] : duration);
  const unit = Math.min(width, height), half = o.fade / 2, margin = unit * 0.09;
  const clamp = x => Math.max(0, Math.min(1, x)), ease = x => (x = clamp(x)) * x * (3 - 2 * x);
  let seed = 20250129;
  const rnd = () => (seed = seed * 16807 % 2147483647) / 2147483647;
  const motes = Array.from({length: 64}, () => [rnd(), rnd(), rnd(), rnd()]);
  const layer = () => { const c = document.createElement('canvas'); c.width = width; c.height = height; return c; };
  const a = layer(), b = layer(), main = canvas.getContext('2d');

  function plate(c, s, i, t) {
    // Keep moving through both transitions so no page ever freezes.
    const k = ease((t - starts[i] + half) / (ends[i] - starts[i] + o.fade));
    const [z0, z1] = s.zoom || (i % 2 ? [1.16, 1.04] : [1.04, 1.16]);
    const [fx, fy] = s.focus || [0.5, 0.5], z = z0 + (z1 - z0) * k;
    const img = s.image && images[s.image];
    if (img) {
      const sx = width / img.naturalWidth, sy = height / img.naturalHeight;
      // Keep a cross-orientation source in frame, including the closest zoom.
      const sameLayout = Math.sign(width - height) === Math.sign(img.naturalWidth - img.naturalHeight);
      const fit = s.fit || (sameLayout ? 'cover' : 'contain');
      const base = fit === 'contain' ? Math.min(sx, sy) * z / Math.max(1, z0, z1) : Math.max(sx, sy) * z;
      const w = img.naturalWidth * base, h = img.naturalHeight * base;
      // Drift toward the focus point while staying inside the frame.
      const x = (width - w) * (0.5 + (fx - 0.5) * k), y = (height - h) * (0.5 + (fy - 0.5) * k);
      c.drawImage(img, x, y, w, h);
    } else {
      const [c0, c1] = s.colors || ['#5a1410', '#1c0706'];
      const g = c.createRadialGradient(width * fx, height * fy, 0, width * fx, height * fy, unit * 1.2 * z);
      g.addColorStop(0, c0); g.addColorStop(1, c1);
      c.fillStyle = g; c.fillRect(0, 0, width, height);
      if (s.glyph) {
        c.save(); c.globalAlpha = 0.16; c.fillStyle = o.color; c.textAlign = 'center'; c.textBaseline = 'middle';
        c.font = `${unit * 0.62 * z}px ${o.font}`; c.fillText(s.glyph, width * 0.68, height * 0.48); c.restore();
      }
    }
    const v = c.createRadialGradient(width / 2, height / 2, unit * 0.45, width / 2, height / 2, unit * 1.05);
    v.addColorStop(0, 'rgba(0,0,0,0)'); v.addColorStop(1, 'rgba(0,0,0,0.45)');
    c.fillStyle = v; c.fillRect(0, 0, width, height);
  }

  function wrap(c, text, max) {
    const lines = [];
    let line = '';
    for (const ch of String(text)) {
      if (line && c.measureText(line + ch).width > max) { lines.push(line); line = ch.trim() ? ch : ''; }
      else line += ch;
    }
    return line ? [...lines, line] : lines;
  }

  function words(c, s, i, t) {
    const align = s.align || o.align, local = t - starts[i];
    const x = align === 'center' ? width / 2 : align === 'right' ? width - margin : margin;
    const safe = width - 2 * margin;
    const max = width < height ? safe : width * (align === 'center' ? 0.72 : 0.5);
    const title = unit * 0.088, sub = unit * 0.04, kicker = unit * 0.03;
    c.font = `${sub}px ${o.font}`;
    const lines = s.subtitle ? wrap(c, s.subtitle, max) : [];
    c.font = `bold ${title}px ${o.font}`;
    const titles = wrap(c, s.title || '', safe);
    const bottom = height - margin * 1.45;
    const top = bottom - lines.length * sub * 1.5 - titles.length * title * 1.25 - (s.kicker ? kicker * 1.9 : 0);
    // Scrim behind the text keeps it readable on any picture.
    const g = c.createLinearGradient(0, top - unit * 0.2, 0, height);
    g.addColorStop(0, 'rgba(0,0,0,0)'); g.addColorStop(1, `${o.shade}d9`);
    c.fillStyle = g; c.fillRect(0, top - unit * 0.2, width, height);
    c.textAlign = align; c.textBaseline = 'top';
    const show = (delay, rise, draw) => {
      const p = ease((local - delay) / 0.6);
      if (p <= 0) return;
      c.save(); c.globalAlpha = p; c.translate(0, (1 - p) * rise); draw(); c.restore();
    };
    let y = top;
    if (s.kicker) {
      const at = y;
      show(0.15, unit * 0.02, () => {
        c.fillStyle = o.color; c.font = `${kicker}px ${o.font}`; c.fillText(s.kicker, x, at, safe);
      });
      y += kicker * 1.9;
    }
    const at = y;
    show(0.3, unit * 0.04, () => {
      c.fillStyle = o.ink; c.font = `bold ${title}px ${o.font}`;
      c.shadowColor = 'rgba(0,0,0,0.5)'; c.shadowBlur = unit * 0.02;
      titles.forEach((line, n) => c.fillText(line, x, at + n * title * 1.25, safe));
    });
    y += titles.length * title * 1.25;
    lines.forEach((line, n) => {
      const ly = y + n * sub * 1.5;
      show(0.6 + n * 0.12, unit * 0.025, () => {
        c.fillStyle = o.ink; c.globalAlpha *= 0.9; c.font = `${sub}px ${o.font}`; c.fillText(line, x, ly);
      });
    });
  }

  function page(c, i, t) {
    const ctx = c.getContext('2d');
    ctx.setTransform(1, 0, 0, 1, 0, 0); ctx.globalAlpha = 1;
    ctx.fillStyle = o.shade; ctx.fillRect(0, 0, width, height);
    plate(ctx, slides[i], i, t);
    words(ctx, slides[i], i, t);
  }

  function blend(p, kind) {
    main.save();
    if (kind === 'push') {
      main.drawImage(a, -p * width, 0); main.drawImage(b, (1 - p) * width, 0);
    } else if (kind === 'zoom') {
      main.drawImage(b, 0, 0);
      const z = 1 + 0.25 * p;
      main.globalAlpha = 1 - p;
      main.drawImage(a, width / 2 * (1 - z), height / 2 * (1 - z), width * z, height * z);
    } else if (kind === 'wipe') {
      main.drawImage(a, 0, 0);
      const edge = -width * 0.25 + p * width * 1.5, lean = width * 0.25;
      main.beginPath(); main.moveTo(0, 0); main.lineTo(edge + lean, 0); main.lineTo(edge, height); main.lineTo(0, height);
      main.closePath(); main.save(); main.clip(); main.drawImage(b, 0, 0); main.restore();
      main.strokeStyle = o.color; main.lineWidth = unit * 0.006; main.globalAlpha = Math.sin(Math.PI * p);
      main.beginPath(); main.moveTo(edge + lean, 0); main.lineTo(edge, height); main.stroke();
    } else {
      main.drawImage(a, 0, 0); main.globalAlpha = p; main.drawImage(b, 0, 0);
    }
    main.restore();
  }

  function particles(t) {
    if (o.particles === 'none') return;
    main.save();
    for (const [u, v, r, w] of motes) {
      let x = u * width, y, size = unit * (0.002 + 0.005 * r);
      if (o.particles === 'sparks') {
        y = ((v - t * (0.03 + 0.05 * w)) % 1 + 1) % 1 * height;
        x += Math.sin(t * (0.6 + w) + u * 9) * unit * 0.02;
        main.fillStyle = o.color; main.globalAlpha = 0.25 + 0.55 * Math.abs(Math.sin(t * 2 * (0.5 + r) + v * 7));
      } else {
        y = ((v + t * (0.04 + 0.05 * w)) % 1) * height;
        x += Math.sin(t * (0.8 + w) + u * 9) * unit * 0.04;
        main.fillStyle = o.particles === 'snow' ? '#ffffff' : o.color; main.globalAlpha = 0.35 + 0.4 * r;
        if (o.particles === 'petals') size *= 2.2;
      }
      main.beginPath();
      if (o.particles === 'petals') main.ellipse(x, y, size, size * 0.55, t * (1 + w) + u * 6, 0, Math.PI * 2);
      else main.arc(x, y, size, 0, Math.PI * 2);
      main.fill();
    }
    main.restore();
  }

  function thread(t) {
    // The thread links the pages: it grows with time and lights each chapter as it arrives.
    if (!o.thread) return;
    const y = height - margin * 0.55, x0 = margin, x1 = width - margin, span = x1 - x0;
    main.save();
    main.strokeStyle = o.color; main.lineWidth = Math.max(2, unit * 0.003); main.lineCap = 'round';
    main.globalAlpha = 0.28; main.beginPath(); main.moveTo(x0, y); main.lineTo(x1, y); main.stroke();
    main.globalAlpha = 0.95; main.beginPath(); main.moveTo(x0, y); main.lineTo(x0 + span * clamp(t / duration), y); main.stroke();
    starts.forEach((s, i) => {
      const x = x0 + span * s / duration, on = ease((t - s) / 0.4);
      main.globalAlpha = 0.35 + 0.65 * on; main.fillStyle = on > 0.5 ? o.color : o.shade;
      main.beginPath(); main.arc(x, y, unit * (0.006 + 0.004 * on), 0, Math.PI * 2); main.fill(); main.stroke();
      if (slides[i].mark) {
        main.font = `${unit * 0.024}px ${o.font}`; main.textAlign = i ? 'center' : 'left'; main.textBaseline = 'bottom';
        main.fillStyle = o.ink; main.globalAlpha = 0.45 + 0.5 * on; main.fillText(slides[i].mark, x, y - unit * 0.018);
      }
    });
    main.restore();
  }

  return t => {
    let from = -1, to = 0;
    for (let j = 1; j < starts.length; j++) {
      if (t >= starts[j] - half && t < starts[j] + half) { from = j - 1; to = j; break; }
      if (t >= starts[j]) to = j;
    }
    main.setTransform(1, 0, 0, 1, 0, 0); main.globalAlpha = 1;
    main.fillStyle = o.shade; main.fillRect(0, 0, width, height);
    if (from < 0) {
      page(a, to, t); main.drawImage(a, 0, 0);
    } else {
      page(a, from, t); page(b, to, t);
      blend(ease((t - starts[to] + half) / o.fade), slides[to].transition || o.transition);
    }
    particles(t);
    thread(t);
    // Open from a dimmed first page (never a black frame) and close to the shade colour.
    const edge = Math.min(0.45 + 0.55 * clamp(t / 0.5), clamp((duration - t) / 0.8));
    if (edge < 1) { main.globalAlpha = 1 - edge; main.fillStyle = o.shade; main.fillRect(0, 0, width, height); main.globalAlpha = 1; }
  };
}
