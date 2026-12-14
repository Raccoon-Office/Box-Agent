# Project schemas

## `content/story.json`

```json
{
  "meta": {
    "title": "Story title",
    "kicker": "Optional short genre or series label",
    "subtitle": "Short deck",
    "description": "Search and share description",
    "note": "Optional adaptation note",
    "style": "anime | cinematic | cgi",
    "ui": "folio | caption | graphic",
    "connectorSpan": 1.2,
    "scrollSnap": true,
    "snapThreshold": 160,
    "connectorPlaybackRate": 0.8
  },
  "chapters": [
    {
      "id": "01-opening",
      "label": "Opening",
      "eyebrow": "Chapter 1",
      "title": "A concise title",
      "subtitle": "Place or phase",
      "accent": "#B85C3C",
      "copyPosition": "left | right | bottom | center",
      "span": 4.6,
      "linger": 0.35,
      "paragraphs": ["Short paragraph one.", "Short paragraph two."],
      "tags": ["Source", "Theme"],
      "still": "assets/images/scenes/01-opening.webp",
      "clip": "assets/video/dives/01-opening.mp4"
    }
  ],
  "connectors": ["assets/video/connectors/01-opening-to-next.mp4"],
  "sources": [{"label": "Source title", "url": "https://example.com"}]
}
```

Requirements:

- `id` values are unique, filename-safe, and stable.
- `style` controls art direction; `ui` controls header, panel, typography, and navigation. Do not infer one from the other.
- For a continuous take, `connectors.length` is `chapters.length - 1`. Use `null` only when the user accepts a visible cut.
- Keep paragraphs short enough to display together at the minimum supported viewport.
- `copyPosition` is optional. Choose it against the scene's focal subject and safe negative space.
- `span` is measured in viewport heights, not seconds. Larger values gives the chapter more reading and motion distance.

## `prompts/video-manifest.json`

The manifest describes the intended clips. Set `provider: seko` and run `scripts/seko_pipeline.py . plan`.

```json
{
  "provider": "seko",
  "seko": {
    "video_model": "i2v-doubao-seedance-2-0-mini",
    "aspect": "16:9",
    "resolution": "720p",
    "connector_mode": "first_last",
    "representative_gate": false,
    "canvas_id": "",
    "canvas_name": "",
    "idempotency_prefix": ""
  },
  "duration": 6,
  "target_width": 1280,
  "target_height": 720,
  "fps": 24,
  "crf": 20,
  "gop": 8,
  "generate_audio": false,
  "dives": [
    {
      "id": "01-opening",
      "prompt": "prompts/video/dives/01-opening.txt",
      "still": "assets/images/scenes/01-opening.png",
      "output": "assets/video/dives/01-opening.mp4"
    }
  ],
  "connectors": [
    {
      "id": "01-opening-to-next",
      "from": "01-opening",
      "to": "02-next",
      "prompt": "prompts/video/connectors/01-opening-to-next.txt",
      "output": "assets/video/connectors/01-opening-to-next.mp4"
    }
  ]
}
```

Field notes:

- `seko.video_model` must exist in the live `list_models` result for `generate_image_to_video`; the plan step echoes it so the agent does not invent an id.
- `seko.aspect` is mapped to the tool's `vision_ratio_id` by value (`16:9 → 1`, `9:16 → 2`, `4:3 → 3`, `3:4 → 4`, `21:9 → 5`, `1:1 → 6`).
- `seko.resolution` must be a label the chosen model exposes; the plan step fails loudly otherwise.
- `seko.connector_mode`: `first_last` sends both boundary frames as first and last frame; `reference` sends the departure frame only when the model rejects two-frame conditioning.
- `seko.canvas_id` is filled with the real id after the canvas exists, so every phase reuses one canvas.
- The plan step also writes the fully merged prompt for each clip to `tmp/seko/prompts/{clip-id}.txt`; that file's text is what goes into the SEKO request unchanged.
- `plan.json` lists ordered `batches`, each with a `phase` and 1–10 `clip_ids`. Each batch requires one confirmation card. Dives precede connectors. A positive `plan --limit` restricts both the clip list and the planned batches to that preview.
- `seko.representative_gate` (default `false`) puts the first dive in its own batch for inspection before grouping the remaining dives. Enable it when motion style drift is a real risk.
- `seko.idempotency_prefix` keeps request keys distinct when one canvas hosts several projects.
- `keep_raw` (optional, default `false`): when a delivery also has to include the untouched SEKO original, the fetch step copies the downloaded provider file to `assets/video/raw/{clip-id}.mp4` before normalization.
- `duration` is a whole number of seconds, 4–15, and is also the normalized output duration. Per-clip `duration` overrides it for a single entry.
- The first/last frame cache is `assets/video/frames/{dive-id}-{first|last}.png`, extracted from normalized dives, never from the source stills.
- Receipts live in `tmp/seko/receipts.json`; `plan.json`, `uploads-*.json` and the receipt template are written next to it.

## `tmp/seko/receipts.json`

```json
{
  "canvas_id": "abc123",
  "clips": {
    "01-opening": {"kind": "dive", "task_id": "t-1", "video_url": "https://..."},
    "01-opening-to-next": {"kind": "connector", "task_id": "t-2", "task_file": "tmp/seko/tasks/t-2.json"}
  }
}
```

A clip entry needs `task_id` plus exactly one of `video_url`, `task_file`, or `local_file`. `scripts/seko_pipeline.py . status` reports which clips still lack a usable receipt.
