// Kinematics shared by the scene: speed curve, gap to the lead car, gear and rpm.
// Pure math, no THREE dependency, so the same numbers can be checked from Node.
export const clamp01 = x => Math.max(0, Math.min(1, x));
export const smooth = x => { x = clamp01(x); return x * x * (3 - 2 * x); };

// Monotone cubic (Fritsch-Carlson) through [x, y] knots; linear outside the range.
export function pchip(knots) {
  const n = knots.length, x = knots.map(k => k[0]), y = knots.map(k => k[1]);
  const h = [], d = [];
  for (let i = 0; i < n - 1; i++) { h[i] = x[i + 1] - x[i]; d[i] = (y[i + 1] - y[i]) / h[i]; }
  const m = new Array(n);
  m[0] = d[0]; m[n - 1] = d[n - 2];
  for (let i = 1; i < n - 1; i++) {
    if (d[i - 1] * d[i] <= 0) m[i] = 0;
    else { const w1 = 2 * h[i] + h[i - 1], w2 = h[i] + 2 * h[i - 1]; m[i] = (w1 + w2) / (w1 / d[i - 1] + w2 / d[i]); }
  }
  return q => {
    if (q <= x[0]) return y[0] + m[0] * (q - x[0]);
    if (q >= x[n - 1]) return y[n - 1] + m[n - 1] * (q - x[n - 1]);
    let i = 0; while (q > x[i + 1]) i++;
    const t = (q - x[i]) / h[i], t2 = t * t, t3 = t2 * t;
    return (2 * t3 - 3 * t2 + 1) * y[i] + (t3 - 2 * t2 + t) * h[i] * m[i]
         + (-2 * t3 + 3 * t2) * y[i + 1] + (t3 - t2) * h[i] * m[i + 1];
  };
}

export function makeDrive(film) {
  const D = film.drive, c = D.chase;
  const T0 = c.brakeStart, T1 = c.brakeEnd, dur = T1 - T0, dv = c.vFlat - c.vApex, p = c.brakeExp;
  // Chasing car: flat out, trail-braking curve, then traction-limited acceleration.
  const vChase = t => {
    if (t <= T0) return c.vStart + (c.vFlat - c.vStart) * smooth(t / T0);
    if (t < T1) { const u = (t - T0) / dur; return c.vFlat - dv * (1 - Math.pow(1 - u, p)); }
    const x = t - T1;
    return c.vApex + c.accel[0] * c.accel[1] * (1 - Math.exp(-x / c.accel[1])) + c.accel[2] * x;
  };
  const sBrake = c.s0 + c.vStart * T0 + (c.vFlat - c.vStart) * T0 * .5;
  const sApex = sBrake + c.vFlat * dur - dv * dur * (1 - 1 / (p + 1));
  const sChase = t => {
    if (t <= T0) { const u = clamp01(t / T0); return c.s0 + c.vStart * t + (c.vFlat - c.vStart) * T0 * (u * u * u - .5 * u * u * u * u); }
    if (t < T1) { const x = t - T0, u = x / dur; return sBrake + c.vFlat * x - dv * dur * (u - (1 - Math.pow(1 - u, p + 1)) / (p + 1)); }
    const x = t - T1, A = c.accel[0], tau = c.accel[1], B = c.accel[2];
    return sApex + c.vApex * x + A * tau * (x - tau * (1 - Math.exp(-x / tau))) + .5 * B * x * x;
  };
  const gap = pchip(D.gap);
  const lineA = pchip(D.lineA), lineB = pchip(D.lineB);
  const sLead = t => sChase(t) + gap(t);
  const vLead = t => (sLead(t + .002) - sLead(t - .002)) / .004;
  const rpmOf = (v, gear) => D.rpmRef * (v * 3.6) / D.gearTop[gear - 1];
  // Each car uses its own explicit gear schedule, shared with the synthesiser.
  const gearLead = t => {
    let g = 7;
    for (const [time, next] of D.leadShifts) if (t >= time) g = next;
    return g;
  };
  const gears = film.events.filter(e=>/^[gu][0-9]+$/.test(e.id)).map(e=>[e.time,Number(e.id.slice(1))]);
  for (const list of [gears,[[0,7],...D.leadShifts]]) {
    if(!list.length || list[0][0]!==0 || list.some(([t,g],i)=>
        !Number.isFinite(t) || t>=film.duration || !Number.isInteger(g) || !D.gearTop[g-1] ||
        (i>0 && (t<=list[i-1][0] || Math.abs(g-list[i-1][1])!==1)))) {
      throw Error('Check shift times, initial gear and gear steps in film.json');
    }
  }
  const shifts = gears.slice(1).map(([time,g],i)=>[time,g-gears[i][1]]);
  const gearChase = t => {
    let gear=gears[0][1];
    for (const [ts,g] of gears) if (t>=ts) gear=g;
    return gear;
  };
  const shiftTimes = shifts.map(s => s[0]);
  // Throttle and brake traces (0..1). A downshift is a short throttle blip on the same clock.
  const pedals = (t, brakeStart, shiftList) => {      // shiftList: [time, -1 down / +1 up]
    let thr = 1, brk = 0;
    if (t >= brakeStart && t < T1 + .25) {
      const u = (t - brakeStart) / (T1 - brakeStart);
      brk = Math.min(1, (t - brakeStart) / .16) * (1 - .72 * smooth(u)) * (1 - smooth((t - T1) / .25));
      thr = 1 - Math.min(1, (t - brakeStart) / .08);
    } else if (t >= T1 + .25) thr = smooth((t - T1 - .25) / .45);
    for (const [ts, dir] of shiftList) {
      const x = t - ts;
      if (dir < 0) { if (x > -.035 && x < .16) thr = Math.max(thr, x < .07 ? 1 : 1 - (x - .07) / .09); }
      else if (x > -.02 && x < .1) thr = Math.min(thr, .25);          // upshift: brief torque cut
    }
    return [thr, brk];
  };
  return { D, vChase, sChase, vLead, sLead, gap, lineA, lineB, rpmOf, gearLead, gearChase, shifts, shiftTimes, pedals,
           sBrake, sApex };
}
