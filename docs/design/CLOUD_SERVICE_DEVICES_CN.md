# 云沙盒作为设备参与委派

[助理整体设计](CLOUD_SERVICE_CN.md) · [双向 ACP 与运行](CLOUD_SERVICE_OPERATIONS_CN.md) · [既有设备委派约定](../DEVICE_DELEGATION_BACKEND_HANDOFF_CN.md)

**共享工具与本地模拟已接入，生产 2c 路由、真实开机与执行端回执尚待联调。** 普通 Box-Agent 与 Assistant Service 使用同一套设备工具。云沙盒是 2c 提供的可自动启动设备。上下文里已有明确设备时按名称委派，未知目标再查目录。需要等待开机时，一次委派最多等 **30 秒**，拿到真实的会话、轮次和受理回执即返回。任务完成另行通知。

## 1. 同一套工具，两种宿主

~~~mermaid
flowchart LR
    ordinary[普通 Box-Agent] --> tool[共享 DeviceTool 与 TOOL_NAMES]
    assistant[Assistant Service] --> tool
    tool --> common[DeviceDelegations · 选择、授权预检、委派、回执]
    common --> acp[普通宿主 · ACP 适配]
    common --> rpc[助理宿主 · 用户专属 WebSocket 上的 ACP]
    acp --> router[2c 设备目录与路由]
    rpc --> router
    router --> sandbox[云沙盒设备 · 按需开机]
    router --> desktop[已注册桌面设备]
    sandbox --> cb[统一的受理回执和后续事件]
    desktop --> cb
    cb --> common
~~~

图中展示经过 2c 的路径。同机宿主仍可直连本机。两条线共享工具实现与业务规则，运行时分别加载各自的宿主适配器。

| 位置 | 改造边界 |
| --- | --- |
| [device_delegation.py](../../box_agent/device_delegation.py) | 用同一个工厂从 `TOOL_NAMES` 注册同一类 `DeviceTool`。由 `DeviceDelegations` 处理模型发起的设备操作，复用名称解析、授权预检、操作记录、回执校验、等待、取消及模型视图。新增可自动启动的判断和分场景超时。 |
| [普通 ACP 入口](../../box_agent/acp/__init__.py) | 已有 `ext_method`、授权卡、状态通知、Session Log 和工作区解析沿用原路径。保留普通会话的能力开关和同机路径。 |
| [助理工具](../../box_agent/cloud/profile.py) 与 [运行时](../../box_agent/cloud/runtime.py) | 将共享工具绑定到当前主会话、Run、Session Log 和 2c 适配器。记忆和计划也通过共享工厂装配，详见[宿主分工](CLOUD_SERVICE_CN.md)。 |
| [助理委派存储](../../box_agent/cloud/delegation.py) 与 [CloudACPConnection](../../box_agent/cloud/rpc.py) | 复用 `DeviceDelegations` 的请求回调。共享委派生成操作号并写 Session Log。PostgreSQL 保存操作记录、待核对的 RPC、异步回执快照和已处理的设备事件序号。换实例后沿用原操作号核对，禁止按文字相同重新执行。 |
| 2c | 统一设备视图，校验用户、设备、能力、授权及操作幂等。只在服务端将设备 ID 解析到桌面通道或云运行时。处理开机、跨实例路由、回执与失败。助理不接触沙盒实例、地址、路径或生命周期接口。 |

### 连接和回执

