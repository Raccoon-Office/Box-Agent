"""Inspect the movement or proportional bars of a local HTML animation."""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
from pathlib import Path

# Install the observer before the click. Keep the final frames after the slider
# reaches max (which can be rounded); never seek the slider or edit page state.
_OBSERVE = """
({target, slider, timeout}) => {
  const item = document.querySelector(target), bar = document.querySelector(slider);
  if (!item || !bar || bar.type !== 'range') throw Error('Missing target or range input');
  const scene = item.closest('svg');
  const start = performance.now(), end = Number(bar.max || 100);
  let prev, finish, frames = 0, distance = 0, maxMove = 0, jump, outside = 0;
  let firstOutside, invalidTransform;
  const first = bar.valueAsNumber;
  return new Promise(resolve => {
    let failed = false;
    const onError = () => { failed = true; };
    window.addEventListener('error', onError, {once:true});
    window.addEventListener('unhandledrejection', onError, {once:true});
    function frame(now) {
      const r = item.getBoundingClientRect(), box = scene?.getBoundingClientRect();
      const t = bar.valueAsNumber;
      const transform = item.getAttribute('transform') || '';
      if (!invalidTransform && /NaN|Infinity|undefined/.test(transform)) {
        invalidTransform = {time:t, value:transform.slice(0, 100)};
      }
      const pos = [t, +(r.x + r.width / 2).toFixed(2), +(r.y + r.height / 2).toFixed(2)];
      if (box && (r.left < box.left-1 || r.right > box.right+1 ||
                  r.top < box.top-1 || r.bottom > box.bottom+1)) {
        outside++;
        firstOutside ??= {pos, left:r.left-box.left, top:r.top-box.top,
                          right:box.right-r.right, bottom:box.bottom-r.bottom};
      }
      if (prev) {
        const move = Math.hypot(pos[1]-prev.pos[1], pos[2]-prev.pos[2]);
        distance += move;
        if (move > maxMove) {
          maxMove = move;
          jump = {from: prev.pos, to: pos, ms: Math.round(now - prev.now)};
        }
      }
      frames++;
      prev = {now, pos};
      if (t >= end && finish === undefined) finish = now;
      if (failed || now - finish >= 350 || now - start >= timeout) {
        window.removeEventListener('error', onError);
        window.removeEventListener('unhandledrejection', onError);
        resolve({frames, first, min:Number(bar.min || 0), last:t, end, distance:Math.round(distance),
                 maxMove:+maxMove.toFixed(2), jump, outside:scene ? outside : null,
                 firstOutside, invalidTransform, sceneWidth:box?.width ?? innerWidth});
      } else requestAnimationFrame(frame);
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
    largest = record["maxMove"]
    # Long paths can include several turns. Use typical frame movement instead
    # of a fraction of the entire distance, which can hide a discontinuity.
    mean_step = record["distance"] / max(1, record["frames"] - 1)
    if largest > max(16, record["sceneWidth"] * 0.035, 10 * mean_step):
        if record["jump"]["ms"] > 80:
            issues.append("采样间隔过长，请复测最大位移处")
        else:
            issues.append("相邻帧疑似跳变，核对 jump 处两侧插值、分段索引及终点")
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


async def observe_bars(page, args, errors):
    """Read rendered geometry after a single exposed timeline reaches the hold frame."""
    result = await page.evaluate("""async ({selector, seconds, vertical}) => {
        const tracks = Object.values(window.__timelines || {});
        let at = seconds;
        if (tracks.length === 1 && typeof tracks[0]?.seek === 'function') {
            at ??= Math.max(0, tracks[0].duration() - 0.05);
            tracks[0].pause().seek(at, false);
        } else if (at !== null) {
            await new Promise(resolve => setTimeout(resolve, at * 1000));
        } else throw Error('Specify --at SECONDS for self-playing charts without a single timeline');
        await document.fonts.ready;
        await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
        const bars = Array.from(document.querySelectorAll(selector));
        const lengths = bars.map(el => {
            const rect = el.getBoundingClientRect();
            return +(vertical ? rect.height : rect.width).toFixed(2);
        });
        return {at, count:bars.length, lengths:lengths.slice(0, 64)};
    }""", {"selector": args.bars, "seconds": args.at, "vertical": args.vertical})
    issues = bar_findings(result["lengths"], args.values) if result["count"] <= 64 else ["匹配项过多，缩小选择范围"]
    return {**result, "values": args.values, "issues": errors + issues}


async def observe(browser, args, width):
    page = await browser.new_page(viewport={"width": width, "height": 844}, offline=True,
                                  service_workers="block", accept_downloads=False)
    errors = []

    def record_error(message: str) -> None:
        if len(errors) < 3 and message[:160] not in errors:
            errors.append(message[:160])

    page.on("pageerror", lambda e: record_error(str(e)))
    page.on("console", lambda msg: record_error(msg.text) if msg.type == "error" else None)
    try:
        page.set_default_timeout(5000)
        await page.goto(args.file.resolve().as_uri(), wait_until="domcontentloaded")
        if errors:
            return {"width": width, "issues": errors}
        if args.bars:
            return await observe_bars(page, args, errors)
        button = page.get_by_role("button", name=args.play, exact=True)
        await button.wait_for()
        options = {"target": args.target, "slider": args.slider, "timeout": args.timeout * 1000}
        sample, _ = await asyncio.gather(page.evaluate(_OBSERVE, options), button.click())
        issues = errors + findings(sample, args.expected_range)
        return {"width": width, **sample, "issues": issues}
    finally:
        await page.close()


async def run(args):
    from playwright.async_api import async_playwright

    async with async_playwright() as playwright:
        chromium = os.getenv("BOX_AGENT_PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH") or None
        browser = await playwright.chromium.launch(executable_path=chromium)
        try:
            if args.bars:
                return [await observe(browser, args, 1280)]
            return await asyncio.gather(*(observe(browser, args, width) for width in (1200, 390)))
        finally:
            await browser.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("file", type=Path)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--target", help="CSS selector for the moving element")
    mode.add_argument("--bars", help="CSS selector for proportional bars in data order")
    parser.add_argument("--values", nargs="+", type=float, help="Expected non-negative values in DOM order")
    parser.add_argument("--vertical", action="store_true", help="Measure heights instead of widths")
    parser.add_argument("--at", type=float, help="Chart sample time in seconds")
    parser.add_argument("--slider", default='input[type="range"]')
    parser.add_argument("--play", default="播放", help="Accessible name of the play button")
    parser.add_argument("--range", nargs=2, type=float, dest="expected_range", metavar=("MIN", "MAX"))
    parser.add_argument("--timeout", default=30, type=int, choices=range(2, 121), metavar="SECONDS")
    args = parser.parse_args()
    if args.bars and (not args.values or not 2 <= len(args.values) <= 64):
        parser.error("--bars requires between 2 and 64 --values")
    if args.at is not None and not 0 <= args.at <= args.timeout:
        parser.error("--at must be between zero and --timeout")
    try:
        results = asyncio.run(asyncio.wait_for(run(args), args.timeout + 15))
    except Exception as exc:
        print(json.dumps({"unverified": type(exc).__name__, "reason": str(exc)[:240]}, ensure_ascii=False))
        return 2
    print(json.dumps(results, ensure_ascii=False))
    return int(any(row["issues"] for row in results))


if __name__ == "__main__":
    raise SystemExit(main())
