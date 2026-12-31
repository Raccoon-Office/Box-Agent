#!/usr/bin/env node
"use strict";

const fs = require("fs");
const path = require("path");
const { spawnSync } = require("child_process");
const { createHash } = require("crypto");

const { assertDistinctArtifactPaths, resolveArtifactPath } = require("./deck_spec_core.js");
const { reviewPaths, requestText } = require("./delivery_paths.js");
const { reconcileReadyManifestMedia } = require("./apply_deck_patch.js");
const { renderQuality, correctionNext, trackRepairProgress } = require("./render_quality.js");

let failureContext = null;

function usage() {
  console.error(
    "Usage: finalize_controlled_deck.js deck.json --out index.html " +
    "[--manifest assets/generated/manifest.json] [--summary] [--require-pptx [--pptx output.pptx] [--source PATH]... [--numeric-dates] [--verify-only]]"
  );
  process.exit(2);
}

function parseArgs(argv) {
  if (!argv[0] || argv[0] === "--help" || argv[0] === "-h") usage();
  const opts = { deck: argv[0], out: null, manifest: null, requirePptx: false, pptx: null, sources: [] };
  for (let index = 1; index < argv.length; index += 1) {
    const arg = argv[index];
    const value = argv[index + 1];
    if (arg === "--out" && value) {
      opts.out = value;
      index += 1;
    } else if (arg === "--manifest" && value) {
      opts.manifest = value;
      index += 1;
    } else if (arg === "--require-pptx") {
      opts.requirePptx = true;
    } else if (arg === "--pptx" && value) {
      opts.pptx = value;
      index += 1;
    } else if (arg === "--source" && value && !value.startsWith("--")) {
      opts.sources.push(resolveArtifactPath(value));
      index += 1;
    } else if (arg === "--numeric-dates") {
      opts.numericDates = true;
    } else if (arg === "--summary") {
      opts.summary = true;
    } else if (arg === "--verify-only") {
      opts.verifyOnly = true;
    } else {
      usage();
    }
  }
  if (!opts.out || (!opts.requirePptx && (opts.pptx || opts.sources.length || opts.numericDates || opts.verifyOnly))) usage();
  return opts;
}

function readJson(filePath) {
  return JSON.parse(fs.readFileSync(filePath, "utf8"));
}

function writeJson(filePath, value) {
  fs.mkdirSync(path.dirname(filePath), { recursive: true });
  fs.writeFileSync(filePath, `${JSON.stringify(value, null, 2)}\n`, "utf8");
}

function hashJson(value) {
  return createHash("sha256").update(JSON.stringify(value)).digest("hex");
}

function refreshDeckContractReport(deckPath, reportPath, deckSpecReport) {
  const artifactRoot = path.dirname(deckPath);
  require("./artifact_delivery.js").declareScope(artifactRoot);
  const outlinePath = path.join(artifactRoot, "outline.json");
  let previous = {};
  try {
    const value = readJson(reportPath);
    if (value && typeof value === "object" && !Array.isArray(value)) previous = value;
  } catch (_error) {
    // A structurally valid deck can reconstruct the current contract receipt.
  }
  const deck = readJson(deckPath);
  const slides = Array.isArray(deck.slides) ? deck.slides : [];
  let outline = null;
  try {
    outline = readJson(outlinePath);
  } catch (_error) {
    outline = null;
  }
  const outlineSlides = outline && Array.isArray(outline.slides) ? outline.slides : [];
  const outlineIssues = deckSpecReport
    && deckSpecReport.outlineBinding
    && Array.isArray(deckSpecReport.outlineBinding.issues)
      ? deckSpecReport.outlineBinding.issues
      : [];
  const priorOutlineBinding = previous.outline_binding
    && typeof previous.outline_binding === "object"
    && !Array.isArray(previous.outline_binding)
      ? previous.outline_binding
      : {};
  const outlineBinding = outline
    ? {
      ...priorOutlineBinding,
      outline_file: outlinePath,
      outline_hash: hashJson(outline),
      source_mode: outline.source_mode || priorOutlineBinding.source_mode || null,
      page_count: outlineSlides.length,
      ok: outlineIssues.length === 0,
      issues: outlineIssues,
    }
    : null;
  const contractVersion = Math.max(2, Number(previous.contract_version || 1));
  const refreshed = {
    ...previous,
    ok: true,
    contract_version: contractVersion,
    deck_file: deckPath,
    slide_count: slides.length,
    layout_plan: slides.map(slide => slide.layout_id),
    deck_hash: hashJson(deck),
    outline_binding: outlineBinding,
    refreshed_by: "finalize_controlled_deck",
    issues: [],
    warnings: Array.isArray(previous.warnings) ? previous.warnings : [],
  };
  refreshed.contract_hash = hashJson({
    contract_version: contractVersion,
    theme_id: deck.theme_id || null,
    design: deck.design || null,
    layout_plan: refreshed.layout_plan,
    outline_binding: outlineBinding,
    truth_contract: deck.truth_contract || null,
  });
  writeJson(reportPath, refreshed);
  console.log(
    `${outlineIssues.length ? "FINALIZE_ADVISORY" : "FINALIZE_PASS"} `
    + `stage=deck_contract warnings=${outlineIssues.length}`
  );
  return outlineSlides;
}

