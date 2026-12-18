# 云端委派到本机 · raccoon-lab 客户端交接

本地 stdio 与云 WS 使用相同的 ACP 字段。客户端创建会话时不传 ID，保存返回的 `result.sessionId` 与产品会话的映射，后续通过 `params.sessionId` 引用该句柄；提问、编辑及取消按各自协议使用 `turnId`。普通更新按 `params.update._meta.turnId` 分组，自主轮状态按 `params._meta.turnId` 分组，最终回执读取 `result._meta.turnId`。同一轮的多条通知都需要消费。

| 客户端功能 | ACP 字段示例 |
| --- | --- |
| 新建 / 恢复会话 | `permissionMode`、`filesystemPolicy.sessionWorkspaceRoot`、`sessionMode`、`llmBinding`、`hostCapabilities`、`envContext`。桌面连接云会话时可用 `forceOccupy` 请求接管。 |
| 输入与历史 | `inputContext`、`selectionContext`、`databaseContext`、`sessionContinuation`、`userDecision`、`historyEdit.targetTurnId`、`historyEdit.expectedRevisionId`。Box 返回 `historyRevisionId` 和 `capabilities.historyRevisionVersions`。 |
| 展示与审批 | 工具更新读取 `update._meta.toolName`、`taskId` 和 `turnId`；Box 权限卡的 `toolCall.rawInput` 使用 `requestedScope`、`grantDirectory` 等字段。用户的决定仍按标准 ACP `outcome` 回传。 |
| 工具和持久化数据 | 普通工具的 `rawInput`、`rawOutput` 按该工具的 schema 解析。旧本地日志由 Box 恢复，客户端接收带新版字段的回放。 |


**交付目标**　用户在云会话中把任务交给一台已授权的在线桌面。桌面创建本地 Box-Agent 子会话，在本地历史标记「云端委派」，向云端返回接单、等待和最终结果。用户可以在原桌面补充信息，也可以在有权访问父会话的端上批准一次受限文件操作。

**从哪里开始**　桌面实现见 raccoon-lab MR !1276（`feat/device-subagent-cloud` → `feat/cloud-computer`），Box-Agent 实现见 PR #291（`feat/device-subagent-main` → `main`）。本轮 session 操作需使用包含相同协议修订的两份源码和独立 mock。文中桌面路径相对 `raccoon-lab/apps/office-desktop/`。

## 1. 已有实现与接手事项

| 场景 | 当前实现 | 接手时看哪里 |
| --- | --- | --- |
| 登录、切账号、退出 | 主进程建立和回收 WS，注册本机稳定 ID、机器名和能力。路由凭据绑定登录账号，切换时先关闭旧连接。未配置或账号不匹配时保持普通客户端行为 | `runtime/electron/main/client/startClientHost.ts`、`runtime/electron/main/device/startDeviceRouter.ts`、`deviceRpcPeer.ts`。生产联调需与 2c 确定地址、设备凭据签发、更新和撤销 |
| 接单、派发、停止 | host 持久化接单后即可返回；driver 通过现有 BoxAgentManager 驱动本地 ACP。新子会话使用客户端默认工作区（默认目录名 `RaccoonWork`），相同会话后续 send 沿用绑定；没有必填 workspaceId | `runtime/electron/main/device/deviceSubagentHost.ts`、`deviceBoxAgentDriver.ts`、`runtime/electron/main/agent/boxAgentManager.ts` |
| 桌面历史、用户补答 | 本机已登录账号可见委派会话。入口保留只读历史，底部 DecisionCard 支持回答或取消。补答之后的流式消息和普通本地续跑共用历史写入 | `registerConversationHandlers.ts`、`decisionResolution.ts`、`decisionContinuation.ts` 均在 `runtime/electron/main/client/conversation/` 下 |
| 云端查询本地历史 | 经已认证云入口和设备执行授权后，`session.list`、`session.read` 复用本机可用历史；历史可见性本身不授予续发或控制旧轮的权利 | `runtime/electron/main/device/deviceSessionHistory.ts`、`runtime/electron/main/localChatStorage/repository.ts` |
| 子轮产物取件 | 从本地 ACP 产物登记信息生成取件 ID。需要云端文件时复用桌面云文件服务上传，在文件服务确认后上报云端引用 | `runtime/electron/main/device/deviceArtifacts.ts`、`runtime/electron/main/client/cloud-files/service.ts` |
| 远端用户审批 | 桌面保留正在等待的本地 ACP 权限请求，收到有权用户的决定后回填原请求。B 复用云会话审批卡，云 Harness 将决定发回 A。正式 2c 部署需验证身份与路由 | `runtime/electron/main/device/devicePermission.ts`、`deviceSubagentHost.ts`；[后端方法与路由](DEVICE_DELEGATION_BACKEND_HANDOFF_CN.md) |

## 2. 从注册到上报

