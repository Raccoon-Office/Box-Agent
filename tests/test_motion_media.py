"""Exercise local media checks with the same Chromium that opens the project."""

import json
import os
from pathlib import Path
import subprocess
import wave

import pytest

from tests.skill_bundles import requires_bundle

pytestmark = requires_bundle("browser-use")


MOTION = Path(__file__).parents[1] / "box_agent/skills/browser-use/scripts/check_motion.py"


@pytest.mark.skipif(not os.getenv("BOX_AGENT_TEST_PYTHON"), reason="requires managed Playwright and Chromium")
def test_offline_media_checks_decode_lazy_sources_without_disturbing_playback(tmp_path):
    with wave.open(str(tmp_path / "sound.wav"), "wb") as track:
        track.setparams((2, 2, 48000, 0, "NONE", ""))
        # Large enough for Chromium to cancel metadata preloading after reading the header.
        track.writeframes(bytes(8 * 48000 * 4))
    (tmp_path / "damaged.wav").write_bytes(b"not audio")
    for mode in ("default", "metadata", "auto", "none"):
        attr = "" if mode == "default" else f'preload="{mode}"'
        for name in ("sound", "missing", "damaged"):
            (tmp_path / f"{mode}-{name}.html").write_text(f'<audio {attr} src="{name}.wav"></audio>')
    (tmp_path / "child.html").write_text('<audio preload="none"><source src="damaged.wav"></audio>')
    (tmp_path / "other.html").write_text('<audio src="sound.wav"></audio><img src="missing.png">')
    (tmp_path / "video.html").write_text('<video preload="none" src="missing.webm"></video>')
    (tmp_path / "montage.html").write_text(
        ''.join(f'<audio preload="none" src="sound.wav#t={i}"></audio>' for i in range(6))
        + '<audio preload="none" src="damaged.wav"></audio>'
    )
    # Use a single browser for the matrix, with an isolated context per page.
    command = """
import asyncio, json, os, runpy, sys
from pathlib import Path
from types import SimpleNamespace
from playwright.async_api import async_playwright

check = runpy.run_path(sys.argv[1])
async def main():
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(executable_path=os.getenv('BOX_AGENT_PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH'))
        results = {}
        for source in sorted(Path.cwd().glob('*.html')):
            args = SimpleNamespace(file=source, target=None, bars=None)
            results[source.stem] = (await check['observe'](browser, args, 1280))['issues']
        page = await browser.new_page(offline=True)
        await page.goto(Path('none-sound.html').resolve().as_uri())
        state = "() => [...document.querySelectorAll('audio')].map(a => [a.preload, a.currentTime, a.readyState, a.paused])"
        before = await page.evaluate(state)
        assert not await page.evaluate(check['_CHECK_MEDIA'])
        assert before == await page.evaluate(state)
        await browser.close()
        print(json.dumps(results))

asyncio.run(main())
"""
    reports = json.loads(subprocess.check_output(
        [os.environ["BOX_AGENT_TEST_PYTHON"], "-c", command, MOTION], cwd=tmp_path, text=True, timeout=35,
    ))
    for mode in ("default", "metadata", "auto", "none"):
        assert not reports[f"{mode}-sound"]
        for name in ("missing", "damaged"):
            assert f"{name}.wav" in str(reports[f"{mode}-{name}"])
    assert "damaged.wav" in str(reports["child"])
    assert "damaged.wav" in str(reports["montage"])
    assert "missing.png" in str(reports["other"])
    assert "missing.webm" in str(reports["video"])
