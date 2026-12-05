#!/usr/bin/env node
const fs = require("fs");
const { markIntermediate } = require("./artifact_delivery");
const Module = require("module");
const os = require("os");
const path = require("path");
const { fileURLToPath, pathToFileURL } = require("url");
const {
  chromiumLaunchOptions,
  loadPlaywright,
  ensurePlaywrightBrowsersPath,
  officeRaccoonBrowserHostPath,
  isStandaloneCli,
  standaloneRepairLines,
} = require("./playwright_host");
const {
  injectCaptureStyles,
  markDecorationNodes,
  captureSlideBackgrounds,
  applyDecorationFlatten,
} = require("./bg_capture");
const { resolveExpressiveExportFonts } = require("./export_font_resolution");

function officeRaccoonPrefix() {
  if (process.env.BOX_AGENT_NODE_PREFIX) return process.env.BOX_AGENT_NODE_PREFIX;
  if (process.env.BOX_AGENT_RUNTIME_PREFIX) return process.env.BOX_AGENT_RUNTIME_PREFIX;
  // Use os.homedir() (HOME if set, else passwd lookup) — NOT process.env.HOME,
  // which is empty in GUI/launchd/spawn contexts where HOME is unset. Must match
  // check_html_export_env.js exactly, or the env preflight resolves playwright
  // while the real launch (different prefix) fails with "no playwright".
  const home = os.homedir();
  if (process.platform === "darwin") {
    return path.join(home, "Library", "Application Support", "office-raccoon");
  }
  if (process.platform === "win32") {
    return path.join(process.env.APPDATA || home, "office-raccoon");
  }
  return path.join(home, ".config", "office-raccoon");
}

ensurePlaywrightBrowsersPath();

const managedNodeModules = path.join(officeRaccoonPrefix(), "node_modules");
process.env.NODE_PATH = process.env.NODE_PATH
  ? `${managedNodeModules}${path.delimiter}${process.env.NODE_PATH}`
  : managedNodeModules;
Module._initPaths();

// Single source of truth for the slide canvas contract — mirrors
// html_self_check.js. The PPTX always exports at LAYOUT_WIDE (13.333x7.5in,
// 16:9); a `.slide` authored at any other aspect ratio silently distorts on
// export. Report mismatches without withholding a file the user can repair.
const CANONICAL_WIDTH = 1920;
const CANONICAL_HEIGHT = 1080;

function usage() {
  console.log(
    "Usage: html_to_editable_pptx.js deck.html output.pptx [--out slides] [--canvas WxH] [--svg-vector true|false] [--bg-capture always|never] [--allow-self-check-issues] (default: --svg-vector false for pixel fidelity, automatically true when data-pptx-diagram is present; --bg-capture always for visual fidelity; --allow-self-check-issues is a deprecated no-op)"
  );
  console.log(`  The expected canvas is ${CANONICAL_WIDTH}x${CANONICAL_HEIGHT} (16:9). Size mismatches are reported as warnings.`);
  console.log("  --canvas WxH overrides the contract for a deliberately non-standard deck (e.g. --canvas 1280x720).");
  console.log("  --width/--height are NOT accepted; set .slide CSS to the canvas size instead.");
}

function parseCanvas(value) {
  const m = /^(\d+)\s*[xX*]\s*(\d+)$/.exec(String(value || "").trim());
  if (!m) return null;
  const w = Number(m[1]);
  const h = Number(m[2]);
  if (!Number.isFinite(w) || !Number.isFinite(h) || w <= 0 || h <= 0) return null;
  return { w, h };
}

function imageMimeType(filePath) {
  const ext = path.extname(filePath).toLowerCase();
  if (ext === ".jpg" || ext === ".jpeg") return "image/jpeg";
  if (ext === ".png") return "image/png";
  if (ext === ".gif") return "image/gif";
  if (ext === ".webp") return "image/webp";
  if (ext === ".svg") return "image/svg+xml";
  if (ext === ".avif") return "image/avif";
  return "application/octet-stream";
}