2c 通过 `POST /internal/assistant/initialize` 让选中的实例反向连接，也可直接连接 `/acp/ws`。两种方式都用[同一套鉴权和握手](CLOUD_SERVICE_OPERATIONS_CN.md#2c-生产输入)。一条助理连接只绑定一个用户的一个主会话。助理与沙盒分别管理连接，使用同一套 ACP 消息代理。

1. 助理将 `_device/request` 和 `session/request_permission` 存入 Outbox，经[当前连接](../../box_agent/cloud/transport.py)发送。2c 根据作用域和操作号去重。设备接单需有原请求 id 对应的 JSON-RPC 应答。
2. 2c 以已验证的连接 scope、请求 id 和 `params.operationId` [校验派发写权](CLOUD_SERVICE_OPERATIONS_CN.md#派发写权校验)。授权仅对原请求及其短时窗口有效。拒绝、超时或连接失效时停止派发。遇到结果不明的外部操作，核对已发生的业务事实。
3. 2c 校验回应方与原请求，恢复原始 id 后回复。进度和结果使用带独立 id 的 `_device/event`，以 `operationId` 和 `seq` 标识业务进度。后台模型授权的 `triggerEventId` 取 `digest("device", operationId, seq)`，以通过校验且连续处理到的序号为准。重复送达的 RPC id 不参与授权身份计算。例如，对 UTF-8 紧凑 JSON 数组 `["device","start-1",2]` 计算 SHA-256，结果为 `c579e97e2e37c9ec95a10a48d1e97f77a2863f5d092e724f785a27229f881193`。

### 工具定义

- 共用 `device_list`、`session_list`、`session_read`、`session_start`、`session_send`、`session_get_turn`、`session_wait`、`session_cancel`。CloudService 用 `on_demand=False` 直接提供当前可用的工具，不依赖桌面端的 `tool_search`。设置 `allow_pickup=False`，不注册 `device_artifact_upload`。已发布的成果通过 `artifact_get` 兑换授权引用，禁止向 Worker 本机取件。
- 保留单独的只读 `session_search`。2c 必须在服务端限定为已授权的设备执行任务索引，按权限返回设备、执行会话与主题。禁止接入助理展示历史。助理拒绝将主会话作为执行目标，`session.read` 和 `session.get_turn` 只允许读取授权执行任务。检索结果不能代替首次派发所需的设备发现。
- `session_start` 要求 `deviceName`、单行非空白 `title`（最多 32 个字符）和非空白 `instruction`（最多 4096 字符）。可选 `artifactDelivery: "cloud"`。后者约束**输出**交付，须有 `artifact.upload` 能力，保留原交付确认规则。禁止模型传 `target`、工作空间、超时、开机标志或操作号。
- **输入**附件沿用已授权引用。把原型的可选 `artifacts` 放入共享定义的能力扩展，仅在宿主支持引用传递且当前有合法引用时暴露。2c 校验引用归属，旧执行端不能传递时明确报错，不静默丢附件或把路径拼进指令。未携带附件时工具结构和既有定义相同。
- `session_send` 复用设备选择器与既有 `sessionId`。空闲时开启新轮，运行时补充。`session_wait(targets, timeoutMs)` 保留设备、会话和轮次，默认 30000 毫秒，0 表示立即查询，最多 60000 毫秒。长任务优先等待事件唤醒，避免反复查询。`session_cancel` 绑定原设备、会话和轮次，由宿主解析操作号。

## 2. 发现设备

**2c 返回给宿主的示例**。其中 `autoStartOnDispatch` 是拟新增的只读可选字段，缺省为 false。它描述离线接单能力，仅由 2c 根据受管设备身份生成，忽略客户端自报值。

~~~json
{
  "devices": [
    {
      "deviceId": "managed-01",
      "deviceName": "云沙盒",
      "online": false,
      "autoStartOnDispatch": true,
      "capabilities": ["session.execute", "session.history"],
      "authorization": {"execute": true}
    },
    {
      "deviceId": "desk-1",
      "deviceName": "办公电脑",
      "online": true,
      "capabilities": ["session.execute", "session.history", "artifact.upload"],
      "authorization": {"execute": true}
    }
  ],
  "nextCursor": null
}
~~~

- 开通云执行的用户即使从未开机或实例已回收，首屏也能查到该设备。查询只读，不开机。2c 按账号及当前授权范围分配稳定设备 ID，运行时重建不换 ID。同一目录显示名唯一，保留受管设备名称，避免与桌面重名。名称只用于展示和选择，路由与鉴权使用稳定 ID。
- 2c 在现有桌面目录上合并受管设备，首屏预留位置，后续游标只前进已返回的桌面条数。覆盖 `limit=1`、无桌面和重名场景。云端在线状态取实际运行时及网关可达性。未能获取状态用 `null`，不能把未知写成在线。
- 模型看到的目录沿用 `model_target` 投影，向模型只提供名称。只有可信的请求来源能标记 `isCurrent`。对“这台电脑”优先使用该标记，不能将当前用户的来源设备与执行 Agent 所在实例混为一谈。普通沙盒内执行 Agent 的目录过滤自身，避免向自己递归委派。
- 普通 BoxAgent 与助理共用 `DeviceNames`。所有按设备操作的模型工具都要求 `deviceName`，包括 `session_wait.targets[]` 中的每项。工具回执、会话列表、助理搜索、事件与运行快照使用同一名称。仅有 ID 的旧记录在没有可用名称时显示 `设备-` 加设备 ID 的 SHA-256 前 12 位十六进制字符。该名称只在目录、已授权搜索或原委派记录绑定的范围内解析。歧义时拒绝派发。
- **按上下文发现设备。** 已有唯一匹配的设备名时，助理可以直接新建任务。首次遇到未知目标、名称不唯一或用户要求最新状态时才调用 `device_list`。目录可翻页。当前没有任何已知设备时，[模型请求](../../box_agent/cloud/context.py)暂不展示 `session_start`，发现设备后在下一次模型请求中展示。工具仍由共享工厂注册。普通问答不会触发设备查询。
- 续接有明确回执的会话时沿用原设备绑定，按需刷新状态和授权。改名不换设备，缺失或撤权不改派。多台符合要求的设备、多项都匹配的任务分别澄清。用户只说“那个分析”且存在两个候选时，允许只读定位，不能向候选下发修改、暂停或等待澄清指令。用户明确要求两项都改时允许分别续接。
- **只复用身份。** 设备来自同一作用域的已绑定任务、有效历史中成功的 `device_list` 回执，以及 2c 已提供的结构化设备信息。快照的 `knownDevices` 最多展示 24 个名称。模型看不到底层 ID。用户文字、搜索命中、压缩摘要都不能作为新委派的设备凭据。没有新增独立设备表，也不要求 2c 每轮下发完整目录。
- **宿主核验。** 历史设备只保留 ID 与名称的对应关系。实际下发时，宿主复用设备授权预检，经 `_device/request` 核对设备身份、能力、在线状态和权限。如果同名设备出现在其他分页，也要拒绝按旧名称新建。预检可以产生 `operation=list`，不占模型工具轮次。当前目录里所有可选设备都不支持产物上传时，新建工具省略可选的 `artifactDelivery`。详见[跨轮回归](../../tests/cloud/test_context_devices.py)。

### CloudService 的可选设备能力

2c 在可信设备目录逐项声明能力。下列字段是助理宿主的协商约定，已在本地模拟链路实现。生产启用前，2c 应核实目标执行端版本和当前授权，转发时再次校验。设备名称、历史接单或用户输入都不能授予能力。普通客户端沿用原协议。

| 目录字段或能力 | CloudService 行为 |
| --- | --- |
| `deviceVersion` | 可选，非空、最多 128 字符，与外层 ACP 的 `version: 1` 分开。版本号不授予权限。旧目录缺少此字段时沿用原有标题传输。已提供版本时只对声明 `session.start.title` 的设备发送标题。版本无效时拒绝派发 |
| `session.start.title` | 已提供版本的设备仅在声明该能力时才收到 `args.title`。其他已知版本的线包省略标题，原任务指令与本地标题保留。失败后禁止改参重派 |
| `session.artifacts` | 只允许传入本轮已授权的不透明附件引用，缺少能力时整个派发失败。输出上传仍使用原有的 `artifact.upload`，两者独立 |
| `input.respond` | 原操作登记时记录协商结果，换实例后仍按原任务判断。无能力证据只转达问题摘要，不生成可操作的答复卡，不改发新任务。2c 在答复生效时复核设备版本、原卡、付款方和执行权 |
| `device.operation.get` | 2c 支持在 ACP 回执和可信执行事件都缺失时按原操作号核对委派。旧端仅沿原 ACP 回执与设备事件收敛 |
| `session.pause`、`session.resume` | 独立协商，均要求已绑定的执行子轮。先复核在线与执行授权，任一缺失均拒绝。暂停或恢复失败不能转为取消 |
| `artifact.get` | 仅取回本人当前作用域、已完成子轮所发布的成果引用。每次重新核对设备授权并由 2c 授权兑换，不触发上传 |

**任务控制。** 模型工具 `session_pause` 和 `session_resume` 使用原 `deviceName`、`sessionId`、`turnId`。CloudService 核对已受理子轮，沿 `_device/request` 发送原 `deviceId`、本次 `operationId` 以及 `args.{sessionId,turnId,parentOperationId}`。恢复还须带上暂停回执的 `checkpointId`。执行端以原操作号幂等处理，明确拒绝返回 `applied=false`。成功回执必须回显设备、子轮和两个操作号。

| 操作 | 成功回执的额外字段 | 约束 |
| --- | --- | --- |
| `session.pause` | `applied=true`、`status=paused`、`quiescent=true`、非空 `checkpointId` | 执行端停止发起新动作并持久化恢复位置后才能确认。普通 running 进度不能解除暂停 |
| `session.resume` | `applied=true`、`status=running`、`resumedFromCheckpoint=true`、相同 `checkpointId` | 从原位置继续，不重复已完成写入。已完成、已取消或取消中的任务不会被迟到回执重新打开 |

未确认的控制保留原操作，不重派。CloudService 复核原回执，连续失败按 2、10、60、300 秒退避，随后每 50 至 70 分钟随机回查。每页先查到期最早的 32 项。真实暂停与恢复仍须执行端实现并验证。

**回执缺失。** 后台先核对原 ACP 回包，仅对已声明 `device.operation.get` 的未决 `session.start` 和 `session.send` 追加 HTTP `operation.get`。查询的 `params` 只有原 `operationId`。2c 必须复查调用方、scope、原 Run、操作归属和当前授权。响应沿用请求的外层查询标识，在 `result` 中返回 `state=recorded`、原 `operationId`、`method`、`runId` 和原受理回执 `result`。仅在设备、子会话、子轮及关联均有效时补齐绑定。未知、缺失或矛盾证据保留待核对，不能用可见聊天历史推断接单。

**成果访问。** 先从原执行轮的 `result.artifactRefs` 选定 `artifactId`。模型工具 `artifact_get` 接收原设备名、子会话、轮次、成果 ID 和 `action=preview|download`。服务通过既有 HTTP `artifact.get` 请求发送 `deviceId`、`sessionId`、`turnId`、`parentOperationId`、`artifactId` 和 `action`。2c 回显绑定并提供 `reference` 和带时区的 `expiresAt`。引用仅可含字母、数字、下划线及连字符，最多 512 个字符，有效期不超过 15 分钟。它是 2c 内部定位符，不能充当下载凭据。客户端收到的工具回执只含 `name`、`action`、`reference`、`expiresAt`。模型只看到授权结果和文件名、动作。2c 必须在每次预览或下载时重新鉴权，撤权立即拒绝旧引用。尚未绑定的独立任务、无清单的本地文件和未接入的 MCP 成果无法通过此接口获取。

[设备能力与失败回归](../../tests/cloud/test_device_capabilities.py) · [模拟终端验收](../../tests/cloud/test_mock_client.py)

### 提供给模型的 session_start 说明（中文）

> 为新任务提供简短的独立会话标题。用户要求立即启动时，让执行端查找所需文件和细节。上下文已有唯一设备名就直接使用，缺少目标时用 device_list 查找。用户说“这台电脑”时选 isCurrent 标记的设备。多个设备符合要求且用户未指定时先询问。设备须支持 session.execute，授权由宿主处理。在线设备可直接委派。离线设备仅在 autoStartOnDispatch 为 true 时可以委派，平台会自动启动，直接发送一次即可。拿到 accepted 只表示接单，完成结果稍后送达。已有任务的追加要求使用 session_send。

~~~text
用户       在云沙盒里按地区统计销售额，再让办公电脑整理下载目录的发票。
助理       device_list({})
工具       云沙盒离线且可自动启动，办公电脑在线，两者支持执行。
助理       session_start({"deviceName":"云沙盒","title":"地区销售统计","instruction":"按地区统计销售额"})
助理       session_start({"deviceName":"办公电脑","title":"下载目录发票整理","instruction":"在本机整理下载目录的发票"})
工具       两条独立回执，按各自设备、会话和轮次绑定，允许乱序到达。
~~~

## 3. 开机与接单共用 30 秒

~~~mermaid
sequenceDiagram
    participant A as 助理
    participant T as 共享 DeviceTool
    participant B as 2c
    participant C as 云电脑
    A->>T: device_list
    T->>B: _device/request · list
    B-->>T: 云沙盒离线，可自动启动
    T-->>A: 可委派设备目录
    A->>T: session_start，设备名、会话标题和指令
    T->>T: 解析设备、预检授权、记录操作号
    T->>B: _device/request · session.start，设备 ID、操作号、args.instruction，兼容时带 args.title
    B->>B: 重验授权、去重、检查实时在线状态
    opt 需要启动
        B->>C: 确保用户运行时及网关就绪
        C-->>B: 就绪
    end
    B->>C: 创建执行会话并提交首轮
    C-->>B: 已接单，可关联实际会话与轮次
    B-->>T: accepted，deviceId、sessionId、turnId
    T-->>A: 已受理，展示设备名及真实会话和轮次
    Note over T,C: 以上开机及接单合计最多 30 秒
    C-->>B: 后续进度、等待或终态
    B-->>A: _device/event 经收件箱按原绑定投递
~~~

| 设备状态与操作 | 行为 |
| --- | --- |
| 在线设备 | 直接派发，正常接单仍用现有 10 秒。 |
| 离线，可自动启动，且本次为新建或需要恢复运行时的续接 | 临时将本次请求的接单超时改为 30 秒。由 2c 启动并等待接单。已就绪时直接派发。 |
| 离线且未声明自动启动 | 沿用 `DEVICE_OFFLINE`，确认未发送。不能改派其他设备。 |
| 状态未知或目录过期 | 刷新目录。仍未知时只反馈该操作无法确认。2c 发现在线快照过期且尚未发送时返回可重新发现的明确错误，不能在旧的 10 秒请求之外悄悄派发。 |
| 查目录、查历史、等待、取消、取件 | 不因查询或控制而开机，不继承开机超时。沿用各自原有的超时和取消语义。 |

**超时如何落实**

1. 共享授权预检 `check_grant` 仅为上述可启动操作放行离线状态。能力、授权、租户、工作空间和当前写者仍需校验。用户交互授权独立于开机计时。2c 以受信目录为准，缺失或撤销授权时不得开机。
2. 共享层 `DeviceDelegations` 按单调时钟建立一次派发截止时间。[助理反向 RPC](../../box_agent/cloud/rpc.py) 持久化原始请求的截止时间和写者代次。排队、开机、建会话和接单共享预算。2c 在真正接单前通过原始 RPC id 和操作号核验写权与剩余预算。模型无权设置期限。
3. 2c 以账号和运行时合并同时到达的开机请求，分别保留每个任务的操作号和接单期限。开机后再次校验身份及停止状态。复用现有云端运行时、网关和会话创建路径，续接时恢复原会话。等待中 Worker 保持续租和取消能力，不持有数据库事务或连接，不阻塞其他主会话。
4. 只有执行端已接收工作并建立真实绑定时才返回设备受理结果 `status=accepted`。开机、创建会话和网关回显都不能证明已经接单。开机耗时 22 秒、接单再需 3 秒时约在第 25 秒返回，任务可以继续运行数分钟。
5. **30 秒到期**。确认尚未派发时，2c 关闭本次投递并返回 `delivery=not_sent`，后续开机完成也不得补发。若已发送但回执未知，或调用方无法判断发送状态，返回 `DEVICE_DELIVERY_UNKNOWN` 与 `delivery=unknown`。沿用原操作号关联原 ACP 应答或可信的迟到设备事件核对，禁止另建会话或盲重试。已建会话尚未投递时保留其关联供核对。明确停止优先，迟到接单按原操作处理停止。单项失败不终止整个主 Run。

## 4. 数据边界与协议变更

| 边界 | 设计 |
| --- | --- |
| 模型工具 | 共享一份 Schema 和工具实现。模型按 `deviceName` 选择设备，宿主核验设备身份、权限和能力后发送真实设备 ID。 |
| **ACP 设备目录** | 在 `_device/request` 的 `operation=list` 结果中增加可选 `devices[].autoStartOnDispatch`。不新增开机方法，不增加模型传入的设备类型。旧客户端忽略额外字段，旧目录按不可自动启动处理。注册端与普通桌面无需声明此字段。ACP 路径由 2c 按受管设备及其在线状态设置等待上限，沿用连接和请求取消机制，无需模型或客户端传超时参数。 |
| **ACP 接单确认** | 既有设备受理结构沿用。云端 ACP v1 的 `session/prompt` 最终响应表示执行结束，不能拿它同步等接单。2c 应从执行端获得可核对的受理证据，例如绑定本轮且非回放的执行端进度或成功终态。不得采用 2c 自己回显的用户消息。若现有链路缺少及时证据，建议仅为委派轮在输入持久接收后复用 `_session/state_update` 的 running 通知。此时属于 **ACP 行为扩展，需联调确认**，普通轮保持原逻辑。 |
| **ACP 附件** | 原有 `artifactDelivery` 不变。若已授权的输入引用需要跨端传到旧桌面，先核对现有资源通道。确需增加 `args.artifacts` 时仅按协商能力启用，单独评审。 |
| 助理与 2c | 复用 `_device/request` 的 `params.operation`、`params.deviceId` 与 `params.args`。父会话取 `params.sessionId`，子会话取 `params.args.sessionId`。授权用 `session/request_permission`，回传选择用 `permission.apply_decision`。 |
| 持久化与通知 | 委派按作用域及操作号去重，绑定 `deviceId + sessionId + turnId`。稳定绑定持久化后才能发布受理。执行事件校验设备、会话、轮次、操作号及递增序号。进度事件先于接单回执时按原委派归并。正式汇报按[后台 turnId 核对](CLOUD_SERVICE_SCHEDULE_NOTIFICATIONS_CN.md#后台汇报核对)。 |

### 主助理处理委派卡片

**交互入口。** 用户在主助理对话中操作。无论任务运行在云沙盒还是本地电脑，执行端负责校验和继续原任务。客户端应在卡片上显示设备和任务来源。一次有效操作后，同步关闭所有终端上对应的待办，原执行会话只展示进度。

| 任务需要用户做什么 | 主助理发给客户端 | 沿原委派链路返回 |
| --- | --- | --- |
| 批准或拒绝操作 | `session/request_permission` | 原请求的 ACP 应答，随后发出 `_device/request` 的 `permission.apply_decision` |
| 选择 PDF、填写项目号等 | `session/update` 的工具卡片，沿用普通 Ask User 的 `rawOutput` | 新一轮 `session/prompt._meta.userDecision`，随后发出 `_device/request` 的 **新增操作** `input.respond` |

**ACP 扩展一，执行端补充待答内容。** 2c 复用原父会话路由，向主助理转交 `_device/event`。保留原逻辑子轮 `turnId`。每次继续后再提问，`continuationOfTurnId` 更新为实际暂停的上一轮 ACP ID。文本输入卡若缺少独立请求 ID，取原工具调用 ID。仅支持上报 `question` 的旧端可同步问题摘要，无法从摘要生成可操作卡片。灰度时需先确认端到端支持。

```json
{
  "jsonrpc": "2.0", "id": "evt-2", "method": "_device/event",
  "params": {
    "version": 1, "sessionId": "assistant-1",
    "event": {
      "deviceId": "desktop-a", "sessionId": "work-1", "turnId": "t1",
      "operationId": "start-1", "seq": 2, "status": "waiting_input",
      "inputRequest": {
        "question": "需要哪种格式？", "toolCallId": "call-4", "continuationOfTurnId": "t2",
        "rawOutput": {
          "type": "user_decision_request", "schemaVersion": 1, "status": "waiting",
          "question": "需要哪种格式？", "requestId": "format-1", "decisionKind": "delivery_format",
          "options": [{"id": "pdf", "label": "PDF"}, {"id": "doc", "label": "Word"}],
          "allowFreeform": false
        }
      }
    }
  }
}
```

CloudService 校验委派归属、付款绑定、进度序号和卡片字段。依据原操作和问题快照生成主会话唯一的 requestId 和 toolCallId，在同一事务写入待答记录和 Outbox。相同问题重报只展示一次，选项替换后旧卡失效。两台设备可以使用相同的本地 ID。多选或预览需要 2c 在可信路由启用 `richCards=true`。委派问题必须由用户手动提交。

**ACP 扩展二，原设备接收答案。** 主助理收到[标准卡片答复](CLOUD_SERVICE_OPERATIONS_CN.md#ask-user-对接)后，只按数据库绑定还原目标和原始 ID，拒绝过期、已停止、已答或取消中的问题。提问和答案转发均不调用主助理模型。下例中外层 `operationId` 对应本次答复，`parentOperationId` 指向原委派。无需新增 HTTP 接口或模型工具。

```json
{
  "jsonrpc": "2.0", "id": "rpc-7", "method": "_device/request",
  "params": {
    "version": 1, "sessionId": "assistant-1", "deviceId": "desktop-a",
    "operation": "input.respond", "operationId": "answer-7",
    "args": {
      "parentOperationId": "start-1", "sessionId": "work-1", "turnId": "t1",
      "continuationOfTurnId": "t2",
      "userDecision": {
        "requestType": "decision", "requestId": "format-1", "toolCallId": "call-4",
        "decisionKind": "delivery_format", "selectedOptionId": "pdf", "trigger": "user"
      }
    }
  }
}
```

1. **2c 待接入。** 校验账号、主会话、执行授权和原委派绑定，按操作号去重，路由到原设备。保存主会话卡片及其状态，支持重连和多端同步。不得信任客户端传入的目标设备或子会话，也不能把选择卡用于授权。
2. **执行端待接入。** 桌面复用 `DecisionResolutionService`，云沙盒接入同样的 ACP 续接流程。原子认领原待答，核对实际等待轮及工具调用，在同一执行会话构造带 `deviceDelegation` 和 `userDecision` 的新一轮 `session/prompt`。不得通过普通 `session.send` 另开任务。
3. **回执。** 原问题已受理才返回 `{"jsonrpc":"2.0","id":"rpc-7","result":{"applied":true}}`。任务完成另走原进度事件。明确 `delivery=not_sent` 时可让用户重新提交。回执未知时保留认领，接管者只核对原请求，禁止再次下发。

[主助理路由与并发测试](../../tests/cloud/test_delegated_ask.py) · [真实执行端 ACP 续接测试](../../tests/cloud/test_device_input_continuation.py) · [跨实例连接及写权测试](../../tests/cloud/test_connections.py) · [反向 RPC 测试](../../tests/cloud/test_reverse_acp.py)

### 代码依据与交付顺序

本版按 [CloudService 工具装配](../../box_agent/cloud/profile.py) 和 [2c 接入任务](CLOUD_SERVICE_2C_CN.md)核对。真实设备与生产授权仍需联合验证。

1. **2c 先提供设备目录及受理路径**。复用 `internal/biz/sub_agent_device.go` 的 `List` 和 `internal/pkg/acp/relay_devices.go` 的目录投影。为受管设备合并云端可达性。复用 `internal/setup/cloud_agent.go` 的启动入口、`EnsureBoxUserRuntime`、网关就绪检查和 `relay_gateway.go` 的 `NewSessionCallback` 真实绑定。助理 ACP 接入按可信 scope 鉴权，不能把主助理 ID 冒充已绑定的云会话。现有 `AgentCallExtension` 对设备目录有专门处理，仍需接入无前端连接的委派及回执路径。
2. **共享工具与助理宿主**　[设备委派](../../box_agent/device_delegation.py)与[共享工具测试](../../tests/cloud/test_shared_capabilities.py)覆盖定义、授权、回执、停止和超时核对。依照[助理契约](../../box_agent/cloud/contracts)、[委派测试](../../tests/cloud/test_delegation.py)与[运行时测试](../../tests/cloud/test_runtime.py)验证原始绑定和回执。无法确认时保留待核对结果，禁止按显示名猜测或重派。
3. **模型验收**　联合验证 2c 测试对端的目录和接单回执、[场景集](../../tests/cloud/assistant_cases.json)与[判定器](../../tests/cloud/evaluate_assistant.py)。核对实际工具调用顺序和服务端操作记录，按模型及服务版本分别记录[验证结果](CLOUD_SERVICE_VALIDATION_CN.md)。

| 重点场景 | 可观察的验收标准 |
| --- | --- |
| 首次云端委派、两台设备并行 | 无已知设备时先 list 后 start，已有目标可直接 start，查目录不启动。五条消息拆三项可复用一次列表，两个云任务各有自己的会话，同一次冷启动只触发一次开机。 |
| 设备边界 | 普通离线桌面、伪造自动启动标志、缺少权限、能力不符、设备重名、游标翻页、原设备改名、实例回收后重建均不会误派。 |
| 接单预算 | 用可控时钟验证 10 秒以上且 30 秒以内接单成功，超过限时按发送证据区分未发送与未知。分别测试 WebSocket 写入超时和设备接单超时。普通在线请求仍按 10 秒，已接单长任务不受 30 秒限制。 |
| 停止与接管 | 等待开机时取消、失租换实例、接单响应丢失、迟到事件及并发重复请求，最多一次有效派发。不能确认的结果可核对。 |
| 任务与文件 | 确认后才向选中设备续接，多候选歧义时无写入。输入附件授权与输出文件回传分别验收。旧版设备列表、普通 ACP 和同机调用不回归。 |
