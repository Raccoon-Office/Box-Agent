# PPTX QA Reference

Use the applicable part of this checklist after creating a controlled HTML deck
or creating/editing a `.pptx` export.

## Required Checks

Keep every temporary report, helper script, extracted text file, and rendered
image inside `<PRESENTATION_DIR>` selected in the conversation. Do
not add another `output/` prefix, and do not write to `/tmp`, `/var/tmp`, or an
unrelated absolute temp path.

For the default controlled HTML route, outline and design-plan validation precede
scaffold. Core deck structure/design and HTML rendering are hard prerequisites.
Outline binding drift blocks by default; only the explicit degraded-outline
switch permits a semantic draft. Image, HTML self-check, runtime-probe and
source/truth findings preserve already-rendered HTML as advisories with their
original issues recorded. A report's `ok: true` is not a warning-free verdict.
Frozen v2 palette mismatches are a deterministic contract failure: the runtime
probe reports the actual page/component/property, and finalization fails with
`palette_contract` instead of claiming completion. This does not require vision;
image pixels are outside the page-color contract and remain separately reviewed.
Plan-owned decks record that post-content model review was not performed; they
do not require a second routine reviewer. Run the single finalizer to refresh QA.

Report research quality separately from presentation QA: a `partial` or
`framework` research handoff may produce a valid deck, but must not be described
as a full-quality research pass.
`deck_spec` also verifies bound `outline_intent`: every contract-v2 page keeps
the exact outline title/message/layout/visual metadata, uses a compatible
registered layout, and honors explicit visual counts such as three stages,
four tags, four milestones, or four quadrants. A schema-valid deck that fails
this semantic check is not complete.
If a spec issue class repeats twice, stop automatic repair and follow the
structural repair rules in `SKILL.md`. Never start a repair loop for a
source/truth advisory; keep scaffolded `source_facts`/`research_facts` and
summarize only its user-visible impact under the localized usage-note label
defined in `SKILL.md` §6.

## Use the current export evidence

For controlled decks use `qa/finalization.json`, including `render_quality`,
`numeric_gaps` and `pptx_review`. Do not rerun successful checks. For a direct
export or existing file edit use the standalone `--json` command in
`SKILL.md` under **Export and runtime**. Check page order, visible text,
tables, chart data and linked notes against the source. Investigate possible
placeholders and missing editable text in context. A missing or empty report
cannot be counted as a pass. Inspect specific technical diagrams for their
required SVG relationship and ensure they are not baked into a background.

## Repairing confirmed defects

Use the failed stage's report. A successful local text fit does not clear
confirmed container overflow. Ignore cosmetic suggestions when fixing defects.

If finalization returns `correction_required: true`, confirmed unreadable text,
text overflow or truncated diagram text is a repair request. If the named
issue can be resolved by wording alone within the existing editable fields, apply
one content-patch pass without changing meaning, conditions, palette or layout,
then finalize again. Otherwise use `render_quality.affected_pages` and its concrete
issues with the existing
`design_plan.js correct` page-bound correction, accept and apply once.
Before finalizing this correction, read each changed layout's field contract with
`"$BOX_AGENT_NODE" scripts/inspect_layout.js LAYOUT_ID` (read-only; do not scaffold
again). Against the original outline, accepted `content_bindings` and
`subject_expression`, refill the affected content fields and remove template copy.
Check all material arguments, relationships and conditions, including nonempty
migrated fields; a structurally valid mapping does not prove content completeness.
Apply the content patch with `apply_deck_patch.js`, then finalize once. This
migration is part of the same correction, not another repair or review round.
Preserve the accepted palette, theme and all unaffected pages.
If the correction was already used or the defect persists, keep repairing with
wording only while the finalizer allows it: its `next` names the round and pages,
and `repair_progress` tracks the confirmed defect count (at most 3 rounds, each
must reduce the count). Shorten or rephrase only the affected text with
`apply_deck_patch.js`, keeping meaning, conditions, palette and layout, then
finalize again. When `next` says to stop and a requested PPTX was not produced,
first export the HTML draft as described in **Export and runtime** in `SKILL.md`. Report
`partial` only once that yields a valid PPTX, and `blocked` if that export
fails. Otherwise retain HTML/PPTX as an explicitly degraded editable draft; do not report the deck as fully completed or mark
visual quality passed. Report execution outcome as `partial`, never `blocked`,
with the failed visual check non-advisory and the affected pages as known
limitations, and describe the artifact as a degraded draft in the final response. Finalization returns `ok: false` and a nonzero exit status
for these confirmed defects even when it preserved usable files.
Missing optional inspection alone never requests
this correction. Do not start an unbounded review/repair loop or repair beyond
what `next` allows.
An actual frozen-palette mismatch is a design-contract failure, not an optional
visual review: report the concrete component/property from QA without replacing
the accepted colors or patching the compiler. Missing image understanding alone
does not block this deterministic color check or ordinary delivery.
`ok: true` does not imply warning-free. Never describe degraded output as clean.
When `delivery_status` is `degraded`, report the execution outcome as `partial`,
identify the named degraded stages, and keep the artifact as a draft. Do not mark
failed checks advisory merely to submit `completed`, or repeat finalization just
to make the status pass. Report the remaining issue and finish.

