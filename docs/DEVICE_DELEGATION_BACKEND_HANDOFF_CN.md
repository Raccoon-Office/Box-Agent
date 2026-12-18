# 云端委派到本机 · 2c-backend 交接

**交付目标**　云 Box-Agent 可以发现已授权的端，向指定桌面异步派发子任务；用户换端查看云会话、桌面短暂离线或连接落在不同 Pod 时，任务身份和结果仍可找回。2c 提供设备目录、鉴权、路由和可靠投递。桌面提供子轮业务快照。父轮何时继续由云 Box-Agent Harness 决定，本机工具与审批由桌面执行。

**当前进度**　Box-Agent 的对接实现见 PR #291（`feat/device-subagent-main`），桌面实现见 raccoon-lab MR !1276（`feat/device-subagent-cloud`）。两端已通过独立 `device-delegation-mock` 做源码联调。mock 以单进程内存保存路由，用 HTTP 轮询模拟云侧投递。生产 2c 的认证、持久投递和跨 Pod 路由仍由后端接手。2c 本地 `master@f8d82ef7e` 的 `internal/service/http/web/desktop_conversation_relay_ws_ticket.go`、`desktop_conversation_relay_publisher.go` 可分别参考现有连接鉴权和跨实例扇出。

本次审批与续跑修订在 Box-Agent `feat/device-subagent-main`、桌面 `bugfix/device-delegation-controls`（目标 `feat/cloud-computer`）和独立 mock 上验证。2c `release/cloud-agent-v3@11b4ab8c` 的 `internal/pkg/acp/relay_gateway.go` 会映射扩展报文顶层 `sessionId`。线上验收需确认 A 接收设备命令、B 接收审批与续跑状态，以及原 RPC 的应答归属。

## 会话内开启设备授权

用户要求操作设备时，云 Harness 对在线状态、能力和账号授权做预检。查看会话、查轮次、等待、启动、续发、取消和上传统一需要 `execute` 授权；设备列表只读。`session.history` 与 `session.execute` 仍分别表示设备支持的操作，不是授权开关。后台唤醒、自动上传和子任务审批转交不触发开权卡。桌面可以在当前 `session/prompt` 的 `_meta.sourceDeviceId` 传入注册 ID，Harness 在本轮 `device_list` 中用 `isCurrent` 标记匹配项。

云 Harness 在父会话发标准 `session/request_permission`。审批的 `toolCallId` 取 `device-grant-<uuid>`，`toolCall.rawInput` 只包含 `{"action":"grant_device_permission","deviceId":"A","permission":"execute"}`。按钮 ID 为 `grant`（`allow_always`）和 `decline`（`reject_once`）。客户端用原 JSON-RPC ID 回标准应答。

2c 将有会话操作权的用户选择与原请求匹配。选择 `grant` 时，按登录账号和原请求的稳定设备 ID 落库 `execute:true`；提交成功再把同意应答交还 Harness。重复应答只能消费同一次审批。写入失败、审批失效或无法关联原请求时返回失败。Harness 重查目录确认授权已生效，再继续等待中的原操作。桌面对实际操作逐次核验，撤权后拒绝新的读取与执行。

已接单的子轮在撤权后收尾，桌面可发 `_device/event`，其中 `event` 只包含已绑定的 `operationId/deviceId/sessionId/turnId`、`seq`、终态 `status` 和 `statusOnly:true`。该终态可以跨过撤权时被截断的进度序号。接收端幂等确认并结束等待，读取结果正文仍需 `execute` 授权。

## 本轮改动与生产接入清单

| 负责方 | 本轮协议要求 | 验收点 |
| --- | --- | --- |
| Box-Agent | 按下表更新模型工具和 ACP operation；按真实设备拆分 wait，并行等待；保留工具级截止时间；区分业务结果和投递错误 | 三台桌面共享一次截止时间；无回包时父轮拿到工具错误；Stop 能中断等待 |
| 桌面 | 按能力组注册，按新的 session 操作名分派；承接本机 get_turn、wait 和 artifact.upload；为同机发起端增加 ACP 反向请求接入与事件返回 | 等待、断线释放、重连补报和同机断开 2c 均可复现 |
| 2c / 独立 mock | 按新的 operation 校验和透传。跨端工具中仅 list 由路由生成业务结果；取消离线 get、路由聚合 wait 和缓存取件代答；透传 RPC 错误详情 | 普通请求离线即返回；接单丢回执重试只执行一次；注册、鉴权、归属与逐跳回执仍生效 |

PR #291、MR !1276 和已有整链记录是改造前基线。下文是本轮源码协议。独立 mock 作为 2c 的联调实现，生产 2c 仍需按此表接入。

## 1. 一次委派如何流转

```mermaid
sequenceDiagram
    participant C as 云 Box-Agent
    participant B as 2c-backend
    participant D as 桌面客户端
    participant L as 本地 Box-Agent
    D->>B: 建立鉴权 WS，_device/register
    B-->>D: registered
    C->>B: _device/request · list
    B-->>C: devices（在线、能力、授权）
    C->>B: _device/request · session.start
    B->>D: 同名请求，保留业务 ID
    D-->>B: accepted + 本地 sessionId、turnId
    B-->>C: 原接单结果
    D->>L: session/prompt
    C->>B: _device/request · session.wait（单台设备）
    B->>D: _device/request · session.wait
    D-->>B: 就绪结果或业务超时快照
    B-->>C: 转交桌面结果
    D->>B: _device/event · running / 等待 / 终态
    B-->>D: recorded（接管投递）
    B->>C: _device/event
    C-->>B: recorded（已写父 Session Log）
```

**启用条件**　云客户端在 `session/new` 和 `session/resume` 中传 `_meta.device = {"version":1}`。2c 透传 ACP 请求。Box-Agent 进程设置 `BOX_AGENT_RUNTIME_LOCATION=cloud` 时，普通会话省略 `_meta.device` 也会加载设备工具。Box 从已有的 `params.cwd` 读取工作区名，例如 `/mnt/user/workspaces/my-project/inputs` 对应 `my-project`。恢复时沿用创建时的完整 `cwd`。桌面设备在连接建立后单独注册。

启用设备协作的父会话注册全部九个工具，模型默认只看到 `device_list`。其余八个通过 `tool_search` 按需查找，查找本身不发送 `_device/request`，实际调用仍需校验权限。设备可以在建会话后上线。收到 `artifact.upload` 或带 `artifactDelivery:"cloud"` 的 start/send 时，2c 按目标设备最近一次注册的能力和当前执行授权校验，再转给源桌面。

