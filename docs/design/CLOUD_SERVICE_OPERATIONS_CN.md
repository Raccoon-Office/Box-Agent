# 云端个人助理运行与 2c 接入

一个实例启动一个 CloudService，使用同一端口提供 HTTP 与 WebSocket。每条长连接只绑定一个用户及一个固定 scope，同一用户同时只能有一个有效绑定，2c 负责路由。一次请求结束后可以更换实例，切换前应解除原绑定。多实例共享 PostgreSQL 和专属 MongoDB。无需独立收发服务或执行器间的网络连接。

- 部署前核对 [2c 配套改动](CLOUD_SERVICE_2C_CN.md) 与 [启动配置](../../box_agent/cloud/__main__.py)。
- 联调时对照 [HTTP 入口](../../box_agent/cloud/server.py)、[WS 收发](../../box_agent/cloud/transport.py) 与 [ACP 适配](../../box_agent/cloud/acp.py)。
- 复测步骤见 [本地验收](CLOUD_SERVICE_ACCEPTANCE_CN.md)，实测证据见 [验证记录](CLOUD_SERVICE_VALIDATION_CN.md)。

## 启动和退出

在仓库根目录安装 cloud 依赖，完成环境变量注入后启动服务。也可单独构建容器镜像。

~~~sh
uv sync --frozen --extra cloud --no-default-groups
uv run --no-sync python -m box_agent.cloud
~~~

~~~sh
docker build -f docker/cloud/Dockerfile -t box-agent-cloud:local .
~~~

服务只向受信任的入口开放。由网关终止 TLS、透传 WebSocket Upgrade 和 Authorization，限制探针与指标访问。令牌、数据库地址和模型密钥由部署平台注入。PG 首次建表需要相应权限，多个实例指向相同的专用库或 schema。生产启动拒绝 SQLite。

环境变量统一加 `BOX_CLOUD_` 前缀。正常部署只需调整 `CONCURRENCY` 控制实例普通会话的总在途数。每次修改配置后重启生效。

| 名称 | 约定 |
| --- | --- |
| DATABASE_URL | 必填，PostgreSQL DSN |
| BACKEND_URL / SERVICE_TOKEN | 必填，2c 服务根地址和服务令牌。使用同一服务令牌认证 WS、HTTP 初始化、后台汇报核对及派发写权检查 |
| GATEWAY_URL | 反向连接时配置固定的 2c WSS 地址。禁止用户名、查询串、片段及跟随重定向。本机回环测试可用 WS。留空仅支持直接连入 |
| BIND / PORT | 默认 `0.0.0.0`、`8080`，仅本机试验可改为 `127.0.0.1` |
| MODEL_URL / MODEL | 必填，模型入口和已授权的模型名 |
| PROVIDER / MODEL_AUTH / MODEL_KEY | 默认 `openai`，可选 `anthropic`。托管网关默认 `2c` 按轮授权，限 OpenAI 格式和受支持的网关。其余端点默认 `key` 并要求 MODEL_KEY |
| MEMORY | 默认 `on`。`off` 关闭记忆快照与记忆工具 |
| CONCURRENCY | 普通会话在途上限 C，默认 32，范围 1–512。模型与远程工具等待计入 C，已连接但没有正在运行任务的用户不计入 |
| GRANT_SLOTS / TENANT_CONCURRENCY | 既有保护项。人工开权额外名额默认 1，范围 0–64。单租户上限默认 0 表示不限制，最高 512。均按实例总量分配 |
| DB_POOL_SIZE / MONGO_POOL_SIZE | 每进程连接池上限默认 3 和 8。多进程时主进程的 MongoDB 池上限为 1，计算整机预算时计入主进程 |
| LEASE_SECONDS / DRAIN_SECONDS | 执行租期和排空时间默认各 30 秒。有效执行租期最多 30 秒，每个租期的三分之一续租。连接绑定有独立期限 |
| LOG_BACKEND | 默认 `mongo`。`sql` 仅供迁移前的旧日志对照，不能接管已经切换到 MongoDB 的会话 |
| MONGO_URI / MONGO_DATABASE | 默认必填，使用支持事务的副本集和助理专属库，需建集合、索引与读写权限。禁止授予 2c 展示库权限 |
| LOG_IMPORT_SQL | 默认 `off`。仅受控导入 CloudService 自己的旧 SQL 执行日志时设为 `on` |
| LOG_COLD_READ_SECONDS | 默认 120，允许 1–3600。冷开固定代次和上界，每页 256 条，超时丢弃本次结果 |
| LOG_COMPACT_INTERVAL / LOG_COMPACT_MIN_EVENTS | 间隔默认 0，关闭后台维护。正数表示两次检查同一会话的最短秒数。事件门槛默认 2000，在业务结算时评估 |
| LOG_COMPACT_MODE | 默认 `preview`，验证候选后才切到 `apply` 发布新代次 |
| LOG_GC / LOG_GC_GRACE_SECONDS | 回收默认 `off`，旧代保护期默认 86400 秒。`on` 要求 MongoDB、正维护间隔和 `apply` |

