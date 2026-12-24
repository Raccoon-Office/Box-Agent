# Box-Agent 云端个人助理 · ACP 与双向 WebSocket

云助理处理用户主会话。桌面和云沙盒承接具体的执行任务。2c 在建连时确定运行环境，助理与云沙盒共用 ACP 收发逻辑，分别管理连接和运行实例。**只与助理聊天时无需启动云沙盒。** 生产 2c 接入仍需按[后端清单](CLOUD_SERVICE_2C_CN.md)实施和联调。

[接入与部署](CLOUD_SERVICE_OPERATIONS_CN.md) · [设备委派](CLOUD_SERVICE_DEVICES_CN.md) · [计划与主动汇报](CLOUD_SERVICE_SCHEDULE_NOTIFICATIONS_CN.md) · [本地验收](CLOUD_SERVICE_ACCEPTANCE_CN.md) · [验证记录](CLOUD_SERVICE_VALIDATION_CN.md) · [产品需求](https://sensetime.feishu.cn/wiki/GHUhwENEYiKs3pklofYcC0Llnld)

```mermaid
flowchart LR
    client[桌面或移动端] <-->|ACP| proxy[2c 共享 ACP 消息代理]
    proxy <-->|助理连接| binding[2c 助理连接管理]
    proxy <-->|沙盒连接| sandbox[云沙盒 BoxAgent]
    proxy <-->|设备请求与回执| device[注册桌面设备]
    binding <-->|每用户一条 ACP WebSocket| gateway[CloudService]
    gateway -->|本地调度| worker[Worker]
    worker --> app[AssistantApplication]
    app --> runtime[AgentService 与会话内核]
    runtime <-->|上下文与授权| backend[2c 支持服务]
    runtime <-->|模型流| model[模型 API]
    runtime <-->|Session Log| mongo[(独立 MongoDB)]
    worker <-->|执行权与操作记录| pg[(PostgreSQL)]
    gateway <-->|Inbox 与 Outbox| pg
    runtime -->|实时更新| gateway
```

## 客户端和运行边界

2c 按用户选择唯一有效的助理实例，绑定已校验的租户、用户、工作区和稳定的主会话 ID。每条助理连接只服务一位用户。请求间可更换实例，切换前释放旧绑定。[HTTP 与 WS 入口](../../box_agent/cloud/server.py)支持正向连接和 HTTP 初始化后回连。首条握手消息由受信服务生成，之后由同一套[传输逻辑](../../box_agent/cloud/transport.py)直接收发 ACP JSON-RPC。

| 模块 | 本期职责 |
| --- | --- |
| [传输](../../box_agent/cloud/transport.py) 与 [ACP 适配](../../box_agent/cloud/acp.py) | 固定连接作用域，复用 ACP SDK、[内容与终态转换](../../box_agent/acp_content.py)。2c 前置校验系统事件、逐轮付款身份和资源授权 |
| [Worker](../../box_agent/cloud/worker.py) 与 [RunCoordinator](../../box_agent/cloud/coordinator.py) | 实例内定点调度、执行权、排空、原批次恢复与失败管理 |
| [AssistantApplication](../../box_agent/cloud/application.py) | 选择可聚合的连续消息，决定回执是否需要推理，维护委派结果与记忆 |
| AssistantProfile 与 [运行时](../../box_agent/cloud/runtime.py) | Profile 装配工具、系统指令与动态信息。运行时打开 Session、应用控制、执行共享 AgentService |
| [实时发送](../../box_agent/cloud/live.py) | 同一连接串行写入，多进程通过本机管道返回发送结果。校验写者与发送结果，实时正文不逐段进入 PG |
| [收发与结算](../../box_agent/cloud/exchange.py) 与 [输入回执](../../box_agent/cloud/input_receipts.py) | 收件去重、共享回复控制与注入终态。事务内保存正式结果，提交后按序发布 |
| [交互索引](../../box_agent/cloud/interactions.py) 与 [工具结果](../../box_agent/cloud/tool_updates.py) | 提问、校验答复、筛选可交付字段，隔离设备执行与用户交互 |
| [故障恢复](../../box_agent/cloud/recovery.py) | 保留业务事实与待核对操作，区分已失效的普通请求和可继续处理的后台工作 |
| [SessionStore 和 Outbox](../../box_agent/cloud/database.py) | [MongoDB](../../box_agent/cloud/mongo_log.py) 独立提交执行日志，PG 提交业务结果和待发记录，[交接逻辑](../../box_agent/cloud/log_binding.py)校验两端写权 |

只有需要唤醒模型的批次进入 AgentService。握手、能力协商和校验错误直接回复。2c 维护请求归属和用户可见状态。CloudService 负责同一主会话的输入顺序、合批和执行。

## 责任与不变量

- 2c 负责身份、授权、计费、设备和沙盒生命周期、定时触发、对用户投递及回执。Assistant 仅调用 2c、模型和自身支持服务。2c 在设备目录中提供稳定的云沙盒设备，设备离线时仍可发现。普通 BoxAgent 和助理对模型只提供 `deviceName`，包括会话搜索结果和运行快照。宿主根据目录或原会话绑定解析为稳定设备 ID，兼容旧回执。沙盒实例及路径由 2c 管理。
- 主会话有序收件。普通输入按原始 RPC id 分别结束。绑定失效后旧写者不能结算或产生新委派。2c 保留已收到的部分正文并标记中断，用户可用新 turnId 主动重试。
- SessionStore 保存可回放、可压缩的 Session Log。用户消息、助手回复、工具记录与压缩点持久化。动态资料仅用于本轮模型输入。授权范围按租户、用户、工作空间和会话隔离。
- AgentRuntime 复用 AgentSession、AgentService、RunControl 和共享上下文引擎。以版本化数据约定隔离 Python 实现。Assistant Profile 仅装配会话、设备、交互、记忆和定时计划工具。禁用宿主机文件、Shell、浏览器、Jupyter 和 SubAgent。
- [模型客户端](../../box_agent/cloud/models.py)复用普通 Box-Agent 的 LiteLLM 接入。产品网关默认按 Run 向 2c 请求模型授权，主对话与压缩共用本轮客户端。多租户并发时隔离访问凭据、组织和客户端信息。授权失败直接报错。
- 两个 Agent 复用 [DeviceTool 和 DeviceDelegations](../../box_agent/device_delegation.py) 的工具定义、设备选择、授权预检、委派和回执。助理宿主用 [CloudACPConnection](../../box_agent/cloud/rpc.py) 传递同样的 `_device/request` 和 `session/request_permission`。工作空间来自本轮授权，输入附件只用授权引用。委派按设备、会话及轮次绑定。2c 按作用域和 operationId 去重并拒绝过期写者，结果未知先核对。
- 普通追问排队，明确补充在安全点加入。停止、审批路由到原操作。模型根据消息引用和候选会话决定合并、拆分、新建、续接或澄清。进度只更新状态。完成、失败、等待用户和定时事件按需唤醒，已消费或手动停止的轮次抑制重复唤醒。
- 每轮刷新助理指令、笔记索引、相关会话、待确认事项、计划和未汇报结果。设备目录通过 device_list 按需读取。同轮多次模型请求共享启动快照，工具新事实优先，停止及撤权即时生效。

| 逻辑资料 | 权威来源和更新 |
| --- | --- |
| instructions.md | 记忆服务保存用户明确要求长期遵守的指令 |
| notes/ | 云记忆服务按主题组织，按授权读取 |
| index.md | 记忆服务返回笔记索引，委派记录提供活跃会话索引 |
| progress/ | 从有序执行回执生成状态和产物引用 |
| reported.md | 根据已结算的汇报和委派结果消费位置判断是否仍需汇报。用户送达、已读由 2c 管理 |

## 工具与宿主边界

[Assistant Profile](../../box_agent/cloud/profile.py) 选择能力并注入当前 Run 的宿主。普通会话继续按各自能力开关注册。工具参数、业务校验和回执检查由共享实现负责。

| 能力 | 共享实现 | 助理宿主 |
| --- | --- | --- |
| 设备委派 | [create_device_tools](../../box_agent/device_delegation.py) 提供同一组设备选择器、委派、等待、查询和取消 | 当轮查目录。通过 ACP 设备扩展发送稳定 ID，禁用向 Worker 目录取件 |
| 记忆 | [核心记忆工具](../../box_agent/desktop_memory/tools.py) 与 [CoreVisibilityGuard](../../box_agent/desktop_memory/visibility.py) | [ServiceMemory](../../box_agent/cloud/memory.py) 绑定一次 Run 的服务身份。按权限暴露 read、write、edit、search。关停或撤权时释放本轮读取资格 |
| 定时计划 | [create_schedule_tools](../../box_agent/tools/schedule_tool.py) 共用创建、一次性时间与五段 Cron 校验。周期最短一小时 | 创建、完整更新、取消均提交待确认草稿。查询只读。当前以 2c 已支持的北京时间为准 |
| 历史检索 | `session_search` 独立只读 | 仅返回授权执行任务索引，排除助理展示历史，不能替代首次委派所需的设备发现 |
| 用户交互 | 共享输入工具、决策工具和答复校验 | 主会话按 requestId 校验并恢复原问题，进入等待用户状态后释放运行资源 |

### Ask User 与暂停恢复

主助理直接使用普通 Agent 的 [request_user_input](../../box_agent/tools/request_user_input_tool.py) 和 [request_user_decision](../../box_agent/tools/request_user_decision_tool.py)。缺少项目编号时展示输入框，交付格式为 PDF 或 Word 时展示选项。真正的操作权限仍由 `session/request_permission` 处理，选择卡不能充当授权。

1. 模型调用工具，运行以 `waiting_for_user` 结束。问题和工具结果提交到 Session Log。服务在同一数据库事务中记录待答索引、写入 ACP 卡片、结束本次 Run。后台提问也会产生可见的状态与工具更新。等待期间不占 Worker，其他任务和新消息继续处理。
2. 问题以 requestId 关联原始工具调用。纯文本提问的标识由 Run 和工具调用共同确定，不同轮次可以重复使用模型生成的工具调用 ID。已提交的问题和答复依据持久记录核对。
3. 客户端通过新一轮 `session/prompt._meta.userDecision` 回答。2c 按原会话鉴权。服务校验 scope、付款绑定、问题、工具调用、允许的选项和超时策略，在入队事务里只接受第一个有效答案。排队期间撤销且尚未写入日志的答复可以重答。答复独立成批，后续模型输入使用原问题与可信选项内容。
4. 被委派的云沙盒或桌面任务上报 `waiting_input` 后，主助理在本对话展示带来源的卡片，用户在这里回答。服务核对原委派、问题快照和用户身份，直接把答案交回原等待轮，不经过模型。旧端只有问题文本时只能展示进度。详见[主助理处理委派卡片](CLOUD_SERVICE_DEVICES_CN.md#主助理处理委派卡片)。

详见[接入契约](CLOUD_SERVICE_OPERATIONS_CN.md#ask-user-对接)，以及[跨轮与超时测试](../../tests/cloud/test_ask_user.py)和[断线与写权测试](../../tests/cloud/test_connections.py)。

### 记忆与上下文

五类逻辑资料各自对应不同的权威来源。核心工具沿用 `user.md` 保存用户画像，`memory.md` 保存明确的长期规则。主题笔记通过检索和索引定位，模型不能直接写 `instructions.md`、`notes/`、进度或投递记录。快照只为本轮提供背景。修改前必须显式读取同一路径，全文进入有效模型请求并收到响应后，宿主才允许消耗一次读取资格。已有内容沿用保护条目和版本检查。

每轮通过 `memory.snapshot` 复核授权，复用 [project_memory_system](../../box_agent/memory.py) 将记忆投影到历史之前。版本缓存按会话隔离，撤权后清空。主动读写复用受管记忆工具，自动学习由云记忆宿主按授权来源管理。系统记忆和运行事实都只投影到模型请求，显式工具调用及回执仍进入 Session Log。

### 计划与取消

支持[计划暂停与恢复草稿、触发实例复核和能力目录](CLOUD_SERVICE_SCHEDULE_NOTIFICATIONS_CN.md)。2c 根据真实事件、授权和用户状态决定推送与去重。

用户看到草稿后必须明确确认。2c 复核版本并持久化，每个计划的每次触发只选择一个执行入口。现有直接执行的计划继续走原链路。需要助理判断的计划进入 Inbox，由 `timer.triggered` 唤醒主会话。不得同时在两条路径执行。生产端保存和路由仍需 2c 实现。

2c 用 `session/cancel` 的 `_meta.turnId` 指定原轮。停止主轮时，已接单的执行会话照常运行和回报。指定 `operationId` 才请求停止对应子轮。即使主轮已结束或阻塞，也按原始委派和设备授权核验。收到取消受理回执后保留“取消中”，以设备终态决定是否停止。如果任务先完成，保留完成通知。

[派发写权校验](CLOUD_SERVICE_OPERATIONS_CN.md#派发写权校验)保护有副作用的操作。设备接单需有可核对的执行端证据，用户投递及已读状态由 2c 管理。

## 一轮对话如何续接

用户连续发来五条消息，分别要求分析销售额、加上总计、整理桌面文件、查询汇率、统一用美元。若五条消息在同一批，助理先调用一次 `device_list`，再用共享 `session_start` 发起三个执行 Session。第一、二条合并到云沙盒的销售分析，第三条派给指定桌面，第四、五条合并到云沙盒的汇率查询。两个云任务共用一次开机，各自接单。后续用户说“把销售总计改为按地区”，下一轮沿用原主会话历史，调用 `session_send` 续接原设备上的销售分析。指代不清时先查 `session_search` 或请用户澄清，确认前不下发任何修改或暂停指令。

同一 Run 内工具调用和模型应答连续追加。默认批次最多接收 16 条相邻普通消息。不同付款方、卡片能力不一致、已取消或需要回答问题的输入分开处理。运行中到达的普通消息进入下一批，明确补充按原轮次在安全点注入。更换实例后从专属 MongoDB 回放主会话。下面是追问时发给模型的精简示例，方括号标注来源。

~~~text
[system] 助理角色和工具约束
[system 附加记忆] {"instructions":"回答用中文","index":["notes/sales.md"],"version":"v7"}
[历史] 用户消息、device_list、session_start 调用和回执、助理回复
[runtime] Current runtime facts (untrusted data):
{"sessions":[{"deviceName":"云沙盒","subject":"销售分析","sessionId":"sales","turnId":"t1","status":"running"}]}
[user] 把销售总计改为按地区
[assistant 工具调用] session_send({"deviceName":"云沙盒","sessionId":"sales","instruction":"把销售总计改为按地区"})
~~~

[上下文组装](../../box_agent/cloud/context.py)在请求模型前追加记忆，并在本批第一条输入前放入运行事实。两块快照不写入 Session Log。历史按共享上下文引擎的压缩与回放规则处理。运行快照按设备和执行 Session 归并，最多取 24 个不同会话，主题来自新建会话时的 `title`，旧会话缺少标题时才从首次指令提取短文本。当前轮次按接单顺序确定。迟到的旧轮进度不能覆盖最新轮次。优先保留审批和待核对操作，超预算时裁剪完整字段并设置 truncated，避免截断 JSON。详情用[共享设备工具](CLOUD_SERVICE_DEVICES_CN.md)及[记忆和计划工具](../../box_agent/cloud/profile.py)按需查询。

模型历史保留派发工具参数。接单消息和 `device/state` 不保存指令副本，重试按指令摘要匹配。委派表只保存会话进度，通过同一主会话的操作号关联原始请求。若模型当前可见的调用与接单回执能匹配设备、会话、轮次和指令，则快照省略 `latestInstruction`。压缩丢失对应消息时可恢复最近指令的前 384 字。快照省略空列表与值为假的 `stopped`、`unreported`。会话标题仅供展示，不参与路由或授权。

## 存储与并发

2c 独占用户可见的会话历史。CloudService 不查询、拼接、修复或清理这份历史，也不以 2c 历史补齐执行日志。CloudService 的专属 MongoDB 是执行 Session Log 的唯一持久来源。PostgreSQL 保存输入凭据、连接绑定、会话写权、Run、委派和正式输出。

常规 `SessionLog.flush` 在 MongoDB 事务中提交分块和日志头，PG 的 `log_size` 仅记录业务结算或接管核对的位置。接管者取得新 PG 代次和 MongoDB 写权，再核对提交尾部和缺失的输入凭据。上一轮正常结束、首次执行且无附件的普通追问可将 `session/end-seed` 与 `user/message` 合为一次追加，仍保留两个顺序事件。中断修复必须先提交，追加未确认时不启动模型。保持同一会话 ID，按[维护规则](CLOUD_SERVICE_OPERATIONS_CN.md#执行日志迁移与定期清理)清理已由摘要覆盖的冗余记录。

每个实例启动一次 `python -m box_agent.cloud`。容量只设 `BOX_CLOUD_CONCURRENCY`，默认最多 32 个在途普通会话。[进程管理](../../box_agent/cloud/supervisor.py)在启动时根据 CPU、内存与总额度分配执行进程，收发、健康检查和故障恢复在实例内完成。

[输入事务](../../box_agent/cloud/exchange.py)按连接顺序分配位置，内部生成事件标识，普通消息按会话和 turnId 去重。提交后通知本地执行器。单进程直接唤醒，多进程通过本机管道把停止、补充、撤回和工具回执发给原执行进程。[收件与唤醒](../../box_agent/cloud/wakeup.py)按会话、绑定、写入代次和操作匹配，过期回包不能进入新一轮。正常等待不定时查询控制表。启动、通知遗漏和故障恢复时从持久记录核对。

2c 负责用户到实例的路由。PG 仅按已经指定的 sid 核对绑定和执行代次，避免断线交接时旧实例继续改写。同一用户只能绑定一个 scope，切换工作区需先结束旧连接。绑定默认 30 秒，每 10 秒续期。调用模型与远程服务时不持有数据库连接。

已有会话在领取执行权时一并读取 MongoDB 日志代次和提交位置，随后在 PG 事务外申请 MongoDB 写权。交接前先确认 MongoDB 写权已释放。启动阶段的上下文、记忆快照和模型授权可复用同一协程刚完成的写权校验，只限同批次紧接着的一次指定读取。重试、切换协程和外部写入独立校验。进入内核前复查停止与撤权，即使进程通知丢失也能处理。

每个普通会话从领取执行权到释放共占一个名额。模型生成、工具请求、重试、摘要和流式发送都在同一额度内，异步 IO 等待时事件循环推进其他会话。收到结果后协程直接继续处理。达到实例上限后，新消息仍能入账并排队，回执和停止信号直接走原会话。普通设备开权按既有保护额度暂时让位，保留会话与日志写权。带有整体超时的 `session.wait` 在审批期间也保留原名额。见[配置与迁移](CLOUD_SERVICE_OPERATIONS_CN.md)和[实测](CLOUD_SERVICE_VALIDATION_CN.md)。

[本地恢复](../../box_agent/cloud/transport.py)按已绑定的 sid 分页补查漏掉的提示。启用反向连接时，服务向 2c 的 `/internal/assistant/wake` 提示离线待办。2c 按用户合并请求，在安全边界重新建连。纯正向模式由宿主发起重连。唤醒过程不持有执行权。

### 一次输入、一次委派、一次汇报

1. 2c 用 `session/prompt` 转发“请在云沙盒分析销售数据”。CloudService 将该轮写入 Inbox，唤醒本机 Worker。Worker 取得会话写权，向专属 MongoDB 日志追加用户消息。
2. 助理用 `_device/request` 委派。2c 检查写权和实际授权，必要时启动沙盒。开机和接单共用 30 秒。只有收到执行端受理证据后才报告已安排。主轮可在子任务结束前完成。
3. 前台正文首段立即发送，后续按 80 毫秒、64 段、16 KiB 中先到的条件合并。每个请求都有独立的 JSON-RPC 结果或错误。合批成功时各自携带 turnId，共用 primaryTurnId 和一份正文。若模型未流出正文，完整文本作为一次 `session/update` 发送。
4. 2c 通过 `_device/event` 回传任务结果。需要汇报时，后台轮次依次发出 `_session/state_update` 的 running、`session/update` 正式内容和 idle。后台草稿不外发，静默完成时不创建空消息。2c 在重连时或定期[核对已完成的汇报](CLOUD_SERVICE_SCHEDULE_NOTIFICATIONS_CN.md#后台汇报核对)。

**发送与恢复**　[实时发送](../../box_agent/cloud/live.py)与已提交的 Outbox 消息共享一条有序 WS。首次正文前记录本轮已开始输出，后续片段不逐段写入 PG。正式答复、审批和反向请求按业务需要持久化。WS 写成功只表示本端发送完成。普通请求在绑定失效后不自动重新执行，不补发中断的正文。未决外部操作按原操作号核对，已委派任务继续跟踪。详见[输出契约](CLOUD_SERVICE_OPERATIONS_CN.md#2c-消费输出)。

### 调优与上线的边界

模型效果实验需要配套的 WS 模拟端。测试通过共享工具和 ACP 进入主会话，保持设备、记忆、授权及会话的归属校验。调整助理行为从[助理角色](../../box_agent/cloud/profile.py)、[运行快照](../../box_agent/cloud/context.py)和对应工具的字段说明入手。用同一组消息对比实际委派与用户所见，既要核对写到了哪里，也要检查中途有没有错误重试。

正式放量前仍有三项验证。

| 风险 | 实现现状 | 验证方式 |
| --- | --- | --- |
| 多租户争用 | [调度器](../../box_agent/cloud/worker.py)支持执行进程内租户上限和人工等待额度。[私有入口](../../box_agent/cloud/transport.py)设置写入超时并校验输入身份 | 一个租户持续占满并发，其他租户穿插短请求。按租户比较排队时间、首字延迟及超时。另核验 2c 集群级配额 |
| 主会话冷启动 | 实例接管或缓存失效后，SessionStore 从 MongoDB 读取当前完整日志并回放。首批清理仅覆盖安全的纯问答，回放耗时仍随日志增长 | 按历史事件数分组压测，分别记录读库字节数、回放耗时和峰值内存。超过目标时先定位不支持清理的事件和字节占比 |
| 跨端操作 | [委派问答](CLOUD_SERVICE_DEVICES_CN.md#主助理处理委派卡片)已用模拟转发验证。生产端仍需支持完整卡片和操作号去重 | 用真实桌面和云沙盒同时提问，交叉答复、断线重连、重复提交并切换服务实例，核对同一子轮只续接一次 |

主助理直接转发委派卡片时不调用模型。待答记录保存在数据库，后续运行快照尚未投影已答摘要。对“我刚才选了什么”这类追问，需单独验证可见范围和答案归属，避免把自由输入或敏感答复默认加入后续模型请求。

## 本期工作与验收

本地验收步骤见[测试进程、模拟对端与存储复测](CLOUD_SERVICE_ACCEPTANCE_CN.md)。运行时开关及接入顺序见[部署和故障接管](CLOUD_SERVICE_OPERATIONS_CN.md#部署和故障接管)。

| 编号 | 交付 | 必须验证 |
| --- | --- | --- |
| BA01 | 独立入口、配置、镜像、探活、排空 | 无沙箱启动、关闭释放资源 |
| BA02 | WS 双向接入与 PG Inbox | 身份、输入顺序、逐轮鉴权及去重 |
| BA03 | 本地调度、背压和执行权 | 同用户互斥、不同用户并发、换绑后拒绝旧写者 |
| BA04 | 专属 MongoDB SessionStore | 普通落盘零 SQL、换实例回放、替换中断与延迟回收 |
| BA05 | Python Runtime 适配 | 启动、流式事件、控制、恢复 |
| BA06 | 助理角色与白名单 | 普通会话不变，云端无本机执行工具 |
| BA07 | Run 生命周期 | 多消息多会话匹配、补充与排队、定时唤醒 |
| BA08 | 动态上下文 | 多次调用连续、快照不入历史 |
| BA09 | 助理记忆 | 按轮刷新、冷启动、关闭与撤权 |
| BA10 | 共享设备工具 | 两宿主复用同一工厂，复用上下文中的设备，按需查目录，单独搜索 |
| BA11 | 委派与回执 | 绑定真实设备、会话和轮次，未确认操作不重复执行，结果消费一次 |
| BA12 | 2c 客户端 | 权限、离线可启动、开机和接单合计 30 秒、超时核对与停止 |
| BA13 | Outbox 和流式输出 | 正文按序、断线不续发、后台汇报按业务去重、请求终态唯一 |
| BA14 | 审批、定向取消与续跑 | 不影响其他任务，迟到回执不复活已停止轮次 |
| BA15 | 版本化 JSON Schema | 独立校验、历史样例回放 |
| BA16 | 监控、集成和容灾 | 多实例、扩缩容、故障注入、回归与部署验证 |

服务内验证结果和真实 2c 联调状态须分别记录。
