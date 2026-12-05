"use strict";

// Confirmed render defects are different from unavailable optional inspection.
function renderQuality(html, runtime) {
  const issues = [];
  for (const failure of runtime?.editor?.componentContrast?.failures || []) {
    if (failure.ratio >= 3) continue;
    issues.push({ page: failure.slide, kind: "unreadable_text",
      detail: `${failure.element}: contrast ${failure.ratio.toFixed(2)}:1 — ${failure.text}` });
  }
  for (const diagram of runtime?.editor?.diagrams || []) {
    for (const loss of diagram.textLosses || []) {
      issues.push({ page: diagram.page, kind: "truncated_diagram_text",
        detail: `${loss.id} ${loss.field}: rendered ${JSON.stringify(loss.rendered)} instead of ${JSON.stringify(loss.expected)}` });
    }
  }
  for (const warning of new Set([...(html?.issues || []), ...(html?.warnings || [])])) {
    const match = /^slide-(\d+) .*(text\/content overflow detected|visible content extends outside the slide bounds)/.exec(warning);
    if (match) issues.push({ page: Number(match[1]),
      kind: match[2].startsWith("visible") ? "content_overflow" : "text_overflow", detail: warning });
  }
  return { ok: issues.length === 0, issues,
    affected_pages: [...new Set(issues.map(issue => issue.page))].sort((a, b) => a - b) };
}

// Wording-only repairs after the single design correction: keep going while
// every finalization confirms fewer defects, up to a hard cap, then deliver
// the draft. Progress is per deck and per phase (before / after the design
// correction): applying the correction starts a fresh baseline, so counts from
// earlier attempts never spend the post-correction budget. It resets once
// quality passes.
const MAX_WORDING_REPAIR_ROUNDS = 3;
const PROGRESS_FILE = "render_quality_progress.json";

function trackRepairProgress(reportDir, deckPath, quality, correctionUsed = false) {
  const fs = require("fs");
  const path = require("path");
  const file = path.join(reportDir, PROGRESS_FILE);
  if (quality.ok) {
    fs.rmSync(file, { force: true });
    return null;
  }
  const phase = correctionUsed ? "after_design_correction" : "before_design_correction";
  let counts = [];
  try {
    const saved = JSON.parse(fs.readFileSync(file, "utf8"));
    if (saved.deck === deckPath && saved.phase === phase && Array.isArray(saved.issue_counts)) {
      counts = saved.issue_counts;
    }
  } catch (_error) { /* First failing finalization for this deck and phase. */ }
  counts = [...counts, quality.issues.length];
  const round = counts.length - 1;
  const improving = counts.length < 2 || counts.at(-1) < counts.at(-2);
  const allowed = improving && round < MAX_WORDING_REPAIR_ROUNDS;
  const progress = { deck: deckPath, phase, issue_counts: counts, round, improving,
    max_rounds: MAX_WORDING_REPAIR_ROUNDS, repair_allowed: allowed };
  fs.mkdirSync(reportDir, { recursive: true });
  fs.writeFileSync(file, `${JSON.stringify(progress, null, 2)}\n`);
  return progress;
}

// How to hand off once repairs stop. Every stop path uses this, so a missing
// requested PPTX is always exported (or reported blocked) before any partial.
function draftEnding(pptxPending) {
  if (pptxPending) {
    // The requested PPTX was never produced: a draft only exists once it is exported.
    return "The requested PPTX has not been produced yet: export the existing HTML draft with the existing-HTML route (check_html_export_env.js, html_to_editable_pptx.js, validate_pptx_package.py). Only when that creates a valid PPTX, report execution outcome partial with the affected pages as known limitations. If that export fails, the requested format was not delivered: report blocked with the export error.";
  }
  return "Retain the existing HTML/PPTX as an explicitly degraded editable draft, report execution outcome partial with the affected pages as known limitations, and do not report blocked: the deliverable exists.";
}

function draftNext(progress, pptxPending) {
  const why = !progress ? "The design correction was already used or failed for this plan."
    : !progress.improving ? "The last repair did not reduce the confirmed defects."
    : `The ${progress.max_rounds} wording repair rounds are used.`;
  return `${why} Stop repairing. ${draftEnding(pptxPending)}`;
}

function correctionNext(quality, correctionUsed = false, progress = null, { pptxPending = false } = {}) {
  if (quality.ok) return null;
  const pages = quality.affected_pages.join(",");
  if (correctionUsed) {
    if (!progress?.repair_allowed) return draftNext(progress, pptxPending);
    return `The design correction was already used; keep the layout. Wording repair round ${progress.round + 1} of ${progress.max_rounds}: shorten or rephrase only the overflowing or truncated text on pages ${pages} with apply_deck_patch.js, keeping meaning, conditions, palette and layout, then finalize again. Continue only while the confirmed defect count keeps falling.`;
  }
  if (progress && !progress.repair_allowed) {
    return `Wording repairs stopped reducing these defects. Do not patch wording again: run design_plan.js correct design_input.json --pages ${pages} with these visual defects, then accept, apply, refill affected content against the outline and finalize once. If that correction succeeds, follow only the new finalization's result and its next instruction; ignore the hand-off below, even if this finalization reported a missing PPTX. Only if the correction is unavailable or fails, stop repairing and hand off as follows. ${draftEnding(pptxPending)}`;
  }
  return `If wording alone can resolve these defects without losing meaning or conditions, apply one content-only patch and finalize again. Otherwise run design_plan.js correct design_input.json --pages ${pages} with these visual defects, then accept, apply, refill affected content against the outline and finalize once. If correction is unavailable, already used, or still fails, follow the next finalization's wording-repair instruction; when it says to stop, report partial or blocked exactly as its hand-off instruction directs. Do not report completed or visual checks passed.`;
}

module.exports = { renderQuality, correctionNext, trackRepairProgress, MAX_WORDING_REPAIR_ROUNDS };
