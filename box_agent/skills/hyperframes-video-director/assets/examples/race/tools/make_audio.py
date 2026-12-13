"""Synthesise the original soundtrack for the film from the same film.json the scene uses.

Two V6-style engine notes (rpm and throttle come from the shared drive curve, so every
downshift blip lands on its picture event), rain, tyre spray, wind and cut whooshes.
Usage: python3 tools/make_audio.py [--music]  ->  media/engine.wav [+ media/score.wav]
"""
import argparse
import json
import wave
from pathlib import Path

import numpy as np

cli = argparse.ArgumentParser(description=__doc__)
cli.add_argument('--music', action='store_true', help='Also write the independent original score.')
cli.add_argument('--project', type=Path, default=Path(__file__).resolve().parents[1])
cli.add_argument('--out', type=Path)
args = cli.parse_args()

ROOT = args.project.resolve()
film = json.loads((ROOT / 'film.json').read_text(encoding='utf-8'))
D = film['drive']
c = D['chase']
RATE, DUR = 48000, film['duration']
if not 0 < DUR or len(film['cuts']) != 3 or not 0 < film['cuts'][0] < film['cuts'][1] < film['cuts'][2] < DUR:
    raise ValueError("The race example needs three consecutive cuts inside the film")
N = round(DUR * RATE)
t = np.arange(N) / RATE
# The onboard display and sound use the same event IDs. Ignore non-gear cues.
chase_gears = [(e['time'], int(e['id'][1:])) for e in film['events']
               if e['id'].startswith(('g', 'u')) and e['id'][1:].isdigit()]
cuts = [0.0] + list(film['cuts']) + [DUR]
TAU = 2 * np.pi


def smooth(x):
    x = np.clip(x, 0, 1)
    return x * x * (3 - 2 * x)


def pchip(knots):
    """Monotone cubic through [x, y] knots, matching lib/timeline.js."""
    x = np.array([k[0] for k in knots], float)
    y = np.array([k[1] for k in knots], float)
    n = len(x)
    h = np.diff(x)
    d = np.diff(y) / h
    m = np.zeros(n)
    m[0], m[-1] = d[0], d[-1]
    for i in range(1, n - 1):
        if d[i - 1] * d[i] <= 0:
            m[i] = 0
        else:
            w1, w2 = 2 * h[i] + h[i - 1], h[i] + 2 * h[i - 1]
            m[i] = (w1 + w2) / (w1 / d[i - 1] + w2 / d[i])
    def f(q):
        q = np.asarray(q, float)
        i = np.clip(np.searchsorted(x, q, side='right') - 1, 0, n - 2)
        tt = (q - x[i]) / h[i]
        t2, t3 = tt * tt, tt * tt * tt
        yq = (2 * t3 - 3 * t2 + 1) * y[i] + (t3 - 2 * t2 + tt) * h[i] * m[i] \
             + (-2 * t3 + 3 * t2) * y[i + 1] + (t3 - t2) * h[i] * m[i + 1]
        return np.where(q <= x[0], y[0] + m[0] * (q - x[0]),
                        np.where(q >= x[-1], y[-1] + m[-1] * (q - x[-1]), yq))
    return f


gap = pchip(D['gap'])
T0, T1 = c['brakeStart'], c['brakeEnd']
dur, dv, p = T1 - T0, c['vFlat'] - c['vApex'], c['brakeExp']
s_brake = c['s0'] + c['vStart'] * T0 + (c['vFlat'] - c['vStart']) * T0 * .5
s_apex = s_brake + c['vFlat'] * dur - dv * dur * (1 - 1 / (p + 1))


def v_chase(q):
    q = np.asarray(q, float)
    x = np.maximum(q - T1, 0)
    return np.where(q <= T0, c['vStart'] + (c['vFlat'] - c['vStart']) * smooth(q / T0),
           np.where(q < T1, c['vFlat'] - dv * (1 - np.clip(1 - (q - T0) / dur, 0, 1) ** p),
                    c['vApex'] + c['accel'][0] * c['accel'][1] * (1 - np.exp(-x / c['accel'][1])) + c['accel'][2] * x))