### 部署和故障接管

1. 部署支持[助理连接和 ACP 路由](CLOUD_SERVICE_2C_CN.md)的 2c。切换前停止新增流量，排空已受理的请求和输出，核对未决操作并备份业务库和执行日志。不同版本不可并发写入同一批会话。
2. 启动新实例，检查 `GET /live`、`GET /ready` 与 `GET /metrics`。先用测试用户跑通握手、首轮、追问、委派、断线和恢复，再逐步扩大路由范围。不要将存活检查替换为就绪检查。
3. 横向扩容部署相同实例，由 2c 选定用户的有效实例。连接关闭时本机撤回排队提示。突然断电时等待旧写权释放或过期。2c 标记中断的普通请求，用户可在相同会话下用新 turnId 重试。
4. 缩容时先摘除入口，保留现有连接用于必要的回执和控制。发送 SIGTERM，等待排空后关闭连接。平台终止宽限期要覆盖排空和网络退出。用原操作号跟踪已派发的设备任务和未决写入。
5. 回滚前先停止新接入并排空写者，核对未决操作、后台汇报及执行日志格式。只能切回兼容当前数据和协议的版本。

[并发分配](../../box_agent/cloud/supervisor.py)根据 CPU 亲和性、容器配额、内存和实例总并发，自动选择 1 至 4 个执行进程。以默认 32 并发、无租户上限且内存充足为例，1、2、4 核分别分配为 1 × 32、2 × 16、4 × 8。单进程时直接调用，多进程时只有主进程拥有用户 WS，子进程通过本机管道接收会话和控制、回送实时输出。主进程按连接顺序发送已提交的 Outbox 消息。子进程退出后父进程自动重启，报告失联期间就绪探针失败。

执行进程如果在两条 SQL 之间暂停，仍可能持有会话和连接行的锁。CloudService 的 PG 连接设置 `idle_in_transaction_session_timeout=3000`，事务内连续空闲 3 秒时由数据库断开该连接并回滚，早于网关 5 秒的锁等待上限。单条 SQL 的执行上限为 10 秒。模型、远程工具与 MongoDB 操作在事务外进行。排障时区分事务内空闲、慢 SQL 与排队，避免单纯调大网关超时。

[本地调度](../../box_agent/cloud/worker.py) 只为当前绑定的 sid 预留执行权。同一会话串行。其他用户排队时，连续追问在结算后回到实例队尾。远程等待保留执行权、日志写权和租户额度。普通人工开权保留同会话独占，暂时归还租户额度，按进程分得的额外名额接纳新会话，答复后优先恢复。总在途不超过 `C + GRANT_SLOTS`。`session.wait` 有独立的操作超时，其单目标和多目标审批都保留原名额，避免超时发生在等待重新分配期间。停止、补充、撤回和回执通过本地通知直达等待者。PG 低频补漏及恢复独立于执行队列。

## 2c 生产输入

两种接入方式都使用 `Authorization: Bearer <服务令牌>`。2c 在建立连接前选择助理运行环境，验证用户、租户、工作区及会话归属。每条 WS 先交换一次绑定信息，后续每条文本消息都是一个 ACP JSON-RPC 对象。服务只允许经过授权的 2c 网关访问。

