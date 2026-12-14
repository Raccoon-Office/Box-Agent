---
name: dynamic-motion-design
description: 根据主题或叙事，制作镜头连续、由页面进度驱动的 HTML 视觉故事，涵盖调研、故事结构、风格一致的 AI 静帧、经 SEKO 生成的场景镜头与转场片段、界面样式、媒体规范化和浏览器验收。适用于沉浸式旅程、时间线、产品故事、虚构世界，以及其他需要镜头从头到尾连续流动的分镜叙事；不用于普通自动播放视频页或一般网页应用。
---

# Dynamic-motion-design

Create a reusable project, not a one-off HTML file. Keep subject matter, chapter count, visual style, interface treatment, copy placement, language, image model, Seko video model, aspect ratio, clip duration, and hosting path configurable.

The defining experience is one continuous camera journey controlled by page progress. Preserve a single fixed media stage and one ordered timeline from the first scene through every connector to the final scene. Differentiate projects through transparent copy composition, header treatment, type, navigation, and scene-specific copy placement—not by replacing the continuous stage with separate article media blocks.

## 视频生成平台

Seko 总消耗尽量控制在 100 积分以内。

**视频生成使用 Seko 画布。** 如果可用积分不足，说明报价和差额，并继续制作可用静帧预览的网页。

## Route the work

1. Resolve the story goal, audience, factual fidelity, chapter scale, visual language, copy language, target devices, and sound policy. Make reasonable defaults only for low-risk implementation details.
2. For factual or source-based stories, research before outlining and record sources separately from display copy.
3. Plan chapters, recurring identities and connector paths before generating their boundary images; use [references/prompting.md](references/prompting.md) for shot planning and acceptance criteria.
4. Detect the image-generation capability available in the current environment before generating any stills. The capability may be a callable image tool, a skill that exposes or instructs an image workflow, or both. Use the available capability when present; if no suitable capability is available, report that blocker to the user before continuing past the still-generation stage.
5. For video generation, use `doctor`, `list_canvases`, `list_models` and `get_model` as described in [references/seko.md](references/seko.md). Compare actual available credits with the pending batch quote before submitting.
6. Prepare a review package containing the proposed visual style and the content/shot arrangement. Before generating images, try to find a few relevant visual references. For scenery set in a real place, prefer photos of that location and use them to match the terrain, spatial layout, and recognizable landmarks. When an image capability is available, generate only the small reference/gate set needed for review.
7. Obtain the user's explicit approval at both approval gates below. After approval, generate the complete still set and inspect it before any paid video generation.
8. Dry-run the Seko manifest and check that generation fits the authorized budget. Use one `items` call per planned batch of up to 10 clips. Complete the dives and extract their boundary frames before requesting connectors.
9. Choose or design an interface treatment around the continuous stage, assemble from structured content, then verify media and browser behavior.

## Required user approval gates

Record explicit approvals; an unanswered message is not approval. Apply existing authorization to revisions within its scope; present the affected gate again when a change exceeds that scope.

When chapters change, reuse accepted assets with stable IDs and preserve superseded variants as alternatives. Identify newly paid work and request clarification only if its scope or budget is unclear or exceeds existing authorization; reordering chapters does not require renaming masters.

1. **Visual style approval:** present the style preamble and identity blocks, including medium, palette, materials, lighting, camera grammar, composition, negative constraints, and recurring character/product treatment. When image generation is available, include a small reference/gate set (normally opening, middle, and ending stills). Do not generate the complete still set until the user explicitly approves the visual direction.
2. **Content and shot-plan approval:** present the chapter order, each chapter's dominant visual event and display copy, scene framing/camera intent, connector start and destination, and per-scene copy position. Do not generate the complete still set or write the final prompt files until the user explicitly approves this arrangement.

These are separate decisions: style approval determines how the world looks; content and shot-plan approval determines what is shown and how the camera moves through it. The later paid-video approval is an authorization gate, not a substitute for either creative approval.

Before paid generation, confirm that explicit authorization covers the provider, model, clip count, duration and retry risk. Once granted, the dives and connectors of that batch fall inside it; a new batch, a changed model, or a replacement clip beyond the agreed count needs fresh authorization.

Read [references/workflow.md](references/workflow.md) for the full production sequence. Read only the additional references needed for the current stage:

- [references/schemas.md](references/schemas.md) when creating manifests or content JSON.
- [references/prompting.md](references/prompting.md) when generating character references, scenes, or motion prompts.
- [references/style-presets.md](references/style-presets.md) when choosing or adapting anime, cinematic, or CGI production styles.
- [references/seko.md](references/seko.md) for SEKO canvas and clip requests.
- [references/frontend.md](references/frontend.md) before selecting or adapting the interface treatment.

## Start from the template

Run:

```bash
python scripts/init_project.py /absolute/output/path --title "Story title" --style cinematic --ui folio
```

Use a new or empty directory. If the directory contains unrelated files, `--force` allows them to stay. The initializer checks all output paths first and stops on a conflict, even with `--force`. To continue an existing story, edit it in place without initializing it again.

The initializer copies `assets/template/` and creates the media directories. Replace the example story and manifests; do not leave placeholder subject matter in the final project.

Choose `--style anime`, `--style cinematic`, or `--style cgi`. Separately choose `--ui folio`, `--ui caption`, or `--ui graphic`. Style controls the generated world; UI controls header, transparent copy treatment, navigation, and type composition. Per-chapter `copyPosition` may be `left`, `right`, `bottom`, or `center` when the focal subject requires it.