function reportSummary(reportPath) {
  try {
    const report = readJson(reportPath);
    const issues = Array.isArray(report.issues)
      ? report.issues
      : Array.isArray(report.errors)
        ? report.errors
        : [];
    const warnings = Array.isArray(report.warnings)
      ? report.warnings
      : Number.isInteger(report.warnings)
        ? Array.from({ length: report.warnings }, () => "warning")
        : [];
    return { ok: report.ok === true, issues, warnings };
  } catch (_error) {
    return null;
  }
}

function correctionState(reportDir, deckPath) {
  try {
    const delivery = readJson(path.join(reportDir, "design_delivery.json"));
    if (delivery.status === "degraded" && delivery.terminal === true
      && typeof delivery.deck === "string"
      && path.resolve(delivery.deck) === path.resolve(deckPath)) return "used";
    const planHash = readJson(deckPath).design_plan?.plan_hash;
    if (!planHash || delivery.plan_hash !== planHash) return null;
    if (delivery.status === "correction_failed") return "failed";
    return delivery.correction_used === true ? "used" : null;
  } catch (_error) {
    return null;
  }
}

function tail(value, limit = 4000) {
  const text = String(value || "").trim();
  return text.length > limit ? text.slice(-limit) : text;
}

function fail(stage, result, reportPath = null) {
  const summary = reportPath ? reportSummary(reportPath) : null;
  console.error(`FINALIZE_STOP stage=${stage}`);
  if (summary && summary.issues.length) {
    console.error(JSON.stringify({ issues: summary.issues, warnings: summary.warnings }, null, 2));
  } else {
    const diagnostic = tail(`${result.stdout || ""}\n${result.stderr || ""}`);
    if (diagnostic) console.error(diagnostic);
  }
  if (failureContext) {
    const { deckPath, outputPath, reportDir, requirePptx } = failureContext;
    const quality = stage === "html_self_check" && summary
      ? renderQuality(readJson(reportPath), null) : null;
    const used = Boolean(correctionState(reportDir, deckPath));
    const progress = quality ? trackRepairProgress(reportDir, deckPath, quality, used) : null;
    // fail() always stops before export, so a requested PPTX does not exist yet.
    const next = quality && !quality.ok
      ? correctionNext(quality, used, progress, { pptxPending: Boolean(requirePptx) })
      : `Repair the reported ${stage} failure before retrying. Preserve existing artifacts; do not reset the deck.`;
    const qualityPath = path.join(reportDir, "render_quality.json");
    if (quality) writeJson(qualityPath, { ...quality, advisory: false,
      correction_required: !quality.ok && !used, repair_progress: progress, next });
    const payload = {
      ok: false, stage, blocking: true, delivery_status: "partial",
      deck: deckPath, html: fs.existsSync(outputPath) ? outputPath : null, pptx: null,
      requested_format: requirePptx ? "pptx" : "html",
      blocking_issues: summary?.issues.length ? summary.issues
        : [tail(result.error?.message || `${result.stdout || ""}\n${result.stderr || ""}`) || `${stage} failed`],
      warnings: summary?.warnings || [],
      correction_required: Boolean(quality && !quality.ok && !used),
      render_quality: quality, next,
      qa_reports: [reportPath, quality ? qualityPath : null].filter(Boolean),
    };
    writeJson(path.join(reportDir, "finalization.json"), payload);
    console.log(JSON.stringify(payload));
  }
  process.exit(Number.isInteger(result.status) && result.status !== 0 ? result.status : 1);
}

