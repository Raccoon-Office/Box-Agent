# Stable tool and Skill context

The session tool interface has two versions. New CLI and ACP sessions use version 2 by default. The public `Agent` API retains version 1 as its default, and historical session logs without a version marker are interpreted as version 1. A session keeps its selected version for its lifetime.

Version 2 keeps the system prompt and provider-facing tool definitions stable during an ordinary session. Tool and Skill discovery adds information to the conversation at legal message boundaries. Compaction, explicit history edits, model or protocol changes, and system policy changes can rebuild the prefix.

`tool_search` returns a tool's description, input schema and versioned `tool_ref`. Call discovered tools using `call_tool` with that reference and JSON arguments. The reference identifies the current definition and connection generation; it does not grant permission. Authorization and validation still apply at execution time. If a connection or definition changes, rediscover the tool. References from an earlier process must also be rediscovered after session restoration.

The advertised `arguments_json` input is a JSON-encoded object string. The runtime
also accepts an already-decoded JSON object from a model that omits the second
encoding step. Both forms use the same reference, target-schema and permission
checks. Object inputs must contain valid JSON values; strings retain strict JSON
parsing. Normalization changes only the execution copy, preserving the original
assistant call in model history.

Configured first-party `web_search` and `web_extract` have local, stable schemas and are included in the basic tool set before MCP connections are ready. An ordinary message can reach the model immediately. Only an actual web invocation waits for its backing server, then delegates to the current MCP tool with the existing argument validation, authentication and result handling. Each invocation resolves the current backend, so reconnecting it does not replace the model-facing tool definition.

In version 2, use `tool_search` with `tool_names` to discover the built-in `generate_image` or `sub_agent` when available. Use the returned `tool_ref` with `call_tool`. If a plugin enables background delegation during a turn, the runtime sends the updated `sub_agent` schema in a message so the model can wait for, read or cancel jobs. The reference for that schema expires when the controls are no longer available. Version 1 and sessions with `tools.on_demand_tool_exposure` set to `false` continue to offer these tools directly.

Enabled `inspect_images`, `bash`, `bash_output`, `bash_kill`, and `execute_code` are directly callable from the first request. Background shell controls do not wait for the first shell to start and do not receive deferred `call_tool` descriptions. Reading or stopping a shell still requires a valid `bash_id` belonging to the session.

Use `tool_search` to discover `query_jsonl`, `create_scheduled_task`, `read_video`, `read_email`, and `extract_email_attachment` when available. The same discovery path applies to host runtime inspection, managed memory reads, and experience search. Their schemas arrive in search results. The direct tool array stays fixed, including when background commands start and stop.

Execution events and durable tool call/result records include the backend `tool_id` and `server_name`. These identifiers use the same MCP namespace as the backing tools and remain stable across reconnections.

Stopping a turn cancels active model reads and tool invocations, including parallel siblings and their delegated agents. Queued invocations do not start. After a bounded cleanup grace, unfinished calls are recorded as interrupted and the logical turn returns `cancelled`; retained tasks continue local cleanup. This response does not certify remote work has stopped. Other sessions can continue in the same directory. An interrupted proxy image request skips pending retries. For an in-flight MCP call the client requests cancellation by JSON-RPC ID. The remote service controls when its work stops. Check for partial effects before retrying. Explicit cross-turn background jobs retain their configured lifetime.

ACP replaces a cancelled session's mutable runtime before its next prompt if cleanup is still pending. It closes the old history writer, restores the same conversation's durable history into fresh tool instances, and rejects old-turn updates. After a five-second cancellation grace, ACP can finish the original prompt without waiting for the old provider or tool. Normal `session/close` retains its existing idle-session semantics. When negotiated, `session/close(force=true, turn_id=...)` can retire only the currently cancelled turn; it does not retry older turns. A blocked history writer does not authorize unsafe reuse. The public SDK rejects reuse of the old session instance while cleanup remains outstanding.

Initialize metadata `session_cancel_recovery: {protocol_version: 1, ping: 1, retry_cleanup: 1, cleanup_status: 1}` advertises optional recovery. Wire methods `_session/ping` and `_session/retry_cleanup` arrive at the Python SDK callback `ext_method` as `session/ping` and `session/retry_cleanup`, without the leading underscore. Neither extension binds, wakes, or closes an active session. Ping accepts a bounded `nonce` and immediately echoes it with `accepting`; it does no model, tool, history, or filesystem work.

