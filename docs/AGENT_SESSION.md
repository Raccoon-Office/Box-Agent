# Agent Session and Plugin Lifecycle

`AgentSession.open(config=...)` is the managed entry point used by ACP and CLI.
It retains the caller's Config, prepares configured capabilities once, creates
the Agent, and owns session cleanup. Each `run_events()` creates a fresh run
activation from that session's existing runtime. `SessionLog` remains the only
durable session-state source.

## Creation and execution

```mermaid
flowchart TB
    subgraph HOST["Host adapters"]
        ACP["ACP Server<br/>protocol, models, permissions, notifications"]
        CLI["CLI<br/>config/probing, commands, rendering"]
        INPUT["Config + SessionOptions + HostBindings<br/>normalized inputs and borrowed capabilities"]
        ACP -->|"newSession"| INPUT
        CLI -->|"startup"| INPUT
    end
    RUNTIME["Reusable PluginRuntime + PluginHost<br/>static catalog / validation / dependency ordering / scoped activation<br/>ACP application-owned; CLI private by default"]
    subgraph CREATE["Once per session"]
        OPEN["AgentSession.open / SessionState.open"]
        CONTEXT["SessionContext<br/>same Config reference"]
        PREP["PluginRuntime.open_session<br/>activate Process / Session scopes, then prepare"]
        ASSEMBLY["Session plugins → session_assembly<br/>model → memory → tools/Skills/MCP → prompt → hooks"]
        FACTORY["Internal create → AgentService<br/>construct Agent and restore Skill facts; finish_session binds catalog/grants"]
        SESSION["AgentSession<br/>Config, Agent, PluginSession, live state<br/>ACP subclass: SessionState; state view: AgentRunHandle"]
        INPUT --> OPEN --> CONTEXT --> PREP --> ASSEMBLY --> FACTORY --> SESSION
    end
    subgraph RUN["Each run"]
        OPTIONS["Session.run_events / build_run_options<br/>defaults + session state + explicit overrides"]
        CONTEXT_RUN["RunContext<br/>SessionContext + current Agent + final options"]
        BIND["PluginSession.open_run → run.services<br/>reuse Host/session instances, activate fresh Run scope"]
        SERVICES["ActivatedRegistry → KernelServices<br/>fresh bundle and HookManager"]
        SESSION --> OPTIONS --> CONTEXT_RUN --> BIND --> SERVICES
    end
    subgraph EXEC["Execution and output"]
        AGENT["Existing Agent.run_events"]
        BRIDGE["runtime → core compatibility facade"]
        COMPOSE["composition<br/>validate/forward services and close kernel event stream"]
        KERNEL["AgentLoopKernel"]
        EVENTS["AgentEvent → Agent / Session → host consumer"]
        LEGACY["Legacy direct Agent / synchronous create<br/>unmanaged runs retain a fresh default Host"]
        SERVICES --> AGENT --> BRIDGE --> COMPOSE --> KERNEL --> EVENTS
        LEGACY -.-> AGENT
    end
    RUNTIME -.->|"same Host"| PREP
    RUNTIME -.->|"same Host"| BIND
    ACP -->|"later prompts"| OPTIONS
    CLI -->|"tasks / turns / continuations"| OPTIONS
```

The arrows show lifecycle and call flow. The kernel does not import the session,
Config, PluginHost, or adapters. It receives resolved values and services.
Managed composition does not create a second default Host or dispose resources
owned by the session. It still owns closing the kernel event stream.

## Inputs and configuration timing

| Input | Meaning |
| --- | --- |
| `Config` | Existing configuration object, retained by reference through SessionContext and RunContext |
| `SessionOptions` | Stable workspace cwd, execution/session mode, utility flag, permission policy and session state |
| `HostBindings` | Borrowed model clients, application tool catalog, SkillLoader, memory, hooks, SessionLog, discovery tasks and host callbacks |
| Skill Engine | Optional `skill_runtime` is forwarded to Agent; otherwise its loader is resolved from the final prepared Skill tools. |
| `PluginRuntime` | Optional application-owned runtime shared across sessions; `open` creates a private runtime when omitted |