function runStage(stage, scriptName, args, reportPath = null) {
  const result = spawnSync(
    process.execPath,
    [path.join(__dirname, scriptName), ...args],
    {
      cwd: process.cwd(),
      env: process.env,
      encoding: "utf8",
      maxBuffer: 16 * 1024 * 1024,
    }
  );
  if (result.error || result.status !== 0) fail(stage, result, reportPath);
  const summary = reportPath ? reportSummary(reportPath) : null;
  if (reportPath && (!summary || !summary.ok)) fail(stage, result, reportPath);
  console.log(
    `FINALIZE_PASS stage=${stage}` +
    (summary ? ` warnings=${summary.warnings.length}` : "")
  );
}

function runDeckSpecStage(deckPath, reportPath) {
  const result = spawnSync(
    process.execPath,
    [
      path.join(__dirname, "validate_deck_spec.js"),
      deckPath,
      "--report",
      reportPath,
    ],
    {
      cwd: process.cwd(),
      env: process.env,
      encoding: "utf8",
      maxBuffer: 16 * 1024 * 1024,
    }
  );
  let report = null;
  try {
    report = readJson(reportPath);
  } catch (_error) {
    report = null;
  }
  if (!result.error && result.status === 0 && report && report.ok === true) {
    console.log(
      `FINALIZE_PASS stage=deck_spec warnings=${Array.isArray(report.warnings) ? report.warnings.length : 0}`
    );
    return report;
  }

  const structuralIssues = report && Array.isArray(report.structuralIssues)
    ? report.structuralIssues
    : null;
  const outlineIssues = report
    && report.outlineBinding
    && Array.isArray(report.outlineBinding.issues)
      ? report.outlineBinding.issues
      : [];
  const semanticOnly = Boolean(
    !result.error
    && result.status === 1
    && report
    && structuralIssues
    && structuralIssues.length === 0
    && outlineIssues.length > 0
    && (!report.designContract || report.designContract.ok !== false)
  );
  const allowOutlineBindingDraft =
    process.env.BOX_AGENT_ALLOW_DEGRADED_OUTLINE_BINDING === "1";
  if (!semanticOnly || !allowOutlineBindingDraft) {
    fail("deck_spec", result, reportPath);
  }

  const normalized = {
    ...report,
    ok: true,
    advisory: true,
    delivery_policy: "allow_outline_binding_draft",
    degraded_reason: "outline_binding",
    issues: [],
    warnings: [
      ...new Set([
        ...(Array.isArray(report.warnings) ? report.warnings : []),
        ...outlineIssues,
      ]),
    ],
  };
  writeJson(reportPath, normalized);
  console.log(
    `FINALIZE_ADVISORY stage=deck_spec warnings=${normalized.warnings.length}`
  );
  return normalized;
}

function runAdvisoryStage(stage, scriptName, args, reportPath) {
  let previousMtime = null;
  try {
    previousMtime = fs.statSync(reportPath).mtimeMs;
  } catch (_error) {
    // The advisory may be running for the first time.
  }
  const result = spawnSync(
    process.execPath,
    [path.join(__dirname, scriptName), ...args],
    {
      cwd: process.cwd(),
      env: process.env,
      encoding: "utf8",
      maxBuffer: 16 * 1024 * 1024,
    }
  );
  let report = null;
  let reportIsFresh = false;
  try {
    report = readJson(reportPath);
    reportIsFresh = previousMtime === null
      || fs.statSync(reportPath).mtimeMs !== previousMtime;
  } catch (_error) {
    report = null;
  }
  const summary = reportIsFresh ? reportSummary(reportPath) : null;
  const diagnostic = tail(
    result.error
      ? result.error.message
      : `${result.stdout || ""}\n${result.stderr || ""}`
  );
  const warnings = [
    ...(summary ? summary.warnings : []),
    ...(summary ? summary.issues : []),
  ];
  if ((result.error || result.status !== 0 || !summary) && diagnostic) {
    warnings.push(`${stage} advisory could not complete cleanly: ${diagnostic}`);
  }
  const normalized = {
    ...(report && typeof report === "object" && !Array.isArray(report) ? report : {}),
    ok: true,
    advisory: true,
    issues: [],
    warnings: [...new Set(warnings)],
  };
  writeJson(reportPath, normalized);
  console.log(`FINALIZE_ADVISORY stage=${stage} warnings=${normalized.warnings.length}`);
  return normalized;
}

