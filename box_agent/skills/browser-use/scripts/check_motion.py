"""Plugin usage: check_motion.py MOVIE --contact review.png [--expect-motion START END]
render.py runs these checks with the export. Inspect its JSON and contact sheet first.
For a separate timing check use --review-at SEC or --audio-cue SEC FULL_LENGTH_STEM.
Cue matching concerns audio only. Check the adjacent frames for the actual action.
Also supports local HTML animation and proportional bar checks. See --help for options.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
from pathlib import Path

# Real playback never seeks. The optional diagnostic sweep uses a separate page
# and dispatches only slider input events. It cannot establish playback success.
_OBSERVE = """
({target, slider, timeout, sweep, stage, phases = []}) => {
  const item = document.querySelector(target), bar = document.querySelector(slider);
  if (!item || !bar || bar.type !== 'range') throw Error('Missing target or range input');
  const scene = item.closest('svg');
  const start = performance.now(), end = Number(bar.max || 100);
  let prev, finish, frames = 0, distance = 0, maxMove = 0, jump, outside = 0;
  let firstOutside, invalidTransform, priorStep, priorSpeed, localJump;
  const min = Number(bar.min || 0);
  const status = stage ? document.querySelector(stage) : null;
  if (stage && !status) throw Error('Missing stage status element');
  const checks = phases.map(([start,label], i) => {
    const stop = phases[i+1]?.[0] ?? end;
    if (start < min || start >= stop) throw Error('Phase starts must increase within the slider range');
    return {start, stop, label, samples:0};
  });
  if (sweep) {
    bar.valueAsNumber = min;
    bar.dispatchEvent(new Event('input', {bubbles:true}));
  }
  const first = bar.valueAsNumber;
  const steps = Math.min(240, Math.ceil((end - min) / Number(bar.step || 1)) || 240);
  const spikes = [];
  return new Promise(resolve => {
    let failed = false;
    const onError = () => { failed = true; };
    window.addEventListener('error', onError, {once:true});
    window.addEventListener('unhandledrejection', onError, {once:true});
    function frame(now) {
      const r = item.getBoundingClientRect(), box = scene?.getBoundingClientRect();
      const t = bar.valueAsNumber;
      if (status) {
        const phase = checks.find(p => t >= p.start && t < p.stop);
        if (phase) {
          // Ignore rounding at the transition itself, never infer an unsampled stage.
          const margin = Math.min((phase.stop-phase.start)*.1, (end-min)*.01);
          if (t > phase.start+margin && t < phase.stop-margin) {
            phase.samples++;
            const text = status.getClientRects().length ? (status.innerText ?? status.textContent) : '';
            if (!text.includes(phase.label) && !phase.mismatch) {
              phase.mismatch = {at:t,actual:text.slice(0,80)};
            }
          }
        }
      }
      const transform = item.getAttribute('transform') || '';
      if (!invalidTransform && /NaN|Infinity|undefined/.test(transform)) {
        invalidTransform = {time:t, value:transform.slice(0, 100)};
      }
      // Clicking Play may scroll the document. Measure in the scene's coordinate
      // system (or the document for non-SVG targets) across the whole sample.
      const left = box ? r.x - box.left : r.x + window.scrollX;
      const top = box ? r.y - box.top : r.y + window.scrollY;
      const pos = [t, +(left + r.width / 2).toFixed(2), +(top + r.height / 2).toFixed(2)];
      if (box && (r.left < box.left-1 || r.right > box.right+1 ||
                  r.top < box.top-1 || r.bottom > box.bottom+1)) {
        outside++;
        firstOutside ??= {pos, left:r.left-box.left, top:r.top-box.top,
                          right:box.right-r.right, bottom:box.bottom-r.bottom};
      }
      if (prev) {
        const move = Math.hypot(pos[1]-prev.pos[1], pos[2]-prev.pos[2]);
        distance += move;
        // Compare three real frame intervals. A longer interval alone is not a discontinuity.
        const ms = now - prev.now;
        const speed = ms > 0 && ms <= 50 ? move / ms : undefined;
        if (!sweep && speed !== undefined && priorSpeed !== undefined && priorStep?.speed !== undefined &&
            priorStep.px > Math.max(5, (box?.width ?? innerWidth) * .008, localJump?.px ?? 0) &&
            priorStep.speed > 8 * Math.max(speed, priorSpeed)) {
          localJump = {from:priorStep.from, to:prev.pos, px:+priorStep.px.toFixed(2)};
        }
        priorSpeed = priorStep?.speed;
        priorStep = {from:prev.pos, px:move, speed};
        if (move > Math.max(14, (box?.width ?? innerWidth) * .03)) {
          spikes.push({from:prev.pos, to:pos, ms:Math.round(now-prev.now), px:+move.toFixed(2)});
          spikes.sort((a, b) => b.px - a.px);
          if (spikes.length > 5) spikes.pop();
        }
        if (move > maxMove) {
          maxMove = move;
          // If this observer runs before the animation callback, the position
          // reflects the previous interval, including any long frame stall.
          jump = {from: prev.pos, to: pos, ms: Math.round(ms), previousMs: prev.ms};
        }
      }
      frames++;
      prev = {now, pos, ms: prev ? Math.round(now - prev.now) : 0};
      if (t >= end && finish === undefined) finish = now;
      if (failed || (sweep ? frames > steps : now - finish >= 350) || now - start >= timeout) {
        window.removeEventListener('error', onError);
        window.removeEventListener('unhandledrejection', onError);
        resolve({frames, first, min, last:t, end, distance:Math.round(distance), sweep, spikes,
                 maxMove:+maxMove.toFixed(2), jump, localJump, outside:scene ? outside : null,
                 firstOutside, invalidTransform, sceneWidth:box?.width ?? innerWidth,
                 ...(status ? {phases:checks} : {})});
      } else {
        if (sweep) {
          bar.valueAsNumber = min + (end - min) * frames / steps;
          bar.dispatchEvent(new Event('input', {bubbles:true}));
        }
        requestAnimationFrame(frame);
      }
    }
    requestAnimationFrame(frame);
  });
}
"""


def findings(record: dict, expected: list[float] | None = None) -> list[str]:
    """Flag suspect movement for inspection, not a universal pass/fail for animation."""
    issues = []
    if expected is not None and [record["min"], record["end"]] != expected:
        issues.append(f"进度条实际范围 {record['min']}–{record['end']}，应为 {expected[0]:g}–{expected[1]:g}。"
                      "按要求的单位同时修正控件取值、播放更新和拖动换算")
    if record["last"] < record["end"] or record["last"] <= record["first"]:
        issues.append("未观察到进度走到终点")
    if record["distance"] < 1:
        issues.append("未观察到目标位移，核对选择器和播放状态")
    if record.get("invalidTransform"):
        issues.append("出现非数值坐标，检查关键帧数组建立时各坐标是否已经赋值，以及插值索引和分母")
    if record["outside"]:
        issues.append("目标越出 SVG，核对是否为预期")
    for phase in record.get("phases", []):
        if not phase["samples"]:
            issues.append(f"未采到阶段 {phase['label']} 的有效帧，核对取样间隔与控件精度")
        elif mismatch := phase.get("mismatch"):
            issues.append(f"阶段文字与时间不符，进度 {mismatch['at']} 应显示 {phase['label']}，"
                          f"实际为 {mismatch['actual']}。按要求的时间分段，核对状态切换与运动节点")
    largest = record["maxMove"]
    # Long paths can include several turns. Use typical frame movement instead
    # of a fraction of the entire distance, which can hide a discontinuity.
    mean_step = record["distance"] / max(1, record["frames"] - 1)
    if largest > max(16, record["sceneWidth"] * 0.035, 10 * mean_step):
        if record["jump"]["ms"] > 80 or (
            not record.get("sweep") and record["jump"].get("previousMs", 0) > 80
        ):
            issues.append("采样间隔过长，请复测最大位移处")
        else:
            issues.append("相邻帧疑似跳变，核对 jump 和 spikes。前段终点须等于后段起点。"
                          "对比时间点两侧实际坐标，若坐标突变优先修复位置函数，不要改检测阈值或无关样式")
    elif record.get("localJump"):
        issues.append("检测到局部速度突增，核对 localJump 前后坐标。连续运动应使用连续缓动函数，避免在中段直接切换线性和缓动值")
    return issues


def bar_findings(lengths: list[float], values: list[float]) -> list[str]:
    """Compare measured lengths on a shared zero-based axis, allowing pixel rounding."""
    if len(values) < 2 or len(values) != len(lengths):
        return ["请为每个数值选择一根实际色条，顺序与数值一致，排除背景轨道"]
    if any(not math.isfinite(x) or x < 0 for x in values + lengths) or min(max(lengths), max(values)) <= 0:
        return ["未取得可比较的非负数值和可见条长，复查取样位置与选择器"]
    expected = [round(v / max(values) * max(lengths), 2) for v in values]
    if any(abs(a - b) > max(2, max(lengths) * .01) for a, b in zip(lengths, expected)):
        return [f"条长比例与数值不符。以最长条为基准，应约为 {expected} 像素。核对顺序并统一换算比例"]
    return []


def axis_findings(axis: dict, origins: list[float], lengths: list[float], values: list[float]) -> list[str]:
    """Check the rendered span from 0% to 100% when explicitly selected."""
    size = axis["size"]
    if size <= 0 or not (len(origins) == len(lengths) == len(values)):
        return ["无法核对百分比坐标轴，请核对轴和色条选择器"]
    tolerance = max(2, size * .01)
    issues = []
    if any(abs(origin - axis["zero"]) > tolerance for origin in origins):
        issues.append("色条起点偏离零刻度。按画面绝对坐标对齐，计入父容器偏移")
    if any(abs(length - size * value / 100) > tolerance for length, value in zip(lengths, values)):
        issues.append("条长与刻度不符，请按实际 0% 至 100% 的像素距离统一换算")
    return issues


def track_findings(tracks: list[dict], origins: list[float], lengths: list[float],
                   values: list[float], axis: dict | None) -> list[str]:
    """A selected background represents the full range, even behind the fill."""
    if not tracks or not (len(tracks) == len(origins) == len(lengths) == len(values)):
        return ["背景轨道与色条数量不同。核对选择器与顺序"]
    span = axis or tracks[0]
    tolerance = max(2, span["size"] * .01)
    issues = []
    if any(abs(track["zero"] - start) > tolerance for track, start in zip(tracks, origins)):
        issues.append("背景轨道与色条起点错位。检查嵌套容器是否重复计算偏移")
    if any(track["size"] <= 0 or abs(track["size"] - span["size"]) > tolerance for track in tracks):
        issues.append("背景轨道长度与全量程不符")
    if not axis:
        issues.extend(axis_findings(span, origins, lengths, values))
    return issues


async def observe_bars(page, args, errors):
    """Read rendered geometry after a single exposed timeline reaches the hold frame."""
    result = await page.evaluate("""async ({selector, seconds, vertical, axis, backgrounds}) => {
        if (window.hyperframesReady) await window.hyperframesReady;
        const tracks = Object.values(window.__timelines || {});
        let at = seconds, method = 'elapsed', pausedBeforeSeek;
        if (tracks.length === 1 && typeof tracks[0]?.seek === 'function') {
            const timeline = tracks[0];
            at ??= Math.max(0, timeline.duration() - 0.05);
            if (typeof timeline.paused === 'function') pausedBeforeSeek = timeline.paused();
            if (typeof window.seekHyperframes === 'function') {
                method = 'seekHyperframes';
                await window.seekHyperframes(at);
            } else {
                method = 'timeline.seek';
                timeline.pause().seek(at, false);
            }
        } else if (at !== null) {
            await new Promise(resolve => setTimeout(resolve, at * 1000));
        } else throw Error('Specify --at SECONDS for self-playing charts without a single timeline');
        await document.fonts.ready;
        await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
        const bars = Array.from(document.querySelectorAll(selector));
        const span = el => {
            const r = el.getBoundingClientRect();
            return vertical ? {zero:r.bottom, size:r.height} : {zero:r.left, size:r.width};
        };
        const fills = bars.slice(0, 64).map(span);
        const data = {at, method, pausedBeforeSeek, count:bars.length, lengths:fills.map(b=>+b.size.toFixed(2))};
        if (axis || backgrounds) data.origins = fills.map(b=>b.zero);
        if (backgrounds) {
            data.tracks = Array.from(document.querySelectorAll(backgrounds)).slice(0, 65).map(span);
        }
        if (axis) {
            const axes = document.querySelectorAll(axis);
            if (axes.length !== 1) throw Error('Select exactly one 0% to 100% axis');
            data.axis = span(axes[0]);
        }
        return data;
    }""", {"selector": args.bars, "seconds": args.at, "vertical": args.vertical,
          "axis": args.axis, "backgrounds": args.tracks})
    issues = bar_findings(result["lengths"], args.values) if result["count"] <= 64 else ["匹配项过多，缩小选择范围"]
    if result["method"] != "elapsed":
        result["note"] = "已主动跳转取样，未验证直接打开源文件能否自动播放。请按实际导出方式说明如何预览。"
    if result["lengths"] and not any(result["lengths"]):
        issues.append("色条长度全为零，无法据此判断比例。若导出脚本另行绘制，请用相同入口取样并复核导出帧")
        return {**result, "values": args.values, "issues": errors + issues}
    if args.axis:
        issues.extend(axis_findings(result["axis"], result["origins"], result["lengths"], args.values))
    if args.tracks:
        issues.extend(track_findings(result["tracks"], result["origins"], result["lengths"],
                                     args.values, result.get("axis")))
    return {**result, "values": args.values, "issues": errors + issues}


# Observe the real DOM calls, including wrappers and dynamically built identifiers.
_LOOKUPS = r"""(() => {
  const missing = new Set();
  window.__motionMissing = missing;
  for (const method of ['getElementById', 'querySelector']) {
    const find = document[method];
    document[method] = function(arg) {
      const result = find.apply(this, arguments);
      if (this === document && result === null && typeof arg === 'string') {
        const selector = method === 'getElementById' ? '#' + arg : arg;
        if (missing.size >= 3) missing.delete(missing.values().next().value);
        missing.add(selector.slice(0, 100));
      }
      return result;
    };
  }
})()"""


async def missing_references(page, errors: list[str]) -> list[str]:
    """Report observed misses as context, never as proof of what caused an exception."""
    if not any("null" in error for error in errors):
        return []
    selectors = await page.evaluate("() => [...(window.__motionMissing || [])]")
    return [f"Lookup returned null: {selector}" for selector in selectors]


async def check_controls(page, args, sample: dict) -> dict:
    """Exercise real buttons after uninterrupted playback, then seek while paused."""
    slider = page.locator(args.slider)
    item = page.locator(args.target)
    await page.get_by_role("button", name=args.replay, exact=True).click()
    # A reset alone can leave the slider stuck between the endpoints.
    replayed = await slider.evaluate("""(s, end) => new Promise(resolve => {
        let previous = s.valueAsNumber;
        const start = performance.now();
        function measure(now) {
            const current = s.valueAsNumber;
            if (previous < current && current < end) return resolve(true);
            if (now - start > 2000) return resolve(false);
            previous = current;
            requestAnimationFrame(measure);
        }
        requestAnimationFrame(measure);
    })""", sample["end"])
    await page.get_by_role("button", name=args.pause, exact=True).click()
    await page.wait_for_timeout(60)
    held = await slider.input_value()
    await page.wait_for_timeout(200)
    paused = replayed and float(held) < sample["end"] and await slider.input_value() == held
    before = await item.bounding_box()
    await slider.evaluate("""s => {
        const low = Number(s.min || 0), span = Number(s.max || 100) - low;
        s.valueAsNumber = low + span * (s.valueAsNumber < low + span/2 ? .75 : .25);
        for (const type of ['input', 'change']) s.dispatchEvent(new Event(type, {bubbles: true}));
    }""")
    await page.wait_for_timeout(120)
    after = await item.bounding_box()
    moved = bool(before and after and math.hypot(before["x"] - after["x"], before["y"] - after["y"]) > 0.5)
    return {"replayed": replayed, "paused": paused, "seek_moved": moved and await slider.input_value() != held}


# Chromium can cancel a successful metadata range request. Check actual media
# readiness, probing lazy local sources off-DOM without touching page playback.
_CHECK_MEDIA = """async () => {
  const checks = new Map();
  for (const item of document.querySelectorAll('audio,video')) {
    const url = item.currentSrc || item.src;
    if (!url.startsWith('file:') || new URL(url).host || item.srcObject) continue;
    if (item.error) return ['Cannot decode media ' + url.slice(-135)];
    if (item.readyState < HTMLMediaElement.HAVE_FUTURE_DATA)
      checks.set(item.localName + ':' + url, [item.localName, url]);
  }
  function check([tag, url]) {
    return new Promise(resolve => {
      const probe = document.createElement(tag);
      const timer = setTimeout(() => finish('Media load timed out '), 5000);
      function finish(reason) {
        clearTimeout(timer);
        probe.oncanplay = probe.onerror = null;
        probe.removeAttribute('src');
        probe.load();
        resolve(reason && reason + url.slice(-135));
      }
      probe.oncanplay = () => finish('');
      probe.onerror = () => finish('Cannot decode media ');
      probe.preload = 'auto';
      probe.src = url;
    });
  }
  // Repeated clips share one check. Limit simultaneous decoders on long edits.
  const sources = [...checks.values()], issues = [];
  for (let i = 0; i < sources.length && issues.length < 3; i += 4) {
    const batch = await Promise.all(sources.slice(i, i + 4).map(check));
    issues.push(...batch.filter(Boolean));
  }
  return issues;
}"""


async def observe(browser, args, width):
    page = await browser.new_page(viewport={"width": width, "height": 844}, offline=True,
                                  service_workers="block", accept_downloads=False)
    errors = []

    def record_error(message: str) -> None:
        if len(errors) < 3 and message[:160] not in errors:
            errors.append(message[:160])

    def failed_request(request) -> None:
        if request.resource_type == "media" and request.failure == "net::ERR_ABORTED":
            return
        if request.url.startswith("file:"):
            record_error(f"Failed to load {request.url[-140:]}")

    page.on("requestfailed", failed_request)
    page.on("pageerror", lambda e: record_error(str(e)))
    page.on("console", lambda msg: record_error(msg.text) if msg.type == "error" else None)
    try:
        page.set_default_timeout(5000)
        await page.add_init_script(_LOOKUPS)
        await page.goto(args.file.resolve().as_uri(), wait_until="domcontentloaded")
        await page.wait_for_load_state("load")
        await page.evaluate("() => document.fonts.ready.then(() => true)")
        for issue in await page.evaluate(_CHECK_MEDIA):
            record_error(issue)
        if not args.target and not args.bars:
            return {"width": width, "source": str(args.file), "check": "offline_load",
                    "issues": errors + await missing_references(page, errors)}
        if errors:
            return {"width": width, "issues": errors + await missing_references(page, errors)}
        if args.bars:
            report = await observe_bars(page, args, errors)
            report["issues"].extend(await missing_references(page, errors))
            return report
        options = {"target": args.target, "slider": args.slider, "timeout": args.timeout * 1000, "sweep": args.sweep}
        if args.stage:
            options.update(stage=args.stage, phases=args.phase)
        if args.sweep:
            sample = await page.evaluate(_OBSERVE, options)
        else:
            button = page.get_by_role("button", name=args.play, exact=True)
            await button.wait_for()
            sample, _ = await asyncio.gather(page.evaluate(_OBSERVE, options), button.click())
        if args.pause:
            sample["controls"] = await check_controls(page, args, sample)
            errors.extend(f"Control failed: {key}" for key, ok in sample["controls"].items() if not ok)
        issues = errors + await missing_references(page, errors) + findings(sample, args.expected_range)
        return {"width": width, **sample, "issues": issues}
    except Exception:
        if not errors:
            raise
        return {"width": width, "issues": errors + await missing_references(page, errors)}
    finally:
        await page.close()


async def run(args):
    from playwright.async_api import async_playwright

    async with async_playwright() as playwright:
        chromium = os.getenv("BOX_AGENT_PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH") or None
        browser = await playwright.chromium.launch(executable_path=chromium)
        try:
            if not args.target:
                return [await observe(browser, args, 1280)]
            return await asyncio.gather(*(observe(browser, args, width) for width in (1200, 390)))
        finally:
            await browser.close()


def motion_windows(expected, duration, rate, frames):
    """Sample each requested shot independently. An exclusive end avoids the next cut."""
    if len(expected) > 32:
        raise ValueError("use at most 32 motion windows per check")
    windows = []
    for start, end in expected or [(0, duration)]:
        if not 0 <= start < end <= duration + 1e-6:
            raise ValueError("motion windows require 0 <= start < end <= video duration")
        first = math.ceil(start * rate - 1e-6)
        stop = min(frames, math.ceil(end * rate - 1e-6)) if expected else frames
        if expected and stop - first < 2:
            raise ValueError("motion window must include at least two frames")
        # Include a consecutive pair as well as evenly spaced frames, so a
        # periodic action is less likely to land on the same pose at every sample.
        indices = {first + round((stop - first - 1) * i / 11) for i in range(12)}
        indices.add(min(first + 1, stop - 1))
        windows.append((start, end, sorted(indices)))
    return windows


def distinct_views(images):
    """Count distinct sampled views, not subject movement or its cause."""
    views = []
    for image in images:
        # A small moving object can change a local patch while the global mean stays flat.
        if all(sum(abs(x - y) > 8 for x, y in zip(image, view)) >= 12 for view in views):
            views.append(image)
            if len(views) == 3:
                break
    return len(views)


_AUDIO_HZ = 8000


def _audio_samples(file, start, length):
    """Keep the track timestamp relative to the seek point, including delayed audio."""
    import subprocess
    import numpy as np

    raw = subprocess.run([
        os.getenv("HYPERFRAMES_FFMPEG_PATH") or "ffmpeg", "-nostdin", "-v", "error", "-xerror",
        "-ss", f"{start:.6f}", "-i", str(file), "-map", "0:a:0", "-t", str(length),
        "-af", f"aresample={_AUDIO_HZ}:first_pts=0:cutoff=0.65", "-ac", "1", "-f", "f32le", "pipe:1",
    ], capture_output=True, check=True, timeout=10).stdout
    return np.frombuffer(raw, dtype="<f4")


def _audio_scores(actual, excerpt):
    """Normalise each possible offset separately to tolerate gain and AAC changes."""
    import numpy as np

    sums = np.cumsum(np.r_[0., actual ** 2], dtype=float)
    energies = sums[len(excerpt):] - sums[:-len(excerpt)]
    floor = len(excerpt) * 1e-8
    return np.correlate(actual, excerpt, "valid") / np.sqrt(
        max(np.dot(excerpt, excerpt), floor) * np.maximum(energies, floor)
    )


def audio_cue(source, stem, when, duration, rate, video_start):
    """Look for a distinct attack near the event on an isolated full-length stem."""
    report = {"time": when, "stem": str(stem), "status": "inconclusive",
              "onset_s": None, "export_onset_s": None, "offset_ms": None, "correlation": None}
    if stem.samefile(source):
        return {**report, "reason": "source and reference are the same file"}
    try:
        import numpy as np
    except ModuleNotFoundError as exc:
        if exc.name != "numpy":
            raise
        return {**report, "reason": "NumPy unavailable"}

    start = max(0., when - .5)
    length = min(when + .5, duration) - start
    reference = _audio_samples(stem.resolve(), start, length)
    # A 10 ms block must rise at least 10 dB above the preceding 50 ms.
    # Ignore faint resampling pre-ringing immediately before a strong attack.
    # A sustained tone, silence or multiple separate attacks give no reliable onset.
    block = _AUDIO_HZ // 100
    power = np.mean(reference[:len(reference) // block * block].reshape(-1, block) ** 2, axis=1)
    attacks = [i for i in range(5, len(power)) if abs(start + i / 100 - when) <= .1
               and power[i] > max(1e-7, 10 * np.median(power[i - 5:i]), .01 * power[i:i + 3].max())]
    if not attacks or attacks[-1] - attacks[0] > 3:
        return {**report, "reason": "no distinct stem attack near requested time"}
    report["onset_s"] = round(start + attacks[0] / 100, 4)
    left = (attacks[0] - 4) * block
    excerpt = reference[left:left + 14 * block]
    actual = _audio_samples(source, start + video_start, length)
    if len(excerpt) < 8 * block or len(actual) < len(excerpt) + 2 * block:
        return {**report, "reason": "insufficient audio near cue"}
    scores = _audio_scores(actual, excerpt)
    if not np.isfinite(scores).all():
        return {**report, "reason": "non-finite audio near cue"}
    best = int(scores.argmax())
    others = scores[np.abs(np.arange(scores.size) - best) > block // 2]
    report["correlation"] = round(float(scores[best]), 4)
    # The soundtrack can contain other stems. Never fail the export on a cue estimate.
    if scores[best] < .65 or scores[best] - others.max() < .04:
        return {**report, "reason": "weak or ambiguous match in exported audio"}
    offset = best - left
    report.update(status="shifted" if abs(offset) > _AUDIO_HZ / rate + .5 else "matched",
                  offset_ms=offset * 1000 / _AUDIO_HZ,
                  export_onset_s=round(report["onset_s"] + offset / _AUDIO_HZ, 4))
    return report


def audio_alignment(source: str, mix: Path, duration: float, rate: float, video_start: float) -> dict:
    """Compare the exported track with a finished mix, not sound cues with visual events."""

    report = {"status": "inconclusive", "offset_ms": None, "correlation": None,
              "matched_windows": 0, "sampled_windows": 0}
    if mix.samefile(source):
        return {**report, "reason": "source and reference are the same file"}
    try:
        import numpy as np
    except ModuleNotFoundError as exc:
        if exc.name != "numpy":
            raise
        return {**report, "reason": "NumPy unavailable; use the managed Python for audio comparison"}

    hz = _AUDIO_HZ
    count = min(3, max(1, int(duration)))
    length = min(duration / count, 1.5)

    # Compare a fixed central excerpt against all shifts up to ±375 ms.
    matches = []
    for start in np.linspace(0, duration - length, count):
        reference = _audio_samples(mix.resolve(), start, length)
        actual = _audio_samples(source, start + video_start, length)
        n = min(reference.size, actual.size)
        if n < max(hz // 4, length * hz * .9):
            continue
        margin = n // 4
        excerpt = reference[margin:n - margin]
        energy = np.dot(excerpt, excerpt)
        if energy < len(excerpt) * 1e-8:
            continue
        scores = _audio_scores(actual[:n], excerpt)
        best = int(scores.argmax())
        # Reject unrelated signals and ambiguous peaks (e.g. a sustained tone).
        others = scores[np.abs(np.arange(scores.size) - best) > hz * .003]
        if scores[best] >= .8 and scores[best] - others.max() >= .05:
            matches.append((best - margin, float(scores[best])))

    report.update(matched_windows=len(matches), sampled_windows=count)
    if len(matches) < min(2, count):
        return report
    offsets, scores = zip(*matches)
    # Positive offsets mean the exported sound arrives later. Allow sample rounding.
    shifted = [abs(offset) > hz / rate + .5 for offset in offsets]
    if max(offsets) - min(offsets) > hz * .002 or any(shifted) != all(shifted):
        return report
    return {**report, "status": "shifted" if all(shifted) else "aligned",
            "offset_ms": float(np.median(offsets)) * 1000 / hz, "correlation": round(min(scores), 4)}


def frame_times(source):
    """Presentation time of every decoded frame, relative to the first one."""
    import subprocess

    raw = subprocess.run([
        os.getenv("HYPERFRAMES_FFPROBE_PATH") or "ffprobe", "-v", "error", "-select_streams", "v:0",
        "-show_entries", "frame=best_effort_timestamp_time", "-of", "json", source,
    ], capture_output=True, check=True, timeout=90).stdout
    times = [float(f.get("best_effort_timestamp_time", "nan")) for f in json.loads(raw).get("frames", [])]
    if not times or any(not math.isfinite(t) for t in times):
        raise ValueError("could not read frame times of a variable-frame-rate video")
    return [t - times[0] for t in times]


def label_contact(png, samples, columns, rows, seconds, details=()):
    """Label event samples without covering pixels or decoding the movie again."""
    import io
    try:
        from PIL import Image, ImageDraw
    except ModuleNotFoundError as exc:
        if details:
            raise ValueError("--detail-frame requires Pillow") from exc
        if exc.name != "PIL":
            raise
        return png  # Standalone checker: the JSON still identifies every cell.

    with Image.open(io.BytesIO(png)) as sheet:
        w, h = sheet.width // columns, sheet.height // rows
        bottom = sheet.height + 22 * rows
        crops = [(frame, Image.open(io.BytesIO(data))) for frame, data in details]
        height = max((im.height + 22 for _, im in crops), default=0)
        result = Image.new("RGB", (sheet.width, bottom + height), "#13181e")
        draw = ImageDraw.Draw(result)
        for i, frame in enumerate(samples):
            x, y = i % columns * w, i // columns * h
            top = i // columns * (h + 22)
            result.paste(sheet.crop((x, y, x + w, y + h)), (x, top))
            label = f"#{frame}   {seconds[i]:.3f} s"
            draw.text((x + 6, top + h + 4), label, fill="#e2ebf1")
        for i, (frame, im) in enumerate(crops):
            width = sheet.width // len(crops)
            result.paste(im, (i * width + (width - im.width) // 2, bottom + (height - 22 - im.height) // 2))
            draw.text((i * width + 6, bottom + height - 18), f"DETAIL  #{frame}", fill="#ffcc55")
        buffer = io.BytesIO()
        result.save(buffer, "PNG")
        return buffer.getvalue()


def inspect_video(path: Path, args) -> dict:
    """Read the final encoded stream and decode a contact sheet for visual review."""
    from bisect import bisect_left, bisect_right
    from fractions import Fraction
    import hashlib
    import subprocess
    from tempfile import TemporaryDirectory

    source = str(path.resolve())
    probe = subprocess.run([
        os.getenv("HYPERFRAMES_FFPROBE_PATH") or "ffprobe", "-v", "error", "-of", "json",
        "-show_entries", "stream=codec_type,codec_name,width,height,avg_frame_rate,r_frame_rate,duration,"
                         "nb_frames,start_time,pix_fmt,sample_rate,channels:format=duration,start_time",
        source,
    ], capture_output=True, check=True, timeout=20)
    info = json.loads(probe.stdout)
    stream = next(s for s in info["streams"] if s["codec_type"] == "video")
    rate = float(Fraction(stream["avg_frame_rate"]))
    duration = float(stream.get("duration") or info["format"]["duration"])
    size = [stream["width"], stream["height"]]
    audio_stream = next((s for s in info["streams"] if s["codec_type"] == "audio"), None)
    audio = audio_stream is not None
    # Record only requested checks. Frame differences cannot establish visual intent.
    issues, passed, review_needed = [], [], ["visual_motion"]
    if audio:
        review_needed.extend(["listening", "audio_sync"])

    def check(label, matches, error):
        if matches:
            passed.append(label)
        else:
            issues.append(error)

    if args.size:
        check("size", args.size == size, "unexpected frame size")
    if args.duration:
        check("duration", abs(args.duration - duration) <= 1 / rate, "unexpected duration")
    if args.fps:
        check("fps", abs(args.fps - rate) <= 0.01, "unexpected frame rate")
    if args.codec:
        check("codec", args.codec == stream["codec_name"], "unexpected codec")
    if args.silent:
        check("no_audio_track", not audio, "unexpected audio track")

    frames = max(1, int(stream.get("nb_frames") or round(duration * rate)))
    windows = motion_windows(args.expect_motion, duration, rate, frames)
    count = getattr(args, "contact_samples", None) or 5
    cues = dict.fromkeys((float(t), Path(stem)) for t, stem in getattr(args, "audio_cue", []))
    review = set(args.review_at).union(t for t, _ in cues)
    if max(len(args.review_at), len(cues), len(review)) > 12 or any(not 0 <= t <= duration for t in review):
        raise ValueError("choose at most 12 review times within the video")
    for _, stem in cues:
        if not stem.is_file():
            raise ValueError(f"missing audio cue stem: {stem}")
    # Frame index / average fps is not a timestamp for variable-frame-rate video.
    variable = stream["avg_frame_rate"] != stream.get("r_frame_rate")
    details = getattr(args, "detail_frame", [])
    times = frame_times(source) if variable and (review or count > 5 or args.expect_motion or details) else None
    total = len(times) if times else frames
    if len(details) > 3 or len({d[0] for d in details}) != len(details):
        raise ValueError("--detail-frame allows at most three distinct frames")
    for n, x, y, w, h in details:
        if not 0 <= n < total or min(x, y) < 0 or min(w, h) < 1 or x+w > size[0] or y+h > size[1]:
            raise ValueError("--detail-frame expects a frame and region inside the video")
    samples = {round((total - 1) * i / (count - 1)) for i in range(count)}
    for t in review:
        # Use the frame on screen at t. A long hold keeps showing its first frame.
        center = max(0, bisect_right(times, t + 1e-4) - 1) if times else min(frames - 1, round(t * rate))
        samples.update(range(max(0, center - 1), min(total, center + 2)))
    # Adjacent cue frames can miss the approach and outcome. Fill uncovered
    # thirds on the same sheet, leaving explicit review and uniform samples intact.
    if args.expect_motion:
        limit = min(48, len(samples) + 12)
        for start, end, _ in windows:
            edges = [start + (end - start) * i / 3 for i in range(4)]
            bounds = [bisect_left(times, t - 1e-6) if times else min(total, math.ceil(t * rate - 1e-6))
                      for t in edges]
            for lo, hi in zip(bounds, bounds[1:]):
                if len(samples) >= limit:
                    break
                if hi > lo and not any(lo <= n < hi for n in samples):
                    samples.add((lo + hi) // 2)
    samples = sorted(samples)
    if args.require_change and not args.expect_motion and not variable:
        # A brief action at a marked frame can fall between the uniform samples.
        start, end, shot = windows[0]
        windows[0] = (start, end, sorted(set(shot).union(samples)))
    seconds = [times[n] if times else n / rate for n in samples]
    columns = len(samples) if len(samples) <= 5 else math.ceil(math.sqrt(len(samples)))
    rows = math.ceil(len(samples) / columns)
    extra = {"contact_frames": samples, "contact_columns": columns, "bytes": path.stat().st_size,
             "pix_fmt": stream.get("pix_fmt"), "frames": frames if stream.get("nb_frames") else None}
    if times:
        extra["contact_times"] = [round(t, 3) for t in seconds]
    if audio_stream:
        extra["audio_stream"] = {k: audio_stream.get(k) for k in ("codec_name", "sample_rate", "channels")}
    mix = getattr(args, "reference_mix", None)
    if mix and not mix.is_file():
        raise ValueError(f"missing reference mix: {mix}")
    if args.require_audio or mix or cues:
        if not audio:
            issues.append("missing required audio track")
        else:
            # Check the actual player-facing track. A stream header alone can
            # describe an empty or corrupt payload. No PCM is buffered here.
            decoded = subprocess.run([
                os.getenv("HYPERFRAMES_FFMPEG_PATH") or "ffmpeg", "-v", "error", "-xerror",
                "-abort_on", "empty_output", "-i", source, "-map", "0:a:0", "-f", "null", "-",
            ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=90)
            check("audio_decode", not decoded.returncode, "could not decode required audio track")
            if not decoded.returncode and (mix or cues):
                video_start = max(0., float(stream.get("start_time", 0)) - float(info["format"].get("start_time", 0)))
                if mix:
                    alignment = audio_alignment(source, mix, duration, rate, video_start)
                    extra["audio_alignment"] = alignment
                    if alignment["status"] == "aligned":
                        passed.append("mix_alignment")
                    elif alignment["status"] != "shifted":
                        review_needed.append("mix_alignment")
                    if alignment["status"] == "shifted":
                        issues.append("exported audio offset from reference mix exceeds one frame "
                                      f"({alignment['offset_ms']:+g} ms)")
                if cues:
                    extra["audio_cues"] = [audio_cue(source, stem, t, duration, rate, video_start)
                                           for t, stem in cues]
                    for i, cue in enumerate(extra["audio_cues"]):
                        (passed if cue["status"] == "matched" else review_needed).append(f"audio_cues[{i}]")
    if args.steady_region:
        # Only test a region the author declares invariant. Sample every frame
        # at three bytes per frame so a brief cast between contact frames is visible.
        x, y, w, h = args.steady_region
        if min(x, y) < 0 or min(w, h) < 1 or x + w > size[0] or y + h > size[1]:
            raise ValueError("steady region is outside the video")
        raw = subprocess.run([
            os.getenv("HYPERFRAMES_FFMPEG_PATH") or "ffmpeg", "-v", "error", "-xerror", "-i", source,
            "-map", "0:v:0", "-vf", f"crop={w}:{h}:{x}:{y}:exact=1,scale=1:1:flags=area",
            "-vsync", "0", "-pix_fmt", "rgb24", "-f", "rawvideo", "pipe:1",
        ], capture_output=True, check=True, timeout=90).stdout
        if len(raw) < 6 or len(raw) % 3:
            raise ValueError("steady-region check requires at least two decoded frames")

        def change(i):
            return sum(abs(raw[k] - raw[k - 3]) for k in range(i, i + 3)) / 3

        peak = max(range(3, len(raw), 3), key=change)
        extra["steady_region"] = {"frames": len(raw) // 3, "frame": peak // 3,
                                  "peak_rgb_delta": round(change(peak), 2)}
        check("steady_region", change(peak) <= 3, f"colour shift in declared steady region at frame {peak // 3}")

    select = "+".join(f"eq(n,{n})" for n in samples)
    # Share the contact sheet's decode. Normalize variable frame times on the probe
    # branch only, keeping the contact sheet tied to the original decoded frames.
    indices = sorted({n for _, _, shot in windows for n in shot})
    # Limit expression depth even for a long list of short shots (FFmpeg 8).
    terms = [f"eq(n,{n})" for n in indices]
    probe_select = "+".join("(" + "+".join(terms[i:i + 24]) + ")" for i in range(0, len(terms), 24))
    clock = f"setpts=PTS-STARTPTS,fps={rate}," if variable else ""
    branches = "".join(f"[roi{i}]" for i in range(len(details)))
    graph = (f"[0:v:0]split={2+len(details)}[view][probe]{branches};[view]select='{select}',scale=320:-2:flags=bicubic,"
             f"tile={columns}x{rows}:nb_frames={len(samples)}[sheet];"
             f"[probe]{clock}select='{probe_select}',scale=96:54:flags=area[thumbs]")
    with TemporaryDirectory() as tmp:
        thumbs = Path(tmp) / "samples.rgb"
        outputs, crops = [], []
        for i, (n, x, y, w, h) in enumerate(details):
            # Select before cropping. Keep the texture from the decoded movie, not the thumbnail.
            scale = min((columns * 320 // len(details) - 8) / w, 260 / h)
            dw, dh = max(1, round(w * scale)), max(1, round(h * scale))
            graph += (f";[roi{i}]select='eq(n,{n})',format=rgb24,crop={w}:{h}:{x}:{y},"
                      f"scale={dw}:{dh}:flags=bicubic[detail{i}]")
            file = Path(tmp) / f"detail{i}.png"
            crops.append((n, file))
            outputs.extend(["-map", f"[detail{i}]", "-frames:v", "1", "-f", "image2pipe", "-vcodec", "png", str(file)])
        sheet = subprocess.run([
            os.getenv("HYPERFRAMES_FFMPEG_PATH") or "ffmpeg", "-v", "error", "-xerror", "-i", source,
            "-filter_complex", graph, "-map", "[sheet]", "-frames:v", "1", "-f", "image2pipe",
            "-vcodec", "png", "pipe:1", "-map", "[thumbs]", "-vsync", "0", "-pix_fmt", "rgb24",
            "-frames:v", str(len(indices)), "-f", "rawvideo", str(thumbs), *outputs,
        ], capture_output=True, check=True, timeout=90)
        data = thumbs.read_bytes()
        crops = [(n, file.read_bytes()) for n, file in crops]
    if not sheet.stdout:
        raise ValueError("no video frames decoded")
    stride = 96 * 54 * 3
    extra["motion_basis"] = "sampled_frame_difference"
    extra["motion"] = []
    if len(data) != stride * len(indices):
        if args.expect_motion or args.require_change:
            issues.append("incomplete motion samples")
        else:
            extra["warnings"] = ["incomplete motion samples"]
    else:
        images = {n: data[i * stride:(i + 1) * stride] for i, n in enumerate(indices)}
        for start, end, shot in windows:
            views = distinct_views(images[n] for n in shot)
            moving = views == 3 or len(shot) == views == 2
            extra["motion"].append({"start": start, "end": end, "samples": len(shot), "moving": moving})
            if not moving:
                if args.expect_motion:
                    issues.append(f"insufficient visible motion in [{start:g}, {end:g}) seconds")
                elif args.require_change and views == 1:
                    issues.append("no visible change across video samples; verify the animation or intended hold")
                else:
                    extra["warnings"] = ["little visible change across video samples; verify any intentional hold"]
    png = sheet.stdout
    if review or count > 5 or args.expect_motion or details:
        png = label_contact(png, samples, columns, rows, seconds, crops)
    if details:
        extra["detail_frames"] = details
    with args.contact.open("xb") as output:
        output.write(png)
    extra["contact_id"] = hashlib.sha256(png).hexdigest()
    if extra["motion"] and all(window["moving"] for window in extra["motion"]):
        passed.append("sampled_frame_difference")
    if extra.get("warnings"):
        review_needed.append("warnings")
    extra["verification"] = {"passed": passed, "failed": issues, "needs_review": review_needed}
    return {"codec": stream["codec_name"], "size": size, "fps": rate, "duration": duration, "audio": audio,
            "contact": str(args.contact), "visual_review": "required", "issues": issues, **extra}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("file", type=Path)
    mode = parser.add_mutually_exclusive_group()
    parser.add_argument("--video", type=Path, help="Check an exported movie alongside the HTML source")
    parser.add_argument("--contact", type=Path, help="Decode a new PNG contact sheet for visual inspection")
    parser.add_argument("--contact-samples", type=int, metavar="N",
                        help="Grid of 5-48 evenly spaced frames (default 5), plus event neighbours")
    parser.add_argument("--detail-frame", type=int, nargs=5, action="append", default=[],
                        metavar=("FRAME", "X", "Y", "W", "H"), help="Show a crop from up to three distinct movie frames")
    parser.add_argument("--duration", type=float, help="Expected duration in seconds")
    parser.add_argument("--fps", type=float)
    parser.add_argument("--size", type=int, nargs=2, metavar=("WIDTH", "HEIGHT"))
    parser.add_argument("--codec")
    parser.add_argument("--steady-region", type=int, nargs=4, metavar=("X", "Y", "W", "H"),
                        help="Check a fixed patch for adjacent-frame mean RGB shifts above 3/255")
    parser.add_argument("--expect-motion", type=float, nargs=2, action="append", default=[],
                        metavar=("START", "END"), help="Require visible change in a shot [start,end) in seconds; repeat per shot")
    parser.add_argument("--require-change", action="store_true", help="Flag a video with no visible change across samples")
    parser.add_argument("--review-at", type=float, action="append", default=[], metavar="SECONDS",
                        help="Add a frame and its neighbours to the contact sheet; repeat up to 12 times")
    audio = parser.add_mutually_exclusive_group()
    audio.add_argument("--silent", action="store_true", help="Require no audio stream")
    audio.add_argument("--require-audio", action="store_true", help="Require a decodable audio track")
    parser.add_argument("--reference-mix", type=Path,
                        help="Compare audio timing with a finished mix. Positive ms = exported audio later. "
                             "Does not check visual cues.")
    parser.add_argument("--audio-cue", nargs=2, action="append", default=[], metavar=("SECONDS", "STEM"),
                        help="Compare a transient on a full-length isolated stem to exported audio and "
                             "include adjacent frames for visual review. Up to 12 cues and review times.")
    mode.add_argument("--target", help="CSS selector for the moving element")
    mode.add_argument("--bars", help="CSS selector for proportional bars in data order")
    parser.add_argument("--values", nargs="+", type=float, help="Expected non-negative values in DOM order")
    parser.add_argument("--axis", help="Selector for the exact 0%% to 100%% axis span of a bar chart")
    parser.add_argument("--tracks", help="Selector for each full 0%% to 100%% background in bar order")
    parser.add_argument("--sweep", action="store_true", help="Quick slider diagnostic only, not real playback")
    parser.add_argument("--vertical", action="store_true", help="Measure heights instead of widths")
    parser.add_argument("--at", type=float, help="Chart sample time in seconds")
    parser.add_argument("--slider", default='input[type="range"]')
    parser.add_argument("--stage", help="Selector for the current stage text")
    parser.add_argument("--phase", nargs=2, action="append", metavar=("START", "LABEL"),
                        help="Expected stage start in slider units and text, repeat in order")
    parser.add_argument("--play", default="播放", help="Accessible name of the play button")
    parser.add_argument("--pause", help="Check pause and seeking after replay")
    parser.add_argument("--replay", help="Accessible name of the replay button")
    parser.add_argument("--range", nargs=2, type=float, dest="expected_range", metavar=("MIN", "MAX"))
    parser.add_argument("--timeout", default=30, type=int, choices=range(2, 121), metavar="SECONDS")
    args = parser.parse_args()
    html = args.target or args.bars or args.video
    if (args.pause or args.replay) and (not args.pause or not args.replay or not args.target or args.sweep):
        parser.error("provide both --pause and --replay with --target and real playback")
    if not html and not args.contact:
        parser.error("choose --target, --bars or --contact")
    if args.video and args.file.suffix.lower() not in {".html", ".htm"}:
        parser.error("use an HTML source with --video, or supply only the movie and --contact")
    if args.contact and (args.contact.suffix.lower() != ".png" or args.contact.exists()):
        parser.error("choose an unused .png path for --contact")
    if html and bool(args.video) != bool(args.contact):
        parser.error("use --video with --contact when checking both source and movie")
    if args.contact_samples is not None and not 5 <= args.contact_samples <= 48:
        parser.error("--contact-samples must be between 5 and 48")
    if not args.contact and any((args.contact_samples, args.duration, args.fps, args.size, args.codec, args.silent,
                                 args.steady_region, args.expect_motion, args.require_change, args.review_at, args.require_audio,
                                 args.reference_mix, args.audio_cue, args.detail_frame)):
        parser.error("movie checks require --contact")
    if args.reference_mix and args.silent:
        parser.error("--reference-mix cannot be combined with --silent")
    if args.audio_cue and args.silent:
        parser.error("--audio-cue cannot be combined with --silent")
    if (args.sweep and not args.target) or ((args.axis or args.tracks) and not args.bars):
        parser.error("--sweep requires --target. Use --axis and --tracks only with --bars.")
    if args.stage is not None or args.phase:
        if not args.target or not args.stage or not args.phase or len(args.phase) > 32:
            parser.error("Use --stage with --target and 1 to 32 --phase START LABEL pairs")
        try:
            args.phase = [(float(start), label.strip()) for start, label in args.phase]
        except ValueError:
            parser.error("Each --phase needs a numeric start")
        if any(not math.isfinite(start) or not label for start, label in args.phase):
            parser.error("Each --phase needs a finite start and non-empty text")
    if args.bars and (not args.values or not 2 <= len(args.values) <= 64):
        parser.error("--bars requires between 2 and 64 --values")
    if args.at is not None and not 0 <= args.at <= args.timeout:
        parser.error("--at must be between zero and --timeout")
    try:
        results = asyncio.run(asyncio.wait_for(run(args), args.timeout + 15)) if html else []
        if args.contact:
            results.append(inspect_video(args.video or args.file, args))
    except Exception as exc:
        print(json.dumps({"unverified": type(exc).__name__, "reason": str(exc)[:240]}, ensure_ascii=False))
        return 2
    print(json.dumps(results, ensure_ascii=False))
    return int(any(row["issues"] for row in results))


if __name__ == "__main__":
    raise SystemExit(main())