~~~json
{
  "scope": {"tenantId":"t1","userId":"u1","workspaceId":"w1","sessionId":"s1"},
  "bindingId": "link-1",
  "payerKey": "payer-1"
}
~~~

| 建连方向 | 操作 | 成功标志 |
| --- | --- | --- |
| 2c 主动连入 | 连接 `/acp/ws`，升级后 5 秒内发送上面的握手 JSON，再发送 ACP `initialize` | 2c 收到与请求 id 匹配的初始化响应 |
| 服务主动回连 | 2c 向选定实例 `POST /internal/assistant/initialize`，请求体为同一握手。实例连接 `BOX_CLOUD_GATEWAY_URL`，把握手作为首条 WS 消息发给 2c | 2c 匹配待建立的绑定，校验 HTTP 成功响应中的 `ready` 和 `bindingId`，再用同一 ACP 流程协商能力 |

握手上限 16 KiB。服务为绑定分配独立内部标识，有效期 30 秒，每 10 秒续期。在同一实例重复提交完全相同的反向初始化请求可复用连接。绑定冲突时反向 HTTP 返回 409，正向 WS 以 4409 关闭。鉴权失败、请求不合法、回连失败及未启用回连分别检查 403、400、502、503。切换实例前等待旧绑定释放或过期。

以下各行是独立 WS 文本消息，示例中的请求和应答按收发顺序排列。

~~~jsonl
{"jsonrpc":"2.0","id":"init","method":"initialize","params":{"protocolVersion":1}}
{"jsonrpc":"2.0","id":"init","result":{"protocolVersion":1,"agentCapabilities":{"sessionCapabilities":{"resume":{}}},"agentInfo":{"name":"box-agent","title":"Box-Agent","version":"1.0.10"}}}
{"jsonrpc":"2.0","id":"open","method":"session/new","params":{"cwd":"/","mcpServers":[]}}
{"jsonrpc":"2.0","id":"open","result":{"sessionId":"s1","_meta":{"agentKind":"assistant"}}}
{"jsonrpc":"2.0","id":"web/1","method":"session/prompt","params":{"sessionId":"s1","prompt":[{"type":"text","text":"整理本周待办"}],"_meta":{"turnId":"T1"}}}
~~~

