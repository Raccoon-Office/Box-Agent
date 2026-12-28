# Artifact Protocol

How Box-Agent reports files produced during a session, and what the host
must do to render them.

## Contract in one paragraph

`session/new.params.cwd` is the session's stable working directory. Box-Agent
does not allocate a per-session output directory and never changes that cwd.
The shared system prompt selects task directories: use cwd when it is empty,
contains few files, or holds only this task's files; create an ordinary task
subdirectory when cwd contains many unrelated files. Multiple related outputs
alone do not require a new directory. Honor an explicit user destination.
This is file organization, not workspace state. Artifact discovery consumes
paths returned by the current tool. Box-Agent sends one
`tool_call_update` per artifact, with `rawOutput.type == "artifact"` as the
discriminator. Markdown links inside `agent_message_chunk` text are decoration
only—do not parse them as the source of truth for files.

Workspace changes alone never establish task ownership: concurrent tasks may
share the same cwd. A publication record describes a file's delivery placement,
not which task produced it. Read, planning and structured write tools skip
recursive snapshots. For patch and email attachment writes, verify the current
bytes against the tool's committed change receipts. For shell commands, code
execution and unknown extensions, retain bounded pre/post snapshots on worker
threads. A parallel batch shares snapshots only among calls that need them.
Both receipt and snapshot discovery require the exact absolute or
workspace-relative path in the current result. A directory or a nested file's
basename is insufficient.
Parallel results are attributed to their own tool call, never to the first call
in the batch. Files only changed by another task are not emitted or registered.

For `read_file`, the model sees a `File: <requested path>` label above each
numbered page or byte fragment. This label stays out of the host result and
artifact detection. Bracketed references in the file body still work as before.

Structured artifact outputs and bracketed file references remain available
without snapshots. Scripts that do not return output paths must explicitly
publish their deliverables with `publish_artifact`; silent workspace writes do
not become task artifacts. This changes discovery only, not cwd or directory
allocation. It does not repair already misattributed historical task records.

Successful `write_file`, `staged_file_write`, `append_file`, and `edit_file`
commits return structured artifact paths, so revisions remain discoverable when
the workspace scan reaches its file or time limit. This does not publish an
unmarked file as a primary deliverable: producer metadata still determines
`primary` / `supporting` placement and suppresses intermediate files. Unchanged
append/edit operations and failed writes do not announce a new revision.

### Internal metadata storage

New publication, intermediate-asset and delivery-scope records (and legacy chat-retention
markers)
live under the workspace's `.box-agent/artifact-metadata/` directory. File and
directory-scope records use separate `files/` and `scopes/` directories. Each
record is keyed by the SHA-256 of its canonical absolute path (UTF-8), and stores
`{"path":"/absolute/path","metadata":{...}}`. Writes replace independent records
atomically; they do not create adjacent `.filename.artifact.json` files or
`.artifact-delivery.json` declarations in business directories.

Runtime callers provide their workspace explicitly. Producer subprocesses inherit
`BOX_AGENT_WORKSPACE_DIR`, so changing a script's cwd does not change the metadata
root. Standalone producers infer an enclosing workspace or use their output
directory when no workspace is available. Internal storage must not redirect
through symlinks or junctions. The runtime and shared Python metadata helper
allow the configured global data root (`BOX_AGENT_HOME`, default `~/.box-agent`)
to be a directory symlink or Windows NTFS junction: they resolve that root to an
existing target, then validate and access metadata beneath the resolved root.
Broken or cyclic links fail; workspace-local `.box-agent` directories and
metadata subdirectories remain subject to the redirect guard. In a Git
workspace, the internal `.box-agent` directory is excluded locally without
editing the user's `.gitignore`.
Record classification and bounded publication scans also use the resolved store,
so changing the profile target's directory name preserves intermediate-file
provenance.