## 2. 按方法分派

设备连接使用 JSON-RPC 2.0。Box 通过扩展方法 `_device/request` 发起请求，`params.operation` 描述对目标会话执行的动作。2c 向桌面转发时原样传递这两个字段。每跳用 JSON-RPC `id` 关联请求与回包；通过别的连接转发时可以分配新的 `id`，但要把返回帧关联回原请求。

**ACP 扩展**　新建会话通过 `_device/request` 的 `args.title` 传递标题。2c 应原样转发给执行端，禁止在 `session.send` 中改名。接单回执不回显 `instruction`。接收端应先升级白名单及标题处理，再更新发送端。

父会话仍用标准 `session/update` 展示工具调用。以 `session_start` 为例，工具开始和结束共用一个 `toolCallId`；结束时 `status:"completed"` 表示派发完成，`rawOutput.status:"accepted"` 表示桌面接单。这份接单结果也作为工具消息进入父模型上下文。客户端只在收到 `_device/request` 时执行设备指令；回放工具卡片只更新展示。随后上报的 `_device/event` 更新子轮状态。

| 方向 | method | 谁处理，返回什么 |
| --- | --- | --- |
| 桌面 → 2c | `_device/register` | 校验登录账号和设备凭据，登记该条 WS 的稳定 `deviceId`、`deviceName` 和能力，返回 `{"registered":true}` |
| 云 Box → 2c → 执行方 | `_device/request` | 下表九项操作共用入口。读请求也带 `operationId` |
| 桌面 → 2c → 云 Box | `_device/event` | 两跳都有请求 ID 和回执。2c 记录事件及待投递状态；云 Box 写 Session Log 后确认 |
| 云 Harness → 2c → 父会话客户端 B → 2c → 云 Harness | `session/request_permission` 及同 ID 应答 | 沿父会话的 ACP 通道传递卡片，只接受有控制权的客户端应答 |
| 云 Harness → 2c → 执行桌面 A | `_device/request`，`operation:"permission.apply_decision"` | 顶层 `sessionId` 随通用路由从云 ACP ID 转为云业务 ID，`deviceId` 定位 A。保留 `args.sessionId`（本地子会话）、`args.turnId`、`args.approvalRequestId` 和 ACP `outcome`。以审批 ID 作为本次操作的稳定 `operationId`。A 校验原请求和选项并返回 `{"applied":true}` |
| 云 Box → 云会话接入方 | `_session/state_update` 通知 | v1 扩展承载 v2 形态。按顶层 `sessionId` 和 `_meta.turnId` 归属自主轮；`update.sessionUpdate="state_update"`，开始为 `state:"running"`，结束为 `state:"idle"` 并带 `stopReason`。错误为 `stopReason:"error"` 和 JSON-RPC `error`。既有业务元信息保留在 `update._meta`。普通用户轮照常使用 v1 prompt 回执。自主轮内的正文和工具使用普通 `session/update`，其 `params.update._meta.turnId` 与开始、结束通知中的 `params._meta.turnId` 相同。 |
| 云会话接入方 → 云 Box | `_device/cancel_turn` | 按用户点击时的云 `{sessionId,turnId}` 停止当前父轮，返回 `{"accepted":true}` 或 `false`；子轮取消由 Harness 发出 |

### 按轮归档与字段命名

Box-Agent 发出的每条 `session/update` 用 `params.sessionId` 标识正在输出的会话，用 **`params.update._meta.turnId`** 标识所属轮次。普通用户轮、设备委派子轮、云端自主轮、延迟发送的建议和历史回放共用这个位置。2c 可以从第一条更新建立轮次，后续按同一个键归档。按到达顺序处理正文片段，同一轮可有多个片段和多个工具，`turnId` 只做分组。`_meta.replay: true` 的更新按回放批次处理，参见[游标回放约定](ACP_RESUME_REPLAY_CN.md)。

| 范围 | 写法与用途 |
| --- | --- |
| ACP 外壳、Box 管理的更新元数据 | 字段名用 lowerCamelCase，如 `sessionId`、`sessionUpdate`、`toolCallId`、`turnId`、`taskId`、`toolName`、`messageDisplay`、`messageId`、`outputId`、`eventId`。工具开始携带 `taskId`、`toolName` 时也放在 `update._meta`。 |
| ACP 方法、保留键与枚举值 | 保留各自约定，如 `session/update`、`_session/state_update`、`_meta`、`agent_message_chunk` 和 `tool_call_update`。 |
| 工具参数、业务输出与内部存储 | `rawInput` 使用工具自己的 schema，`rawOutput` 使用对应业务协议（例如产物的 `rel_path`、`tool_call_id`，用量中的 `turnId`，以及模型快照的 `finish_reason`）。Session Log 与数据库沿用各自字段。归轮直接读取更新元数据。 |
| 发布边界 | 新云电脑由升级后的客户端接入。Box-Agent、客户端和 2c 按同一套线上字段发布。已有本地 Session Log 由 Box-Agent 读取并投影为新版 ACP 更新。 |

| 报文 / 消费点 | 线上 JSON 路径 | 2c 的动作 |
| --- | --- | --- |
| 创建或恢复会话 | `session/new.result.sessionId`、`session/resume.params.sessionId` | Agent 分配句柄；2c 保存前端会话与 Agent 句柄的映射。 |
| 普通轮派发和结束 | `session/prompt.params._meta.turnId`、回执 `result._meta.turnId` | 调用方已指定 ID 时沿用；2c 自行分配轮次时用同一 ID 派发、关联最终回执及入库。`desktopRequestId` 只标识客户端请求。 |
| 增量输出和自主轮 | `session/update.params.update._meta.turnId`、`_session/state_update.params._meta.turnId` | 两种通知的字段位置不同。正文、工具都可直接归轮，回放帧按回放语义消费。 |
| 编辑历史 | `params._meta.historyEdit.{targetTurnId,expectedRevisionId}`、成功 `result._meta.historyRevisionId`、冲突 `error.data.historyRevisionId` | 分别识别被编辑的旧轮、期望的历史版本及服务端确认的版本。新输入持有自己的 `turnId`。 |
| 强制接管与恢复 | `session/resume.params._meta.forceOccupy`、`session/prompt.params._meta.autoRecovery` | 按原规则检查接管标记、识别自动恢复轮。 |
| 会话偏好 | `sessionMode`、`llmBinding`、`expertTeam`、`permissionMode` | 透传 Box 参数；需要留存的会话偏好按新版字段读取。 |