桌面在已认证的 WS 连接上发送 `_device/register`。`deviceId` 取自本地持久化的 `clientDeviceId`，`deviceName` 取自同一设备身份中的主机名。2c 按账号和稳定 ID 路由、授权，负责使目录返回的设备名在该账号下可区分。

```json
{"jsonrpc":"2.0","id":1,"method":"_device/register","params":{"version":1,"deviceId":"installation-a","deviceName":"PC-A","capabilities":["session.history","session.execute","artifact.upload"]}}
```

```json
{"jsonrpc":"2.0","id":1,"result":{"registered":true}}
```

上例为已接入文件服务的桌面。注册时由桌面按 driver 实际可执行的能力生成完整快照：同时支持列举和读取授权历史才报 `session.history`；支持接单、续发、查轮次、等待、取消和上报才报 `session.execute`；接入上传服务才报 `artifact.upload`。三个组独立。每次重连先等本次注册回执，再投递 journal 中未确认的事件。

1. **解析请求**。2c 转发 `_device/request`。`params.sessionId` 是云父会话，`params.parentTurnId` 是派发父轮，`params.deviceId` 必须指向本机。按 `params.operation` 精确分派。`session.list`、`session.read` 返回授权历史；`session.start`、`session.send` 发起子轮；`session.get_turn`、`session.wait`、`session.cancel` 作用于明确指定的轮次。线上的方法保留前导下划线。
2. **分配目标**。`start` 创建本地子会话 ID 和逻辑子轮 ID；`send` 复用已授权的会话；空闲时分配新执行轮，运行中则为补充消息分配独立回执并调用本地 ACP `_inject`。补充回执在 `injected` 后才记成功，未注入则记失败；其他忙碌状态仍返回 `SESSION_BUSY`。将请求和回执写入按账号、设备隔离的 journal 后再接单。相同 `operationId`、相同请求重投时返回相同结果，写入失败时留给原请求重试。
3. **运行本地 ACP**。原生宿主在 `initialize.params._meta` 声明 `{"deviceDelegationReceiver":{"version":1}}`。用 `createExternalSession` 建立或复用实际 ACP 会话，透传下面的委派元数据。`remote-device-01` 是桌面对外 ID，`acp-child-01` 是本地 ACP ID。普通用户在本地自行发起的会话沿用原有路径。
4. **上报状态**。每个逻辑子轮独立分配递增 `seq`，从 1 起，初始接单尚未产生事件。`_device/event` 是带 ID 的请求；收到 `recorded:true` 后删除本地相应待投递项。`get` 返回本机快照；`cancel` 的 `accepted` 只是接收取消请求，最终以子轮事件为准。

**ACP 扩展**　新发送方必填 `session.start.args.title`，长度为 1 到 32 个字符，单行且不能全为空白。接收端用它创建桌面会话，并在首轮 `session/prompt._meta.title` 中转给启用了 `deviceDelegationReceiver` 的 BoxAgent。标题随第一条委派输入持久化，沿用 `session_info_update`，恢复后也不再生成标题。续接、答卡不携带标题，不覆盖手动改名。旧发送端漏传时兼容原有行为。先升级接收端，旧版严格白名单会拒绝该字段。

例如，桌面收到的 start 请求、返回的接单结果和发给本地 ACP 的首轮请求如下。`operationId` 贯穿接单和事件；查询、取消用接单返回的 `deviceId/sessionId/turnId`。

```json
{"jsonrpc":"2.0","id":11,"method":"_device/request","params":{"version":1,"sessionId":"cloud-1","parentTurnId":"c1","deviceId":"installation-a","operation":"session.start","operationId":"start-01","args":{"title":"生成报告","instruction":"生成 report.txt；缺少项目编号时先询问"}}}
```

```json
{"jsonrpc":"2.0","id":11,"result":{"deviceId":"installation-a","sessionId":"remote-device-01","turnId":"t1","status":"accepted"}}
```

```json
{"jsonrpc":"2.0","id":31,"method":"session/prompt","params":{"sessionId":"acp-child-01","prompt":[{"type":"text","text":"生成 report.txt；缺少项目编号时先询问"}],"_meta":{"turnId":"t1","title":"生成报告","deviceDelegation":{"parentSessionId":"cloud-1","operationId":"start-01","parentTurnId":"c1"}}}}
```

### 客户端响应设备请求

