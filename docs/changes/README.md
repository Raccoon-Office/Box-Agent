# Review Change History Index

This directory is the bounded change-history source configured for the
automated `general-reviewer`. It records material decisions that a reviewer
must compare with the current target branch: compatibility, migration,
security, release, rollback, and follow-up constraints. It is not a changelog
of every commit.

## 2026-12-30 — ACP display update negotiation

Standard clients can interpret a display-only tool update as a failed tool.
[Display events](../integration/host-progress-events.md#display-update-negotiation)
now require a versioned capability or a [legacy Raccoon desktop handshake](../integration/acp-sdk-0.12.md#展示事件协商).
Hosts consuming usage snapshots should opt in, as the evaluation runner does.
The capability does not change tool permissions, actual results or stored history.
Check `tests/test_acp_wire_fields.py` and the desktop progress timeout tests.
Reverting the ACP change restores unconditional display events and the risk of
spurious tool errors on standard clients.

## 2026-12-30 — Expert Skills on demand

On the `bec1d687` baseline, expert session creation could reject an enabled
desktop plugin or a missing tool. [Expert sessions](../integration/expert-packages.md)
now use ordinary Skill lookup at read time. Hosts supporting older runtimes can
keep their dependency sync error handling. New runtimes no longer emit that
startup error or omit optional Skills on market ID conflicts. Same-name
Skills may resolve to a different installed version. Package integrity,
trusted resource bindings and tool permissions are unchanged.

No session migration is needed. Verify local and cloud behavior with
`tests/test_expert_preparation_freshness.py` and `tests/test_expert_packages_acp.py`.
Desktop rollout requires a runtime update. Revert the entire PR to restore
the previous behavior, including the removed dependency resolver.

## 2026-12-29 — Native execution reports

The [tool interface](../stable-tool-context.md) now offers a registered,
allowed `report_execution_result` directly, including when on-demand exposure
is enabled. This changes discovery on the `8bb2a8de` baseline and preserves
the [receipt validation and correction limits](#2026-12-22--execution-receipts).
Old catalog and search entries lose duplicate definitions only in model
requests. Session logs and the host result format require no migration.

Verify with `tests/test_execution_result_prompt.py` and
`tests/test_receipt_with_final_reply.py`. Short conversations can carry more
input tokens. Revert the exposure and history projection changes together
to return to on-demand discovery.

## 2026-12-28 — QuickJS tool contract

- On `exp/run-code-quickjs`, QuickJS shares the tool contract from `56361128`.
  Ordinary tools offered for the current step accept object arguments without a
  shortcut entry. Discovery, permissions, completion gates and tool limits still
  apply. Use `allow_in_run_code = False` for host-only operations.
- Publish parameters through the native schema. Declare concurrency with
  `parallel_safe`. Report durable non-file changes with `ToolResult.state_changed`
  and workspace changes with the native file receipts.
- Successful calls prefer `program_data`, then `model_context`, then display text.
  A result filter can replace them with text alone. Eligible images go to the
  session image context. Scripts receive metadata or text and never the image
  blocks. Older scripts should omit explicit media strategies for automatic routing.
- Verify with `tests/test_run_code.py` and `tests/test_run_code_contract.py`.
  Live providers and packaged hosts require separate verification. Disable
  `run_code` to return to direct tools without a session migration.

## 2026-12-28 — Delivery checks and spreadsheet workflow

This replaces the experiment in [PR #572](https://github.com/Raccoon-Office/Box-Agent/pull/572).
[Todo snapshots](../integration/host-progress-events.md#todo-snapshots) track
progress. User requests and corrections determine what to check. A recorded
failure survives an edit to the plan or a retry of the completion report.
The Agent can fix the problem, report a partial result or explain a limitation.
Repeat-failure feedback observes terminal results, including background jobs.
Polling a job or mentioning a file name in a command is not a verification.

### Spreadsheet and analysis Skill

`data-analysis-workflow` now handles both Excel workbooks and data analysis.
The catalog lists one entry. The entry links to separate guides for building
workbooks, checking results, analysis and document extraction.

Previous `xlsx` selections, slash commands and session references resolve
to the same builtin instructions. An installed method with the old name
keeps its identity. A disabled entry or a user override of the new name
cannot redirect a legacy request to a different method. The Excel tool
also supports desktop manifests that still ship the two Skills separately.

The optional [visual preview](../../box_agent/skills/data-analysis-workflow/references/preview.md)
renders a visible sheet from a temporary copy, ignoring the print area. The
preview cannot establish formula correctness or actual print pagination.
It needs LibreOffice and PyMuPDF and adds no new tool to the runtime.

### Saved Excel verification

Activating the [spreadsheet and analysis Skill](../../box_agent/skills/data-analysis-workflow/SKILL.md)
exposes the `verify_excel` file tool. A path alone checks the saved structure and recalculates
formulas on a copy. CSV/TSV row checks also require the original source,
the sheet, a unique key and numeric rules. Optional grouped sums and chart
references use those same source records. The Agent chooses the rules and
remains responsible for requirements outside the declared comparisons.

The 2026-12-30 update extends the checks in `7bd7a505` with optional
[`header_map` and `summary.header_map`](../../box_agent/skills/data-analysis-workflow/references/verification.md).
Each sheet can map a source or rule name to a renamed header. The original
CSV/TSV and all row, formula and chart checks still apply. Checks track the
saved headers so reusing a rule name for another column cannot clear an
earlier failure. Recheck the affected column after a correction. Ambiguous labels
leave the comparison incomplete. Existing calls need no migration. For an
older tool without these fields, omit the maps and keep matching headers
where the user allows them.

The report lists the checked rules. Optional `text_sheet` returns up to
120 static text cells and 3,000 characters for the Agent to review. It
does not establish that the explanations are correct. The tool records
findings for each checked scope and file version. A structural check alone
cannot clear a failed or unfinished business comparison. A verified copy
can replace the deliverable when its content, input and checks match.

The completion report and the final reply use the same findings. A
`completed` report can be retried after correcting the output or the rule.
For unresolved issues, the Agent can describe the limitations and report a
partial result. A command failure alone does not prove a workbook defect.

The tool checks read permissions on every call and uses the managed Python
runtime with openpyxl. A running ACP session picks up a prepared Python
interpreter from the host. Recalculation requires LibreOffice. Both recalculation
and preview skip files with detected active content or external data dependencies.
These checks cover common workbook features and provide no OS isolation.
Unavailable calculations leave formulas unverified and the Agent can continue.
The last successful report and up to 4 MiB of recalculated workbook data stay in
memory per tool instance. Identical inputs and checks can reuse the report.
A change to the workbook or `refresh: true` requires a new calculation.
Use fresh calculations for volatile inputs. The command-line validator
remains available for explicit scenarios.

See [regressions](../../tests/test_verify_excel_tool.py) and
[tool contracts](../../tests/test_tool_engine_compatibility.py).
Ship or revert tool registration, worker scripts and Skill instructions together.
No ACP or session migration is required.

## 2026-12-25 — Concurrent tool groups

The [tool workflow](../design/tool-skill-workflows.md#同一条回复中的工具调度)
extends the ordering rules from `b5f8e27f`. Built-in reads, including `todo_read`,
can overlap first-party `web_search` and `web_extract` without a plugin offer.
`todo_write` still separates read groups. The `batchChecks` offer still
controls optional collaboration hints and result compaction.

`inspect_images` and `read_video` can join compatible read groups. Each defaults
to five concurrent calls under the shared group limit of eight. Configure them
independently with `tool_limits.inspect_images.concurrency` and
`tool_limits.read_video.concurrency`. Engine plugins can read the per-tool
capacities from `ToolExecutionOptions.tool_concurrency_limits`. The existing
`web_search_concurrency` accessor remains available. Older engines can still
read `web_search_batch_size` as the former default of eight, raised to the
search concurrency if higher. The default engine ignores this compatibility
hint. Use `tool_concurrency_limits` for new integrations.

Web search now defaults to five concurrent calls. Additional eligible searches
in the same response queue automatically within the remaining turn budget.
Remove `tool_limits.web_search.batch_size` from YAML and SDK inputs when convenient.
The loader ignores this retired key and the CLI rejects new assignments.
Consumers of the configuration summary should read `tool_limits.web_search.concurrency`
for capacity and `total_calls` for the ordinary turn budget.

Existing `parallel_safe` declarations remain valid. Custom tools previously
relying on the name `web_search` alone must opt in after verifying compatibility.
Argument-dependent tools can override `is_concurrency_safe(arguments)`.
Explicit deduplication keeps one reply per original position.
See `tests/test_tool_concurrency.py` and `tests/test_long_task_efficiency.py`.
Roll back the tool declarations and engine changes together. No session
or host schema migration is required.

## Session Python tool inputs

- `codex/fix-execute-code` narrows the [model schema](../DEVELOPMENT_GUIDE.md#execute_code) to `code` and optional `timeout`. The default moves from 60 to 300 seconds and the maximum from 300 to 600. Existing [interpreter and session arguments](2026-10-12-host-runtime-preparation.md) remain compatible for Python callers. Session logs need no migration.
- Check `test_tool_engine_compatibility.py`, `test_jupyter_timeout_session.py` and the CLI/ACP prompt snapshots. Packaged clients require a runtime update. Roll back the tool definition, execution limits and prompt together.

## Desktop system proxy and macOS trust

- Paired change `codex/login-vpn-support` adds the [opt-in stdio resolver](../integration/acp-sdk-0.12.md#桌面系统代理). Older hosts omit the flag and keep HTTPX routing. Existing sessions need no data migration.
- Concurrent lookups for one origin share an in-flight RPC. PAC selection honors ordered DIRECT, HTTP(S), SOCKS4 and SOCKS5 entries before sending. SOCKS4 requires local IPv4 resolution. There is no failover after dispatch.
- Rebuild the macOS runtime with truststore. Windows loopback tests cover routing and concurrent stream lifetime. Verify native Keychain trust and VPN changes on a Mac before rollout. Reverting the host flag restores the previous proxy path on the next launch. Revert the Agent runtime separately for the previous CA policy.

## 2026-12-23 — Default named tool discovery

- New CLI, ACP and SDK sessions use [version 3](../stable-tool-context.md#named-discovery-in-version-3)
  with `call_tool(name, arguments)`. The latest runtime `tool_catalog`
  combines connector status, MCP service summaries and deferred local names.
  The Session Log keeps each service's `tool_count` and optional `tools` map.
  The model receives a runtime user reminder with `<available_deferred_tools>`.
  Send keyword searches as `queries` arrays.
  Historical `query` inputs remain accepted. Read `tools` on a match and
  `error` on a miss. Partial results can contain both. Except for a single
  exact local hit, read `total` for distinct matches including required
  companions and `activate` for delivered definitions. At most 10 entries
  carry `input_schema`. Further matches can be summaries in the same `tools`
  array. Check for a schema before calling. `notice` can signal a budget
  limit or incomplete MCP discovery. Remote hits can include `server_name`
  or `connector` for further searches. Tool Engine
  owns invocation, permission checks and results. See the
  [historical evaluation](../research/named-tool-discovery.md).
- After a committed v3 compaction, keep the existing provider tool order
  and append valid delivered definitions that fit the context budget.
  Exclude those tools from runtime descriptions and deferred catalog counts.
  Direct calls and `call_tool` share the same live route checks.
- Existing v1 and v2 sessions stay pinned. Unmarked logs use v1. Retired
  v4 logs use v3 for future requests without editing the recorded contract.
  Remove the experimental example flag and direct-call selection. For rollback
  of new sessions, choose v2 and retain a compatible reader for existing logs.

## 2026-12-23 — Local plugin activation on install

- Lab !1523 uses the [native management command](../integration/acp-sdk-0.12.md)
  to install and enable a selected extension in one operation. Older callers
  still install disabled. A replacement binds the active grant to the preview
  and retains plugin data. See `tests/test_plugin_management.py`.
- Ship the Agent with the matching desktop adapter. Rolling back the host
  first restores the previous install flow without a catalog migration.

## 2026-12-22 — Todo progress and written proposals

- V2 exposes registered `todo_write` and `todo_read` directly. The write
  actions are `create` and `update`. Omit IDs when creating tasks. When
  updating, provide existing IDs and send the entire handoff in one batch.
  Zero or one task may be active. No policy selection or automatic promotion
  remains. See the [Todo examples and historical results](../research/todo-active-policy.md).
- Remove the former policy and Plan switches from profiles. Retain
  `tools.enable_todo` to control availability. Replace full-list and
  transition calls with appends and ID-based updates. Existing task records
  remain readable without rewriting the session log.
- The built-in Plan tools, their exports and the post-write pause option
  have been removed. Explicit proposals use assistant text. Approval still
  gates execution, and hosts can display historical records.
- See [host progress events](../integration/host-progress-events.md) and
  `tests/test_todo_tool.py` for the current snapshot and write contracts.

## 2026-12-22 — Execution receipts

- This extends the [final reply behavior](../AGENT_SESSION.md#task-status-and-exit-code)
  from `363ba212`. Models may omit unused fields in `report_execution_result`.
  Existing full inputs and the v1 host result remain valid. Reporting completion
  still requires changes, passing checks and evidence for each criterion.
- Direct and deferred `completed` submissions share one correction until
  another operation succeeds or the user adds input. A valid incomplete
  outcome can supersede an earlier completion even after a failed check.
  Rejection does not end a turn or hide the tool.
- Verify with `tests/test_execution_result_schema_evidence.py` and
  `tests/test_receipt_with_final_reply.py`. Live model cost needs separate
  measurement. Roll back the tool and its prompts together to restore the
  previous required fields. No session migration is needed.

## 2026-12-22 — Video frame analysis

- Commit `089018de` removes speech recognition from [video reading](../VIDEO_READING.md).
  The tool ignores legacy boolean `transcribe` arguments. It still reports
  whether the file has an audio track. A failed visual analysis fails the call.
- Ship the updated Agent runtime and have the desktop host withhold voice input
  credentials from child processes. Keep that host restriction on rollback.
  An older runtime can still transcribe if given credentials independently.
- Verify with `tests/test_video_tool.py` and `tests/test_tool_engine_compatibility.py`.
  Check the host's launch environment separately when testing a packaged build.

## Simplified sub-agent delegation

- `sub_agent` now accepts only `task` and optional `run_in_background`. Migrate callers and plugin instructions together using the [field migration guide](../SUB_AGENT_DELEGATION.md#migration). Registered local progress channels use `plugin_delegate` for scoped jobs and collection.
- Children use the parent's tool hooks, live permissions and execution limits. They cannot modify the parent's todos or goal. Each child uses the existing job tools with its own registry. The default 512 delegated executions are shared across all children in a turn. Assign distinct output paths to parallel tasks. The removed per-call write scope no longer restricts ordinary child file operations.

## 2026-12-22 — Unified asynchronous background tool jobs (`job_output`, `job_list`, `job_kill`)

- **Breaking tool contract change:** `bash_output` (`BashOutputTool`) and `bash_kill` (`BashKillTool`) are removed without compatibility aliases and replaced by the unified static control tools `job_output`, `job_list`, and `job_kill` backed by a session-scoped `BackgroundJobRegistry` (`box_agent/tools/jobs/`). Remove `timeout` and `temporary_files` from Bash calls. Use `$BOX_AGENT_SCRATCH_DIR` for disposable script outputs. See [file cleanup](../FILESYSTEM_POLICY_PROTOCOL.md#本会话临时文件清理). The configured foreground threshold still applies. Bash jobs default to `lifetime=turn`. For a requested preview across turns use `run_in_background=true` with `lifetime=runtime` and stop it with `job_kill` or runtime shutdown. The shell exit code determines the result and inherited pipes drain for at most 500 ms after exit.
- `job_output` accepts only `job_id`, `wait` and `timeout_ms`. Remove `wait_for` and `filter_str`. Read progress without waiting or set `wait=true` to wait for completion. `job_list` omits `lifetime` and `cause` in both text and structured output. Session Log still records lifecycle data.
- **Turn-open & steering integration:** When turn-scoped background jobs remain active and the model emits no tool calls, the agent loop stays open in an async parked wait instead of ending the turn and killing jobs. Job completions enqueue `InjectionKind.BACKGROUND_JOB` (`source="runtime"`, `user_visible=False`) into `InjectionManager` (with a 100 ms coalesce window), while user steering (`USER_SUPPLEMENT`) wakes the parked turn and releases `job_output(wait=true)` early without killing background jobs. Host-managed runtime jobs do not block turn completion. `InjectionManager.terminal_receipts()` now filters out non-user-visible internal runtime IDs so internal job notices never leak into ACP `inputStatus`.
- Cancellation during task registration or finalization leaves the task record cancelled before reusing the session. If cancellation overlaps a background result write, the session stays busy until the job settles. Other sessions can continue. Explicit background Python cells respect their requested execution timeout.
- **Foreground timeout handoff, P1 tools & plugin delegation unification:** `bash` foreground timeouts promote live processes into turn-scoped background jobs by default (`promote_on_timeout=True`, falling back to timeout kill when capacity is full). `sub_agent` and `execute_code` opt into `background_capable` with `run_in_background`, timeout promotion via `CancelScope` / `adopt_task_job`, and a per-session `KERNEL_BUSY` guard on `execute_code`. Opted-in local plugin `TurnJobs` (`box_agent/tools/background_delegation.py`) adapts its lifecycle onto `BackgroundJobRegistry` while preserving plugin channel, write-scope, and collection semantics.
- **Session Log & crash recovery:** Adds `job/registered`, `job/settled`, and `job/notice` to `KNOWN_EVENT_TYPES` ([SESSION_LOG_FORMAT_CN.md](../SESSION_LOG_FORMAT_CN.md#327-jobregisteredjobsettledjobnotice)). `prepare_resume()` closes unsettled jobs as `status="lost", cause="interrupted"` (never auto-re-run) and surfaces them once on the resumed turn.
- **Migration & rollback:** Update callers/prompts/tests referencing `bash_output`/`bash_kill` to `job_output`/`job_list`/`job_kill`. Existing historical Session Logs containing past `bash_output`/`bash_kill` tool messages remain readable. Rollback reverts the tool/loop/Session Log additions together; older runtimes that honor `ignorable` can skip `job/*` events and read the conversation history. They cannot take over these jobs.

## 2026-12-20 — Local plugin progress and per-card reads

- The [local plugin contract](../integration/mcp-apps.md#本机插件的子任务进度与卡片资源)
  extends [App panels](#standard-plugin-app-panels). A model call to an opted-in local
  standard plugin can offer a short, one-way child progress tool. The parent must
  request a specific current-turn channel in `sub_agent.required_tools`. Children
  still cannot invoke arbitrary MCP tools. Delivery is best effort.
- An optional `com.raccoon/viewResources` list narrows additional resource reads
  to the originating saved card. Omitting it preserves existing resource behavior.
  This adds no new desktop method, mandatory setting or log migration.
- Verify with `tests/test_plugin_progress.py` and `tests/test_acp_mcp_apps.py`.
  Ship the Agent runtime for these guarantees. On rollback, use coordinator-only
  updates and opaque addresses. Old runtimes cannot enforce the per-card list.

## 2026-12-18 — First-send tool budgets and search previews

- [Issue #492](https://github.com/Raccoon-Office/Box-Agent/issues/492) covers
  `tool_result_budget_exempt` and structured search previews. Protected text
  counts toward the budget. Appending a raw JSON path preserves rewrite eligibility.
  [Context compression](../CONTEXT_COMPRESSION.md) describes the model-only preview.
- Existing session flags remain authoritative. No migration or client protocol
  change is required. A batch can exceed its budget to preserve protected text
  or complete source records. Roll back both behaviors together.
- Storage, pipeline, session replay and ACP tests cover the delivery contract.
  Real-model quality and cost comparisons remain separate release checks.

## 2026-12-17 — Local standard plugin header Apps

- The [header contract](../integration/mcp-apps.md#本机标准插件的会话标题栏)
  adds a session-bound alternative to saved-card IDs for local plugins.
  Only the desktop main process supplies the active installation and holds the
  resulting binding. Existing cards still require their original snapshots.
- Pair the Agent runtime and desktop updates. Rolling back the Agent disables
  interactive headers on the new desktop. No persisted data migration is needed.

## 2026-12-17 — Main turn limits

- CLI and desktop main turns no longer wrap up or stop at 300 steps or
  300 direct calls. Goal continuation retains its count and progress checks
  without the four-hour cutoff. Child budgets and operation timeouts remain.
- Three matching tool failures block only unchanged retries until a tool
  succeeds or the user adds information. Repeated empty arguments no longer
  end the turn. Cache evaluations record the effective step limit, with
  `null` for unlimited runs. Old 40-step reports require a new baseline.
- Existing YAML keys `max_steps`, `goal_autopilot_max_seconds`,
  `tool_limits.general.max_tool_calls` and `tool_limits.general.final_summary_after_calls`
  are ignored. No file rewrite is required. SDK consumers of `StepStart` and
  hooks must allow `max_steps=None`. Explicit SDK limits still work.
- Verify with `tests/test_core.py`, `tests/test_cli_config.py`,
  `tests/test_context_cache_eval.py` and the ACP Goal tests.
  The desktop host separately owns the three-hour cancellation and
  ten-minute warning. Update both components together. Rolling either back
  restores its own limits. Source tests do not establish packaged behavior.

## 2026-12-17 — Cleanup scope and session scratch

- Supersedes the December 16 reference policy. The shared prompt tells the
  model to keep deliverables and runtime dependencies outside scratch, check
  cleanup targets, and verify the remaining outputs. Model mistakes can still
  break links or delete files.
- Ordinary command and filesystem permissions apply, including confirmation
  for direct PowerShell deletes outside scratch in non-full-access sessions.
  Declined targets stay scoped to the current turn. Old reference events are
  ignored on replay. New sessions no longer write them.
- Logged sessions keep scratch next to the session log across turns and
  restarts. A bounded background scan skips active writers and expires scratch
  after seven idle days. Unlogged sessions use private temporary directories
  and attempt cleanup on close. Existing workspace directories are left alone.
  Reverting cannot restore deleted files.
- Session isolation restricts writes only. Reads of session logs, tool results,
  sub-agent output and other sessions' files are never refused by it, so the
  agent can always recover its own context.
- Shell delete backups stay best effort as before (the written operands and
  their wildcard matches); they never refuse a command and do not guarantee
  recovery. Use version control for files that must be recoverable.
- See [Filesystem Policy](../FILESYSTEM_POLICY_PROTOCOL.md#本会话临时文件清理).

## 2026-12-16 — Deleting chat-linked test files

- Cleanup guidance asks the model to keep uncertain files. Tool permissions
  depend on the affected paths, independent of user wording. The standard HTML
  player retains the slide files listed in its script and their dependencies.
- Deleting a delivered presentation, HTML page, published artifact or a runtime
  dependency requires a one-shot confirmation describing the impact, even in
  full access. Other Bash deletes retain normal safety and filesystem checks.
  Automatic scratch retention and protected moves still apply.
- A refusal is reported to the Agent and suppresses repeat attempts on the
  same references for that request. Only paths confirmed gone are released.
  A cleanup bookkeeping failure does not authorize retrying a write.
- Existing Session Log events and host permission shapes remain readable.
  Rebuild the runtime to deploy. Reverting restores the previous checks for
  future operations and cannot recover files already deleted.
- See [Filesystem Policy](../FILESYSTEM_POLICY_PROTOCOL.md#本会话临时文件清理)
  and `tests/test_chat_references.py`.

## 2026-12-15 — Recoverable write_file chunk conflicts

- A conflicting retry of an accepted, uncommitted chunk fails with
  `WRITE_FILE_CHUNK_CONFLICT`. Later appends to that path fail with
  `WRITE_FILE_PRIOR_CHUNK_CONFLICT` even in subsequent responses. In a later
  response, resend the original bytes at `replay_chunk_index` with `final=false`.
  Each matching replay clears only that index without appending data. Once
  all conflicts are resolved, resume at `next_chunk_index`. If the original
  content is unknown or the draft changed, cancel the pending write with
  `content=""` and `cancel=true` before starting over. The existing target
  remains intact until commit.
- This supersedes the active-write restart behavior recorded below. Committed
  final-chunk replay checks and terminal errors still apply. Closing the turn
  discards unfinished writes. No on-disk migration is needed.
- To verify a report, find the affected turn in the private
  `log/sessions/*.jsonl` trace. Match `tool.request` and `tool.response` by
  `tool_call_id`, then follow the same path within that turn. A conflict used
  to return `discarded` with `restart_required=true`. It now reports
  `active` with the retained index. Only a successful `committed` result
  confirms the target was written. Avoid sharing file bodies or raw traces.

## Standard plugin import and live updates

- PR #475: [one-shot inspection](../../examples/standard-plugins/standard-echo/README.md)
  selects one format and reports skipped components only to a diagnostics-aware host.
  A plan is not permission to run tools. Keep persisted grants separate from warnings;
  never silently add a server that was excluded during installation.
- Pair the inspector, ACP runtime and desktop. New local projections bind `cwd`,
  `PLUGIN_ROOT` and `PLUGIN_DATA`; previous projections retain their original launch
  behavior. Withdraw new activations before downgrading. Cloud upload markers are
  excluded from derived versions only for the corresponding verified activation.
- Ticket 20 A10 extends the cloud path only. [Cloud projection v1](../integration/acp-sdk-0.12.md#云端标准插件-v1)
  uses the existing user resource channel, an inert command on the wire, a verified
  package snapshot and installation-scoped data. Cloud inspection requires the paired
  `--with-diagnostics --for-cloud` flags so native requirements reach admission checks.
  Capability discovery does not grant execution. Deploy the Agent before enabling
  this path in the desktop host. Before
  rolling either side back, withdraw these activations with the matching host and
  confirm runtime removal; keep their data. See `tests/test_standard_plugin_cloud.py`
  for launch and reconnect checks. The paired Linux test simulates file publication,
  not a deployed mount, resource refresh or production permissions.
- [Live updates](../integration/acp-sdk-0.12.md#标准插件运行时更新) protect admitted
  calls and reject stale writes. `busy` can accompany partial success; observe the
  actual resources before retrying. A failed read is not an empty source.
- [PR #610](https://github.com/Raccoon-Office/Box-Agent/pull/610) extends this
  protection to on-demand removal and replacement from the desktop host.
  With local `installed.json`, each extension stdio connection owns a verified
  program copy until it closes. Use `PLUGIN_DATA` for persistence. Withdrawal
  hides tools immediately and preserves authorized replies without adding a
  model turn. Ship the Agent before enabling in-task replacement or removal
  in the desktop host. Roll the host back first to preserve in-flight reads.
- See `tests/test_standard_plugin_import.py`, `tests/test_standard_plugin_projection.py`,
  `tests/test_standard_plugin_mcp_reconcile.py` and `tests/test_acp_standard_plugin.py`.
  Source tests do not establish packaged Windows or cloud deployment compatibility.

## Standard plugin App panels

- `b116b90d` extends the composer-only projection (`f73b0306`) with ordered
  `aux_pane` declarations. The invocation's `auxPane` flag and optional
  [panel hint](../integration/mcp-apps.md#消息标识与完整快照) are independent and
  belong to the original snapshot, not the most recent tool result. `0d791e54`
  rejects ambiguous call IDs within a session.
- Use a matching Box runtime and desktop before enabling mixed packages. Old
  records need no rewrite; consumers without the hint use ordinary App display.
  Disable mixed packages before downgrading: composer-only validators cannot
  inspect the new declarations.
- `tests/test_standard_view_fixture.py` covers local and cloud projections,
  stdio replay, A/B/A selection and peer-session denial. It does not prove
  packaged desktop behavior or a deployed cloud environment.

## 2026-11-30 — JSONL tool schema compatibility

- Remove the prefix-only `^/` pattern from `query_jsonl.fields` in the model-facing
  schema so constrained schema parsers do not need to support it. The tool's
  existing entry-point validation still requires every field and filter key to
  start with `/`, including pointers with escaped characters or newlines.
- Invalid field prefixes now receive the tool's JSON Pointer error through
  `invoke`, matching direct execution. No configuration or data migration is
  needed. Source tests do not establish model-service or packaged-host behavior.

## Windows ACP console interrupts

On Windows, a pipe-hosted ACP process (stdin is not a console) installs a Win32
`SetConsoleCtrlHandler` routine (plus `SIG_IGN` for `SIGINT`/`SIGBREAK`) to
ignore console Ctrl+C and Ctrl+Break while allowing `CTRL_CLOSE_EVENT` /
`CTRL_LOGOFF_EVENT` / `CTRL_SHUTDOWN_EVENT` through, so a console control event
raised by one tool cannot stop the process and every other session in it. Git
Bash, PowerShell and Jupyter kernels start with `CREATE_NO_WINDOW`, which gives
each one its own hidden console. Hosts stop ACP by closing stdin or terminating
its process tree, as before. No host flag or paired desktop release is needed.
ACP started from an interactive console keeps its keyboard interrupt. macOS and
Linux are unchanged. Rollback is a runtime revert. See the
[host contract](../integration/acp-sdk-0.12.md#长驻进程约束) and the
[native Windows checks](../../.github/workflows/windows-acp.yml).

## 2026-11-30 — Remove the turn continuation judge (PR #337)

- **Change:** A final reply without tool calls now ends the turn, matching
  Claude Code / Codex. `box_agent/turn_continuation.py` (the
  `turn_continuation_judge` auxiliary request, its continuation prompt and
  `PreparedTools.recovery_context`) is deleted, together with the
  `TURN_COMPLETION_CHECK_TIMEOUT` / `TURN_COMPLETION_INCOMPLETE` error codes.
  Empty-final-answer retry, truncation continuation and capability
  `completion_checks` are unchanged; follow-up suggestions never depended on it.
- **Evidence:** a real-model A/B on `sn-deepseek-v4-pro` and
  `sn-sensenova-6-8-flash-lite` (27 existing cases plus 8 premature-stop
  probes × 3) made 96 judge calls with 0 "continue" verdicts, while the judge
  cost 7–12% extra uncached input tokens and seconds of latency per turn.
- **Risk / rollback:** models that announce work and stop are no longer
  re-prompted. MiniMax-class models and multi-turn tasks were not measured.
  Rollback is a revert of PR #337; there is no config, protocol or Session Log
  migration. Hosts that matched `TURN_COMPLETION_*` codes simply stop seeing them.

## 2026-11-27 — Context compaction display notice

- **Change:** The `codex/context-compaction-notice` contribution adds optional ACP
  `context_compaction` v1 metadata after a committed `SummarizationEvent`. See the
  [wire contract](../integration/acp-sdk-0.12.md#context-compaction-display-notice-2026-11-27).
  It supplements existing compression and Session Log contracts; it does not
  change compaction thresholds, summary policy, or historical model messages.
- **Ownership and compatibility:** ACP uses its bounded best-effort progress
  sender. The payload contains no summary, private context, or provider error.
  Hosts ignore unknown versions, deduplicate by event-derived `toolCallId`, and
  retain received notices in display snapshots, outside answer/model text.
  Undelivered notices are not reconstructed on history replay. No migration or
  new configuration is required. Older runtimes simply omit the notice; older
  desktop hosts drop the unknown `toolCallId` update without rendering it.
- **Memory scheduling:** No kernel change. Current `main` already creates the
  pre-compaction memory extraction task on the owning session loop after the
  persisted commit returns; the added e2e test locks that behavior in.
- **Proof:** `tests/test_acp.py` covers notification shape, session ownership,
  success/fallback/failure, and stalled-consumer isolation;
  `tests/test_context_compaction_e2e.py` is a regression test for persisted
  compaction and owner-loop memory scheduling. A rebuilt/installed darwin-arm64
  development runtime passed real ACP probes and paired Lab display/switch-back
  acceptance using a local mock provider. Real-model summary quality and other platforms are not covered;
  source tests and packaged runtime status must still be reported per PR Head.
- **Rollback and dependency:** Revert the optional ACP translation and paired
  `raccoon-lab` display support together if needed; saved messages stay readable.
  The paired host must ship a runtime containing the notification to display it;
  no release is implied.

## Five-level session reasoning and unified hosted thinking (PR #257)

- **Scope and source:** [PR #257](https://github.com/Raccoon-Office/Box-Agent/pull/257)
  owns the implementation and [source protocol](https://github.com/Raccoon-Office/Box-Agent/blob/54e3e51fdb5abd44a760d44e72b070a8dbc8df09/docs/reasoning-configuration.md).
  This companion record lands ahead of that implementation; it does not activate
  or release the protocol. Read the source contract while the PR is pending,
  then the repository's [thinking configuration](../reasoning-configuration.md).
- **Native compatibility:** Optional ACP `reasoning_effort` accepts `fast`,
  `medium`, `high`, `xhigh`, and `max`; omission retains the legacy boolean
  selection. Provider adapters own native wire mapping and Anthropic response
  headroom. Opus 4.7/4.8 also use adaptive thinking for legacy
  `deep_think=true` without an explicit effort; only explicit non-Fast choices
  add `output_config.effort`. Fast, utilities, and omitted disabled choices do
  not request thinking. This model-specific format change must not be confused
  with retaining the previous manual-budget request.
- **Hosted contract:** ACP initialize advertises
  `_meta.raccoon_thinking.protocol_version: 1`; hosts renegotiate it per process
  before sending `_meta.raccoon_thinking_level` (`off`, `level_1` through
  `level_5`). The native host validates `models[].params.raccoon_thinking` and
  freezes `raccoonThinkingModels` in an authenticated model-profile revision.
  That metadata, rather than a model-name guess or renderer flag, selects the
  unified HTTP field. Explicit unmanaged entries keep native policy, including
  when a unified preference was saved; managed unsupported entries omit both
  native and unified controls. Missing/malformed capabilities do not enable
  unified requests. Invalid, null, or mutually exclusive ACP fields fail with
  `-32602` before workspace creation.
- **Session and auxiliary boundary:** Store the original preference across
  model switches, child clones, and smaller-window restores; derive each
  request's supported value without mutating process defaults or the saved
  choice. Read with the [context compression contract](../CONTEXT_COMPRESSION.md):
  deferred model binding uses the new session preference, not the old client's.
  Utilities and summaries do not inherit main-request thinking controls;
  utility runs also keep memory disabled instead of restoring a process backend.
- **Deployment and rollback:** `raccoon-lab` owns UI/persistence and authenticated
  catalog profiles; the business backend and matching LiteLLM deployment own
  unified-to-provider translation. Omitted preferences remain compatible with
  older hosts; an older runtime without the advertised capability requires the
  paired host to omit/reset the new preference or request an upgrade. Coordinate
  rollback of runtime, host controls/profile metadata, and backend support;
  do not leave a host requiring a capability the restored runtime lacks. No
  existing session history or user data is rewritten by this protocol.
- **Proof and remaining boundary:** Pinned source regression entry points are
  [protocol/SDK wire tests](https://github.com/Raccoon-Office/Box-Agent/blob/54e3e51fdb5abd44a760d44e72b070a8dbc8df09/tests/test_unified_thinking.py),
  [native effort/budget tests](https://github.com/Raccoon-Office/Box-Agent/blob/54e3e51fdb5abd44a760d44e72b070a8dbc8df09/tests/test_reasoning_effort.py),
  and [catalog validation tests](https://github.com/Raccoon-Office/Box-Agent/blob/54e3e51fdb5abd44a760d44e72b070a8dbc8df09/tests/test_thinking_catalog_managed.py).
  Existing disabled-policy, model-profile, session/input-budget, and utility
  memory tests cover adjacent contracts. These anchors are not a claim that a
  later Head or installed runtime passed. Rebuild, install, restart, fresh-task
  desktop validation, and real provider acceptance remain separate release
  checks; earlier runtime evidence cannot certify the main-synchronized Head.

## Optional analytics for Skill learning

- [Analytics](../../box_agent/plugins/analytics/README.md) requires an explicit
  opt-in and a project key from the host environment. Learning reports the
  source session ID once per job after saving an active Skill experience.
  Recovery skips turns without a matching project marker. No migration is needed.
- Delivery can drop events on overflow, failure or exit. Disable
  `plugins.analytics.enabled` and restart to stop reporting. Check
  `tests/test_analytics_plugin.py` and `tests/test_self_evolve_analytics.py`
  for payload, recovery, blocked network and shutdown coverage.

## Desktop-managed builtin Skill sources (PR #269)

- [PR #269](https://github.com/Raccoon-Office/Box-Agent/pull/269) adds
  `BOX_AGENT_BUILTIN_SKILLS_DIR` as a process-local builtin source override.
  Unset hosts retain legacy config/package resolution. Explicit `BOX_AGENT_HOME`
  profiles retain source containment; no shared config or user-directory migration
  is required. See the [Skill source contract](../design/skill-engine.md#21-desktop-managed-builtin-skill-sources).
- A regular manifest with `desktopManaged: true` opts into additional shared Tool
  read-only protection. This extends the independent Skill guard retained by
  [PR #264](#product-directory-defaults-and-bash-traversal-pr-264), without changing
  its product-directory permissions. Move sources and destinations use possible
  post-cd directories even with an absolute destination. Managed instruction reads
  use the resolved source root rather than depending on directory names.
- Proof anchors: `tests/test_builtin_skill_read_only.py`, `test_read_file_bytes.py`,
  `test_tools.py`, `test_skill_loader.py` and `test_isolated_profile.py`. These are
  regression entry points, not a statement that a specific Head or runtime passed.
- The paired desktop must prepare/publish the source and pass the environment.
  Its runtime must declare `builtin_skills_env_version: 1`; build, install, restart
  and fresh live-task verification remain separate release checks. Rollback restores
  the prior runtime and paired host source selection; existing user files remain.

## Product directory defaults and Bash traversal (PR #264)

- [PR #264](https://github.com/Raccoon-Office/Box-Agent/pull/264) changes the
  shared filesystem default: actual Box-Agent package/data/runtime roots and
  trusted host-provided client installation/data roots are read/write.
  `BOX_AGENT_RUNTIME_ROOT`, `BOX_AGENT_CLIENT_ROOT` and
  `BOX_AGENT_CLIENT_DATA_ROOT` carry absolute runtime facts. Filesystem roots,
  the user home itself and its ancestors are not inferred product roots.
- The maintainer explicitly accepts Bash access through logical product paths
  and product symlinks to external files, including writes to application code
  and data. This supersedes the physical-containment assumption for Bash
  product-directory access. File tools retain canonical-target checks; the
  existing bounded bundled Skill write guard and dangerous-command approval
  remain separate. Read together with the
  [Filesystem Policy](../FILESYSTEM_POLICY_PROTOCOL.md).
- Restricted ACP sessions initialize the shared permission engine and default a
  missing session workspace root to the actual workspace. CLI/ACP do not keep
  separate copies of this filesystem policy.
- Proof anchors: `tests/test_permissions.py`,
  `tests/test_builtin_skill_read_only.py`, `tests/test_shell_inspection.py`,
  `tests/test_acp.py` and `tests/test_session_adapter_assembly.py`. They cover
  literal/variable/glob destinations (including destination links), directory copy/sync, env wrapper facts,
  child shell scopes, outer double-quote versus child parameter expansion,
  dangerous-command approval before launch, substitution timing and normal product writes. Exact-head
  CI and review results belong to the PR; these anchors do not certify a later
  commit or an installed client.
- Client path propagation is a paired desktop change awaiting integration.
  Source tests and Python sdist/wheel builds do not prove a native runtime
  rebuild, installation, host restart or fresh live task. Old hosts retain
  existing session grants and the Agent-owned default roots. No data migration
  is required. Roll back this PR and, if integrated, the paired host startup
  environment change.

## MCP session correlation and redirect boundary (PR #238)

- MCP tool calls propagate the active session ID in message metadata to Raccoon
  endpoints and to the bundled web extractor; child runs inherit their parent
  session ID unless explicitly overridden. SSE and Streamable HTTP attach the
  session header only to eligible Raccoon `tools/call` POST requests. Private
  deployment disables automatic remote MCP correlation.
- Direct third-party MCP calls omit automatic correlation, but a cross-domain
  307 or 308 redirect can forward the original POST body and its session
  metadata even though the correlation header is omitted on that hop.
- Runtime and bundled web-extract process must both be updated and restarted.
  Reverting the change requires restoring the previous runtime and extractor.
  Hosted downstream forwarding and installed-runtime behavior require separate
  verification. See [host progress events](../integration/host-progress-events.md)
  and `tests/test_mcp_session_header.py`, `tests/test_web_extract_server.py`,
  and `tests/test_sub_agent_tool.py` for the contract and regression anchors.

## 2026-12-30 — Code assistants in local code sessions

[Code assistants](../INTEGRATION.md#委托本机-codex) add optional
`codeAssistantVersions` and a one-message `codeAssistant` selection.
Older hosts can omit both. Reject a malformed selection before binding the
turn ID so the parent cannot take over a task intended for the assistant.
Explicit selections store `code_assistant_tool`
with the original input so history can replay results without resending tasks.
Bind the selected assistant to the turn ID. Flush an `input/code_assistant`
receipt before a possible dispatch and its outcome before notifying the host.
A retry with an unfinished receipt reports an unknown outcome without resending.
If automatic recovery finds no dispatch receipt for a v2 turn, record a local
reply and end the turn. Neither the parent nor the assistant starts work.
Utility and device expert sessions do not advertise local code assistants.
Only the active user profile or an explicit host setting can choose the
adapter. Ignore executable paths in working-directory configuration before
registering tools, advertising capabilities or starting an assistant.
An explicit v2 choice in a local code prompt delegates the original task
directly to the configured ACP assistant at any Box permission level. Require
non-empty `inputContext.userRequest` instead of forwarding mixed host text.
The parent reports the result without local tools or goal continuation, even
if execution failed or its outcome is unknown. The assistant owns edits,
commands, permissions and credentials. Do not add a second approval, force
a sandbox profile, or reapply the resulting edits.
Forward the assistant's own questions with the exact option IDs. Box file
guards and deletion backups do not apply to commands executed by Codex.
The v1 string remains a separately confirmed read-only review. A model
proposal requires a user choice and cannot assert that a choice was made.
To disable, remove the host adapter setting and explicit path, then restart.
[PR #602](https://github.com/Raccoon-Office/Box-Agent/pull/602) needs a paired
host for v2. Display negotiation covers optional activity only. Actual tool
results and provider questions always pass through. Check
`tests/test_codex_tool.py` and `tests/test_cli_config.py`.

## Structured input and selection ownership (PR #246)

- Agent validates and projects `input_context`, `selection_context`, and `database_context` for normal prompts, history edits, and injections. Source facts are data, not tool authorization; selection guidance distinguishes questions from requested edits.
- Semantic context participates in turn and injection idempotency; prompts without new context retain the old fingerprint. Existing history is not rewritten. Hosts using structured context send the corresponding input facts; file attachments retain their existing representation.
- Contract and proof entry points: [ACP SDK 0.12 integration](../integration/acp-sdk-0.12.md#2a输入事实与-agent-职责), `tests/test_input_context.py`, `tests/test_message_injections.py`, and `tests/test_acp_history_edit.py`. These are source references, not a claim of a test run or packaged-host acceptance.
- Reverting the change requires coordinating the Agent and paired host input behavior; installed-runtime and real-model verification remain separate from source-level evidence.

## 2026-11-07 — Actionable turn recovery after tool progress

- The completion judge may return a bounded `next_action` hint with an incomplete
  verdict. Recovery identifies that missing action; legacy boolean-only verdicts
  fall back to the candidate response. Hints remain reference data and cannot
  grant permissions, choose for the user, or expand the task.
- Two recovery attempts are allowed between tool-progress outcomes. The existing
  tool engine defines progress as a successful result with non-empty content,
  excluding empty file searches. Failed or empty results do not renew recovery;
  the second attempt directs the model to resume from the current state, preserve
  completed work, and perform the first remaining action. When only verification
  remains, it checks the existing result.
  This is an execution signal, not proof that the whole task is complete.
- The run's step and tool budgets still apply. Persistent incomplete responses
  still report `TURN_COMPLETION_INCOMPLETE`; cancellation, manual decisions and
  completion gates retain their existing behavior. CLI and ACP share the policy.
- No public boolean judge API, host protocol, configuration or Session Log schema
  changes. Packaged hosts require a runtime rebuild, restart and fresh-task check.
- Regression coverage: `tests/test_turn_continuation.py` and
  `tests/test_turn_continuation_thinking.py`.

## 2026-11-02 — Incomplete file delivery and bounded recovery

- Omitting `chunk_index` during an active `write_file` transaction now reports
  the required next index and retains accepted chunks. Single-call writes still
  omit chunk parameters; explicit conflicting retries retain their restart contract.
- A capability-owned completion check blocks successful completion while an
  attempted file write remains uncommitted, including after a discarded transaction
  or interactive pause. It allows bounded repair and otherwise reports failure.
- After automatic continuation or step budget exhaustion, a final incomplete
  verdict reports `TURN_COMPLETION_INCOMPLETE`; a completed answer still succeeds.
- `publish_artifact` requires non-empty `path` for publish/begin and `write_id`
  for commit/abort, with parameter errors before filesystem access. Action-specific
  checks stay in the tool entry point: its provider-facing schema keeps a flat
  object root because model gateways reject top-level schema combinators.
  Existing valid publication and generation transactions keep their behavior.
- Source regression coverage: `test_file_tool_size_guard.py`,
  `test_publish_artifact_tool.py`, `test_turn_continuation.py`, and `test_completion.py`.
  Packaged behavior requires a runtime rebuild, host restart, and fresh task probe.

## 2026-11-02 — Bounded parallel full-suite test runner

- Preflight and GitHub CI share `general_review/ci/test.sh`: pytest-xdist selects
  at most four CPU-based workers, groups by file and reports the 20 slowest
  phases. The full selection, existing timeout exclusion and fail-fast gate
  ordering are preserved. Focused pytest commands retain serial defaults.
- ASR response test fixtures pin gzip timestamps so worker collection does not
  produce clock-dependent parameter IDs; a clock-change regression covers it.
- The existing xdist worker override can force serial execution with
  `PYTEST_XDIST_AUTO_NUM_WORKERS=0`. No dependency or application runtime changes;
  reverting the runner and its callers restores serial CI.
- A macOS ARM64 comparison passed the same 9,238 tests and skipped the same 305:
  576.17 seconds serial versus 180.83 seconds with four workers. Linux/Windows
  timings and live provider/browser probes remain separate validation.

## 2026-11-02 — Verification pages block extraction and request browser recovery

- `web_extract` reports `WEB_VERIFICATION_REQUIRED` for the observed WeChat
  verification screen, verification headings paired with challenge instructions,
  and Cloudflare's documented [`cf-mitigated: challenge` header](https://developers.cloudflare.com/cloudflare-challenges/challenge-types/challenge-pages/detect-response/).
  Detection precedes HTTP status handling, summarization and caching, so challenge
  text is neither returned as article content nor cached as a successful read.
  Text recognition ignores script/style/comment/template headings and requires
  leading challenge instructions, preserving articles that quote verification
  messages. Unclassified HTTP denials retain their existing behavior.
- Shared routing and the MCP error direct the model to discover an available
  browser and revisit the original URL, preserving explicit channel choices.
  Human verification requires a visible page, user takeover and confirmation,
  then a fresh read in the same browser. Unavailable browsers remain an explicit
  blocker; permissions and access restrictions cannot be bypassed.
- The standalone extractor does not own browser sessions: browser recovery is
  model-directed through existing tools. Parser/MCP/prompt tests do not prove
  live model compliance or site access. Consuming hosts need a runtime rebuild,
  install, restart and fresh-task verification. No config, dependency or stored
  data migration; reverting this change restores the previous extraction policy.

## 2026-11-02 — DOCX reading selects Python before text tools

- Shared file guidance routes `.docx` directly to `execute_code` with
  `python-docx`, or an available managed Python through `bash` when the sandbox
  tool is absent. Sessions without execution report the missing capability.
  The `read_file` description also directs DOCX away from text reads before
  the first call. Guidance covers paragraphs, tables and nullable styles.
- This changes model-facing guidance, not parsers, tool results or permissions.
  Prompt/schema tests do not prove live model compliance. Installed hosts need
  a runtime rebuild, install and restart; revert the guidance to roll back.

## 2026-11-02 — Single-walk recursive grep includes

- `grep` routes `**/*.py` and shared literal-prefix forms such as
  `src/app/**/*.{ts,tsx}` to native file types and negative sibling globs.
  The search keeps its original cwd and recursive no-follow walker; no
  positive whitelist overrides ignore files. These patterns need one content
  search instead of file discovery plus repeated root walks.
- The optimization accepts ASCII literal directory components and simple
  basename globs using ASCII letters, digits, `._-` and `*`. Ambiguous prefix
  files, complex patterns, oversized filters and tight Windows command lines
  retain the bounded discovery/batch implementation described below.
- Native fixed prefixes use actual platform directory boundaries: on POSIX,
  a sibling named `src\file.py` is excluded from `src/**/*.py` rather than
  treated as a virtual subpath. The fallback's legacy backslash normalization
  is outside this optimization.
- Tests cover single-process execution, ignore precedence, prefix siblings,
  prefix-file collisions, symlink replacement and both execution paths. No
  public arguments, dependencies, config or persistence changes. Source-only
  checks do not update installed runtimes; revert this optimization to restore
  discovery and batching for every recursive path include.

## 2026-11-02 — Ripgrep selection and long-line previews

- `glob` and `grep.include` preserve ripgrep character-class negation and
  escaped literals during Python path filtering. Path includes select
  non-ignored files before content search; unrelated oversized files no longer
  make the selected results incomplete. Selected files become anchored literal
  globs on a recursive search, preserving rg's no-follow behavior if files or
  parent directories become symlinks after discovery. Selection uses the
  ignore rules observed during discovery. File batches share one result limit
  and timeout; pending candidates flush by batch age even during continuous
  nonmatching discovery. Windows batches budget the fully escaped and quoted
  command line, including the regex and UTF-16 size.
  Early stops drain stdout, and cancellation closes both discovery and search.
- Long-line grep previews retain the first match and its original character
  column, with explicit truncation markers. Public arguments, configuration,
  dependencies and stored-session formats are unchanged. Source regression
  proof does not update installed hosts; runtime rebuild/install/restart and
  live-task validation remain separate. Revert these search changes to roll back.

## 2026-10-14 — Transaction staging and truncation continuation (PR #212)

- Change: [PR #212](https://github.com/Raccoon-Office/Box-Agent/pull/212),
  merge `2fa4e969`, hardens the shared publication policy and loop guards.
- Delivery boundary: inputs under the workspace-root `.box-agent-staging/`
  stay internal across structured results, text references and workspace
  discovery, even with a `type: artifact` sidecar. Only the transaction's
  committed final destination is eligible for normal delivery and task/turn
  registration; abort produces no artifact. See the [artifact contract](../ARTIFACT_PROTOCOL.md#explicit-publication-tool).
- Continuation boundary: the existing runtime user-role request anchors to the
  received tail without claiming to be a system message. A complete ASCII
  marker or path on the last line suppresses the normal-stop truncation
  heuristic; explicit `length` recovery and continuation limits are unchanged.
- Compatibility: no ACP schema, configuration, dependency or data migration.
  Historical task records are not repaired. Consuming hosts must rebuild,
  install and restart their runtime; source proof alone is not desktop proof.
- Proof anchors: `tests/test_publish_artifact_tool.py` (commit/abort, sidecar,
  discovery and final task/turn ownership) and `tests/test_truncation_continuation.py`
  (partial code, runtime injection and length-to-stop end markers).
- Rollback: revert the PR's runtime fixes and protocol clarification, then
  rebuild the consuming runtime; no data migration is required.

## 2026-10-12 — Shared credential turn reminders

- [Credential reminder behavior and limits](2026-10-12-turn-credential-hints.md): shared CLI/ACP/SDK generation, fully masked passwords, environment-reference exclusion, utility opt-out and the plaintext input/log boundary. Default enabled; source validation does not update installed hosts.

## 2026-10-11 — Child prompt projection with explicit ownership

- Shared session assembly produces the child view before combining generated memory, image guidance and host UI overlays. Only the exact packaged template's role/workflow is omitted; custom templates, project instructions and recovery suffixes remain caller-owned. The parent prompt is unchanged.
- Agent binds that explicit child view through AgentSession. Owned Skill-catalog and external-memory updates preserve it; an ordinary set_system_prompt replacement returns ownership to the caller. Prepared host prompts retain their compatibility passthrough. Child tools, policy, selected Skills and execution rules are unchanged.
- No new configuration, dependencies or migration. Source tests and Python distributions do not update a consuming host; runtime rebuild/install/restart and live model quality remain separate. Roll back this projection change to restore the prior inheritance behavior.

## 2026-10-11 — One authoritative session workspace statement

- File Access Context states the session cwd with and without a host policy. Workspace Layout compares resolved directory identity and references that statement when the selected root matches, including relative cwd inputs; distinct selected roots remain explicit. Relative paths and task subdirectories keep their existing cwd semantics.
- Agent omits its fallback workspace tail only for a matching cwd statement, preserving the fallback for custom prompts with another path or a quoted example. Relative workspace and policy-root paths are displayed as absolute paths so equivalent roots do not repeat. Filesystem permissions, runtime cwd and artifact scanning are unchanged.
- Source tests and Python distribution validation do not update a consuming desktop runtime. No new configuration, dependencies or migration; revert this prompt change to restore prior wording.

## 2026-10-11 — Prompt guidance follows registered session capabilities

- Shared prompt assembly renders owned placeholders from the actual registered tool names. File reads/searches, chunked writes, code-mode directory inspection, analysis execution, publishing and user-decision guidance degrade when their tools are unavailable. Sandbox guidance also respects restricted file and shell capabilities.
- A missing image tool is reported as unavailable in this session without claiming its service endpoint is unconfigured. Full-capability and compatibility (`available_tools=None`) text remains unchanged; restricted-session snapshots and real registration/assembly tests cover the changed behavior.
- Caller-supplied prepared prompts and legacy templates without these placeholders remain caller-owned; no heading-based or regex filtering is applied. No new dependency, configuration default or persistence migration. External memory slot placement and cancellation are unchanged.
- Validation stops at source and Python distribution build until a consuming host is rebuilt, installed and restarted. Revert the prompt capability change to roll back the generated guidance.

## 2026-10-11 — Explicit JSON Pointer examples for query_jsonl

- Tool and parameter descriptions explicitly require a leading `/` for both projections and filters, reject plain/hash/dotted field syntax, and include an executable example. Query execution, schema constraints, pagination and source-file safety are unchanged.
- Parsed query results are not original source text. For source lines within `read_file`'s 100,000-character output limit (including the newline), verbatim-copy tasks are directed to `read_file(offset=<record line>, limit=1)` instead of reserializing parsed values. Larger lines need another permitted file-copy method or an honest limit report; regressions cover both sides of the limit, whitespace, Unicode escapes and unchanged source bytes.
- Regression tests exercise the documented call and existing invalid-pointer rejection. Real-model ACP comparisons report intermediate pointer errors separately from final task success; small samples do not establish a general cost improvement.

## 2026-10-11 — External memory delegation and config-output safety

- Follow-up to PR #191: classify same-named memory tools by their live implementation. Remote reads/searches require network; remote core mutations also require external-side-effect permission. Same-named MCP/foreign tools cannot borrow local memory traits. Preserve local memory/correction permissions and the fail-closed public delegation policy.
- Config CLI recursively masks external header values even when setting a parent object, preserves explicit `--show-secrets`, and removes raw inputs from validation/YAML/conversion errors. Stored configuration and failed-write rollback remain unchanged.
- Direct regressions cover permission combinations, image-tool permission borrowing, local compatibility, nested header output, explicit reveal, and failed-write/read diagnostics. Runtime evidence remains source/distribution validation until a consuming host is rebuilt, installed and restarted.
- No dependency, config migration or persistence-format change. Reverting this follow-up restores the unsafe permission/output behavior; disable the external backend before such a rollback.

## How reviewers use this history

1. Determine the current merge base and inspect the complete target-branch and
   change-branch histories for the affected paths.
2. Treat current source and tests as implementation truth. Use pull-request
   descriptions as rationale and claimed proof, not as proof for a later Head.
3. Check whether a newer change superseded an older contract. In particular,
   transactional `write_file` must be reviewed as PR #34 plus the safety
   follow-up in PR #37, not from PR #34 alone.
4. Separate source, built artifact, installed runtime, restarted host, and fresh
   live-task status. Evidence at one boundary does not prove the next.
5. Re-run applicable proof for the exact reviewed Head; never reuse a result
   from an older SHA.

Useful target-consistency commands include:

```bash
git merge-base <target-ref> <change-ref>
git diff --merge-base <target-ref> <change-ref>
git log --oneline <merge-base>..<target-ref> -- <relevant-paths>
git log --oneline <merge-base>..<change-ref> -- <relevant-paths>
```

## Freshness and known documentation drift

This index was reconciled against `origin/main` at `f6bac85` on 2026-09-02.
Reviewers must inspect newer target commits rather than assuming this snapshot
is still current.

- [Release state](../RELEASE_STATE.md) records the published `v0.9.7`
  artifacts and hashes. A later source-only PR does not update an installed
  officev3 runtime; build, install, restart, probe, and fresh-task evidence
  remain separate checkpoints.

## Quick routing by affected area

Use this table to find the history most likely to affect a change. It is a
starting point for contributors and reviewers, not a substitute for the
current source, tests, or linked details. When a row names more than one
decision, read those entries together.

| Area | Affected paths or keywords | Current effective decision | Relationship | Details |
| --- | --- | --- | --- | --- |
| QuickJS tools | `run_code`, `ChildToolScope`, `ToolResult` | Preserve the native contract for script calls. | Extends `b16ad0b5`. | [Tool contract](#2026-12-28--quickjs-tool-contract) |
| Tool concurrency | `is_concurrency_safe`, `tools/engine/` | Group compatible neighbors and commit in order. | Separates read concurrency from plugin offers. | [Concurrent tool groups](#2026-12-25--concurrent-tool-groups) |
| Execution receipts | `report_execution_result`, `ExecutionReview` | Offer the report directly and keep outcome-specific evidence and correction limits. | Extends [execution receipts](#2026-12-22--execution-receipts). | [Native execution reports](#2026-12-29--native-execution-reports) |
| Cloud standard plugins v1 | `standard_plugin_cloud.py`, `standardPluginCloud`, `standardCloudFailure` | Launch from a verified copy; match the activation before reporting readiness or failure. | Extends user resources; paired rollout and withdrawal required. | [Cloud projection v1](../integration/acp-sdk-0.12.md#云端标准插件-v1), [rollout](#standard-plugin-import-and-live-updates) |
| Local plugin progress | `plugin_progress.py`, `required_tools`, `com.raccoon/viewResources` | Explicit one-way child updates and optional per-result resource lists. | Extends saved App panels without changing existing tools. | [Progress and per-card reads](#2026-12-20--local-plugin-progress-and-per-card-reads) |
| Standard plugin Apps | `aux_pane`, `preferredDisplayMode`, `mcp_apps.py` | Preserve the optional panel hint per saved call; never infer access. | Extends composer projection; requires paired host support. | [App panels](#standard-plugin-app-panels) |
| Windows ACP console interrupts | `run_acp_server`, `bash_tool.py`, `jupyter_tool.py` | Pipe-hosted Windows ACP ignores console Ctrl+C/Break via Win32 `SetConsoleCtrlHandler` + `SIG_IGN`; shell and kernel children get their own hidden console (`CREATE_NO_WINDOW`). | Runtime-only; no host contract change. | [Console interrupts](#windows-acp-console-interrupts) |
| Session reasoning and hosted thinking | `llm/reasoning.py`, `model_profiles.py`, `reasoning_effort`, `raccoon_thinking_level`, `raccoonThinkingModels` | PR #257 adds isolated native effort and capability-gated hosted preferences; utilities retain disabled policy and unmanaged entries retain native routing. | Companion record precedes implementation; coordinates host/backend/runtime adoption and rollback, without changing existing data. | [PR #257 contract and rollout](#five-level-session-reasoning-and-unified-hosted-thinking-pr-257) |
| Product directory access | `PermissionEngine`, `shell_inspection.py`, `BOX_AGENT_CLIENT_ROOT`, `BOX_AGENT_CLIENT_DATA_ROOT`, restricted ACP | Actual product roots default to read/write; Bash product symlink traversal is accepted while canonical file checks and recognized builtin Skill write guards remain. | Supersedes physical containment for Bash product access; paired desktop path propagation and runtime rollout remain separate. | [PR #264](#product-directory-defaults-and-bash-traversal-pr-264) |
| Local code assistants | `codeAssistant`, `code_assistant_tool.py`, `acp_assistant.py` | Explicit v2 tasks use the assistant’s own tools and permissions. The parent reports the outcome. | Requires original input and a compatible host. Preserves v1 review. | [PR #602](#2026-12-30--code-assistants-in-local-code-sessions) |
| ACP structured input | `input_context.py`, `selection_context`, `database_context`, history edit, `_inject` | Agent validates and projects host facts; semantic context participates in idempotency without granting tool access. | Paired host contract; prompts without new context retain their fingerprint. | [PR #246](#structured-input-and-selection-ownership-pr-246) |
| Session/output directories | `params.cwd`, `artifact_mode`, `artifact_root_dir`, `BOX_AGENT_OUTPUT_DIR`, artifact scan, PPT, research | Session cwd is stable; legacy path selectors warn and are ignored; General-mode task folders are model-created file organization only. | Supersedes fixed per-session output-root behavior. | [2026-09-09 cwd-owned task organization](#2026-09-09--cwd-owned-task-organization-and-legacy-output-root-deprecation) |
| Artifact transaction inputs and truncated replies | `artifact_publication.py`, `tools/engine/artifact_results.py`, `publish_artifact_tool.py`, `.box-agent-staging`, `loop_guards.py`, `truncation_continuation_text` | Root staging inputs never become deliverables; final committed paths use normal ownership rules. Runtime user-role continuation follows the received tail; complete last-line ASCII markers/paths suppress normal-stop truncation retries. | Hardens existing publication and truncation recovery; explicit length recovery remains unchanged. | [PR #212 boundaries and proof](#2026-10-14--transaction-staging-and-truncation-continuation-pr-212) |
| Tool name aliases | `Tool.aliases`, `build_tool_name_index`, OpenClaw, Hermes | Compatibility names are execution-only, use canonical Box-Agent argument schemas, and fail closed on conflicts. | Built-in mappings complete the generic alias mechanism in `fad2436`. | [2026-08-20 built-in aliases](#2026-08-20--built-in-tool-name-compatibility-aliases) |
| Filesystem path resolution | `SearchFilesTool`, `path_candidates.py`, `PATH_NOT_FOUND`, ACP file-access prompt | Missing paths may return bounded structural candidates, but the model must retry a specific path and the permission engine remains final authority. | Hardens the broad-Home-search block without adding aliases or automatic authorization. | [2026-08-20 path candidates](#2026-08-20--bounded-structural-candidates-for-missing-filesystem-paths) |
| Code-agent search | `ripgrep_tool.py`, `setup.py`, `session_mode`, `BOX_AGENT_RG`, `grep`, `glob` | In code-agent sessions with an available `rg`, bounded code search adds `grep`/`glob`; `search_files` remains available, including when `rg` is missing. | Additive tool contract; the consuming host must provide ripgrep separately. | [PR #175 code search](#2026-09-24--code-agent-ripgrep-search-pr-175) |
| File writes | `box_agent/tools/file_tools.py`, `write_file` | Ordered chunks commit atomically, with bounded transactions, replay protection, and whole-body safety checks. | PR #37 hardens PR #34; both remain relevant. | [PR #37](#2026-08-17--transactional-write-safety-follow-up-pr-37), [PR #34](#2026-08-17--unified-transactional-write_file-protocol-pr-34) |
| Tool Engine and local discovery | `tools/engine/`, `ToolEnginePort`, `local_tool_exposure.py`, `tool_messages.py`, `create_scheduled_task` | One execution/result chain, kernel-owned final replies and stable local/MCP discovery; the schedule tool stays unchanged. | Reorganizes the kernel tool helpers and extends PR #31; subsequent Skill behavior is recorded separately below. | [2026-09-09 Tool Engine](#2026-09-09--tool-engine-ownership-and-local-discovery) |
| Skill discovery and ordinary references | `skill_runtime.py`, `skill_context.py`, `context_input.py`, `get_skill`, `list_skills`, `skill/change`, `skillReferences` | Skill 管来源快照与会话事实；Context 管普通资料、真实覆盖和预算，接收 Tool 已准备的完整工具集合；Kernel 保留真实历史。 | 替代原固定全文预加载及 system 激活；经现有 factory 装配 Context，借用最终 Skill/Store，保持旧日志、Tool 权限与调度工具合同。Tool 默认装配仍为独立后续。 | [2026-09-09 Skill Engine](#2026-09-09--skill-engine-ordinary-references-and-session-facts) |
| Tool invocation | `box_agent/tools/base.py`, `schema_validation.py`, `Tool.invoke` | Tool schemas and arguments fail closed before `execute()` is called. | Current at this baseline. | [PR #33](#2026-08-17--validate-tool-arguments-before-execution-pr-33) |
| Video reading | `read_video`, `video_tool.py`, `transcribe` | Analyze frames only. | Retains image inspection and retires speech recognition. | [Video frame analysis](#2026-12-22--video-frame-analysis) |
| Image inspection | `inspect_images`, `vision_review`, canonical image blocks, structured image attachments, transient follow-up | Call `inspect_images(image_paths, question)`. The runtime selects image delivery based on the active model’s capabilities. | PR #62 introduced read-only image inspection. PR #76 added direct image delivery. | [PR #62](#2026-08-21--instruction-driven-image-inspection-pr-62), [PR #76](#2026-08-23--request-only-native-image-inspection-pr-76) |
| Shell safety inspection | `shell_inspection.py`, `safety.py`, `bash_tool.py`, dangerous commands, DWS | Policy checks inspect shell structure and executable invocations while treating embedded-language bodies as data; bounded parsing fails closed for policy-relevant ambiguity. | Pending PR #63; must be reviewed as a security-boundary change. | [PR #63](#2026-08-21--structure-aware-shell-policy-inspection-pr-63) |
| Compaction display notice | `SummarizationEvent`, ACP `context_compaction` | Committed compaction emits bounded optional metadata; hosts own display snapshots. | Adds to existing compression contracts; no replay backfill or data migration. | [2026-11-27 notice](#2026-11-27--context-compaction-display-notice) |
| Context compression | `box_agent/core.py`, tool-call arguments, history summarization | Normal unsummarized history retains exact tool-call arguments; whole-history summarization remains a separate boundary. | Current at this baseline. | [PR #35](#2026-08-17--preserve-tool-call-arguments-in-normal-history-pr-35) |
| Turn end (former continuation judge) | `AgentLoopKernel`, text-only final replies | A reply without tool calls ends the turn; no auxiliary judge request is made. | Removes the PR #161 judge and its `TURN_COMPLETION_*` error codes. | [2026-11-30 removal](#2026-11-30--remove-the-turn-continuation-judge-pr-337) |
| Agent kernel and plugin composition | `box_agent/kernel/`, `box_agent/plugins/`, `composition.py`, `KernelServices`, `AgentLoopKernel`, `PluginHost` | ACP/CLI public entry points keep their signatures while the shared loop consumes an immutable Port bundle resolved by an explicit startup-static plugin host. | Pending implementation; reorganizes ownership without adding discovery, hot reload, or a protocol migration. | [2026-09-03 kernel/plugin boundary](#2026-09-03--stable-kernel-and-static-plugin-composition) |
| Hook dispatch and static providers | `hook_bus.py`, `kernel/hook_types.py`, `plugins/hooks.py`, HookDispatchPort, HookProviderPort | One frozen bus per Run dispatches lifecycle observers, tool-argument decisions and visible-result decisions; cleanup finishes before plugin disposal. | Extends static plugin composition and the Tool Engine execution seam while preserving legacy hooks, context ownership and Session Log contracts. | [2026-09-10 HookBus](#2026-09-10--run-scoped-hookbus-and-static-hook-providers), [kernel/plugin boundary](#2026-09-03--stable-kernel-and-static-plugin-composition), [Tool Engine](#2026-09-09--tool-engine-ownership-and-local-discovery) |
| MCP deferred loading | `mcp_tool_catalog.py`, `mcp_tool_search.py`, `tool_search` | Ordinary MCP schemas are hidden by default until session-scoped activation; `alwaysLoad` remains eager. | Current; later research hardening may also apply to research paths. | [PR #31](#2026-08-17--deferred-mcp-catalog-and-session-exposure-pr-31), [later hardening](#other-target-branch-changes-after-or-adjacent-to-those-prs) |
| Sub-agent delegation | `sub_agent_tool.py`, `sub_agent_capabilities.py`, `required_tools`, `write_scope`, `files` | The public request is flat; runtime-derived policy limits implicit tools to trusted local readers, keeps process/external/unknown MCP capabilities fail-closed, and scopes path writes. | Supersedes the caller-authored nested constraint contract while retaining its runtime enforcement goals. | [2026-08-19 flattened contract](#2026-08-19--flattened-sub-agent-contract-with-derived-policy) |
| Shared live session ownership | `agent_session.py`, `session_assembly.py`, `session_context.py`, `plugins/runtime.py`, `cli.py`, `acp/` | Managed sessions prepare capabilities once, reuse a PluginRuntime and bind fresh run services. Owned resources close after active runs; borrowed host resources retain their owner. | Extends PR #114 with scoped preparation and cleanup; legacy creation, Config identity and Session Log persistence remain compatible. | [2026-09-10 managed lifecycle](#2026-09-10--managed-session-assembly-and-plugin-lifecycle), [2026-09-09 AgentSession](#2026-09-09--shared-agent-session-state-and-configuration) |
| Unified run API and SDK controls | `box_agent/api/`, `agent_service.py`, `agent_run.py`, `run_control.py`, `sdk.py`, CLI/ACP adapters | Host-neutral Run DTOs and event envelopes provide one lifecycle boundary for SDK, CLI, and ACP. Cooperative pause/resume/cancel, message injection, and permission responses are routed through run-scoped controls. | Additive compatibility layer over `Agent.run_events()` and `AgentRunHandle`; no WorkflowPolicy or Session Log migration. | [2026-09-11 unified Run API](#2026-09-11--unified-run-api-and-sdk-controls) |
| Session and workflow ownership | `session_log.py`, explicit Skills, `WAITING_FOR_USER`, legacy workflow files | Session Log is the sole durable Agent-session source. Skills/plugins own domain progress and recovery instructions; legacy checkpoint and owner files are ignored but not deleted. | PR #100 supersedes the proposed runtime owner/checkpoint lifecycle while retaining generic Tool safety boundaries. | [PR #100](#2026-09-02--session-log-only-recovery-pr-100), [earlier owner design](#2026-08-20--workflow-owner-precedence-for-third-party-skills) |
| Native CLI session traces | `box_agent/cli.py`, `box_agent/session_trace.py`, `SessionTraceWriter`, `BOX_AGENT_SESSION_TRACE_ENABLED` | CLI creates best-effort v1 traces by default, with one file per invocation and one scope per user turn; Session Log remains the only durable recovery source. Existing opt-out, redaction and retention apply. | Adds native CLI production of traces; read together with the existing viewer and Session Log contracts, not as a replacement for them. | [2026-09-08 native CLI tracing](#2026-09-08--native-cli-session-tracing) |
| Agent Trace diagnostics | `box_agent/trace_viewer/`, `box-agent trace-viewer`, `box-agent-session-trace/v1` | The packaged viewer is a read-only v1 trace consumer; static access stays browser-local and the optional directory service is loopback-only, authority-validated, explicit-path, and size-bounded. Flat ledgers stay top-level; comparison roots add exactly one `source / trace` level with input-first, filename-assisted grouping. | The 2026-09-04 comparison extension preserves the original writer, Core, provider, ACP, and flat-ledger contracts. | [2026-09-04 multi-source comparison](#2026-09-04--input-matched-multi-source-agent-trace-comparison), [2026-08-20 trace viewer](#2026-08-20--local-agent-trace-diagnostics) |
| Model routing and controlled presentations | `box_agent/llm/model_routing.py`, PPTX Skill, Session Log, controlled PPTX | Automatic child-model routing keeps its host allowlist. Presentation progress, validation, and recovery instructions belong to the Skill instead of an internal runtime state machine. | PR #100 supersedes the presentation-lifecycle portion of PR #30; model-routing constraints remain in force. | [PR #100](#2026-09-02--session-log-only-recovery-pr-100), [PR #30](#2026-08-14--runtime-routing-and-presentation-reliability-pr-30) |
| Main turns and Goal | `kernel/loop.py`, `goal_runtime.py`, `config.py` | Remove aggregate main limits and timed Goal stops. Keep explicit SDK and child budgets. | Supersedes the former main-turn defaults. | [Main turn limits](#2026-12-17--main-turn-limits) |
| Configurable operational limits | `box_agent/config.py`, `box_agent/core.py` (`provider_stale_seconds`), `image_generation_tool.py` (`max_dimension`), `setup.py` (`generate_image` gating), `openai_client.py` (SenseNova prefixes) | Hardcoded stale/image/thinking limits become config/env with unchanged defaults; generic image endpoints clamp oversized sizes and unconfigured `generate_image` is not registered. | Pending; defaults unchanged except the generic image clamp and `generate_image` gating. | [2026-08-21 configurable limits](#2026-08-21--configurable-runtime-operational-limits) |

For research execution, Todo/progress behavior, browser routing, or contributor
branch history, also check
[other target-branch changes](#other-target-branch-changes-after-or-adjacent-to-those-prs).
Release, provider API, and ACP compatibility have their own sources under
[long-lived release and compatibility history](#long-lived-release-and-compatibility-history).

## Pending material changes

### 2026-10-11 — optional external memory backends (PR #191)

- **Change:** [PR #191](https://github.com/Raccoon-Office/Box-Agent/pull/191) adds MemSense and explicitly mapped generic HTTP backends through the existing memory capability and shared session assembly.
- **Compatibility:** The default remains local; default/default uses the existing directory. External preload and background QA saving require explicit external-backend selection and enabled memory. A borrowed local manager remains local when session identity is overridden, including with memory disabled.
- **Identity and writes:** Hosts own tenant/user routing and service authentication; omitted identities use shared default/default. MemSense core edits require an explicit same-session read and verified revision; local/generic tool contracts remain unchanged.
- **Lifecycle:** One real user turn refreshes once and saves only the final successful answer. Automatic continuations share that boundary. Cooperative cancellation interrupts remote preload, waits for its cleanup, and preserves the host's cancelled result; cancelled/failed turns are not saved.
- **Proof anchors:** `tests/test_memory_backends.py`, `tests/test_session_adapter_assembly.py`, memory/config tests, and CLI/ACP lifecycle tests. Source tests and Python distribution probes do not prove an installed standalone runtime or live host.
- **Risk and rollback:** The save queue is in memory, retries are not exactly-once, and service authorization remains a deployment responsibility. Switch back to local or disable memory, or revert the PR and update the host runtime; remote data is not migrated or deleted.

### 2026-09-24 — code-agent ripgrep search (PR #175)

- **Change:** [PR #175](https://github.com/Raccoon-Office/Box-Agent/pull/175), merged as `f017c6f`. `box_agent/tools/ripgrep_tool.py` adds bounded `grep` and `glob` tools.
- **Durable behavior:** With file tools enabled, `add_workspace_tools(session_mode="code_agent")` registers them only if `rg` is available. Resolution prefers a usable `BOX_AGENT_RG` path, then `rg` on `PATH`. Other sessions do not get these tools; `search_files` stays registered even without ripgrep.
- **Grep result recovery:** Model history keeps all returned grep matches within the shared output budget, including when search coverage is incomplete. Oversized results use the shared persisted-output preview and full-output path; they are not reduced to a fixed ten-match sample. Search limits still apply, and incomplete searches must be narrowed to discover further matches.
- **Delegation and safety:** The two tools are eligible for the sub-agent's implicit read/search set only when available to the parent. Searches retain workspace permission checks, output bounds, ignore rules, and exclusion of Git metadata; they do not grant file-write permission.
- **Host boundary:** Box-Agent does not package or download ripgrep. A consuming host must provide the executable and expose it to the Box-Agent process. Source tests do not prove a packaged OfficeV3 install or a live host session.
- **Proof and rollback:** `tests/test_ripgrep_tool.py`, `tests/test_tools.py`, `tests/test_sub_agent_capabilities.py`, `tests/test_sub_agent_tool.py`, and `tests/test_session_adapter_assembly.py` cover the source contract. Revert the tool registration, prompt guidance, and sub-agent classification together to restore the old tool set; no data migration is required.

### 2026-09-21 — continuation judge transcript isolation and timeout authority (PR #161)

- **Change:** [PR #161, `fix(core): improve continuation judge context and timeout`](https://github.com/Raccoon-Office/Box-Agent/pull/161), merged as `751a3d5`.
- **Durable behavior:** The model-guided continuation judge forks the already-appended transcript, adds its internal request only to that copy, and receives read-only user-request and decision-tool facts; it does not mutate the main history or append the candidate twice.
- **Privacy and verdict boundary:** The projection removes reasoning, usage, request-only token accounting, and multimodal payloads. Only normal, text-only strict-JSON verdicts may continue the turn; malformed, tool-calling, or abnormal-finish responses do not.
- **Timeout and cancellation:** The auxiliary 15-second deadline is removed. Provider/client timeout and retry policy remain authoritative; caller cancellation or a newly queued user message cancels the isolated request and prevents its verdict from being accepted.
- **Compatibility:** Public ACP/CLI behavior, configuration, and Session Log schema are unchanged. This is internal kernel hardening of the bounded continuation policy, not a second durable transcript or user-decision protocol.
- **Proof anchors:** `tests/test_turn_continuation.py`, `tests/test_turn_continuation_thinking.py`, `tests/test_reasoning_disabled_policy.py`, `tests/test_llm_timeout.py`, `tests/test_model_profiles.py`, and `tests/test_context_compaction_e2e.py`.
- **Runtime and rollback:** PR source checks do not establish packaged-host or live-provider behavior. Rebuild, install, restart, and run a fresh task before making that claim. Revert PR #161 as one change to restore the former judge construction and deadline behavior; no data migration is required.

### 2026-09-11 — unified Run API and SDK controls

- **Change:** The run boundary now exposes `RunRequest`, `ControlCommand`,
  `EventEnvelope`, `RunResult`, and `RunStatus` through `AgentService` and the
  public SDK. CLI and ACP remain adapters over that shared boundary.
- **Durable effect:** Consumers can observe ordered run events and send
  cooperative pause, resume, cancellation, message-injection, and permission
  response commands. `PermissionBroker` keeps pending requests scoped to one
  run and releases waiters during cancellation.
- **Compatibility:** Existing `Agent.run_events()` and legacy
  `AgentRunHandle` state access remain available. No `WorkflowPolicy` is
  introduced and Session Log remains the durable session-state source.
- **Proof anchors:** `tests/test_run_api.py`, `tests/test_run_control.py`,
  `tests/test_sdk.py`, `tests/test_agent_service.py`, ACP/CLI adapter tests,
  and the SDK example under `examples/sdk/`.
- **Runtime and rollback:** This change has source and focused-test proof;
  packaged-host rebuild, install, restart, and fresh live-task verification
  remain separate. Revert the shared API and its CLI/ACP adapter wiring
  together; the legacy run entrypoints remain the compatibility fallback.

### 2026-09-10 — managed session assembly and plugin lifecycle

- **Change:** `refactor(session): manage capability assembly through scoped plugins`
  on `codex/kernel-plugin-refactor`. This extends [PR #114](https://github.com/Raccoon-Office/Box-Agent/pull/114),
  merged as `7c85e82`; see [Agent Session](../AGENT_SESSION.md).
- **Durable effect:** `AgentSession.open` prepares models, memory, tools/Skills/MCP,
  prompts and hooks through shared session initializers. ACP shares an application
  PluginRuntime; CLI owns a private runtime by default. Each run receives fresh
  context and services. Closing a session settles the active stream first;
  initialization failure rolls back owned resources, and interrupted cleanup
  remains retryable. Borrowed capabilities retain their existing owner.
- **Compatibility:** synchronous `create`, direct Agent APIs and no-argument
  plugin factories remain supported. `AgentRunOptions` and the loop bridge add
  an optional internal `kernel_services` binding. Context factories receive
  declared dependencies and scope context; a longer-lived plugin cannot depend
  on a shorter-lived one. No config key, dynamic discovery, hot reload or Session
  Log migration is added. Existing prompt ordering and lazy discovery remain.
- **Target consistency:** read together with the Tool Engine change below and
  upstream reasoning/utility-session fixes. Managed sessions retain run-scoped
  tool execution, reasoning policy propagation and utility tool suppression.
  Shared preparation preserves the stable cwd contract from PR #118, including
  ordinary task subdirectories and ignored legacy artifact roots. Session Log
  degradation hints and unavailable-Skill recovery remain effective after their
  assembly moves out of the adapters.
  Interrupted rollback of a failed Run activation retains its session owner,
  including runtime Port validation failures. Session close retries those Run
  resources before releasing Session dependencies and prevents a new activation
  from bypassing unfinished cleanup.
- **Proof anchors:** `tests/test_session_plugins.py`, `test_session_adapter_assembly.py`,
  `test_plugin_runtime_lifecycle.py`, `test_plugin_host_context.py`,
  `test_managed_kernel_services.py`, and existing ACP/CLI/kernel/provider suites.
  Exact execution and generated-graph results belong in the submitting PR.
- **Runtime and rollback:** source and Python-package checks do not establish
  installed host behavior. Packaged consumers require rebuild/install/probe,
  host restart and a fresh live task. Revert session assembly, lifecycle and
  adapter wiring together; existing Session Logs require no migration.


### 2026-09-10 — run-scoped HookBus and static hook providers

- **Change:** [PR #121](https://github.com/Raccoon-Office/Box-Agent/pull/121)
  integrates HookBus with the managed Session lifecycle. [HookBus](../HOOKBUS.md) describes the public
  Python integration, handler decisions and lifecycle.
- **Ownership:** composition creates one HookBus per Run, registers legacy
  callbacks and `HookProviderPort` contributions with their owner identity,
  then freezes the registry. Handlers run in priority and registration order.
  Agent and AgentSession carry explicit plugin descriptors; factories bind
  resolved host configuration. The bus does not assemble model context or
  introduce durable session state.
- **Tool arguments and results:** a before-tool decision may replace the
  complete argument object or deny execution. Tool Engine revalidates final
  arguments, paths and execution constraints before permission negotiation;
  permission retries do not run the before-hook again. Result handlers may
  replace or suppress visible text in model history and host events without
  changing the actual success flag, raw output, separately persisted content,
  or artifact references. Calls rejected before invocation skip new result
  handlers and report `executed=false` through the completion observer.
- **Compatibility:** existing `hooks` arguments, hook classes, loaders and
  callback argument semantics remain available. Legacy callbacks retain their
  ordinary-error and timeout behavior. New observers warn and continue on
  ordinary failure; invalid, failed or timed-out interceptors deny execution
  or suppress text. Cancellation and `SessionLogDurabilityError` propagate.
  The default path adds no custom provider, configuration schema, protocol
  field or Session Log migration.
- **Lifecycle:** matcher and handler share a per-hook budget, bounded by the
  chain and Run deadlines. Closing stops new dispatch, drains in-flight
  calls and releases registrations before plugin disposal. Repeated
  cancellation retains the cleanup task and its resources. Cancellation is
  cooperative: handlers that block synchronously or ignore cancellation can
  delay cleanup. Managed runs wait for the Bus and their RUN-only extension
  providers before allowing Session resources to close. Cleanup tasks carry
  exception objects as results to preserve cancellation causes on Python 3.10.
- **Proof anchors:** `tests/test_hook_bus.py` and `tests/test_hook_plugins.py`
  cover ordering, decisions, deadlines, cancellation, run isolation and
  visible tool results. Plugin-host, kernel compatibility, Tool Engine,
  permissions, session and ACP regressions cover integration boundaries.
  Exact-Head execution results belong in the submitting PR's Proof section.
- **Runtime and rollback:** packaged consumers need a rebuild, install, host
  restart and fresh task verification. Revert the HookBus integration and its
  structured tool-dispatch path together; preserve existing Session Logs and
  the legacy hooks API. Changes to kernel contracts and tool permission
  boundaries require core-maintainer review.
### 2026-09-09 — Skill Engine ordinary references and session facts

- **实现范围：** [Skill Engine 实现说明](../design/skill-engine.md)记录本 PR 的源码边界；不声明已合并、发布或更新安装运行时。原 [Tool 阶段文档](../design/tool-refactor/design.md)保留历史含义，不再作为当前 Skill 正文位置的依据。
- **行为变化：** 取消固定名称/关键词驱动的自动全文及 system 激活；新增完整本地目录分页工具 `list_skills`，真实 `get_skill` / `skill_view` 返回 tool 正文。目录名称和简介仍由 `SkillLoader.get_skills_metadata_prompt` 生成，经 CLI/ACP 现有 system 模板插入；Context 负责读取正文与宿主资料的投影。显式选择使用当前 user 请求副本，原始输入不改写。多选整组正文放不下时，只有本次真实可调用且允许整组名称的分页 reader 才能改走提示；否则在 provider 前阻断，短资料无 reader 仍可直接交付。资料按下一完整请求、同批共享额度及 UTF-8 成本核算预算。宿主资料按追加后实际 Message 的转义与包装增量核算预算；连显式选择分页提示都放不下时，Context 返回预算型阻断，Kernel 最多压缩并重组一次，仍无法容纳才在 provider 前以 Error/Done 结束。安全输入额度已在上游预留输出，Context 不重复扣除；完整输入检查覆盖 schema、额外消息和 transient 声明成本。压缩恢复不重放工具或通知，只有请求记录 flush 成功后才登记宿主资料交付，失败保留待恢复资料。
- **职责与装配：** `SkillRuntime` 只拥有来源解析、不可变快照和选择/读取事实，不保存消息、可见性或预算。Context 的 `SkillReferenceContext` 负责正文覆盖、分页和普通资料投影；`DefaultContextEngine` 经现有 plugin factory 按 run 创建，替换与来源核对后借用最终 Skill/Store。`prepare_request` 接收 Tool Engine 已准备的同一个完整 `PreparedTools`，核算 schema 开销但不改 definitions、曝光或可调用目标绑定；schema 展示不代表授权，每次 Tool 执行仍检查权限。集中装配让各模块共用最终依赖，代价是装配层需要明确连接并测试替换关系；具体处理仍留在各自模块。
- **使用与入口边界：** 通用规则要求采用方法后遵循适用流程、必需参考和验证；阻塞时采用获准恢复或报告未完成，不把必需项改称可选。规则同时进入目录提示与 `get_skill` 描述，正文仍是普通资料、不授予权限。Agent/ACP/默认装配只从真实 Get/List 推断来源。直接调用者的无来源历史恢复在模型及本次日志写入前阻断，并保留构造后 tuple API 提供正文的兼容入口。ACP 在 `prepare_resume` 前通过共享 SkillRuntime 的 partial restore 策略恢复当前可用子集，独立会话 Loader 缺失时使用真实工具 Loader；无来源时仍可继续会话，不改写原 Skill 记录。
- **会话与兼容：** Agent 持有会话 Skill 服务；Context 从已验证 tool 历史回报读取事实，当前覆盖逐请求核实，Kernel 保留真实历史。原生 Session Log 按 hash 保存宿主资料快照；第三方 Store 无快照文件接口时使用有界 `inlineContent` 与 `sha256`。两者均关联既有 `request/context`，由 Kernel flush 后才请求 provider，不扩展 Store 必需方法或新增事件。旧 `skill/change` 的名称/hash/顺序字段不改含义。沿用 `main` 的 `8702f84` 升级恢复策略：采用当前有效 Skill，版本/来源差异通过普通资料诊断说明，旧日志不改、新正文不冒用旧 hash；直接调用者遇来源缺失、禁用、损坏或 required 失败仍阻断；ACP 保留 main 的可继续恢复策略，跳过不可用及损坏的可选记录，legacy 缺失字段不作为历史正文或可见范围的证明。只有可验证的旧 system 后缀在请求投影中移除。计费用 `preloaded` / `get_skill` 旧枚举有意保留，不表示恢复自动全文策略。
- **能力边界：** child 明确委派的 required 闭包仍可代读，但正文进入普通资料、Get/List 受分配范围和父 profile 限制，不增加 `required_tools`。外层插件装配拒绝 Skill reader 与最终内置工具目录使用不同 Loader；Kernel 只接收 Port。原 Skill 文件和 Tool 权限不改；Tool 默认引擎创建/注册/释放是独立后续，`create_scheduled_task` 不变。
- **验证入口：** `tests/test_skill_catalog_tool.py`、`test_skill_usage_guidance.py`、`test_skill_entry_boundaries.py`、`test_context_input.py`、`test_skill_budget_recovery.py`、`test_skill_context.py`、`test_skill_context_regressions.py`、`test_skill_reference_persistence.py`、`test_agent_run_options.py`、`test_agent_session_persistence.py`、`test_sub_agent_capabilities.py`、`test_sub_agent_tool.py`、`test_skill_plugin_composition.py`、`test_plugin_host.py` 和 `test_acp.py`。跨版本投影默认从固定 `3e83bb3` Git 对象提取原读取器与 schema，不依赖邻接 checkout；也可指定 `BOX_AGENT_LEGACY_WORKTREE`。仅旧对象不可用且未指定路径时跳过，指定路径会核对固定 HEAD。执行结果、跳过项和真实任务结果须按最终提交另行报告，不从此条目推断通过。
- **回退边界：** 以完整代码版本和兼容的 Session Log 为边界，不手工改写旧日志或删除快照；旧读者接受新增字段不代表其模型请求行为与本实现相同。不在本 PR 引入新市场、自动安装、通用权限系统或任务调度框架。

### 2026-09-09 — Tool Engine ownership and local discovery

- **Change:** `codex/refactor-tool-engine`, initially based on `d2f665f` and
  rebased onto `25868b4`; no merge reference yet. [Design](../design/tool-refactor/design.md),
  [implementation guide](../design/tool-refactor/runtime.md) and
  [verification results](../design/tool-refactor/verification.md) describe this Tool
  phase; the separate Skill Engine phase is not included.
- **Durable behavior:** `tools/engine/` prepares request-bound definitions and
  real targets, executes calls and streams permission continuations, and
  finishes serial/parallel results through one path. `kernel/tool_messages.py`
  owns pre-effect call records and final replies; Session Log remains the only
  durable session source. Legacy kernel helpers re-export the implementation.
- **Compatibility:** public entry points, Tool instances, session resources and
  original Skill activation/recovery remain. Standalone invocation adds only
  optional event/cancellation context. Local low-frequency schemas become
  searchable alongside MCP; activation changes visibility, never authority.
  `create_scheduled_task` keeps its original name, Python class, schema, Skill
  text and direct exposure. No schedule-name migration is included. Restoring
  history never executes the draft again.
- **Corrections included:** permission retry progress retains the parent call;
  each parallel result uses its own arguments; Hook-modified paths are checked
  again; durability failures propagate; cancellation prevents a new execution
  attempt. Prepared definitions also retain immutable aliases for provider-side
  call recovery without adding alias schemas to the model. Ordinary failures
  do not trigger a general automatic retry.
- **Proof anchors:** call-record, permission-stream, result-commit, preparation,
  local-discovery, original-schedule-contract and capability-baseline tests; original
  core/ACP/Skill/session regressions. Exact-Head CI, real-task and packaged-host
  status are recorded separately in the verification record.
- **Rollback:** revert the Tool phase as one unit. There is no Session Log
  migration, new public configuration requirement, or new Skill scheduler.

### 2026-09-09 — shared Agent session state and configuration

- **Change:** `refactor(session): share configured Agent sessions across adapters`
  on `codex/kernel-plugin-refactor`; this entry records the implementation before
  a new PR or merge reference is available. See [Agent Session](../AGENT_SESSION.md).
- **Durable effect:** `AgentSession` owns live cancellation, injection, Skill,
  turn state, and the session Config reference. ACP's `SessionState` extends it
  with protocol metadata; CLI and ACP use the same session event entrypoint.
  Streams close before host completion so interrupted-turn persistence and
  cancellation cleanup finish before a later turn starts.
- **Compatibility:** `Agent.run()` and `Agent.run_events()` remain available.
  Existing sessions retain their Config reference when an adapter replaces its
  defaults; constructor values remain resolved at creation. This is not a
  general hot-reload API. Session Log stays the sole durable session-state
  source, with no schema or user-config migration.
- **Proof anchors:** `tests/test_agent_session.py`, `tests/test_cli_runtime.py`,
  `tests/test_cli_session_trace.py`, `tests/test_architecture_boundaries.py`,
  and the existing Agent/ACP/kernel/persistence suites. Exact execution results
  belong in the submitting PR's Proof section.
- **Runtime and rollback:** source changes require a runtime rebuild, install,
  host restart, and fresh live-task verification before packaged behavior is
  established. Revert the session extraction and adapter wiring together;
  existing Session Logs need no migration.

### 2026-09-09 — cwd-owned task organization and legacy output-root deprecation

- **Implementation:** `fix/stable-session-cwd` is rebased onto `7c85e82`,
  retaining PR #113's Tool Engine/result adapters and PR #114's shared live
  AgentSession. The accompanying Draft PR records the final tested Head.
- **Change:** General sessions keep `session/new.params.cwd` unchanged and no
  longer create a fixed per-conversation or `output/` directory. A model may
  create a semantic child directory when an independent task would otherwise
  clutter the selected workspace; this remains ordinary file organization.
- **Compatibility:** `artifact_mode`, `artifact_root`, `artifact_root_dir`, and
  `session_workspace_dir` spellings are accepted for the current compatibility
  series, warned once per ACP session, and ignored. Remove them from the next
  major schema. The legacy output-directory environment variable is stripped
  from Skill subprocesses and has no replacement. With the output-mode selector
  removed, `append_file` uses the Tool catalog's default discoverable exposure.
- **Artifact boundary:** pre/post discovery scans the original cwd recursively,
  excluding VCS, dependencies, virtual environments, caches, and Box-Agent
  internals. File-count and elapsed-time caps disable only the incomplete diff;
  explicit structured/text tool paths remain available.
- **Isolation and scan failures:** each workspace tool set has its own reserved
  Skill scratch subdirectory, so finishing one session cannot delete another
  session's temporary files. An incomplete pre- or post-scan disables the entire
  changed-file diff, including filesystem access failures; it never represents
  an empty workspace.
- **PPT/research:** both workflows consume the absolute directory selected in
  conversation. A research-backed deck shares that same directory and never
  changes session cwd.
- **PowerShell PPT images:** the image-status synchronizer accepts a narrowly
  scoped `Set-Location -LiteralPath ... -ErrorAction Stop;` prefix for a task
  subdirectory. The Skill uses this command instead of an unsupported Bash-tool
  `workspaceDir` parameter, and a failed directory switch stops synchronization.
- **Host action:** pass the user-selected workspace as `params.cwd`; stop
  allocating a conversation directory or sending legacy path selectors.
- **Runtime gap:** source tests and distribution builds are separate from a
  standalone runtime rebuild, host installation/restart, and fresh live-task
  verification. Those packaged-host steps remain required before rollout.
- **Rollback:** revert the runtime change together with the corresponding host
  cwd/path configuration. Preserve existing session cwd values and generated
  task files; do not automatically move, merge, or delete user directories.
- **Proof anchors:** ACP/tool/core/task-registry tests, PPT and research Skill
  contracts, Roadmap cwd-boundary tests, and the generated builtin Skill
  manifest.

### 2026-09-08 — native CLI session tracing

- **Change:** `feat(cli): record native session traces` on
  `codex/kernel-plugin-refactor`, following `7c750e2`; no PR or merge reference
  exists yet. This adds a CLI trace producer without changing the earlier
  viewer comparison or Session Log-only recovery decisions.
- **Durable behavior:** CLI tracing is enabled by default under the existing
  `~/.box-agent/log/sessions/` directory, with `cli-<unique-id>.jsonl` per
  invocation and distinct interactive turn IDs. `/clear` resets conversation
  history without erasing diagnostics; Goal autopilot continuations share the
  originating user turn. Startup probes and idle CLI commands stay outside
  the turn scope. The v1 lifecycle includes input, final output, internal stop
  reason and duration, reusing existing LLM/tool records without fake usage
  totals. Cancelled interactive run tasks settle before the turn closes.
- **Compatibility and privacy:** diagnostic path/write failures do not fail
  CLI tasks, and the caller's trace context is restored. Public run arguments,
  prompt construction, provider requests and ACP protocol behavior are
  unchanged. No Session Log migration or second recovery state is introduced.
  Trace contents remain sensitive despite shared redaction and retention;
  `BOX_AGENT_SESSION_TRACE_DIR` selects the directory and
  `BOX_AGENT_SESSION_TRACE_ENABLED=0` disables both ACP and CLI tracing.
- **Proof anchors:** `tests/test_cli_session_trace.py` covers task/interactive
  execution, Goal continuation, cancellation, exceptions, opt-out, invalid
  paths and context isolation; `tests/test_session_trace.py` covers the shared
  writer and existing ACP integration. Run these together with
  `tests/test_trace_viewer.py`, `tests/test_trace_viewer_server.py`, and
  `tests/test_architecture_boundaries.py`. Source CLI model/tool smoke and
  viewer inspection exercised native traces without harness writer injection.
- **Residual gaps and runtime:** the broader Windows suite is not all green;
  baseline home/path/runtime expectations and shared fixed-session test state
  were checked separately, and viewer socket failures passed isolated reruns.
  The smoke also retained a model-specific auxiliary judgement HTTP 422; it
  is not full business-case acceptance. No new runtime build/install, host
  restart or packaged-host task was verified for this feature.
- **Rollback:** disable tracing using the existing environment switch, noting
  that it also affects ACP, or revert this CLI producer and lifecycle-helper
  change for a CLI-only rollback. Preserve existing diagnostic files and
  Session Log data; consumers require no schema migration.

### 2026-09-08 — conservative ACP/CLI runtime extraction

- **Task:** centralize protocol-independent construction, prompt segments,
  Skill preload state, Goal continuation budgets, MCP registry reconciliation,
  and usage/artifact/cleanup observation. Keep ACP wire translation and CLI
  interaction policy in their existing entry points. Move terminal rendering
  behind `CliRenderer` while retaining `Agent.run()` and its rendering wrappers.
- **Compatibility:** retain ACP `SessionState`, `_run_turn`, historical import
  paths and factory hooks. `AgentRunHandle` proxies the original state; it is
  not a second state owner or a completed session-ownership migration. This is
  the first incremental slice, not a claim that all adapter assembly is thin.
- **Target consistency:** rebase onto `origin/main` at `56ee390`. The older
  kernel extraction is superseded by the upstream extraction and lifecycle
  fixes; `core.py`, `kernel/`, `composition.py`, `plugins/`, and `runtime.py`
  have no changes relative to that target. Do not replay the old extraction
  over newer kernel behavior.
- **Later integration refresh (2026-09-08):** the five feature commits,
  including native CLI tracing, were rebased onto upstream `6ef43f9` with
  unchanged patches. Kimi provider compatibility, Windows build guards and
  PPTX optional-host test support remain intact. The
  [latest integration record](../superpowers/plans/2026-09-04-thin-acp-cli-agent-runtime.md#main-integration-refresh--2026-09-08-6ef43f9)
  separates fresh source checks from the earlier full-suite and live evidence;
  it does not claim a new packaged-runtime release.
- **Proof:** see the dated verification section in the
  [implementation plan](../superpowers/plans/2026-09-04-thin-acp-cli-agent-runtime.md).
  Compare same-entrypoint requests before interpreting model-output differences;
  changing runtime paths and transport IDs is not a prompt-policy change.
- **Risk:** compatibility wrappers and host-specific sequencing intentionally
  remain. Remove them only after consumer migration and direct parity tests.
  Source/build checks and a local wheel import probe do not establish an
  installed officev3 runtime or a restarted host. Live model runs with missing
  inputs, tool failures, or plan/approval pauses are not task-acceptance proof.

### 2026-09-06 — kernel lifecycle follow-up

- Agent and kernel event streams close their owned tool iterators explicitly.
  Event and parallel tools receive their configured cancellation grace period;
  late results remain observed. Foreground Bash cancellation reaps the process
  tree and communication task, including when cancellation repeats during cleanup.
- Direct adapter calls and permission retries preserve `SessionLogDurabilityError`
  instead of converting it into an ordinary tool failure and continuing execution.
- Runtime Port validation preserves dynamic method proxies on Python 3.12+ without
  accepting missing members or forwarding unsupported special methods.
- A session whose disposal was interrupted cannot activate again until
  `dispose_session` completes. Other sessions and cleanup retries remain usable.
- Proof anchors: kernel compatibility, Bash process cancellation, permission
  negotiation, and plugin host regression tests. These source checks do not
  establish installed runtime or OfficeV3 behavior.

### 2026-09-04 — input-matched multi-source Agent Trace comparison

- Change: implementation on `codex/kernel-plugin-refactor`; no PR, merge, or
  packaged-runtime reference exists yet.
- Durable consumer behavior: **Compare sources** accepts an explicitly selected
  root whose immediate child directories are sources and whose source-level
  top-level `.jsonl` files are runs. It supports any number of sources, groups
  exact normalized first-turn inputs first, and uses normalized filenames only
  as a fallback when known inputs do not conflict. Repeated runs remain
  selectable newest-first within each source. Duration, LLM/tool call, token,
  and error deltas use a user-selected reference source.
- Compatibility and security: the original flat ledger and single-trace views
  are unchanged. Comparison adds one bounded `root / source / trace` read mode,
  not recursive discovery. Explicit-path selection, loopback `Host`/`Origin`
  validation, symlink rejection, 50 MiB per-file and 200 MiB per-root response
  limits, read-only behavior, and no-telemetry behavior remain in force. The
  trace writer, Agent loop, ACP, CLI launch contract, and provider contracts do
  not change.
- Proof anchors: `tests/test_trace_viewer.py`,
  `tests/test_trace_viewer_server.py`, and `tests/js/trace_model.test.js` cover
  the new navigation, bounded source scan, same-name source identity, N-way
  grouping, conflict rejection, repeated-run ordering, and exact deltas. A
  loopback Chromium probe loaded 28 baseline/current traces into 10 matched
  input groups, switched repeated runs, drilled into an existing trace detail,
  returned without losing selection, and produced no console warnings or
  errors.
- Runtime boundary and rollback: the comparison page was served directly from
  the source checkout, and wheel/sdist construction included the updated
  assets. The package was not installed, no host was restarted, and no fresh
  packaged task was run. Revert the comparison endpoint, model helpers, and
  comparison view to remove the feature; the flat ledger requires no data
  migration or rollback.

### 2026-09-03 — stable kernel and static plugin composition

- Change: [PR #107](https://github.com/Raccoon-Office/Box-Agent/pull/107),
  with local integration against `main` at `a8d6ad4`; no merge or
  packaged-runtime reference exists yet.
- Durable architecture: ACP and CLI continue through `Agent.run_events()` and
  `Agent.run()`. The shared execution path is `Agent` → `runtime/core`
  compatibility facade → outer composition and `PluginHost` → immutable
  `KernelServices` → `AgentLoopKernel`. Kernel modules own loop invariants and
  Port contracts; plugin modules own descriptors, typed registries, dependency
  resolution, scope caches, activation, rollback, and disposal.
- Compatibility: the public Agent, Core, runtime, ACP, and CLI signatures and
  defaults remain unchanged. Streaming `LLMPort` stays distinct from the
  conditional `SummaryLLMPort`, preserving legacy streaming-only callers until
  summarization is actually required. Disabled optional capabilities produce
  no binding. There is no configuration or persistent-data migration.
- Lifecycle boundary: plugin registration is explicit and startup-static; no
  package scanning or hot reload is introduced. Factories and disposers run
  outside the host state lock, callback re-entry fails fast, runtime-checkable
  Ports are validated before publication, and cancellation leaves interrupted
  cleanup retryable.
- Review fixes: closing a run during an ordinary serial tool waits for that
  tool's cleanup before returning. Cleanup diagnostics preserve the primary
  exception and cancellation on Python 3.10. Any runtime Port validation
  exception disposes the newly created instance before activation fails.
- Target consistency: the extracted kernel retains main's model-guided turn
  continuation, signed web-image URL repair, image-reference normalization,
  intermediate-asset filtering, and managed screenshot persistence.
- Proof anchors: `tests/test_kernel_compatibility.py`,
  `tests/test_plugin_host.py`, `tests/test_tool_engine.py`,
  `tests/test_tool_result_pipeline.py`, `tests/test_architecture_boundaries.py`,
  and the CLI/ACP public-path sentinels. Focused source tests and a source-level
  model connectivity probe do not prove a packaged runtime.
- Runtime boundary: no runtime package was built or installed, no ACP host was
  restarted, and no fresh packaged live task was verified.
- Rollback: revert the eventual implementation commit to restore the monolithic
  Core organization. No configuration or data rollback is required.

### 2026-09-02 — Session Log-only recovery (PR #100)

- Change: [PR #100](https://github.com/Raccoon-Office/Box-Agent/pull/100);
  the branch is rebased onto `origin/main` at `f6bac85`, with no merge or
  packaged-runtime reference yet.
- Durable contract: Session Log is the sole durable Agent-session source for
  messages, tool calls/results, Goal, Plan, Todo, active Skill, compaction, and
  turn boundaries. Domain Skills derive progress from that log plus durable
  artifacts instead of CompletionGate, WorkflowPolicy, checkpoint, or owner
  stores.
- Wait and budget contract: interactive pauses use `WAITING_FOR_USER`; generic
  execution budgets come from run options. CLI and ACP translate the shared
  state without owning a second lifecycle.
- Migration: legacy checkpoint and workflow-owner files are ignored but not
  migrated or deleted. Removed completion/workflow configuration and metadata
  require downstream consumers to use Session Log events and generic run
  options.
- Safety boundary: removing the presentation runtime does not remove generic
  Tool enforcement. PPTX self-check bypass guards, direct-deck rewrite guards,
  and exact image-status command validation remain fail closed with negative
  regression tests.
- Proof anchors: `tests/test_session_log.py`,
  `tests/test_agent_session_persistence.py`,
  `tests/test_waiting_for_user.py`, `tests/test_acp.py`, Tool safety tests,
  the generated Skill manifest, repository preflight, and package build.
- Runtime boundary: source tests and package construction do not prove an
  installed officev3 runtime. Build/install/probe/restart/fresh-task evidence
  remains a downstream release step.
- Rollback: revert PR #100 as one architectural change and rebuild the prior
  runtime. Do not delete legacy state files as part of rollback.

### 2026-08-21 — managed web-search/web-extract bootstrap and runtime dispatch

- Change: [PR #73](https://github.com/Raccoon-Office/Box-Agent/pull/73),
  superseding the incomplete host-registration boundary in
  [PR #64](https://github.com/Raccoon-Office/Box-Agent/pull/64); no merge or
  release reference exists yet.
- Runtime contract: `manifest.json` advertises `box-agent-web-extract` as a
  stdio MCP that reuses the packaged `box-agent-acp` entry with
  `--web-extract-mcp`. Source installs may continue to use the existing
  `box-agent-web-extract-mcp` console script.
- Windows parity: [PR #74](https://github.com/Raccoon-Office/Box-Agent/pull/74)
  makes `scripts/build_win_runtime.py` reuse the generic
  PyInstaller hidden-import/collection helpers and the same manifest builder,
  so the Windows frozen binary includes the dynamically imported MCP server and
  advertises `bin/box-agent-acp.exe --web-extract-mcp`. This closes the blocking
  cross-platform gap reported on PR #64.
- Shared bootstrap contract: CLI and ACP reconcile hosted `web_search` and
  runtime-advertised stdio MCP servers into the user-owned `mcp.json` before
  discovery. The first migration enables the legacy disabled defaults; a schema
  marker makes later starts preserve explicit user disable choices. Existing
  unrelated MCP entries are retained and malformed files are never overwritten.
- Compatibility: runtime fields and the top-level config marker are additive.
  The bootstrap changes the old opt-in default for these two managed public-web
  tools to enabled and removes the OfficeV3 manifest-registration dependency.
- Proof anchors: `tests/test_mcp_bootstrap.py`, `tests/test_runtime_entry.py`,
  `tests/test_build_runtime.py`, source MCP suites, the packaged runtime
  manifest, and MCP initialize/list/call probes against CLI and the built binary.
- Runtime boundary: source tests, runtime build, install, host restart, and a
  fresh live task remain separate evidence checkpoints. Windows manifest and
  packaging arguments are covered deterministically on macOS; a built Windows
  binary MCP probe still requires a Windows runner.
- Rollback: revert the implementation, rebuild the prior runtime, and remove
  managed entries or set `disabled: true`; unrelated user MCP config remains
  intact.

### 2026-08-23 — request-only native image inspection (PR #76)

- Change: [PR #76](https://github.com/Raccoon-Office/Box-Agent/pull/76), rewritten on the current `inspect_images` contract rather than restoring the retired `vision_review` Tool.
- At this revision, the tool gained the ability to deliver validated, downsampled images directly to the active main model for one request. The current calling convention is documented in [Image context](../IMAGE_CONTEXT.md).
- Context and privacy boundary: raw Base64 never enters durable messages, persistence, compaction, cache fingerprints, session traces, or provider debug logs. Core reserves a pixel-derived image estimate from the text-history limit and rejects an aggregate overlay above 30% of the safe input budget. The payload is released after a non-empty or normally completed provider response and retained only for an empty provider-stale retry.
- Capability and protocol boundary: only explicitly opted-in Tools may use the transient seam. Known text-only main models rejected direct image delivery; Anthropic coalesces an adjacent tool-result user turn with the transient image user turn to preserve provider alternation rules.
- Proof anchors: `tests/test_core.py`, `tests/test_image_inspection_tool.py`, `tests/test_multimodal_message_conversion.py`, `tests/test_session_trace.py`, and `tests/test_llm_debug_logging.py`.
- Runtime boundary and rollback: source tests do not prove OfficeV3 adoption. Runtime build/install/probe, host restart, and a fresh live native-image task remain required. Roll back PR #76 to retain the merged proxy-only `inspect_images` behavior.

### 2026-08-21 — instruction-driven image inspection (PR #62)

- Change: [PR #62, `feat(tools): add instruction-driven image inspection`](https://github.com/Raccoon-Office/Box-Agent/pull/62), merged implementation `c5f5526ef83da8ac7e4ebc29b335ec1ae184b17b`.
- Durable contract: the registered read-only Tool is `inspect_images(image_paths, instruction)`. It accepts one to six local PNG/JPEG files and returns the vision model's non-empty response verbatim with deterministic input metadata. Provider-neutral image blocks are translated only in the OpenAI-compatible and Anthropic adapters.
- Host boundary: ACP structured current-turn image attachments invoke `inspect_images` through the shared validated permission/retry seam and include the inspection request in turn token accounting. Full successful output remains available to the host, while the text injected into later model history is bounded with head-and-tail retention and explicitly delimited as untrusted visual evidence. Prompt-scoped grants are cleared once before attachment processing and remain valid for the rest of that prompt. Sub-agents may receive the Tool only as an explicitly selected trusted read-only network capability.
- Breaking migration: the former model-facing `vision_review(image_paths, output_path?, instructions?, mode?)` Tool and its report-writing behavior are retired. Model/tool callers must rename the Tool to `inspect_images`, rename `instructions` to required `instruction`, and stop passing `mode` or `output_path`. `VisionReviewTool` remains only as a Python import alias whose instances expose the new Tool name/schema; it is not a legacy runtime adapter.
- Compatibility and residual risk: configured model capability metadata now takes precedence for the bound model; automatic routing may select a different configured `vision` candidate when the current binding is explicitly text-only. Incorrect provider capability metadata can still prevent registration or cause a provider request to fail.
- Proof anchors: `tests/test_image_inspection_tool.py`, `tests/test_multimodal_message_conversion.py`, `tests/test_acp.py`, `tests/test_token_meter.py`, `tests/test_permission_negotiation.py`, `tests/test_sub_agent_capabilities.py`, and `tests/test_tool_schema_validation.py`.
- Runtime boundary and rollback: source tests do not prove OfficeV3 adoption. Runtime build/install/probe, host restart, and a fresh live multimodal task remain required. Roll back PR #62 and rebuild/reinstall the previous runtime if hosts or model prompts still depend on `vision_review`.

### 2026-08-21 — structure-aware shell policy inspection (PR #63)

- Change: [PR #63, `fix(tools): inspect shell structure for policy checks`](https://github.com/Raccoon-Office/Box-Agent/pull/63), implementation `ce0e55e3f3dd5cdb1da1031f2fdd0f5bc40eb322`.
- Durable contract: dangerous-command and DingTalk DWS policy checks classify actual shell executable invocations, direct execution wrappers, parameter/command substitutions, nested shell/eval payloads, `find -exec` actions, groups, and redirections instead of scanning embedded Python or heredoc bodies as top-level shell commands.
- Security boundary: real destructive commands and DWS control-plane calls remain blocked through wrappers, chaining, substitutions, groups, and bounded nested shells. Dynamic executables require dangerous-command approval; the product-specific DWS gate fails closed only when the dynamic command carries DWS evidence, so unrelated constructs such as `$(printf git) status` are not mislabeled as DingTalk violations. Policy-relevant content beyond the inspection depth and malformed candidate regions fail closed.
- Compatibility and residual risk: the inspector is deliberately bounded rather than a complete Bash AST. Unrecognized shell grammar is allowed only when no dangerous-command or DWS candidate appears; deletion backup remains best-effort when a dynamic command hides its final path arguments. Future policy capabilities must add their own ambiguity checks instead of treating every dynamic executable as product-specific evidence.
- Proof anchors: `tests/test_shell_inspection.py`, `tests/test_safety.py`, `tests/test_tools.py`, `tests/test_bash_tool.py`, and `tests/test_permission_negotiation.py`.
- Runtime boundary and rollback: source verification does not prove OfficeV3 adoption until the runtime is rebuilt, installed, restarted, and exercised with a fresh task. Roll back PR #63 and rebuild the prior runtime if valid shell workflows regress.

### 2026-08-20 — local Agent Trace diagnostics

- Change: implementation prepared for
  [PR #61](https://github.com/Raccoon-Office/Box-Agent/pull/61); no merge or
  release reference exists yet.
- Durable boundary: `box_agent/trace_viewer/` is a read-only consumer of
  `box-agent-session-trace/v1`. It reconstructs directory summaries,
  waterfalls, raw events, and the system → user → assistant/tool → final
  conversation chain without changing the writer, Core, provider, or ACP
  contracts.
- Privacy and service boundary: static mode reads only browser-selected files.
  The optional HTTP service rejects non-loopback binds and requests whose
  `Host` or `Origin` does not match its exact loopback authority. It accepts an
  explicit local directory, ignores symlinks, nested files, and non-JSONL
  files, caps each trace at 50 MiB and a directory at 200 MiB, and exposes no
  mutation or remote telemetry path. Trace prompts, tool data, and outputs
  remain sensitive local artifacts.
- Compatibility and packaging: the CLI subcommand and package assets are
  additive; unknown v1 fields and events remain visible. Source tests and a
  successful wheel/sdist build do not prove installation into OfficeV3 or any
  other frozen runtime.
- Proof anchors: `tests/test_trace_viewer.py`,
  `tests/test_trace_viewer_server.py`, `tests/js/trace_model.test.js`, package
  content checks, and a real Chromium directory probe that detected a new trace
  without a page refresh.
- Residual gap and rollback: the service intentionally scans only one directory
  level for its original flat ledger and requires a user-entered path when the
  browser picker is unavailable. The 2026-09-04 entry extends the consumer with
  a separately selected, bounded source-directory level while preserving this
  flat mode. Revert the eventual PR implementation and rebuild any consuming
  package/runtime; no data migration is required.

### 2026-08-20 — built-in tool-name compatibility aliases

- Change: generic execution-only alias support is implemented by `fad2436`;
  the built-in compatibility mappings are implemented by `ab37daf`. No merge
  or release reference exists yet.
- Durable tool contract: `read_file`, `write_file`, `edit_file`, `bash`,
  `generate_image`, `sub_agent`, `request_user_input`, and `get_skill` accept
  the documented equivalent OpenClaw or Hermes names. Underscore names also
  accept their generated hyphenated call form. Wrapped tools preserve the
  aliases of the capability they gate.
- Compatibility boundary: provider-facing schemas continue to advertise only
  canonical Box-Agent names. Aliases select the same tool implementation and
  canonical parameter schema; they do not translate foreign argument formats.
  Empty, repeated, inherited-inapplicable, or conflicting names fail closed
  when the offered-tool index is built. Deferred MCP activation reserves the
  same canonical, alias, and generated call-name namespace so conflicts are
  rejected before a later model step.
- Proof anchors: `tests/test_tool_aliases.py`, the provider pseudo-tool-call
  tests in `tests/test_thinking.py`, and an ACP prompt regression that builds
  the complete offered-tool index. `JsonlQueryTool` explicitly does not inherit
  the distinct `read_file` compatibility name from its implementation base.
- Runtime boundary: source tests do not prove packaged OfficeV3 adoption until
  the runtime is rebuilt, installed, restarted, and exercised in a fresh task.
- Rollback: remove the built-in alias declarations and wrapper forwarding while
  retaining canonical names. No configuration or persistent-data rollback is
  required.

### 2026-08-20 — bounded structural candidates for missing filesystem paths

- Change: implementation `46f8f73`, building on broad-Home-search guard
  `0df1dec`; no merge or release reference exists yet.
- Durable tool contract: when `search_files` cannot find a requested path, it
  may return `raw_output.code=PATH_NOT_FOUND` with up to three existing
  candidates derived from a case-insensitive match against an immediate Home
  child. Relative paths and unresolved absolute paths beneath an active root
  use the same bounded structural rule; fuzzy aliases and recursive Home
  searches remain out of scope.
- Security boundary: Home candidates are discovered only when the current
  permission policy already allows reading Home; restricted sessions receive
  an empty candidate list without Home enumeration or existence probes. The
  tool does not retry, execute, or authorize candidates. The model must select
  and explicitly retry a specific absolute path, after which the existing
  `PermissionEngine` remains final authority. ACP-listed roots are
  pre-authorized roots rather than an exhaustive declaration of every path
  that may be requested.
- Compatibility: successful searches and file-only result enumeration are
  unchanged. Missing-path failures gain structured diagnostic data and a
  retry hint. There is no configuration or data migration.
- Proof anchors: `tests/test_tools.py`, `tests/test_permission_negotiation.py`,
  `tests/test_system_prompt_contract.py`, `tests/test_session_integration.py`,
  and the ACP file-access-context tests. Source probes used both configured
  SenseNova models; packaged runtime rebuild/install/restart remains separate.
- Rollback: remove the candidate helper and missing-path augmentation, and
  restore the prior prompt wording. No persistent data rollback is required.

### 2026-08-19 — flattened sub-agent contract with derived policy

- Change: implementation on `codex/simplify-subagent-contract`; no merge or
  release reference exists yet.
- Public contract: callers pass flat `task`, `title`, `required_tools`, `skills`,
  `files`, `write_scope`, and `budget` fields. The former nested `execution`,
  `capabilities`, `inputs`, and `constraints` objects are rejected rather than
  selecting a legacy or weaker execution mode.
- Security boundary: omitted tools resolve only to available trusted local
  readers. Explicit tools still pass runtime capability classification;
  `bash` additionally requires a parent-session permission negotiator and each
  delegated command requires one-shot approval. Other process tools, external side
  effects, and unknown MCP tools fail closed. Path-based write tools require a
  non-empty scope enforced by a wrapper before the live parent tool runs.
  Parent `PermissionEngine` checks remain final authority.
- Batch behavior: `files` remains neutral task input. It infers the existing
  completeness-checked local batch path only when `read_file` is the sole
  resolved tool; additional tools keep the general loop. File-count, per-file,
  aggregate, cancellation, and synthesis-timeout boundaries remain intact.
- Compatibility: this is a breaking model-facing schema migration. Existing
  hosts normally render generic tool arguments/results and require no protocol
  change, but packaged prompts/runtimes must be rebuilt and validated before
  desktop adoption.
- Proof anchors: `tests/test_sub_agent_capabilities.py`,
  `tests/test_sub_agent_tool.py`, config/system-prompt contract tests, ACP/Core
  tests, and the repository preflight.
- Rollback: revert the eventual implementation commit and rebuild the previous
  packaged runtime; no data migration is required.

### 2026-08-20 — workflow owner precedence for third-party Skills

- Change: implementation on `codex/fix-workflow-ownership`; no merge or release
  reference exists yet.
- Durable contract: explicit third-party Skills select the generic external
  lifecycle and persist a runtime-owned session record before execution. New
  ACP handles resume that owner before any filesystem heuristic.
- Safety boundary: Skill files and same-named artifacts cannot select executable
  workflow adapters. Controlled legacy recovery accepts only canonical,
  structurally compatible outline/deck files; foreign nested schemas are logged
  and ignored.
- Artifact-root boundary: registered controlled checkpoints may use nested roots,
  but emitted scaffold/validate/patch/finalize commands carry absolute paths so
  `BOX_AGENT_OUTPUT_DIR` cannot redirect them.
- Compatibility: ownerless legacy controlled sessions retain a narrow canonical
  fallback. Existing third-party Skills require no metadata change and continue
  under `external_skill`.
- Proof anchors: workflow-owner/checkpoint store tests, ACP cross-session Skill
  tests, foreign-deck recovery tests, and controlled checkpoint command tests.
- Runtime boundary: source verification does not prove OfficeV3 adoption until
  the runtime is rebuilt, installed, restarted, and replayed with a fresh task.

### 2026-08-21 — configurable runtime operational limits

- Change: implementation on `feat/configurable-runtime-limits`; no merge or
  release reference exists yet.
- Configuration surface: previously hardcoded operational values become
  config/env. The stale timeout and built-in SenseNova detection keep their
  historical defaults; the generic image clamp and tool-registration gate are
  intentional default behavior changes described below:
  - `agent.provider_stale_seconds` (default 180) plus
    `BOX_AGENT_PROVIDER_STALE_SECONDS`, threaded through
    `Agent` → `run_agent_loop` → `_stream_with_activity` and into sub-agents.
    Non-positive, non-finite (`inf`/`nan`), or unparseable overrides are ignored
    so the stale guard cannot be silently disabled.
  - `image_generation.max_dimension` (default 1024) plus `BOX_AGENT_IMAGE_MAX_DIM`
    (`0` disables).
  - `BOX_AGENT_SENSENOVA_MODEL_PREFIXES` is an operator-only additive override
    for model families whose thinking and pseudo-tool-call wire contract matches
    SenseNova. Built-ins are always kept; extra prefixes require an explicit
    family boundary suffix to avoid broad accidental matches.
- Compatibility default change: generic/custom OpenAI-compatible image endpoints
  now clamp an explicit oversized `size` to the configured longest edge (default
  1024) to avoid 504s. OpenAI, Doubao/Seedream, and host-aligned `/images/gen`
  endpoints keep their own size rules and are not clamped.
- Registration change: `generate_image` is no longer registered when no image
  endpoint is configured (via config or env); an unconfigured tool could only
  fail on every call.
- Proof anchors: `tests/test_image_generation_tool.py`,
  `tests/test_llm_activity.py`, `tests/test_openai_client_sensenova.py`,
  `tests/test_sub_agent_tool.py`.
- Rollback: revert the implementation commit; unset the new env vars / config
  keys to restore prior values. Only the generic image clamp and the
  `generate_image` gating change any default behavior.
- Runtime boundary: source tests and Python builds do not prove OfficeV3
  adoption. The packaged runtime must be rebuilt, installed, restarted, and
  exercised in a fresh task before claiming desktop delivery.

## Recent material changes on `main`

### 2026-08-17 — transactional write safety follow-up (PR #37)

- Change: [PR #37, `fix(tools): harden transactional write safety`](https://github.com/Raccoon-Office/Box-Agent/pull/37),
  merge `6f2fc61`, implementation `5807233`.
- Durable contract: an identical committed final chunk may be replayed during
  the active turn only when its chunk hash and the current target-file digest
  still match. Conflicting retries and targets changed after commit fail.
- Safety boundary: the complete assembled UTF-8 body is checked before
  `os.replace` for model-history placeholders and PPTX self-check bypasses,
  including patterns split across chunks. Transactions are bounded to 10 MiB
  and 2,048 chunks.
- Compatibility and residual risk: receipts are process-local and cleared with
  the turn; a new chunk zero replaces the old receipt. Restored bounds may
  reject writes that briefly relied on the unbounded PR #34 behavior. Packaged
  OfficeV3 behavior still requires rebuild/install/restart/live-task proof.
- Proof anchors: `tests/test_file_tool_size_guard.py`, `tests/test_tools.py`,
  `tests/test_data_dashboard_fragments.py`, Core/stream retry tests, and PPTX
  guard tests. The PR reported 290 focused tests passing and one unrelated
  full-suite failure.
- Rollback recorded by the PR: revert `5807233`.

### 2026-08-17 — preserve tool-call arguments in normal history (PR #35)

- Change: [PR #35, `fix(context): preserve tool call arguments in history`](https://github.com/Raccoon-Office/Box-Agent/pull/35),
  merge `d5d151f`, implementation `c1987d8`.
- Durable contract: tool-call arguments remain exact while their containing
  turn is present in normal history. They may disappear only when Layer 2
  replaces that whole history region with a conversation summary.
- Unchanged boundaries: tool-result compaction, micro-compaction of old
  tool-role results, whole-history summarization, placeholder detection, and
  provider/ACP prompt markers were not redesigned.
- Compatibility and residual risk: later turns can inspect exact prior writes
  and edits, at the cost of higher context usage for large argument histories.
  Review token-limit and provider behavior when changing this path.
- Design/proof anchors: [Context compression](../CONTEXT_COMPRESSION.md),
  `box_agent/core.py`, `tests/test_core.py`, file/PPTX artifact tests, and
  stream/length retry tests. The PR reported 165 focused tests passing.
- Rollback recorded by the PR: revert `c1987d8`.

### 2026-08-17 — unified transactional `write_file` protocol (PR #34)

- Change: [PR #34, `feat(tools): replace staged writes with transactional write_file chunks`](https://github.com/Raccoon-Office/Box-Agent/pull/34),
  merge `aed8329`, implementation `15367c6`.
- Durable contract: small files use `write_file(path, content)`; large UTF-8
  files use ordered calls on the same path, starting with
  `chunk_index=0, final=false` and committing only on the final chunk. The
  destination remains unchanged while a transaction is incomplete.
- Migration: callers and Skills must not use the former
  `staged_file_write begin/append/commit` protocol. Incomplete transactions are
  discarded at turn cleanup; append/edit operations remain separate tools.
- Historical caution: review of PR #34 identified missing final-chunk replay
  safety and missing whole-body PPTX bypass validation. PR #37 supplies the
  current safety contract and restored size/chunk limits. Do not approve code
  that merely recreates the original PR #34 behavior.
- Proof anchors: `box_agent/tools/file_tools.py`, the file-delivery prompt,
  Data Dashboard/PPTX Skills, `tests/test_tools.py`, size-guard tests, and
  retry/cleanup tests.
- Rollback recorded by the PR: revert `15367c6`; on current main, assess PR #37
  at the same time rather than reverting only one half of the contract.

### 2026-08-17 — validate tool arguments before execution (PR #33)

- Change: [PR #33, `feat(tools): validate arguments before tool execution`](https://github.com/Raccoon-Office/Box-Agent/pull/33),
  merge `9922ef0`, final hardening commit `204bd77`.
- Durable contract: runtime paths call `Tool.invoke(arguments)`, validate the
  tool's JSON Schema and then the argument instance immediately before
  execution, and do not call `execute()` for invalid input.
- Failure contract: invalid arguments return structured
  `INVALID_TOOL_ARGUMENTS`; malformed schemas fail closed as
  `INVALID_TOOL_SCHEMA`. Diagnostics redact schema/argument values that could
  expose secrets. Event-emitting context and the SubAgent
  `INVALID_DELEGATION_SPEC` contract are preserved.
- Compatibility and residual risk: valid calls retain their `execute()`
  behavior; previously tolerated invalid calls now fail earlier. Schema
  quarantine at registration time and validator caching remain out of scope.
- Design/proof anchors: [Development guide](../DEVELOPMENT_GUIDE.md),
  `box_agent/tools/base.py`, `box_agent/tools/schema_validation.py`,
  `tests/test_tool_schema_validation.py`, and Core/MCP/Hook/SubAgent/CLI tests.
- Rollback: revert the PR's invocation/validation commits if an established
  valid schema is proven incompatible; retain value redaction in any repair.

### 2026-08-17 — deferred MCP catalog and session exposure (PR #31)

- Change: [PR #31, `Feat/mcp deferred tool search`](https://github.com/Raccoon-Office/Box-Agent/pull/31),
  merge `f7acf5b` with hardening commits on the feature branch.
- Durable contract: `tools.mcp.deferred_loading_enabled` defaults to `true`.
  Connected ordinary MCP tools live in a process catalog but their schemas are
  hidden until `tool_search` activates selected hits for the current session.
  `alwaysLoad` tools remain eager.
- Safety/consistency boundary: protected-name collisions, duplicate
  model-facing names, catalog loading, hot-reload generations, and a changed
  execution target must fail closed or require a new search. Child agents may
  inherit only currently visible real tools.
- Compatibility and migration: setting `deferred_loading_enabled: false`
  restores legacy eager exposure. Existing servers without `alwaysLoad` become
  deferred; no secret or persistent-data migration is required.
- Proof anchors: `box_agent/tools/mcp_tool_catalog.py`,
  `box_agent/tools/mcp_tool_search.py`, MCP loader/config wiring,
  `tests/test_mcp_tool_search.py`, `tests/test_mcp.py`, ACP/CLI/SubAgent tests.
  The PR explicitly left real provider/MCP and packaged-runtime E2E to the
  release environment.
- Rollback recorded by the PR: disable deferred loading or revert the feature
  and hardening commits together.

### 2026-08-14 — runtime routing and presentation reliability (PR #30)

- Change: [PR #30, `fix(runtime): stabilize model routing and presentation workflows`](https://github.com/Raccoon-Office/Box-Agent/pull/30),
  merge `dda0c5b`, implementation `4f06d75`.
- Durable contract: automatic child-model routing accepts only a host-provided
  allowlist; manual sessions continue to inherit their bound model. ACP stream
  extraction and controlled-presentation research, repair, checkpoint, and
  routing behavior stay behind shared/workflow contracts rather than host-only
  copies.
- Packaging impact: source/package version moved to `0.8.87` and OpenAI was
  pinned to `2.8.0`. The PR did not rebuild, install, or probe an OfficeV3
  packaged runtime, so source success is not release proof.
- Design/proof anchors: [Layered architecture](../ARCHITECTURE.md),
  [controlled PPTX architecture](../PPTX_CONTROLLED_HTML_ARCHITECTURE.md),
  `box_agent/llm/model_routing.py`, presentation workflows, ACP/Core/SubAgent
  tests, build-runtime tests, version surfaces, and `uv.lock`.
- Rollback recorded by the PR: revert `4f06d75`; assess config/version/lock and
  packaged-runtime compatibility together.

### Other target-branch changes after or adjacent to those PRs

- `a9d1671` (2026-08-18) further hardened research execution boundaries across
  Core, Jupyter, SubAgent capabilities, MCP search, research Skills, and
  controlled-presentation workflows. It has no detailed commit-body TPR, so a
  reviewer touching those paths must inspect its source/tests directly rather
  than inheriting PR #30 or #31 proof.
- `3610807` (2026-08-18) requires feature branches to rebase onto the latest
  base `main` before a PR is opened or updated. Merging `main` into the feature
  branch is disallowed; rewriting a published branch requires explicit
  authority and `--force-with-lease`, never `--force`.
- `34ff2d3` (2026-08-17) changed Todo creation/progress behavior in the shared
  loop. Reviews touching Todo or progress events must include both
  `tests/test_todo_tool.py` and applicable Core/host rendering coverage.
- [PR #29](https://github.com/Raccoon-Office/Box-Agent/pull/29) changed browser
  intent routing, the Browser Skill, MCP configuration guidance, environment
  context, and the built-in Skill manifest, but its PR body contains an empty
  TPR template. Do not treat that page as sufficient historical proof; inspect
  merge `94ea22f`, current source, manifest, and focused browser/MCP/env tests.

## Long-lived release and compatibility history

- [Release state](../RELEASE_STATE.md): published versions, artifact hashes,
  shipped behavior, runtime platforms, and known release gaps.
- [Third-party API compatibility](../THIRD_PARTY_API_COMPATIBILITY.md):
  Anthropic/OpenAI protocol selection and malformed SSE ordering diagnostics.
- [ACP integration version table](../INTEGRATION.md#版本与变更): protocol
  introduction points. Each linked protocol document owns its detailed
  compatibility and migration rules.
- [Design index](../design/README.md): active design and ownership routing for
  the subsystem affected by a historical change.

## Keeping this index current

Add or update an entry when a change alters a public or host protocol, stable
kernel/tool contract, security boundary, compatibility default, migration,
release artifact, rollback procedure, cross-repository dependency, or packaged
runtime expectation. Include the change/merge reference, durable effect,
compatibility or migration impact, proof anchors, residual gap, and rollback.

Keep the quick-routing table aligned with the detailed history. Add or revise a
row when a new entry changes the current effective decision or creates a
superseding, hardening, rollback, or read-together relationship. Prefer stable,
searchable path, module, protocol, and configuration names, while keeping the
summary useful to a human reader.

Do not copy every commit, paste generated release notes, or claim that a PR's
tests passed for a later Head. Retire obsolete entries only after their
compatibility and rollback value has ended; otherwise mark what superseded
them.
