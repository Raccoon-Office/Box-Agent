# SEKO video integration

SEKO replaces the old direct-to-API video call. Generation happens inside the SEKO canvas through the host MCP connector `seko-canvas`; a local script only prepares descriptors, records receipts, downloads results and normalizes them.

Never call SEKO with your own HTTP requests. Use the MCP tools, and never let a local process fake a submitted task.

## Division of labour

| Step | Owner |
|---|---|
| Canvas, uploads, generation requests, user confirmation, task polling | Agent through `seko-canvas` MCP tools |
| Plan, upload descriptors, receipt lookup, download, normalization, boundary frames | `scripts/seko_pipeline.py` |
| Creative approval and paid-generation authorization | User, recorded in `docs/production-spec.md` |

Every generation shows a confirmation card and is submitted only when the user clicks it in that card. A pending card is not a failure and not a success; wait for the user. Do not resubmit, do not poll in a tight loop, and do not click for the user.

This gate is part of the SEKO connector contract, not a choice this skill can switch off: there is no auto-confirm tool, the card carries the price and the account's own authorization, and clicking is the only submit path. Do not try to substitute a direct API call, a second confirmation, or a scripted click for it.

**Minimize the cards instead of removing them.** Batch aggressively within each phase so a whole project needs two or three confirmations, not one per clip:

- one `generate_image_to_video` call with `items` holds a phase's independent clips on the same canvas (1–10 per call);
- the default is one card for all dives and one card for all connectors;
- `seko.representative_gate: true` opts into a three-card flow that submits one dive first and checks it before batching the rest — use it only when style drift in motion is a real risk;
- do not offer the user a per-clip confirmation flow; that is slower and costs more cards, not less.

## Connection and model check

1. `doctor` confirms the connector and the authorized account before any paid work.
2. `list_canvases` finds the project canvas; `create_canvas` makes one when the project has none. Record the real `canvas_id` in `prompts/video-manifest.json` under `seko.canvas_id` so later phases reuse the same canvas instead of scattering clips.
3. `list_models` with `media_type: "video"` and `tool: "generate_image_to_video"` returns the live model list; `get_model` returns the exact schema for the chosen model. Membership-gated models carry `x-enum-disabled` with a reason. If the account blocks the requested model, offer the nearest available one and let the user choose; do not silently downgrade.

Manifest defaults assume `i2v-doubao-seedance-2-0-mini` (Seedance 2.0 Mini, 720P). Supported ratios come from the tool's `vision_ratio_id` labels, mapped by value, never by enum position:

```text
16:9 -> 1   9:16 -> 2   4:3 -> 3   3:4 -> 4   21:9 -> 5   1:1 -> 6
```

Duration is a whole number of seconds, normally 4–15. The manifest duration is also the normalized target duration, so a clip requested at six seconds must be normalized to six seconds.

## Frames into the canvas

Boundary frames must exist as canvas nodes before a generation request can reference them.

1. `scripts/seko_pipeline.py . uploads --phase dives --canvas-id <id>` writes `tmp/seko/uploads-dives.json` with `file_name`, `size`, `sha256`, `content_md5` and `node_label` per file.
2. Send that array to `prepare_media_upload` with the same `canvas_id` and a stable `idempotency_key`. It returns `upload_id`, `upload_url`, `upload_headers`, `upload_expires_at`.
3. PUT the original bytes to `upload_url` with exactly the returned headers. Do not add business `Authorization`, do not follow redirects, and do not print the signed URL.
4. `complete_media_upload {upload_ids: [...]}` — 1–8 ids per call. On `processing`, wait briefly and re-call with the ids still in flight; use `get_media_upload` only for read-only checks. `succeeded` returns the `node_id` used by the generation call.

Derive the connector frames from already-normalized dives: `assets/video/frames/{dive-id}-first.png` and `{dive-id}-last.png`. Never derive them from the source stills; the still and the clip's actual first frame differ after model motion.

## Generation requests

`generate_image_to_video` accepts flat fields or `items` for 1–10 independent clips on one canvas. Prefer `items` for a batch of dives, and one item per connector.

Per item:

- `prompt`: read verbatim from `tmp/seko/prompts/{clip-id}.txt`, which the plan step writes as `prompts/style-motion.txt` prepended to the clip prompt. Submit that exact text; do not retype or hand-merge it. Keep it inside the model's character limit; very long style blocks belong in the still prompt, not the motion prompt.
- `video_model`, `vision_ratio_id`, `resolution_type`, `duration`: read from `tmp/seko/plan.json`.
- `first_frame_node_id`: the uploaded first-frame node.
- `last_frame_node_id`: only for connectors with `seko.connector_mode: "first_last"`. With `reference` mode, send the single start frame.
- `node_label`, `idempotency_key`: stable values from the plan; reuse them on any retry of the same request.

Phase order (default, two cards):

