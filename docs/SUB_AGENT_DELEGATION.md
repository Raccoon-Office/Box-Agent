# Sub-agent Delegation

This document is the source-of-truth contract for the `sub_agent` tool. It
covers the flat public request, derived child policy, bounded batch fast path,
budgets, and host diagnostics. For UI progress rendering, also read
[Host Progress Events](integration/host-progress-events.md).

## Execution model

A child has an independent message history but reuses the parent session's
resolved LLM client and live tool instances, except for an isolated Python tool
instance and kernel namespace per child. Existing resource-level checks,
including `PermissionEngine`, remain authoritative. The parent still owns task
selection, conflict handling, final deliverables, and final verification.
Recursive `sub_agent` calls are always rejected.

A child has no independent authority. It reuses the parent session's permission
negotiator: an out-of-scope tool request is approved by the host on behalf of
the parent session and retried once after approval. Rejection and timeout remain
fail-closed. Identical concurrent filesystem requests share one host prompt,
while distinct requests are presented serially. One-shot safety approval for
dangerous commands is never coalesced.

## Public request

The ordinary request is intentionally flat:

```json
{
  "title": "API review",
  "task": "Compare the API documents and report incompatible changes.",
  "required_tools": ["read_file"],
  "skills": ["code-review"],
  "budget": {"max_steps": 24, "max_tool_calls": 36}
}
```

All fields except `task` are optional. Unknown top-level fields fail with
`INVALID_DELEGATION_SPEC`; the caller may correct the named fields once.
The removed nested `execution`, `capabilities`, `inputs`, and `constraints`
objects are not accepted.

### Safe defaults

When `required_tools` is omitted, the child receives the currently available
members of this read/search set:

- `read_file`
- `query_jsonl`
- `search_files`
- `grep` and `glob` (when available in the parent session)
- `web_search` and `web_extract`

When `skills` are assigned, available `get_skill` and `list_skills` are also
included, limited to those Skills and their dependencies within the parent's
allowed Skill scope. Image, process, and unknown MCP tools are not defaults.

When `required_tools` is omitted with a valid, non-empty `write_scope`, the child
also receives the parent's available `write_file`, `edit_file`, and `append_file`.
All file writes retain the scope wrapper and original resource permissions.
Declared outputs use the general child loop even with `files`. If the parent has
no file-write tools, `REQUIRED_TOOL_NOT_FOUND` is returned before the child starts.

An explicit empty list creates a tool-free child. Skill metadata cannot add
tools or widen policy. Explicit tool lists are never expanded by the default rules.

The child inherits stable parent safety and workspace constraints, but not the
parent's managed auto-loaded or on-demand Skill bodies. Child-specific Skill
guidance must be selected explicitly or supplied as task input, preventing
large parent workflows from exhausting the smaller child context before work
begins.

## Derived child policy

The runtime derives policy from selected or defaulted tools instead of asking the
model to author permission booleans:

- `bash` is delegated when explicitly selected from the parent's live tools;
  it uses the parent's existing permissions and approval rules;
- `execute_code` may be explicitly selected when the parent provides it;
  it inherits the parent's Python runtime and workspace, with independent
  persistent kernels per child;
- explicitly selected `sandbox_status` reports only the child's kernels;
- other process tools are not delegated;
- tools with external side effects are not delegated;
- unknown MCP tools fail closed;
- known read-only network tools are enabled only when selected explicitly;
- path-based writes require an exact `write_scope`;
- Skills cannot expand the resolved tool set.

Known read-only network tools include `web_search`, `web_extract`,
`inspect_images`, and the managed Playwright navigation/inspection tools
recognized by trusted server metadata. `generate_image` is an explicitly
selected trusted network capability.
Explicitly selected managed Playwright tools are also delegable when the parent
session already has them, including page interaction, screenshots, evaluate,
`managed_browser_run_code`, dialogs, tabs, resize, drag, and navigation.
File uploads remain external-side-effect capabilities and are denied. These
tools are never default child tools.

### Scoped writes

`write_file`, `append_file`, and `edit_file` require a non-empty
artifact-root-relative `write_scope`:

```json
{
  "task": "Write the verified findings to the assigned file.",
  "required_tools": ["web_search", "write_file"],
  "write_scope": ["research/dim01.md"]
}
```

The runtime wraps those tools and rejects paths outside the delegated scope
before invoking the live parent tool. Parallel children must receive disjoint
scopes. A child may pass either the artifact-root-relative path or its resolved
absolute equivalent; both are checked against the same live file-tool root.
Omitted `required_tools` uses available scoped file-write tools; an explicit
tool list without a path-based write tool conflicts with a supplied scope.
`write_scope` constrains path-based file tools, not arbitrary Bash or Python
code. Execution tools retain their existing parent-session protections.

## Child Python execution

Each child receives a trusted kernel owner identity generated by the framework.
Model-supplied `session_id` values are namespaced by that identity, so repeated
calls within one child share state while parents and siblings remain isolated.
Child completion, cancellation, and errors stop only that child's kernels.
The Python environment and installed packages are shared; kernel variables and
outputs are isolated. Children still write into the parent workspace, so the
parent must assign distinct output paths for parallel tasks.

