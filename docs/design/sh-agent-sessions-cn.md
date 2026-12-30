# SH 助手的实例生命周期与历史对话

依据 [box-agent-backend 概要设计](https://sensetime.feishu.cn/wiki/BU9rwkfYOiNhw3k05i3ckZNpn0d)。目标是通过 ACP 支持列表搜索、只读分页和按需恢复。当前已支持列表搜索和 `session/resume` 只读分页。普通恢复沿用原有的会话重绑和运行中重连行为。Go 服务的部署、身份认证和进程管理属于对接前提。

## 单机部署与数据边界

- Web 和桌面端通过 WebSocket 连接 Go 服务 box-agent-backend。该服务直接通过 stdio 启动本机 [Box-Agent](../../box_agent/acp/server.py)，无需单独部署 Gateway。它管理用户、工作区、Agent 进程、Skill 和 MCP，维护临时路由、订阅和短期补发缓存。
- 每个活跃用户独享一个进程。同一用户多个页面复用该进程，不同会话可以并发。同一会话可多端查看，只有当前写入端可提交、取消和审批。后端按身份和会话分发事件，映射各连接的 JSON-RPC 请求 ID，并将响应发回原页面。
- 宿主在启动前为每个可信身份指定独立、持久的 [BOX_AGENT_HOME](../../box_agent/user_paths.py)。查询范围是整个进程所属的数据目录。不得将不同用户路由到同一配置目录。目录配置无法替代系统账号或容器的文件与命令隔离。
- 工作目录为 `/data/box-agent/{user_id}/workspace/{workspace_id}/`。项目上传文件放在工作区的 `uploads/` 下。用户的 `BOX_AGENT_HOME` 为 `/data/box-agent/{user_id}/home/.box-agent/`，包含 config、skills、connectors、sessions 和 memory。同一用户多个会话可以共用工作区。后端根据登录身份校验工作区，将受控绝对路径作为 cwd 传给 Agent。会话文件、运行配置、工作文件分开保存。前端原样沿用 Agent 返回的 sessionId。配置显式 BOX_AGENT_HOME 时，[启动配置](../../box_agent/config.py) 中的默认 agent.workspace_dir 应位于该目录内。业务工作区通过 session/new 或 session/resume 的 cwd 单独指定。
- [Session Log](../../box_agent/session_log.py) 是唯一持久会话状态来源。用户文件及会话数据跨实例保留。后端无需另存聊天正文或会话映射。授权凭证按当前登录态获取，不能从历史重建。

### SH 实例的生图能力

客户模型网关不提供生图服务。部署时在 **Box-Agent 进程**设置 `BOX_AGENT_IMAGE_GENERATION_ENABLED=0`，更新后重建用户实例。该开关优先于已配置的生图地址，关闭内置生图和生成式改图、已知 MCP 生图工具（`generate_image`、`seko_generate_image`）。读图、搜图、图表和已有素材排版继续可用。未设置时沿用原有行为，私有化标识本身不关闭生图。

这是工具与提示词的能力控制。对于其他名称的第三方工具或独立脚本，部署方仍需按需配置准入和网络权限。

## 会话、问题与模型请求标识

依据客户《身份认证与统一助手网关接入规范 V1.0》第 2.4 节。以下是 SH 对接约束，模型代理配置与计量适配单独验收。

- 普通新会话复用 session/new 返回的 UUIDv7。模型请求沿用 `state.upstream_session_id`，保持大小写。旧版 acp-v1- 句柄需解码并校验底层 ID，客户允许 1～128 个 ASCII 字母、数字、下划线、点、冒号或短横线。
- 普通问题沿用 session/prompt 接收或生成的小写 UUID，若上报 message_send 则 event_id 与之相同。一次问题的规划、工具回调、并行分支及多次推理共用一对 ID。SH 保留输入幂等判断。追问、编辑后提交及用户主动重新生成回答均使用新的 TurnId，不另建计量问题号映射。这与客户规范第 2.4 节要求重新生成沿用原问题号的约定有差异。重复投递已接收的同一输入仍按原幂等规则处理。
- 普通推理由 Box-Agent 向受信任的代理发送 `X-RACCOON-Session-ID` 和 `X-RACCOON-Turn-ID`。Backend 校验并转换为 `X-Session-Id` 和 `X-Turn-Id`，无需推断归属。客户网关每次推理生成独立调用号，TurnId 不能用于推理重试去重。
- 实例重启后使用相同用户目录与原 sessionId。恢复和查询沿用 Session Log 中的 turn/binding 和 input_facts.id，不重新提交历史问题。旧日志缺少输入 ID 时生成的确定性游标仅用于展示和定位。下文 T1、T26 等是示意，实际游标原样传回。
- replayRequestId 只关联一次查询，historyRevisionId 用于版本校验。查询期间不得改变当前运行轮次或任何模型请求上下文。即使回放旧页，下一次模型请求仍携带正在执行的问题 ID。

### 自动生成标题的会话级计量

客户网关要求自动生成的会话标题计入会话公共用量。按第 2.3、2.4 节，`X-Call-Scope: session` 与 `X-Turn-Id` 同传会返回 400。由 Box-Agent 在[自动标题入口](../../box_agent/acp/session_title.py)标识请求，在[模型请求头组装处](../../box_agent/llm/base.py)省略问题号。ACP 标题通知和 Session Log 仍关联首轮 TurnId，历史分页及输入幂等不变。

SH 分支复用[私有化可信服务判断](../../box_agent/auth.py)。当 `RACCOON_PRIVATE_DEPLOYMENT=true` 且标题模型实际地址匹配 `RACCOON_PRIVATE_OFFICE_URL` 的可信范围时自动生效，无需新增环境变量。使用该分支镜像的所有匹配部署都会启用此行为。公有云沿用原协议，非可信地址继续遵守原有请求头限制。部署时需核对客户对会话公共任务的授权。

| Box-Agent 发给 Backend 的请求 | X-RACCOON-Session-ID | X-RACCOON-Turn-ID | X-RACCOON-Call-Kind | X-Call-Scope |
| --- | --- | --- | --- | --- |
| 自动生成标题，可信私有代理 | S1 | 省略 | title_generate | session |
| 自动生成标题，受信任公有云 | S1 | T1 | title_generate | 省略 |
| 普通推理及工具结果续推 | S1 | T1 | 省略 | 省略 |
| 本轮记忆提取 | S1 | T1 | memory_extract | 省略 |

Backend 透传 `X-Call-Scope` 并转换会话号，不补发问题号。通用 `_llm/prompt` 的调用方也可以传入带有 title 的用途，不能仅凭 `title_generate` 推断会话级计量。标题请求被拒绝（如 403）时沿用本地标题回退，主对话可继续。联调时核对网关最终收到的请求头、标题通知中的 TurnId 和普通对话的计量归属。回归用例见[会话标题测试](../../tests/test_acp_session_title.py)。

## 断线和恢复

页面关闭只释放订阅，不代表用户取消任务。实例仍在线时重新鉴权、订阅并补发短期缓存。审批、任务、资源更新及写入清理完成后才可空闲回收。旧写入者未确认退出时禁止启动竞争写入者。

实例回收后，宿主以原身份目录重启并初始化，查询原会话，校验工作区后携原 sessionId、cwd 和宿主配置调用 session/resume。仅查看历史无需恢复。继续对话不传 replayFrom 或 replayFromTurnId，不重发旧 Prompt。若原目录不符或历史缺失，反馈恢复失败并保留原记录。结果未知的工具或模型请求不能自动重放。

## 当前可用的 ACP 接口

初始化返回的 `agentCapabilities.sessionCapabilities.list` 为空对象表示支持列表。历史分页能力由 `_meta.sessionHistory.resumePaging` 声明。查询只读，不申请写锁、不启动模型、工具或 MCP，不更改会话绑定。以下 JSON 为示例。

### 会话列表

```json
{"jsonrpc":"2.0","id":1,"method":"session/list","params":{}}
```

```json
{"jsonrpc":"2.0","id":1,"result":{"sessions":[{"sessionId":"019b4d31-7b01-7000-8000-000000000001","cwd":"/data/box-agent/10001/workspace/default","title":"交通日报","updatedAt":"2026-12-23T08:00:00Z"}]}}
```

可传绝对路径 `cwd` 精确过滤。列表和分页均对请求路径与日志头路径做相同的语法归一化，忽略尾部分隔符和 `.` 路径段，不解析软链接。列表仍返回日志中保存的原始 `cwd`，查询不改写日志。一次返回所有有有效用户输入的会话，最近活动在前，不返回 nextCursor。无结果返回空数组。标题可缺省。列表不重新生成标题。updatedAt 是最后一条有效展示消息的 UTC 时间。仅恢复或查看不会将旧会话置顶。不要传 cursor。单个不可读的日志不阻塞其他会话。

定时任务执行会话按相同规则展示。前端可以根据每个列表项的 `_meta.scheduleTaskId` 显示定时任务标记。普通会话和没有记录该字段的历史会话省略此标识。

```json
{"sessionId":"019b4d31-7b01-7000-8000-000000000002","cwd":"/data/box-agent/10001/workspace/default","title":"每日交通报告","updatedAt":"2026-12-23T08:00:00Z","_meta":{"scheduleTaskId":"019b4d31-7b01-7000-8000-000000000003"}}
```

Worker 在 `session/new` 时通过 `params._meta.scheduleTaskId` 指定归属。Box-Agent 将其写入 Session Log 头，恢复及后续提问不改写归属。此标识仅用于展示，独立于 `taskId`。Worker 每次执行还需在 `session/prompt` 单独传入该字段，以限制当轮的任务管理工具。前端手动提问时请勿把列表项的 `_meta` 复制到请求中。

标题搜索使用同一方法。以下请求只匹配指定工作区内标题包含「交通」的可见会话。

```json
{"jsonrpc":"2.0","id":4,"method":"session/list","params":{"cwd":"/data/box-agent/10001/workspace/default","_meta":{"title":" 交通 "}}}
```

- `_meta.title` 为可选字符串。去除首尾空白后按不区分大小写的字面子串匹配，只查列表中的标题，不查对话正文。过滤后保持原排序和返回结构。
- 缺省、空串或全空白时不按标题过滤。无标题会话仅在没有有效关键词时返回。非字符串（含 null）返回 `-32602 INVALID_LIST_TITLE`。
- 老版本可能忽略该字段。混合版本部署时可对返回列表再做相同过滤。建议前端对连续输入做防抖，避免反复扫描日志。
- 每个 Agent 实例同时只执行一次列表扫描。其余列表请求在提交到共享 I/O 线程池前等待，各自按原参数查询。取消排队请求不会触发扫描，已开始的扫描等工作线程退出后释放名额。列表与历史分页使用独立的并发限制。

## 错误和接入边界

| 场景 | JSON-RPC code | 处理方式 |
| --- | --- | --- |
| 非绝对路径、列表传入游标 | -32602 | 修正 INVALID_CWD 或移除 INVALID_LIST_CURSOR 对应的参数 |
| 页大小、游标、修订号格式错误 | -32602 | 按 INVALID_HISTORY_LIMIT、INVALID_HISTORY_CURSOR、INVALID_HISTORY_REVISION 修正对应字段 |
| INVALID_REPLAY_FROM | -32602 | 检查 type 是否为 cursor，不能同时传 replayFromTurnId |
| INVALID_REPLAY_REQUEST_ID、DUPLICATE_REPLAY_REQUEST_ID | -32602 | 使用有效且在途唯一的查询标识 |
| SESSION_WORKSPACE_MISMATCH | -32012 | 使用会话原工作目录 |
| SESSION_REPLAY_CANCELLED | -32012 | 仅丢弃本次未完成页面 |
| REPLAY_DELIVERY_TIMEOUT、REPLAY_DELIVERY_FAILED | -32603 | 保留原游标，连接可用时按需重新查询 |
| HISTORY_CURSOR_NOT_FOUND | -32602 | 当前有效分支找不到唯一锚点，刷新首屏 |
| HISTORY_REVISION_CONFLICT | -32011 | data.historyRevisionId 为最新版本，刷新首屏 |
| UNKNOWN_SESSION_ID、SESSION_LOG_CORRUPTED | -32012 | 核对用户目录与会话 ID，保留原始文件，不自动创建同名会话 |

[查询实现](../../box_agent/acp/session_query.py) 在工作线程扫描当前用户的 sessions 和 recovered-sessions。仅列出有用户提问的顶层会话。列表仍需遍历会话目录并校验日志头，指定 cwd 时只解析匹配工作区的可见会话正文。分页先检查日志头中的会话身份和工作目录，目录不匹配时直接返回 SESSION_WORKSPACE_MISMATCH。首期没有持久化索引，未指定 cwd 的列表仍需扫描所有可见会话正文，分页读取量随单会话长度增长。单页按轮数限制，图片和工具结果仍可能产生大响应，联调时需核对 Go 与浏览器消息大小限制。

[协议回归](../../tests/test_acp_session_query.py) 覆盖运行中查询、分页和错误隔离。[跨进程回归](../../tests/test_acp_input_restart_stdio.py) 在恢复会话前通过 stdio 查询列表与历史。

## 目标协议与实施顺序

第一步是上面的列表搜索。第二步和第三步均已实现。前端表达查看或继续的意图，Backend 鉴权并按用户维护实例及消息路由，Box-Agent 负责判断会话是否就绪。前端和 Backend 无需保存会话恢复状态。

### 第二步：通过 session/resume 只读分页

SH 历史分页统一调用 `session/resume`，通过 ACP V1 的 `params._meta.replayFrom` 指定分页条件。仅在初始化响应声明 `_meta.sessionHistory.resumePaging: true` 时发起分页。未声明时应提示当前版本不支持分页，避免旧 Agent 忽略扩展字段后执行普通恢复。`session/load` 和 `replayFromTurnId` 保留原有语义。

| 请求 | 行为 |
|---|---|
| 同时携带 replayFrom、replayFromTurnId | 参数冲突，返回 -32602 |
| replayFrom 为 cursor 对象 | 优先进入只读路径，运行中也允许查询 |
| replayFrom 为 start 对象 | 预留从起点全量回放，未支持前明确拒绝 |
| 仅 replayFromTurnId | 保持旧断线恢复，含指定轮并向后回放至最新 |
| 无上述字段 | 按需恢复，允许就绪后继续对话 |

按字段是否存在分流。无效对象、未知类型、非法游标均返回参数错误，不能退回普通恢复。首次请求省略 cursor。

```json
{"jsonrpc":"2.0","id":11,"method":"session/resume","params":{"sessionId":"019b4d31-7b01-7000-8000-000000000001","cwd":"/data/box-agent/10001/workspace/default","_meta":{"replayRequestId":"page-1","replayFrom":{"type":"cursor","count":10}}}}
```

逐条发送通知。以下仅展示第一条通知及最终响应。

```json
{"jsonrpc":"2.0","method":"session/update","params":{"sessionId":"019b4d31-7b01-7000-8000-000000000001","_meta":{"turnId":"T26"},"update":{"sessionUpdate":"user_message_chunk","content":{"type":"text","text":"生成日报"},"_meta":{"turnId":"T26","replay":true,"replayRequestId":"page-1","eventId":"101:0"}}}}
```

```json
{"jsonrpc":"2.0","id":11,"result":{"_meta":{"replayed":true,"replayRequestId":"page-1","replayPage":{"count":10,"hasMore":true,"nextCursor":"T26","historyRevisionId":"initial"}}}}
```

下一页用新的查询标识，回传上一页最早的用户轮次和版本。

```json
{"jsonrpc":"2.0","id":12,"method":"session/resume","params":{"sessionId":"019b4d31-7b01-7000-8000-000000000001","cwd":"/data/box-agent/10001/workspace/default","_meta":{"replayRequestId":"page-2","replayFrom":{"type":"cursor","count":10,"cursor":"T26","historyRevisionId":"initial"}}}}
```

- 按用户主动提问计轮，补充输入、附件、工具调用和结果随轮返回，不计入轮数。只展示当前有效历史，过滤已被编辑替换的分支、压缩副本和内部指令。
- `count` 为 1～50 的整数，默认 10。省略 `cursor` 返回最近一页，传入后只返回该用户轮次之前的内容，不含锚点。共 35 轮时依次返回 T26～T35、T16～T25、T6～T15、T1～T5。每页正序发送所有可展示消息。响应 count 为实际用户轮数。末页省略 nextCursor，空页无通知。版本冲突沿用 -32011，刷新首屏。
- 校验身份、会话和 cwd 后读取同一快照内完整落盘的消息，可包含运行中轮次。不要获取写锁、绑定运行时、修改忙碌标记、唤醒设备或启动 MCP。同一 Agent 最多同时处理两页，名额从读取日志前持有到整页通知发送完毕并构造响应，失败或取消时释放。其余请求排队等待，不提前读取日志或构建消息，等待期间仍可按 replayRequestId 取消。单条通知沿用现有发送超时。读取时固定日志的字节边界，后续追加由下一次查询或实时通知展示。
- 分页中的 turnStatus 以快照内的 turn/end 为准。缺少结束记录时，若该轮与读取前或读取后正在执行的轮次匹配，标为 running，否则标为 interrupted。整页在发送前统一确定状态，后续实时变化不改写这次快照。
- 每次查询必传 replayRequestId（正整数或长度 1～256 的非空白字符串），Backend 保证同一 Agent 连接上在途标识唯一，按连接、会话和查询标识路由通知，按 JSON-RPC id 路由最终响应。查询与任务分开管理，拒绝重复在途标识。回收实例前考虑未完成查询。
- 消息状态为 complete、cancelled、error、interrupted 或 running。工具结果未知时保留 toolOutcomeUnknown，失效图片降级为占位文本。历史通知仅用于展示，禁止据此重新执行工具。
- 若有效历史中只有一次工具调用使用该调用 ID，且最新的 MCP App 快照包含有效的资源 URI，工具调用和结果通知会携带 `update._meta.mcpApp` 公开卡片标识。分页不启动 MCP，也不返回快照中的私有绑定、参数或原始结果。
- 前端按查询暂存通知，成功后整页合并，避免重复展示及覆盖同轮较新的实时内容。单次失败或取消仅清理该批消息，保留原游标和运行任务，不调用 session/cancel。底层断连按连接故障处理。

取消指定分页使用已有扩展方法，requestId 取查询的 replayRequestId。读取日志、解析历史、定位轮次和转换消息时检查本次查询的取消信号。已经开始的单次文件读取或解码可能需要先完成，后台任务退出后才释放分页名额。取消响应 `{"settled":true}` 表示该标识下没有仍在发送的回放。已经发送的通知由页面按标识丢弃。

```json
{"jsonrpc":"2.0","id":13,"method":"_cancel_session_replay","params":{"sessionId":"019b4d31-7b01-7000-8000-000000000001","requestId":"page-2"}}
```

### 第三步：恢复上下文并继续对话

用户准备继续对话时调用不含 `replayFrom` 和 `replayFromTurnId` 的 `session/resume`。沿用原 sessionId 和绝对路径 cwd，并带上当前需要的完整绑定配置。普通恢复无需 replayRequestId。

```json
{"jsonrpc":"2.0","id":14,"method":"session/resume","params":{"sessionId":"019b4d31-7b01-7000-8000-000000000001","cwd":"/data/box-agent/10001/workspace/default","mcpServers":[],"additionalDirectories":[]}}
```

| 状态 | Box-Agent 行为 | 前端处理 |
| --- | --- | --- |
| 会话已持久化，内存中无绑定 | 从原日志恢复上下文 | 成功后可发送新问题 |
| 已绑定且空闲 | 即使参数相同也按原流程重新绑定，释放旧运行时资源 | 避免在翻页或单纯切换展示时调用普通恢复 |
| 正在执行用户任务且可重连 | 保留任务和原配置，返回 `result._meta.runStatus = "running"` 和当前 `turnId` | 继续接收实时通知，不重发问题 |
| 同一底层会话正在绑定，或有互斥操作 | 返回 `-32010 SESSION_BUSY` | 等当前操作结束后重试恢复，不取消现有任务 |
| 工作目录不匹配 | 返回 `-32012 SESSION_WORKSPACE_MISMATCH` | 使用列表中的原工作目录 |

普通恢复成功时，前端无需等待 `runStatus: "ready"`。沿用原协议，若返回 `running` 则接收当前任务的进度，否则可以按用户意图调用 `session/prompt`。恢复成功不预留下一轮发送权，仍需处理发送时的忙碌或需要恢复等错误。分页响应中的 `replayPage` 只说明历史查询成功，不能据此判断运行时已经恢复。

前端和 Backend 无需记录实例是否已恢复。重复普通恢复可能重新初始化 MCP、Python 等运行时资源，不能依赖旧的内存状态。会话身份和已落盘的历史仍由原 Session Log 保留。模型配置校验、设备唤醒、标题通知和资源释放沿用原有流程。`session/load` 和 `_meta.replayFromTurnId` 继续使用原有的恢复与回放逻辑。

普通 `session/prompt` 可用非空 `title`（其次 `sessionTitle`）和有效 `taskId` 更新当前请求上下文，后续提问省略时沿用当前值。创建和重新绑定时按本次请求确定上下文，需要延续自定义值时应再次传入。列表展示的自动标题及标题搜索条件与上述参数相互独立。

[会话连续性测试](../../tests/test_acp_session_continuity.py) 覆盖同参数重绑和实例重启。[ACP 协议测试](../../tests/test_acp_wire_fields.py) 覆盖运行中重连。[历史查询测试](../../tests/test_acp_session_query.py) 覆盖工作目录过滤、分页与普通恢复并发时的行为。

## 第四步：联调与后续计划

1. 验收两个用户独立数据目录、同用户两个页面、多工作区、运行中查询、断线重连、历史编辑、35 轮翻页和跨进程恢复。确认 Go 转发允许新增方法，列表 cwd 仍由后端复核。
2. 评估直达链接按 ID 查询原工作目录、归档、后台会话来源标记、大资源分块。session/close 只释放运行时。首期不增加独立索引或数据库。
3. 定时调度建议由常驻 Go 服务按需唤起实例，另行确认无人值守授权。模型代理、审计、调度均未纳入本次变更。

### 历史回放的轮次耗时

实时对话结束后，前端可以从 `session/prompt` 最终响应的 `result._meta.messageDisplay.durationMs` 获取本次请求耗时（毫秒）。Box-Agent 将同一个耗时作为可选的 `turn/duration` 回执保存。历史回放时，前端按 `turnId` 从该轮首个用户消息块的 `update._meta.durationMs` 读取耗时。运行中或缺少有效回执时省略该字段。

- **验收要点**：刷新、跨页和实例重启后耗时仍对应正确轮次，历史编辑后不混入已替换轮次的数据。保持查询只读，兼容忽略新增字段的客户端。

### 重新回答最后一个问题

SH Web 在原会话内复用原始问题和资源，生成新的 `turnId`，通过 `session/prompt` 发送以下元数据。

```json
{"_meta":{"turnId":"T3","historyEdit":{"targetTurnId":"T2","expectedRevisionId":"initial","lastTurnOnly":true}}}
```

`expectedRevisionId` 使用会话当前的修订版本。普通追加不会改变修订版本，因此 Box-Agent 还会检查目标是否仍为有效历史的最后一轮。已有任务运行或目标过期时返回 `HISTORY_REVISION_CONFLICT`，前端核对历史，不自动追加问题。

末轮以历史分页中最后一个用户主动提问为准，且必须能关联到唯一的 `turn/binding`。实例中断后，只有绑定、没有输入或执行记录的尾部请求不占用末轮，也不能作为替换目标。若后续已开始执行或有工具调用记录，即使尚无可见问题，也拒绝回退。重试已经提交的修订时，仍保留对后续新绑定的冲突检查。

前端在流式生成期间预览替换，确认修订后更新列表和分页游标。明确拒绝修订时恢复原内容。Session Log 保留原始记录，模型上下文和历史回放使用修订后的有效历史。不传 `lastTurnOnly` 时保留原有历史编辑语义。