Constructor settings keep their existing read timing. Step limits, tool limits,
context budget and retry settings resolve when the Agent is constructed.
Existing turn policy continues to read the same Config at turn time. Model
switches and explicit run overrides resolve before the run service bundle is
built. Replacing an adapter's default Config affects future sessions only.
This is not a hot-reload API.

`session_assembly.py` calls the existing capability producers, retaining
ACP/CLI prompt segment ordering, raw tool schemas and ordering, Skill selection
and restoration, memory gates, utility suppression, and deferred MCP timing.
The static initializer list always exists; existing Config gates inside those
initializers decide which resources to prepare. There is no new `plugins`
configuration key or plugin-directory scanning.

## Scope and ownership

| Scope | Ownership and disposal |
| --- | --- |
| Process | One PluginRuntime/Host and explicit process plugins. Process factories receive application context (currently `None`), never a session Config. ACP's existing model pool and discovery resources remain borrowed host capabilities. |
| Session | Config-dependent built-in resources, prompt, tools and Skill state. Created once, isolated by session key, reused across turns. Only resources created by assembly are registered for cleanup. |
| Run | Fresh RunContext, HookManager and KernelServices bound to current options. Activation ends on completion, error, cancellation or early stream closure. |

Descriptors accept either the original no-argument `factory` or
`context_factory(PluginFactoryContext)`. The latter receives its exact scope
context and a read-only mapping of declared dependency IDs to instances.
Dependencies cannot reference a shorter-lived scope. Validation and dependency
ordering precede activation; asynchronous preparation runs outside Host
lifecycle reservations.

Closing a session stops its active run before releasing session resources.
Closing a shared runtime waits for in-flight initialization, closes all sessions,
then closes process resources. Initialization failures roll back; callbacks
interrupted by cancellation remain available for a subsequent `aclose()`.
Ordinary disposer failures are terminal, following PluginHost's existing
semantics. The primary execution error is preserved when cleanup also fails.
Duplicate active session keys and overlapping runs are rejected.

Borrowed clients, catalogs, discovery tasks and SessionLog are closed by their
existing owners. `LLMClient.aclose()` closes its SDK transport; `for_model()`
views sharing that transport must not close it independently.

`AgentSession.create(skill_runtime=...)` forwards the supplied instance to Agent;
it does not create a second set of Skill read or recovery records. The similarly
named `skill_runtime_context` describes the Python/Node execution environment.
CLI and ACP share the session's explicit Skill allowance set with directory and
reading tools. Legacy `preloaded_*` fields describe actual delivery, not selection,
current body visibility, or permission. The final run composition binds Context
to the session's SkillRuntime and SessionLog while preserving managed capabilities.

### Shell and managed runtime guidance

Session prompt assembly reports the shell selected by the registered `bash` tool
when it is a built-in BashTool. Directory commands must use that shell's syntax,
including on Windows where the tool may select Bash or PowerShell. When managed
Python is ready, invoke it from Bash as `"$BOX_AGENT_PYTHON"` or from PowerShell
as `& "$env:BOX_AGENT_PYTHON"`; do not assume bare `python` or `python3` resolves
to the managed interpreter. If the environment tool returns a refreshed `shell`,
use its latest syntax and Python invocation for subsequent calls. The `bash`
command parameter schema remains valid across a shell refresh.

## Managed Python use

```python
from contextlib import aclosing

from box_agent.agent_session import AgentSession
from box_agent.session_context import SessionOptions

session = await AgentSession.open(
    config=config,
    options=SessionOptions(workspace_dir=workspace),
)
try:
    session.agent.add_user_message(user_text)
    async with aclosing(session.run_events()) as events:
        async for event in events:
            await render(event)
finally:
    await session.aclose()
```

Pass `runtime=shared_runtime` to reuse one Host across multiple sessions, and
close that runtime at application shutdown. Pass `HostBindings` to borrow
already-probed models or other host-owned capabilities. A binding containing
both `tools` and `system_prompt` opts into the prepared-resource contract.

