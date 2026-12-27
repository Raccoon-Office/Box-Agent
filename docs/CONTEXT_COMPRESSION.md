# Context Compression

Box-Agent controls durable context growth at two boundaries:

1. Tool results are persisted before they can dominate a later model request.
2. Conversation history is compacted when the next request reaches the effective input limit or the provider rejects its length.

The two mechanisms are deliberately separate. Tool-result storage is lossless at the storage layer: the complete result remains on disk while the model keeps a preview and the recovery path. Context summarization is lossy, so it runs later and preserves a bounded working set.

Images use a session-owned attachment store and request-only projections.
Uploads, native image inspection and persisted CUA screenshots share a 30 MB
request-body budget. Explicit legacy round or encoded-byte limits still apply.
Session Log records image references and delivery state.
See [Image context](IMAGE_CONTEXT.md) for eviction order and recovery.

Before starting compaction, the kernel checks the projected system message and
the tool schemas offered for this step against the main model's input budget.
If these alone exceed the budget, skip the remote summary and use local recovery
and budget checks. A smaller summary window can still use an independent
summary without the main schemas when the rebuilt main request can fit.

Summary preflight reuses applicable API usage from the same route. An input count reported for the rejected main request takes precedence over earlier response usage. New instructions, images and tool schemas contribute their local token cost multiplied by the route’s calibration ratio. Trimming and retries retain the measurement and apply the net change in projected input, even after the message carrying usage has been cut. If the summary service reports a newer input count, the next retry uses that count and excludes the discarded summary output. With no applicable usage, and after compaction until fresh usage arrives, the runtime uses the calibrated local estimate of the complete request. For a declared window it reserves 1,024 tokens of framing headroom and requires room for at least `min(8192, configured_output)` output tokens. The request and its instruction both use `max_tokens = min(configured_output, window − input − 1024)`. Tightening this number triggers another measurement of the rendered request. Clients with fixed output limits need room for the entire configured output. An undeclared output cap defaults to 8,192. With an unknown window, preflight uses the supplied session input limit.

When an ACP prompt selects a model with a smaller safe input budget, Box-Agent
prepares the full request against the target model before changing the session
binding. If the request exceeds the budget, the previous session's summary
route compacts the history with room for request assembly and any required
Skill reading notice. Box-Agent then prepares the complete target request
again. An unsuccessful target-budget check returns `MODEL_SWITCH_CONTEXT_PREPARATION_FAILED` and
keeps the previous binding, original history and submitted user message with
its attachments. The target model receives the request only after it passes
this check.

When required images cannot be adopted for an ordinary request, `ErrorEvent.error_code` is `INPUT_IMAGE_NOT_ADOPTED` (ACP `errorCode`). The original `INPUT_IMAGE_NOT_ADOPTED:required_image_unavailable_or_over_budget` message and `error_details.reason` remain available for diagnostics. Hosts should translate the code at display time and support older text-only records. Model-switch failures retain `MODEL_SWITCH_CONTEXT_PREPARATION_FAILED`.

The same preflight applies when `session/resume`, `session/load`, or repeated
`session/new` rebinds an existing live session with a smaller model (for example,
while changing its execution profile). Restore keeps the accepted model and
defers the requested binding to the next prompt, which may override that choice.
Restore itself does not call a model. A cold restore without a live previous
session has no previous client to reuse and retains the ordinary bounded
compaction path with the supplied model.

## Request lifecycle

```text
tool finishes
  -> persist its result and any session-owned image attachments
  -> append tool messages and attachment references
  -> before the next main request, apply the aggregate budget to unsent results
  -> flush any resulting edits to the Session Log and update live history
  -> select retained images and enforce image/request-body budgets
  -> reserve the request-only image cost from the text-history limit
  -> compact conversation history when necessary
  -> attach the selected images at their message positions and call the LLM
  -> commit the accepted response and advance the image inference counter
```

## Native image input

When no legacy strategy is explicit, the runtime selects native inspection
when the current model declares image support. Other models use the configured
proxy and receive text. Capability
resolution checks explicit declarations, current-model catalog tags and then
the maintained model-name allowlist.

Native tool results name the images read. A runtime user message follows the
completed tool batch and carries its question and image references. Real
uploads stay with their original user input. The provider loads the archived
pixels into those positions for each request. To fit the 30 MB body limit,
the runtime replaces affected messages with their remaining images and an
omission notice. A smaller summary-model budget can exclude pixels from that
summary alone. Session traces and provider debug logs redact the raw pixels.

Main and summary requests each send at most 50 images, including uploads,
historical screenshots and video frames. The runtime omits the oldest images
first and preserves text, tool results and archived originals. Omissions made
for a summary do not change conversation history.

If a provider rejects a request before producing output and reports a lower
limit, the runtime checks the sent image count even when the gateway reports
only the limit. It retries once with fewer images if the request exceeded
that limit. Main requests use the lower limit for the rest of the run.
Summary requests track their provider's limit separately.

Provider usage includes image input. The assistant message retains a numeric
request-only estimate for usage recorded without a request snapshot. Snapshots
also recognize request-only messages already covered by measured usage. The
local context calculation uses image dimensions, and the transport budget uses
the encoded byte length.

## Large-table processing before context growth

For CSV/TSV/Excel calculations, shared capability-gated guidance prefers a small
schema/sample and data profile, then full-record processing with `execute_code`
or an existing Python interpreter through `bash`. Parsing may be chunked, but
sampling is not evidence of complete computation. Validate record counts,
types, missing values, parse errors and task-specific reconciliation; never
silently drop bad records. Return aggregates, validation results and bounded
exceptions, then reopen saved outputs and verify their format and key totals.

With file tools enabled, `validate_table` enforces a completion gate for existing
local CSV/TSV inputs explicitly referenced by the current user turn. After read
authorization it pins source SHA-256 and parses every original record to EOF,
including superseded, cancelled and tail records. The declared contract must
cover every column: required/nullable, text, integer, finite decimal with bounds
and scale, date, boolean or explicit enum values.