Cleanup records belong to the original `(sessionId, turn_id)` and host identity, survive replacement turns, and retain failed owners until cleanup is confirmed. `_session/retry_cleanup` accepts that pair and returns `status: running` for a shared bounded attempt or `status: complete` for a completed record. Unknown or foreign records return `UNKNOWN_CANCELLED_TURN`. Completed receipts are bounded; unfinished records do not expire. Automatic retries use the existing 1/2/4-second schedule, then leave the record available for explicit retry.

A cancelled response is logical completion. `_meta.cleanup_pending: true` preserves the old resource's file protection; `session_info_update._meta.turnId` identifies the cancelled turn. The update reports either `cleanup_complete: true` or `cleanup_failed: true, cleanup_retryable: true, cleanup_error_code: RESOURCE_CLEANUP_UNCONFIRMED`. Failure never proves exit. Complete is final: delayed pending/failed snapshots cannot revoke it. Cleanup diagnostics use the existing process log, never a closed session log. Clients match the source process generation as well as the session and turn. Unsupported extensions are not called and do not constitute liveness failures.

On Windows, each Bash command starts suspended, joins its own Job Object, then runs. Cancellation terminates that Job even if its root shell has already exited. Unix commands use a separate process group, with TERM followed by bounded KILL escalation. Foreground command cleanup also removes implicitly orphaned children; explicitly configured background jobs keep their existing lifetime.

When the desktop identifies an explicit user stop and the active turn finishes as cancelled, the agent records a runtime `<turn_aborted>` message in that conversation. The next prompt includes it in the model history. The marker does not start a model call or appear as user-authored chat text.

Both preloaded and searched descriptions identify `callable_function: "call_tool"`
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

Discovery returns bounded, complete schema entries. Oversized or omitted entries receive a notice rather than an executable reference. Required tool descriptions are delivered again after compaction removes them. Execution events, permission checks, budgets and hooks retain the real target's identity, while model history retains the original `call_tool` call and call ID.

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

After a successful connector hit, `tool_search` also returns `connector_catalogs`:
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