Child Python requires a subprocess kernel. A frozen runtime with only the legacy
in-process kernel returns `ISOLATED_KERNEL_UNAVAILABLE`; configure its existing
standalone runtime Python (`BOX_AGENT_SANDBOX_PYTHON`) to support isolated child
execution. A restricted parent session that does not expose Python cannot grant
it to a child.

## Bounded local-file batch fast path

Passing `files` supplies local task inputs to either execution path. The
runtime selects the internal batch optimization only when the resolved tool set
is exactly `read_file`; additional tools keep the normal agent loop while still
listing the files in the delegated task. To select this bounded path explicitly:

```json
{
  "task": "Compare the documents and summarize their differences.",
  "files": ["docs/a.md", "docs/b.md"],
  "required_tools": ["read_file"]
}
```

With omitted tools, `files` requires an available `read_file` but does not remove
other defaults. One compatibility rule preserves old file summaries: if no output
scope is declared and the effective step budget (request capped by host) is one,
omitted tools resolve to `read_file` only for one synthesis call. Explicit tool
lists remain exact; their budgets are never increased.

For the batch path:

- the effective tool set must be `read_file` only;
- `files` contains 1-32 unique local paths;
- reads run concurrently and must prove complete through structured metadata;
- long files are read page by page to the end, with no line limit;
- content is limited to 200,000 characters, for one file or all files together,
  and the request must also fit the selected model's context;
- synthesis uses one tool-free model call;
- `sub_agent_batch_synthesis_timeout_seconds` bounds that call.

Any missing, failed, truncated, unverified, or oversized input returns
`BATCH_FILES_PREFETCH_FAILED` before synthesis. Synthesis timeout returns
`BATCH_SYNTHESIS_TIMEOUT`.

## Budgets

The general-loop defaults and caps come from `tool_limits.sub_agent`:

```yaml
tool_limits:
  sub_agent:
    general_max_steps: 80
    general_max_tool_calls: 48
    no_progress_steps: 8
```

Callers may request smaller `budget.max_steps` and `budget.max_tool_calls`.
Values above the configured limits are clamped. `budget` must be a JSON object,
not serialized JSON text. By default, each child derives its safe input budget
after routing using its selected model's capabilities and the main agent's
formula, `int(0.8 * (context_window - min(max_output_tokens, 20_000)))`.
Skill preflight, the general loop and prefetched batch requests
share that budget. An explicit positive `sub_agent_token_limit` remains an
optional cap; omitted or `null` means automatic. Models without window metadata
fall back to the main configuration's default safe input budget; this is a
compatibility fallback, not a declaration of the unknown model's capacity.

Recoverable artifact workflows keep two ledgers. A parent `sub_agent` call
counts once against the parent workflow's `max_tool_calls`; the child's
internal tool calls count only against the workflow's separate
`max_delegated_tool_calls` aggregate. Exhausting delegated work blocks new
sub-agents but preserves the parent's completion reserve for merge, QA, and
delivery.

## Wrapping up timed parallel work

The standard runtime bounds a parallel batch at 30 minutes by default. At 25
minutes active children receive a wrap-up signal. They stop taking on new work
at a safe execution boundary. A child that is still busy at the deadline is
cancelled. Completed sibling results remain available. Overrides reserve the
smaller of five minutes or one sixth of the configured limit for wrap-up.

For resumable work, give a general-loop delegation distinct `work_items` with
an `id` and `task` for each independently verifiable item. The child records
finished items using its local `sub_agent_checkpoint` tool. A handoff includes
checkpointed results, confirmed workspace outputs, and pending item IDs. Use its
`resume_from` reference once in the same running parent session to delegate only
those pending items under the original scope. For a delegation without a list
of work items, verify the recorded outputs and identify remaining work before
delegating again.

## Diagnostics

Successful `ToolResult.raw_output` includes:

- `type: sub_agent_delegation`
- inferred `strategy`
- requested and resolved tools and Skills
- derived constraints and applied defaults
- normalized `files` and effective budget
- model/tool-call counts, usage, and model-routing diagnostics

General-loop results also report `stop_reason` when available. A fatal child error or an `error`, `cancelled`, or `interrupted` stop returns `success: false`, even if partial output exists; the output is preserved along with the error and available error code/category/details. Nonfatal step/output limits and waiting for user input retain their existing result semantics.

Pre-execution failures use `type: sub_agent_delegation_error` with a stable
`code`, `retryable`, `invalid_fields`, and correction metadata where relevant.
Child progress uses `rawOutput.type: sub_agent_progress`.

## Ownership and proof

- Request normalization and policy: `box_agent/tools/sub_agent_capabilities.py`
- Execution, batching, and write wrappers: `box_agent/tools/sub_agent_tool.py`
- Session tool assembly: `box_agent/tools/setup.py`
- Regression coverage: `tests/test_sub_agent_capabilities.py`,
  `tests/test_sub_agent_tool.py`, Core, ACP, and config tests
