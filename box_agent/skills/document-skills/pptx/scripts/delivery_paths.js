"use strict";

const path = require("path");
const { runtimeSourceBinding } = require("./deck_spec_core.js");

// A filename in the request is a comparison hint, never permission to write there.
// Ignore attachment metadata, ambiguous references, URLs and traversal.
function requestText() {
  return runtimeSourceBinding().source_text.replace(/\nAttached input files \(copied into this session workspace\):\r?\n\[[^\n]*\]/g, "");
}

function requestedPaths() {
  const candidates = { html: new Set(), pptx: new Set() };
  const pattern = /(?:^|[\s,;:，；：])(?:["'“‘`]([^"'“”‘’`\r\n]+\.(?:html|pptx))["'”’`]|([\p{L}\p{N}_.\/-]+\.(?:html|pptx)))(?=$|[\s.,;:，。；：、）)])/giu;
  for (const match of requestText().matchAll(pattern)) {
    const name = match[1] || match[2];
    if (path.isAbsolute(name) || /[:\\]/.test(name) || name.split("/").includes("..")) continue;
    candidates[path.extname(name).slice(1).toLowerCase()].add(path.normalize(name));
  }
  return Object.fromEntries(Object.entries(candidates).filter(([, names]) => names.size === 1)
    .map(([format, names]) => [format, [...names][0]]));
}

function reviewPaths(html, pptx) {
  const requested = requestedPaths();
  const root = process.env.BOX_AGENT_WORKSPACE_DIR || process.cwd();
  const actual = { html, pptx };
  const mismatches = Object.keys(requested).filter(format => actual[format] &&
    path.resolve(root, requested[format]) !== actual[format]);
  return { requested, mismatches };
}

module.exports = { requestText, requestedPaths, reviewPaths };