对照 2c 云分支提交 `d873ae82a6`，上线前需同步 `internal/pkg/acp/` 下的 `relay_frontend.go`、`relay_gateway.go`、`bindings.go`、`storage_prompt.go`、`relay_projection.go` 及 `boxagent.go` 中历史编辑的 JSON 标签。这些文件还会读取或写入旧键。数据库列名、既有历史的存储格式由 2c 自行维护。

调用方已有的轮次 ID 原样返回。Box-Agent 为新轮分配标准 36 字符 UUID v7。自主轮第一次登记时将 ID 与触发事件写入 Session Log，重投复用同一轮；中断后另开恢复轮时用 `recoveryOf` 关联前轮。已有历史 ID 按字符串原样匹配。

以下三个通知属于同一自主轮。JSON-RPC 通知均无 `id`，接收方无需回复。开始与结束可用于展示或更新状态，写入正文无需等待开始通知。

```json
{"jsonrpc":"2.0","method":"_session/state_update","params":{"sessionId":"cloud-session-01","_meta":{"turnId":"019f72d0-ab10-7001-9234-1234567890ab"},"update":{"sessionUpdate":"state_update","state":"running"}}}
```

```json
{"jsonrpc":"2.0","method":"session/update","params":{"sessionId":"cloud-session-01","update":{"sessionUpdate":"agent_message_chunk","content":{"type":"text","text":"设备 A 已完成文件检查。"},"_meta":{"turnId":"019f72d0-ab10-7001-9234-1234567890ab","messageDisplay":{"version":1,"messageId":"m1","outputId":"o1"}}}}}
```

```json
{"jsonrpc":"2.0","method":"_session/state_update","params":{"sessionId":"cloud-session-01","_meta":{"turnId":"019f72d0-ab10-7001-9234-1234567890ab"},"update":{"sessionUpdate":"state_update","state":"idle","stopReason":"end_turn","_meta":{"ok":true}}}}
```


部署时桌面、路由和 Box-Agent 须一起切换；注册报文沿用 `version: 1`，注册和设备目录沿用现有 `capabilities` 字段。目录原样返回组名，`authorization` 仍由服务端提供。

| 能力组 | 路由检查 |
| --- | --- |
| `session.history` | 放行已获准的 `session.list`、`session.read` |
| `session.execute` | 桌面支持下表五项会话执行操作及子轮上报。针对 wait 校验该组全部目标归属 |
| `artifact.upload` | 支持按版本取件。要求云端交付的 start/send 还要检查此组 |

按明确的 operation 映射检查能力。未知组不影响已知组注册，未知操作返回不支持。联调期不双写旧能力列表，不要求迁移旧测试会话。普通 ACP 会话沿用现有入口。

### 本轮 ACP 报文差异

| 报文位置 | 改造前联调版 | 本轮协议 |
| --- | --- | --- |
| `_device/register.params.capabilities`、`_device/request(list).result.devices[].capabilities` | 按具体 operation 声明和匹配 | 两处都传能力组。注册只声明能力，目录另外返回服务端计算的 `authorization` |
| `_device/request.params.operation` | 五个执行动作使用旧名称，逐项见下表 | 同机与跨端均使用 `session.*` 执行动作；发送、鉴权、分派和联调断言同时切换 |
| `_device/request(session.wait).params` | targets 可以跨设备，路由端聚合，外层没有目标设备 | 每笔必传 `deviceId`。同一笔的所有 targets 都指向该设备；模型仍只发起一次 wait |
| `session.get_turn / session.wait / artifact.upload` 的成功回包 | 路由可用历史状态、聚合结果或缓存引用代答 | 2c 透传源桌面的结果。get/wait 快照中的 `source` 为 `device`，wait 到期由桌面返回实测状态 |
| `_device/request` 的投递错误 | 旧 mock 的错误帧只保存 code 和 message | 对设备定向请求增加 `error.data.deviceId`、`error.data.delivery`，沿每一跳保留，区分发送前离线和发送后结果未知 |

同机与跨端使用同一张映射表。联调三方直接切换至目标 operation，旧执行操作按未知操作处理。委派关系仍由父会话、派发记录和子轮身份校验；新命名沿用现有访问范围。

例如，停止指定目标子轮时，发起方发送 `method:"_device/request"`，参数取 `operation:"session.cancel"`。目标桌面核对设备、会话和轮次后，才向本地 Box-Agent 发送 ACP `session/cancel`。

下表参数为 `_device/request.params.args` 的内容。指定单台设备时，`deviceId` 在 `params`；模型调用 `wait` 在每个 target 内给出设备；拆分后每笔 ACP 请求的外层也必须有 `params.deviceId`，且与组内每个 target 相同。三个分页操作支持可选 `cursor` 和 `limit`（1–100），续页使用返回的 `nextCursor`。

| 模型工具 / 目标 operation | 改造前 operation | 执行方 | args | 返回要点 |
| --- | --- | --- | --- | --- |
| `device_list` / `list` | 同目标值 | 2c | 分页 | 每项返回稳定 `deviceId`、账号内可区分的 `deviceName`、`online`、`capabilities` 和 `authorization.{execute}`。Box-Agent 向模型展示名称，向设备发请求时填对应 ID。仅有 ID 的旧目录由 Box-Agent 生成稳定的兼容名称，模型参数只接收 `deviceName`，协议仍使用 `deviceId` |
| `session_list` / `session.list` | 同目标值 | 桌面 | 分页 | `sessions[]`；沿用设备历史入口的执行授权和分页 |
| `session_read` / `session.read` | 同目标值 | 桌面 | `sessionId`、分页 | `sessionId,messages[]`；复用设备历史读取入口 |
| `session_start` / `session.start` | `subagent.start` | 桌面 | `title`、`instruction`，按需加 `artifactDelivery:"cloud"` | 新子会话、新子轮，落盘后立即回 `accepted` |
| `session_send` / `session.send` | `subagent.send` | 桌面 | `sessionId,instruction`，空闲新轮可按需加 `artifactDelivery:"cloud"` | 同账号且具备设备执行授权时，空闲子会话启动新轮，运行中排队注入补充消息并另给回执；其他忙碌状态返回 `SESSION_BUSY` |
| `session_get_turn` / `session.get_turn` | `subagent.get` | 目标桌面 | `sessionId,turnId` | 返回本机快照；设备不可达时返回投递错误 |
| `session_wait` / `session.wait` | `subagent.wait` | Box 分组，各目标桌面分别响应 | `targets[],timeoutMs?` | 模型一次传 1–32 个不同目标，默认 30000 ms，范围 0–60000；每笔 ACP 只含一台设备的目标 |
| `session_cancel` / `session.cancel` | `subagent.cancel` | 桌面 | `sessionId,turnId` | `accepted` 表示是否接收取消请求；通过子轮终态确认实际结果 |
| `device_artifact_upload` / `artifact.upload` | 同目标值 | 2c 校验归属并转源桌面 | 模型填 `artifactId,destinationDir`；Harness 补来源设备、子会话和子轮 | 桌面回显目标目录，并返回该目录下文件的 `cloudFileRef` |

