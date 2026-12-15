// Every pose and both sides of a cut use the same absolute clock. No frame history.
export default function continuity(c, onOverlap) {
  function isolated(paint) {
    c.save();
    try { paint(); } finally { c.restore(); }
  }

  function joint(x, y, angle, paint) {
    if (![x,y,angle].every(Number.isFinite)) throw Error('joint 需要有限坐标和弧度');
    isolated(() => {
      c.translate(x,y);
      c.rotate(angle);
      paint();
    });
  }

  function cut(t, at, before, after, transition) {
    if (!Number.isFinite(t) || !Number.isFinite(at)) throw Error('cut 需要当前秒数和切点秒数');
    if (!transition) return isolated(() => (t < at ? before : after)(t));
    const {duration, mask, front} = transition;
    if (!Number.isFinite(duration) || duration <= 0 || typeof mask !== 'function')
      throw Error('遮挡转场需要正数 duration 和返回 Path2D 的 mask');
    const p = (t-at)/duration + .5;
    if (p <= 0) return isolated(() => before(t));
    if (p >= 1) return isolated(() => after(t));

    onOverlap?.();
    isolated(() => before(t));
    isolated(() => {
      const path = mask(p,t);
      if (!(path instanceof Path2D)) throw Error('mask 应返回下一镜可见区域的 Path2D');
      c.clip(path);
      after(t);
    });
    if (front) isolated(() => front(p,t));
  }

  return {joint, cut};
}