def s_chase(q):
    q = np.asarray(q, float)
    u = np.clip(q / T0, 0, 1)
    x0 = np.clip(q - T0, 0, dur)
    u0 = x0 / dur
    x = np.maximum(q - T1, 0)
    A, tau, B = c['accel']
    return np.where(q <= T0, c['s0'] + c['vStart'] * q + (c['vFlat'] - c['vStart']) * T0 * (u ** 3 - .5 * u ** 4),
           np.where(q < T1, s_brake + c['vFlat'] * x0 - dv * dur * (u0 - (1 - (1 - u0) ** (p + 1)) / (p + 1)),
                    s_apex + c['vApex'] * x + A * tau * (x - tau * (1 - np.exp(-x / tau))) + .5 * B * x * x))


def s_lead(q):
    return s_chase(q) + gap(q)


vB = v_chase(t)
vA = (s_lead(t + .002) - s_lead(t - .002)) / .004
top = np.asarray(D['gearTop'], float)


def auto_shifts(speed):
    """Old projects lack a lead shift list. Avoid hunting across overlapping thresholds."""
    g, last, changes = 7, -1, []
    for i in range(0, N, RATE // 240):
        if t[i] < last + .18:
            continue
        rev = D['rpmRef'] * speed[i] * 3.6
        rpm = rev / top[g - 1]
        if rpm < D['shiftDown'] and g > 2 and rev / top[g - 2] < 12200:
            g -= 1
        elif rpm > D['shiftUp'] and g < len(top) and rev / top[g] > D['shiftDown']:
            g += 1
        else:
            continue
        last = t[i]
        changes.append((last, g))
    return changes


def drive(speed, gears, brake_start):
    if not gears or gears[0][0] != 0:
        raise ValueError('Expected the initial gear at t=0')
    times, values = np.asarray(gears, float).T
    if (not np.all(np.isfinite(times)) or np.any(np.diff(times) <= 0)
            or not np.all(np.abs(np.diff(values)) == 1)
            or not np.all(np.isin(values, np.arange(1, len(top) + 1)))):
        raise ValueError('Check chronological gear changes and gear range')
    gear = values.astype(int)[np.searchsorted(times, t, side='right') - 1]
    rpm = D['rpmRef'] * speed * 3.6 / top[gear - 1]
    shifts = [(s, int(d)) for s, d in zip(times[1:], np.diff(values)) if s < DUR]
    throttle = np.where(t < T1 + .25, 1 - np.clip((t - brake_start) / .08, 0, 1),
                        smooth((t - T1 - .25) / .45))
    for ts, direction in shifts:
        x = t - ts
        if direction < 0:
            blip = smooth((x + .035) / .025) * (1 - smooth((x - .07) / .09))
            throttle = np.maximum(throttle, blip)
        else:
            throttle *= 1 - .8 * smooth((x + .02) / .02) * (1 - smooth((x - .06) / .04))
    return rpm, throttle, shifts


lead = D['leadShifts'] if 'leadShifts' in D else auto_shifts(vA)
rpmA, thrA, shiftsA = drive(vA, [(0, 7)] + lead, D.get('leadBrake', 2.7))
rpmB, thrB, shiftsB = drive(vB, chase_gears, T0)


def shape(x, lo=None, hi=None, order=2):
    """Zero-phase band shaping in the frequency domain."""
    X = np.fft.rfft(x, axis=-1)                       # filter along the last axis (mono or stereo)
    f = np.fft.rfftfreq(x.shape[-1], 1 / RATE)
    H = np.ones_like(f)
    if lo:
        H *= 1 / np.sqrt(1 + (lo / np.maximum(f, 1e-3)) ** (2 * order))
    if hi:
        H *= 1 / np.sqrt(1 + (f / hi) ** (2 * order))
    return np.fft.irfft(X * H, x.shape[-1], axis=-1)


def pan(x, p):
    p = np.clip(p, -1, 1)
    return np.stack([x * np.sqrt((1 - p) / 2), x * np.sqrt((1 + p) / 2)], axis=1)


def per_shot(segments):
    """Smooth 24 ms changes in mic perspective at the three picture cuts."""
    keys = [(0, segments[0][0])]
    for i, cut in enumerate(cuts[1:-1]):
        width = min(.012, .25 * (cut - cuts[i]), .25 * (cuts[i + 2] - cut))
        keys.extend([(cut - width, segments[i][1]), (cut + width, segments[i + 1][0])])
    keys.append((DUR, segments[-1][1]))
    return np.interp(t, *np.array(keys).T)


def engine(rpm, throttle, shifts, seed):
    """Firing pulses, alternating banks, intake and gearbox with independent jitter."""
    rng = np.random.default_rng(seed)
    def jitter(hz):
        u = np.arange(int(DUR * hz) + 2) / hz
        return np.interp(t, u, rng.standard_normal(len(u)))
    rev = rpm / 60 * (1 + .003 * jitter(19) + .006 * jitter(215))
    phase = TAU * np.cumsum(rev) / RATE
    body = np.zeros(N)
    for order, amp in [(.5, .16), (1, .19), (1.5, .34), (2, .15), (3, .91),
                       (4.5, .27), (6, .4), (7.5, .12), (9, .22), (12, .15), (16, .08)]:
        body += amp * np.sin(order * phase + rng.uniform(0, TAU))
    body *= (1 + .11 * jitter(80) + .12 * jitter(490))
    exhaust = shape(rng.standard_normal(N), 120, 3300)
    body = np.tanh(.85 * body + .47 * exhaust * (.64 + .44 * np.sin(3 * phase)))
    body += .29 * shape(body, 1400, 3600) * throttle
    body += .06 * np.sin(phase * 12.46) * throttle
    power = .36 + .64 * throttle
    for ts, direction in shifts:
        x = t - ts
        power *= 1 - .65 * np.exp(-((x + .012) / .015) ** 2)
        if direction < 0:
            power += .18 * np.exp(-((x - .045) / .056) ** 2)
    body *= power
    for ts, direction in shifts:
        i = round(ts * RATE)
        x = np.arange(min(N - i, int(RATE * .16))) / RATE
        knock = .40 * np.sin(TAU * (111 * x + 1 - np.exp(-68 * x))) * np.exp(-29 * x)
        crack = rng.standard_normal(len(x)) * np.exp(-83 * x)
        body[i:i + len(x)] += knock + .25 * crack
    return shape(body, 50, 8100)


def effects():
    rng = np.random.default_rng(film.get('seed', 1301))
    a = engine(rpmA, thrA, shiftsA, 23)
    b = engine(rpmB, thrB, shiftsB, 11)
    cabin = per_shot([(0, 0), (1, 1), (0, 0), (0, 0)])
    a = a * (1 - .78 * cabin) + .78 * cabin * shape(a, 100, 1800)
    b = b * (1 - .42 * cabin) + .42 * cabin * shape(b, 90, 2600)
    ga = per_shot([(.43, .78), (.16, .40), (.66, .62), (.66, .46)])
    gb = per_shot([(.23, .39), (1, 1), (.63, .70), (.72, .49)])
    mix = pan(a * ga, per_shot([(.23, .67), (-.3, -.58), (.24, .32), (-.5, -.31)]))
    mix += pan(b * gb, per_shot([(-.28, -.43), (0, 0), (-.34, -.26), (.27, .21)]))
    # Reflections arrive from the opposite side. No wrap from the ending into frame zero.
    for delay, gain in [(843, .14), (1923, .08), (3629, .045)]:
        mix[delay:] += gain * mix[:-delay, ::-1]
    speed = vB / 90
    for side in range(2):
        spray = shape(rng.standard_normal(N), 800, 9200)
        wind = shape(rng.standard_normal(N), 38, 390)
        mix[:, side] += .098 * spray * (.41 + speed ** 2) + .50 * wind * speed
    for i in rng.integers(round(cuts[1] * RATE), round(cuts[2] * RATE), int(DUR * 30)):
        x = np.arange(min(440, N - i)) / RATE
        drop = np.sin(TAU * rng.uniform(800, 4100) * x) * np.exp(-x * 390)
        mix[i:i + len(x)] += pan(drop * rng.uniform(.015, .11), rng.uniform(-1, 1))
    for cut in cuts[1:-1]:
        x = t - cut
        wash = shape(rng.standard_normal(N), 110, 3400) * np.exp(-np.abs(x) * 14)
        mix += pan(.35 * wash + .19 * np.sin(TAU * 58 * x) * np.exp(-np.abs(x) * 19), 0)
    return mix


def score():
    """An original minor-key ostinato. Leave space for the driver's downshift sequence."""
    rng = np.random.default_rng(3120)
    mix = np.zeros((N, 2))
    beat = DUR / 20
    for bar, (root, chord) in enumerate([(26, [50, 53, 57, 64]), (22, [46, 53, 57, 62]),
                                         (24, [48, 55, 58, 62]), (29, [53, 57, 60, 67]),
                                         (26, [50, 57, 62, 65])]):
        start = bar * 4 * beat
        lo = round(start * RATE)
        x = np.arange(min(N - lo, round((4 * beat + .45) * RATE))) / RATE
        bed = smooth(x / .14) * (1 - smooth((x - 3.75 * beat) / .56))
        for lane, key in enumerate(chord):
            phase = TAU * 440 * 2 ** ((key - 69) / 12) * x
            for side in (-1, 1):
                p = phase * (1 + side * .003) + rng.uniform(0, TAU)
                strings = np.sin(p) + .32 * np.sin(2 * p) + .21 * np.sin(3 * p)
                mix[lo:lo + len(x)] += pan(strings * bed * .079, side * .65)
        for k in range(16):
            i = round((start + k * beat / 4) * RATE)
            x = np.arange(min(N - i, round(.6 * RATE))) / RATE
            bass = root + [0, 0, 12, 0, 7, 0, 0, 12][k % 8]
            p = TAU * 440 * 2 ** ((bass - 69) / 12) * x
            bassline = np.tanh(1.3 * np.sin(p) + .5 * np.sin(2 * p) + .32 * np.sin(3 * p))
            gain = [1, .37, .68, .53][k % 4]
            note = chord[[0, 2, 1, 3, 2, 1, 3, 2][k % 8]]
            q = TAU * 440 * 2 ** ((note - 69) / 12) * x
            bow = np.sin(q) + .48 * np.sin(2.004 * q) + .24 * np.sin(3 * q)
            line = (.53 * bassline * gain + .14 * bow) * smooth(x / .009) * np.exp(-13 * x)
            mix[i:i + len(x)] += pan(line, .19 * (-1) ** k)
            if k in (0, 3, 6, 8, 12, 14):
                kick = np.sin(TAU * (54 * x + 1.8 * (1 - np.exp(-50 * x))))
                hit = kick * np.exp(-10 * x) + .11 * rng.standard_normal(len(x)) * np.exp(-81 * x)
                mix[i:i + len(x)] += pan(hit * (.76 if k % 4 == 0 else .34), 0)
    for delay, gain in [(2310, .19), (4972, .15), (8621, .085), (13986, .075)]:
        mix[delay:] += gain * mix[:-delay, ::-1]
    down = [ts for ts, d in shiftsB if d < 0]
    if down:
        duck = smooth((t - down[0] + .35) / .3) * (1 - smooth((t - down[-1]) / .42))
        mix *= (1 - .62 * duck)[:, None]
    return mix * smooth((DUR - t) / .32)[:, None]


def write(name, samples, rms):
    samples *= smooth(t / .018)[:, None] * smooth((DUR - t) / .06)[:, None]
    peak = np.max(np.abs(samples))
    if not np.isfinite(peak) or peak < 1e-6:
        raise ValueError('Audio is silent or invalid')
    samples *= min(.79 / peak, rms / np.sqrt(np.mean(samples ** 2)))
    path = out / name
    with wave.open(str(path), 'wb') as f:
        f.setparams((2, 2, RATE, 0, 'NONE', 'NONE'))
        f.writeframes((samples * 32767).astype('<i2').tobytes())
    print('wrote', path, f'{N / RATE:.2f}s', 'peak', round(float(np.max(np.abs(samples))), 3))


out = args.out if args.out else ROOT / 'media'
out.mkdir(exist_ok=True, parents=True)
write('engine.wav', effects(), .15)
if args.music:
    write('score.wav', score(), .15)
for name, rpm, shifts in [('lead', rpmA, shiftsA), ('chaser', rpmB, shiftsB)]:
    print(name, 'rpm at shifts', [(round(float(ts), 4), round(float(rpm[min(N-1, round(ts*RATE))]))) for ts, _ in shifts])