Chat references no longer block deletion. Earlier versions kept a shared
derived cache under `<BOX_AGENT_HOME>/artifact-metadata/retained/` so that a
delete or overwrite of a file referenced in chat was refused; that protection
was removed. The directory is only read for compatibility with records written
by older versions, and new versions do not register entries in it. Legacy
`retain_for_chat` markers are preserved when metadata is merged but no longer
reject mutations.

The guarantees are now separate:

- **Reference records** (publication and intermediate metadata) describe what a
  file is and whether it is delivered. They do not decide whether it may be
  deleted.
- **Deletion approval**: deleting files goes through the dangerous-command
  approval. Sessions in `full_access` permission mode skip that approval.
- **Backups** (best effort, as before this change): before an approved shell
  delete, the operands written in the command, plus the files a written
  wildcard matches, are copied to `~/.box-agent/trash/<timestamp>/`. This also
  runs under `full_access`. The list is a simple reading of the command, not
  a prediction of shell semantics: variables, command substitution, some
  quoting forms and PowerShell lists may be missed, a target outside the
  allowed scope is not copied, and only regular files are copied. A missed or
  failed backup never stops the approved delete, and the list never refuses
  a command. Shell deletes are therefore not guaranteed to be reversible;
  use version control (for example Git) for files that must be recoverable.
- **Turn-scoped refusals**: when the user refuses a delete, that refusal is kept
  for the rest of the turn, so the same deletion is not retried in that turn.

Filesystem roots and aliases resolving to them never become reference
metadata. HTML links such as `href="/"` and `<base href="/">` must not create
root metadata or interrupt a successful file write. Session restoration ignores
legacy root references without rewriting the log.

Single-file mutation checks use exact path and ancestor lookups. Directory checks
scan only the affected subtree, with the existing limits; they do not enumerate
unrelated publication/intermediate history. Internal-path
classification is relative to the workspace: a workspace itself beneath the
user's `.box-agent` profile still contains ordinary deliverables.

Ordinary reads and missing references skip directory traversal. Explicitly
published files use their own publication decision. An existing unmarked candidate
can be a copy of a private asset, so discovery enumerates metadata names in
the workspace, including nested stores and legacy markers. This lookup does
not collect signatures or stat unrelated business files. If it cannot complete
within its budget, keep the tool result and omit the unverified file card.
Legacy adjacent sidecars and `.artifact-delivery.json` scopes remain readable.
Existing markers are not rewritten or deleted; later metadata updates use the
internal store. This storage change
does not change artifact event fields, delivery placement or host card behavior.

### Intermediate files produced by scripts

Producers can keep an output available on disk without automatically publishing
it to the host. Before writing `slide-01.png`, use the shared producer metadata
helper to register `{"type":"intermediate_asset"}` for that path in internal storage.
The marker applies to that exact file, including later revisions. Both output-text
reference detection and workspace-diff detection honor it; neither guesses from
directory names or extensions. Missing, malformed, or oversized (>4 KiB) metadata
does not suppress publication. Internal records and legacy publication sidecars
and `.artifact-delivery.json` are protocol metadata: none becomes an artifact or
gets its own metadata record.

An I/O error while opening publication records skips automatic artifact discovery
for that result, preserving the successful tool result without risking publication
of intermediates.

`generate_image` persists this metadata before returning, including `sha256` and
`size_bytes`. Discovery enriches script-produced markers with these fields while
the original exists. Within the same workspace, an unmarked byte-identical file
inherits intermediate status after rename or copy, and receives its own record.
The old record is retained as file provenance even when its image was moved.
This uses an index rebuilt per discovery call, not a process-global cache or
separate session-state database, and works after runtime restart. Content hashing
is bounded to 64 MiB per file and uses the existing workspace scan limits.
Changed-content derivatives are not inferred from hashes; their producer must
mark them explicitly. Independent image delivery remains supported.