`AgentSession.create(config=..., llm_client=..., system_prompt=..., tools=...)`
remains synchronous and backward compatible. It constructs a session from
prepared resources without managed plugin ownership. Direct `Agent`,
`AgentSession(agent=...)` and `SessionState(agent=...)` remain supported.
Their runs retain the default per-run Host path. Use `session.run_events()`
to run a managed session; direct calls to its Agent bypass managed run ownership.

`AgentRunHandle` remains a view of the same session state. `build_run_options`
binds cancellation, injection and summary/extraction references before explicit
overrides. Managed sessions populate the internal `kernel_services` field;
adapters should not supply it themselves.

New protocol-neutral runs are available through `AgentService.start(RunRequest,
session=...)`. The returned `AgentRunHandle` starts the compatible session run,
exposes ordered `EventEnvelope` values from `events()`, accepts `cancel`,
`pause`, `resume`, `inject_message`, and `permission_response` commands through
`send()`, and returns one aggregated `RunResult` from `result()`. `pause` takes
effect at the next kernel checkpoint; a `PermissionBroker` correlates
`PermissionRequestEvent.request_id` with `permission_response`. `AgentSession.run_events()` remains the compatibility
stream for existing adapters during migration.

For a continuation over messages that an adapter has already staged, set
`RunRequest.user_message` to `None`; the service reuses the current Session
history without appending another user message.

The Python SDK exposes the same boundary through `AgentClient(session)`. Use
`await client.run(request)` for a non-rendering run, or
`await client.start(request)` when the caller needs the handle's event stream
and control methods. The SDK does not own Session construction or cleanup.

`start()` rejects closed or busy sessions before adding a message or replacing
the active handle, including when the previous runner has not started yet.
Commands sent to a completed or superseded handle raise `RuntimeError`; they
cannot cancel or inject into another run. A new top-level turn clears the previous
run's cancellation flag; cancellation of an enclosing ACP prompt is preserved.
Closing a handle settles its runner, preserving asyncio
cancellation while making the cancelled `RunResult` available.

Create a new `PermissionBroker` for each run. The service binds it to that run
and the Session's existing `GrantStore`. Responses accept `approved: bool` or
`option_id` (`approve`, `approve_session`, `reject`, `deny`, `denied`); unknown,
conflicting, or unoffered options raise `ValueError`. Filesystem approvals grant
only the requested directory (the parent for a file target). A new user message
clears prompt grants, while session grants survive; continuations with
`user_message=None` retain prompt grants. Without a grant store, the broker can
only approve one-shot safety requests. ACP retains its permission reverse RPC
and uses the same grant application logic; the new broker does not replace
that transport.

CLI trace turn IDs identify the user turn, while each continuation has its own
run ID. ACP binds trace context before starting the producer task, so internal
LLM and tool records remain associated with the host turn.

## Adapter boundaries

ACP retains request parsing, workspace/model binding, permission reverse RPC,
task registration, initial goals, turn orchestration and event rendering.
`SessionState` inherits the common session and extends it with ACP metadata.
Rebinding closes the old session after workspace validation; failed restoration
releases the unpublished session. Server shutdown closes sessions, background
tasks, owned models and tool runtime resources.

If a Run activation fails and its rollback is interrupted, PluginHost retains
the unfinished Run resources under that session key, including resources that
failed runtime Port validation. The session cannot activate another Run until
cleanup finishes. Closing it retries those Run resources before releasing its
Session dependencies; a second interruption leaves the session retryable and
does not affect other sessions or Process resources.

CLI retains configuration setup/probing, terminal input, commands and rendering.
One managed session serves task mode, interactive turns and goal continuations.
`/clear` and `/clear_all` reuse that session. The CLI closes its session and every
model client it created, including probe/reconfiguration clients, on exit.

### Durable CLI sessions

CLI invocations create a SessionLog and print its logical ID. Pass
`--session-id <id>` or `--resume <id>` to reopen it in the same workspace. The
Agent, run options and diagnostic trace share that ID. A workspace mismatch is
rejected, and a failed opening releases the log writer lock. The CLI closes its
borrowed log after managed session cleanup, including failed startup paths.