Source fingerprinting checks file identity, size and modification time across
the open handle and path, and retains change-time checks between handle reads.
On Windows, handle/path comparisons omit `ctime` because the two APIs can expose
change time and creation time respectively; macOS/Linux retain that comparison.
Full-file SHA-256 checks still reject changed input contents.

User supplements received during a run add their explicitly referenced inputs to
the same gate without discarding earlier receipts or relaxing the locked purpose.
Quoted and Markdown paths are matched as whole paths, not as extra bare filenames.
The CSV parser supports fields up to at least 16 Mi characters, retaining any
higher process-wide allowance; parser errors still leave EOF coverage unverified.

The default `profile="declared_fields"` applies the user's actual field rules,
including legitimate negative amounts, revision zero or higher precision.
Column names never select domain semantics. Explicit `profile="transaction_v1"`
for matching order/refund requirements enforces required IDs, integer revision >= 1,
finite nonnegative amount with at most two decimal places, status and present
region/currency as enums, date as a date, and is_test as a boolean. These fields
cannot be weakened to nullable/text. The selected profile is locked with the
field contract and inherited by later calls; it cannot be downgraded after
discovering invalid data.

Receipts contain source/contract hashes, logical record counts, per-field counts
and at most 20 error samples. Session Log events `table.inputs`, `table.validation`
and `completion.check` retain audit evidence. Model claims and public result JSON
cannot credit a gate. Missing receipts and an invalid table this run wrote allow
at most two repair prompts. Validation state never blocks `bash`,
`execute_code` or `sub_agent`. An unmet check never replaces the model's reply.
Table data/evidence issues (missing, incomplete or failed validation, changed or
unreadable input) are *advisory*: the turn ends normally, the loop yields a
non-fatal `ErrorEvent` with `COMPLETION_GATE_UNSATISFIED` beside the reply, and
ACP reports it as `_meta.completionUnverified` while `ok` stays true. Any other
unmet check means an operation is undone (a pending table move/deletion, a
declared table edit/replacement never written (`TABLE_CHANGE_NOT_WRITTEN`), a
`write_file` draft never finalized, an MCP App card awaiting confirmation): the
turn ends with `StopReason.ERROR` and the reply as its final content, and ACP
returns `ok=false` with `errorCode=COMPLETION_GATE_UNSATISFIED`, also when
advisory issues are present. Every declared table is checked, so an advisory on
one table never hides undone work on another. A provider refusal follows the same rule.
`completionUnverified` is scoped to the request that produced it. Scanned field
contracts cannot be relaxed, and later turns must revalidate.

Interactive user questions and plan-approval pauses retain pending checks.
`completion.paused` stores capability-owned inputs, hashes, locked contracts,
roles and scan receipts in Session Log; a reopened session restores them before
adding any newly supplied inputs. An in-memory conversation uses a scoped
checkpoint on its existing tools. Transcript text and public tool JSON are never
replayed as validation evidence. Resumed checks recheck current file hashes;
missing capabilities or unsupported checkpoints block completion. A terminal
success, failure or cancellation closes the pending task with `completion.closed`,
so an unrelated later task starts fresh. Only Session Log provides durable state.

Declare `purpose` before the first scan: `diagnosis` only inspects/reports errors;
`computation` is the initial default. Omitted later calls inherit the run's
locked purpose. The `table.purpose` event records this decision; it cannot be
changed after discovering invalid data. Both purposes require every original
input/field, EOF and hashes matching the validated version. Invalid records in
an original input never fail the task under either purpose: the model computes
anyway and states in its reply which records were invalid and whether it kept,
excluded or corrected them. It must not edit an input to make validation pass.

For user-requested in-place edits/appends, declare `source_mode="edit_target"`
on that file's first validation call, before writing. The default `input` role
remains immutable, and roles cannot change after scanning starts. An edit target
must first receive a complete original scan; the original receipt is retained.
Each edited version must be fully rescanned with the declared field contract and the
final version must be valid, even in diagnosis mode. A write without a new scan
requests validation instead of treating an expected edit as irreparable source
damage. Other input files retain their immutable hashes. This declaration must
match the user's instruction; it does not authorize writes or prove edit intent,
and normal tool permissions and producer write receipts remain unchanged.
For schema-changing edits, declare `output_fields` alongside the original
`fields` before the first scan. Both contracts are locked. Later calls can omit
`fields` to inherit the applicable final contract; original and final scans must
each cover every column and record.

Pure file management uses explicit roles before the operation. `delete_target`
without fields prepares deletion, even for a malformed CSV; completion requires
the path to be absent. `replace_target` with the required final `fields` prepares
whole-file replacement without processing old records; after writing, call
the validator again to fully validate the new file. These preparation calls
return `operation_ready=true`, `validation_complete=null`, `data_valid=null`,
and record `table.file_operation`, not data-scan evidence. They retain the old
hash but never certify the old data or authorize the actual write. A deletion
not performed, or an edit/replacement that never produced a new version (the
file is unchanged, missing or no longer a regular file:
`TABLE_CHANGE_NOT_WRITTEN`), leaves the turn incomplete. A new version written
but not re-validated is only advisory (`TABLE_EDIT_VALIDATION_MISSING`). Other inputs remain mandatory,
and roles/contracts cannot be switched after declaration. These roles must
match user instructions, not be used to skip validation of calculation inputs.

For a rename or move, declare `source_mode="move_target"`, `destination_path`
and the complete original `fields` before the first scan and before moving.
The destination must be different and absent, and is locked with the contract.
Both the declared absolute path and its resolved target are retained; the
declared path must still resolve to that target before and after hashing,
including after Session Log restore.
Unlike deletion preparation, this call still scans every original field and
record to EOF. After the authorized move, completion requires the original
path to be absent and the destination to be readable, without replaced symlinks,
with the full SHA-256 matching the original receipt. Invalid records in the
moved original are reported, not a failure. Copying without removing the source,
changing bytes, missing scans, or missing validation of other inputs blocks
completion. The original receipt and destination survive an interactive pause
and Session Log restore. This declaration neither moves a file nor changes
writer permissions or chat-reference protection; it verifies an already
completed move. A rename that also changes data is not covered by this role.