The bundled HTML/PPTX exporter, PPTX QA renderers (Poppler, pdf.js, and Quick Look),
and SN renderers mark single-page screenshots and SN partial/focus review sheets
this way, including partial images left by failed rendering. They leave the
whole-deck overview and final HTML/PPTX unmarked. Tools can still read marked images for QA. If the user
explicitly requests a screenshot as a deliverable, register
`{"type":"artifact"}` and reference the file in tool output, or return a structured
`type: "artifact"` result. Markers do not retract previously published messages.

## Producer-declared delivery scopes

A workflow can register its work directory with
`{"schema_version":1,"default":"intermediate"}` through the shared producer
scope helper. The declaration is kept in internal storage. This declares a directory
boundary, not a filename heuristic or a session-global mode. Both structured
tool results and automatic file discovery treat files within that scope as
working files until the producer registers a per-file record with `type: artifact`.
These explicit registrations form the delivery list. Directory discovery stops
at the session workspace boundary; other workspaces are unaffected.

Fast PPT preparation and SN preparation declare their own directories. Completed
HTML/PPTX builders register their output after success. Standard's `build` also
registers the whole-deck overview; `asset-contact` never registers review sheets.
Fast `make_contact_sheet.js --publish-artifact` registers a requested final overview.
For explicit extra deliveries use `artifact_delivery.js publish FILE...` (Fast),
or `deck.py publish ROOT --path FILE` (SN, repeat `--path` for multiple files).

Within a scope, `generate_image` defaults to intermediate when `publish_artifact`
is omitted. Explicit `true` registers a requested standalone image; outside a
scope the default remains standalone publication. Already published chat messages
are not removed. Workflows that bypass preparation must declare their scope before
creating assets. Changed-content derivatives within the scope remain intermediate.

## Wire format

`session/update` → `tool_call_update` → `rawOutput`:

```json
{
  "type": "artifact",
  "kind": "image",
  "filename": "chart.png",
  "rel_path": "sales-analysis/chart.png",
  "abs_path": "/Users/me/ws/sales-analysis/chart.png",
  "uri": "file:///Users/me/ws/sales-analysis/chart.png",
  "mime": "image/png",
  "size": 12480,
  "sha256": "a1b2c3d4e5f60718",
  "produced_at": "2026-05-14T09:41:40+08:00",
  "tool_call_id": "call_xxx"
}
```

### Field reference

| Field          | Type           | Notes |
| -------------- | -------------- | ----- |
| `type`         | string, const  | Always `"artifact"`. Dispatch on this. |
| `kind`         | enum           | One of: `image`, `document`, `spreadsheet`, `presentation`, `data`, `code`, `archive`, `video`, `audio`, `file`. Use this to pick the renderer. `file` is the catch-all. |
| `filename`     | string         | Bare filename, e.g. `chart.png`. Display label. |
| `rel_path`     | string         | POSIX path relative to the session cwd, e.g. `sales-analysis/chart.png`. **Prefer this** for download/link generation when the artifact is inside cwd. |
| `abs_path`     | string         | Absolute filesystem path on the runtime machine. Only useful when host and runtime share a filesystem. |
| `uri`          | string         | `file://` URI. Convenient for `<img src>` / `<a href>` when the host is local. |
| `mime`         | string         | RFC-2046 MIME, e.g. `image/png`, `text/markdown`. Always present (`application/octet-stream` if unknown). |
| `size`         | integer        | Byte size. `-1` if unavailable. |
| `sha256`       | string         | First 16 hex chars of SHA-256. Stable cache/dedup key — same content ⇒ same hash. Empty when the file is too large to hash (>64 MB). |
| `produced_at`  | string (ISO-8601) | Timezone-aware timestamp of detection. |
| `tool_call_id` | string         | Tool call that produced the artifact. The same id appears on the `tool_call_update`, so the host already knows which call to attach this to. |
| `layout_id`    | string, optional | Controlled layout identifier. Present only for recognized artifacts such as `roadmap-swimlane-v1`. |
| `edit_mode`    | enum, optional | `editable` means the host may enable the trusted editor after its own artifact-identity checks. `read_only` means the host must keep editing and persistence disabled. Missing is read-only. |