`instruction` 为非空字符串，最长 4096 字符。分页游标按字符串原样回传。收到未知操作或当前设备缺少所需能力组的操作时返回明确错误，上游可据此改选设备。若后端还不能路由这组方法，保持云会话的设备能力关闭；旧客户端可继续使用常规 prompt、权限请求、取消和恢复。

### 串起来看的报文

下例的 `PC-A` 是 2c 目录返回给模型选择的设备名，`installation-a` 代表它的稳定设备 ID。ID 均为示意值。`cloud-1` 是父会话，`c1` 是发起委派的父轮；`remote-device-01` 和 `t1` 由桌面接单后分配。有身份校验的查询和取消始终使用 `(deviceId, 本地 sessionId, 本地 turnId)`。

```json
{"jsonrpc":"2.0","id":10,"method":"_device/request","params":{"version":1,"sessionId":"cloud-1","operationId":"list-01","operation":"list","args":{}}}
```

```json
{"jsonrpc":"2.0","id":10,"result":{"devices":[{"deviceId":"installation-a","deviceName":"PC-A","online":true,"capabilities":["session.history","session.execute","artifact.upload"],"authorization":{"execute":true}}]}}
```

```json
{"jsonrpc":"2.0","id":11,"method":"_device/request","params":{"version":1,"sessionId":"cloud-1","parentTurnId":"c1","operationId":"start-01","operation":"session.start","deviceId":"installation-a","args":{"title":"生成报告","instruction":"在默认工作区生成 report.txt 并报告结果"}}}
```

```json
{"jsonrpc":"2.0","id":11,"result":{"deviceId":"installation-a","sessionId":"remote-device-01","turnId":"t1","status":"accepted"}}
```

```json
{"jsonrpc":"2.0","id":21,"method":"_device/event","params":{"version":1,"sessionId":"cloud-1","event":{"operationId":"start-01","deviceId":"installation-a","sessionId":"remote-device-01","turnId":"t1","seq":1,"status":"running"}}}
```

```json
{"jsonrpc":"2.0","id":12,"method":"_device/request","params":{"version":1,"sessionId":"cloud-1","operationId":"wait-01","operation":"session.wait","deviceId":"installation-a","args":{"targets":[{"deviceId":"installation-a","sessionId":"remote-device-01","turnId":"t1"}],"timeoutMs":0}}}
```

```json
{"jsonrpc":"2.0","id":12,"result":{"timedOut":true,"results":[],"states":[{"deviceId":"installation-a","sessionId":"remote-device-01","turnId":"t1","status":"running","seq":1,"observedAt":"2026-11-19T10:00:01Z","deviceOnline":true,"source":"device"}]}}
```

```json
{"jsonrpc":"2.0","id":22,"method":"_device/event","params":{"version":1,"sessionId":"cloud-1","event":{"operationId":"start-01","deviceId":"installation-a","sessionId":"remote-device-01","turnId":"t1","seq":2,"status":"succeeded","summary":"已在桌面工作区生成 report.txt"}}}
```

`_device/event.params._meta.org` 可以由宿主/2c 提供，但事件只上报设备状态，该字段不参与计费，也不影响事件接收。云任务在退出登录后继续执行，自动续跑沿用发起相应设备工作的云端父轮 org；本地子轮中断或迟到事件都不把它改为个人或另一组织。同一次续跑若会消费不同父轮的结果且付款身份冲突，则不发模型请求并报告 `DEVICE_WAKE_ORG_CONFLICT`。重启恢复由新的 `session/resume`（或重新打开稳定会话的 `session/new`）提供 org，不从日志恢复旧身份，也不从登录文件推断。`session/load` 只回放历史；此后到达的设备事件仅落盘，直到明确的执行请求才允许自动续跑。取消操作不校验 org。

以上 wait 请求与成功回包为单设备示例。正常响应来自桌面，`source:"device"`。get 和 wait 共用目标子轮快照；wait 不传游标，重复等待已就绪的子轮应立即返回。断线后若父 Harness 已持有历史观测，可注明其来源与观测时间供模型参考；新 get 仍须收到桌面回执才能成功。

桌面已记录 seq=2 的终态。父会话再次等同一子轮时，使用新的请求标识，桌面立即返回完整结果。

```json
{"jsonrpc":"2.0","id":13,"method":"_device/request","params":{"version":1,"sessionId":"cloud-1","operationId":"wait-02","operation":"session.wait","deviceId":"installation-a","args":{"targets":[{"deviceId":"installation-a","sessionId":"remote-device-01","turnId":"t1"}],"timeoutMs":30000}}}
```

```json
{"jsonrpc":"2.0","id":13,"result":{"timedOut":false,"results":[{"deviceId":"installation-a","sessionId":"remote-device-01","turnId":"t1","status":"succeeded","seq":2,"complete":true,"source":"device","deviceOnline":true,"observedAt":"2026-11-19T10:00:02Z","summary":"已在桌面工作区生成 report.txt"}]}}
```

查询同一子轮使用 `session.get_turn`。外层 `sessionId` 标识发起方，`args.sessionId` 和 `args.turnId` 定位目标。get 直接返回子轮快照，wait 将就绪快照放入 `results[]`。

```json
{"jsonrpc":"2.0","id":14,"method":"_device/request","params":{"version":1,"sessionId":"cloud-1","operationId":"get-01","operation":"session.get_turn","deviceId":"installation-a","args":{"sessionId":"remote-device-01","turnId":"t1"}}}
```

```json
{"jsonrpc":"2.0","id":14,"result":{"deviceId":"installation-a","sessionId":"remote-device-01","turnId":"t1","status":"succeeded","seq":2,"complete":true,"source":"device","deviceOnline":true,"observedAt":"2026-11-19T10:00:02Z","summary":"已在桌面工作区生成 report.txt"}}
```