- 2c 在绑定阶段分配稳定主会话 ID。`session/new` 返回该 ID，已有会话用 `session/resume`。`initialize` 仅协商能力，HTTP 初始化只负责建连。按协商结果开放图片、历史操作等可选能力。助理不挂载外部 MCP 或宿主文件目录。
- 2c 为每次普通输入分配独立 RPC id 和稳定的 `params._meta.turnId`。同一会话可有多个待处理请求。CloudService 按会话和 turnId 去重，成功后以原 RPC id 返回终态。同一连接内尚未结束的 id 不能并发复用。新请求重用已接收的 turnId 时返回 -32602，用户主动重试需分配新的 turnId。明确补充和撤回沿用[控制协议](#补充取消与委派结果)。
- 2c 清除客户端自报的受信字段，逐轮核验 `params._meta` 中的 `org`、`resources` 和 `richCards`。个人付款使用握手中的默认 `payerKey`，省略 `org`。组织付款由 2c 设置非空组织代码 `org`。不同付款方单独执行，模型授权按原始轮次逐项核验。
- 附件使用 `resource_link`。2c 在 `params._meta.resources` 中提供 URI 到 artifactId 的授权映射，例如 `{"asset://ref":"asset-1"}`。本地文件 URI、缺少授权的资源、未知内容块均不能送给模型。
- 2c 先验证设备事件和系统事件的来源，禁止终端自行发送 `_device/event`、`_session/event` 或伪造反向请求的答复。业务身份按已验证的绑定和事件内容确定。
- 开启反向连接后，服务通过 `POST /internal/assistant/wake` 向 2c 提示有离线待办，请求体为 `{"scope":{...}}`。2c 合并重复提示，按当前归属建连。其他工作区的事件须切换至正确绑定后处理。

## 2c 消费输出

| 消息 | 2c 处理 |
| --- | --- |
| `session/update` | 按 sessionId 和 `params._meta.turnId` 关联正文、工具状态、补充回显及卡片。复用沙盒的 `messageDisplay` 识别消息边界。用户输入回显、空关联更新不会开启新的助理回复 |
| JSON-RPC `result` 或 `error` | 逐个结束原请求。合批成功时多条结果携带各自的 turnId 和相同的 primaryTurnId，一份正文只显示一次。没有正文也应处理终态。结合 `stopReason`、`_meta.ok`、`runStatus` 和 `completed` 判断结果 |
| 带 id 的反向请求 | 按[双向 ACP](#双向-acp)处理设备委派和审批，原样恢复 Agent 的请求 id |
| 后台主动输出 | 按[自主轮次](CLOUD_SERVICE_SCHEDULE_NOTIFICATIONS_CN.md#能力目录与后台汇报)处理。前台已登记待处理请求时也要保留后台汇报。由 2c 通过 [`POST /internal/assistant/reports`](CLOUD_SERVICE_SCHEDULE_NOTIFICATIONS_CN.md#后台汇报核对)定期或在重连时核对完整结果 |

正文片段和临时工具进度通过当前连接实时发送。服务在 WS 写成功后推进内部发送位置，完整正式答复仅保存在服务内部，2c 使用收到的 ACP 内容构建可见消息。连接失效时，前台已流出的部分保留并标记中断，不能根据断流推断成功或重新追加旧内容。

### 断线后的审批与答题

重连时，仅对仍处于等待审批状态、请求号匹配、未过期且尚未回答的子任务恢复原 `session/request_permission`。2c 按作用域、操作号和审批号去重，保留原 RPC id。普通开权不跨连接重发。委派任务按原操作号核对，已经派发的 `input.respond` 不能因断线再次调用。

主会话卡片只在确认答案未被消费后开放重答。MongoDB 提交结果不明时，接手者先取得日志写权并核对输入凭据。设备回调可跨连接推进任务状态，旧连接的 JSON-RPC 应答不得发往新连接。

### 派发写权校验

2c 在接受新的设备操作前，使用服务令牌向 CloudService 调用 `POST /internal/assistant/authority`。参数来自已验证的连接、原始 JSON-RPC id 及 `_device/request` 中的操作号。

~~~json
{
  "scope": {"tenantId":"t1","userId":"u1","workspaceId":"w1","sessionId":"s1"},
  "rpcId": "as-101",
  "operationId": "op-1"
}
~~~

服务据此核对原操作、写者和截止时间。2c 仅在 `allowed=true` 且仍处于有效窗口时接受本次派发。授权窗口为 250 毫秒，网络和本地排队时间计入预算。开机等耗时步骤完成后、真正接单前重新验证。拒绝、超时或代次失效时停止下发。以作用域和 operationId 幂等处理已接单操作，结果未知时核对原业务回执。

## 监控与排障

| 现象 | 检查顺序 |
| --- | --- |
| 存活正常但未就绪 | `/live` 仅表示进程存活。`/ready` 检查 PG、已启用的 MongoDB、日志迁移阻塞、子进程就绪和排空状态 |
| 新输入等待变长 | 对比 `worker_concurrency`、`active`、`waiting_grants` 和排队时间。active 包含模型、工具和人工开权等待。仅人工开权答复后需要等待可用名额，查看 `resuming`、`resume_ms` 与 `resumed` |
| 反复重连或无结果 | 排查连接绑定、网关 WS 超时、反向请求与旧执行租期。核对 `worker_processes`、`workers_ready`、`worker_restarts`、`worker_timeouts`、`lost_lease` |
| 读写异常 | 核对 `claim_failures`、`bind_failures`、`run_failures`、`queue_full`、`migration_blocked` 与存储日志。计数器按时间窗口取差分，缺失字段按 0 处理 |

## 执行日志迁移与定期清理

2c 单独保存、读取和清理面向用户的历史。CloudService 只处理本次 ACP 输入、授权任务及记忆能力，在自己的 MongoDB 库保存执行日志。禁止借用展示历史、检索原始问答或降级到空日志。PG 保存 Inbox、Outbox、委派与外部操作凭据。

1. 准备专属 MongoDB 副本集，确认可建索引、执行事务及多数派读写。停旧程序领取，排空写者，备份 PG 和专属 MongoDB。旧镜像不了解新的存储绑定，禁止新旧写者并行。
2. 新会话首次领取后建立绑定。存量执行日志默认拒绝读取，启用导入后，按原作用域读取 CloudService 的 `agent_session_events`，逐页复制并校验已写前缀和每页内容，再提交绑定及输入凭据。先用副本演练，大日志初次全读需在租期内完成，分页期间续租，超时或内容不一致应隔离排查。保留旧表只作审计与对照。
3. 先验证冷开、接管、输入去重、停止和外部操作核对。MongoDB 头负责裁定每次提交。PG 的 `agent_sessions.log_size` 只记录业务位置。MongoDB 领先时接管方补齐输入凭据。已迁移后遇到缺头、缺块、位置落后、代次不符时停止执行，禁止回读旧表。回退到兼容同一格式的版本，已产生新日志时不可直接切回 SQL。
4. 独立验证备份、恢复和删除策略后，按需将 `LOG_COMPACT_INTERVAL` 设为正数。维护线程从 PG 到期索引领取空闲会话，不持有 PG 事务等待 MongoDB。跳过未完结的任务、挂起、待答卡、控制、待处理收件和未知结果。新消息在准备期间到达时，发布前复查并让路。会话 ID 保持不变。
5. 当前只重写已成功生成格式 2 摘要的闭合纯问答，精简被覆盖的旧请求与步骤记录，保留输入、答复、摘要和终态。含设备、工具、历史修订或依赖不明的日志保持原样。维护读取限定 8192 条、32 MiB，候选限 4096 条、8 MiB。开关不会主动生成摘要。热会话、超限或不支持的日志仍可能增长。
6. 预览通过后使用 `apply`，MongoDB 原子发布新一代并标记上一代退役。PG 在维护前后核对代次和大小，切换途中退出由下次接管修复。单独开启 `LOG_GC` 后，等待保护期结束，在首次删除前冷开验证新版本的原始发布区间。首批删除成功才清验证标记。后续分批回收，旧代未回收前不再重写。发现异常先关闭维护，保留两端事实和新收件，按作用域核对后向前恢复，禁止回拨指针。

维护按首次达到门槛的实际时间调度。每读 128 条算一页，第一页、末页和扫描途中约每 50 毫秒复查新输入和租期。遇到前台请求就让行。一次正在进行的 MongoDB 操作、压缩计算和替换事务仍会增加排队时间。冷开对完整生效日志进行投影，超出维护预算的大日志仍会占用内存。

### 迁移故障处理

- 当待处理会话的日志后端与配置冲突，或日志已隔离，调度器跳过该会话。`/ready` 返回 503 并报告阻塞量，`/metrics` 中的 `migration_blocked` 和 `migration_oldest_seconds` 表示无法领取的会话数和最早就绪时间距今的秒数。其他符合条件的会话可继续被内部 Worker 领取。避免把就绪失败配置为存活探针重启条件。
- 先核对后端和导入开关。对已绑定的缺头、版本不符、代次异常、已确认前缀丢失、损坏的 SQL 事件或同一输入 ID 的种类与指纹冲突，查 `agent_log_quarantine`。该表只存 sid、原因类型和时间。停止该作用域的写入并备份，逐项对照原始执行日志、输入凭据和恢复位置。修复并在副本冷开验证后，按确切 sid 与 detected 时间解除该条隔离，观察下一次领取和回放。禁止批量解除或借用展示库补齐。
- PG 从获得行锁后起算有效期。跨库绑定和续租扣除连接、锁等待和请求耗时。MongoDB 使用固定到期时间与本地单调时钟，在写头和提交前校验。撤销失败时等 PG 自然过期。已发出的提交回包丢失仍属未知，接管方必须以实际日志头和已提交分块为准。

## 云端 LiteLLM

Test 使用 `BOX_CLOUD_MODEL_URL=https://code-test.xiaohuanxiong.com/api/web/llm/v2`、`BOX_CLOUD_PROVIDER=openai`、`BOX_CLOUD_MODEL_AUTH=2c`。每个部署配置一个已授权的目录模型 ID。使用 [Box-Agent 的模型客户端](../../box_agent/cloud/models.py)，沿用普通会话的 API 格式、工具流、客户端头、组织计费头及云端 `X-Raccoon-Client-Type: web` 标记。API 基址来自部署配置，用户消息和模型参数均不能覆盖。

2c 须为每轮 `model.authorize` 校验 scope、模型权限、ownerEpoch 和额度，通过受信任的 HTTPS 内部通道返回仅用于该轮的访问授权。个人账号的 orgCode 明确传 null，组织账号传授权的组织代码。缺失组织字段、凭据不合法、授权失败时终止本轮并返回错误。启动进程不读取本机登录文件。主模型与压缩模型在同一 Run 中使用同一个客户端，结束时关闭。凭据不进入工具、输入流、Run 快照、Session Log 或 Outbox。2c 和反向代理须对该方法禁用请求/响应体日志及缓存。凭据需覆盖一次 Run 的执行时长，服务不会用其他用户的凭据续期。

### 中断与恢复

| 场景 | 处理方式 |
| --- | --- |
| 终端和 2c 断线 | 2c 管理终端重连与展示历史。若 CloudService 的绑定仍有效，不得据此重复派发 |
| 助理连接失效 | 旧写者停止工作，等待释放或过期后再接入。2c 为未结束的普通请求标记中断。用户主动重试时保留 sessionId，使用新的 turnId 和 RPC id。不得自动重跑原请求或拼接中断正文 |
| 已经委派或审批 | 保留已接单任务、原操作号和未过期审批。未知写入先查原回执，原任务的迟到结果需重新校验作用域和操作绑定 |
| 后台工作中断 | 核对依赖、实际日志位置和已执行的外部操作。仅允许通过写权及日志一致性检查的工作继续。后台正式汇报由 2c 在重连或定期核对时按 turnId 去重 |

同一连接内的进程故障和网络绑定失效分别处理。排查时结合[恢复测试](../../tests/cloud/test_recovery_fixes.py)、[停止竞争](../../tests/cloud/test_control_recovery.py)和[连接测试](../../tests/cloud/test_connections.py)，保留已提交的业务终态、用户决定、委派和审批记录。

## Ask User 对接

**复用现有 ACP。** 提问沿用 `session/update` 的 `tool_call` 和 `tool_call_update`。成功结束的工具更新通过 `rawOutput` 提供 `user_input_request` 或 `user_decision_request`。当前 Prompt 以 `end_turn` 结束，之后可以继续聊天。2c 保存卡片和答复，并向各在线终端同步交互状态。

例如，用户在另一台设备上选择 PDF。新的 turnId 属于本次答复，requestId 和 toolCallId 来自原卡片。

```json
{
  "jsonrpc": "2.0",
  "id": "reply-2",
  "method": "session/prompt",
  "params": {
    "sessionId": "main",
    "prompt": [{"type": "text", "text": "选择 PDF"}],
    "_meta": {
      "turnId": "t2",
      "userDecision": {
        "requestId": "decision_1",
        "toolCallId": "call_1",
        "requestType": "decision",
        "decisionKind": "delivery_format",
        "selectedOptionId": "pdf",
        "trigger": "user"
      }
    }
  }
}
```

| 项目 | 约定 |
| --- | --- |
| 身份 | 2c 逐轮核验付款方。后台设备及定时事件需绑定原授权。后台 `model.authorize` 用 `triggerEventId` 指向原始可信事件，由 2c 校验。 |
| 文本输入 | 使用 `requestType=input`、`decisionKind=missing_input`、`customText`，原卡片的 missingFields 不能更改。单选可按 allowFreeform 改用自定义文本。 |
| 限时默认 | 复用普通工具的 autoSubmit。仅当 allowed 为 true、推荐项匹配且已过 effectiveSeconds，才接受 `trigger=timeout`。客户端或 2c 负责触发并提交，CloudService 不在进程中等待。默认值和手动选择共用同一个认领事务。高风险或缺少必要信息时必须人工回答。 |
| **可选 ACP 扩展** | 2c 确认终端支持并设置 `params._meta.richCards=true` 后，开放多选和纯文本预览。rawOutput 可增加 `selectionMode=multiple`、`preview`，多选答复带 `selectedOptionIds` 数组且仅限手动。其他终端仍用单选和文本。 |
| 回执 | 格式错误、选项无效、跨作用域、付款方不符或已回答的问题返回 -32602。用户主动改选通过新消息说明。 |
| 存储 | 服务启动创建 agent_questions，按 sid 和 request_id 定位交互，保留原运行、可信付款标识、发卡时间、卡片投影和被受理的答复事件 ID。历史与模型上下文仍来自 Session Log。 |
| **委派任务的 ACP 扩展** | 主助理沿用上述客户端答复格式。设备通过 `_device/event` 上报完整 `inputRequest`，通过 `_device/request` 新增的 `input.respond` 接收用户手动答复。目标从服务端绑定恢复，模型不能代答。见[报文与接入说明](CLOUD_SERVICE_DEVICES_CN.md#主助理处理委派卡片)。 |

### 补充、取消与委派结果

- 2c 在 `params._meta.turnId` 指定原轮。`_inject` 返回 pending 表示补充已入队，`session/update` 的 `update._meta.inputStatus` 再返回 injected、cancelled 或 discarded。相同 injectionId 的不同正文不能覆盖原输入。仅已消费的补充授予附件引用。
- `session/cancel` 在排队期间仅撤回指定输入。运行中的合批回复由首条 primaryTurnId 控制。取消次要轮次只返回带 primaryTurnId 的关联更新。停止主轮不连带撤销已接单任务。停止指定子任务时使用 `params._meta.operationId`，兼容 `params.operationId`。两处都传时必须一致。2c 需在 SDK 编解码前保留原始目标。操作号缺失或有冲突时禁止将定向取消降级为停止整轮。
- `$/cancel_request` 只涉及单个 RPC，接收端可以忽略。真正停止执行使用 `session/cancel`。
- 主轮结束后仍按原主轮和操作号核验子任务，向设备发出停止前复核当前授权。设备目录超时保留取消意图。`accepted=true` 只进入 `cancellation_pending`，收到取消终态才标停。若完成或失败先到，保留真实结果。`accepted=false` 结束该笔取消，不能据此伪造任务终态。
- 查询到的子任务结果需要模型可见回执、完整回复和同一笔输出事务才推进消费位置。回调乱序时根据原委派核对接单记录。暂停、取消、截断回复保留未汇报结果。

## 双向 ACP

[CloudACPConnection](../../box_agent/cloud/rpc.py) 复用普通设备协议。以下示例为助理通过 `_device/request` 发起首轮委派。设备发现使用同一方法，operation 为 `list`。助理还可提供 `session_search`，对应 operation 为 `session.search`。2c 必须在服务端限定为授权的设备执行任务索引，拒绝返回助理主会话、展示历史和消息正文。`session.read` 与 `session.get_turn` 仅面向授权执行任务，需校验会话、设备及轮次归属。

~~~json
{
  "jsonrpc": "2.0", "id": "as-101", "method": "_device/request",
  "params": {
    "version": 1, "sessionId": "s1", "parentTurnId": "t1",
    "operation": "session.start", "operationId": "op-1", "deviceId": "managed-01",
    "args": {"instruction": "分析销售数据"}
  }
}
~~~

2c 根据连接身份和原始请求校验授权、幂等接单并派发。接单后保留原始 id，在同一主会话的 WS 上回复。

~~~json
{"jsonrpc":"2.0","id":"as-101","result":{"deviceId":"managed-01","sessionId":"child","turnId":"t2","status":"accepted"}}
~~~

- 2c 在派发前[校验写权](#派发写权校验)。常规接单最多 10 秒，需要开机的派发最多 30 秒。排队消耗同一预算。超时后禁止补发尚未执行的动作。
- 2c 校验回应方、原调用和归属后恢复原始 RPC id。成功只带 result，失败只带 error。服务按 scope 和 RPC id 匹配到 `agent_acp_calls`，唤醒等待方。普通回包不排入模型队列。
- 设备端进度和终态使用带 id 的 `_device/event`，仅由 2c 校验后转发。共享委派模块按原操作、设备、子会话和轮次校验，在 Session Log 持久化和处理乱序后回复 recorded。无确切派发结果时等迟到回包或可信设备事件，禁止重新发起同一任务。
- 设备开权和执行审批共用 `session/request_permission`。前者确认后重新读取目录。后者允许释放 Worker，回包只触发审批处理，检查原请求、选项、过期、取消和最新子轮，再以 `permission.apply_decision` 经 `_device/request` 下发。
- 按普通会话的 `_meta.device={"version":1,"stateUpdates":1}` 协商 `_session/device_state_update`。仅发送共享模块筛选后的卡片快照。完整字段和选项见[设备委派协议](../DEVICE_DELEGATION_BACKEND_HANDOFF_CN.md)。

## 2c 支持服务

`POST /internal/assistant/v1/operations` 使用服务令牌，仅承载上下文、模型授权、记忆、计划等支持服务。HTTP 方法表和 Schema 拒绝设备委派、设备授权和设备审批调用。每次调用带 scope、runId、ownerEpoch、operationId、method 和 params。

| 方法 | 处理要求 |
| --- | --- |
| context.get | 当前 time、timezone、approvals、schedules。如已包含结构化 devices，则仅取 deviceId 与 deviceName 协助识别，不要求每轮查询。在线状态和授权在执行时核验 |
| model.authorize | 请求携带 params.model，前台提供 params.turnIds，后台提供按[计划时刻](CLOUD_SERVICE_SCHEDULE_NOTIFICATIONS_CN.md#触发实例)或[设备进度](CLOUD_SERVICE_DEVICES_CN.md#连接和回执)确定的 params.triggerEventId。result 包含 accessToken、orgCode，可带 clientInfo |
| operation.get | 核对支持服务未确认的写入，已确认时返回 `result.state=recorded` 和原始回执 `result.result`。仅对目录显式声明 [device.operation.get](CLOUD_SERVICE_DEVICES_CN.md#cloudservice-的可选设备能力) 的原委派，后台可追加只读核对 `session.start` 或 `session.send`，须回显原方法、操作号及 Run，禁止重派 |
| memory.snapshot | 2c 每轮按连接绑定的用户、组织、会话和授权状态读取云记忆快照。支持 ifVersion，返回 enabled、version、instructions、index。授权仍有效且版本匹配时可返回 unchanged |
| memory.read / memory.search / memory.write | 核心读取返回 path、content、exists、revision、read_id。写入包含 read_id、base_revision、content_sha256、model_request_id 和内容。服务端按 scope 校验授权，单次消费读凭证并拒绝版本冲突。检索请求省略 mode、固定 include_qa=false，禁止检索或返回展示问答。2c 需在服务端隔离数据，客户端过滤仅作补充 |
| schedule.list / schedule.draft | list 查询计划。draft 支持创建、更新、取消，以及目录声明后的暂停和恢复。变更旧计划时必须复核标识和版本。2c 返回 draftId 并等待本人确认。详见[触发实例与通知约定](CLOUD_SERVICE_SCHEDULE_NOTIFICATIONS_CN.md) |

写操作先记录意图，网络超时后用原操作号查询。服务内部写入校验租约和日志长度。2c 还应在接受外部操作时按 scope 校验有效写者代次，原子记录操作号及接单结果。重投返回同一结果，过期代次不能产生新副作用。401、403、409、400、404、422 表示明确拒绝。2c 能证明确实未发出且已阻止迟到派发时才返回 `delivery=not_sent`。本地超时、5xx 和响应绑定不匹配均视为执行结果未知。禁止把“已入队”解释为“已执行成功”。

### 云记忆授权与写入

2c 负责将助理身份关联到受管云记忆宿主，核验记忆开关和数据作用域。CloudService 只在本轮获得授权后使用快照。收到撤权事件时清空缓存和工具读凭证。快照不可用时，本轮继续对话并停用记忆工具。

用户主动保存的内容通过共享记忆工具提交。写入结果不明确时，用原操作号核对回执。普通问答完成时直接结算本轮。自动学习所需的 QA、证据与经验任务由云记忆宿主管理，助理来源的接入由 2c 验证。CloudService 不读取用户展示历史。
