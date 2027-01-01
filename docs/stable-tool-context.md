# Stable tool and Skill context

New CLI, ACP and public `Agent` sessions default to version 3. Tool-free utility
sessions retain their restricted tool set. Historical session logs without a version
marker use version 1. Versions 2 and 3 keep the provider tool list and system
prompt stable during ordinary discovery. Tool and Skill definitions arrive in
messages. Compaction, history edits, model changes and policy changes can rebuild
the prefix.

When registered and allowed, `report_execution_result` is a native tool from
the first request in all three versions. File-producing turns should call it
with the final reply. A completed report needs changes, passed checks and
evidence for each criterion. A rejected completion can be corrected once
before further completed attempts require new progress.

## Named discovery in version 3

No configuration is needed. For compatibility, `agent.tool_interface_version`
in YAML and `Agent(..., tool_interface_version=...)` can still request an older
protocol for a new session. The protocol describes the model interface.

The table and runtime examples below describe the default mode and `coexist`.
In [`hide_all`](../README.md#optional-batch-tool-calls-with-run_code), call eligible
tools inside `run_code`, for example `await tools.bash({command: "pwd"})` or
`await tools.inspect_images(args)`. Follow the `invocation` returned by `tool_search`.
For discovered MCP tools routed through scripts, use `await tools.call(tool_ref, args)`
in V2 and `await tools.call(name, args)` in V3. Discovery and direct-only tools
such as `get_skill`, `execute_code`, and `todo_write` stay outside the script.

| Version | Provider functions | After discovering `read_email` |
| --- | --- | --- |
| 1 | Legacy dynamic list | Call `read_email` once offered |
| 2 | Fixed tools including `tool_search` and `call_tool` | Send `tool_ref` and `arguments_json` to `call_tool` |
| 3 (default) | Stable between compactions, including `tool_search` and `call_tool` | Use `call_tool` until `read_email` appears in `tools`, then call it directly |

Before the first model call with deferred tools, version 3 appends a runtime
user message after the current input. Its name and `runtime_kind` are
`tool_descriptions` and its source is `runtime`. The Session Log retains
the structured `tool_catalog` for comparison and replay. The model and full
request traces see a text reminder. OpenAI receives a separate user message.
Anthropic groups consecutive user messages into separate text blocks.

```text
<system-reminder>
<available_deferred_tools>
Local (1 tool)
- append_file

MCP warehouse (2 tools) — Warehouse inventory
- lookup_stock — Check stock
- reserve_stock — Reserve stock

Connector office · Office (connected, 68 tools) — Documents and calendars
</available_deferred_tools>
</system-reminder>
```

Only the latest snapshot applies. The runtime appends one when the visible
directory changes or compaction removes it. The tags apply only to the directory.
Complete tool definitions and search results keep their JSON format.
The stored catalog has the following fields.

* `local` lists deferred local names. Direct tools have provider definitions.
* `mcp` groups tools by server name. `connectors` groups them by connector ID
  across servers, adding the display name and current status. A connector's
  tools appear only in its own group.
* Each service has a short `description` and a `tool_count` of visible deferred
  tools. The optional `tools` map pairs exact names with short descriptions.
  Readers of older snapshots may also encounter plain arrays of names.

Each snapshot has a budget of 2,000 estimated tokens, including runtime metadata.
Service summaries take priority. The runtime adds entire groups of tool details
when they fit, starting with smaller groups. To retrieve definitions for a
summary-only service, use `server_name` or `connector`. For very large directories,
`omitted_groups` or `omitted_local_tools` indicates further searchable entries.

Use `tool_search({"queries":["email","邮件"]})` for one or more capability
phrases. Replace old `query` strings with a one-element `queries` array. The
invocation adapter still accepts historical singular inputs. Python callers
of `ToolSearchTool.execute` must pass `queries=["email"]`. `tool_names`
selects exact names and takes precedence over keywords. `server_name` and
`connector` scope the search or fetch the tools of that service when used alone.
`top_k` limits the merged keyword matches. Required companions may also appear.

A successful `tool_search({"tool_names":["read_email"]})` returns `tools` with
`name`, `description` and the full `input_schema`, including any original
schema examples. For a single exact local hit this is the entire result.
Other searches also return two counts. `total` counts distinct tools matching
within the visible scope before `top_k`, plus any required companions for the
selected hits, deduplicated by tool ID. `activate` counts the full definitions
in this response, including rediscoveries. For example, three matches with
`top_k=1` and no companions give `total=3` and `activate=1`. A conflict or
oversized schema contributes only to `total`.

After keyword selection and companion expansion, a response delivers at most
10 complete definitions within the 48,000-character schema budget. On either
limit, `notice` explains how to get the remaining definitions. These matches
appear after the complete definitions in the same `tools` array with only
`name`, `description` and any applicable source field. If summaries themselves
exceed the available space, descriptions are shortened first and the notice
counts any further omitted matches. Check for `input_schema` on each item.
The array length can exceed `activate`. Search a summary's exact `tool_names`
to retrieve its definition. A summary alone grants no route, including after
compaction. A single definition that exceeds the size limit produces an error.

An open-ended search with usable hits can include a brief loading `notice`
while MCP discovery is incomplete. An explicit ready server or connector
ignores unrelated loading. A connector with a reconnecting member can still
return tools from its other servers and show the notice. Pending exact names
and misses during loading include the relevant error instead.

Each remote item identifies its public search scope unless the request already
specified it. A standalone MCP tool gives `server_name`. A connector tool gives
the `connector` ID, which can span multiple MCP servers. Use these fields to
narrow a later search. Only `name` and `arguments` go to `call_tool`.

A miss returns `{"total":0,"activate":0,"error":"No matching tools found."}`
or a more specific error and fails that search. Partial matches keep usable
`tools` together with an `error` for missing names, conflicts or individually
oversized schemas. Missing or pending exact names are listed in full within
4,096 JSON-escaped characters. If necessary, the error counts the names left out.
Relevant MCP instructions can accompany a result. An idle plugin or a connector
requiring setup can return candidates without a tool definition. Candidates do
not contribute to either count. Host setup receipts still use raw output.

Only the final request projection of a complete search result or runtime description enables
the route. Listing a sibling in a catalog or guessing a name in the same
response as the search is insufficient. Tool Engine binds the execution copy
to the actual target for that request. It checks the live target, schema,
connection and permissions and runs the ordinary hooks, budgets and result
pipeline once. Model history retains the original call and ID. An operation
failure returns feedback so the model can continue. After a restart or a
changed target, request a fresh definition before invoking it again.

Version 3 `call_tool` requires exactly `name` and `arguments`. Use the canonical
name and a JSON object, including `{}` for an empty input.

### Tool order after compaction

When the summary shares the request prefix, it uses the existing tool order.
Once compaction commits, the next
model request keeps the existing functions in order and appends eligible
definitions in discovery order, subject to the remaining context budget.
Only complete, delivered definitions that remain visible and valid across
turns qualify. Ordinary searches leave this order intact until the next
compaction. Cancelled or rejected compactions publish no new functions.

Call a function listed in `tools` directly. The compatible `call_tool` route
uses the same execution checks. The runtime user reminder excludes these
native functions from its descriptions, local names, MCP and connector tool
lists and counts. A summary-only match stays discoverable. Request projection
preserves original tool results and the Session Log. Reconnecting a server
invalidates its old definitions and requires fresh discovery.

### Restoring existing sessions

Unmarked logs retain legacy behavior. Recorded versions 2 and 3 keep their
call formats. Experimental version 4 has been retired. Its existing YAML setting
and session logs resolve to version 3. The reader preserves the original marker
and past tool-call IDs without rewriting history or replaying side effects.
A fresh discovery is required before using a deferred capability in a restarted
process. Old YAML key `agent.tool_search_call_examples` is ignored. Remove that
key and any explicit version 4 selection. SDK callers should omit the retired
`tool_search_call_examples` keyword and use the new default. A fresh SDK request
for version 4 is rejected.

Run `uv run python -m scripts.eval_tool_discovery --config PATH --repeats 2`
with an authorized OpenAI-compatible configuration to test the default.
See the [live results and historical comparison](research/named-tool-discovery.md).
Each attempt sends synthetic tasks to that endpoint from a fresh workspace.
The script checks the serialized tool list on every request, records model
calls separately from executed names, verifies answers and file bytes, and
prints one JSON object per attempt. The warehouse case uses local MCP over stdio.

## Reference-based discovery in version 2

`tool_search` returns a tool's description, input schema and versioned `tool_ref`. Call discovered tools using `call_tool` with that reference and JSON arguments. The reference identifies the current definition and connection generation; it does not grant permission. Authorization and validation still apply at execution time. If a connection or definition changes, rediscover the tool. References from an earlier process must also be rediscovered after session restoration.

The advertised `arguments_json` input is a JSON-encoded object string. The runtime
also accepts an already-decoded JSON object from a model that omits the second
encoding step. Both forms use the same reference, target-schema and permission
checks. Object inputs must contain valid JSON values; strings retain strict JSON
parsing. Normalization changes only the execution copy, preserving the original
assistant call in model history.

## Runtime and session behavior

Configured first-party `web_search` and `web_extract` have local, stable schemas and are included in the basic tool set before MCP connections are ready. An ordinary message can reach the model immediately. Only an actual web invocation waits for its backing server, then delegates to the current MCP tool with the existing argument validation, authentication and result handling. Each invocation resolves the current backend, so reconnecting it does not replace the model-facing tool definition.

In version 2, use `tool_search` with `tool_names` to discover the built-in `generate_image` or `sub_agent` when available. Use the returned `tool_ref` with `call_tool`. Version 1 and sessions with `tools.on_demand_tool_exposure` set to `false` continue to offer these tools directly.

When a plugin registers progress channels, the runtime delivers a separate `plugin_delegate` schema for the current turn. The plugin's wait, read and cancel controls use that reference. The `sub_agent` schema keeps the same two arguments throughout the session.

In `off` and `coexist`, enabled `inspect_images`, `bash`, `job_list`, `job_output`, `job_kill`, and `execute_code` are directly callable from the first request. With `hide_all` active, use the corresponding script shortcuts for these tools except `execute_code`, which remains direct. Background controls do not wait for the first shell to start and do not receive deferred `call_tool` descriptions. Reading or stopping a job requires a valid `job_id` belonging to the session.

Use `tool_search` to discover `query_jsonl`, `create_scheduled_task`, `read_video`, `read_email`, and `extract_email_attachment` when available. The same discovery path applies to host runtime inspection, managed memory reads, and experience search. Their schemas arrive in search results. Ordinary discovery and starting or stopping background commands preserve the direct tool order.

Execution events and durable tool call/result records include the backend `tool_id` and `server_name`. These identifiers use the same MCP namespace as the backing tools and remain stable across reconnections.

Stopping a turn cancels active model reads and tool invocations, including parallel siblings and their delegated agents. Queued invocations do not start. After a bounded cleanup grace, unfinished calls are recorded as interrupted and the logical turn returns `cancelled`; retained tasks continue local cleanup. This response does not certify remote work has stopped. Other sessions can continue in the same directory. An interrupted proxy image request skips pending retries. For an in-flight MCP call the client requests cancellation by JSON-RPC ID. The remote service controls when its work stops. Check for partial effects before retrying. Only host-owned runtime services can outlive the turn.

After a five-second cancellation grace, ACP can return the original prompt's cancellation response while its provider or tool is still stopping. Keep that session busy until cleanup is confirmed. Before restoring history into fresh tools, ACP waits up to five seconds for resource cleanup. A failed or timed-out wait returns `SESSION_BUSY` without starting the follow-up. Other sessions remain available. When negotiated, `session/close(force=true, turn_id=...)` can retire the cancelled turn and report pending cleanup. The public SDK also rejects reuse of a session instance while cleanup remains outstanding.

Initialize metadata `session_cancel_recovery: {protocol_version: 1, ping: 1, retry_cleanup: 1, cleanup_status: 1}` advertises optional recovery. Wire methods `_session/ping` and `_session/retry_cleanup` arrive at the Python SDK callback `ext_method` as `session/ping` and `session/retry_cleanup`, without the leading underscore. Neither extension binds, wakes, or closes an active session. Ping accepts a bounded `nonce` and immediately echoes it with `accepting`; it does no model, tool, history, or filesystem work.

Cleanup records belong to the original `(sessionId, turn_id)` and host identity, survive replacement turns, and retain failed owners until cleanup is confirmed. `_session/retry_cleanup` accepts that pair and returns `status: running` for a shared bounded attempt or `status: complete` for a completed record. Unknown or foreign records return `UNKNOWN_CANCELLED_TURN`. Completed receipts are bounded; unfinished records do not expire. Automatic retries use the existing 1/2/4-second schedule, then leave the record available for explicit retry.

A cancelled response is logical completion. `_meta.cleanup_pending: true` preserves the old resource's file protection; `session_info_update._meta.turnId` identifies the cancelled turn. The update reports either `cleanup_complete: true` or `cleanup_failed: true, cleanup_retryable: true, cleanup_error_code: RESOURCE_CLEANUP_UNCONFIRMED`. Failure never proves exit. Complete is final: delayed pending/failed snapshots cannot revoke it. Cleanup diagnostics use the existing process log, never a closed session log. Clients match the source process generation as well as the session and turn. Unsupported extensions are not called and do not constitute liveness failures.

On Windows, each Bash command starts suspended, joins its own Job Object, then runs. Cancellation terminates that Job even if its root shell has already exited. Unix commands use a separate process group, with TERM followed by bounded KILL escalation. Foreground command cleanup also removes implicitly orphaned children; Bash background jobs belong to the turn.

When the desktop identifies an explicit user stop and the active turn finishes as cancelled, the agent records a runtime `<turn_aborted>` message in that conversation. The next prompt includes it in the model history. The marker does not start a model call or appear as user-authored chat text.

In version 2, descriptions routed through the outer `call_tool` identify `callable_function: "call_tool"`
and include invocation guidance next to the capability's schema. The display `name`
is not a directly callable function in version 2. Descriptions no longer supply the
old unconditional `call_example` with empty arguments: `{}` is invalid for tools
with required inputs. Build `arguments_json` from the actual `input_schema` and
task inputs. Older descriptions and already-recorded calls remain readable; this
metadata change does not alter reference admission or the `call_tool` schema.
Version 2 also explains how to map workflow examples written for another runtime
to currently available capabilities. This mapping preserves the workflow's business
steps, user constraints, approvals and manual choices; it does not authorize a
different task or make an unavailable API callable.

If a turn stops after announcing an action, continuation can restate the current,
already-delivered route and complete schema named by the continuation verdict.
Hidden, changed or expired routes are excluded. This hint neither grants permission
nor increases the retry budget. An empty response after tool use also permits
remaining authorized work instead of forcing a premature final summary; completed
actions must not be repeated. A verdict that only asks to restate an already
delivered single-line JSON object is ignored.

Discovery limits the number and size of complete schemas. A notice identifies limits that prevent delivery. Version 2 restores required descriptions after compaction. Version 3 can [append definitions to the provider tool list](#tool-order-after-compaction). Execution events, permission checks, budgets and hooks retain the real target's identity, while model history retains the original model call and call ID.

Ordinary MCP tools use `mcp__<server>__<tool>` model-facing names, including
user-installed servers without connector metadata. Provider-invalid, long or
ambiguous separator names receive a deterministic hash suffix. Existing browser
public names and the explicit hosted `web_search`/`web_extract` replacements keep
their public contracts. Native tools and tools from different MCP servers can
therefore share an upstream name without replacing or hiding each other.

Installed MCP configuration, credentials and upstream `tools/call` names do not
change. `tool_search` accepts original names and previous public names/IDs;
ambiguous short names require `server_name` or a qualified ID such as
`mcp:seko/generate_image`. Version 1 additionally accepts an old direct-call name
only when its target is unique, currently offered, and does not shadow any
registered native name/alias or current MCP name. Hidden and unactivated tools
still participate in direct-call ambiguity checks. New definitions advertise
only the canonical name; permission and connection-generation checks still apply.

Restored sessions keep their protocol version and historical calls/results.
A runtime notice requests rediscovery using the server and original tool name;
completed historical calls are not replayed. Version 2 requires fresh references
and does not accept legacy direct-call aliases. Custom Skills/scripts should use
qualified names (or server-scoped discovery) when a short name is ambiguous.
The new naming takes effect when connections are created by the updated runtime;
existing live tool objects are not renamed in place.

### Search scope and connection status

Version 3 lists only published MCP tools allowed in the current session.
Reconnecting servers, conflicting names and app-only tools are excluded.
Configured or selected connectors that need setup retain their service status
with zero available tools. CLI connectors use Skills and have no MCP tools.
A configured but unavailable user MCP can
match by server name or description and return a short status and recovery
action in `error`. Idle standard plugins can match cached hints before startup.
An exact selection requests live definitions. On hosts with connector
recommendations, `search_connectors` searches service metadata, including
unconnected candidates. CLI connectors provide Skills. A service match alone
cannot enable an MCP tool.

Versions 1 and 2 retain the following result metadata. After a successful
connector hit, `tool_search` also returns `connector_catalogs`:
the exact model-facing names and short purposes of that connector's discoverable
tools, including tools on its other MCP servers. This metadata does not activate
sibling tools or issue their schemas or references; use `tool_names` to discover
the tools needed for later steps. Authorization, visibility and name-conflict
filters apply before building the catalog.

For MCP tools without a connector ID, a successful hit returns `server_catalogs`
instead. Each group identifies its `server_name` and contains only discoverable
tools without a connector ID from that same server. Different user/system MCP
servers remain separate, even when a server name equals a connector ID. This
fallback does not assign a connector identity or change tool authorization.

When `tool_search` (by `queries` or `server_name`, excluding `connector`
and exact `tool_names` lookups) matches active user-configured custom MCP servers
(`owner="user"`) that are not yet ready, it returns a bounded `mcp_server_statuses`
list (up to 3 entries) without exposing URLs, headers, credentials, or raw error
text. Statuses align with connector discovery recovery actions: `unauthorized`
(`AUTH_REQUIRED` / `reauthorize`), `authorizing` when a host-declared OAuth
server is waiting for runtime credentials (`AUTH_REQUIRED` / `reauthorize`),
`error` (`CONNECTION_FAILED` / `retry`), `disabled` (`enable`), `connected` with
zero tools (`EXECUTION_UNAVAILABLE` / `retry`), and `connecting` (`wait`). While
the MCP catalog is still loading, matches that are only `connecting` preserve
the normal `catalog_loading` / `partial_catalog_loading` retry response while
attaching `mcp_server_statuses`; when an actionable status (`unauthorized`,
`authorizing`, `error`, `disabled`, etc.) matches while other MCP servers are
still loading, the response reports `state="partial_catalog_loading"` and
includes a retry hint alongside `mcp_server_statuses`. Removed servers whose
definitions have been reconciled away are excluded.
`mcp_config(action="list")` also appends a credential-free `runtime=...` tag
when a live user-server status snapshot exists; this tag reflects the latest
runtime state and may lag behind recent config edits until hot reload completes.

Purposes are whitespace-normalized and limited to 160 characters. Catalogs share
an 8,000-character JSON budget per search across connector and server groups,
with existing connector groups taking priority, separate from the existing schema
budget. `tool_count` gives the eligible total, `omitted_count` reports tools
omitted from a group; `connector_catalogs_omitted_count` and
`server_catalogs_omitted_count` report whole groups omitted for size. Omitted tools
remain searchable. An unchanged catalog is sent
once per session; connection-generation or visibility changes allow an update.
Version 2 also permits redelivery on the next matching search if compaction or
projection removes the catalog from the model's history. Catalogs are not eagerly
restored, nor inserted into the system prompt or top-level tool definitions.
Version 1 retains session-level deduplication without history-based redelivery.

### Skill recommendations and runtime messages

Skill recommendations are bounded runtime messages, not system prompt changes. They are snapshots of the current visible recommendations, and later snapshots supersede earlier ones. Use `list_skills` for the full catalog and `get_skill` for the chosen Skill's instructions. Skill metadata and instructions do not grant tools or permissions. Selected or restored guidance is delivered as durable runtime messages or bounded reading instructions; long guidance can require paged reading.

Version 2 and 3 catalog and tool-description messages record `source: runtime` and
`runtime_kind` in Session Log and the `llm.request` trace. The model receives
a host-reference label with the Skill catalog and corresponding fields within
tool-description JSON. Messages saved before these fields were introduced keep
their original wire content. Reordering the same rendered Skill recommendations
reuses the previous snapshot.

In the deferred MCP mode of versions 2 and 3, the managed `playwright` server exposes
its schemas through `tool_search` even when its host config has `alwaysLoad`
enabled. Search by capability or by exact names scoped to `playwright`, then use
the invocation format for the current session. A navigation hit includes its page
snapshot companion, including on an exact lookup. A navigation or snapshot hit
also includes the click schema when the current user turn explicitly asks to
click. The same visibility, authorization and discovery budget apply to the
companions. The MCP connection follows the normal background discovery path.
Model-facing Playwright receipts point automatic snapshot references to the
inline snapshot tool and omit private console cache links. The original
diagnostic result and explicitly requested file outputs remain available.

Compaction does not promote discoveries into the system prompt or top-level tool definitions. It restores complete, acknowledged tool descriptions (including schemas and existing refs) at the message tail when missing. Current definition, visibility, permission and connection-generation checks still apply; stale or unacknowledged discoveries are not restored. Required/always-load descriptions also retain their existing recovery path. Compaction alone does not disconnect MCP or issue new references.

A new turn leaves historical Skill reads untouched. During compaction, recent conversation takes priority over restored Skill text. Current selections, pending restores, methods read or reused this turn and their required dependencies get first use of the remaining input space. Older methods follow in reverse delivery order. Only previously delivered ranges can be restored. If the body cannot fit or its source changed in the loaded catalog, keep a name and path for optional reading where space permits. Forced compaction follows the same policy.

Method bodies are managed separately from both model-generated summaries and deterministic fallback summaries. Compaction-source and result projection run only after the existing pressure/force decision, and restored resources count toward the existing post-compaction budget. Trigger thresholds, timing, cooldown and ordinary request preparation are unchanged. Session Log remains the durable source; only the committed compacted surface replaces history.

After compaction has already triggered, an over-budget result may shorten the
generated summary below the preferred 2,000-character floor, first to 1,000 and
then to 512 characters. Each candidate includes the restored resources when
measuring the budget. This does not add a summary model call, change the trigger,
or truncate protected user input or tool-call groups. If that protected context
still cannot fit, the existing budget error remains.

Ordinary requests, compaction and `get_skill` reuse the instructions in the
published Skill catalog. Editing a file alone does not refresh an active catalog.
Discovery, installation or an explicit refresh can publish a new catalog.
New turns apply enable/disable settings and check managed plugin activation when selected.
The host's selected Skill names are deduplicated in order without dropping entries after eight.
Explicit tool reads can use the remaining model input capacity beyond the automatic injection allowance.
User-specific experience, when enabled, still uses its private document provider.
Permissions, disabled Skills and dependency scope still apply. A page revision
identifies returned content for history and deduplication. It does not prevent
reading another page. Only matching, visible instructions count as a full read.

If compaction drops a method, the model can request it again when useful.
Missing pages do not block work or completion, including for paused sessions
with a legacy recovery checkpoint. Repeated requests do not hide `get_skill`.
Start with `skill_name` and follow `next_offset` for more lines. The model
remains responsible for checking required files and separate receipts.

Recovery guidance treats a compacted summary as a source locator, not evidence.
Before reusing facts across tasks or changing an artifact after compaction, the
model must use a tool to reopen the relevant source or verified report, then
read back the resulting artifact. A summary or earlier assistant prose does not
count as that readback. A list of excluded IDs or a mixed-status group does not
establish each record's status; preserve the grouping unless the source provides
the individual mapping, and omit optional details that cannot be verified. User prohibitions on installation,
network access and delegation continue to apply during recovery and tool errors;
general setup advice does not override them. Use existing permitted capabilities
or report the blocker. These are model instructions, not a deterministic semantic
validator or an execution sandbox for natural-language restrictions. In particular,
the Python sandbox's existing environment preparation and missing-module retry
can install packages; use an already prepared environment under a no-install
constraint. Limit `find_spec` checks to top-level module names: dotted lookups
import parents. Catch `ImportError` during probes and imports and report the
missing dependency without re-raising; a found spec does not verify transitive
dependencies. These checks preserve the compaction trigger and the session's
tool interface version.

If a helper or source path is missing, `read_file` first suggests an existing
same-named file resolved from the active directory or workspace, provided the
current read permissions allow it. The failed call does not read or substitute
that file; the model must explicitly inspect the candidate before using it.

Complete numeric key/value lines are valid answer endings under a normal provider
finish. The suspected-truncation detector does not append a closing sentence to
such a line; an explicit token-limit finish still uses the existing continuation.

Compaction rewrites message history and is a cache boundary of its own. The [cache evaluation](../test_workspace/inputs/context_cache/README.md) checks append-only loading separately from offline compaction/recovery contracts. It never reports a rewritten-history sample as proof that ordinary loading preserved the cache prefix.

To use the legacy dynamic tool list in **new sessions**, set this host YAML option.

```yaml
agent:
  tool_interface_version: 1
```

Existing sessions keep their selected protocol and require a runtime that understands their history. Changing this setting affects only new sessions. Version 1 retains the existing direct tool exposure and Skill catalog behavior. Use version 2 for a reference-based rollback. Older runtimes must support the recorded version before opening a log.

Source tests establish behavior only for the tested source tree. A packaged host needs its own build, installation, restart and live-task verification before its runtime can be considered updated. Stable inputs do not guarantee provider cache hits.

Table quality checks are independent of compaction policy. For explicitly named
CSV/TSV inputs, the table capability admits Python, Shell and sub-agent execution
only after the original-input validation/preparation required by the declared
operation. File readers, Skill loading and tool discovery remain available.
The tool engine invokes capability-owned checks against the actual resolved tool,
including calls routed through `call_tool`; no model-visible control field or
mutable top-level definition is added. Final-state validation still runs at
completion. Runs with completion checks disabled retain their existing behavior.

Report guidance requires computing derived numbers into shared structured results,
using those values to generate prose and charts, then reading back the artifacts.
This is model guidance, not a universal semantic validator. Offline evaluation
checks explicit metric contracts and surfaces other numeric claims for independent
review. It must distinguish correct artifacts from successful tool/ACP responses.