```bash
box-agent --session-id report-work --task "Inspect the report inputs"
box-agent --resume report-work --task "Continue from the saved history"
box-agent goal status --session-id report-work
box-agent goal progress "Inputs checked" --session-id report-work
```

#### Decisions in task mode

`--task` runs unattended, so no host renders `request_user_decision` cards or
runs their countdown. The CLI sets `SessionOptions.auto_resolve_decisions`, and
a decision whose timeout default the tool policy already allows is submitted
immediately: the model receives a `[HOST_USER_DECISION_RESPONSE]` with
`trigger: "timeout"` and continues in the same turn. The policy allows this only
when the call supplies a default option and a 10–120 second timeout, declares
`risk_level: "low"`, `reversible: true` and `preserves_user_intent: true`, and
the `decision_kind` is not sensitive (for example `publish`, `payment`,
`permission` or `delete`). For instance, the presentation skill's mode and
outline cards proceed with their recommended option.

A decision without an allowed default that still declares `risk_level` `low`
or `medium` and `reversible: true` does not stop the run either: the tool
returns `status: "model_decides"` and tells the model to pick the option that
best preserves the user's explicit request, continue in the same turn, and name
the choice in its reply and as a known limitation of its execution result.
Omitting those declarations is the contract for "a person must answer" (for
example an outline the user asked to confirm personally), so such a decision,
a sensitive `decision_kind`, a high risk or an irreversible choice still waits.

Such a waiting decision, and `request_user_input`, end the run. The CLI then
prints the resume command on stderr, and `--json` reports
`runStatus: "waiting_for_user"`; the exit code stays 0. Answer by resuming the
session with the reply as the next task:

```bash
box-agent --resume report-work --task "design"
```

ACP and the Python SDK leave `auto_resolve_decisions` off; their hosts render
the card and own the countdown.

#### Task status and exit code

`RunResult.execution_result` holds the last `report_execution_result` the model
submitted and the tool accepted in that run (its `raw_output`), or `None`. A
rejected report (for example `completed` without evidence) never counts. It is
the model's own verdict; `status` only says how the run ended. `partial` means
the requested deliverables exist but named quality defects remain after repair
(a usable draft); `blocked` means the work could not continue without something
outside the agent's control (environment, permission, data, a required output).
ACP sends `partial` only to hosts that declare
`session/new._meta.hostCapabilities.executionResultPartial: 1` (the response
advertises `_meta.capabilities.executionResultPartialVersions: [1]`). For other
hosts the same receipt goes out as `outcome: "blocked"` with `partial: true`, so
an older host still reads its changes, checks and known limitations.

The tool accepts `outcome` and `summary` plus only the fields relevant to the
outcome. For `completed`, include changes, passed checks and criterion evaluations
with observed evidence. For `partial`, include changes and known limitations.
For `needs_input`, include questions. Omitted arrays are sent as empty arrays.
A missing change kind defaults to `other`. If a check's name already describes
the check, its summary can be omitted and the host receives that name as its
summary. The v1 result format and existing full inputs remain valid.

After two rejected `completed` submissions, the agent can try completion again
when the user adds input or another tool succeeds. Direct and deferred calls
share this limit. A valid `partial`, `blocked` or `needs_input` can still replace
an earlier completion if a later check fails. The engine skips an identical
resubmission of the last accepted receipt or an unchanged request that failed
twice. A correction with new arguments can still report an incomplete outcome.
Reopening completion does not clear any unresolved required checks.

CLI `--task --json` combines both, and the self-report can only downgrade:

| Situation | `runStatus` | `completed` | Exit code |
|---|---|---|---|
| Execution error | `error` | false | 1 |
| Waiting for a user answer | `waiting_for_user` | false | 0 |
| Model reported `partial` / `blocked` / `needs_input` | same as reported | false | 0 |
| Otherwise (reported `completed`, or no report) | `completed` | true | 0 |