### wait 到期时怎样回包

| 桌面最后一次读取本组快照时 | 桌面业务回包（2c 透传） |
| --- | --- |
| 所有目标仍在运行、接单或状态未知 | 正常成功回包，`timedOut:true`、`results:[]`，`states` 恰好包含每个请求目标一次。每项含三元组、`status` 及已有的 `seq,observedAt,deviceOnline,source`。文件仍在上传时保留 `deliveryStatus:"pending"`。中间工具轨迹和正文留在桌面 |
| 至少一个目标就绪，包括截止时刚完成的目标 | `timedOut:false`，`results` 返回已就绪目标的完整快照。终态带 `seq`、`complete:true`，按实际结果保留 `summary,result,error,permissionIssue`；等待用户的子轮仍为 `complete:false`，带可用的 `inputRequest` 或 `approval` |
| 目标重复、越权或无效 | 拒绝整个请求。每个 target 只含 `deviceId,sessionId,turnId`；权限错误的响应中不附带其他目标的快照 |

父 Harness 拆分前先检查整批目标的数量和重复项。跨父会话目标可在同一设备的一组中等待；跨设备批量请求若含非当前父会话持有的目标，Box 在派发前拒绝，避免先就绪的设备掩盖另一设备的目标拒绝。每组独立分配 JSON-RPC id 和 operationId，转发时保持业务 ID。云路由按当前账号和目标设备校验执行授权，桌面检查外层设备及每项目标的精确子轮身份。Box 按每个已发分组验证返回的目标、序号和结果完整性。有越权或非法响应时按错误处理，不返回该响应中的数据。业务截止处状态刚变为就绪时，返回完整就绪快照。

**多设备合并在 Box 内完成。** 各组并行；任一组就绪就交付。设备不可达时，仍等待其他可达组；所有组不可达时立即返回工具错误。部分不可达时，模型工具结果可增加 `unavailable`（每项含 `deviceId,reason,delivery`），仅列已确认的投递问题。其余各组若全部业务超时则返回 `timedOut:true,results:[],states`，states 仅汇总实际回包；任一就绪则返回 `timedOut:false,results`。仍在等待的组不合成超时或离线。此字段属于 Box 聚合结果，单设备 ACP 成功回包沿用上表。没有可用业务回包且到达硬截止，返回工具错误。

### ACP 投递错误与发起端截止时间

同一请求只有一个 JSON-RPC `result` 或 `error`。结构化投递信息放在 `error.data`；2c 和 ACP 适配层应透传到 Box 的错误处理与工具结果。下列为对同一 start 请求的两种替代回包。

```json
{"jsonrpc":"2.0","id":11,"error":{"code":-32004,"message":"DEVICE_OFFLINE","data":{"deviceId":"installation-a","delivery":"not_sent"}}}
```

```json
{"jsonrpc":"2.0","id":11,"error":{"code":-32008,"message":"DEVICE_DELIVERY_UNKNOWN","data":{"deviceId":"installation-a","delivery":"unknown"}}}
```

| 触发点 | 发起方处理 |
| --- | --- |
| 路由在写入前确认设备已离线 | 返回 `not_sent`；普通请求不留到上线后执行。该值只描述本次尝试。若相同 operationId 之前已经接单或投递结果未知，保留既有记录，仍按同一键核对接单 |
| 已尝试转发，随后断线或回执超时 | 返回 `unknown`；Box 自己先超时则本地生成同义工具错误。保留已观测事件。start/send 未取得接单证据时记录 `unknown_delivery`，同一次操作重试复用原 operationId |
| `session.start/send` 的回执丢失，桌面已上报同一操作 | Box 核验设备、operationId 和子轮身份。事件先到时，本次工具调用可直接返回已有子轮的 `accepted` 回执；事件后到时，同一父轮重试返回原子轮。执行状态保留到最新 seq。明确拒绝或身份冲突须取得有效回执才能确认 |
| 首次投递结果未知，重试时授权被拒 | 向本次调用返回拒绝原因，保留原 operationId 和待确认状态。同一父轮恢复授权后再次提交相同指令，用原 ID 取回桌面的接单回执 |
| 已接单后掉线 | 桌面可继续运行，journal 保存未确认事件；重连补投。父端最后已知状态与当前可达性分别记录 |
| 用户 Stop 时子轮设备离线 | 父轮立即停止等待，持久化本轮的待取消意图，恢复后只定向补发取消。若原接单回执丢失，等事件绑定子轮后再取消。晚到终态照常记录；父轮抑制自动唤醒 |

恢复时，Box 从 Session Log 的 `device/state` 找到原派单，从有效的 `tool/result` 核对父轮是否已收到成功回执。原派单仍待确认时复用其子轮或按原参数、原 operationId 重投。用户在新的父轮明确要求再执行，会产生新的 operationId 和子轮。已接收的 ACP 用户 prompt 仍按 turnId 去重。

普通 RPC 发起端上限 10 秒，start/send 只等接单；文件取件上限 130 秒。wait 的业务预算默认 30 秒、最长 60 秒，Box 从工具调用开始用单调时钟设置唯一硬截止：业务预算加 10 秒（默认 40 秒、最长 70 秒）。按剩余预算并行发组，各跳的计时须容纳业务等待及回包；重新分组、转发、重试均不得重新起算总预算。正常 `timedOut:true` 是桌面成功响应。RPC 超时释放等待并把错误交给父 loop，不据此取消子轮、判设备离线或自动轮询 get。Stop、首个结果或超时后释放发起端其余等待；下游挂起的 waiter 收到可见的断连即释放，否则最迟在其本地期限释放。

注册回执及事件的 `recorded:true` 是逐跳确认。审批经标准 `session/request_permission` 向观看端请求决定，再经 `_device/request` 下发执行端；两段 JSON-RPC 各自配对。审批等待与点击均不另开模型轮。父轮已经自然结束时，子任务终态由云 Harness 决定是否触发续跑。

## 委派卡片状态同步 v1

本节为可选输出协议。Box-Agent 从 Session Log 的已确认委派记录生成快照；2c 和桌面需按下述契约配套部署。源码及自动化测试通过不代表三端运行包已更新或真实跨设备验收通过。

### 协商与报文

支持设备委派的会话在 new/load/resume 回执的 `_meta.capabilities.deviceStateUpdateVersions` 中声明 `[1]`。宿主在创建或恢复时传入以下元数据，才启用通知；未传、类型错误或未知版本均保持旧行为，不影响委派执行：

```json
{"device":{"version":1,"stateUpdates":1}}
```