For scan calls, tool `success` and `validation_complete` mean the validation ran completely.
`data_valid` independently reports data quality, or `null` for an incomplete
scan. A completed diagnosis can return `success=true, validation_complete=true,
data_valid=false` and finish normally; a computation over the same data also
finishes and reports the invalid records. Legacy `valid` keeps its original meaning. Consumers must not
use tool success as a substitute for data validity. Task termination,
`completion.check`, and `table.validation` retain their separate outcomes.
Purpose must match the user's task; this declaration neither infers user intent
nor replaces business-delivery acceptance.

This proves **whole-source validation against the declared contract**. Business
meaning, allowed enums and bounds still come from task requirements; the gate
does not infer them or prove subsequent calculations/output correctness. Compute
and readback reconciliation remain necessary. Excel, paths discovered only in
tool output and sessions without this tool are outside this gate. Plan approval
and waiting for user input are not evidence of completed data processing.
`read_file` pagination, JSONL policy, 600-second waits and 429 behavior are unchanged.

## Oversized tool-result storage

`ToolResultStorage` in `box_agent/tool_result_storage.py` writes full results and builds previews. The shared CLI and ACP loop commits the chosen text to conversation history for both sequential and parallel tools.

### Immediate per-result check

The minimum shared model-facing result limit is 20,000 characters and scales with the active model's safe input window as `max(20,000, context_token_limit * 0.25)`. Tools that do not declare `max_result_size_chars` use this contextual limit; a tool may still declare a lower explicit operational bound. Only ordinary results that have not already been processed enter this generic policy.

These successful results can skip the immediate size check.

- A successful result that uses its `model_context` carries a budget exemption on the message.
- `read_file`, `query_jsonl`, and `search_files` declare infinity and rely on line/character pagination, cursor/structured summarization, and result-count/character pagination respectively;
- `bash`, `job_output`, and `job_kill` also declare infinity because they already apply one 50,000-character 40% head + 60% tail truncation inside the tool.

Successful pages from read-like tools are not externalized by the single-result check because persisting every normal page only to make the model read it again would create a loop. Infinity opts out of that immediate check, but a large parallel batch can still externalize its largest pages to satisfy the aggregate request budget. A tool can also request persistence of complete recoverable text through `ToolResult.persistence_content`.

When an eligible result exceeds the limit:

- a string is saved as `.txt`;
- an array containing only text blocks is serialized as formatted JSON and saved as `.json`;
- files live in the session's `tool-results/` directory, normally under `~/.box-agent/sessions/<session>/`;
- ordinary text uses a `<persisted-output>` head-and-tail preview. Recognized structured `web_search` results use the source preview described below.

A successful result is preserved when it is below the limit, contains an image or any other non-text block, or cannot be persisted. Empty output is normalized to `(<Tool name> completed with no output)`; for Bash this is `(Bash completed with no output)`.

Each invocation starts with its own result, even when a provider reuses a tool call ID. The writer finishes a uniquely named file before publishing the usual `<tool_use_id>.<ext>` name. A collision with different bytes uses a content-hash suffix. If the filesystem cannot create the hard link, the preview points to the completed file under its unique name.

On failure, the host retains the status, partial results and error. The model receives the tool's `model_context` when provided. It may contain an entire diagnostic, so both limits apply even for tools that normally return unlimited pages. The store saves only model-visible text when shortening it. A tool that already supplies a preview can pass the full recoverable output through `ToolResult.persistence_content`. For example, Bash keeps the start and end of a failed command's log and the reason it exited. If storage fails, the model receives a preview and a warning.

### Preview format

The preview algorithm:

1. Keeps at most 2,000 characters in total.
2. Preserves both the beginning and the end with an explicit omitted-middle marker.
3. Prefers nearby newline boundaries when that avoids partial lines.
4. Preserves the exact head and tail even for a single long line.

For an ordinary unprocessed result, the model-facing form is:

```text
<persisted-output>
Output too large (...). Full output saved to: ...

Preview (head + tail, up to 2.0KB):
...
</persisted-output>
```

For a self-bounded tool that supplies `persistence_content`, the body is labeled `Tool-bounded output` and contains the tool's existing bounded result instead of another generic preview.

### Aggregate fresh-result budget

Before preparing the next main request, the kernel budgets eligible tool results
after the last model response in the current projection. Injected user messages
and local replies leave those results eligible. If cancellation, a step limit, or an
ends-turn tool stops the loop after tool execution, the next turn or resumed
session checks that same tail. A subsequent model response closes the batch.
If a main request was already recorded and processing stopped before its
assistant reply, replay uses the `request/header` sequence to recognize the
tool messages already covered by that request. Their text stays stable even
if disk writes recover or the budget shrinks on retry. In-memory sessions
carry the same boundary on the submitted messages.

Local policy replies retain the assistant role for display, but carry
`runtime_kind="local_reply"` in the Session Log. They do not establish a model
round or close a pending tool batch. Refused user inputs remain auditable;
their sanitized runtime projections are not task anchors for compaction and
do not replace the accepted request used by tool authorization or discovery.

The Session Log retains `tool_result_budget_exempt` in message metadata and omits it from provider requests. A value of `true` protects an already processed result or final delivery notice. A value of `false` allows the batch to shorten failed replies, saved log previews and new search previews before their first submission. Missing values retain the tool defaults. Older `<persisted-output>` and `Error: <persisted-output>` receipts without this field stay unchanged. Unsent text and receipts count toward the budget even when protected. Appending a saved `raw_output` path preserves the prior exemption. The `model_context` equality check still runs after citation binding.

