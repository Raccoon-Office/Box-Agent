# Box-Agent 云端个人助理 · 独立服务与方案 C 存储

2026-12-20 · `feat/cloud-service` · CloudService 源码与接入约定

[共享设备工具与开机接单](CLOUD_SERVICE_DEVICES_CN.md) · [部署、联调、事件格式和压测](CLOUD_SERVICE_OPERATIONS_CN.md) · [模型评测与回归](CLOUD_SERVICE_VALIDATION_CN.md)

[2c 接入任务 B01–B13](CLOUD_SERVICE_2C_CN.md) · [最新压测和未解决问题](CLOUD_SERVICE_ACCEPTANCE_CN.md#当前版本对照) · [产品需求](https://sensetime.feishu.cn/wiki/GHUhwENEYiKs3pklofYcC0Llnld)

本期直接以独立的多租户云服务运行 Assistant。之前在用户沙箱内运行主助理、再迁到独立服务的过渡路径已取消。执行 Agent 仍在云沙箱或桌面运行。一个任务就是一个执行 Session，可包含多轮对话。保留现有客户端 ACP 方法和普通会话行为。

**Box-Agent 和本地 2c 模拟入口已切换共享工具。** 生产 2c 接入仍待联调。云沙盒列入设备目录，助理可直接复用上下文中的已知设备，缺失时再查目录。普通 Box-Agent 与助理共用设备工具。需要开机时由 2c 启动云电脑，派发请求合计最多等 30 秒，确认接单后异步汇报执行结果。下图表示目标设计。

~~~mermaid
flowchart LR
    client[客户端] <-->|ACP WebSocket| backend[2c 身份校验与会话路由]
    backend <-->|普通会话| gateway[原有 ACP Gateway 链路]
    backend -->|助理会话，完整 ACP 包| inbox[(助理专属 Redis Stream，按主会话有序)]
    inbox --> ingress[CloudService 收件与协议解析]
    ingress -->|去重、写入收件箱、置为就绪| db[(PostgreSQL · Inbox / 租约 / Run / 委派 / Outbox)]
    db -->|领取执行权与待处理批次| worker[Worker 池与 RunCoordinator]
    backend <--> display[(2c 用户可见历史)]
    worker -->|续租、结算、登记输出| db
    worker <--> log[(助理专属 MongoDB · Session Log)]
    worker --> app[AssistantApplication 选择批次与唤醒策略]
    app --> agent[Python Runtime + AssistantProfile]
    agent -->|每轮 model.authorize| backend
    agent -->|按用户和组织身份推理| model[云端 LiteLLM]
    agent -->|授权执行任务索引 session.search| backend
    agent --> catalog[按宿主能力选择工具]
    ordinary[普通 Box-Agent] --> catalog
    catalog --> tools[DeviceTool 与 DeviceDelegations]
    catalog --> memory[共享记忆工具与读取资格校验]
    catalog --> schedule[共享定时计划工具]
    memory -->|助理服务身份| backend
    memory -->|普通会话身份| memhost[现有记忆后端]
    schedule -->|助理待确认草稿| backend
    schedule -->|普通宿主草稿| confirm[客户端确认]
    tools -->|普通宿主 ACP| directory[2c 设备目录与路由]
    tools -->|助理 ACP 反向请求| db
    ingress -->|按原 RPC id 匹配回包| db
    directory -->|离线时按需启动| cloud[云沙盒设备上的 Box-Agent]
    directory --> desktop[桌面设备上的 Box-Agent]
    directory -->|委派回执和执行事件| backend
    agent -->|前台正文与临时工具进度| live[执行进程内有界队列]
    live -->|检查写权并追加| output[(Redis 分片输出流)]
    db -->|正式消息、终态、审批与反向请求| publisher[可靠发布器]
    publisher -->|带可靠序号| output
    output -->|ACP 消息与可信路由| backend
    backend -->|_device/request| directory
~~~

## 客户端和运行边界

2c 继续提供原有 ACP 入口，连接阶段的 Gateway 启动和等待流程本期保留。建议用 `session/new.params._meta.agentKind=assistant` 申请助理主会话，2c 校验、分配稳定 ID 并保存路由，后续请求仅凭已绑定的 sessionId 区分。普通会话继续走普通 Gateway。助理消息由 2c 直接写入该主会话的专属 Redis Stream，不经普通 stdin、Gateway 消费组或普通执行 Agent。原始请求 ID 保留到所有回包。后台主动汇报沿用已有的 `_session/state_update` 生命周期。详见[接口与接入条件](CLOUD_SERVICE_OPERATIONS_CN.md#2c-生产输入)。

| 模块 | 本期职责 |
| --- | --- |
| [传输](../../box_agent/cloud/transport.py) 与 [ACP 适配](../../box_agent/cloud/acp.py) | 每个主会话独立输入流。只从受信路由取身份与授权引用，沿用 ACP 内容块、工具和终态 |
| [Worker](../../box_agent/cloud/worker.py) 与 [RunCoordinator](../../box_agent/cloud/coordinator.py) | 调度、租约、排空、事务领取、恢复原批次与失败管理 |
| [AssistantApplication](../../box_agent/cloud/application.py) | 选择可聚合的连续消息，决定回执是否需要推理，维护委派结果与记忆 |
| AssistantProfile 与 [运行时](../../box_agent/cloud/runtime.py) | Profile 装配工具、系统指令与动态信息。运行时打开 Session、应用控制、执行共享 AgentService |
| [实时发送](../../box_agent/cloud/live.py) | 执行进程共享有界队列。校验写者与发送结果，实时正文不逐段进入 PG |
| [可靠投递](../../box_agent/cloud/relay.py) 与 [输入回执](../../box_agent/cloud/input_receipts.py) | 入队去重、共享回复控制与注入终态。在事务内保存可靠信封，提交后发布 |
| [交互索引](../../box_agent/cloud/interactions.py) 与 [工具结果](../../box_agent/cloud/tool_updates.py) | 提问、校验答复、筛选可交付字段，隔离设备执行与用户交互 |
| [故障恢复](../../box_agent/cloud/recovery.py) | 区分阻塞的前台轮次与可独立恢复的后台触发，核对是否允许续接 |
| [SessionStore 和 Outbox](../../box_agent/cloud/database.py) | [MongoDB](../../box_agent/cloud/mongo_log.py) 独立提交执行日志，PG 提交业务结果和待发信封，[交接逻辑](../../box_agent/cloud/log_binding.py) 校验两端写权 |

当前 `agent_runs` 仍承担可恢复批次的记录，只有需要唤醒模型的批次进入 AgentService。会话握手和校验错误直接回复，不创建模型 Run。生产 2c 的分流、请求排队、合并回包关联及客户端展示仍需对接。

## 责任与不变量

- 2c 负责身份、授权、计费、设备和沙盒生命周期、定时触发、对用户投递及回执。Assistant 仅调用 2c、模型和自身支持服务。2c 在设备目录中提供稳定的云沙盒设备，设备离线时仍可发现。普通 BoxAgent 和助理对模型只提供 `deviceName`，包括会话搜索结果和运行快照。宿主根据目录或原会话绑定解析为稳定设备 ID，兼容旧回执。沙盒实例及路径由 2c 管理。
- EventSource 接收有序消息。主 Session S1 长期存在，每次 Run 可以调用模型和工具多次。同一 S1 只有一个有效写者。租约过期后新实例用更大的 ownerEpoch 接管，旧实例不得提交或产生有效委派。消息先持久接收，再确认传输。业务完成单独记录。
- SessionStore 保存可回放、可压缩的 Session Log。用户消息、助手回复、工具记录与压缩点持久化。动态资料仅用于本轮模型输入。授权范围按租户、用户、工作空间和会话隔离。
- AgentRuntime 复用 AgentSession、AgentService、RunControl 和共享上下文引擎。以版本化数据约定隔离 Python 实现。Assistant Profile 仅装配会话、设备、交互、记忆和定时计划工具。禁用宿主机文件、Shell、浏览器、Jupyter 和 SubAgent。
- [模型客户端](../../box_agent/cloud/models.py)复用普通 Box-Agent 的 LiteLLM 接入。产品网关默认按 Run 向 2c 请求模型授权，主对话与压缩共用本轮客户端。多租户并发时隔离访问凭据、组织和客户端信息。授权失败直接报错。
- 两个 Agent 复用 [DeviceTool 和 DeviceDelegations](../../box_agent/device_delegation.py) 的工具定义、设备选择、授权预检、委派和回执。助理宿主用 [Redis ACP 连接](../../box_agent/cloud/rpc.py) 传递同样的 `_device/request` 和 `session/request_permission`。工作空间来自本轮授权，输入附件只用授权引用。委派按设备、会话及轮次绑定。2c 按作用域和 operationId 去重并拒绝过期写者，结果未知先核对。
- 普通追问排队，明确补充在安全点加入。停止、审批路由到原操作。模型根据消息引用和候选会话决定合并、拆分、新建、续接或澄清。进度只更新状态。完成、失败、等待用户和定时事件按需唤醒，已消费或手动停止的轮次抑制重复唤醒。
- 每轮刷新助理指令、笔记索引、相关会话、待确认事项、计划和未汇报结果。设备目录通过 device_list 按需读取。同轮多次模型请求共享启动快照，工具新事实优先，停止及撤权即时生效。授权的近 30 天云端输入和问卷偏好用于首次候选笔记，排除纯本地数据。

| 逻辑资料 | 权威来源和更新 |
| --- | --- |
| instructions.md | 记忆服务保存用户明确要求长期遵守的指令 |
| notes/ | 记忆服务按主题组织，按需读取，异步提取候选 |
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
| 用户交互 | 共享输入工具、决策工具和答复校验 | 主会话按 requestId 校验并恢复原问题，模型等待期间释放运行资源 |

### Ask User 与暂停恢复

主助理直接使用普通 Agent 的 [request_user_input](../../box_agent/tools/request_user_input_tool.py) 和 [request_user_decision](../../box_agent/tools/request_user_decision_tool.py)。缺少项目编号时展示输入框，交付格式为 PDF 或 Word 时展示选项。真正的操作权限仍由 `session/request_permission` 处理，选择卡不能充当授权。

1. 模型调用工具，运行以 `waiting_for_user` 结束。问题和工具结果提交到 Session Log。服务在同一数据库事务中记录待答索引、写入 ACP 卡片、结束本次 Run。后台提问也会产生可见的状态与工具更新。等待期间不占 Worker，其他任务和新消息继续处理。
2. 接管实例先检查日志中已完成的轮次。若问题已持久化而 Outbox 未提交，恢复原卡片及其 requestId，不重复调用模型。纯文本提问的标识由 Run 和工具调用共同确定，不同轮次可以重复使用模型生成的工具调用 ID。
3. 客户端通过新一轮 `session/prompt._meta.userDecision` 回答。2c 按原会话鉴权。服务校验 scope、付款绑定、问题、工具调用、允许的选项和超时策略，在入队事务里只接受第一个有效答案。排队期间撤销且尚未写入日志的答复可以重答。答复独立成批，后续模型输入使用原问题与可信选项内容。
4. 被委派的云沙盒或桌面任务上报 `waiting_input` 后，主助理在本对话展示带来源的卡片，用户在这里回答。服务核对原委派、问题快照和用户身份，直接把答案交回原等待轮，不经过模型。旧端只有问题文本时只能展示进度。详见[主助理处理委派卡片](CLOUD_SERVICE_DEVICES_CN.md#主助理处理委派卡片)。

详见[接入契约](CLOUD_SERVICE_OPERATIONS_CN.md#ask-user-对接)，以及[跨轮与超时测试](../../tests/cloud/test_ask_user.py)和[双实例测试](../../tests/cloud/test_infrastructure.py)。

### 记忆与上下文

五类逻辑资料各自对应不同的权威来源。核心工具沿用 `user.md` 保存用户画像，`memory.md` 保存明确的长期规则。主题笔记通过检索和索引定位，模型不能直接写 `instructions.md`、`notes/`、进度或投递记录。快照只为本轮提供背景。修改前必须显式读取同一路径，全文进入有效模型请求并收到响应后，宿主才允许消耗一次读取资格。已有内容沿用保护条目和版本检查。

每轮按 `memory.snapshot` 复核授权，复用 [project_memory_system](../../box_agent/memory.py) 投影到历史之前。助理保留按轮快照、版本缓存、候选提取和撤权控制，不启动桌面侧依赖本机引导文件的后台进程。一次 Run 只提交一条候选提取路径。系统记忆和运行事实都只投影到模型请求，显式工具调用及回执仍进入 Session Log。

### 计划与取消

支持[计划暂停与恢复草稿、触发实例复核和能力目录](CLOUD_SERVICE_SCHEDULE_NOTIFICATIONS_CN.md)。2c 根据真实事件、授权和用户状态决定推送与去重。

用户看到草稿后必须明确确认。2c 复核版本并持久化，每个计划的每次触发只选择一个执行入口。现有直接执行的计划继续走原链路。需要助理判断的计划进入 Inbox，由 `timer.triggered` 唤醒主会话。不得同时在两条路径执行。生产端保存和路由仍需 2c 实现。

仅含 `runId` 的停止操作结束本轮主助理。已接单的执行会话照常运行和回报。指定 `operationId` 才请求停止对应子轮。即使主轮已结束或阻塞，也按原始委派和设备授权核验。收到取消受理回执后保留“取消中”，以设备终态决定是否停止。如果任务先完成，保留完成通知。

[写权校验](CLOUD_SERVICE_OPERATIONS_CN.md#私有接收确认和写权校验)保护对端受理的操作。默认在 Redis 明确接受后完成发送。2c 不向 CloudService 回传用户投递状态。可选的旧版可靠包确认只适用于带序号的信封。

## 一轮对话如何续接

用户连续发来五条消息，分别要求分析销售额、加上总计、整理桌面文件、查询汇率、统一用美元。若五条消息在同一批，助理先调用一次 `device_list`，再用共享 `session_start` 发起三个执行 Session。第一、二条合并到云沙盒的销售分析，第三条派给指定桌面，第四、五条合并到云沙盒的汇率查询。两个云任务共用一次开机，各自接单。后续用户说“把销售总计改为按地区”，下一轮沿用原主会话历史，调用 `session_send` 续接原设备上的销售分析。指代不清时先查 `session_search` 或请用户澄清，确认前不下发任何修改或暂停指令。

同一 Run 内工具调用和模型应答连续追加。默认批次最多接收 16 条相邻的普通消息。运行中到达的普通消息进入下一批，显式补充按 runId 在安全点注入。Worker 换实例后从专属 MongoDB 重放原主会话。下面是追问时发给模型的精简示例，方括号标注来源。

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

2c 独占用户可见的会话历史。CloudService 不查询、拼接、修复或清理这份历史，也不以 2c 历史补齐执行日志。当前请求和输出按 ACP 传递。CloudService 的专属 MongoDB 是执行 Session Log 的唯一持久来源。PostgreSQL 保存输入凭据、租约、Run、委派和待发信封。Redis 承担输入通知和输出传输。

常规 `SessionLog.flush` 在 MongoDB 事务中提交分块和日志头，PG 的 `log_size` 仅记录业务结算或接管核对的位置。接管者取得新 PG 代次和 MongoDB 写权，再核对提交尾部和缺失的输入凭据。上一轮正常结束、首次执行且无附件的普通追问可将 `session/end-seed` 与 `user/message` 合为一次追加，仍保留两个顺序事件。中断修复必须先提交，追加未确认时不启动模型。保持同一会话 ID，按[维护规则](CLOUD_SERVICE_OPERATIONS_CN.md#执行日志迁移与定期清理)清理已由摘要覆盖的冗余记录。

每个实例启动一次 `python -m box_agent.cloud`。容量只设 `BOX_CLOUD_CONCURRENCY`，默认 8 个前台名额。[进程管理](../../box_agent/cloud/supervisor.py)在启动时根据 CPU、内存与总额度分配执行进程，收发、健康检查和故障恢复在实例内完成。

收件和执行各有一个就绪条件。Redis 的 `:ready` 表示该会话有未接收的输入。收件端按序读取，PG 提交去重记录与待执行事件正文后才清除对应 Redis 条目。PG 的 `agent_sessions.ready` 表示该会话有可能需要执行的工作，Worker 还要核对租约是否过期及是否满足执行条件。收件完成后进程退出，继任者能从 PG 接续，原始消息无需重新进入 Redis。已开始的 Run 结合专属 MongoDB 日志恢复。

并发控制的单位是租户、用户、工作空间和主会话共同确定的 scope。不同 scope 可以并行，同一 scope 串行推进历史。Worker 通过 `FOR UPDATE SKIP LOCKED` 领取会话，事务内检查 ownerEpoch，调用模型和 2c 时释放数据库连接。

主模型、摘要模型和可确认整个前台都在等待的串行远程工具，等待满 30 毫秒后可让出前台名额。让位期间保留会话租约和日志写权。普通正文与传输心跳无需恢复前台名额，仍由原有流式链路处理。遇到工具调用、结束或错误时优先恢复执行。含模型和工具等待时，实例默认最多持有 16 条普通会话，人工开权仍按原预算另计。模型请求在途峰值和每秒数据库负载可能增加，见[单实例和三实例对照](CLOUD_SERVICE_ACCEPTANCE_CN.md#模型与远程工具等待让位验收)。

[收件后的调度](CLOUD_SERVICE_OPERATIONS_CN.md)优先提示本地 Worker，跨实例提示丢失时从 PG 补查。首次正常结算后有一秒机会复用当前租约，已有待办且排队公平性、控制和配额均允许时立即尝试，不额外等待追问。复用窗口不随下一轮延长，最多 4 批，每批独立结算。Redis 的 15 秒收件预留到输入确认即结束。

### 一次输入、一次委派、一次汇报

1. 2c 为 `session/prompt` 绑定作用域、付款方和事件号。服务将输入提交到 PG 后移除 Redis 输入，取得会话执行权，向独立的 MongoDB 日志追加用户消息。
2. 助理用 `_device/request` 委派。真实请求按操作号可靠投递，工具开始和普通进度可实时展示。收到设备受理事实后才报告已安排。主轮不占用执行名额等待整个子任务完成。
3. 前台正文首段立即发送，后续按 80 毫秒、64 段、16 KiB 中先到的条件合并。正常完成时把完整正式正文保存在一个终态信封的内部 `message` 字段中，每个请求独立结束。已流出的正文不再整段发送。若模型未流出正文，完整文本作为可靠的 `session/update` 发布一次。
4. 2c 通过 `_device/event` 回传任务结果。需要汇报时唤醒同一主会话，后台草稿不外发。业务终态、可靠信封与已消费结果在同一事务结算。2c 复用原有 ACP 展示与系统推送，静默完成时不创建空消息。

**发送与恢复**　[实时发送](../../box_agent/cloud/live.py)与可靠发布共用一个分片输出流。前台普通正文、临时工具更新每段在 Redis 原子检查期限和写者后追加。发布结果未知时禁止盲重试。接管后若正文已开始，或已有输入但无法确定历史发送状态，不重放、不补尾、不把日志完成当成送达。已提交的可靠信封仍可按原事件号继续发布。详见[输出契约](CLOUD_SERVICE_OPERATIONS_CN.md#2c-消费输出)。

### 调优与上线的边界

现有服务可独立做模型效果实验。测试通过共享工具和 ACP 进入主会话，保持设备、记忆、授权及会话的归属校验。调整助理行为从[助理角色](../../box_agent/cloud/profile.py)、[运行快照](../../box_agent/cloud/context.py)和对应工具的字段说明入手。用同一组消息对比实际委派与用户所见，既要核对写到了哪里，也要检查中途有没有错误重试。

正式放量前仍有三项验证。

| 风险 | 实现现状 | 验证方式 |
| --- | --- | --- |
| 多租户争用 | [调度器](../../box_agent/cloud/worker.py)支持执行进程内租户上限和人工等待额度。[私有入口](../../box_agent/cloud/transport.py)提供可选的队列限额和接收凭据 | 一个租户持续占满并发，其他租户穿插短请求。按租户比较排队时间、首字延迟及超时。另核验 2c 集群级配额 |
| 主会话冷启动 | 实例接管或缓存失效后，SessionStore 从 MongoDB 读取当前完整日志并回放。首批清理仅覆盖安全的纯问答，回放耗时仍随日志增长 | 按历史事件数分组压测，分别记录读库字节数、回放耗时和峰值内存。超过目标时先定位不支持清理的事件和字节占比 |
| 跨端操作 | [委派问答](CLOUD_SERVICE_DEVICES_CN.md#主助理处理委派卡片)已用模拟转发验证。生产端仍需支持完整卡片和操作号去重 | 用真实桌面和云沙盒同时提问，交叉答复、断线重连、重复提交并切换服务实例，核对同一子轮只续接一次 |

主助理直接转发委派卡片时不调用模型。待答记录保存在数据库，后续运行快照尚未投影已答摘要。对“我刚才选了什么”这类追问，需单独验证可见范围和答案归属，避免把自由输入或敏感答复默认加入后续模型请求。

## 本期工作与验收

已完成的本地服务验收见[真实进程、Mock 客户端与存储复测](CLOUD_SERVICE_ACCEPTANCE_CN.md)。运行时开关及接入顺序见[部署和故障接管](CLOUD_SERVICE_OPERATIONS_CN.md#部署和故障接管)。

| 编号 | 交付 | 必须验证 |
| --- | --- | --- |
| BA01 | 独立入口、配置、镜像、探活、排空 | 无沙箱启动、关闭释放资源 |
| BA02 | Redis Inbox 与批次 | 有序、重投去重、接管 |
| BA03 | 多实例调度、背压、租约 | 同会话互斥、跨会话并发、抢占后拒绝旧写者 |
| BA04 | 专属 MongoDB SessionStore | 普通落盘零 SQL、换实例回放、替换中断与延迟回收 |
| BA05 | Python Runtime 适配 | 启动、流式事件、控制、恢复 |
| BA06 | 助理角色与白名单 | 普通会话不变，云端无本机执行工具 |
| BA07 | Run 生命周期 | 多消息多会话匹配、补充与排队、定时唤醒 |
| BA08 | 动态上下文 | 多次调用连续、快照不入历史 |
| BA09 | 助理记忆 | 按轮刷新、冷启动、关闭与撤权 |
| BA10 | 共享设备工具 | 两宿主复用同一工厂，复用上下文中的设备，按需查目录，单独搜索 |
| BA11 | 委派与回执 | 绑定真实设备、会话和轮次，未确认操作不重复执行，结果消费一次 |
| BA12 | 2c 客户端 | 权限、离线可启动、开机和接单合计 30 秒、超时核对与停止 |
| BA13 | Outbox 和流式输出 | 正文按序、接管不续发、可靠信封去重、停止与终态唯一 |
| BA14 | 审批、定向取消与续跑 | 不影响其他任务，迟到回执不复活已停止轮次 |
| BA15 | 版本化 JSON Schema | 独立校验、历史样例回放 |
| BA16 | 监控、集成和容灾 | 多实例、扩缩容、故障注入、回归与部署验证 |

本期不做语言重写、普通 Agent 云端服务化、远程沙箱工具、桌面存储迁移或新增独立任务管理系统。后续可替换 Runtime 和执行位置。服务内契约与 2c 联调状态须分别核实。
