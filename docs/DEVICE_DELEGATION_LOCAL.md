# Device delegation local integration

Implementation handoffs: [2c-backend](DEVICE_DELEGATION_BACKEND_HANDOFF_CN.md) · [Raccoon Desktop](DEVICE_DELEGATION_CLIENT_HANDOFF_CN.md).

Work in this checkout. Use an environment installed from `pyproject.toml` and `uv.lock` (ACP SDK 0.12.1).

```powershell
uv run python -m examples.device_parent_demo
```

The endpoint uses standard NDJSON ACP stdio. Initialize with protocolVersion 1. Create a parent with `session/new`, `cwd` pointing to its task workspace, `mcpServers: []`, and `_meta: {"device":{"version":1}}`. When the launcher sets `BOX_AGENT_RUNTIME_LOCATION=cloud`, regular sessions also expose device tools when `session/new` or `session/resume` omits `_meta.device`.

The parent registers all nine operations. Only `device_list` is visible to the model by default. Its description lists the names to request with `tool_search` (for example, `{"tool_names":["session_start"]}`). On v2, pass the returned `tool_ref` and serialized arguments to `call_tool`. On v1, call the discovered tool by name on the next step. The demo performs discovery automatically. Search does not contact a device or grant access. Setting `tools.on_demand_tool_exposure` to `false` keeps all registered device tools visible.