function runPostRenderStage(stage, scriptName, args, reportPath, strict = false) {
  let previousMtime = null;
  try {
    previousMtime = fs.statSync(reportPath).mtimeMs;
  } catch (_error) {
    // The post-render check may be running for the first time.
  }
  const result = spawnSync(
    process.execPath,
    [path.join(__dirname, scriptName), ...args],
    {
      cwd: process.cwd(),
      env: process.env,
      encoding: "utf8",
      maxBuffer: 16 * 1024 * 1024,
    }
  );
  let report = null;
  let reportIsFresh = false;
  try {
    report = readJson(reportPath);
    reportIsFresh = previousMtime === null || fs.statSync(reportPath).mtimeMs !== previousMtime;
  } catch (_error) {
    report = null;
  }
  const summary = reportIsFresh ? reportSummary(reportPath) : null;
  if (!result.error && result.status === 0 && summary && summary.ok) {
    console.log(`FINALIZE_PASS stage=${stage} warnings=${summary.warnings.length}`);
    return report;
  }
  if (strict) fail(stage, result, reportIsFresh ? reportPath : null);
  if (reportIsFresh && report?.editor?.paletteCompliance?.enforced
    && report.editor.paletteCompliance.failures.length) {
    fail("palette_contract", { status: 1, stdout: "", stderr: JSON.stringify(report.editor.paletteCompliance.failures.slice(0, 12)) });
  }

  const diagnostic = tail(
    result.error
      ? result.error.message
      : `${result.stdout || ""}\n${result.stderr || ""}`
  );
  const warnings = [
    ...(summary ? summary.warnings : []),
    ...(summary ? summary.issues : []),
  ];
  if (!summary) {
    warnings.push(
      diagnostic || `${stage} did not produce a fresh QA report`
    );
  }
  const normalized = {
    ...(report && typeof report === "object" && !Array.isArray(report) ? report : {}),
    ok: true,
    advisory: true,
    degraded_reason: stage,
    issues: [],
    warnings: [...new Set(warnings)],
  };
  writeJson(reportPath, normalized);
  console.log(`FINALIZE_ADVISORY stage=${stage} warnings=${normalized.warnings.length}`);
  return normalized;
}

function checkPptx(candidate, slides, opts, htmlPages) {
  const python = process.env.BOX_AGENT_PYTHON;
  if (!python) return { package: "unverified", reason: "Managed Python unavailable" };
  const html = htmlPages?.map((page, index) => ({
    ...page, outline_page: slides[index]?.source_outline_page, item_range: slides[index]?.source_outline_item_range,
  }));
  const result = spawnSync(python, [
    path.join(__dirname, "validate_pptx_package.py"), candidate, "--json", "--review-input",
    ...opts.sources.flatMap(source => ["--source", source]),
    ...(opts.numericDates ? ["--numeric-dates"] : []),
  ], { encoding: "utf8", timeout: 30000, maxBuffer: 16 * 1024 * 1024,
    input: JSON.stringify({ html, outline: opts.outline, request: requestText() }) });
  if (result.error || ![0, 1].includes(result.status)) {
    return { package: "unverified", reason: result.error?.message || tail(result.stderr) || "PPTX checker failed" };
  }
  let review;
  try {
    review = JSON.parse(result.stdout);
  } catch {
    return { package: "unverified", reason: tail(result.stderr) || "Missing PPTX report" };
  }
  if (review?.package === "invalid") throw new Error(review.errors.join("; "));
  if (review?.package !== "valid" || !Array.isArray(review.pages) ||
      !Array.isArray(review.findings) || !review.number_review?.status) {
    return { package: "unverified", reason: "Incomplete PPTX report" };
  }
  if (review.slide_count !== slides.length || review.pages.length !== slides.length) {
    throw new Error("PPTX page count differs from the current deck");
  }
  const compact = text => text.replace(/\s+/g, "");
  slides.forEach((slide, index) => {
    const expected = compact(slide.notes || "");
    if (expected && !compact(review.pages[index].notes.join("")).includes(expected)) {
      review.findings.push({ page: index + 1, issue: "speaker notes differ from the source slide" });
    }
  });
  return review;
}

