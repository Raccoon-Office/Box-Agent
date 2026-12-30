#!/usr/bin/env node
"use strict";

const fs = require("fs");
const path = require("path");
const { spawnSync } = require("child_process");
const core = require("./deck_spec_core.js");
const plans = require("./design_plan_core.js");
const { analyzeOutlineLayoutIntent, outlineQuantitativeEvidenceCount } = require("./outline_layout_contract.js");
const { inferPreferences, inferTheme } = require("./theme_selection_core.js");

function write(file, value) {
  fs.mkdirSync(path.dirname(file), { recursive: true });
  fs.writeFileSync(file, `${JSON.stringify(value, null, 2)}\n`);
}
function writeCorrection(file, value) {
  fs.mkdirSync(path.dirname(file), { recursive: true });
  // Keep complete correction decisions within the default read_file page.
  // One field per line retains valid JSON without expanding nested catalogs.
  fs.writeFileSync(file, `{\n${Object.entries(value).map(([key, item]) => `${JSON.stringify(key)}:${JSON.stringify(item)}`).join(",\n")}\n}\n`);
}
const hasHttpUrl = value => typeof value === "string" && /https?:\/\/\S+/i.test(value);
const URL_CITED_RECOVERY_WARNING = "Recovery retained URL-cited slide evidence from outline.json without automated verification against a research report or cited pages.";

function outlineNumberReview(file, outline) {
  // Reuse the export checker before layout. This advisory never consumes a repair attempt.
  const python = process.env.BOX_AGENT_PYTHON;
  if (!python || !JSON.stringify(outline.slides || []).includes("÷")) return;
  const checker = path.resolve(__dirname, "../../../presentation-design/skills/sn-ppt-dsl/scripts/check_numbers.py");
  const result = spawnSync(python, ["-I", "-B", "-X", "utf8", checker, file],
    { encoding: "utf8", timeout: 3000, maxBuffer: 64 * 1024, windowsHide: true });
  if (result.status !== 1 || !result.stdout) return;
  try {
    const review = JSON.parse(result.stdout);
    if (review.status === "review") return review.message;
  } catch (_) { /* Optional preview only. The saved presentation still requires validation. */ }
}

function selectedResearchFacts(outline, checked) {
  if (checked?.ok !== true || checked.repair_required
    || String(outline.source_mode || "").trim() !== "public_authoritative_research"
    || core.runtimeSourceBinding().strict) return [];
  const entries = [...new Set((outline.slides || [])
    .flatMap(slide => Array.isArray(slide?.evidence) ? slide.evidence : [])
    .filter(value => typeof value === "string" && value.trim())
    .map(value => value.trim()))];
  return checked.researchHandoff ? entries : entries.filter(hasHttpUrl);
}
function shortlistCatalog(input, recommendation) {
  if (!input.source_text) return null;
  const requested = input.outline.design_requirements?.theme_id;
  const requestedTheme = typeof requested === "string" && requested && input.source_text.includes(requested)
    ? requested : null;
  if (!requestedTheme && recommendation.confidence !== "high") return null;

  const themeIds = requestedTheme ? [requestedTheme.split("@")[0]]
    : recommendation.ranking.slice(0, 3).map(item => item.theme_id);
  const style = input.user_constraints?.style_overrides || {};
  const preferences = inferPreferences(input.source_text);
  const themes = themeIds.map(id => input.catalog.themes.find(theme => theme.id === id)).filter(theme => {
    if (!theme || (!requestedTheme && theme.selection?.fallback)) return false;
    if (style.shadow === "off" && theme.visual_traits.shadow !== "none") return false;
    if ((preferences.wants_light || preferences.rejects_dark) && theme.selection?.scheme?.includes("dark")) return false;
    return style.radius !== "square" || core.getTheme(theme.id).shape.radius_medium === 0;
  });
  if (themes[0]?.id !== themeIds[0]) return null;

  const layoutIds = new Set(input.outline.slides.flatMap(slide => {
    const intent = analyzeOutlineLayoutIntent(slide, input.outline.source_mode, { userSourceText: input.source_text });
    return [core.normalizeLayoutId(slide.layout), ...(intent?.allowed_layout_ids || [])];
  }));
  const layouts = input.catalog.layouts.filter(layout => layoutIds.has(layout.id));
  return layouts.length ? { themes, layouts, requestedTheme } : null;
}