The default aggregate budget is `max(50,000, context_token_limit * 0.50)`
characters. A parallel batch can exceed it even when each page fits individually.
The store takes the largest eligible text results first, persists their complete
contents and counts each preview's actual length, including its recovery path.
For a failure with a saved log, it shortens only the preview and keeps the original path and exit diagnostic.
It stops when the batch fits or it exhausts the candidates. Multimedia results
and successful results whose write fails retain their current content.

When either limit requires shortening an eligible structured `web_search`
result, storage saves the full text first. The model preview includes
`full_result_path`, a source count and `refs`. It reserves titles, complete
URLs and citation tags for every source. When present, `refs[].images` keeps
the full image URLs, including signatures, separately from the source page.
These URLs count toward the budget and remain available for signature recovery.
For previews created at the single-result limit, only the passages may shrink.
The original paths and all source records stay intact.
Searches share the required reduction
in proportion to the text that can be removed, including path and JSON escaping
costs in the calculation. Top-level arrays remain arrays in client tool results.
Client events remain unchanged. Previews retain existing citation tags and never
assign new ones by position.

If the page body was already excerpted, the preview points directly to the full
file for this session. If that file is unavailable, the existing excerpt stays
in place. When delivery also exposed a separate raw JSON file to the model,
the preview keeps its `raw_output_path` and counts both paths in the budget.

The call ID connects each result to its query. A `Snippet` can supplement
a `Summary` when it matches more distinct query terms than any sentence in
the summary or adds a new sequence of digits. An excerpt can end naturally
without terminal punctuation. Skip supplements with visible cuts such as
ellipses or trailing commas. Also skip fragments already contained in the
summary after normalizing case and whitespace. Long runs compare against the
original summary before excerpting it so a claim cannot outlive a dropped
qualifier. Keep independent passages separate across budget passes.
If neither field supplies
evidence, fall back to `Content`, `passage` or `description`.

The preview ranks sentences by the number of distinct query terms matched.
For equal counts, prefer a new figure over a summary without numbers, then
prefer terminal punctuation and more matched characters. The earlier
220- or 420-character passage limit in long runs also selects whole sentences.
If a sentence does not fit, try another and retain the path to the original.
The preview keeps initials and common abbreviations such as `approx.`, `Sept.`, `Pvt. Ltd.`, `Rs.`
and `et al.` with the text that follows across spaces or a single line break,
even with closing quotes. This keeps qualifiers with the claims they modify
during ranking and trimming. A single line break also stays inside the sentence
when it follows text without terminal punctuation or when a period precedes
a line starting with a lowercase English letter. A blank line separates paragraphs.
Closing quotes stay with the preceding sentence when the preview reorders it.
A lowercase English continuation or a Chinese qualifier such as “的说法”
stays with the quoted claim. The punctuation inside the quotes counts when
ranking complete sentences.
For ASCII `.`, `?` or `!`, excerpting and splitting require whitespace after the
punctuation or its closing quotes to avoid cutting decimals and URLs.
In any evidence field, a single line break between digits can split a number or separate two
values. The preview preserves the separator and ranks and budgets both sides
together. It skips the whole passage if it cannot fit.
Sources take turns contributing whole sentences that fit. No model call is needed. Unrecognized results use the
ordinary preview. Protected text, required source metadata or failed saves may
leave the batch above budget. Later conversation summarization is unchanged.

For a logged session, the Session Log is the source of durable model history.
Each budget rewrite appends one derived `tool/result` before the request.
Its `surfaceOp` is `{"op":"replace","start":seq,"end":seq}` and
`sourceEventSeqs` is `[seq]`, where `seq` identifies the active node at that
message position. The event carries the new `data.message`, `data.surfaceDerived`
set to `true`, and `data.edit.reason` set to `tool_result_budget`. The default
store records `originalChars` in `data.edit` and includes `persistedPath` when a file is available.
After flushing the edit, the kernel updates the live message. Replay yields the
preview, while host history displays the original committed tool message once.
Existing duplicate records in older logs are retained. A third-party session
store can commit the full surface if it lacks single-message replacement. An
in-memory run applies the same budget directly to its message list.

## Context-limit compaction

### Capability and commit boundary

The Kernel supplies a `CompactionInput` to `CompactEnginePort`. The default
engine delegates to the existing compression algorithm; it does not replace
the request Context interface or introduce a second Skill loading policy.
Inputs distinguish the tool catalog used for runtime-state recovery from the
exact offered schemas used for estimation. They also carry the offered schemas in
request order for the summary, the available main-request prefix, the forced
recovery flag, and the summary-request input limit.

Context projects effective history before compaction. The engine calls the
Kernel's `before_summary` callback before a summary attempt or deterministic
fallback. The Kernel commits the returned surface and flushes it before changing
live messages. Ordinary requests that remain over budget after reprojection
tighten the history budget and retry, with at most three compaction attempts per
step. Request delivery/response callbacks remain unchanged. Static and managed composition preserve supplied compactors,
including falsey instances. `CompactionOutcome` retains legacy tuple iteration;
its limit flag must agree with its existing blocked mode.

### Threshold

The trigger is derived from the model's input budget:

```text
output_reserve = min(max_output_tokens, 20_000)
autoCompactThreshold = int(0.8 * (context_window - output_reserve))
```

On a 180,000-token window, a configured output of 8,000 gives a threshold of
137,600 tokens. Configured outputs of 20,000, 64,000, and 80,000 all give a
threshold of 128,000 tokens. A 256,000-token window with a 64,000-token output
limit gives a threshold of 188,800, and a 1,000,000-token window with a
100,000-token output limit gives a threshold of 784,000.

Before sending a main request with a known window, Box-Agent computes the
available output from the projected input and 1,024 tokens of envelope headroom,
with `output_reserve` as the floor. The request's output limit is the smaller of
the applicable output allowance and that available capacity. OpenAI-compatible
and Anthropic adapters apply the override to the current request only. Anthropic
recomputes its thinking budget below the effective output limit. With an unknown
window the request uses the configured allowance. Auxiliary requests still have
their own output caps.

