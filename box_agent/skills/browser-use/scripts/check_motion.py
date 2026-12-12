"""Observe a local, initially paused HTML animation with a range timeline."""

from __future__ import annotations

import argparse
import asyncio
import json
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
            return await asyncio.gather(*(observe(browser, args, width) for width in (1200, 390)))
        finally:
            await browser.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("file", type=Path)
    parser.add_argument("--target", required=True, help="CSS selector for the moving element")
    parser.add_argument("--slider", default='input[type="range"]')
    parser.add_argument("--play", default="播放", help="Accessible name of the play button")
    parser.add_argument("--range", nargs=2, type=float, dest="expected_range", metavar=("MIN", "MAX"))
    parser.add_argument("--timeout", default=30, type=int, choices=range(2, 121), metavar="SECONDS")
    args = parser.parse_args()
    try:
        results = asyncio.run(asyncio.wait_for(run(args), args.timeout + 15))
    except Exception as exc:
        print(json.dumps({"unverified": type(exc).__name__, "reason": str(exc)[:240]}, ensure_ascii=False))
        return 2
    print(json.dumps(results, ensure_ascii=False))
    return int(any(row["issues"] for row in results))


if __name__ == "__main__":
    raise SystemExit(main())
