# Production workflow

## 1. Frame the experience

Record these decisions in `docs/production-spec.md`:

- purpose and audience;
- factual, adapted, or fictional treatment;
- chronological, thematic, geographic, or process-based structure;
- chapter count and approximate reading density;
- visual medium, palette, lighting, camera grammar, and prohibited elements;
- recurring characters/products and required identity fidelity;
- desktop/mobile targets, sound, accessibility, hosting path, interface treatment, and copy positions;
- the Seko canvas and who confirms the generation cards;
- image model, Seko video model, aspect ratio, clip duration, output format, attempt limits, and budget authority.

Preserve the continuous-camera page skeleton: one fixed media stage and one ordered route. Decide how panel material, header, navigation, typography, and text placement should express the subject without covering scene focal points. Treat these as proposals until the approval gates in section 4 are passed.

Resolve the visual medium from the brief and approved references; ask only if it remains unclear. For later changes, follow the small-gate review in [style-presets.md](style-presets.md).

## 2. Research and outline

For factual work, use primary or authoritative sources. Separate research notes from the concise display copy. Build:

1. a source-backed event or concept list;
2. a chapter sequence with one dominant visual event per chapter;
3. connectors whose start and destination are visually legible and frame-compatible;
4. a source appendix rather than inline citations unless requested.

Each chapter needs: stable ID, short navigation label, eyebrow, title, optional subtitle, two or three compact paragraphs, tags, still path, and clip path.

Resolve conflicting factual claims using authoritative sources, record uncertainty and omit unsupported precision. For real-place routes, distinguish literal travel from artistic compression and verify any geographic claims.

## 3. Establish visual continuity

Create a single style preamble with medium, palette, materials, camera, light, composition, and negative constraints. For every recurring identity, create an immutable block describing face/form, silhouette, colors, clothing/packaging, signature object, and allowed changes.

For each chapter, propose its visual event, framing, camera intent and copy position. Plan connectors and compatible exit/entry frames using [prompting.md](prompting.md) before submitting the content/shot plan for approval.

## 4. Obtain creative approval

Present two explicit, separate approvals before producing the complete still set or final video manifest:

1. **Visual style approval:** show the style preamble and identity blocks. If an image-generation capability is available, include a small reference/gate set—normally opening, middle, and ending stills—for the user to inspect. If the capability is unavailable, report the blocker rather than substituting placeholders.
2. **Content and shot-plan approval:** show the chapter sequence, display copy, dominant visual event, camera/framing intent, connector path, and copy position for every chapter.

Record explicit approval of each gate. Reopen only the affected gate when revisions exceed existing authorization; see [SKILL.md](../SKILL.md). Creative approval does not authorize paid video generation.

## 5. Build the image set

Before writing image prompts, inspect the current environment for an applicable image-generation capability. This may be a directly callable image tool, an installed skill that provides the image workflow, or a combination of both. Prefer the capability already available in the environment and follow its instructions for generation or editing. If no suitable capability is present, stop before still generation and tell the user that the image-generation capability is unavailable; do not silently replace the requested stills with placeholders.

Only proceed to the complete image set after both creative approval gates have passed. Treat the accepted reference sheets and small gate set from section 4 as the consistency baseline, then complete the remaining stills and record accepted variants in `docs/image-qa.md`.

Prefer editing from the reference images for recurring subjects. Keep key subjects inside the safe central crop and keep text, logos, and watermarks out unless explicitly required.

Save lossless masters under `assets/images/scenes/`; create compressed web posters separately. Record accepted variants and the reason for selection in `docs/image-qa.md`.

Check stills against approved identity and factual-fidelity requirements; correct affected assets within authorized scope under new IDs.

## 6. Build the video set

Check Seko credits against the pending batch price. If the balance cannot cover the quote, report the shortfall and continue assembling the still-image preview.

Confirm the SEKO connection first: `doctor` for the account, then `list_canvases` and `create_canvas` if the project has none; record the real canvas id in `prompts/video-manifest.json`. Run `list_models` with `media_type: "video"` and `tool: "generate_image_to_video"`, then `get_model` for the chosen model. If the intended model is membership-gated for this account, present the compatible alternatives and let the user choose instead of quietly switching.

Dry-run locally before asking for authorization:

1. `scripts/seko_pipeline.py . plan` writes `tmp/seko/plan.json` (model, ratio id, resolution id, duration, node labels, idempotency keys, frame paths) and `receipts.template.json`. Read the plan back to the user together with the clip count.
2. `scripts/seko_pipeline.py . uploads --phase dives --canvas-id <id>` writes the exact files to upload.

Obtain explicit authorization immediately before the first paid generation, covering model, clip count, duration, and retry risk. Without it, stop after the dry run. Creative approval never implies paid authorization.

Then use two dependency phases:

1. Upload the dive stills through `prepare_media_upload` → PUT → `complete_media_upload`. Follow the dive batches in `plan.json`, with one `generate_image_to_video` call and one confirmation card per batch of up to 10 clips. With `seko.representative_gate: true`, inspect the first dive before proceeding.
2. After confirmation, use `get_generation` or `get_video_batch` to obtain task ids and poll with `get_task` at the stated interval. Merge each batch's receipts and run `fetch --batch N` to download, normalize and extract boundary frames. Number batches from 1 across the full plan.
3. Run the first-clip gate in [seko.md](seko.md#first-clip-gate), then upload the extracted boundary frames and request each planned connector batch with first and last frames (or the single start frame when `connector_mode` is `reference`).
4. Run `fetch --batch N` for each confirmed connector batch and inspect each clip against its plan.

Provider URLs are temporary: download in the same session. Normalize locally rather than assuming provider duration or codecs are exact. Resume safely by skipping valid existing outputs and by reusing receipts.

## 7. Assemble the site

Use `content/story.json` as the source of truth. Interleave scene and connector records into one route, render them inside one fixed stage, lazy-load nearby video as Blob URLs, map global route progress to each segment's `currentTime`, retain posters until a decoded frame paints, and keep all copy for the active scene readable together.

Run `scripts/make_posters.py .` so every scene PNG has the `.webp` poster that `story.json` and the runtime's fallback path expect. Select a UI treatment from `references/frontend.md` or customize it. Change header geometry, panel material, type hierarchy, navigation, and per-scene copy position while preserving the continuous media stage.

## 8. Verify and hand off

Check receipts in the active provider’s workflow and confirm every declared clip has a rendered file. Validate every media file and exercise a fresh browser session. Include a still-only test and a real-video lazy-load test. Generate and inspect a labeled contact sheet with `scripts/contact_sheet.py`. If a live tab existed before videos were created, hard-refresh it because a failed lazy-load may remain cached in that runtime instance.

Hand off the preview URL, exact project path, SEKO canvas link if used, generation commands, media locations, and any remaining clip that is still unconfirmed.