1. all dives in one batch (their stills must already be accepted);
2. after the dives are confirmed and downloaded, extract boundary frames;
3. all connectors in one batch, gated by the first-clip check.

With `seko.representative_gate: true`, split step 1 into one representative dive, inspected against its still, then the remaining dives in a second batch. Prefer the two-card default unless motion style drift is a real risk for this subject.

## Results

1. After confirmation, `get_generation` with the returned `operation_id` gives the `task_id`; track each clip with `get_task`.
2. `get_task` reports progress. Respect the stated polling interval and existing limits; a `running` state is progress, not a verdict. For a submitted batch, `get_video_batch` takes 2–10 operation ids and refreshes the whole batch in one call; with a single clip, stay on `get_generation` + `get_task`.
3. On success, take the video URL and record the receipt immediately in `tmp/seko/receipts.json`:

```json
{
  "canvas_id": "abc123",
  "clips": {
    "01-opening": {"kind": "dive", "task_id": "t-1", "video_url": "https://..."},
    "01-opening-to-destination": {"kind": "connector", "task_id": "t-2", "video_url": "https://..."}
  }
}
```

Instead of `video_url` you may store `task_file` (a saved raw task JSON) or `local_file` (a workspace-relative path the user exported manually). The pipeline accepts all three.

4. `scripts/seko_pipeline.py . fetch --phase dives` downloads, normalizes, and extracts boundary frames; then `fetch --phase connectors`. Provider URLs are temporary, so download in the same session, and if one has expired re-query the task instead of resubmitting.

## Ready-to-copy call recipe

Dry run first, then perform exactly these MCP calls per phase. The shapes below match the live `generate_image_to_video` schema; always re-read `get_model` before submitting because membership gating and enums change.

```text
1. doctor                          -> connected, account id
2. list_canvases                   -> reuse existing project canvas, else create_canvas
3. list_models  {media_type:"video", tool:"generate_image_to_video"}
4. get_model    {tool:"generate_image_to_video", model:"<id>", frame_mode:"first_last"}
5. shell: python scripts/seko_pipeline.py . uploads --phase dives --canvas-id <id>
6. prepare_media_upload {canvas_id, idempotency_key:"sn-motion-dives-upload-1", files:[...]}
7. PUT each upload_url with the returned upload_headers, no extra auth header
8. complete_media_upload {upload_ids:[...]}  -> node_id per file
9. generate_image_to_video {canvas_id, items:[ {prompt, video_model, vision_ratio_id,
   resolution_type, duration, node_label, idempotency_key, first_frame_node_id}, ... ]}
   — one item per clip, all clips of the phase in this single call (max 10 per call)
10. wait for the user to confirm that one card
11. get_generation {operation_id} -> task_id ; get_video_batch for batches
12. get_task {task_id} -> status + result video url
13. write tmp/seko/receipts.json ; shell: python scripts/seko_pipeline.py . fetch --phase dives
14. repeat 5-13 for connectors, passing first_frame_node_id and last_frame_node_id together
```

`generate_image_to_video` also accepts a flat single-clip form when `items` is omitted. Use `items` whenever a phase has more than one clip; each item needs its own idempotency key.

## Failure and budget rules

- Never resubmit a clip whose last request state is unknown; check `get_generation`, `get_task`, or the card first.
- Authentication, membership, quota and invalid-parameter failures are final for the current configuration. Report the exact reason and the compatible alternative; do not retry blindly.
- Treat a failed or rejected generation as one consumed attempt. Keep accepted clips and any failed variants; replacements need a new idempotency key and user authorization in scope.
- Bound the whole batch: one plan, one confirmed submission per phase, at most one replacement per clip unless the user authorizes more.
- Rejected card, cancelled task and expired URL are all reported as-is; never claim a clip exists because a tool call returned successfully.

## Normalization

Provider output is an input, not the web asset. Set `keep_raw: true` when the brief asks for the untouched SEKO original alongside the web clip; the fetch step then also keeps `assets/video/raw/{clip-id}.mp4`. The fetch step re-encodes to the manifest canvas, constant frame rate, exact duration, H.264 `yuv420p`, short GOP, `+faststart`, and no audio unless requested. Verify with `scripts/verify_media.py` and inspect a contact sheet from `scripts/contact_sheet.py` before delivery.

## First-clip gate

Run this gate on the representative dive before batching the rest, and again on the connectors before assembly:

1. `ffprobe` confirms canvas, constant frame rate, exact duration, frame count, `h264`/`yuv420p`, and the audio policy.
2. Compare each clip's frame 0 with its source still; inspect a four-frame progression for text, watermark, deformation and identity drift.
3. Play each connector for continuity; record observed phases and timestamps and compare them with the approved shot plan.
4. A clip that fails this gate is a failed attempt, not an accepted variant: report it, keep the file for reference, and request a replacement within the authorized count.