Sub-agents use the same formula after their actual model has been selected.
The default `sub_agent_token_limit` is `null` (automatic), with a positive
explicit value acting only as an additional cap. Concurrent children derive
their own context budgets independently.

ACP model bindings may override both values with the selected model's
`contextWindow` and `maxTokens`. The Agent derives its input limit when the
session is created and recomputes it whenever the binding changes between
turns. When the binding omits a capability, the Agent uses the applicable
profile, client, catalog, or `config.yaml` values.

Automatic routing also checks each candidate's input budget before ranking it.
When the output limit is known, it uses the same `derive_context_token_limit`
calculation, including any smaller output cap for that auxiliary call. A missing
catalog output limit inherits the current client's output limit; if neither is
known, routing retains the legacy 80% window budget. Candidates with no remaining
input budget are excluded. If any candidate declares a context window, only
candidates with known, sufficient capacity are eligible. An insufficient pool
raises `AUTO_MODEL_CONTEXT_CAPACITY_EXCEEDED`; it never falls back to the largest
insufficient window or to a candidate with unknown capacity. Entirely missing
window metadata retains legacy routing with `context_capacity=unknown`; this
does not establish capacity safety. Known-capacity diagnostics include
`context_capacity=estimated` and `input_token_budget`. These checks use routing
estimates and do not replace the full-request accounting and compaction below.
If a capacity-checked model cannot be bound, `AUTO_MODEL_BINDING_FAILED` stops
the call instead of silently inheriting the previous, unverified client budget.
The resolved client also receives the selected candidate's known context window,
so child loops apply that model's limit to the complete request after assembly.

### Explaining a model-routing decision

Lexical task signals separate clearly delimited translation source from the
instruction. For example, translating a sentence containing “error” or “fixed”
does not itself add a `debug` tag or require ability 3. This applies to direct
Chinese/English translation requests with paired quotes or a single-line source
after a colon. Additional analysis/fix actions, unclosed quotes, and ambiguous
boundaries retain the original classification. Full request text, length
thresholds, and token estimates are unchanged. Explicit image/tool/capability
requirements and desktop thinking/expert signals still apply, as do manual
bindings and session continuity rules.

`resolve_model_client` emits `model.routing` records through the existing Python
INFO logger and, when a session trace context is active, the session JSONL trace.
ACP sends Python logs to stderr; the desktop host collects them in
`box-agent-stderr.log` under its logs directory. Trace files use the existing
`BOX_AGENT_SESSION_TRACE_DIR` / `log/sessions` location and retention policy;
`BOX_AGENT_SESSION_TRACE_ENABLED=0` disables that trace transport. Other hosts
must enable INFO logging to retain decisions made outside a trace context.

Group records by `routing_id`. An Agent attempt records `decision`, followed by
`bound`, `inherited`, or `binding_failed`; a rejected selection only records
`decision`. `strategy` distinguishes child tasks and utility calls. Within a trace,
the outer record also carries `session_id` and `turn_id`. The desktop's main-model
selection uses `[local-agent] model routing` in its Electron log, with its own
`routing_id` and `session_id`: `decision` is followed by `persisted` or
`preparation_failed`. These IDs identify attempts within each engine, not one
cross-process transaction. A selected candidate does not prove that a binding
was saved or that a provider request succeeded.

The versioned `decision` contains task tags, required ability, estimated input,
capacity certainty, and up to 64 candidate summaries. `candidate_count` and
`candidates_truncated` expose omissions; the selected candidate is always kept.
For each candidate, inspect `input_token_budget`, `matched_tags`,
`rejection_reasons`, and `score_breakdown`:

| Field / reason | Meaning |
| --- | --- |
| `context_capacity`, `context_unknown`, `ability`, `vision` in `rejection_reasons` | Candidate failed the corresponding constraint; `score=null` means it did not enter ranking. |
| `highest_score` | An eligible model won the existing score calculation. |
| `catalog_order_tiebreak` | Eligible scores tied; the earlier catalog entry won. |
| `previous_model_eligible` (desktop) | The current model still qualifies and was retained, even if another model scores higher. `minimum_ability_level` includes the current model's ability. |
| `manual_model`, `no_auto_model_pool`, `task_context_not_supplied` | A fixed or existing binding was retained without a new automatic ranking. |
| `no_context_candidate`, `no_ability_candidate`, `no_vision_candidate` | No candidate passed the relevant constraint. |

Scores preserve the existing policy: 100 per matching tag, ability × 20 for
non-simple tasks or ability × -5 for simple tasks, and 25 for a `fast` model on
a simple task. The desktop also adds 2 for its catalog default. Constraint
rejections take precedence over scores. For example, a model with a matching
`code` tag and ability 3 scores 160; another ability-3 model without matching
tags scores 60. A model with insufficient input capacity or ability cannot win
by having more matching tags.

Records project only these diagnostic fields: they do not copy the task text,
file paths, credentials, full model bindings, or exception text. Model names and
tags are bounded. Logging failures do not change routing outcomes. These records
explain local policy and client preparation, not model quality or a gateway's
eventual backend choice.