2c 在 initialize 回执 `_meta.deviceStatePersistenceVersions:[1]` 中声明能够持久化及恢复卡片。桌面仅在该声明存在时请求 `stateUpdates:1`，随后检查 Box 会话回执的 `deviceStateUpdateVersions`；缺失任一能力均保持旧工具回执展示。恢复回包之前到达的卡片先暂存，确认能力后才分发。

运行中 resume 可以显式更新该订阅；省略 `device` 时保留当前订阅。冷恢复需再次传入。通知由 Box-Agent 发往宿主，方法为 `_session/device_state_update`，没有 RPC id，也不要求业务 ACK：

```json
{
  "jsonrpc":"2.0",
  "method":"_session/device_state_update",
  "params":{
    "version":1,
    "sessionId":"cloud-1",
    "_meta":{"turnId":"parent-original","historyRevisionId":"initial","replay":false},
    "update":{
      "operationId":"start-01",
      "parentTurnId":"parent-original",
      "deviceId":"installation-a",
      "sessionId":"local-01",
      "turnId":"child-turn-01",
      "seq":3,
      "revision":128,
      "status":"running",
      "complete":false,
      "approvalDecision":{
        "approvalRequestId":"approval-01",
        "outcome":"selected",
        "optionId":"reject-file",
        "kind":"reject_once",
        "deliveryStatus":"applied"
      }
    }
  }
}
```

顶层 `sessionId` 是云父会话，仍按现有路由映射到业务会话 ID；`update.sessionId/turnId` 是设备子轮，不得递归替换。`_meta.turnId` 与 `update.parentTurnId` 指向原派发父轮，即使该轮已经结束、当前正在运行另一个父轮，也不改绑。

| 字段 | 语义 |
| --- | --- |
| `operationId` + 三个子轮身份字段 | 原 start/send 的关联身份；通知只覆盖已绑定子轮，尚无完整身份的派发中、投递未知或拒单仍由旧工具结果展示 |
| `status` / `complete` | `accepted/running/waiting_approval/waiting_input/unknown/succeeded/failed/cancelled/interrupted`；`complete` 仅表示终态，不表示成功 |
| `seq` | 执行设备序号，不因云端审批选择、通知重试或回放而递增 |
| `revision` | 云 Session Log 中对应 `device/state` 记录的持久序号；按同一云会话及 operation 比较，可能跳号，重启不归零。审批事实可在相同设备 seq 下得到更高 revision |
| `approval` | 当前审批描述，沿用已有 `approvalRequestId/title/expiresAt/options`；不再等待该审批时从完整快照中移除 |
| `approvalDecision` | 最近一次云端记录的用户选择，与任务状态独立。`outcome` 为 `selected/cancelled`；selected 带 `optionId`，新记录带 ACP option `kind`。不能假设自定义 optionId 的文字就是决定语义 |
| `approvalDecision.deliveryStatus` | `pending` 仅代表选择已持久化、应用结果未确认；`applied` 表示执行端明确回了 `applied:true`。后续 running 可能先于该回执到达，不能提前伪造 applied |
| `deliveryStatus` | 可选的产物交付状态。子轮 `succeeded` 时，`local` 表示本机已生成，`pending` 表示指定目录交付待确认，`failed` 表示交付失败。原样保存和转发，不覆盖子轮终态。取件回执可以只增加 `revision`，保持 `seq` 不变 |
| `statusOnly` | 授权撤销等场景下的最小终态；此时不附带审批或其他内容 |

快照不包含工具参数、结果正文、内部乱序缓冲、授权/取消控制字段等。旧日志可能只有 optionId，没有 kind；不要把未知旧 optionId 猜成允许或拒绝。执行设备本地处理、过期等未通过云端记录的决定，可能只有任务状态变化而没有 `approvalDecision`，不能据此编造拒绝记录。

### 发送、恢复与顺序

- 每次公开状态变化，先写入并 flush Session Log，再异步发送；无需模型再次调用 get/wait，也不需要启动一个模型轮。
- 新派发在日志中记录 `startReceiptPending`，早于接单回执到达的 running/终态先落盘，不公开。正常接受且身份一致后一次发布最新状态；明确拒绝或身份冲突不发布。进程在接单确认前重启时保留此屏障；若原派发被显式重试，则复用原 operationId 确认（load/resume 不自动重发派发，不能据此声称该窗口的卡片已自动恢复）；不凭早到事件在恢复时合成成功接单。传输明确为 unknown 且已有可信事件的既有接单确认规则仍保留。
- 本节的接单确认标记控制卡片发布，不增加用户审批、决定发送或重试的准入条件。审批继续使用原有恢复、过期、停止和决定 ACK 规则；状态订阅开关不改变这些行为。派发拒绝后的模型调度，以及进程在接单确认前退出后的自动确认机制，属于独立执行语义，不在本次状态同步修复范围内。
- 只发布已通过身份、顺序校验的状态。乱序缓冲中的未来终态不会提前显示；旧事件不能使终态倒退。相同 operation 的待发送状态合并为最新快照，**此通知不是每一次状态变化的审计流水**。
- load、冷 resume、运行中 resume，以及带游标的历史回放，会补发当前有效历史中的最新快照，`_meta.replay:true`。游标回放也包含游标之前发起但仍需更新的有效委派。不会为此执行设备工具、重发审批或调用模型；正常 resume 原有的恢复执行策略仍独立生效。
- 回放的 `revision` 来自已有日志，不因为回放本身增加。已从有效历史移除的委派不再发布；人工 Stop 仍保留该任务的真实晚到状态，不因停止自动唤醒而隐藏它。
- 历史编辑期间暂缓卡片通知，设备事件仍按原规则落日志并回执。编辑结束、有效历史协调完成后，异步补发保留任务的最新快照（`replay:true`，使用当前 `historyRevisionId`）；被删除的任务不补发。提交历史修订前失败的编辑也会补发原历史的状态；若修订已提交但运行时恢复失败，则等会话成功 load/resume 后再恢复通知。
- 消费者应按身份合并完整快照，以 revision 去重并拒绝回退；缺失的可选字段代表清除，不能深合并保留旧 approval。不要用 replay 标记降低快照优先级，也不能用“本次没收到某任务”推断删除；历史分支切换需结合原父轮可见性和 historyRevisionId。
- 单次通知发送上限 5 秒；发送失败不会撤销事件收件 ACK 或阻塞其他会话。每个 operation 最多保留一项待发标记，失败任务移到队尾，保留同任务的新状态和其他任务的待发项。发送循环从 0.25 秒开始指数退避，间隔最高 8 秒，发送成功后重置退避；每次尝试重新读取最新有效快照。会话保持开启且订阅有效时持续重试，无需新的设备事件或人工 resume。通知可能重复，消费者须按身份及 revision 幂等处理。
- 运行中 resume 采样当前轮状态后直接回包，卡片补发在后台，不因慢发送延后一个已采样的 running 回执。load/冷 resume 的补发最多等待 5 秒；预算耗尽后后台仍继续重试，回执不代表所有快照已投递。历史编辑后的补发不等待发送完成。通知重试不计入真实设备工作的 pending，不阻止空闲回收；关闭或回收会话会取消发送与退避任务；重启后的待发状态由 Session Log 在 load/resume 时重建。本协议没有业务 ACK，传输调用成功不等于后端数据库已提交，后端仍必须持久化并保证存储消费可重试。