When `tool_search` (by `query`/`queries` or `server_name`, excluding `connector`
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

Skill recommendations are bounded runtime messages, not system prompt changes. They are snapshots of the current visible recommendations, and later snapshots supersede earlier ones. Use `list_skills` for the full catalog and `get_skill` for the chosen Skill's instructions. Skill metadata and instructions do not grant tools or permissions. Selected or restored guidance is delivered as durable runtime messages or bounded reading instructions; long guidance can require paged reading.

New version 2 catalog and tool-description messages record `source: runtime` and
`runtime_kind` in Session Log and the `llm.request` trace. The model receives
a host-reference label with the Skill catalog and corresponding fields within
tool-description JSON. Messages saved before these fields were introduced keep
their original wire content. Reordering the same rendered Skill recommendations
reuses the previous snapshot.

In the deferred MCP mode of version 2, the managed `playwright` server exposes
its schemas through `tool_search` even when its host config has `alwaysLoad`
enabled. Search by capability or by exact names scoped to `playwright`, then use
`call_tool` with the returned references. A navigation hit includes its page
snapshot companion, including on an exact lookup. A navigation or snapshot hit
also includes the click schema when the current user turn explicitly asks to
click. The same visibility, authorization and discovery budget apply to the
companions. The MCP connection follows the normal background discovery path.
Model-facing Playwright receipts point automatic snapshot references to the
inline snapshot tool and omit private console cache links. The original
diagnostic result and explicitly requested file outputs remain available.

Compaction does not promote discoveries into the system prompt or top-level tool definitions. It restores complete, acknowledged tool descriptions (including schemas and existing refs) at the message tail when missing. Current definition, visibility, permission and connection-generation checks still apply; stale or unacknowledged discoveries are not restored. Required/always-load descriptions also retain their existing recovery path. Compaction alone does not disconnect MCP or issue new references.

A new turn only marks earlier Skill reads as candidates for cleanup; it never deletes or rewrites their historical messages. Current explicit selections, pending restores and methods actually read/reused this turn are protected. When there is no current method signal, retain earlier methods conservatively: a turn boundary alone does not prove a task switch. At actual compaction, reclaimable bodies become revision/path/reread notices, while current verified pages are retained or restored within the reference budget. Never restore unread pages or treat a summary as a complete method. If a body cannot fit or its source changed, retain a reading notice instead. This policy also applies to forced compaction; it does not introduce a new manual trigger.

Method bodies are managed separately from both model-generated summaries and deterministic fallback summaries. Compaction-source and result projection run only after the existing pressure/force decision, and restored resources count toward the existing post-compaction budget. Trigger thresholds, timing, cooldown and ordinary request preparation are unchanged. Session Log remains the durable source; only the committed compacted surface replaces history.

After compaction has already triggered, an over-budget result may shorten the
generated summary below the preferred 2,000-character floor, first to 1,000 and
then to 512 characters. Each candidate includes the restored resources when
measuring the budget. This does not add a summary model call, change the trigger,
or truncate protected user input or tool-call groups. If that protected context
still cannot fit, the existing budget error remains.

In version 2, `get_skill` owns a per-turn recovery check. If previously delivered
instructions are absent, execution must first reread the relevant method. Readers,
discovery, table validation and user decisions remain available. For an unrelated
method only, `get_skill(skill_name=..., not_needed_reason=...)` explicitly defers it
for this turn without recording a read. Current selections, dependencies and
methods named by the current user input cannot be deferred. A new turn or user
supplement reopens the decision; an interactive pause preserves its checkpoint.
Start a read with just `skill_name`. The OpenAI function explicitly keeps optional
fields optional (`strict: false`). If a provider fills every field, the complete
page tuple (`offset`, `limit`, `revision`) takes precedence over a deferral reason.
The read still checks access, page bounds and revision. An empty revision is
treated as absent only at offset zero. A deferral alone still needs a checkpoint.

A step makes no progress if it only skips Skill retries, repeats the same
pages, or repeats invalid arguments or rejected deferrals for the same Skill.
After two consecutive such steps, the next model request offers other tools and omits
`get_skill` if alternatives exist. The session tool set stays intact. A new
user instruction clears the streak. Different pages and independent work
also reset it.

A partially read method needs its previously delivered pages again, not unread pages.
Partial rereads cannot recover a previously complete method; summaries never count
as reads. Required deliverables,
including separate receipts, must be checked against the full method before
completion. Applicability and prose requirements still require model judgment;
the recovery check does not claim to validate every arbitrary Skill instruction.

Recovery guidance treats a compacted summary as a source locator, not evidence.
Before reusing facts across tasks or changing an artifact after compaction, the
model must use a tool to reopen the relevant source or verified report, then
read back the resulting artifact. A summary or earlier assistant prose does not
count as that readback. A list of excluded IDs or a mixed-status group does not
establish each record's status; preserve the grouping unless the source provides
the individual mapping, and omit optional details that cannot be verified. Deferring an
old method does not waive this source check. User prohibitions on installation,
network access and delegation continue to apply during recovery and tool errors;
general setup advice does not override them. Use existing permitted capabilities
or report the blocker. These are model instructions, not a deterministic semantic
validator or an execution sandbox for natural-language restrictions. In particular,
the Python sandbox's existing environment preparation and missing-module retry
can install packages; use an already prepared environment under a no-install
constraint. Limit `find_spec` checks to top-level module names: dotted lookups
import parents. Catch `ImportError` during probes and imports and report the
missing dependency without re-raising; a found spec does not verify transitive
dependencies. The compaction trigger and
the session's fixed system/tool interface remain unchanged.

If a helper or source path is missing, `read_file` first suggests an existing
same-named file resolved from the active directory or workspace, provided the
current read permissions allow it. The failed call does not read or substitute
that file; the model must explicitly inspect the candidate before using it.

Complete numeric key/value lines are valid answer endings under a normal provider
finish. The suspected-truncation detector does not append a closing sentence to
such a line; an explicit token-limit finish still uses the existing continuation.

Compaction rewrites message history and is a cache boundary of its own. The [cache evaluation](../test_workspace/inputs/context_cache/README.md) checks append-only loading separately from offline compaction/recovery contracts. It never reports a rewritten-history sample as proof that ordinary loading preserved the cache prefix.

For rollback of **new sessions**, set the following in the host YAML configuration:

```yaml
agent:
  tool_interface_version: 1
```

Existing version 2 sessions continue using version 2 and require a runtime that understands their history; changing the setting does not migrate them. Version 1 retains the existing direct tool exposure and Skill catalog behavior. Public API callers can explicitly select the new protocol with `Agent(..., tool_interface_version=2)`.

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