All UI presets use the same continuous-shot runtime. Adapt the visual chrome materially for the subject, but do not interrupt the camera chain or turn chapters into separate media cards.

It also copies the reusable scripts into the new project. From the project root, the local commands are:

```bash
python scripts/seko_pipeline.py . plan
python scripts/seko_pipeline.py . uploads --phase dives --canvas-id <canvas_id>
python scripts/seko_pipeline.py . status
python scripts/seko_pipeline.py . fetch --phase dives
python scripts/seko_pipeline.py . fetch --phase connectors
python scripts/make_posters.py .        # scene PNG masters -> the .webp posters story.json expects
python scripts/verify_media.py .
python scripts/contact_sheet.py .
python scripts/serve_project.py . --port 8080
```

The SEKO script prepares local data for the MCP connector.

## Production invariants

- Keep narrative data in `content/story.json`; do not hardcode chapter copy into the runtime.
- Keep each chapter's complete, concise copy visible together. Do not rotate paragraphs within one clip unless explicitly requested.
- Share rendering and identity rules; put camera paths and speed in each clip prompt.
- Require explicit user approval of the visual style and the content/shot plan before generating the complete still set or final prompt files. Run a small still-image consistency gate before generating the full set. The gate requires an available image-generation capability (callable tool, applicable skill workflow, or both); do not silently substitute placeholder stills when that capability is absent.
- Use one fixed full-viewport media stage. Ordered scene and connector clips together form one virtual continuous take.
- Scene clips and every adjacent connector are required unless the user explicitly accepts a visible cut.
- Keep one complete, static, transparent copy block per scene clip. Connector clips carry no changing paragraph sequence.
- Copy articles have no solid card fill by default. Use localized edge-free gradients, text shadow, or fine rules for contrast so the words remain visually integrated with the scene.
- For SEKO, use one canvas per project. Reference real node ids for first and last frames; never reference a local path or a made-up id.
- Follow `plan.json` in batch order. Keep dives separate from connectors. With `seko.representative_gate: true`, check the first dive before submitting the remaining batches. Connectors must wait until the normalized dives exist and their boundary frames have been uploaded.
- A project may legitimately be a single scene: one dive, no connectors, and the story is one held shot. Do not invent connectors to fill the route.
- Immediately download confirmed results and record the receipt. Normalize all final clips to identical codec, dimensions, frame rate, exact duration, no audio unless requested, short GOP, and `faststart`.
- Never claim a clip exists because a request was prepared or a card appeared. Only a confirmed task result plus a downloaded file counts.
- Do not click the confirmation card for the user, and do not work around it with a direct SEKO API call, a second confirmation or a scripted click. Reduce the number of cards by batching, never by bypassing. Do not resubmit a request whose state is unknown, and never print upload URLs, signed headers or account tokens.
- Bound automated retries. Treat authentication, membership, quota and invalid-parameter errors as non-retryable; report the reason and the compatible option instead.
- Preserve still posters and a reduced-motion path so the story remains usable when video loading or motion is unavailable.

## How the SEKO steps actually run

The agent drives SEKO; the scripts only read and write local files. A phase is:

1. `scripts/seko_pipeline.py . plan` → read `tmp/seko/plan.json`; every clip already carries model, ratio id, resolution id, duration, node labels, idempotency keys, and the merged prompt at `tmp/seko/prompts/{clip-id}.txt`.
2. `doctor` / `list_canvases` / create or reuse one canvas; store its real id.
3. `scripts/seko_pipeline.py . uploads --phase dives --canvas-id <id>` → `prepare_media_upload` → PUT original bytes → `complete_media_upload` → node ids.
4. For each entry in `batches` for this phase, submit only its `clip_ids` with their uploaded node ids in one `generate_image_to_video` call. The user confirms each card.
5. `get_generation` → `get_task` → merge results into `tmp/seko/receipts.json`, preserving previous batches.
6. `scripts/seko_pipeline.py . fetch --batch N` → download and normalize the confirmed batch immediately. Use its 1-based position across the full plan. Repeat 4–6 for the remaining dive batches.
7. Upload the extracted boundary frames, repeat 4–6 for connector batches, then run `verify_media.py` and `contact_sheet.py`.

Read [references/seko.md](references/seko.md) for the exact field names, failure rules, and the copy-ready call recipe.

## Validation

Before delivery:

1. Validate JSON, JavaScript, shell, and Python syntax.
2. Use `scripts/seko_pipeline.py . status` to check Seko receipts and report any missing clips.
3. Run `scripts/verify_media.py PROJECT_ROOT`; require the declared count, dimensions, frame rate, codec, and exact duration.
4. Validate each connector's actual path against its approved shot plan using [references/seko.md](references/seko.md); record failures and revise affected clips within authorized scope.
5. Run `scripts/make_posters.py .` after adding or replacing any scene PNG; `story.json` points at `.webp` posters, and without them the reduced-motion and pre-load paths have nothing to paint.
6. Test a fresh browser session, reverse and forward progress, chapter navigation, transition boundaries, missing-video fallback, and reduced motion.
7. Inspect a midpoint contact sheet. Prioritize correct identities, key objects, and scene meaning over incidental generative details unless the user asks for stricter fidelity.
8. Report the preview URL, project path, canvas link if used, media directories, video provider and model, QA result, and any remaining external blocker.
