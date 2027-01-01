// Inspect a locally generated, self-contained page. Only the Agent edits the source.
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const { pathToFileURL } = require("node:url");
const { chromium } = require(process.env.BOX_AGENT_PLAYWRIGHT_MODULE_PATH || "playwright");

function inspectLayout() {
  const sideAccents = [];
  for (const element of document.body.querySelectorAll("*")) {
    const { width, height } = element.getBoundingClientRect();
    if (width < 48 || height < 16) continue;
    const style = getComputedStyle(element);
    const left = parseFloat(style.borderLeftWidth);
    const right = parseFloat(style.borderRightWidth);
    if (Math.max(left, right) >= 2 && left !== right) {
      sideAccents.push({
        tag: element.localName,
        id: element.id,
        classes: element.getAttribute("class"),
        left,
        right,
      });
    }
  }
  // On mobile, innerWidth can expand to include overflowing content.
  const root = document.scrollingElement || document.documentElement;
  return {
    layoutWidth: root.clientWidth,
    overflow: root.scrollWidth > root.clientWidth,
    sideAccents,
  };
}

async function main() {
  const filename = process.argv[2];
  if (!filename) throw new Error("Usage: node preview.cjs path/to/page.html");
  const url = pathToFileURL(fs.realpathSync(filename)).href;
  const scratch = process.env.BOX_AGENT_SCRATCH_DIR || os.tmpdir();
  const output = fs.mkdtempSync(path.join(scratch, "web-preview-"));
  const browser = await chromium.launch({
    executablePath: process.env.BOX_AGENT_PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH,
  });
  try {
    for (const { width, isMobile } of [
      { width: 1366, isMobile: false },
      { width: 390, isMobile: true },
    ]) {
      const page = await browser.newPage({
        offline: true,
        viewport: { width, height: 860 },
        isMobile,
        hasTouch: isMobile,
      });
      page.on("pageerror", error => console.error(error.message));
      await page.goto(url, { timeout: 15000 });
      await page.evaluate(() => document.fonts.ready.then(() => true));
      const screenshot = path.join(output, width + ".png");
      await page.screenshot({ path: screenshot, animations: "disabled", timeout: 10000 });
      const layout = await page.evaluate(inspectLayout);
      console.log(JSON.stringify({ width, screenshot, ...layout }));
      await page.close();
    }
  } finally {
    await browser.close();
  }
}

main().catch(error => {
  console.error(error.message);
  process.exitCode = 1;
});
