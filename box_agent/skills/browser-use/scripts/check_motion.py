"""Inspect the movement or proportional bars of a local HTML animation."""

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


async def observe(browser, args, width):
    page = await browser.new_page(viewport={"width": width, "height": 844}, offline=True,
                                  service_workers="block", accept_downloads=False)
    errors = []

    def record_error(message: str) -> None:
        if len(errors) < 3 and message[:160] not in errors:
            errors.append(message[:160])

    def failed_request(request) -> None:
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


def inspect_video(path: Path, args) -> dict:
    """Read the final encoded stream and decode a contact sheet for visual review."""
    from fractions import Fraction
    import subprocess

    source = str(path.resolve())
    probe = subprocess.run([
        os.getenv("HYPERFRAMES_FFPROBE_PATH") or "ffprobe", "-v", "error", "-of", "json",
        "-show_entries", "stream=codec_type,codec_name,width,height,avg_frame_rate,duration,nb_frames:format=duration",
        source,
    ], capture_output=True, check=True, timeout=20)
    info = json.loads(probe.stdout)
    stream = next(s for s in info["streams"] if s["codec_type"] == "video")
    rate = float(Fraction(stream["avg_frame_rate"]))
    duration = float(stream.get("duration") or info["format"]["duration"])
    size = [stream["width"], stream["height"]]
    audio = any(s["codec_type"] == "audio" for s in info["streams"])
    issues = []
    if args.size and args.size != size:
        issues.append("unexpected frame size")
    if args.duration and abs(args.duration - duration) > 1 / rate:
        issues.append("unexpected duration")
    if args.fps and abs(args.fps - rate) > 0.01:
        issues.append("unexpected frame rate")
    if args.codec and args.codec != stream["codec_name"]:
        issues.append("unexpected codec")
    if args.silent and audio:
        issues.append("unexpected audio track")

    extra = {}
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
        if change(peak) > 3:
            issues.append(f"colour shift in declared steady region at frame {peak // 3}")

    frames = int(stream.get("nb_frames") or round(duration * rate))
    samples = sorted({round((frames - 1) * i / 4) for i in range(5)})
    select = "+".join(f"eq(n,{n})" for n in samples)
    sheet = subprocess.run([
        os.getenv("HYPERFRAMES_FFMPEG_PATH") or "ffmpeg", "-v", "error", "-xerror", "-i", source,
        "-map", "0:v:0", "-vf", f"select='{select}',scale=320:-2,tile={len(samples)}x1",
        "-frames:v", "1", "-f", "image2pipe", "-vcodec", "png", "pipe:1",
    ], capture_output=True, check=True, timeout=90)
    if not sheet.stdout:
        raise ValueError("no video frames decoded")
    with args.contact.open("xb") as output:
        output.write(sheet.stdout)
    return {"codec": stream["codec_name"], "size": size, "fps": rate, "duration": duration, "audio": audio,
            "contact": str(args.contact), "visual_review": "required", "issues": issues, **extra}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("file", type=Path)
    mode = parser.add_mutually_exclusive_group()
    parser.add_argument("--video", type=Path, help="Check an exported movie alongside the HTML source")
    parser.add_argument("--contact", type=Path, help="Decode a new PNG contact sheet for visual inspection")
    parser.add_argument("--duration", type=float, help="Expected duration in seconds")
    parser.add_argument("--fps", type=float)
    parser.add_argument("--size", type=int, nargs=2, metavar=("WIDTH", "HEIGHT"))
    parser.add_argument("--codec")
    parser.add_argument("--steady-region", type=int, nargs=4, metavar=("X", "Y", "W", "H"),
                        help="Check a fixed patch for adjacent-frame mean RGB shifts above 3/255")
    parser.add_argument("--silent", action="store_true", help="Require no audio stream")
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
    if not args.contact and any((args.duration, args.fps, args.size, args.codec, args.silent, args.steady_region)):
        parser.error("movie checks require --contact")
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