### 2c 与桌面落地契约

1. `relay_gateway.go` 沿用扩展通知转发，仅替换顶层云 `sessionId`；`update.sessionId/turnId` 原样保留。普通工具更新仍接受当前轮校验，不借用 `session/update` 更新历史卡片。
2. `StorageHook.AgentNotifyExtension` 专门处理本通知，经账号和会话路由校验后，在原会话事务中调用 `SaveACPDeviceState`。存储消费者仅在数据库提交成功后 ACK；失败保留 Redis 投递并重试。
3. 复用 `cloud_sessions_items` 的独立 `type:"device_state"` 项，`turn_id` 为原 parentTurnId，`payload` 是完整 update。itemId 由 parentTurnId、operationId、设备子轮三元组共同生成；owner 和云会话参与数据库唯一键。仅更高 revision 替换 payload，同 revision 幂等，不改写旧工具结果、父轮状态或 B 的执行快照。无需新增数据库表或迁移。
4. 历史 messages 响应在可见父轮对象新增 `device_states:[完整 update,...]`，包括已结束父轮；数据库 `device_state` 项不混入 HTTP 普通 `items`，避免旧客户端将未知类型显示成原始协议。未包含快照时省略此字段。沿用 `repo_cloud_session.go` 的分支分页和软删除边界；未知父轮的无效通知丢弃，不阻塞其他会话。`statusOnly:true` 落库及展示均清除审批等细节。
5. 桌面主进程独立分发 `device-state`；控制器按 parentTurnId 更新原卡，不触碰当前请求的气泡和忙闲状态。实时与 HTTP 历史共用完整快照合并，revision 排序，seq 单独防回退；同 seq 的 pending→applied 仍生效。历史没有新快照时沿用 start/wait/get 结果。
6. 先部署支持持久化的后端与支持通知的 Box，再部署开启协商的桌面。旧 Box/后端不满足协商时继续旧行为；历史数据不靠文本推断终态。现存运行包必须单独更新、重启、验收。