function localImagePathFromSrc(src, htmlPath) {
  const value = String(src || "").trim();
  if (!value || /^(https?:\/\/|data:|blob:)/i.test(value) || /^\/\//.test(value)) {
    return null;
  }
  try {
    if (/^file:/i.test(value)) {
      return fileURLToPath(value);
    }
    if (/^[a-z][a-z0-9+.-]*:/i.test(value)) {
      return null;
    }
    const base = pathToFileURL(`${path.dirname(htmlPath)}${path.sep}`);
    return fileURLToPath(new URL(value, base));
  } catch {
    return null;
  }
}

function readLocalImageAsDataUrl(filePath) {
  if (!fs.existsSync(filePath)) {
    throw new Error(`Local image not found: ${filePath}`);
  }
  const bytes = fs.readFileSync(filePath);
  return `data:${imageMimeType(filePath)};base64,${bytes.toString("base64")}`;
}

async function inlineLocalImagesForExport(page, htmlPath) {
  const images = await page.evaluate(() =>
    Array.from(document.querySelectorAll("img")).map((img, index) => ({
      index,
      src: img.getAttribute("src") || "",
    }))
  );
  const replacements = images
    .map(image => {
      const filePath = localImagePathFromSrc(image.src, htmlPath);
      if (!filePath) return null;
      return {
        index: image.index,
        src: image.src,
        filePath,
        dataUrl: readLocalImageAsDataUrl(filePath),
      };
    })
    .filter(Boolean);
  if (!replacements.length) return [];

  await page.evaluate(items => {
    const imgs = Array.from(document.querySelectorAll("img"));
    items.forEach(item => {
      const img = imgs[item.index];
      if (!img) return;
      img.setAttribute("data-original-src", item.src);
      img.setAttribute("src", item.dataUrl);
      img.removeAttribute("srcset");
      img.removeAttribute("loading");
    });
  }, replacements);
  await page.waitForFunction(() =>
    Array.from(document.querySelectorAll("img")).every(img => img.complete && img.naturalWidth > 0)
  );
  return replacements.map(({ src, filePath }) => ({ src, filePath }));
}

function failUsage() {
  usage();
  process.exit(2);
}

function parseArgs(argv) {
  if (argv.includes("--help") || argv.includes("-h")) {
    usage();
    process.exit(0);
  }
  if (argv.length < 2) failUsage();
  const opts = {
    html: argv[0],
    pptx: argv[1],
    out: "slides",
    width: CANONICAL_WIDTH,
    height: CANONICAL_HEIGHT,
    svgVector: false,
    bgCapture: "always",
  };
  for (let i = 2; i < argv.length; i += 1) {
    const arg = argv[i];
    const value = argv[i + 1];
    if (arg === "--out" && value) {
      opts.out = value;
      i += 1;
    } else if (arg === "--canvas" && value) {
      const canvas = parseCanvas(value);
      if (!canvas) {
        console.error(`Invalid --canvas value "${value}". Expected WxH, e.g. --canvas 1280x720.`);
        process.exit(2);
      }
      opts.width = canvas.w;
      opts.height = canvas.h;
      i += 1;
    } else if (arg === "--width" || arg === "--height") {
      console.error(
        `Refusing to export: ${arg} is not a valid flag for html_to_editable_pptx.js. ` +
        `The canvas contract is fixed at ${CANONICAL_WIDTH}x${CANONICAL_HEIGHT}.`
      );
      console.error(
        "Per SKILL.md §0 rule 7: set .slide { width; height } in the HTML to the canvas size. " +
        "For a deliberately non-standard deck, pass --canvas WxH instead of --width/--height."
      );
      process.exit(2);
    } else if (arg === "--svg-vector" && value) {
      opts.svgVector = value !== "false";
      i += 1;
    } else if (arg === "--bg-capture" && value) {
      if (value !== "always" && value !== "never") failUsage();
      opts.bgCapture = value;
      i += 1;
    } else if (arg === "--allow-self-check-issues") {
      // Backward-compatible no-op: editable export no longer runs HTML self-check.
    } else {
      failUsage();
    }
  }
  return opts;
}