See the [routing evaluation baseline](../test_workspace/README.md#自动路由评测基线2026-10-31)
for offline policy checks and controlled comparisons of captured fixed-model and
automatic runs. Reports keep observed routing decisions, actual model requests,
and independent task outcomes separate.

### Estimating the next request

The counting identity consists of the provider protocol, API base URL and requested model. Session and ACP wrappers forward it. Clients bound to the same route share usage and calibration across output caps. A change of provider, endpoint or model isolates both. Older snapshots from the built-in wrappers can be matched by their original route hash when all three fields are known.

The most recent available provider usage for the same route anchors the estimate.
Anthropic's context count includes input, cache creation, cache reads, and output.
OpenAI-compatible responses use `total_tokens` when present and otherwise sum input
and output. Cache and reasoning details are already included in those counts.
Input calibration requires an input count or a reported total and output count.

The next main request and first summary compare their projection with the request
that produced the usage. Changes made before that request was sent are already
accounted for. The runtime applies the calibrated net local cost of subsequent
additions, removals and replacements, including temporary overlays and tool schemas.
When the total includes the reply, only subsequent edits to that reply affect the delta.
For the same route, the first summary starts from the main request budget and applies
the net change in messages and schemas, including its instruction. An unchanged prefix
retains the measured completion tokens. Fingerprint-only snapshots support append-only
changes. If earlier input changed and its former cost is unavailable, the main request
is estimated in full using the route calibration. Snapshotless in-memory usage deducts
`request_only_input_tokens` and charges new messages and offered schemas.
The runtime estimates the whole request when usage
is absent, the route cannot be matched, or compaction has cleared the old usage.

The Session Log keeps snapshot hashes and aggregate counts in private
`contextUsage` metadata, along with a checksum bound to the response. Replay
validates that metadata before reusing usage. The latest active snapshot is kept,
and history revisions restore the corresponding checkpoint. A fully assembled
request within budget can skip the separate history-only check, which avoids
reserving room for appended content twice.

The default local counter uses character classes, transitions, and repeated runs.
For example, common Han characters cost about 1.07 tokens each, kana 0.77, and
Hangul syllables 1.31. Latin letters, digits, punctuation, spaces, and newlines use
different weights. Custom clients can supply a synchronous
`estimate_text_tokens(text)` method. Image estimates still use dimensions. Skill
text and regular text share the same counter.

After each main response with reported input usage, the session divides actual
input by the local estimate of that request and uses the resulting ratio directly.
Each local estimate used for a window, threshold, output allowance or rebuilt history is
`ceil(local_tokens × route_ratio)`. Measured usage is already in provider tokens.
The summary route supplies its own ratio. The 15,000-token recent window, the
2,000/10,000-token user archive quotas, the dynamic Skill attachment budget and
the 12,000-token fallback allowance use local counts. A provider's
context-length rejection can also supply an actual input count for calibration.
The ratio starts at `1.0` and is held in memory for the session.

The active client's window and matching catalog entry bound the run budget. ACP
uses the binding's explicit `contextWindow` when present and adds it to the
selected session catalog entry. Otherwise it uses the smallest applicable window
from the profile, client, catalog, and startup configuration. A binding for a
different model requires a known window. Profile output limits apply when host
metadata omits them.

The local counter approximates provider tokenization. Context accounting can
also differ when the provider omits reasoning tokens from usage.

### Compacted message layout

The first summary attempt appends a temporary `user` instruction to the projected
history. It uses the available main-request system and message prefix and the same
ordered tool schemas so the provider can reuse its KV cache. The request leaves
`tool_choice` unset and disables thinking. The first attempt preserves the exact tool results from
`get_skill` and its alias `skill_view`, including the page originally returned.
Runtime-injected Skill references may be shortened, and request-only Skill bodies may require using projected
history in place of the main request history. One-request transient follow-up
payloads stay in the main request.

ACP resolves the summary client through the session model router.
Automatic sessions choose from the host's `autoRouting.models` pool by task,
ability, and context fit. Explicitly selected sessions stay on the selected model.
`routingMode=manual` takes precedence over `autoRouting` for session, child, and
auxiliary calls. Legacy builtin bindings without a routing mode can use the pool.
Other hosts can supply a dedicated summary client or default to the main client.
Each compaction uses its resolved summary client throughout. Shared-prefix requests include the ordered tool schemas even when the models differ. Cache reuse requires the same model and a matching prefix. The ACP output cap remains 8,192 tokens.

The first attempt keeps the nine-section summary and targets the smaller of 4,096 tokens and half the available output. It lists user requests in chronological order, preserves security constraints verbatim and identifies facts to verify and the next step. Only an incomplete summary cut off at the output limit switches to a five-bullet retry covering the active goal, latest corrections, prohibitions and evidence to verify. Each request requires one complete nonempty `<summary>...</summary>` block within its output budget. Tool calls are prohibited. Quoted text, tool results and delegated tasks cannot establish user approval. The runtime writes the full validated body after `Summary:`.

For compaction, **task inputs** include accepted user requests and device tasks admitted by ACP with `kind="device_delegation"`. Either can start compaction. Delegated inputs keep `source="runtime"` and grant no user authority or memory recall. Wake notifications, approval timeouts and local refusals do not count. Archives containing delegated tasks use `[Earlier Task Inputs]` and mark each delegation with `[Delegated task]` across replay and later compactions.

The compaction cut is the start of the newest continuous window of complete interactions. The window starts after the last node generated by the previous compaction, including its appended runtime records. Ordinary dates, tool descriptions and Skill catalogs inside the window stay at their original positions and count toward its 15,000-token budget. The newest assistant round in this interval is selected intact, including all of its tool results, even if it exceeds 15,000 local tokens. Any following user input stays with the round so the window remains continuous. Older groups fit only within the cumulative 15,000-token budget and the five-round limit. If the newest round alone exceeds the budget, the window includes no older groups. Later steps append new messages to the rebuilt prefix.

```text
system
summary message: model body and continuation instructions, task input archive, Session Log hint
recent messages after the cut, in original order
[Invoked Skills]
runtime state, restored tool descriptions and date when needed
```

In the native Session Log, a version-2 compaction starts with a durable
`compaction/start` carrying `format: 2`. A retained Skill read that needs a
receipt gets a single-node replace first. One `user/message` then replaces the
prefix from the first active node through the node immediately before the cut.
Its `sourceEventSeqs` lists the covered nodes in surface order. Unedited tail
nodes keep their event sequences, image references and tool results. Replay
expires their pre-compaction usage when it applies the head. Generated
attachments follow the tail as ordinary appends tagged `compaction_node="appended"`.

The success record, `compaction/end`, carries the first retained sequence
(`cutSeq`, null for an empty tail), the inclusive bounds of the last submitted
summary input (`summaryInput`), ranges removed by summary-input trimming
(`summaryOmitted`), estimates, retries and degradation. The kernel flushes the
new surface and end record together before switching live messages to replay.
A provider failure or rapid-refill stop closes the attempt with an error and
stage. Each complete JSONL prefix remains replayable if the process stops
between records. Host history reads original appends and filters generated
nodes and derived edits. Legacy summary events and their copy brackets remain
readable.

The summary message carries the full originals of earlier task inputs in `earlier_user_messages` for replay and subsequent compactions. Its visible archive is chronological. Each ordinary entry has up to 2,000 local tokens, keeping both ends, and ordinary entries share 10,000 tokens. When the latest task input precedes the cut, its complete text and paths follow those entries, outside both quotas. When it falls inside the recent window it appears there once. Recent history may therefore start with an assistant.

An archived user entry lists each attached file. Images use the workspace path when available, then the absolute session image-store path. An unavailable image is marked explicitly. The original upload references and file facts stay in Session Log. Subsequent requests can reopen an archived image with `inspect_images` when needed. The recovery hint gives the absolute session log path and the available reader.

Goal, Plan, and Todo contribute through their side-effect-free `compaction_state`
contract. The runtime shares the 12,000-character budget across the blocks in that
order, leaving room for later blocks and passing along unused capacity.

### Skill retention

The `[Invoked Skills]` attachment uses at most `min(25_000, int(target * 0.30))` local tokens, where `target` is the rebuilt request’s input budget. Box-Agent reserves space for locators first, then fits bodies by tier, newest delivery first within each tier. Each body includes all previously delivered lines in source order, with gaps marked for partial reads. There is no per-Skill token cap. If a body does not fit, Box-Agent keeps just the locator with the Skill name, path and instructions for rereading with `get_skill`. If even the locator exceeds the attachment budget, Box-Agent keeps its metadata in the session log and omits it from the model input.

- **Tier 1 (highest priority)** includes explicit selections, pending restores, Skills read or reused this turn and their required dependencies.
- **Tier 2 (continuation)** includes other visible Skills that unfinished work may still need. An explicit selection leaves no Tier 2 candidates.
- **Tier 3 (locator only)** covers the remaining history. This includes historical Skills whose delivery cannot be verified or whose revision, source or path has changed.

If the current read policy denies replay of a Tier 1 Skill or the permission check raises an exception, compaction keeps the Tier 1 locator with `has_body=False`. The body stays out of the request while access is denied and can be restored once the check succeeds.

Only when Tier 2 has candidates does the summary request ask for an optional `<active_skills>` line after `</summary>`. Matching names narrow the candidates. Only `none` clears them all. A missing, malformed or unmatched hint leaves the candidates in recency order. The hint stays out of the stored summary and never triggers a retry on its own. Extra prose outside the summary and hint, or multiple summary blocks, still fails validation.

A later request can replay a Tier 1 body from a locator if the previous delivery was complete, the revision, source and path still match, and access is allowed. The engine skips methods already visible in the request or effective system prompt. The full body must fit the remaining reference budget and leave more than `min(token_limit // 3, max(8_000, int(token_limit * 0.15)))` input tokens free. This reserve leaves room for tool results and reduces repeated compaction. Required host selections and restores use their existing delivery rules.

Missing Skill text no longer blocks execution or completion. Reread a missing method before resuming its work. On resume, Box-Agent validates and retires old Skill checkpoints. Malformed checkpoints still report `COMPLETION_RESTORE_FAILED`.

The attachment tells the model to avoid repeating one-time setup. Both append-only and ordinary contexts credit only visible ranges and skip Skills already present in the effective system suffix. Shared-prefix summaries preserve historical Skill tool results. Runtime-injected Skill bodies can become receipts. Ordinary requests retain their 100,000-character reference budget. See [Skill Engine](design/skill-engine.md).

### Fitting the compacted request

After initial window selection, Box-Agent uses the following order to fit the
rebuilt request. After each removal it rebuilds the projection, including Skill
restoration, tool instructions, and the date, then re-estimates input tokens and
stops removing material as soon as the request fits the target.

1. Remove Tier 2 Skill bodies, oldest first.
2. Drop the oldest complete assistant round and archive any task inputs that leave the window. Once the request fits, retry displaced, still-eligible Tier 2 bodies in priority order at the new cut.
3. Remove Tier 1 Skill bodies, oldest first.
4. Remove ordinary visible user entries, oldest first. Protect the latest task input and the complete summary.
5. Remove Todo, Plan and Goal in that order.

The target is the hard input limit minus any requested headroom. Once optional material is exhausted, a result inside the hard limit can proceed. A result above it is `blocked`.

### Summary retries and provider recovery

Each compaction starts with one shared-prefix request and allows three shared retries in total. The last failure determines the next request.

| Failure | Next action |
| --- | --- |
| Local input preflight or provider `context_length` | Trim the oldest eligible groups using the calibrated change in projected input. Keep tool calls with their results and preserve system messages, all task inputs, previous summaries and compaction metadata. After a rejection, preflight subsequent requests against the tightest limits observed during this compaction. Shared retries reserve 1,024 tokens for request overhead. A total window also reserves room for the requested output. Continue trimming and reprojecting locally until the request fits. |
| `length` or `max_tokens` with no complete summary block | Skip remaining shared retries and make one independent attempt. Ask for a fresh handoff in short bullets targeting at most 1,000 tokens. Discard the partial output. |
| Tool call, ambiguous tags, empty or malformed summary | Append the strict format reminder. A single complete nonempty block is accepted on a length finish even if it has surrounding text. |
| Connection, timeout, 429, 5xx, authentication, permission or other provider error | After the summary client exhausts its retry policy, the kernel recovers locally. The main request retains its own authorization, billing and input limits. |

Preparing a shorter shared request consumes one retry slot, regardless of how many groups the local preflight removes. If shared retries run out or no more groups can be trimmed, the independent attempt adds a strict format reminder.

The independent request uses the same model and the latest trimmed history, with a dedicated summary system instruction and no tools. Only after output truncation does it preview long tool results. Each result gets up to 2,000 characters of text across all its text blocks, keeping the beginning and end. Non-text blocks stay in place and the original history is unchanged. Preflight measures the revised request against the reported provider limits and the configured budget, reserving room for output in a total window. Another content failure selects the deterministic local fallback. Each new compaction starts with a fresh retry allowance, including the next step after a fallback.

### Local fallback and Session Log recovery

The fallback uses the most recent task input or summary as its anchor. It keeps a continuous suffix of complete assistant rounds after that anchor within 12,000 local tokens, newest first for selection and chronological for delivery. If the newest anchor has no subsequent interactions, the fallback includes the preceding anchor when available and uses the 12,000-token allowance for the interactions between the two anchors. An oversized newest group yields an empty suffix. The allowance applies only to interactions. Both cases use groups after the last generated compaction node. If the previous anchor was followed by a restored Skill or date, interactions preceding that restoration can be recovered from the log. The first retained group defines the cut. An adjacent anchor can stay in the original tail. An anchor before a gap moves into the fallback head, with its original text and attachment paths or its structured summary and archive. If the adjacent anchor is the very first surface node, the head takes its place so the replace covers a nonempty prefix.

On a summary error, compactor exception or oversized summary, rebuild from the original history. If local selection fails or the latest input is too large, keep the system rules, previous progress and the beginning and end of the latest request. Mark omissions and ask the model to recover missing constraints. Original messages remain in the Session Log. Recheck the complete main request budget. Cancellation, irreducible system rules and unsafe log writes still constrain continuation.

Local recovery favors the previous summary or initial task and tries to retain the most recent 12 task inputs. Device delegations and user requests follow the same retention order. Remove the oldest interaction groups first, then favor removing bulky inputs before shorter ones and older entries before equally sized newer ones. Protect the latest request. Skill bodies and Todo/Plan/Goal are restored only in summary mode.

An omission adds one final runtime user message with `runtime_kind="compaction_notice"`. When the log and omitted seqs can both be located, it lists the ranges and the absolute `session.jsonl` path. Otherwise it just reports the omission. Only when earlier information is needed should the model query those ranges with `query_jsonl` or paginate with `read_file`. The fallback head and notice carry the union of earlier and newly omitted sequence ranges in `omitted_ranges`. Subsequent compactions read this field. With no omissions there is no final notice. Both summary and fallback write their head once. Older logs now replay workflow checkpoint and mid-turn update text at their original positions.

A pre-output rejection of a main request permits two reactive compactions for that individual request. Any successful response renews the allowance, including a tool-call response without usage. Reported input can calibrate the route. The reported limit keeps its kind. A total window (input plus max_tokens, such as OpenAI `maximum context length`) tightens the input limit in provider tokens after the output reserve and also clamps max_tokens for the rest of the run. An input-only limit (such as `Range of input length should be [1, N]` or `maximum input length is N`) tightens only the input limit, without an output reserve, and never clamps max_tokens. Exhaustion returns `CONTEXT_INPUT_BUDGET_EXCEEDED` with `reactiveCompactionAttempts`. Partial output ends the request and is preserved.

Rapid refills still count once per distinct step. Three consecutive refills within one to three steps skip the next remote summary and use local recovery. The summary retry budget lives only for one compaction. Events expose `summary_retries`, `head_truncated` and `summary_path`. The corresponding Session Log fields are `summaryRetries`, `headTruncated` and `summaryPath` (`shared`, `independent` or `deterministic`). The `degradation` object records `droppedRounds`, `droppedSkillBodies`, `droppedEarlierUsers` and `droppedRuntimeState`.

## Adjacent protections

Write/edit tool-call arguments remain verbatim until whole-history compaction summarizes their turn; they are not independently replaced with history placeholders. This is separate from tool-result storage. A legacy safety guard still prevents placeholders from older or externally supplied sessions from being reused as executable file or code arguments.

## Verification

Direct regression coverage lives in:

- File-prefix recovery, stable event identity and end-record metadata are exercised by the [crash replay](../tests/test_compaction_crash_replay.py), [session log plan](../tests/test_session_log_compaction_plan.py) and [kernel commit](../tests/test_compaction_commit.py) tests.
- `tests/test_tool_result_storage.py` for type handling, exclusive writes, previews, Read single-result opt-out, failures, reused IDs, and aggregate ordering.
- `tests/test_tool_result_surface.py` for stable request prefixes across compaction and reopen, and original tool results in ACP history.
- `tests/test_auth.py` and `tests/test_main_input_budget.py` for the derived threshold, model binding, and request output limits.
- `tests/test_context_token_estimation.py` and `tests/test_session_log.py` for usage shapes, calibration, and replay.
- `tests/test_context_compaction_retention.py` and `tests/test_core.py` for retention and runtime-state restoration.
- `tests/test_compaction_budget_convergence.py` for degradation order, headroom,
  archive replay, and reactive recovery.
- `tests/test_compaction_resource_retention.py` for Skill restoration and reference coverage.
- `tests/test_context_compaction_e2e.py`, `tests/test_context_compaction_recovery.py`, and `tests/test_error_messages.py` for summary preflight, retries, rapid refills, and provider errors.
- `tests/test_compaction_session_log.py` for the recovery hint and restricted-mode
  reads within the Box-Agent state directory.
- `tests/test_image_inspection_tool.py`, `tests/test_multimodal_message_conversion.py`,
  `tests/test_session_trace.py`, and `tests/test_llm_debug_logging.py` for the
  request-only native image path, provider conversion, and payload redaction.