function exportRequiredPptx(htmlPath, pptxPath, slides, reportDir, opts) {
  const slideCount = slides.length;
  let temporaryDir;
  try {
    fs.mkdirSync(path.dirname(pptxPath), { recursive: true });
    temporaryDir = fs.mkdtempSync(path.join(path.dirname(pptxPath), ".pptx-export-"));
    const candidate = path.join(temporaryDir, "deck.pptx");
    const result = spawnSync(
      process.execPath,
      [path.join(__dirname, "html_to_editable_pptx.js"), htmlPath, candidate,
        "--out", path.join(reportDir, "export-previews"), "--readback"],
      { cwd: process.cwd(), encoding: "utf8", env: process.env, maxBuffer: 16 * 1024 * 1024 }
    );
    if (result.error || result.status !== 0) {
      throw new Error(result.error?.message || tail(result.stderr || result.stdout) || `Exporter exited ${result.status}`);
    }
    if (!fs.existsSync(candidate) || !fs.statSync(candidate).isFile() || fs.statSync(candidate).size === 0) {
      throw new Error("Exporter did not create a nonempty PPTX file");
    }
    const receipt = JSON.parse(result.stdout.slice(result.stdout.lastIndexOf("\n{") + 1));
    if (receipt.pptx !== candidate || receipt.bytes !== fs.statSync(candidate).size || receipt.slideCount !== slideCount) {
      throw new Error("Exported PPTX file size or page count does not match the current deck");
    }
    const review = checkPptx(candidate, slides, opts, receipt.html_pages);
    // Export into a fresh sibling directory: an old delivery is never mistaken
    // for this run's output, and stays intact if conversion or validation fails.
    fs.renameSync(candidate, pptxPath);
    if (result.stderr) console.error(result.stderr.trim());
    console.log(`FINALIZE_PASS stage=pptx file=${pptxPath} slides=${receipt.slideCount}`);
    let previews = [];
    try {
      if (Array.isArray(receipt.previews) && receipt.previews.length === slideCount
        && receipt.previews.every((file, index) => typeof file === "string"
          && path.resolve(file) === path.join(reportDir, "export-previews", `slide-${String(index + 1).padStart(2, "0")}.png`)
          && fs.existsSync(file) && fs.statSync(file).isFile())) {
        previews = receipt.previews;
      }
    } catch (_error) {
      // Optional previews cannot withhold a successfully exported PPTX.
    }
    return { error: null, previews, review, visualChanges: receipt.visual_changes };
  } catch (error) {
    const message = error.message || String(error);
    console.error(`FINALIZE_STOP stage=pptx ${message}`);
    return { error: message, previews: [] };
  } finally {
    if (temporaryDir) fs.rmSync(temporaryDir, { recursive: true, force: true });
  }
}

function fileDigest(file) {
  try {
    if (!fs.statSync(file).isFile()) return null;
    return createHash("sha256").update(fs.readFileSync(file)).digest("hex");
  } catch { return null; }
}

// Read the files at their final paths. Never regenerate, republish or replace the export report.
function verifyDelivery(deckPath, html, pptx, opts, previous) {
  const paths = reviewPaths(html, pptx);
  const files = { html: fileDigest(html), pptx: fileDigest(pptx) };
  const missing = Object.keys(files).filter(name => !files[name]);
  const changed = Object.keys(files).filter(name => files[name] && files[name] !== previous?.files?.[name]);
  const issues = [];
  let htmlPages;
  if (files.html) {
    const result = spawnSync(process.execPath, [
      path.join(__dirname, "html_to_editable_pptx.js"), html, pptx, "--readback-only",
    ], { encoding: "utf8", timeout: 60000, maxBuffer: 16 * 1024 * 1024 });
    try {
      if (result.status !== 0) throw new Error(result.error?.message || tail(result.stderr));
      htmlPages = JSON.parse(result.stdout.trim().split("\n").pop()).html_pages;
    } catch (error) { issues.push(`HTML readback unavailable: ${error.message}`); }
  }
  let review;
  if (files.pptx) {
    try { opts.outline = readJson(path.join(path.dirname(deckPath), "outline.json")).slides; }
    catch { opts.outline = []; }
    try { review = checkPptx(pptx, readJson(deckPath).slides, opts, htmlPages); }
    catch (error) { issues.push(error.message); }
  }
  const ok = !missing.length && !paths.mismatches.length && !issues.length && review?.package === "valid";
  console.log(JSON.stringify({ ok, stage: "readback", html, pptx, path_review: paths, changed_files: changed,
    readback_status: ok ? "available" : "partial",
    missing_files: missing, issues, pptx_review: review,
    next: "Use these current files and findings. Earlier checks do not cover changed files or layout changes." }));
}