function requireModule(name, installHint) {
  try {
    return name === "playwright" ? loadPlaywright() : require(name);
  } catch (error) {
    if (error && error.code === "MODULE_NOT_FOUND") {
      console.error(`Missing dependency: ${name}`);
      if (name === "playwright" && isStandaloneCli()) {
        for (const line of standaloneRepairLines()) console.error(line);
        process.exit(1);
      }
      console.error(installHint);
      console.error("Without a browser host, ask the user to choose HTML delivery or native PptxGenJS PPTX.");
      process.exit(1);
    }
    throw error;
  }
}

function printBrowserInstallHint() {
  if (isStandaloneCli()) {
    console.error("Playwright Chromium is not available.");
    for (const line of standaloneRepairLines()) console.error(line);
    return;
  }
  const browsersPath = process.env.PLAYWRIGHT_BROWSERS_PATH || officeRaccoonBrowserHostPath();
  console.error("Playwright Chromium is not available.");
  console.error("Install it in Office Raccoon: Settings -> Plugins -> Web automation (Playwright) -> Download Chromium and enable.");
  console.error(`Expected browser host under: ${browsersPath}`);
  console.error("If Playwright itself is missing, reinstall or repair Office Raccoon's managed runtime.");
  console.error("Without a browser host, ask the user to choose HTML delivery or native PptxGenJS PPTX.");
}

async function waitForDiagramLayout(page) {
  await page.evaluate(async () => {
    const pending = window.__deckDiagramReady;
    if (!pending || typeof pending.then !== "function") return;
    try {
      await pending;
    } catch {
      // Keep exporting the remaining DOM when an optional diagram render fails.
    }
  });
}

function resolveBrowserBundle() {
  const bundlePath = path.join(__dirname, "dom-to-pptx.bundle.js");
  if (!fs.existsSync(bundlePath)) {
    console.error(`Missing bundled converter: ${bundlePath}`);
    console.error("This skill requires scripts/dom-to-pptx.bundle.js for HTML editable export.");
    process.exit(1);
  }
  return bundlePath;
}