### Kinds → suggested renderers

| `kind`         | Render with                                |
| -------------- | ------------------------------------------ |
| `image`        | `<img>` preview, lightbox on click          |
| `video` `audio`| HTML5 `<video>` / `<audio>` with controls   |
| `document`     | Inline markdown / HTML / PDF preview        |
| `spreadsheet`  | "Open in Excel" CTA + sheet/row count chip  |
| `presentation` | Deck thumbnail + "Open in PowerPoint" CTA   |
| `data`         | Tabular preview (first N rows) for csv/tsv/json |
| `code`         | Syntax-highlighted code block               |
| `archive`      | "Download" CTA + listing of contents on hover |
| `file`         | Generic download chip                       |

## What the host needs to implement

### 1. Listen on `rawOutput.type`

Add a branch to your `tool_call_update` reducer:

```ts
function handleToolCallUpdate(update: ToolCallUpdate) {
  const ro = update.rawOutput;
  if (!ro || typeof ro !== "object") return;

  switch (ro.type) {
    case "artifact":      return upsertArtifact(update.toolCallId, ro);
    case "web_search":    return upsertWebSearch(update.toolCallId, ro);
    case "memory_search": return upsertMemorySearch(update.toolCallId, ro);
    case "sub_agent_progress": return appendSubAgentProgress(update.toolCallId, ro);
    default: return;
  }
}
```

### 2. Maintain a per-session artifact list

Key by `sha256` (or `rel_path` if hash is empty) so the same file delivered
twice in the same session collapses to one entry. New emissions of the same
path replace the previous metadata (size / produced_at can change after a
rewrite).

```ts
type ArtifactKey = string; // sha256 || rel_path
const artifacts = new Map<SessionId, Map<ArtifactKey, Artifact>>();
```

### 3. Resolve files for the UI

- **Local host (CLI / desktop)**: open `uri` directly, or read from
  `abs_path`.
- **Remote host (web)**: stream the file via your own download endpoint, e.g.
  `GET /api/sessions/:sid/files?rel_path=sales-analysis/chart.png`. Resolve it
  against the host-owned session cwd and enforce the host filesystem policy.

### 4. Strip artifact references from the rendered transcript

The agent may reference files in markdown like
`[chart](sales-analysis/chart.png)` for human readability. These are *not*
the dispatch path — they exist because users read them. The host should:

- Render the markdown as-is in the transcript bubble (so users see the
  reference inline), **and**
- Show the structured artifact in a dedicated panel / chip alongside the
  bubble (so users can preview, download, copy link).

Do not deduplicate the structured emission against the markdown link.

### 5. Session directory contract

The host must pass the user-selected workspace as `session/new.params.cwd`.
Do not preallocate a separate directory per conversation. Box-Agent creates
`cwd` if it does not exist, then keeps it unchanged for the session lifetime.
The model alone decides whether a particular General-mode task benefits from a
child directory, unless the user names an explicit destination.

`_meta.workspace_layout.selected_root_dir` remains optional display metadata.
The following legacy inputs are accepted during the current compatibility
series, logged once per session as a warning, and ignored:

- `_meta.artifact_mode` / `_meta.artifactMode`
- `_meta.artifact_root` / `_meta.artifactRoot`
- `_meta.artifact_root_dir` / `_meta.artifactRootDir`
- `_meta.session_workspace_dir` / `_meta.sessionWorkspaceDir`
- `_meta.workspace_layout.artifact_root` / `artifactRoot`
- `_meta.workspace_layout.artifact_root_dir` / `artifactRootDir`
- `_meta.workspace_layout.session_workspace_dir` / `sessionWorkspaceDir`

They must not affect tool cwd, artifact scanning, prompts, or output paths.
Remove them from host integrations now; Box-Agent will remove the fields from
its accepted schema in the next major release. There is no output-directory
environment variable replacement.

## Roadmap protocol handling

