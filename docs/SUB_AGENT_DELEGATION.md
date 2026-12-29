# Sub-agent delegation

Use `sub_agent` for one independently verifiable task. The child has its own message history and inherits the parent session's permissions and execution limits. The parent assigns distinct output paths, combines results and verifies the deliverable.

## Request

New sessions discover `sub_agent` with `tool_search` using `{"tool_names":["sub_agent"]}`, then use `call_tool(name="sub_agent", arguments={...})`. Restored sessions retain their original protocol. V2 uses the returned `tool_ref` and `arguments_json`. V1 calls the tool directly.

| Field | Type | Meaning |
| --- | --- | --- |
| `task` | Required nonempty string | Include the goal, necessary context, input and output paths, and acceptance criteria. |
| `run_in_background` | Boolean, default `false` | Wait for the result by default. Set to `true` to receive a `job_id` immediately and an automatic completion notice. |

For example, delegate a document comparison while checking references.

```json
{
  "task": "Compare the APIs in docs/a.md and docs/b.md. Write changes with line numbers to review/api.md and return items that need human review.",
  "run_in_background": true
}
```

The child reads the files as needed. Use `job_output` to retrieve results, `job_list` to inspect jobs and `job_kill` to stop a job. Foreground children can run in parallel. The host asks for billing consent one request at a time and pauses the batch timeout during approval. A child moved to the background cannot start new billing prompts. See [background jobs](design/async-background-jobs-cn.md).

## Permissions and isolation

Delegation is limited to one level. The parent at depth 0 can start multiple children at depth 1. Children, including sessions restored through the SDK or ACP, have no `sub_agent` or `plugin_delegate` tool. The runtime uses the higher of the active depth and the log's `delegationDepth`. A direct attempt to start a second level returns `SUB_AGENT_DEPTH_LIMIT` and leaves other tools available.

- Each call uses the session's currently available, delegable tools. Child calls use the parent’s before- and after-tool hooks and the existing permission checks. The parent handles approval. A grant retries the operation. A denial returns an error to the child so it can continue other work.
- Children use the session's `list_skills` and `get_skill` when available. Identity and access restrictions still apply. Parent chat history and loaded Skill bodies stay with the parent.
- The parent's todo list and goal stay private. A separately restored child session uses its own state.
- Each child has its own job registry and uses the same `job_list`, `job_output` and `job_kill` tools. For example, a child can use `job_output` to read more than 2 KiB from its background Bash command. The parent and siblings cannot see or stop that command.
- Children cannot drive the user's browser or desktop or access arbitrary MCP tools. Managed browser operations require isolation and exclude file uploads.
- Python variables and managed browser contexts are isolated and cleaned up per child. The Python environment and workspace files are shared. If a separate process kernel is unavailable, `execute_code` returns `ISOLATED_KERNEL_UNAVAILABLE`. Set `BOX_AGENT_SANDBOX_PYTHON` to a suitable interpreter.
- Give concurrent children different paths such as `review/api.md` and `review/tests.md`. Paths in task instructions coordinate work. Session permissions govern access.
- Each child must use `read_file` before changing an existing file. If two children read `report.md` and one updates it, the other gets `FS_STALE_VERSION` from `write_file`, `edit_file`, `append_file` or `apply_patch`. It can reread and reconcile the changes while other work continues. Bash and Python scripts must coordinate their own writes.

## Budgets and results

CLI and ACP runs have no aggregate step or direct tool-call cap by default. Each child independently applies the parent's explicit SDK `max_steps` and `max_tool_calls`. Per-tool limits still apply.

All foreground, background and parallel children in a turn share `tool_limits.general.max_delegated_tool_calls`, default **512 actual tool executions**. After two children use 300 and 212 executions, the next delegated execution is rejected. The parent retains its own calls for verification. A permission challenge releases the reservation. The approved execution counts once. Failure or cancellation after entry still counts.

Manual routing keeps the parent model. Automatic routing selects from the host's allowed models. The actual child model determines its context budget, optionally capped by `sub_agent_token_limit`.

When a child exhausts its total tool quota, shared delegation quota or explicit step budget, its handoff request omits tools and requests thinking off. Clients supporting per-request output limits receive a cap of 32,768 tokens or their lower configured limit. In the reserved batch window, a child with prior tool activity can attempt one short summary within the existing deadline. An individual tool limit does not restrict other tools.

If a child finishes with another text-only tool invocation after a correction, the parent receives an incomplete handoff with the available text. Arguments printed in the reply are never executed.

If a handoff hits the output limit or the stream ends early, the parent receives the available public text as incomplete work. For answers over 2,000 characters, use tool result storage or background paging to read the full text. A hard timeout can preserve only a bounded excerpt.

A handoff may include up to five public notes supplied by the child (`checkpoints`) and an incomplete answer excerpt (`partial_answer`). Verify both before use. Neither indicates success. If the child provided no public findings, only files or a failure reason may be available.

Children use the standard Agent loop and their own Session Log. Results include tool counts, routing and the stop reason when available. Errors, interruptions and cancellation preserve partial output. On `SUB_AGENT_WRAPUP` or `SUB_AGENT_TIMEOUT`, check saved files and confirm that prior work has stopped before assigning the remainder. [Host progress](integration/host-progress-events.md) uses a 50-character task preview for the title.

## Migration

Undeclared arguments return `INVALID_TOOL_ARGUMENTS`. Remove `title`, `files`, `skills`, `required_tools`, `write_scope`, `budget`, `work_items` and `resume_from`. Put necessary details in `task`. Multi-file tasks use the standard loop. Remove obsolete `tool_limits.sub_agent` and `sub_agent_batch_synthesis_timeout_seconds` settings.

A local plugin registering a valid progress channel makes `plugin_delegate` available for that turn unless an existing tool or alias already uses that name. Migrate channel-specific calls from `sub_agent` to the [plugin delegation protocol](integration/mcp-apps.md#turn-scoped-background-delegation). Ordinary delegation always uses the two fields above.
