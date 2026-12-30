# Runtime for Office Raccoon

## 1. Path and variables

1. Read runtime variables with priority: `$BOX_AGENT_NODE`, `$BOX_AGENT_NPM`, `$BOX_AGENT_PYTHON`, `$BOX_AGENT_RUNTIME_PREFIX`, `$BOX_AGENT_RENDER_RUNTIME`, `$BOX_AGENT_SOFFICE`, `$BOX_AGENT_PDFTOPPM`.
2. Use local defaults when a variable is not set.

## 2. Export runtime rules

1. Default controlled HTML delivery does not require an export preflight. When
   the user explicitly requests PPTX, prefer the editable export flow with
   `scripts/html_to_editable_pptx.js`.
2. Do not use npm `dom-to-pptx`; export only through bundled `scripts/dom-to-pptx.bundle.js`.
3. For preflight checks use `scripts/check_html_export_env.js` before full deck authoring when final PPTX is expected.
4. If no host renderer exists during an explicit PPTX export, keep the finished
   HTML deliverable and ask whether to defer export or switch to native PPTX.
5. When browser export is blocked and user chooses `PPTX`, switch to `PptxGenJS`.
6. In the standalone Box-Agent CLI (`BOX_AGENT_SKILL_ENTRY=cli`) nobody can answer that choice: do not ask it. Keep the HTML as the deliverable, report that the requested PPTX was not exported, and give the repair step the script prints (`box-agent install-browser`).

## 3. Dependency install path

1. Install Node dependencies only into managed Office Raccoon prefixes.
2. Use the managed Office Raccoon prefix variable, never a platform-specific hardcoded path:
   `OFFICE_RACCOON_NODE_PREFIX="${BOX_AGENT_NODE_PREFIX:-${BOX_AGENT_RUNTIME_PREFIX:-<office-raccoon-prefix>}}"`
   Then:
   `${BOX_AGENT_NPM:-npm} install --prefix "$OFFICE_RACCOON_NODE_PREFIX" pptxgenjs`
3. For Playwright setup:

```bash
OFFICE_RACCOON_NODE_PREFIX="${BOX_AGENT_NODE_PREFIX:-${BOX_AGENT_RUNTIME_PREFIX:-<office-raccoon-prefix>}}"
${BOX_AGENT_NPM:-npm} install --prefix "$OFFICE_RACCOON_NODE_PREFIX" playwright
"$OFFICE_RACCOON_NODE_PREFIX/node_modules/.bin/playwright" install chromium
```

4. For OpenAI runtime install in this skill path, use managed install path and `--prefix`.

## 4. Render path

1. Use `scripts/render_pptx.py` for visual QA.
2. Use `BOX_AGENT_RENDER_RUNTIME`, `BOX_AGENT_SOFFICE`, and `BOX_AGENT_PDFTOPPM` when present.
3. Never claim "rendering done" without produced slide images or per-slide preview files.
4. If render is unavailable, report `render: BLOCKED` and keep previous steps marked as stale if deck changed after checks.

## 5. Workspace boundary

1. Keep the deck, assets, requested previews and required QA outputs inside
   `<PRESENTATION_DIR>` without an automatic `output/` prefix.
2. Use `$BOX_AGENT_SCRATCH_DIR` for disposable logs, scripts and inspection
   copies. Leave cleanup to the runtime. Do not write elsewhere unless
   explicitly requested and permitted.
3. Never `npm install` in deliverable workspace folders.

## 6. API exposure

1. If the task is exposed through API, route actions through `scripts/` checks and deterministic files.
2. Treat this file as source of truth for managed runtime constraints.