function main() {
  const opts = parseArgs(process.argv.slice(2));
  const deckPath = resolveArtifactPath(opts.deck);
  const outputPath = resolveArtifactPath(opts.out);
  const pptxPath = opts.requirePptx
    ? resolveArtifactPath(opts.pptx || path.join(path.dirname(outputPath), `${path.parse(outputPath).name}.pptx`))
    : null;
  assertDistinctArtifactPaths(deckPath, outputPath, "HTML output");
  if (pptxPath) {
    assertDistinctArtifactPaths(deckPath, pptxPath, "PPTX output");
    assertDistinctArtifactPaths(outputPath, pptxPath, "PPTX output");
    for (const source of opts.sources) {
      assertDistinctArtifactPaths(source, outputPath, "HTML output");
      assertDistinctArtifactPaths(source, pptxPath, "PPTX output");
    }
  }
  const artifactRoot = path.dirname(deckPath);
  const manifestPath = opts.manifest
    ? resolveArtifactPath(opts.manifest)
    : path.join(artifactRoot, "assets", "generated", "manifest.json");
  const reportDir = path.join(artifactRoot, "qa");
  const finalReport = path.join(reportDir, "finalization.json");
  if (opts.verifyOnly) {
    let previous;
    try { previous = readJson(finalReport); } catch { /* No usable previous receipt. */ }
    return verifyDelivery(deckPath, outputPath, pptxPath, opts, previous);
  }
  const paths = reviewPaths(outputPath, pptxPath);
  failureContext = { deckPath, outputPath, reportDir, requirePptx: opts.requirePptx };
  const reports = {
    contract: path.join(reportDir, "deck_contract.json"),
    review: path.join(reportDir, "design_review_check.json"),
    spec: path.join(reportDir, "deck_spec.json"),
    truth: path.join(reportDir, "truth_check.json"),
    image: path.join(reportDir, "image_manifest.json"),
    html: path.join(reportDir, "html_self_check.json"),
    runtime: path.join(reportDir, "runtime_probe.json"),
  };
  const researchAudit = path.join(reportDir, "research_handoff_check.json");
  if (fs.existsSync(researchAudit)) reports.research = researchAudit;
  fs.mkdirSync(reportDir, { recursive: true });

  // Assets can finish after the content patch. Bind them in this same compile
  // invocation, before validation and rendering, without replacing chosen media.
  const mediaBindings = [];
  let deck = null;
  try {
    deck = readJson(deckPath);
  } catch (_error) {
    // The existing deck-spec stage owns invalid/missing document diagnostics.
  }
  if (deck && Array.isArray(deck.slides)) {
    reconcileReadyManifestMedia(deck, deckPath, mediaBindings, {
      manifestPath,
      onlyMissing: true,
    });
    if (mediaBindings.length) writeJson(deckPath, deck);
  }

  const deckSpecReport = runDeckSpecStage(deckPath, reports.spec);
  const numericGaps = deckSpecReport.outlineBinding?.numericGaps || [];
  opts.outline = refreshDeckContractReport(deckPath, reports.contract, deckSpecReport);
  const designReviewReport = runAdvisoryStage(
    "design_review",
    "design_review_receipt.js",
    [deckPath, "validate", "--report", reports.review],
    reports.review,
  );
  let manifestMode = "auto";
  try {
    const manifest = readJson(manifestPath);
    if (manifest && manifest.mode === "creative_image_mode") {
      manifestMode = "creative_image_mode";
    }
  } catch (_error) {
    // The manifest validator below writes the actionable missing/invalid report.
  }
  const imageArgs = [manifestPath];
  if (manifestMode === "creative_image_mode") {
    imageArgs.push("--mode", "creative_image_mode", "--min-generated", "1");
  }
  imageArgs.push("--deck", deckPath, "--report", reports.image);
  const imageReport = runAdvisoryStage(
    "image_manifest",
    "validate_image_manifest.js",
    imageArgs,
    reports.image
  );

  runStage("render", "render_deck_html.js", [deckPath, "--out", outputPath]);
  if (!fs.existsSync(outputPath) || fs.statSync(outputPath).size === 0) {
    fail("render", { status: 1, stdout: "", stderr: `Missing output: ${outputPath}` });
  }
  const htmlReport = runPostRenderStage(
    "html_self_check",
    "html_self_check.js",
    [
      outputPath,
      "--dom-to-pptx",
      "--allow-local-images",
      "--report",
      reports.html,
    ],
    reports.html,
    opts.requirePptx
  );
  runAdvisoryStage(
    "truth",
    "validate_deck_truth.js",
    [deckPath, "--report", reports.truth, ...opts.sources.flatMap(source => ["--source", source])],
    reports.truth
  );
  const runtimeReport = runPostRenderStage(
    "runtime_probe",
    "probe_deck_runtime.js",
    [outputPath, "--viewport", "1440x900", "--report", reports.runtime],
    reports.runtime
  );
  let imageLayoutReport = null;
  try {
    const manifest = readJson(manifestPath);
    const imagePlan = Array.isArray(manifest) ? manifest : manifest.image_plan;
    if (Array.isArray(imagePlan) && imagePlan.some(item => item && item.layout_contract)) {
      reports.imageLayout = path.join(reportDir, "image_layout_contract.json");
      imageLayoutReport = runPostRenderStage(
        "image_layout_contract", "validate_image_layout_contract.js",
        [outputPath, manifestPath, "--report", reports.imageLayout], reports.imageLayout
      );
    }
  } catch (error) {
    // Missing or invalid manifests are already covered by image_manifest.
    console.warn(`Image layout contract inspection skipped: ${error.message}`);
  }

  const quality = renderQuality(htmlReport, runtimeReport);
  reports.quality = path.join(reportDir, "render_quality.json");
  const correction = correctionState(reportDir, deckPath);
  const used = Boolean(correction);
  const repairProgress = trackRepairProgress(reportDir, deckPath, quality, used);
  // Keep the previous delivery intact while another bounded repair is needed.
  // Once repairs stop, still export the final draft with its known limitations.
  const exportDeferred = Boolean(pptxPath && !quality.ok && (!used || repairProgress?.repair_allowed));
  const exported = pptxPath && !exportDeferred
    ? exportRequiredPptx(outputPath, pptxPath, deck.slides, reportDir, opts)
    : { error: null, previews: [] };
  const exportError = exported.error;
  const review = exported.review;
  const unverified = review && (review.package !== "valid" || review.number_review.status === "unverified");
  const content = review?.content_review;
  const checkContent = content && content.status !== "compared";
  const needsReview = unverified || review?.number_review.status === "review" || review?.findings.length > 0 || checkContent;
  const pptxPending = Boolean(exportError || exportDeferred);
  const qualityNext = correctionNext(quality, used, repairProgress, { pptxPending })
    || (correction === "failed" && !pptxPending
      ? "Design correction failed for the retained plan. Report partial with the unresolved visual check and affected pages. Do not restart design."
      : null);
  writeJson(reports.quality, { ...quality, advisory: false,
    correction_required: !quality.ok && !used, repair_progress: repairProgress, next: qualityNext });
  if (!quality.ok) {
    console.error(`FINALIZE_FAIL stage=render_quality pages=${quality.affected_pages.join(",")} report=${reports.quality}`);
    console.error(qualityNext);
  }
  const warningCount = Object.values(reports)
    .map(reportSummary)
    .filter(Boolean)
    .reduce((total, report) => total + report.warnings.length, 0);
  const degradedStages = [
    correction === "failed" ? "design_correction" : null,
    deckSpecReport.advisory === true ? "deck_spec" : null,
    imageReport.warnings.length > 0 ? "image_manifest" : null,
    designReviewReport.warnings.length > 0 ? "design_review" : null,
    htmlReport.advisory === true ? "html_self_check" : null,
    runtimeReport.advisory === true
      || (runtimeReport.editor?.componentContrast?.failures?.length || 0) > 0
      ? "runtime_probe" : null,
    imageLayoutReport?.advisory === true ? "image_layout_contract" : null,
    !quality.ok ? "render_quality" : null,
    unverified ? "pptx_review" : null,
  ].filter(Boolean);
  const blockingImageIssues = Array.isArray(imageReport.blockingIssues)
    ? imageReport.blockingIssues
    : [];
  const degraded = degradedStages.length > 0 || !quality.ok;
  const deliveryStatus = pptxPending || paths.mismatches.length ? "partial" : blockingImageIssues.length > 0
    ? "incomplete"
    : degraded ? "degraded" : "complete";
  const { publishArtifact } = require("./artifact_delivery.js");
  publishArtifact(outputPath);
  if (pptxPath && !pptxPending) publishArtifact(pptxPath);
  const reviewNext = needsReview
    ? "Check the named pptx_review findings against the source. Unmatched wording may be a valid summary. Correct confirmed errors in the shared deck and re-export both formats."
    : null;
  const payload = {
    ok: !exportError && quality.ok,
    stage: exportError ? "pptx" : !quality.ok ? "render_quality" : "complete",
    blocking: Boolean(exportError || !quality.ok),
    deck: deckPath,
    html: outputPath,
    pptx: pptxPending ? null : pptxPath,
    pptx_review: review,
    path_review: paths,
    files: { html: fileDigest(outputPath), pptx: pptxPath && !pptxPending ? fileDigest(pptxPath) : null },
    visual_changes: exported.visualChanges,
    pptx_export_deferred: exportDeferred,
    requested_format: opts.requirePptx ? "pptx" : "html",
    source_previews: exported.previews,
    preview_source: exported.previews.length ? "html" : null,
    media_bindings: mediaBindings,
    qa_reports: Object.values(reports),
    warnings: warningCount + (review?.findings?.length || 0) + (review?.number_review?.status === "review" ? 1 : 0)
      + (checkContent ? 1 : 0),
    degraded,
    degraded_stages: degradedStages,
    render_quality: quality,
    correction_required: !quality.ok && !used,
    repair_progress: repairProgress,
    numeric_gaps: numericGaps,
    next: qualityNext || (paths.mismatches.length && !exportError
      ? "Compare path_review.requested with the original delivery request. Use its exact paths for --out and --pptx. Do not overwrite inputs."
      : null) || reviewNext || (!exportError && numericGaps.length
      ? "Check numeric_gaps against the requested page contents. Restore missing data on its assigned page. Keep intentional summaries."
      : null),
    blocking_issues: [...quality.issues.map(issue => `Page ${issue.page}: ${issue.detail}`),
      ...blockingImageIssues, ...(exportError ? [`PPTX export failed: ${exportError}`] : [])],
    delivery_status: deliveryStatus,
  };
  writeJson(finalReport, payload);
  // Limit only the console copy. Keep findings for every page and complete evidence on disk.
  if (review?.pages && JSON.stringify(review.pages).length > 8000) {
    const { pages, ...summary } = review;
    payload.pptx_review = { ...summary, pages_in: finalReport, omitted_pages: pages.length };
  }
  if (opts.summary) {
    payload.report = finalReport;
    delete payload.files;
    delete payload.source_previews;
    delete payload.preview_source;
    delete payload.qa_reports;
    if (content) {
      payload.pptx_review = { ...payload.pptx_review, content_review: summarizeContent(content) };
    }
  }
  console.log(JSON.stringify(payload));
  if (exportError || !quality.ok) process.exitCode = 1;
}

function summarizeContent(content) {
  // Summarize long evidence lists only on stdout. Preserve counts and every item in the report.
  const limit = items => items?.length > 5 || JSON.stringify(items || []).length > 1000
    ? { count: items.length, excerpt: JSON.stringify(items.slice(0, 5)).slice(0, 900) } : items;
  return { ...content, gaps: limit(content.gaps), differences: limit(content.differences),
    sources: content.sources?.map(source => ({ ...source, unmatched: limit(source.unmatched),
      pptx_only_missing: limit(source.pptx_only_missing), html_only_missing: limit(source.html_only_missing) })) };
}

try {
  main();
} catch (error) {
  console.error(error && error.stack ? error.stack : String(error));
  process.exit(1);
}