验收覆盖：拒绝读取后继续运行/随后成功或失败、下一项审批、等待超时后晚到终态、父轮结束/Stop 后的通知、跨父轮不串卡、重复/乱序、重启与换设备、历史编辑，以及授权撤销的 statusOnly。桌面展示规则见[客户端交接](DEVICE_DELEGATION_CLIENT_HANDOFF_CN.md#委派卡片最新状态接入)。

## 3. 可靠投递和隔离

| 生产场景 | 2c 要实现的行为 |
| --- | --- |
| 注册、换设备、账号切换 | 按已认证账号与稳定 `deviceId` 绑定路由和授权。桌面另报 `deviceName`。2c 处理同账号下的重名，确保跨页返回的名称均能唯一选择设备。改名更新同一 ID 的目录记录，保留原授权。已授权用户可换设备查看同一云会话，原子任务仍路由回接单设备 |
| 接单回包丢失、先到事件 | 转发前登记设备、父会话、父轮、`operationId` 及原参数。相同 start/send/cancel 重试原样投递；相同操作 ID 携带不同内容须拒绝。事件可先于接单回执到达；两者只可绑定同一个目标。send 尤须核对请求中的本地 sessionId。cancel 用自己的操作 ID，状态事件继续引用创建子轮的 start/send ID |
| 重复、缺号、断线 | `seq` 在每个子轮从 1 开始。按子轮顺序投递，重复事件幂等确认。mock 在桌面入口遇到缺号返回 `DEVICE_EVENT_SEQUENCE_GAP`。云 Box 可暂存乱序事件，回执可带 `throughSeq,nextSeq`；从 `nextSeq` 补投，缺号补齐前不能将后续终态视为已连续交付 |
| 云连接断开或跨 Pod | 让连接持有 Pod 转发，按账号、设备或云会话维护连接归属。连接代次用于防止旧连接的 close 清掉新路由。生产收到桌面事件，应在可恢复地保存事件及投递进度后回 `recorded:true`；云 Box 确认前可重投。桌面断开不应同时销毁云会话连接。WS 连接状态可配传输层保活，无需新增业务心跳 |
| 等用户、等审批、人工 Stop | 普通云父会话仅上报 `inputRequest.question` 时沿用原桌面答复。**主助理**需要透传完整 `inputRequest` 并转发 `input.respond`，用户在主助理答复。见[委派卡片扩展](design/CLOUD_SERVICE_DEVICES_CN.md#主助理处理委派卡片)。`waiting_approval` 带 `approvalRequestId,title,expiresAt,options`（包在 `approval` 内）。2c 展示或转交状态；审批接收方见客户端交接。`succeeded/failed/cancelled/interrupted` 为终态。运行中注入结果、自然结束后唤醒、用户 Stop 后抑制唤醒均由云 Harness 负责 |
| 查询回包早于事件 | 已认证桌面的 get_turn 或 wait 可能先交付产物引用或待审批项。两者按当前账号、设备执行授权及精确子轮身份校验。查询不改变事件、取件或审批归属；原父会话可按原授权继续取件或审批。事件仍按 seq 顺序入账 |

**权限边界**　历史查看按当前账号和设备执行授权检查；任意本地聊天 ID 不构成访问凭据。`session.send` 还须具备当前设备执行授权；空闲目标启动新轮，运行中目标将补充消息注入原轮并单独回报注入结果。同账号的云会话 B 可以向云会话 A 创建的本机会话 C 追加新轮，目标可来自已授权的 `session.list` / `session.read`。设备上报能力不授予执行权，历史能力声明不授予读取或执行权。

每次接单分别绑定 `(账号, 云父会话, 父轮, operationId, deviceId, 本地 sessionId, 本地 turnId)`。B 新轮的接单、事件、结果、审批和产物交付回 B；A 的旧轮保持原绑定，晚到事件和终态补报仍回 A，不把 C 整体改绑给 B。同账号且持有效设备执行授权的云会话可用精确 `(deviceId, sessionId, turnId)` 查询旧轮的 get_turn 快照，也可用 wait 等待该轮；审批和取件仍检查具体子轮的父会话归属。cancel 校验当前账号、目标设备执行权及精确子轮身份，允许同权限云会话取消另一父会话的轮次；不转移结果或产物归属。审批 ACP 应答回到发卡的云 Harness；Harness 使用云身份下发设备决定，2c 校验云身份及完整目标后向原设备转发，云模型没有审批工具。

**父轮何时继续**　`recorded:true` 确认事件已由该跳接收。2c 可据此推进投递进度；父模型是否已读由 Box 单独记录。父轮运行中，Harness 在后续模型请求中提供未消费的子轮状态，完整的 `get/wait` 结果已在上下文时复用该结果。Box 在模型响应落盘后记录消费回执，没有待确认项时跳过历史摘要计算。2c 原样转交桌面产生的快照、事件和序号。

发起委派的父轮自然结束后，未消费的等待状态或终态可触发一个新的运行时父轮。父会话正在等自己的用户答复时，Box 先保留设备结果；用户手动停止某一父轮时，只取消该轮派发的子轮，其晚到事件照常记录并抑制自动唤醒。Backend 收到上述回执时，继续转交事件和展示状态，无需构造用户 prompt。

## 4. 接手顺序和验收

协议联调时，分别截取 Box 发出和桌面收到的五种执行请求，断言两跳的 `method`、`params.operation` 和 `operationId` 一致。验证旧执行名返回“不支持操作”；只声明 `session.history` 的设备应拒绝执行操作，同时仍能读取已授权的历史。状态事件继续携带原 start/send 的 `operationId`，用于关联目标子轮。

1. **打通单实例**。接入生产鉴权与注册回执，先跑通 `list → start → accepted → running → succeeded`。保留方法前缀，先在云侧维持一个独立于观看端的连接。
2. **补可靠性**。落地操作幂等、子轮归属和待投递事件；验证发出前断线返回 not_sent、丢接单回执返回 unknown 且重试只执行一次、重连不重复交付。生产持久化与多 Pod 连接归属是后端交付项。
3. **联合验收**。令云会话连接在 Pod A、新设备观看连接在 Pod B；原桌面断线再上线后，用户仍看到同一任务结果。验证同账号新云会话可续发已完成的本机会话，也可向运行中轮次补充消息；补充回执只在实际注入后成功，原轮结果和迟到事件仍回原父会话。验证有执行授权的跨父会话可定向取消原轮，跨账号或缺授权时拒绝；其他忙碌状态仍返回 `SESSION_BUSY`。超时不取消，晚到回执不唤醒已手动停止的父轮。
4. **本地复现**。在独立 `device-delegation-mock` 仓执行 `npm ci`、`npm test`。`server.mjs` 提供测试传输，`broker.mjs` 处理设备路由和审批请求归属校验，`device-registration.mjs` 处理设备注册。wait 由桌面处理，mock 负责转发。`_mock/cloud/register`、`_mock/events` 和 `/rpc` 是调试接口。两端整链复用这一个服务；桌面脚本保留丢包注入、SQLite 和回放断言。环境变量及证据读取方法见[桌面整链入口](DEVICE_DELEGATION_CLIENT_HANDOFF_CN.md#桌面整链入口)。

Box 侧字段和恢复规则见[设备委派协议说明](DEVICE_DELEGATION_LOCAL.md)。

## 文件服务对接

1. **沿用设备请求转发。** 云 Harness 从会话 `cwd` 得到工作区名，在 `artifact.upload` 请求带上 `params.workspaceId` 和 `args.destinationDir`。2c 沿用账号鉴权和目标设备路由，原样转发。普通 start/send 只派发任务。指定 `artifactDelivery:"cloud"` 时，Harness 在派发请求带上工作区，桌面使用默认交付目录。
2. **按身份和具体版本取件。** 从登录账号、云父会话、设备、本地子会话和子轮定位清单，再按 `artifactId` 取件。源设备和查看会话的设备可以不同。调用方已收到 `cloudFileRef` 时可直接访问云文件；新发出的取件 RPC 均转源设备，写入前确认离线则回 `DEVICE_OFFLINE`。桌面保留取件 ID 和原始修订的关联。面向用户的取件入口也校验其对父会话的访问权限。
3. **区分子轮完成与文件交付完成。** 只需摘要时，终态可带仅有 `deviceId,artifactId,name` 的引用。指定 `artifactDelivery:"cloud"` 后，上传中的快照为 `running`、`deliveryStatus:"pending"`、`complete:false`。全部文件都有文件服务确认的 `cloudFileRef` 后才返回成功。没有可交付文件时，桌面按客户端协议上报 `failed` 和具体错误；Box 收到矛盾的 `succeeded` 且 `artifactRefs:[]` 或省略 `artifactRefs` 时，将其投影为 `failed`、`deliveryStatus:"failed"` 和 `NO_DELIVERABLE_ARTIFACTS`，不无限等待或误报成功。桌面上报的其他交付失败保留其 `error`。独立 mock 向桌面转发取件的超时为 120 秒，Box 为该 RPC 预留 130 秒。
4. **合并终态后的补报。** 桌面以同一子轮、原 start/send 的 `operationId` 和更高的 `seq` 上报累计清单。2c 可靠转交累计清单。桌面和父 Harness 按原 `artifactId` 合并新增引用，校验设备和文件名，保留原结论、摘要及先前引用。未知条目或冲突的云引用须拒绝；重复事件可幂等确认。这样同一子轮后续的 get/wait 能读到云引用，已消费的完成结果不会再次唤醒父轮。

取件请求、成功回包、文件服务路径和桌面重启后的恢复规则见[客户端产物交付](DEVICE_DELEGATION_CLIENT_HANDOFF_CN.md#设备产物按需交付)。后端验收可分别运行 `--artifact-required` 和 `--artifact-later`，核对上传期间等待、跨父会话取旧轮产物被拒绝、终态补报、已有云引用离线可用，以及新取件在源机离线时返回投递错误。跨父会话续发的新轮产物按本轮绑定交付至新父会话的云工作区。