- **桌面路由和执行宿主**（`deviceRpcPeer.ts`、`deviceSubagentHost.ts`）：按[协议映射表](DEVICE_DELEGATION_BACKEND_HANDOFF_CN.md#本轮-acp-报文差异)切换五个执行操作的分派、接单去重和取消处理。同机与跨端共用分派入口。新增桌面侧 `session.wait` 处理。每次只接收本机的一组 targets；云路由校验当前账号的设备执行授权及精确子轮身份，失败时拒绝整组。get 与 wait 复用同一个本机快照读取路径，返回 `source:"device"`。
- **ACP 错误回传**。桌面 RPC 适配层保留 JSON-RPC 错误的 `code/message/data`。已经收到并处理过的指令继续按本机实际结果回包。2c 在桌面收件前确认离线或在转发后失去回执时，分别报告该次投递的状态。
- **wait 的生命周期**：对 journal 的已提交状态检查就绪，订阅变化时防止检查与订阅之间漏事件（例如先订阅再复查）。终态、等待输入或审批立即返回；业务超时前再读一次完整快照。断线、宿主关闭、超时或响应后释放订阅和定时器，只结束等待。恢复连接时重新注册并补投未确认事件。
- **异常验收**：模拟客户端仍在线但从不回包、接单后回包丢失、上传中断和 Stop 遇到离线。核对父 loop 能收到工具错误、同一 operationId 只执行一次、子轮终态始终基于桌面证据。再跑同机断开 2c 的用例。报文及截止规则见[ACP 投递错误与发起端截止时间](DEVICE_DELEGATION_BACKEND_HANDOFF_CN.md#acp-投递错误与发起端截止时间)。

### 同机会话协作

同机 A 操作 B 的路径为：A 通过 ACP 反向发出 `_device/request` → 桌面主进程校验来源、设备和目标归属 → 复用设备执行宿主。启动和续发由 BoxAgentManager 在 B 的 ACP 会话中投递，取消定位到 B 的目标子轮。授权历史查询直接复用桌面会话库。桌面将 `_device/event` 投给来源 A，由其 Harness 处理状态与结果。本地开发时设置 `RACCOON_DEVICE_LOCAL_DELEGATION=1` 并使用已登录的桌面账号。独立 mock 仓的 `node examples/box-desktop-smoke.mjs --local` 用两个真实 ACP 进程验证设备发现、派发、等待、读取结果及父子 Session Log；该用例无需启动 backend。

同机沿用同一份模型工具参数。本地宿主处理 A 的 `device_list` 时可直接提供本机设备及其实际能力，无需连接 2c。模型使用目录返回的 `deviceName` 选择本机，Harness 向桌面发送稳定 `deviceId`；若同时展示远端设备，由宿主标识哪一项是当前设备。模型调用 `session_send` 的示例：

```json
{"deviceName":"PC-A","sessionId":"remote-device-01","instruction":"沿用上一轮的口径再算一次"}
```

桌面路由使用当前登录账号及设备绑定核对目标；同机与跨端均沿用桌面对外的子会话 ID。ACP 反向请求外层 `params.sessionId` 属于 A，`params.args.sessionId` 指向 B，桌面负责映射 B 的实际 ACP 会话。查轮次、等待和取消使用接单回执中的真实设备、子会话和子轮 ID。查询能力与执行授权分别校验；同机也只开放当前授权范围。验收时断开 2c，验证同机接单、等待和事件回执仍可完成；指定其他设备时不得误投本机。

**跨云会话续发。** 云会话 A 创建本机会话 C，同账号云会话 B 在具备当前设备执行授权时，可以向 C 追加工作：C 空闲时启动新轮，C 正在运行时排队注入当前轮。目标设备和 `sessionId` 可来自已授权的 `session_list` / `session_read`，也可来自已有接单回执；不传旧 `turnId`。桌面须另查 C 是当前账号的可用设备委派会话，不能仅凭历史可见或一个本地会话 ID 接单。等待输入、审批等未开放注入的忙碌状态仍返回 `SESSION_BUSY`。

新轮使用 B 的 `parentSessionId`、`parentTurnId` 和新 `operationId`，接单、事件、结果、审批及产物交付均归 B。journal 按轮保留归属，A 的旧轮和晚到事件维持原绑定，不覆盖 C 全部轮次的父会话。同账号且具备设备执行授权的云会话可按精确设备、sessionId 和 turnId 查询另一父会话轮次的 get_turn 快照，或用 wait 等待该轮；审批与取件仍按具体子轮校验原父会话。具备同账号设备执行授权的云会话可以按精确 sessionId 和 turnId 取消另一父会话的轮次；查询和取消均不转移原轮结果或产物归属。新轮本机补答延续 B 的委派来源。

**父轮自动续跑。** 接收 `_session/state_update`，按顶层云会话 ID 和 `_meta.turnId` 区分轮次。`update.state` 从 `running` 转为 `idle`，由本轮的 `update.stopReason`、`update.error` 和 `update._meta` 发布终态。前一轮的归档只清理自身状态。普通 v1 prompt 继续由自己的 RPC 回执收尾。普通轮与自主轮的正文和工具均使用 `session/update`，其 `params.update._meta.turnId` 在自主轮中与开始、结束通知中的 `params._meta.turnId` 相同。

```json
{"jsonrpc":"2.0","method":"_session/state_update","params":{"sessionId":"cloud-public-1","_meta":{"turnId":"019f72d0-ab10-7001-9234-1234567890ab"},"update":{"sessionUpdate":"state_update","state":"idle","stopReason":"end_turn","_meta":{"ok":true}}}}
```

## 3. 子轮等答复，与子轮等授权

**主助理委派。** 交互入口统一在主助理。桌面从本地 ACP 保留原 `toolCallId`、实际等待轮 `continuationOfTurnId` 和卡片 `rawOutput`，随问题一起上报。接收 `input.respond` 后复用下文的续接流程。权限卡保持原审批路径。详见[主助理处理委派卡片](design/CLOUD_SERVICE_DEVICES_CN.md#主助理处理委派卡片)。

**普通云父会话的旧版文本上报**　解析本地 ACP `session/update` 中的有效输入或决策工具结果，结合该轮的完成状态判断；普通 checkpoint 暂停不能靠一张没有请求 ID 的空卡继续。可取到问题时，按原逻辑子轮报 `waiting_input`。用户在原桌面子会话答复；云父会话可读状态和问题。二者使用不同的交付入口。

```json
{"jsonrpc":"2.0","id":23,"method":"_device/event","params":{"version":1,"sessionId":"cloud-1","event":{"deviceId":"installation-a","sessionId":"remote-device-01","turnId":"t1","operationId":"start-01","seq":2,"status":"waiting_input","inputRequest":{"question":"项目编号是什么？"}}}}
```

补答使用新的 ACP `turnId`、同一个本地 ACP `sessionId`，并由 `DecisionResolutionService` 生成原请求的决策元数据。`continuationOfTurnId` 指向**紧邻的上一段已等待的 ACP 轮次**。多次提问时该指针逐段前移，向 2c 上报的 `turnId` 始终是根逻辑子轮 `t1`。下例只展示 `session/prompt.params._meta`；正文通过现有决策服务构造。没有单独 request ID 的输入请求使用真实 toolCallId 作为 request ID。

```json
{
  "turnId":"t2",
  "deviceDelegation":{"parentSessionId":"cloud-1","operationId":"start-01","parentTurnId":"c1","continuationOfTurnId":"t1"},
  "userDecision":{"requestId":"call-4","toolCallId":"call-4","decisionKind":"missing_input","requestType":"input","missingFields":["project_code"],"customText":"RC12","trigger":"user"},
  "userDecision":{"requestId":"call-4","toolCallId":"call-4","decisionKind":"missing_input","requestType":"input","missingFields":["project_code"],"customText":"RC12","trigger":"user"}
}
```

**会话权限**　执行设备 A 用普通新会话的同一个权限设置创建子会话。标准（`default`）、扩展（`unrestricted_filesystem`）、完全访问（`full_access`）均遵循 A 的本地策略。用户切换后，下一个委派子会话读取新值。云端创建参数无需传档位。目录授权按 A 的子会话 ID 隔离。

**等待工具审批**　A 收到本地 Box 的 `session/request_permission` 后，核对 ACP 会话、在途请求和 `toolCall.rawInput.deviceApprovalTurnId`。本地策略要求确认时，上报 `waiting_approval`。描述包含展示标题、带时区的有效期，以及 A 原始 ACP 选项的 ID、类型、名称和顺序。例如标准权限申请访问桌面目录，可以产生以下描述。

```json
{"approvalRequestId":"approval-7","title":"read · C:\\Users\\Alice\\Desktop · 授权目录 C:\\Users\\Alice\\Desktop","expiresAt":"2030-01-01T00:02:00Z","options":[{"optionId":"approve","kind":"allow_once","name":"仅本次允许"},{"optionId":"approve_session","kind":"allow_always","name":"始终允许此目录"},{"optionId":"reject","kind":"reject_once","name":"拒绝"}]}
```

B 在 ACP `initialize` 的 `params._meta.deviceApprovalRelay` 传 `true`。云 Harness 独立向 B 发起标准 `session/request_permission`，携带 `params._meta.deviceApproval.{approvalRequestId,expiresAt}` 和 A 的原选项。B 使用原 JSON-RPC ID 回答。云 Harness 在 `args.outcome` 中原样表达选择或取消，直接下发 A。拒绝是选中相应的拒绝选项，关闭卡片是 `{"outcome":"cancelled"}`。

```json
{"jsonrpc":"2.0","id":42,"method":"_device/request","params":{"version":1,"sessionId":"cloud-public-1","deviceId":"installation-a","operation":"permission.apply_decision","operationId":"approval-7","args":{"sessionId":"remote-device-01","turnId":"t1","approvalRequestId":"approval-7","outcome":{"outcome":"selected","optionId":"approve_session"}}}}
```

2c 校验身份与归属并路由至 A。A 核对当前子会话、子轮、审批 ID、有效期和可选值，回填原 ACP 请求并返回 `{"applied":true}`。本机 Box 按原策略应用决定。标准模式下，允许访问目录可在本轮或当前子会话内生效，取决于所选项。原策略直接允许或禁止的操作均维持其结果。计费有独立确认流程。父轮自然结束后仍可应答待办审批。

同一会话重新 `session/resume` 时，B 移除上一次绑定的审批卡。恢复成功后，同一 `approvalRequestId` 可以对应新的 JSON-RPC ID，B 仅向当前请求应答。已记录选择且仍待交付时，Harness 沿用原选择。使用已保存的 ACP 句柄恢复待办。只读 `session/load` 期间仅记录审批事件，直到会话进入执行状态。

独立 mock 用 `--desktop-running`、`--desktop-ended` 对照标准档下普通会话和委派会话访问桌面的行为，用 `--desktop-extended` 和 `--desktop-full` 验证另两档。用 `--approval-running`、`--approval-running-denied`、`--approval`、`--approval-denied` 验证父轮运行中与自然结束后的允许、拒绝，并与 A 的普通本地审批对照。`--approval-resume` 验证旧卡未点即恢复。

### 补答后的本地历史

用户提交答复后，`DecisionResolutionService` 认领原问题，设备 driver 通过 `sendDeviceDelegatedPrompt` 保留委派来源和根子轮审批绑定。新 ACP 段复用 `openDecisionContinuationHistory` 和 `subscribePromptEvents`。先建 assistant 占位，本地 BoxAgentManager 返回 `promptId` 后，按 `sessionId` 和 `promptId` 消费事件，包括回执前已到达的流式片段。阶段快照按顺序写入本地会话库。终态事件携带的 `changeSet` 作为 `change_set` 阶段保留。

验收时，让子轮先提问，用户回答后输出一段正文，再等待文件审批。审批卡仍挂起时，本地历史应已保存这段正文，消息记录的 `status` 为 `"streaming"`，`content.status` 为 `"running"`。批准后检查同一条续跑消息的最终快照和文件变更。云端通过 `get/wait` 查看根子轮状态、待办问题或审批描述，完整阶段历史留在桌面。

### 历史可见范围与分页

云入口校验调用身份和设备执行授权后，`session.list`、`session.read` 复用本机可用历史，不以当前父云会话的 journal 子会话清单作为唯一范围。`session.list` 每页调用存储层 `listSessions`，线上只传 `args.cursor` 和 `args.limit`。存储层的 `deviceSessionScope` 是可选内部参数；未传 ID 范围时，不应把该路径描述成已逐条执行所属账号过滤。本轮续发改造不扩大历史接口的范围。

`session.read` 检查本地记录存在且可用后读取历史；`session.send` 的账号、设备委派来源和执行授权检查独立完成。委派输入通过 `inputSource:"runtime"`、`inputKind:"device_delegation"` 及 `deviceDelegation` 标识该轮来源，返回的 `turnId` 取该委派的 `runId`。同一 C 的不同委派轮可分别来源于 A、B。普通消息和缺少来源信息的旧记录沿用存储的 `turn_id`。本地会话访问入口执行基础鉴权后追加设备账号检查；Agent Bridge 的独立入口执行完整鉴权。

## 4. 恢复与记录

| 情况 | 客户端可观察行为 |
| --- | --- |
| WS 临时断开，桌面进程仍在 | 正在运行的子任务可继续。本地保存事件，重连注册成功后按序重投。握手/回执超时有界；不要因为某次请求超时就合成子任务失败 |
| 桌面进程重启 | 从 journal 恢复接单和待投递事件。`running` 且 `deliveryStatus:"pending"` 的子轮继续交付已登记的产物。其他仍活跃的子轮登记为 `failed`，避免重跑可能已有副作用的工具。切账号时先退役旧 driver，账号与设备隔离 journal，存在 Office 身份时也纳入隔离键 |
| 本地执行或上传期间 | 本地 ACP prompt 使用 BoxAgentManager 已有的防空闲挂起机制；文件上传通过 `withPowerSaveBlocker('device-upload', …)` 覆盖传输期。并发上传应在最后一项结束后释放，失败路径也要释放。在打包客户端验收操作系统的实际休眠行为 |
| 用户点击云端 Stop | 云端以点击时的父轮 ID 发 `_device/cancel_turn`。桌面收到的取消是 `session.cancel`，只操作指定设备、会话和子轮。若正处于异步准备阶段，也须挡住随后发送的 ACP prompt |
| 产物和历史 | 文件上报使用 `result.artifactRefs`。首轮本机委派输入的 `source` 为 `runtime`，人工补答为 `user`。云父轮以 `device/wake` 记录待消费的结果批次，以 `device/wake_started` 记录该轮已接纳，组装模型请求时生成指令。恢复和游标回放保留该轮的助手输出和工具结果，界面没有对应的用户气泡 |

## 委派卡片最新状态接入

Box-Agent 新增可选 `_session/device_state_update`。本节是桌面配合事项，桌面实现不在本仓库内；后端持久化及历史返回也须配套上线。完整字段和报文见[委派卡片状态同步 v1](DEVICE_DELEGATION_BACKEND_HANDOFF_CN.md#委派卡片状态同步-v1)。

1. 先检查 2c initialize 回执 `_meta.deviceStatePersistenceVersions:[1]`，再在支持的云会话 new/load/resume 元数据中传 `device:{version:1,stateUpdates:1}`，并检查回执 `_meta.capabilities.deviceStateUpdateVersions`。旧 Box 或未接入的后端保持旧工具快照展示，不应仅因缺少新协议而阻止对话。
   已经观察该云会话的客户端可接收既有合法 v1 通知：仍检查后端能力、版本、字段及当前账号/会话观察关系，但不要求观察者先取得控制权或成功 resume。主动启用 Box 发布仍遵守上述能力协商。resume 因占用失败时，仍在观察的客户端应合并期间收到的最新快照；仅观察者取消观察、连接已关闭或账号切换后不转发缓存。
2. HTTP 历史每个可见父轮的 `device_states` 数组包含完整 update，与实时扩展共用合并函数。已有父轮助手消息上展示卡片；仅有快照时创建该父轮的稳定卡片容器。该字段与普通 `items` 分开，旧客户端忽略未知字段，仍展示原工具回执。接收通知后，以云会话、operationId 和 `(deviceId, sessionId, turnId)` 定位原委派卡片，归属 `update.parentTurnId`，不能归入当前正在输出的父轮。已有卡片尚无 operationId 时可用完整三元身份关联原 start/send 回执，不能只用子会话 ID。
3. 实时通知和后端历史返回共用同一个 reducer。按 `revision` 合并新协议完整快照；同版本幂等，旧版本不得覆盖新版本，缺失的 approval 必须清除。保留设备 seq 与终态不倒退规则。新协议的 revision 和旧工具快照的 seq 是两种序号，不能直接比较；更高设备 seq 的旧查询可作为兼容观测，但不能清除新协议中的审批处理记录。
4. 任务状态和审批处理结果分开展示：有当前未处理审批时显示“等待授权”；拒绝一次读取后收到 running，显示“执行中”，以 `approvalDecision` 补充本次拒绝；收到任务终态后显示真实结果。`deliveryStatus:pending` 不能冒充执行端已应用，`applied` 才是确认。同一审批已 applied、但下一条设备状态尚未到达时，显示“已处理，等待设备更新”，不要继续要求用户授权，也不要推断任务已经 running。已应用旧审批但正在等待新的 approvalRequestId 时，仍须展示新审批；仅点击按钮不能把整个任务写成“已拒绝”。kind 为 reject_once/reject_always 才按拒绝解释，自定义 optionId 和缺少 kind 的旧记录不能靠字符串猜测。
5. 关闭会话、重启客户端或换设备后，从后端历史恢复状态；Box 的 load/resume 回放用于同步和补齐。历史编辑结束后也会补发仍有效任务的最新状态，发送失败会后台重试，因此可能收到重复通知。`replay:true` 不降低状态优先级；不存在全量列表结束标记，不得因暂未收到某项快照就删除卡片。切换历史分支时按父轮可见性及 historyRevisionId 丢弃失效卡片。
6. 遇到 `statusOnly:true` 时仅显示允许公开的最小状态，清除原有审批详情；不要从旧工具结果补回被撤销的内容。通知不含任务正文或产物内容，继续使用现有结果及取件路径。

新增可见文案需遵循客户端简体中文、英文、日文及主题规范。验收至少覆盖：读取拒绝但任务继续、随后成功/失败、连续审批、Windows 等待超时后晚到结果、父轮已结束、另一台设备重开、重复/乱序、旧工具快照兼容和历史编辑。只更新点击窗口的内存状态不算完成。

## 5. 联调与验收

1. **桌面基础响应**。在已安装该分支依赖的 `apps/office-desktop` 运行 `pnpm desktop:test:device`。核对账号切换、待答、拒绝/过期审批、取消期间无额外 ACP prompt，以及同账号跨云会话续发空闲 C 和向运行中的 C 注入补充消息；补充消息的成功回执须晚于实际注入，旧轮结果和事件仍回旧父会话。覆盖有执行授权时跨父会话精确取消、跨账号或缺授权时拒绝、其他忙碌状态返回 `SESSION_BUSY`。桌面显示名、通知和历史页用真实登录账号验收。
2. **连接独立 mock**。在 `device-delegation-mock` 按其 `README.md` 配置三个角色的凭据并启动。启动桌面进程前，显式设置 `RACCOON_DEVICE_ROUTER_URL`（mock 默认监听 `ws://127.0.0.1:8787/`）、`RACCOON_DEVICE_ROUTER_TOKEN`（对应 mock 的 `LOCAL_DESKTOP_TOKEN`）、`RACCOON_DEVICE_ROUTER_ACCOUNT_ID`（当前登录资料 ID）。缺少任一项或账号不匹配时，桌面跳过注册。连接成功后，首帧应为注册，检查稳定 `deviceId` 和当前 `deviceName` 两个字段。
3. **无界面跨仓复现**。先在独立 mock 仓安装依赖；`DEVICE_TEST_BOX` 指向 Box-Agent 功能工作树，`DEVICE_TEST_PYTHON` 指向装有其依赖的 Python，`DEVICE_TEST_DESKTOP` 指向桌面的 `apps/office-desktop`。Windows 可选设 `DEVICE_TEST_BASE` 为已有短路径。运行 `node examples/box-desktop-smoke.mjs --input-approval`；同一入口还支持 `--write`、`--waiting-input`、`--approval`、`--cancel`、`--artifact-required` 和 `--artifact-later`。文件场景还校验实际 PUT 的字节及 Session Log 中的补报。探针使用确定性模型和两个真实 ACP 源码进程。
4. **看两侧结果**。在独立 mock 的跨仓探针输出目录检查 `journal.sqlite3`（`entries` 保存子轮，`events` 保存待确认的上报）、`local-profile/sessions/*/session.jsonl` 和 `cloud-profile/sessions/*/session.jsonl`。组合用例应看到人工答复保留用户来源、授权前文件不存在、授权后文件写成、父模型消费最终序号并自然结束。
5. **上线前联合验收**。使用生产路由凭据和打包桌面完成登录/注销、主机同名冲突、桌面断线、换设备审批、设备历史账号隔离及长任务期间的防空闲睡眠。已验证的源码、SQLite、ACP 和 mock 结果不能代替这一步。

父轮状态注入、续跑和旧客户端兼容规则见[Box-Agent 协议说明](DEVICE_DELEGATION_LOCAL.md)。

### 桌面整链入口

在桌面工作树的 `apps/office-desktop` 运行 `pnpm desktop:test:device-chain`。先安装桌面及独立 mock 的依赖，并设置下列路径。测试入口自行启动独立仓的 `server.mjs`，分配回环端口和临时角色凭据。手工调试安装版客户端时才需要第 2 步的常驻 mock。

独立 mock 由单独项目提供。跨机复现需要先取得该项目源码和 `package-lock.json`，再在 mock 目录执行 `npm ci`。

| 环境变量 | 指向 |
| --- | --- |
| `DEVICE_TEST_BOX` | 含本期改动的 Box-Agent 工作树根目录 |
| `DEVICE_TEST_PYTHON` | 已装该工作树依赖的解释器可执行文件，ACP SDK 为 `0.12.1` |
| `DEVICE_TEST_MOCK` | 含 `server.mjs` 的独立 mock 根目录。默认查找桌面工作树的同级目录 `device-delegation-mock` |
| `DEVICE_TEST_ROOT` | 本次独用的短路径空目录，保存 journal、聊天库、两侧 Session Log 和 `evidence.json` |

读取 `evidence.json` 时，检查 `passed`、`ownedProcessesCleanedUp` 以及 `sourceEvidence` 中父子两项的 `result._meta.replayed`。改造前的源码联调覆盖八项基础操作、丢回执重投、跨端审批、取消和双端回放，记录了 9 次子轮执行及 26 条父会话事件回执。次数用于定位这次记录；验收依据是断言和回放内容。整链使用确定性模型和实际 ACP 进程，桌面的原生续跑写入另由 `tests/device/device-subagent.test.mjs` 验证。

需要验证真实模型审批时，在同一目录运行 `node scripts/test/device-approval-live.mjs allow`，复用上述 Box、Python 和 mock 路径。此入口读取已配置的模型认证并产生模型调用，默认模型为 `sn-deepseek-v4-1-flash-1017-p`。最近一次整链为确定性用例，打包客户端、真实模型和生产 2c 的验收记录应分别留存。

## 设备产物按需交付

最终发布回执通过 `tool_call_update.rawOutput` 提供 `sessionId`、`turnId`、`absPath` 和 `sha256`。接收方按当前绑定的 Box 会话日志 ID 校验 `sessionId`。

父会话创建或恢复时传 `_meta.device = {"version":1}` 即注册全部九个工具。模型默认只看到 `device_list`，其余八个通过 `tool_search` 按需查找。Box-Agent 进程设置 `BOX_AGENT_RUNTIME_LOCATION=cloud` 时，普通会话可省略该字段。云客户端沿用 ACP 的 `params.cwd` 指定工作目录。例如在 `/mnt/user/workspaces/cloud-work-42/inputs` 创建并恢复会话时，Box 给取件请求填写 `workspaceId:"cloud-work-42"`。恢复时必须使用创建时的完整目录。普通本地目录下的会话仍可委派并接收摘要。接入上传服务的桌面通过 `_device/register.params.capabilities` 声明 `artifact.upload`，可在父会话创建后上线。取件要求源桌面在线、具备上传能力，且当前账号对它有执行授权。

| 时点 | 请求或回执 | 接收方的动作 |
| --- | --- | --- |
| 委派时只需摘要 | `session.start` 或 `session.send` 省略 `args.artifactDelivery` | 桌面回传摘要和已登记文件的 `result.artifactRefs`。每项含 `deviceId, artifactId, name`，可以在源桌面保留原件 |
| 委派时已知需要云端文件 | `session.start` 或 `session.send` 增加 `args.artifactDelivery:"cloud"` | 桌面上传该子轮发布的交付文件。传输时返回 `status:"running", deliveryStatus:"pending"`，所有文件服务回执就绪后才报 `succeeded`。没有可交付文件或上传失败时以 `failed` 交付具体错误 |
| 事后需要一个文件 | 父 Agent 的 `device_artifact_upload` 或经身份验证的客户端取件请求，使用下方同一条 `_device/request` | 2c 校验账号、父会话和子轮归属。新取件 RPC 转源桌面；写入前已离线则回 `DEVICE_OFFLINE`。调用方已收到云端引用时可以直接访问文件 |
| 云端确认收件 | 文件服务完成导入后提供 `file_uri` | 桌面把它作为 `cloudFileRef` 随取件回执和 `_device/event` 上报。2c 可靠转交事件，云 Box-Agent 更新 Session Log。get、wait 可看到新增引用。已经消费过的完成结果不会再唤醒父轮 |

父 Agent 使用 `device_artifact_upload` 时，原委派卡片按顶层 `deliveryStatus` 区分本机已生成（`local`）、云端交付待确认（`pending`）和云端交付失败（`failed`）。相同文件和目录以最新一次请求为准，其他目录的成功回执不能清除失败。所有请求的目标均确认后，快照省略该字段，恢复显示子轮终态。未确认的请求不会因重开会话而重传。

例如，需要桌面生成的报告直接进入云工作区时，云 Harness 发出以下报文。2c 将请求转给目标桌面。

```json
{"jsonrpc":"2.0","id":16,"method":"_device/request","params":{"version":1,"sessionId":"cloud-parent","parentTurnId":"c1","deviceId":"installation-a","operation":"session.start","operationId":"start-report","workspaceId":"cloud-work-42","args":{"title":"生成报告","instruction":"生成并发布 report.csv","artifactDelivery":"cloud"}}}
```

事后取件时，模型传已发布的 `artifactId` 和云工作区相对目录 `destinationDir`。Harness 根据父会话的产物记录补齐来源，并从会话上下文填入 `params.workspaceId`。例中的 `reports/2026` 为目标目录，`.` 表示工作区根目录。

```json
{"jsonrpc":"2.0","id":17,"method":"_device/request","params":{"version":1,"operation":"artifact.upload","operationId":"fetch-17","sessionId":"cloud-parent","deviceId":"installation-a","workspaceId":"cloud-work-42","args":{"sessionId":"local-child","turnId":"child-turn","artifactId":"0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef","destinationDir":"reports/2026"}}}
```

成功回执的 `result` 示例（地址仅示意，真实引用原样取自文件服务）。

```json
{"deviceId":"installation-a","sessionId":"local-child","turnId":"child-turn","artifactId":"0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef","name":"report.csv","destinationDir":"reports/2026","cloudFileRef":"file:///sandbox/cloud-work-42/reports/2026/report.csv"}
```

桌面根据当前账号和子轮记录定位文件，校验源文件身份、发布时的 SHA-256 和目标路径，通过已有云文件服务写入 `<destinationDir>/<name>`。自动交付使用 `device-artifacts/<artifactId>/<name>`。重复取到同一目的地复用回执，另选目录会返回新副本的 URI。子轮清单保留首份成功交付的引用。网关认证和短期 PUT 地址留在桌面文件服务内部。

桌面在子轮 journal 内保存 `artifactId`（对外取件 ID）、发布时的 SHA-256。Box 提供修订信息时，同时保存 `sourceArtifactId`、`sourceArtifactRevisionId` 及可选的 `sourceTaskId`。有修订信息时，即使路径和内容相同，新修订也有独立取件 ID。旧记录继续使用已发出的取件 ID。本地绝对路径、哈希和原始修订关联留在桌面，对外提供的字段以 `artifactRef()` 为准。一次成功子轮最多发布 64 项；超限返回 `DEVICE_ARTIFACT_LIMIT`。

桌面通过 `uploadDeviceArtifact` 按云工作区和取件 ID 复用上传操作。调用文件服务 `POST /uploads` 申请上传，用签名地址 PUT 字节，再调用 `POST /uploads/{uploadId}/complete` 确认。只有该文件返回 `status:"ready"` 和 `file_uri` 后才对外提供 `cloudFileRef`。这里的路径相对现有云文件服务。

首次打开 journal 时，桌面在一个 SQLite 事务内迁移旧 JSON。后续状态更新和对应的待投递事件在同一事务中写入，收到回执后删除该事件。打包时确认主进程能加载 `deviceJournalWorker.js`，用安装版完成一次接单、重启和事件补投。

同一父会话重试同一 `operationId`、产物和目标时，桌面返回原取件回执，跨桌面重启仍生效。改目标应使用新的 `operationId`。新请求再次取到同一位置时，桌面查询云文件当前修订。哈希匹配则沿用引用，文件已删除则按原修订补传，已被改写则返回 `PATH_CONFLICT` 并保留云端内容。补传时发现本机内容与登记的 SHA-256 不一致会返回 `SOURCE_CHANGED`。终态子轮保留原有摘要和结论。