The last report across goal-autopilot continuations wins. `--json` adds
`executionResult` with its `outcome`, `summary`, `knownLimitations` and
`questions` (or `null`), and stderr names the reported status and summary.
Only an execution error exits non-zero, so a caller's `set -e`, `&&` or CI
step keeps going with whatever was delivered; read `runStatus` / `completed`
to tell an unfinished task apart. ACP keeps its existing `_meta.runStatus`; hosts read the same report from the
tool's `rawOutput`.

`SessionLog.open_or_create(..., prepare_resume=False)` lets shared session
preparation validate current Skill sources before repairing interrupted calls.
`SessionOptions.resume_session_log` enables this ordering. CLI restores strictly;
ACP retains its existing partial restoration policy for optional Skill state.

The main Agent and sub-agents persist committed responses as `assistant/message`
and deliver text and thinking updates through the live event stream. New runs
omit `assistant/chunk` records. Existing version 1 records of this type remain
readable as raw events and are skipped when reconstructing message history.

An interrupted partial response can carry `data.responseIncomplete: true`
on its `assistant/message` event. The original text, thinking and usage stay in
the log. When only unfinished thinking remains, the next model request and
its input estimate omit that fragment. Older logs can identify it through
the adjacent runtime connection-recovery notice or a matching `interrupted`
or `max_tokens` turn ending. Replay leaves the original records intact.

Session logs are parsed one JSONL record at a time; damaged-log backups are
copied in bounded blocks. Parsed events still remain in memory. ACP runs log
opening, validation and interrupted-turn repair outside its event loop, and
waits for outstanding file work before releasing ownership on cancellation.
`SessionLog.open_with_projection()` returns both the log and its validated
`SessionProjection`. Managed construction reuses that snapshot for Skill,
Agent and image restoration; repair refreshes it only when new state was
appended. Public event and projection snapshots retain their defensive-copy
semantics. Revision metadata and turn-binding checks use scalar queries rather
than copying the entire audit history.

Named sessions use their log's goal even when it is empty; an unrelated workspace
goal never overwrites it. For compatibility, fresh unnamed CLI sessions can seed
and mirror the legacy workspace goal file. The goal command without a session ID
retains that legacy target, while the named form shares the existing complete
action and output policy with SessionLog persistence.

Clearing history commits a required `surface/reset` event before clearing live
messages. It retains goal/plan/todo/Skill facts and the append-only audit trail.
Reset affects both surface reducers so later appends and compression cannot
revive cleared messages. Older readers that do not understand this event reject
the log; recovery-enabled hosts may archive it and start a replacement. Before
rolling back a runtime that has written resets, retain a reader with reset
support. Marking reset ignorable would incorrectly restore cleared history.

Skill names and descriptions may enter the system catalog. Context assembles
main-Agent Skill bodies into ordinary request material, or a reading tool returns
them as tool content. Restore validation precedes SessionLog resume repair, and
the session preserves Agent's retry and request-commit boundaries. Connector
catalog and read permissions remain separate session gates; required dependencies
and delegated reads obey those gates too.

Skill content loading, matching and MCP discovery retain their existing lazy or
deferred behavior. Moving preparation to session plugins does not eagerly load
every Skill body or connect every MCP server at session start. Host callbacks
and product workflows stay in their owning adapters/capability modules.

ACP delivers mid-turn MCP state notifications only after that turn starts
`tool_search`, `mcp_config` or an MCP tool, including delegated tool use. This
interest resets at the next prompt. Background discovery and tool registration
continue independently; unrelated replies do not restart just because a server
connects, while active discovery can still retry after a readiness notification.

## Verification

`test_session_plugins.py`, `test_plugin_runtime_lifecycle.py`,
`test_plugin_host_context.py` and `test_managed_kernel_services.py` cover scoped
reuse, configuration identity, fresh run bindings, failure rollback,
cancellation, consumer closure and compatibility. `test_session_adapter_assembly.py`
checks shared ACP/CLI preparation, ordinary/project/utility prompt and raw tool
schema contracts, restoration failure and ownership. Existing Agent, ACP, CLI,
Skill, prompt and architecture suites remain relevant.

Source tests and ACP source-process probes do not prove packaged host behavior.
A runtime build/install, host restart and fresh live task are separate validation
boundaries.