async function main() {
  const opts = parseArgs(process.argv.slice(2));
  const htmlPath = path.resolve(opts.html);
  const pptxPath = path.resolve(opts.pptx);
  const outDir = path.resolve(opts.out);

  if (!fs.existsSync(htmlPath)) {
    console.error(`HTML file not found: ${htmlPath}`);
    process.exit(1);
  }

  const { chromium } = requireModule(
    "playwright",
    "Repair Office Raccoon's managed runtime, then install Chromium in Settings -> Plugins -> Web automation (Playwright)."
  );
  const bundlePath = resolveBrowserBundle();

  fs.mkdirSync(path.dirname(pptxPath), { recursive: true });
  fs.mkdirSync(outDir, { recursive: true });

  let browser;
  try {
    const launch = chromiumLaunchOptions(chromium, { headless: true });
    browser = await chromium.launch(launch.options);
  } catch (error) {
    printBrowserInstallHint();
    throw error;
  }

  // The canvas size is fixed by the contract (canonical 1920x1080, or an
  // explicit --canvas override). Export remains available for mismatched slides;
  // report their dimensions below so the user can repair the resulting PPTX.
  const expectedWidth = opts.width;
  const expectedHeight = opts.height;
  const probeViewport = { width: expectedWidth, height: expectedHeight };
  let page = await browser.newPage({
    viewport: probeViewport,
    deviceScaleFactor: 1,
  });

  await page.goto(`file://${htmlPath}`, { waitUntil: "domcontentloaded" });
  await page.waitForLoadState("networkidle", { timeout: 10000 }).catch(() => {});
  await page.evaluate(() => document.fonts && document.fonts.ready);

  const detected = await page.evaluate(() => {
    const s = document.querySelector(".slide");
    if (!s) return null;
    const cs = getComputedStyle(s);
    return { w: parseFloat(cs.width) || 0, h: parseFloat(cs.height) || 0 };
  });

  const cssW = detected && detected.w > 0 ? detected.w : null;
  const cssH = detected && detected.h > 0 ? detected.h : null;
  if (cssW === null || cssH === null) {
    console.error("Refusing to export: no .slide element with a CSS size was found.");
    await browser.close();
    process.exit(1);
  }

  const detectedWidth = expectedWidth;
  const detectedHeight = expectedHeight;

  const needsResize =
    Math.abs(probeViewport.width - detectedWidth) > 2 ||
    Math.abs(probeViewport.height - detectedHeight) > 2;
  if (needsResize) {
    await page.close();
    page = await browser.newPage({
      viewport: { width: detectedWidth, height: detectedHeight },
      deviceScaleFactor: 2,
    });
    await page.exposeFunction("__writePptxBase64", base64 => {
      fs.writeFileSync(pptxPath, Buffer.from(base64, "base64"));
    });
    await page.goto(`file://${htmlPath}`, { waitUntil: "domcontentloaded" });
    await page.waitForLoadState("networkidle", { timeout: 10000 }).catch(() => {});
    await page.evaluate(() => document.fonts && document.fonts.ready);
  } else {
    await page.setViewportSize({ width: detectedWidth, height: detectedHeight });
    await page.exposeFunction("__writePptxBase64", base64 => {
      fs.writeFileSync(pptxPath, Buffer.from(base64, "base64"));
    });
  }

  // Element screenshots can include the page's overlay scrollbar when a slide
  // reaches the viewport edge. Keep scrolling and overflow detection intact.
  await page.addStyleTag({ content: "* { scrollbar-width: none !important; } *::-webkit-scrollbar { display: none !important; }" });
  await waitForDiagramLayout(page);

  const fontResolution = await resolveExpressiveExportFonts(page);
  fontResolution.warnings.forEach(warning => console.warn(warning));
  const controlledSlideCount = await page.locator("#deck-root > .slide").count();
  const slideSelector = controlledSlideCount ? "#deck-root > .slide" : ".slide";
  const diagramSelector = controlledSlideCount
    ? "#deck-root > .slide [data-pptx-diagram]"
    : "[data-pptx-diagram]";
  const nativeChartSelector = controlledSlideCount
    ? '#deck-root > .slide [data-pptx-chart][data-native-chart="true"]'
    : '[data-pptx-chart][data-native-chart="true"]';
  const diagnostics = await page.evaluate(({ slideSelector, width, height }) => {
    const warnings = [];
    let researchNotes = "";
    let embeddedDeck = null;
    // The current HTML owns its research sources. Planning notes and
    // private source_facts are not citations, and sibling files may be stale.
    const metadata = document.getElementById("deck-document");
    if (metadata) {
      try {
        embeddedDeck = JSON.parse(metadata.textContent);
        const researchFacts = embeddedDeck?.truth_contract?.research_facts;
        if (researchFacts !== undefined) {
          if (!Array.isArray(researchFacts)) {
            warnings.push("Embedded research_facts must be an array; no research notes were exported.");
          } else {
            // Keep valid strings verbatim; reject values that cannot be stored
            // as XML 1.0 text instead of coercing or silently rewriting them.
            const facts = researchFacts.filter(fact =>
              typeof fact === "string" && fact.trim() &&
              !/[^\u0009\u000A\u000D\u0020-\uD7FF\uE000-\uFFFD\u{10000}-\u{10FFFF}]/u.test(fact)
            );
            if (facts.length !== researchFacts.length) {
              warnings.push(`Skipped ${researchFacts.length - facts.length} invalid research_facts entries; only non-empty XML-safe strings can be exported as research sources.`);
            }
            if (facts.length) {
              researchNotes = "整份演示的研究来源清单（非逐页引用）\n\n" + facts.join("\n\n");
            }
          }
        }
      } catch {
        warnings.push("Embedded #deck-document has invalid JSON; no research notes were exported.");
      }
    }
    const noteModels = new Map((embeddedDeck?.slides || []).map(slide => [slide.id, slide]));
    const slideNotes = Array.from(document.querySelectorAll(slideSelector), slide => {
      const model = noteModels.get(slide.getAttribute("data-slide-id") || slide.id);
      const notes = model?.notes;
      if (notes === undefined) return "";
      if (typeof notes !== "string" || /[^\u0009\u000A\u000D\u0020-\uD7FF\uE000-\uFFFD\u{10000}-\u{10FFFF}]/u.test(notes)) {
        throw new Error("Invalid speaker notes: expected XML-safe text");
      }
      return notes;
    });
    let incompleteDiagramCount = 0;
    document.querySelectorAll(slideSelector).forEach((slide, slideIndex) => {
      const bounds = slide.getBoundingClientRect();
      if (Math.abs(bounds.width - width) > 2 || Math.abs(bounds.height - height) > 2) {
        warnings.push(`Slide ${slideIndex + 1}: size ${Math.round(bounds.width)}x${Math.round(bounds.height)} differs from ${width}x${height}; check the exported layout.`);
      }
      slide.querySelectorAll('[data-pptx-diagram]').forEach((diagram, diagramIndex) => {
        const roots = diagram.querySelectorAll(':scope > svg');
        const svg = roots.length === 1 ? roots[0] : null;
        const bounds = svg && svg.getBoundingClientRect();
        if (diagram.dataset.diagramRenderState === 'error' || !svg ||
            !svg.childElementCount || bounds.width <= 0 || bounds.height <= 0) {
          incompleteDiagramCount += 1;
          warnings.push(`Slide ${slideIndex + 1}, diagram ${diagramIndex + 1}: missing or failed diagram; check and repair the exported content.`);
        }
      });
    });
    return { warnings, incompleteDiagramCount, researchNotes, slideNotes };
  }, { slideSelector, width: expectedWidth, height: expectedHeight });
  diagnostics.warnings.forEach(warning => console.warn(warning));
  const diagramCount = await page.locator(diagramSelector).count();
  const effectiveSvgVector = opts.svgVector || diagramCount > 0;
  if (diagramCount > 0 && !opts.svgVector) {
    console.log(
      `Detected ${diagramCount} data-pptx-diagram element(s); forcing svgAsVector: true.`
    );
  }

  const inlinedImages = await inlineLocalImagesForExport(page, htmlPath);
  if (inlinedImages.length) {
    console.log(`Inlined ${inlinedImages.length} local image(s) for PPTX export.`);
  }

  const slideHandles = await page.locator(slideSelector).elementHandles();
  if (!slideHandles.length) {
    await browser.close();
    console.error("No .slide elements found in HTML.");
    process.exit(1);
  }

  // Source previews must reflect the authored HTML before background capture
  // mutates stacking and visibility for the editable PPTX export tree.
  const previews = [];
  for (let i = 0; i < slideHandles.length; i += 1) {
    const imagePath = path.join(outDir, `slide-${String(i + 1).padStart(2, "0")}.png`);
    // Source previews are QA inputs, not standalone user deliverables.
    markIntermediate(imagePath);
    await slideHandles[i].screenshot({ path: imagePath });
    previews.push(imagePath);
  }

  // Tight single-line controlled text needs some native font-metric room.
  // Adjust before background capture so a widened label keeps its backing.
  await page.evaluate(() => {
    for (const text of document.querySelectorAll('.slide :is(.open-side-title, .kpi-label)[data-prop-kind="text"]')) {
      if (text.childElementCount || !text.textContent.trim()) continue;
      const style = getComputedStyle(text);
      const box = text.getBoundingClientRect();
      if (!box.width || style.direction === "rtl" || Math.abs(box.width - text.offsetWidth) > 1) continue;
      const range = document.createRange();
      range.selectNodeContents(text);
      const lines = [...range.getClientRects()].filter(rect => rect.width && rect.height);
      if (lines.length !== 1) continue;
      const paddingLeft = parseFloat(style.paddingLeft) || 0;
      const paddingRight = parseFloat(style.paddingRight) || 0;
      if (box.width - paddingLeft - paddingRight - lines[0].width >= 32) continue;
      const previous = text.style.cssText;
      if (text.matches(".open-side-title")) {
        if (![14, 18, 20, 24].includes(paddingRight)) continue;
        text.style.setProperty("box-sizing", "border-box", "important");
        text.style.setProperty("width", `${box.width}px`, "important");
        text.style.setProperty("padding-right", "0", "important");
      } else {
        const parent = text.parentElement;
        const parentStyle = getComputedStyle(parent);
        // A shared grid/row width is not the label's own available track.
        if (parentStyle.display.endsWith("grid")
          || (parentStyle.display.endsWith("flex") && !parentStyle.flexDirection.startsWith("column"))) continue;
        const right = Math.min(text.closest(".slide").getBoundingClientRect().right,
          parent.getBoundingClientRect().right - (parseFloat(parentStyle.paddingRight) || 0)
            - (parseFloat(parentStyle.borderRightWidth) || 0));
        const width = Math.min(box.width + 32, right - box.left);
        if (width <= box.width) continue;
        text.style.setProperty("box-sizing", "border-box", "important");
        text.style.setProperty("width", `${width}px`, "important");
        text.style.setProperty("padding-right", "0", "important");
      }
      const adjusted = text.getBoundingClientRect();
      if (Math.abs(adjusted.x - box.x) > 1 || Math.abs(adjusted.y - box.y) > 1
        || Math.abs(adjusted.height - box.height) > 1) text.style.cssText = previous;
    }
  });

  let bgCaptures = [];
  if (opts.bgCapture === "always") {
    await injectCaptureStyles(page);
    await markDecorationNodes(page);
    bgCaptures = await captureSlideBackgrounds({
      page,
      slideHandles,
    });
    // Captured decoration may still occupy authored flow space. Hiding its
    // paint preserves that space; display:none would reflow adjacent text.
    // The converter skips visibility:hidden subtrees, so it is not drawn twice.
    await page.evaluate(() => {
      for (const node of document.querySelectorAll(".slide [data-pptx-decoration]")) {
        const style = getComputedStyle(node);
        if (style.display === "none" || style.visibility === "collapse"
          || ["absolute", "fixed"].includes(style.position)) continue;
        node.style.setProperty("display", style.display, "important");
        node.style.setProperty("visibility", "hidden", "important");
      }
    });
    await applyDecorationFlatten({
      page,
      captures: bgCaptures,
      width: detectedWidth,
      height: detectedHeight,
    });
    console.log(`Captured ${bgCaptures.length} background image(s) in-memory.`);
  }

  // Controlled titles and short labels reserve right padding in HTML. Keep
  // their measured outer width while giving editable PPTX text that space:
  // different font metrics can otherwise wrap a final CJK character.
  await page.evaluate(() => {
    const selector = ':is(.cover-copy, .editorial-cover-copy) h1[data-prop-kind="text"], .slide :is(.eyebrow, .card-kicker, .meta, .open-label)[data-prop-kind="text"]';
    for (const text of document.querySelectorAll(selector)) {
      const width = text.getBoundingClientRect().width;
      const padding = parseFloat(getComputedStyle(text).paddingRight);
      const isShortLabel = text.matches(".eyebrow, .card-kicker, .meta, .open-label");
      if (!width || (!isShortLabel && ![14, 18, 20, 24].includes(padding))) continue;
      const height = text.getBoundingClientRect().height;
      text.style.setProperty("box-sizing", "border-box", "important");
      if (isShortLabel) text.style.setProperty("height", `${height}px`, "important");
      const available = text.parentElement?.getBoundingClientRect().width || width;
      text.style.setProperty("width", `${isShortLabel ? Math.min(width + 32, available) : width}px`, "important");
      text.style.setProperty("padding-right", "0", "important");
    }
    // Right-anchored card numbers have content-sized boxes in HTML. Provide
    // a little room for PPTX font metrics while keeping the right edge fixed.
    for (const index of document.querySelectorAll(".slide .card-index")) {
      const style = getComputedStyle(index);
      if (style.position !== "absolute" || style.right === "auto") continue;
      const width = index.getBoundingClientRect().width;
      if (!width) continue;
      index.style.setProperty("width", `${width + 16}px`, "important");
      index.style.setProperty("text-align", "right", "important");
    }
    // Preserve browser line breaks in simple table cells. Some PPTX viewers
    // do not wrap CJK table text at the same boundaries as Chromium.
    for (const cell of document.querySelectorAll(".slide td, .slide th")) {
      let leaf = cell;
      while (leaf.childNodes.length === 1 && leaf.firstChild.nodeType === Node.ELEMENT_NODE) leaf = leaf.firstChild;
      if (leaf.childNodes.length !== 1 || leaf.firstChild.nodeType !== Node.TEXT_NODE) continue;
      const node = leaf.firstChild;
      const offsets = [];
      let offset = 0, previousTop = null;
      for (const character of node.data) {
        const next = offset + character.length;
        const range = document.createRange();
        range.setStart(node, offset);
        range.setEnd(node, next);
        const rect = range.getBoundingClientRect();
        if (rect.width && rect.height) {
          if (previousTop !== null && rect.top > previousTop + 2) offsets.push(offset);
          previousTop = rect.top;
        }
        offset = next;
      }
      for (const split of offsets.reverse()) {
        const tail = node.splitText(split);
        tail.before(document.createElement("br"));
      }
    }
  });

  // The bundled exporter otherwise emits zero-height table rows. Preserve the
  // browser-measured row heights in the native editable PowerPoint table.
  // Check the exact integration points so a future bundle update fails closed.
  let bundle = fs.readFileSync(bundlePath, "utf8");
  const tablePatches = [
    ["    const colWidths = [];\n\n    // 1. Calculate Column Widths", "    const colWidths = [];\n    const rowHeights = [];\n\n    // 1. Calculate Column Widths"],
    ["        rows.push(rowData);\n      }\n    });\n\n    return { rows, colWidths };", "        rows.push(rowData);\n        rowHeights.push(tr.getBoundingClientRect().height * (1 / 96) * scale);\n      }\n    });\n\n    return { rows, colWidths, rowHeights };"],
    ["            margin: margin,\n\n            rowspan:", "            margin: margin.map(value => value / 72),\n\n            rowspan:"],
    ["          colW: item.tableData.colWidths, // Essential for correct layout", "          rowH: item.tableData.rowHeights,\n          colW: item.tableData.colWidths, // Essential for correct layout"],
  ];
  for (const [before, after] of tablePatches) {
    if (bundle.split(before).length !== 2) throw new Error("Unsupported dom-to-pptx table exporter; cannot preserve row heights.");
    bundle = bundle.replace(before, after);
  }
  // HTML reads horizontal categories from top to bottom. Native charts
  // default to bottom to top; reverse only that axis, without sorting data.
  const chartOrderBefore = `        barDir: spec.type === 'bar' ? 'bar' : 'col',
        barGrouping:`;
  const chartOrderAfter = `        barDir: spec.type === 'bar' ? 'bar' : 'col',
        catAxisOrientation: spec.type === 'bar' ? 'maxMin' : undefined,
        barGrouping:`;
  if (bundle.split(chartOrderBefore).length !== 2) throw new Error("Unsupported dom-to-pptx chart exporter; cannot preserve category order.");
  bundle = bundle.replace(chartOrderBefore, chartOrderAfter);
  // These vendor charset hints are constants, not properties of the resolved
  // browser fonts. Omit them so native viewers can choose Unicode glyphs without
  // an unrelated legacy charset constraint; keep typeface, size and language.
  const fontCharsetTemplates = [
    String.raw`runProps += "<a:latin typeface=\"".concat(opts.fontFace, "\" pitchFamily=\"34\" charset=\"0\"/><a:ea typeface=\"").concat(opts.fontFace, "\" pitchFamily=\"34\" charset=\"-122\"/><a:cs typeface=\"").concat(opts.fontFace, "\" pitchFamily=\"34\" charset=\"-120\"/>");`,
    ...["latin", "ea", "cs"].map(script => String.raw`strSlideXml += "<a:${script} typeface=\"".concat(opts.fontFace, "\" charset=\"0\"/>");`),
  ];
  for (const before of fontCharsetTemplates) {
    if (bundle.split(before).length !== 2) throw new Error("Unsupported dom-to-pptx font exporter; cannot omit unverified charset hints.");
    bundle = bundle.replace(before, before.replace(/ charset=\\"(?:0|-122|-120)\\"/g, ""));
  }
  if (diagnostics.researchNotes || diagnostics.slideNotes.some(Boolean)) {
    // Attach the deck-level list once, without guessing which fact supports
    // which slide. Patch only in memory; the generated vendor bundle stays intact.
    const before = "      const slide = pptx.addSlide();\n      await processSlide(root, slide, pptx, extendedOptions);";
    const after = "      const slide = pptx.addSlide();\n      const notes = [options._slideNotes?.[pptx.slides.length - 1], pptx.slides.length === 1 ? options._deckResearchNotes : null].filter(Boolean);\n      if (notes.length) slide.addNotes(notes.join(\"\\n\\n\"));\n      await processSlide(root, slide, pptx, extendedOptions);";
    if (bundle.split(before).length !== 2) throw new Error("Unsupported dom-to-pptx notes exporter; cannot preserve research sources.");
    bundle = bundle.replace(before, after);
  }
  await page.addScriptTag({ content: bundle });

  const exportResult = await page.evaluate(
    async ({
      fileName,
      svgVector,
      slideSelector,
      diagramSelector,
      nativeChartSelector,
      researchNotes,
      slideNotes,
    }) => {
      const api = window.domToPptx;
      if (!api || typeof api.exportToPptx !== "function") {
        throw new Error("dom-to-pptx browser API was not loaded.");
      }
      const slideElements = Array.from(document.querySelectorAll(slideSelector));
      const diagramElements = document.querySelectorAll(diagramSelector);
      const blob = await api.exportToPptx(slideElements, {
        fileName,
        skipDownload: true,
        autoEmbedFonts: true,
        svgAsVector: svgVector,
        layout: "LAYOUT_WIDE",
        width: 13.333,
        height: 7.5,
        _deckResearchNotes: researchNotes,
        _slideNotes: slideNotes,
      });
      const base64 = await new Promise((resolve, reject) => {
        const reader = new FileReader();
        reader.onload = () => resolve(String(reader.result).split(",")[1]);
        reader.onerror = () => reject(reader.error || new Error("Failed to read PPTX blob."));
        reader.readAsDataURL(blob);
      });
      await window.__writePptxBase64(base64);
      return {
        slideCount: slideElements.length,
        bytes: blob.size,
        diagramCount: diagramElements.length,
        diagramVectorExport: diagramElements.length > 0 && svgVector,
        nativeChartCount: document.querySelectorAll(nativeChartSelector).length,
      };
    },
    {
      fileName: path.basename(pptxPath),
      svgVector: effectiveSvgVector,
      slideSelector,
      diagramSelector,
      nativeChartSelector,
      researchNotes: diagnostics.researchNotes,
      slideNotes: diagnostics.slideNotes,
    }
  );

  await browser.close();

  require("./artifact_delivery.js").publishArtifact(pptxPath);
  console.log(
    JSON.stringify(
      {
        pptx: pptxPath,
        slideCount: exportResult.slideCount,
        bytes: exportResult.bytes,
        diagramCount: exportResult.diagramCount,
        diagramVectorExport: exportResult.diagramVectorExport && diagnostics.incompleteDiagramCount === 0,
        nativeChartCount: exportResult.nativeChartCount,
        previews,
        fontResolution,
        warnings: diagnostics.warnings,
        editableExport: "dom-to-pptx",
        localImagesInlinedForExport: inlinedImages,
        bgCapture: {
          mode: opts.bgCapture,
          slides: bgCaptures.map(c => c.filename),
        },
      },
      null,
      2
    )
  );
}

main().catch(error => {
  console.error(error && error.stack ? error.stack : String(error));
  process.exit(1);
});