The table defines the target model tool names and the exact values of `_device/request.params.operation`. Switch Box-Agent, desktop and router/mock together. The [migration table](DEVICE_DELEGATION_BACKEND_HANDOFF_CN.md#本轮-acp-报文差异) lists the previous development wire names for comparison.

All nine tools use id-bearing `_device/request` with `version: 1`, the parent ACP `sessionId`, a logical `operationId`, an `operation` and `args`. Every request except discovery carries a destination `deviceId`. A retry of an unresolved start/send retains its `operationId` and uses a new transport request ID.

| Model tool | Wire operation | Required model arguments | Optional arguments |
| --- | --- | --- | --- |
| `device_list` | `list` | none | `cursor`, `limit` |
| `session_list` | `session.list` | `deviceName` | `cursor`, `limit` |
| `session_read` | `session.read` | `deviceName`, `sessionId` | `cursor`, `limit` |
| `session_start` | `session.start` | `deviceName`, `title`, `instruction` | `artifactDelivery: "cloud"` on devices supporting `artifact.upload` |
| `session_send` | `session.send` | `deviceName`, `sessionId`, `instruction` | `artifactDelivery: "cloud"` on devices supporting `artifact.upload` |
| `session_get_turn` | `session.get_turn` | `deviceName`, `sessionId`, `turnId` | none |
| `session_wait` | `session.wait` | `targets: [{deviceName, sessionId, turnId}]` | `timeoutMs` |
| `session_cancel` | `session.cancel` | `deviceName`, `sessionId`, `turnId` | none |
| `device_artifact_upload` | `artifact.upload` | `artifactId`, `destinationDir` (workspace-relative, `.` for root) | none |

Enable device tools with `_meta.device = {"version":1}` on `session/new` and `session/resume`. For file delivery, Box reads the workspace name from the session’s ACP `cwd`. For example, a session created in `/mnt/user/workspaces/my-project/inputs` resumes with that same `cwd`, and its workspace is `my-project`. The parent Harness adds that name to the outgoing upload request as `params.workspaceId`. The desktop interprets `destinationDir` relative to the workspace root, preserves the published filename and returns the cloud file URI. Sessions outside the cloud mount can still delegate and receive summaries.

Registration and device discovery use the same `capabilities` array. `session.history` covers both history operations. `session.execute` covers start, send, get, wait, cancel and turn reporting. The desktop handles wait using its journal. Cross-device wait aggregation belongs to the calling Box Harness. Artifact transfer requires an online source device advertising `artifact.upload` with current execution authorization. A device may register after the parent session starts. Ignore unknown groups and reject unknown operations. See the [desktop handoff](DEVICE_DELEGATION_CLIENT_HANDOFF_CN.md#同机会话协作) for the same-device route.

Pagination limits are 1–100. Wait accepts 1–32 targets and timeoutMs 0–60000 (default 30000). Unknown properties and invalid argument types fail before RPC.

The desktop registers its persistent installation UUID as `deviceId` and its hostname as `deviceName`. The router returns both and resolves name collisions within an account. The model uses the listed name, and Box-Agent sends the corresponding stable ID. Tools require `deviceName` wherever a device is selected, including each `session_wait` target. For old directories and receipts without a name, Box-Agent derives a stable label from the device ID. Copy the returned label exactly. A tool call containing `deviceId` is rejected. Existing child receipts stay bound to their device ID across rename and resume. Select an online device with execute authorization and the `session.execute` capability.

With the same authenticated account and current device execute authorization, `session_send` can append work to a device session found by authorized `session_list` or `session_read`, including a session created by another cloud conversation. Copy its device selector and local `sessionId`; omit the old `turnId`. An idle target starts a new child turn. A running target queues the text through ACP `_inject` and returns a separate receipt for the supplement. `accepted` or `pending` does not prove the supplement was applied; its receipt succeeds only after an `injected` status. A discarded supplement fails. Cloud artifact delivery is unavailable for a running supplement. Other busy states retain `SESSION_BUSY`.

Each accepted send gets a separate logical receipt owned by the calling cloud session and its current parent turn. For example, cloud B can send new work to local C after cloud A's turn ends, or supplement A's still-running turn. B's supplement receipt reports whether its input was applied; A's original result and events retain their original binding. Get, wait, approval and artifact requests remain scoped to the exact owning cloud session and child turn. With current execute authorization and account ownership, another cloud session may cancel an exact turn by device, sessionId and turnId; cancellation does not transfer that turn's result or artifacts.

For any operation, send a prompt text block containing JSON. This example reads a session after discovering its device:

```json
{"operation":"session.read","deviceName":"<deviceName from list>","args":{"sessionId":"local-9","limit":20}}
```

The deterministic model invokes the corresponding tool. Tool arguments are flat. The adapter puts `deviceId` in the envelope and other fields in `args`.

To discover and delegate in one parent turn, send a `session/prompt` text block containing:

```json
{"instruction":"write result.txt"}
```

The deterministic model follows the list pages and delegates when exactly one device can execute. If several qualify, include `"deviceName":"<registered deviceName>"` in the prompt to select one by its exact name. To select a specific device, pass a discovered `deviceName` and `instruction`. The host receives an id-bearing `_device/request` with operation `session.start`. Reply with that `deviceId`, local `sessionId`, `turnId`, and `status: accepted`. Acceptance returns immediately without waiting for task completion.

Use the same endpoint for a local device session without device metadata. A normal text prompt invokes the real `write_file` tool and writes `result.txt` containing `ok` in that session workspace. An instruction containing `wait` waits for 300 seconds in the model stream and supports standard `session/cancel`. The exact instruction `ask for project code then write result.txt` invokes the real `request_user_input` tool with the question “Which project code should I use?”. Respond on the device in the same session to exercise the local write path.

For parent-stop testing, send:

```json
{"instruction":"wait","hold":true}
```

After acceptance the parent model waits. Send `session/cancel` to the parent to stop that active parent turn and its direct device delegations. A separate `session.cancel` operation targets the exact child sessionId and turnId. The parent acknowledges Stop after recording it locally. Delivery to the device runs separately with a bounded RPC timeout and capped exponential backoff. It keeps the original operation ID across retries and across an opted-in reopen. A definitive rejection or terminal child event stops the retry loop. Device acceptance leaves child status unchanged until a child event arrives. To invoke the explicit cancellation tool, use the target from the start/send receipt. For example, send `{"operation":"session.cancel","deviceId":"<deviceId from receipt>","args":{"sessionId":"local-9","turnId":"t1"}}`.

If the first explicit cancellation is definitively rejected, pending approvals can still be relayed. If an earlier attempt has an unknown outcome, keep approvals blocked while cancellation is unresolved.

Deliver device progress through an id-bearing `_device/event` request:

```json
{"version":1,"sessionId":"<parent ACP sessionId>","event":{"operationId":"<start operation id>","deviceId":"<deviceId from receipt>","sessionId":"<local sessionId>","turnId":"<local turnId>","seq":1,"status":"succeeded","result":{"text":"ok"}}}
```

The parent durably records accepted events in Session Log before returning `{"recorded":true}`. Repeated or older sequence numbers and events after a terminal status receive the same receipt without changing state. Identity mismatches are rejected. `running`, `waiting_approval`, `waiting_input`, `succeeded`, `failed`, `cancelled`, and `interrupted` are supported. Terminal events may carry `result` or `error`. The operationId names the start/send operation that created the child turn.

Recovery restores delegation identities, parent turn associations, stop intent, latest sequence, status, and cancellation request identities from Session Log when the session is reopened with the capability enabled. Recovery keeps device start requests out of replay and can schedule pending cloud wake intents. A start acceptance that arrives after its parent stopped triggers cancellation of the original child turn; it cannot target a later child turn.

### Optional host card state updates

New/load/resume responses for device-enabled sessions advertise
`_meta.capabilities.deviceStateUpdateVersions: [1]`. Opt in with
`_meta.device: {"version":1,"stateUpdates":1}` to receive the additive
`_session/device_state_update` notification. Omitted, malformed or unsupported
versions retain the previous behavior. This notification does not replace
device-to-parent `_device/event` requests or their receipts.

The notification contains a full public `update` snapshot with the original
`parentTurnId`, `operationId`, device/child identity, device `seq`, durable
`revision`, task `status`, `complete`, and optional approval/decision information.
It excludes task arguments, result contents and internal buffers. Only bound
child operations are published. The cloud log revision orders approval changes
that share a device sequence; do not increment device seq for a cloud-side click.
Applied permission decisions do not imply that the task failed or finished.

Snapshots publish after durable writes, without another model/tool call.
Pending sends coalesce by operation. Load and resume, including running resume
and cursor replay, resend effective latest snapshots with `_meta.replay:true`
and their saved revisions. Historical parent ownership is retained, and removed
history operations are excluded. A stopped parent's late terminal state remains
visible even when automatic model continuation is suppressed.
History edits temporarily suppress notifications; after reconciliation, retained
cards are queued again with the current history revision. Removed operations stay
excluded. An edit failing before its revision commits republishes the unchanged
history; a failed runtime restoration after commit requires successful load/resume.

Each send and the recovery wait are bounded to five seconds. Failed sends retain
the latest state per operation and move that operation behind other queued cards.
The sender retries with exponential backoff from 0.25 seconds up to 8 seconds,
resetting the delay after a successful send. Retries read fresh effective snapshots
and continue in the background while the session and subscription remain active,
even after the recovery wait expires. Closing the session cancels sends and backoff;
load/resume reconstructs snapshots from Session Log. Consumers must handle duplicate
notifications. There is no business ACK, so transport success does not prove database
commit. The backend must
persist these notifications and expose them in history: generic extension
forwarding alone does not provide durable card recovery. Backend and desktop
changes are separate deliverables. See the [wire contract and backend checklist](
DEVICE_DELEGATION_BACKEND_HANDOFF_CN.md#委派卡片状态同步-v1) and
[desktop checklist](DEVICE_DELEGATION_CLIENT_HANDOFF_CN.md#委派卡片最新状态接入).

### Routing in Box-Agent and the independent mock

Only cross-device discovery (`list`) produces a business result at the router. The destination desktop answers all other tool operations. The router retains authorization, routing and per-hop event receipts. A caller that already has a cloudFileRef can use it directly.

In `box_agent/device_delegation.py`, update the operation constants, dispatch branches and tool name mapping together. Use the same wire values in request construction, Stop retries, result validation and fixtures. Update tool descriptions, device selection and the demo to use the capability groups. Reuse the existing RPC timeout in `DeviceDelegations._request` and the snapshot validation in `_wait_result`. The independent mock must carry JSON-RPC `error.data` through both `protocol.mjs` serialization and `broker.mjs` forwarding.

Split a model wait by device in Box. Each ACP group uses its own RPC id and operationId, the same parent sessionId, a mandatory envelope deviceId and matching deviceId on each target. Validate the whole input before dispatch; validate every reply against its group. Run groups concurrently against one monotonic deadline. Stop waiting on first ready group or user Stop. A disconnected group cannot prevent an online group from returning. See the [wire examples and error contract](DEVICE_DELEGATION_BACKEND_HANDOFF_CN.md#acp-投递错误与发起端截止时间).

A desktop business timeout returns a successful result with timedOut true, empty results and the observed states for that device. A transport deadline yields a tool error. Preserve error.data.delivery: a proven pre-send disconnect is not_sent; after attempted delivery or a local RPC timeout it is unknown. Keep the idempotency key for unresolved mutations and accept late events. Preserve targeted pending cancellation across disconnect. Use 10 seconds for ordinary RPCs, timeoutMs + 10 seconds for the whole wait, and 130 seconds for artifact pickup.

### Event consumption and regression coverage

A complete terminal result, a full approval descriptor, or a `waiting_input` snapshot with a target identity and sequence can be consumed for automatic context delivery. Its full JSON must remain in an actual model request and the engine must accept a model response before the local consumed seq advances. A persisted/truncated preview, an event or query marked incomplete, a cancelled request, or a provider error before response does not consume it. Consumption deduplicates automatic model context and wakeups. Explicit wait can still read the same ready state. Offered hashes are logged. Consumed sequences are committed atomically with the accepted assistant message in Session Log and restored from the same record.

The mock router owns connection online state and per-hop receipts. The cloud Harness owns automatic parent continuation. The mock provides local routing and test state.

```powershell
uv run pytest tests/test_device_delegation.py -q
```

The integration suite covers the session operations. Run the independent mock repository’s `node examples/box-desktop-smoke.mjs --local` for a two-process, same-machine check with the backend offline. Exercise offline before send, lost acceptance after send, online silence, mixed-device waits under one deadline, Stop while offline, and using an already delivered file reference versus requesting a fresh pickup from an offline source. Keep ordinary ACP and replay regressions.

## Cloud turn lifecycle and event delivery

- Save the ACP `sessionId` returned by `session/new`. To continue a device-enabled parent, send `session/resume` with that handle, the original workspace and the same device settings. Resume schedules eligible work after any requested history replay. Load only replays history. If the host omits a turn ID, an opted-in parent gets a unique turn ID that is stored with that turn in Session Log.
- The shared context engine delivers device state, unread results and the wake instruction as request-only runtime context. A full get/wait result suppresses duplicate delivery. The harness commits consumption when a model response is accepted. After a natural end, a final unread child result may start an autonomous turn. A pending permission uses the approval relay. A question from the child can wake the parent to relay it. While the parent itself is waiting for user input, results remain pending. Session Log records the wake intent and execution admission; the fixed instruction exists only in the model request. Restore retries an unadmitted wake under the same ID. An interrupted, admitted wake with unread results starts a separate reconciliation turn and retains prior tool outcomes. Replay by wake turn ID includes the corresponding assistant and tool history.
- On v1, listen for the extension notification `_session/state_update` carrying a v2-shaped `update` with `sessionUpdate:"state_update"`. Track `running` and `idle` by `sessionId` and `_meta.turnId`. Idle includes `stopReason`, optionally the prompt metadata in `update._meta`, and a JSON-RPC `error` on failure.
- During every turn, ordinary `session/update` notifications carry the same ID in `params.update._meta.turnId` for all emitted updates, including text, tool events and replay.
- For the Stop action, capture the target cloud turn ID at click time. Send an id-bearing `_device/cancel_turn` with `{sessionId,turnId}`. `accepted:true` confirms that the harness matched and signaled that turn, while `accepted:false` indicates no match. Standard ACP `session/cancel` with only sessionId keeps its current-session behavior. A caller can also pass `_meta.turnId` in that notification when it does not need an acknowledgement. A stopped turn's later events remain in the log without starting a new turn.
- Each child turn starts its event sequence at 1. The receiver stores out-of-order events durably before responding with `{recorded:true,throughSeq,nextSeq}`. `throughSeq` is the highest contiguous applied sequence and `nextSeq` requests the first missing sequence. The relay must replay missing sequences after a gap or reconnect. When processing the next contiguous event also drains the buffer, the reply includes `throughSeq` without `nextSeq`. For ordinary contiguous events and duplicates, `{recorded:true}` remains sufficient. A terminal event buffered beyond a gap cannot wake the parent until the gap is filled. The reorder window is 1,024 sequence numbers.
- `running`, `waiting_approval`, and `waiting_input` can alternate until `succeeded`, `failed`, `cancelled`, or `interrupted`. Both waiting states leave the child turn open and are available to get/wait. Legacy `approval_required` is normalized. A missing approval descriptor cannot be relayed. Approval processing does not initiate a model turn. A later sequence after terminal, such as an artifact retry, does not create another wake. Connection loss does not change task status.


## Delegated input provenance

The native device execution host opts in with initialize metadata `{"deviceDelegationReceiver":{"version":1}}`. For each delegated start or send, it sends the bound turn ID and `session/prompt._meta.deviceDelegation` containing `parentSessionId` (request envelope sessionId), the start/send `operationId`, and `parentTurnId` if supplied by the parent. Keep this metadata at the trusted host boundary. A manual turn omits it, even in a device-created session.

The Session Log records `source: runtime` and input facts `kind: device_delegation` for the accepted child input, with the validated association in `input_facts.deviceDelegation`. Cloud wake inputs use `source: runtime` and `kind: device_wake`. For device-capable sessions, standard ACP replay chunks from load and resume carry `inputKind`, `inputSource` and, for delegated inputs, the original association. A resume cursor may select either of these turn kinds. Runtime device inputs skip user memory recall and learning.

When the device session is waiting for a valid user-input or decision request, the trusted desktop can resume it with a new ACP turn ID, the original delegation identifiers, and `deviceDelegation.continuationOfTurnId` pointing to the immediately preceding ACP turn. Include the corresponding `userDecision` metadata with the persisted request and tool call identifiers. For a missing-input request, use the tool call identifier as the request ID if the tool does not expose a separate ID. Each request authorizes one continuation. Human replies retain user provenance, and an automatic default retains runtime provenance. One-time file approval from a continuation carries the original logical device turn in `deviceApprovalTurnId`.

A definite start/send rejection such as SESSION_BUSY is retained for diagnostics and excluded from active model context. Transport or receipt uncertainty is stored as unknown delivery. Retrying an identical unresolved request within the same parent turn retains its operation ID, including across a log reopen. An independent parent turn gets a separate operation. If a stopped request first learns its child identity from an event, cancellation is requested asynchronously for that exact child after the event is recorded.


## Delegated permission requests

The executing desktop creates the child session with the same locally selected permission mode as an ordinary new session. The three modes are `default`, `unrestricted_filesystem`, and `full_access`. Directory grants belong to the child session. The cloud sends the task and target device. The desktop supplies the permission policy.

When local policy requests approval, the executing Box tags its native ACP request with the trusted child turn's `deviceApprovalTurnId`. The desktop checks the active ACP session and turn, then reports `waiting_approval` with `approvalRequestId`, `title`, timezone-qualified `expiresAt` and the original ordered `options` (each with `optionId`, `name` and `kind`). For filesystem approvals the card identifies the operation, target and directory covered by the grant. Get, wait and runtime device context expose the pending descriptor until the state changes.

The parent client advertises `deviceApprovalRelay: true` at initialize. The cloud Harness sends standard `session/request_permission` to the viewer even after a natural parent end. It sends the original selected option or cancellation to the executing desktop through `_device/request`, operation `permission.apply_decision`. Top-level `sessionId` names the parent, `deviceId` the device, and `operationId` the approval request. Arguments contain the child `sessionId`, `turnId`, `approvalRequestId` and ACP `outcome`. The desktop checks the target, expiry and offered IDs, answers the original request, and acknowledges with `{"applied":true}`. Local grants and billing confirmation retain their own lifecycle.

To exercise approval in the deterministic demo, give the child ACP process a disposable home directory. Set `HOME`, `USERPROFILE`, and `DEVICE_DEMO_APPROVAL_HOME` to the absolute path of that directory. Use a separate child workspace and open the session with `permissionMode: "default"`. The child instruction `approval write` invokes the built-in `write_file` on `device-demo-approval.txt` in the fixture home. Allowing the request writes `ok` to that file. Denying it leaves the target untouched. The fixture instruction `ask for project code then approval write` first pauses for a project code, then uses the same file-approval flow after a trusted desktop reply.

A terminal result can carry `permissionIssue: {code, message}` alongside its status and summary. The demo instruction `approval write fallback` writes `fallback.txt` in the child workspace when approval is denied or expires.



## Waiting for user input on the device

A `waiting_input` event can include `inputRequest: {"question":"Which project code should I use?"}`. The status and optional question are available through get, wait and runtime device context. Later state changes clear the question. If the parent turn has already ended, it can wake to relay the question. The user supplies the answer in the device session.

### 跨仓库委派状态自动化联调

三端基线：Box `e626dc23`、2c `7c6950f98`、桌面 `f9cf12ab8`，以下验收针对各基线上的配套源码改动，本地提交不代表三端已部署。以下串联同一组真实 ACP 通知，保留 parentTurnId、operationId、子轮身份和 revision；模型与执行设备为确定性夹具，数据库为隔离 PostgreSQL，不代表已安装桌面或物理跨设备验收。

1. Box：设置 `BOX_DEVICE_STATE_CAPTURE=/tmp/device-state-chain-box.json`，运行 `uv run pytest tests/test_device_state_updates.py -k real_acp_late -q`。A 委派结束后 B 保持运行，拒绝 A 子任务一次审批、设备先报 running 再确认 applied，最终成功；无 wait/get。
2. 2c：设置同一 `BOX_DEVICE_STATE_CAPTURE` 及隔离库 `CLOUD_SESSION_TEST_DSN`，运行 `go test -mod=vendor ./internal/data/cloudsessiontest -run '^TestDeviceStateStreamChain$' -count=1 -v`。真实存储消费者首写失败后重投，提交后 ACK，导出同路径加 `.history.json`。
3. 桌面：设置 `BOX_DEVICE_STATE_CAPTURE`，运行 `node node_modules/vitest/vitest.mjs run --config vitest.runtime.config.ts tests/unit/client/cloudConversationRenderer.spec.ts -t 'captured Box'`。两份独立控制器分别接实时事件和全新历史，检查 A 只有一张卡且拒绝已确认、B 不变。

另跑 Box preflight、后端 `TestDeviceState`、桌面协议/历史/卡片回归。真实双设备验收仍需三端部署后沿用相同用例记录实际 SHA 与任务身份。

收敛前源码验证（2026-12-08）：Box 相关回归 350 通过；后端 ACP、历史 HTTP 兼容性、隔离 PostgreSQL 两组状态测试通过；桌面协议/控制器/授权回归 830 通过，卡片投影与展示 17 通过，消息内卡片 2 通过，双 TypeScript 检查通过。历史响应使用父轮独立 `device_states` 字段，普通 `items` 不含数据库内部 `device_state` 行；旧客户端不会显示原始协议，只有快照而没有工具回执的新客户端也能显示原父轮卡片。

范围收敛后的当前验证（2026-12-08）：移除后来追加的审批接单屏障，审批处理、恢复、模型注入及唤醒判断保持分支原有实现；新增真实 ACP resume 的订阅开/关与接单标记兼容测试 4 项通过，Box 相关回归合计 345 项通过。桌面保留观察者通知修复，服务与快照合并复查 326 项通过；后端逐文件校验与上述已通过版本一致，复用其定向结果。接单确认前进程退出后，卡片发布仍等待原派发确认，load/resume 不自动重发任务；该极端窗口的自动确认恢复未在本轮实现。

完整 Box preflight 未通过：主套件 15,974 通过、418 跳过、20 失败（视频依赖、模型配置/登录、旧 Skill 缓存目录），未进入后续离线评估及构建；其中视频失败在干净基线复现，模型用例在无本地配置的基线跳过。后端既有 RunningHistory 测试在干净基线同样失败；桌面扩大消息视图检查有 3 个既有样式类断言失败，恢复基线组件仍可复现。以上不计入本次定向通过结果，也不代表完整 PR gate 已通过。尚未构建、安装或重启宿主；自动化使用合成设备和模型，仍需真实双设备验收。