function outlinePage(input, page) {
  const slide = input.outline.slides[page - 1];
  return {
    page, title: slide.title, message: slide.message, bullets: slide.bullets,
    layout_hint: slide.layout,
    visual_hint: slide.visual,
    hard_requirements: slide.hard_requirements,
    quantitative_evidence_count: outlineQuantitativeEvidenceCount(slide, input.outline.source_mode),
  };
}

function writeInput(file, input, root) {
  const requestDir = path.join(root, "qa", "design", input.input_hash);
  const detailDir = path.join(requestDir, "catalog");
  const briefPath = path.join(requestDir, "brief.json");
  const requestMeta = path.join(requestDir, "request.json");
  const persist = () => {
    input.request_file = briefPath;
    if (!fs.existsSync(requestMeta)) write(requestMeta, { created_at: Date.now() });
    input.request_created_at = JSON.parse(fs.readFileSync(requestMeta, "utf8")).created_at;
    const { catalog, ...metadata } = input;
    write(file, metadata);
    require("./design_recovery.js").fallback(input, root, "Design pending; baseline generated from validated outline", 0);
  };
  // These packets are the source-bound snapshot read by the designer. Changing
  // advisory hints must not rewrite their hashes or reset the attempt budget.
  if (fs.existsSync(briefPath)) { persist(); return; }
  const directory = input.catalog;
  const sourceRecommendation = input.source_text
    ? inferTheme(directory.themes, { source_text: input.source_text }) : null;
  const recommendation = sourceRecommendation?.confidence === "high" ? sourceRecommendation
    : inferTheme(directory.themes, { title: input.title, outline: input.outline, source_text: input.source_text });
  const shortlist = shortlistCatalog(input, recommendation);
  for (const theme of directory.themes) write(path.join(detailDir, "themes", `${theme.id}.json`), theme);
  for (const layout of directory.layouts) write(path.join(detailDir, "layouts", `${layout.id}.json`), layout);
  for (const palette of directory.palettes || []) write(path.join(detailDir, "palettes", `${palette.id}.json`), palette);
  write(path.join(detailDir, "palettes", "color-harmony-rules.json"), directory.harmony_rules);
  // Independent reads must fit the tool-result context, not just its file limit.
  // One record per line keeps indices searchable and permits line pagination.
  const packets = (kind, records, maxBytes = 7000) => {
    if (!records.length) return [];
    const groups = [[]];
    for (const record of records) {
      const group = groups.at(-1);
      if (group.length && JSON.stringify([...group, record]).length > maxBytes) groups.push([]);
      groups.at(-1).push(record);
    }
    return groups.map((group, index) => {
      const packet = path.join(requestDir, `${kind}-${index + 1}.json`);
      const body = `[\n${group.map(item => JSON.stringify(item)).join(",\n")}\n]\n`;
      fs.writeFileSync(packet, body);
      return { path: packet, sha256: require("crypto").createHash("sha256").update(body).digest("hex") };
    });
  };
  const contentFiles = packets("pages", input.outline.slides.map((_, index) => outlinePage(input, index + 1)));
  const themeIndexEntry = theme => ({
    id: theme.id,
    description: theme.description,
    mood_keywords: theme.selection?.mood_keywords || [],
    traits: Object.fromEntries(["canvas", "heading", "shadow", "display_font", "body_font"].map(key => [key, theme.visual_traits?.[key]])),
    fit: theme.selection?.industry_fit || [],
  });
  const themeIndex = directory.themes.map(themeIndexEntry);
  const layoutIndex = directory.layouts.map(layout => ({
    id: layout.id, label: layout.label, roles: layout.roles,
    visual_options: layout.visual_options,
  }));
  // Candidate records extend the same index entries with the full design contract.
  const themes = shortlist
    ? shortlist.themes.map(theme => ({ ...theme, ...themeIndexEntry(theme) }))
    : themeIndex;
  const themeFiles = packets("themes", themes);
  const layoutFiles = packets("layouts", shortlist?.layouts || layoutIndex);
  const catalogFiles = shortlist ? {
    theme_catalog_files: packets("catalog-themes", themeIndex).map(item => item.path),
    layout_catalog_files: packets("catalog-layouts", layoutIndex).map(item => item.path),
  } : {};
  const paletteFiles = packets("palettes", directory.palettes || []);
  const harmonyFiles = packets("harmony", [directory.harmony_rules]);
  const profileFiles = packets("profiles", directory.brand_profiles || []);
  const requiredFiles = [...contentFiles, ...themeFiles, ...layoutFiles];
  if (!shortlist) requiredFiles.push(...paletteFiles, ...harmonyFiles, ...profileFiles);
  const brief = {
    title: input.title, goal: input.outline.deck_goal, audience: input.outline.audience,
    tone: input.outline.tone, source_text: input.source_text, user_constraints: input.user_constraints,
    theme_recommendation: { theme_id: shortlist?.requestedTheme || recommendation.theme_id,
      confidence: shortlist?.requestedTheme ? "high" : recommendation.confidence,
      matched_signals: shortlist?.requestedTheme ? [] : recommendation.matched_signals },
    subject_profile: require("./subject_visual_core.js").inferSubjectProfile(
      { title: input.title, outline: input.outline, source_text: input.source_text }),
    page_count: input.outline.slides.length,
    content_files: contentFiles.map(item => item.path),
    theme_index_files: themeFiles.map(item => item.path),
    layout_index_files: layoutFiles.map(item => item.path),
    palette_index_files: paletteFiles.map(item => item.path),
    harmony_rule_files: harmonyFiles.map(item => item.path),
    profile_index_files: profileFiles.map(item => item.path),
    required_read_files: requiredFiles,
    ...catalogFiles,
    details_directory: detailDir,
    reading_policy: shortlist
      ? "Read the required packets completely. The shortlisted theme and layout packets include their full contracts. Use the full catalog indices only if the candidates cannot express the requested style, page content or media needs. Read optional palette/profile references as needed. Return exactly page_count slides."
      : "Read every listed content/index file completely. Then shortlist at most 3 themes from traits and audience; read only shortlisted themes and chosen layout details using details_directory/themes/<id>.json and details_directory/layouts/<id>.json. Do not search the entire catalog. Final output must have exactly page_count slides.",
    visual_requirements: { fields: require("./theme_match.js").OPTIONS, allow_plain_fallback: "false for explicit user visual requirements", policy: "User constraints are hard filters; inferred preferences are advisory. Use any for unconstrained fonts. Verify all five traits, retaining registered fonts and fixed colors. Allowed no-match fallback uses plain-neutral, preserving palette and layouts. See design-role.md for subject identity and selection policy." },
    palette_contract: { version: 2, required_roles: ["background", "text", "primary", "accent", "secondary"],
      required_usage: "accent_usage: sparse | balanced | dominant",
      policy: "Return exact #RRGGBB values for every role, including theme defaults. User colors remain locked; fill missing roles only. User palettes default to sparse accent usage unless explicitly specified." },
    palette_sources: { harmony_rules: "Read harmony_rule_files for deterministic primary-color completion; palette_harmony.js is the programmatic equivalent.",
      premium_presets: paletteFiles.map(item => item.path),
      policy: "Use a premium preset for an explicitly requested高级感 mood; use harmony rules to complete missing roles and run contrast checks." },
  };
  // The entry point contains the read plan, never the expanded catalog.
  fs.mkdirSync(requestDir, { recursive: true });
  if (!fs.existsSync(briefPath)) fs.writeFileSync(briefPath, `${JSON.stringify(brief)}\n`);
  persist();
}
function accept(inputPath, planPath) {
  const { input, root, outlineFile } = plans.readInput(inputPath);
  // readInput may use the saved, hash-bound request when this CLI has no host
  // source environment. Keep that same boundary for recovery and child checks.
  if (!core.runtimeSourceBinding().available && input.source_text) {
    process.env.BOX_AGENT_SOURCE_TEXT_B64 = Buffer.from(input.source_text, "utf8").toString("base64");
  }
  // readInput checks the current outline/hash first. Rebuild citations from the
  // validated outline and its recorded handoff, never from editable metadata.
  let checked;
  try { checked = JSON.parse(fs.readFileSync(path.join(root, "qa", "outline_check.json"), "utf8")); } catch (_) {}
  if (checked?.outline === outlineFile && selectedResearchFacts(input.outline, checked).length) {
    const checkArgs = [path.join(__dirname, "validate_outline.js"), outlineFile];
    if (checked.researchHandoff) checkArgs.push("--research-handoff", checked.researchHandoff);
    const result = spawnSync(process.execPath, checkArgs, {
      encoding: "utf8", maxBuffer: 16 * 1024 * 1024,
    });
    // No --repair-flow or --report: this check cannot rewrite the outline or
    // spend/reset repair attempts. Changed or unreadable research fails closed.
    let current;
    try { current = JSON.parse(result.stdout); } catch (_) {}
    if (result.status === 0 && current?.ok === true && !current.evidence_resolved) {
      input.research_facts = selectedResearchFacts(input.outline, current);
      if (!checked.researchHandoff && input.research_facts.length) {
        input.recovery_warnings = [...(input.recovery_warnings || []), URL_CITED_RECOVERY_WARNING];
      }
    } else {
      input.recovery_warnings = [checked.researchHandoff
        ? "The saved research handoff no longer validates the unchanged evidence selection; recovery omitted research citations. Inspect the handoff before presenting sourced claims."
        : "The saved outline no longer validates the unchanged evidence selection; recovery omitted research citations. Inspect the outline before presenting sourced claims."];
    }
  }
  const source = require("./design_response_source.js");
  const responses = source.findResponses(input, root);
  const recovery = require("./design_recovery.js");
  if (!responses.length) return recovery.fallback(input, root, "No completed designer response; using validated outline");
  const selected = responses.slice(0, 2);
  const response = selected.at(-1);
  const receiptPath = path.join(path.dirname(input.request_file), "accepted.json");
  const previousPlan = fs.existsSync(planPath) ? fs.readFileSync(planPath) : null;
  const previousReceipt = fs.existsSync(receiptPath) ? fs.readFileSync(receiptPath) : null;
  try {
    if (response.error) throw new Error(response.error);
    const merged = recovery.decisionFromResponses(selected, input, plans);
    const warnings = [...(merged.warnings || [])];
    const plan = plans.canonicalPlan(merged.decision, input, warnings);
    write(planPath, plan);
    write(receiptPath, { session_id: response.session_id, response_hash: response.response_hash,
      plan_hash: plans.hash(plan), input_hash: input.input_hash,
      sources: selected.map(item => ({ session_id: item.session_id, response_hash: item.response_hash })) });
    checkScaffold(planPath, inputPath);
    write(path.join(root,"qa","design_delivery.json"), { ok:true, status:"design_accepted", plan_hash: plans.hash(plan),
      correction_used: selected.length > 1, correction_fields:merged.correction_fields, warnings });
    return { ok: true, plan: planPath, source_session: response.session_id,
      plan_hash: plans.hash(plan), theme_match: plan.theme_match, attempts: responses.length, warnings };
  } catch (error) {
    if (previousPlan) fs.writeFileSync(planPath, previousPlan);
    else if (fs.existsSync(planPath)) fs.unlinkSync(planPath);
    if (previousReceipt) fs.writeFileSync(receiptPath, previousReceipt);
    else if (fs.existsSync(receiptPath)) fs.unlinkSync(receiptPath);
    if (responses.length >= 2) {
      if (previousPlan && previousReceipt) {
        try {
          plans.readValidatedPlan(planPath, inputPath);
          const report = { ok: false, status: "correction_failed", terminal: true,
            retained_plan: planPath, plan_hash: plans.hash(JSON.parse(previousPlan)), attempts: responses.length, issues: [error.message],
            next: "Keep the accepted plan, palette and page count. Do not restart design. Apply the retained plan if needed, finalize the existing deck and report remaining visual defects as a degraded draft." };
          write(path.join(root, "qa", "design_delivery.json"), report);
          console.error(JSON.stringify(report));
          process.exitCode = 1;
          return null;
        } catch (_error) { /* No valid accepted plan remains; use the content-backed fallback. */ }
      }
      let count = 0;
      try { count = source.parseDecision(response.text).slides?.length || 0; } catch (_) {}
      return recovery.fallback(input, root, error.message, count);
    }
    let fields = [];
    let originalDecision = null;
    try {
      originalDecision = source.parseDecision(response.text);
      fields = recovery.correction(originalDecision, {}, error.message).fields;
    } catch (_) {}
    const fullReplacement = !originalDecision || recovery.needsFullReplacement(error.message);
    const correctionFile = path.join(path.dirname(input.request_file), "correction.json");
    const layoutIds = [...new Set((originalDecision?.slides || []).map(slide => slide.layout_id))];
    writeCorrection(correctionFile, { brief_file: input.request_file,
      base_session_id: response.session_id, base_response_hash: response.response_hash,
      // A parsed original decision is sufficient for a bounded correction;
      // require a full reread only when no trustworthy decision exists.
      requires_full_read: fullReplacement,
      page_count: input.outline.slides.length, original_decision: originalDecision,
      editable_fields: fields, issues: [error.message],
      layout_options: plans.catalog().layouts.filter(layout => layoutIds.includes(layout.id))
        .map(layout => ({ id: layout.id, visual_options: layout.visual_options })),
      instruction: "Read this entire correction file, following has_more/next_offset until complete. For enum errors, use layout_options here and return only editable_fields as JSON. Preserve all unaffected pages and palette. If requires_full_read is true, read brief_file and all its packets before returning a complete decision. Do not search the catalog again." });
    const report = { ok: false, can_retry: true, correction_file: correctionFile,
      fallback_artifact: path.join(root,"fallback.html"),
      source_session: response.session_id, attempts: responses.length, issues: [error.message] };
    write(path.join(path.dirname(input.request_file), "check.json"), report);
    console.error(JSON.stringify(report));
    process.exitCode = 1;
    return null;
  }
}
function checkScaffold(planPath, inputPath) {
  const result = spawnSync(process.execPath, [path.join(__dirname, "inspect_deck_contract.js"),
    "--design-plan", planPath, "--design-input", inputPath], {
    encoding: "utf8", maxBuffer: 16 * 1024 * 1024,
  });
  if (result.status !== 0) throw new Error(result.stderr || result.stdout);
}
function main() {
  const [action, target, ...args] = process.argv.slice(2);
  if (!["prepare", "correct", "accept", "validate", "apply"].includes(action) || !target) {
    throw new Error("Usage: design_plan.js prepare outline.json [--out design_input.json] [--research-handoff PATH] | correct design_input.json --pages 1,2 [--issue TEXT] [--fields theme_id] | accept design_input.json | validate design_plan.json [--input design_input.json] | apply design_plan.json --deck deck.json [--input design_input.json]");
  }
  const opts = {};
  for (let index = 0; index < args.length; index += 2) {
    if (!["--out", "--input", "--plan", "--report", "--research-handoff", "--deck", "--title", "--pages", "--fields", "--issue"].includes(args[index]) || !args[index + 1]) {
      throw new Error(`Unknown or missing option: ${args[index]}`);
    }
    opts[args[index].slice(2)] = args[index + 1];
  }
  const targetPath = core.resolveArtifactPath(target);
  if (action === "correct") {
    const { input, root } = plans.readInput(targetPath);
    const planPath = core.resolveArtifactPath(opts.plan || path.join(root, "design_plan.json"));
    plans.readValidatedPlan(planPath, targetPath);
    const receipt = JSON.parse(fs.readFileSync(path.join(path.dirname(input.request_file), "accepted.json"), "utf8"));
    if (receipt.sources?.length > 1) throw new Error("Design correction already used; keep the accepted design and report remaining issues");
    const source = require("./design_response_source.js");
    const response = source.readResponse(source.sessionFile(receipt.session_id), input, root);
    const original = source.parseDecision(response.text);
    const pages = opts.pages ? opts.pages.split(",").map(Number) : [];
    const fields = opts.fields ? opts.fields.split(",") : pages.length ? ["slides"] : [];
    if (!fields.length || fields.some(field => !["theme_id", "palette", "visual_profile", "profile_id", "visual_requirements", "slides"].includes(field))
      || pages.some(page => !Number.isInteger(page) || page < 1 || page > input.outline.slides.length)
      || (fields.includes("slides") && !pages.length)) throw new Error("Correction requires --pages 1,2 or explicit --fields; slides require page scope");
    const correctionFile = path.join(path.dirname(input.request_file), "correction.json");
    const pageOnly = fields.length === 1 && fields[0] === "slides";
    writeCorrection(correctionFile, { brief_file: input.request_file, base_session_id: response.session_id,
      base_response_hash: response.response_hash, requires_full_read: false,
      original_decision: original, page_count: input.outline.slides.length,
      editable_fields: fields, scope: { pages },
      ...(pageOnly ? { outline_pages: pages.map(page => outlinePage(input, page)) } : {}),
      issues: fields.map(field => `design_plan.${field}: ${opts.issue || "Revise only the requested scope"}`),
      layout_options: plans.catalog().layouts.map(layout => ({ id: layout.id, visual_options: layout.visual_options })),
      instruction: pageOnly
        ? "Read this entire file (has_more/next_offset). Use only this packet for the design decision. Return just editable_fields. For slides, use outline_pages, issues and layout_options to revise the affected layouts or visual options. Copy the complete original_decision.slides array and change only scope.pages. Preserve all other pages, palette and subject identity unless explicitly requested."
        : "Read this entire correction file, following has_more/next_offset until complete, including the original decision. Return only editable_fields. For slides, return the complete slide list, changing only scope.pages. Preserve all other pages, palette and subject identity." });
    const task = [
      `You are the layout designer. Your only input is this self-contained correction. Use read_file on: ${correctionFile}`,
      "If has_more=true, continue reading it at next_offset. When complete, return the requested JSON patch directly.",
      "Use only this file. Do not search, inspect HTML or other files, run code or edit the deck. The main agent migrates content, renders and checks the result.",
    ].join("\n");
    console.log(JSON.stringify({ ok: true, correction_file: correctionFile, editable_fields: fields, pages,
      ...(pageOnly ? { designer_task: { task }, next: "Pass designer_task unchanged to sub_agent, then accept and apply the correction." } : {}) }));
    return;
  }
  if (action === "prepare") {
    const root = path.dirname(targetPath);
    const deliveryReport = path.join(root, "qa", "design_delivery.json");
    let previousDelivery = null;
    try { previousDelivery = JSON.parse(fs.readFileSync(deliveryReport, "utf8")); } catch (_) {}
    require("./artifact_delivery.js").declareScope(root);
    const outline = JSON.parse(fs.readFileSync(targetPath, "utf8"));
    const baseline = { title: opts.title || outline.deck_goal || "Presentation", outline,
      user_constraints: require("./design_contract_core.js").inferDesignContract({ source_text: core.runtimeSourceBinding().source_text }, []) };
    require("./design_recovery.js").fallback(baseline, root, "Outline awaiting validation; content is not verified");
    const report = path.join(root, "qa", "outline_check.json");
    const checkArgs = [path.join(__dirname, "validate_outline.js"), targetPath, "--report", report, "--repair-flow"];
    if (opts["research-handoff"]) checkArgs.push("--research-handoff", core.resolveArtifactPath(opts["research-handoff"]));
    const check = spawnSync(process.execPath, checkArgs, { encoding: "utf8", maxBuffer: 16 * 1024 * 1024 });
    const numberReview = outlineNumberReview(targetPath, outline);
    if (check.status !== 0) {
      let hardReport = {};
      try { hardReport = JSON.parse(fs.readFileSync(report, "utf8")); } catch (_error) { hardReport = {}; }
      if (hardReport.repair_required && ["hard_issues", "references"].includes(hardReport.repair_round)) {
        // Non-terminal: one reference correction and one content correction are bounded separately.
        console.log(JSON.stringify({ ok: false, repair_required: true, status: "outline_needs_fixes",
          number_review: numberReview, attempt: hardReport.attempt, instructions: hardReport.repair_instructions,
          repair_round: hardReport.repair_round, validation_stage: hardReport.validation_stage,
          deferred_evidence_checks: hardReport.deferred_evidence_checks || [],
          issues: hardReport.repair_hard_issues, how_to_fix: hardReport.repair_how_to_fix,
          checklist: hardReport.repair_checklist, report,
          next: `Edit ${path.basename(targetPath)} for every listed issue (one write_file), then re-run this same prepare command.` }));
        return;
      }
      // Unsupported public-research numbers are degraded even when other issues block the design.
      try {
        if (JSON.parse(fs.readFileSync(report, "utf8")).auto_degraded) {
          baseline.outline = JSON.parse(fs.readFileSync(targetPath, "utf8"));
        }
      } catch (_error) { /* keep the original outline */ }
      const delivery = require("./design_recovery.js").fallback(baseline, root,
        `Outline validation incomplete; inspect ${report}. Content is not verified.`);
      delivery.validation_issues = hardReport.issues || [];
      delivery.validation_stage = hardReport.validation_stage;
      write(deliveryReport, delivery);
      require("./artifact_delivery.js").publishArtifact(delivery.primary_artifact);
      // Carry the concrete degradation disclosure into the terminal fallback result and report.
      if (hardReport.auto_degraded) {
        const disclosure = { auto_degraded: true, degraded: hardReport.degraded,
          unverified_claims: hardReport.unverified_claims,
          disclose: "Tell the user which claims were removed or left unverified." };
        Object.assign(delivery, disclosure);
        const deliveryReport = path.join(root, "qa", "design_delivery.json");
        try {
          write(deliveryReport, { ...JSON.parse(fs.readFileSync(deliveryReport, "utf8")), ...disclosure });
        } catch (_error) { /* the printed result still carries the disclosure */ }
      }
      console.log(JSON.stringify(delivery));
      return;
    }
    let checked = {};
    try { checked = JSON.parse(fs.readFileSync(report, "utf8")); } catch (_error) { checked = {}; }
    if (checked.repair_required) {
      // Non-terminal: one content correction after references resolve; a reference
      // correction does not spend this opportunity. Repeated content failure falls back.
      console.log(JSON.stringify({ ok: false, repair_required: true, status: "outline_needs_fixes",
        number_review: numberReview, attempt: checked.attempt, instructions: checked.repair_instructions,
        repair_round: checked.repair_round, validation_stage: checked.validation_stage,
        how_to_fix: checked.repair_how_to_fix, checklist: checked.repair_checklist, report,
        next: `Edit ${path.basename(targetPath)} for every checklist item (one write_file), then re-run this same prepare command.` }));
      return;
    }
    const finalOutline = checked.auto_degraded || checked.evidence_resolved
      ? JSON.parse(fs.readFileSync(targetPath, "utf8")) : outline;
    const input = plans.makeInput(finalOutline, opts.title || finalOutline.deck_goal, core.runtimeSourceBinding().source_text);
    const researchFacts = selectedResearchFacts(finalOutline, checked);
    if (researchFacts.length) {
      input.research_facts = researchFacts;
      if (!checked.researchHandoff) {
        input.recovery_warnings = [...(input.recovery_warnings || []), URL_CITED_RECOVERY_WARNING];
      }
    }
    const out = core.resolveArtifactPath(opts.out || path.join(root, "design_input.json"));
    input.outline_file = path.relative(path.dirname(out), targetPath);
    writeInput(out, input, root);
    const planFile = core.resolveArtifactPath(opts.plan || path.join(root, "design_plan.json"));
    let reusable = false;
    if (fs.existsSync(planFile)) {
      try {
        const candidate = JSON.parse(fs.readFileSync(planFile, "utf8"));
        reusable = plans.validatePlan(candidate, input).ok;
        if (reusable) { plans.readValidatedPlan(planFile, out); checkScaffold(planFile, out); }
      } catch (_error) { reusable = false; }
    }
    // A user-edited HTML is authoritative; never silently reuse the old AI plan.
    const html = path.join(root, "index.html");
    if (reusable && fs.existsSync(html)) {
      const match = fs.readFileSync(html, "utf8").match(/<script[^>]*id="deck-document"[^>]*>([\s\S]*?)<\/script>/);
      if (match) reusable = JSON.parse(match[1]).design_plan?.user_edited !== true;
    }
    if (reusable) {
      // Preparation creates a recovery artifact before validation. Once the
      // receipt and scaffold pass, that baseline is not the accepted design's
      // status. Preserve failed-correction history and its retry budget too.
      const receipt = JSON.parse(fs.readFileSync(path.join(path.dirname(input.request_file), "accepted.json"), "utf8"));
      const retained = previousDelivery?.plan_hash === receipt.plan_hash
        && ["design_accepted", "correction_failed"].includes(previousDelivery.status);
      write(deliveryReport, retained ? previousDelivery : {
        ok: true, status: "design_accepted", plan_hash: receipt.plan_hash,
        correction_used: receipt.sources?.length > 1, warnings: [],
      });
    }
    const hasUrlBackedEvidence = Array.isArray(finalOutline.slides) && finalOutline.slides.some(
      slide => Array.isArray(slide && slide.evidence) && slide.evidence.some(hasHttpUrl)
    );
    let researchStatus = "user_material";
    let researchAdvisory = false;
    let researchWarnings = [];
    if (finalOutline.source_mode === "public_authoritative_research") {
      if (opts["research-handoff"]) {
        researchStatus = "handoff_validated";
      } else if (hasUrlBackedEvidence && !checked.auto_degraded) {
        // A URL in self-authored evidence is a citation, not proof that the
        // research report or its source supports the claim.
        researchStatus = "url_cited_unverified";
        researchAdvisory = true;
        researchWarnings = ["Slide evidence cites source URLs, but prepare did not check the claims against a research report or the cited pages."];
      } else {
        researchStatus = "handoff_unverified";
        researchAdvisory = true;
        researchWarnings = ["No verified source URLs or research handoff were attached; research verification remains incomplete."];
      }
    }
    write(path.join(root, "qa", "research_handoff_check.json"), { ok: true,
      advisory: researchAdvisory, status: researchStatus, issues: [],
      warnings: researchWarnings });
    const designerTask = {
      task: [
        `Read the designer role instructions: ${path.resolve(__dirname, "../references/design-role.md")}`,
        `Read the designer brief: ${input.request_file}`,
        "Follow the brief's reading policy and required packets. Return only the design decision JSON defined in the role instructions.",
        "Use a compatible layout with a media slot where the brief calls for an image. Do not return image_plan, acquire_via, image prompts, or file paths. The main workflow owns image acquisition.",
      ].join("\n"),
    };
    const handoff = reusable ? "reuse the accepted design" : "Pass designer_task unchanged to sub_agent. Run design_plan.js accept design_input.json after the reply. Do not write the plan yourself.";
    console.log(JSON.stringify({ ok: true, number_review: numberReview, input: out, designer_brief: input.request_file,
      ...(!reusable ? { designer_task: designerTask } : {}),
      plan: planFile, reusable, research_status: researchStatus,
      ...(checked.auto_degraded ? { auto_degraded: true, degraded: checked.degraded, unverified_claims: checked.unverified_claims,
        disclose: "Tell the user which claims were removed or left unverified." } : {}),
      next: numberReview ? `先对照原始数量核对 number_review，不能用自拟的预期值证明算式成立。若有误，统一修正大纲后重新 prepare。核实无误再继续。 ${handoff}` : handoff }));
    return;
  }
  if (action === "accept") {
    const result = accept(targetPath, core.resolveArtifactPath(opts.plan || path.join(path.dirname(targetPath), "design_plan.json")));
    if (result?.primary_artifact) require("./artifact_delivery.js").publishArtifact(result.primary_artifact);
    if (result) console.log(JSON.stringify(result));
    return;
  }
  const inputPath = core.resolveArtifactPath(opts.input || path.join(path.dirname(targetPath), "design_input.json"));
  const validated = plans.readValidatedPlan(targetPath, inputPath);
  checkScaffold(targetPath, inputPath);
  if (action === "validate") {
    const report = { ok: true, plan_hash: plans.hash(validated.plan), theme_id: validated.preset.theme.id,
      theme_match: validated.plan.theme_match,
      layout_plan: validated.plan.slides.map(slide => slide.layout_id) };
    if (opts.report) write(core.resolveArtifactPath(opts.report), report);
    console.log(JSON.stringify(report));
    return;
  }
  if (!opts.deck) throw new Error("apply requires --deck deck.json");
  const deckPath = core.resolveArtifactPath(opts.deck);
  const deck = JSON.parse(fs.readFileSync(deckPath, "utf8"));
  if (deck.slides.length !== validated.plan.slides.length) throw new Error("design_plan.slides: a redesign must preserve the existing page count; revise the content plan separately");
  const redesign = {
    theme_id: validated.preset.theme.id,
    design: { family: validated.preset.design.family, variant: validated.preset.design.variant },

    slides: Object.fromEntries(deck.slides.map((slide, index) => [slide.id, {
      layout_id: validated.plan.slides[index].layout_id, props: validated.plan.slides[index].visual_options,
    }])),
  };
  // Compute and validate the complete new document before writing anything.
  // Explicit user constraints come from the fresh input, never an old AI palette.
  if (validated.design_contract) deck.design_contract = validated.design_contract;
  else delete deck.design_contract;
  const { redesignDeck, updateContractReport, updateImageManifestDesign } = require("./apply_deck_redesign.js");
  const result = redesignDeck(deck, redesign, deckPath);
  const updated = result.deck;
  updated.design_plan = plans.bindingFor(validated.plan);
  write(deckPath, updated);
  updateContractReport(deckPath, updated, targetPath, result.redesignedSlides);
  updateImageManifestDesign(deckPath, updated);
  console.log(JSON.stringify({ ok: true, deck: deckPath, plan_hash: updated.design_plan.plan_hash }));
}
try { main(); } catch (error) {
  console.error(JSON.stringify({ ok: false, issues: [error.message] }));
  process.exitCode = 1;
}