## Optional rendered inspection

Render for visual judgment only at the user's request or when a specific
suspected defect needs visual confirmation. A preview or general file check
alone does not request a judgment. Use the actual exported slides for PPTX
review. Compare source and output only when relevant to the issue. Review
the requested or affected pages once. After a material correction recheck
only the pages that could have changed.

   - Run `"$BOX_AGENT_PYTHON" scripts/render_pptx.py output.pptx --out rendered`.
   - Do not pre-check `soffice` and skip this command. The render script owns renderer discovery, Quick Look fallback, and missing-LibreOffice messaging.
   - If this command fails due to dependency/runtime missing, treat render as blocked and continue: `Rendering: BLOCKED`.
   - If rendering is blocked by permissions or missing runtime after the deck changed, previous render images are stale. Do not use old renders as final proof for the new deck.
   - Do not pass `--format png` unless a PNG is explicitly required; the default JPG output is intentionally compressed to reduce file size.
   - The preferred path is `soffice` PPTX-to-PDF plus `pdftoppm` PDF-to-PNG.
   - If Poppler is unavailable, the script may use Node pdf.js with `pdfjs-dist` and `@napi-rs/canvas`.
   - On macOS, Quick Look is only a lightweight fallback.

## Blocked Rendering

If no per-slide image or preview is produced, report:

```text
Rendering: BLOCKED
Reason: missing soffice, missing PDF renderer, or conversion failure
```

Still report package validation, text extraction, and placeholder scan results.
Do not say "OOXML checks ensure quality" or "rendering is complete" when
`render_pptx.py` was not run. OOXML checks are structural checks only.
If `soffice` is missing, tell the user that LibreOffice is required for
PPTX-to-PDF conversion and provide this official download page:
`https://www.libreoffice.org/download/download-libreoffice/`.
Do not imply that Node pdf.js can replace LibreOffice; Node pdf.js only handles
PDF-to-PNG after a PDF already exists.
This requirement also applies when macOS Quick Look succeeds, because Quick
Look is only a lightweight fallback and does not provide full per-slide QA.
On Windows/Linux, Quick Look is not available for this role. If `soffice` is
missing, emit `Rendering: BLOCKED`.

## Office Raccoon Command Safety

The permission engine may block common shell habits. Avoid them.

- Do not write QA logs to `/tmp`, `/dev/null`, `/var/tmp`, or absolute output paths.
- Do not use shell redirects for QA output. The permission engine can block
  redirects before it proves whether the path is safe, especially for absolute
  paths. Instead, run helpers that write files directly or pass explicit output
  arguments such as `--out rendered`.
- Do not use inline heredocs such as `python3 - <<'PY'`.
- Do not chain a long command that mixes `unzip`, `cat`, `tail`, and inline Python.
- Do not call Node `execFileSync()` with a full shell command string such as
  `execFileSync("unzip -l deck.pptx")`; Node treats the whole string as the
  executable name. Use `execFileSync("unzip", ["-l", "deck.pptx"])` or the
  provided Python helper scripts.
- Do not manually probe Quick Look with `qlmanage -h >/dev/null`; run
  `scripts/render_pptx.py` and let it decide whether Quick Look is available.
- Prefer the provided helper scripts. If custom logic is needed, create a short
  `.py` or `.js` helper file inside the workspace, run it, and let that helper
  write outputs to paths such as `qa/package_check.txt`,
  `qa/text_extract.txt`, or `rendered/`.

For package tests, prefer Python `zipfile` or Node zip readers over extracting
the deck to a temporary directory.

## Deliverable Package Hygiene

Before final handoff, inspect the output folder.

- Remove `.DS_Store`, editor caches, temporary scratch scripts, failed downloads,
  and unreferenced intermediate files.
- Remove or replace empty QA artifacts such as 0-byte `.json`, `.txt`, or `.md`
  files.
- Keep the final deck, source file(s), and rendered previews.
- Do not create a ZIP archive unless the user asked for one. Normal delivery
  should list the `.pptx`, source file(s), and speaker notes paths.

## Reporting Format

QA reports remain machine-readable files under `qa/`. Retain their summary
counts and relevant paths under the generation-details heading localized for
the active response language. Render `qa_ok` and `qa_warnings` with the matching
QA labels from `SKILL.md` §6; never expose those raw key names.
Keep technical artifact names such as `deck.patch.json` and directories such as
`qa/` and `research/` literal. Do not enumerate validator or script names.

Translate QA into concise user impact in the active response language:

1. Localized complete status: preview and editing are available and no finding requires
   user action.
2. Localized complete status + usage note: preview and editing are available, but a
   concrete note changes how the result should be published or completed.
3. Localized editable-draft status: a usable artifact exists, but a named presentation issue
   may affect display, editing, or export.
4. Localized incomplete status: no trustworthy primary presentation artifact exists.

Purely structural or diagnostic warnings may contribute to the localized QA
notice count in generation details, but they do not require a usage-note explanation.
When a finding matters, state whether it affects preview, editing, download,
export, or public use and tell the user what action is recommended. Technical
evidence remains available in the QA files and the host's collapsed process
details.