Box-Agent validates the controlled Roadmap HTML and publishes a simple host
contract. A recognized artifact receives `layout_id=roadmap-swimlane-v1` and
`edit_mode=editable` when its safe structure and generator, artifact, schema,
geometry, and renderer versions are supported. A safe, recognizable artifact
with unsupported protocol versions receives `edit_mode=read_only`. Runtime JS
and CSS bytes are not compared, so formatting, comments, and compatible
same-version runtime changes do not disable editing. Hosts may run
a recognized renderer in an isolated sandbox to preserve responsive layout,
but must hide editing controls and reject persistence unless the mode is
`editable` and their own artifact identity, path, hash, and revision checks
pass. Missing/unknown modes are read-only. Unsupported protocol versions use
a script-free fallback. Malformed or unsafe controlled HTML receives no
`layout_id` and must be blocked by the host.

## Non-goals

- **No streaming chunks for artifact content.** The artifact payload is
  metadata only; the host fetches bytes from `uri` / `rel_path` on demand.
- **No artifact deletion events.** If the host deletes a delivered file,
  that's a host-side concern.
- **No legacy field aliases.** The wire schema is exactly the fields above.
  Older field names (`artifact_type`, `path`, `mime_type`, `size_bytes`,
  `sandbox_workspace`) are removed — update host code in lockstep with the
  Box-Agent release.

## Example: end-to-end

User asks for "a sales chart" in a cluttered workspace. The model creates
`sales-analysis/`, then `execute_code` writes `sales-analysis/sales-q3.png`.
Box-Agent sends:

1. `tool_call` (start) — `tool_call_id=call_42`, `tool_name=execute_code`.
2. `tool_call_update` — `status=completed`, `content=[…stdout…]`.
3. `tool_call_update` — `rawOutput.type="artifact"`, with the envelope shown
   above.
4. `agent_message_chunk` — `Here's the chart: ![sales-q3](sales-analysis/sales-q3.png)`.

The host's reducer:

- Step 2 closes the tool call status.
- Step 3 appends `sales-q3.png` (kind=`image`) to the session's artifact
  panel; the chip shows `12.4 KB · sales-analysis/sales-q3.png`.
- Step 4 renders the markdown image inline. The `<img>` `src` resolves the
  same file (host is free to substitute its own download URL for the relative
  path).

## Versioning

The schema is versioned by Box-Agent's PyPI release. Treat additive fields
(new `kind` values, new optional keys) as backwards-compatible; treat
renames or removals as breaking, in which case Box-Agent ships a major bump
and this document is updated in the same commit.

## Explicit publication tool

`publish_artifact(path)` promotes an existing workspace file by writing its
`type: artifact` internal record and returning a structured artifact result. The shared
engine emits the same `ArtifactEvent` consumed by CLI and ACP. Files previously
marked intermediate can be promoted without changing their bytes. Missing or
outside-workspace paths (including symlinks) are rejected; metadata write failures
return a failed tool result.

Transaction inputs under the workspace's root-level `.box-agent-staging/`
directory are internal and never delivered, even with a `type: artifact`
record. Only the final destination after `publish_artifact(action="commit")`
can be discovered and delivered under the normal publication rules.

Already published files need no extra call: presentation builders and
`generate_image(publish_artifact=True)` retain their publication behavior.
There is no end-of-turn manifest overriding these outputs. Artifact envelopes
may also include an optional producer-supplied `description`.

### Delivery placement

Every normalized artifact event carries `placement`: `primary` when the producer
explicitly registered the file with a `type: artifact` record (including
`publish_artifact` and final builder outputs), otherwise `supporting`. Merely
writing or discovering a file does not declare it a final deliverable. CLI and
ACP share this classification; ACP forwards it unchanged.

Hosts collect all primary paths for delivery, keep the latest revision per path,
and choose a default preview separately. Final-answer mentions and filenames
must not override an explicit placement. No turn-end delivery manifest is
required, and this change does not migrate historical tasks.
