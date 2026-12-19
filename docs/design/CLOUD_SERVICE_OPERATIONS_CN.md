# 云端个人助理运行与 2c 接入

本页以 `feat/cloud-service` 的 [启动入口](../../box_agent/cloud/__main__.py)、[传输](../../box_agent/cloud/transport.py) 和 [实时发送](../../box_agent/cloud/live.py) 为准。先看 [2c 接入任务与上线顺序](CLOUD_SERVICE_2C_CN.md)。本地模拟服务只验证协议和服务行为，生产 2c、设备与真实用户身份仍须联调。

## 启动和退出

使用独立 PostgreSQL 数据库或 schema，Redis 使用独立前缀。启动时在 PostgreSQL 事务锁内首次建表，账号需要建表和读写权限。后续结构变更需要先迁移。生产进程拒绝 SQLite。开发单测使用 SQLite 和同一套日志、租约、事务与调度接口。服务端口仅在集群内部暴露。生产连接使用受控网络、传输加密和密钥管理。

~~~sh
uv sync --frozen --extra cloud --no-default-groups
uv run --no-sync python -m box_agent.cloud
docker build -f docker/cloud/Dockerfile -t box-agent-cloud:local .
~~~

**一个实例执行一次上面的启动命令。容量只配 `BOX_CLOUD_CONCURRENCY`，不填默认 8。** 配置值 C 限制前台同时推进的主会话数。主模型、摘要和可确认整体在等待的串行远程工具，等待超过 30 毫秒时让出名额，模型和工具等待合计最多额外接纳 C 条会话。默认可同时推进 8 条，计入外部等待后最多持有 16 条，原有人工开权另计。同一个主会话仍串行，多条消息可以合批。无需配置进程数、每进程并发、内部地址或额外端口。需要多机容灾时部署多个相同实例，各自使用同一组数据服务和分片配置。

启动前注入以下环境变量，所有名字均加前缀 `BOX_CLOUD_`。运行容器时通过部署平台的 Secret 注入凭证。

| 名称 | 含义 |
| --- | --- |
| ROLE | 默认 `all`，常规部署省略。保留 `relay`、`runner`、`receiver`、`publisher` 供已有分角色部署及对照测试使用 |
| DATABASE_URL / REDIS_URL | 所有角色均需 PostgreSQL DSN 和同一套 Redis 分片配置。执行进程也直接发送实时正文 |
| LOG_BACKEND | 默认 `mongo`。仅旧日志对照环境显式选择 `sql`。已迁移会话在新程序的 SQL 模式下不可领取 |
| MONGO_URI / MONGO_DATABASE | 默认必填。使用支持事务的副本集和助理独立数据库，所有副本共享。账号仅限该库读写、建集合和索引，禁止授予 2c 展示库权限 |
| MONGO_POOL_SIZE | 每进程默认 8，部署时合计各进程与各节点的连接预算 |
| LOG_IMPORT_SQL | 默认 `off`。仅在受控迁移期间使用 `on`，范围为 CloudService 自己的旧执行日志 |
| LOG_COLD_READ_SECONDS | 默认 120，允许 1–3600。固定代次和上界，冷开每页 256 条。每页 MongoDB 超时 10 秒，页间检查总预算。超时丢弃本次结果 |
| OUTPUT_ACK | 默认 `off`。保持关闭即可按 Redis 发布结果结算。仅兼容已实现连续确认的可靠信封消费者。实时正文永远不参与该机制 |
| LOG_COMPACT_INTERVAL | 默认 0，关闭后台重写和回收。正数为同一会话两次维护检查的间隔秒数。每实例单路，每秒至多领取一个空闲会话 |
| LOG_COMPACT_MIN_EVENTS | 默认 2000。业务结算达到门槛才登记候选。调低门槛后，存量会话在后续结算时重新评估 |
| LOG_COMPACT_MODE | 默认 `preview`，只生成和验证候选，检查 `/metrics` 的 `log_preview`。确认后用 `apply` 发布新版本 |
| LOG_GC | 默认 `off`，保留退役版本。仅在独立 MongoDB、维护间隔为正、模式为 `apply` 时允许设置 `on` |
| LOG_GC_GRACE_SECONDS | 默认 86400。旧版本最短保留时间，启用维护前按审计、备份与恢复要求调整 |
| BACKEND_URL / SERVICE_TOKEN | 2c 服务根地址与服务身份 |
| MODEL_URL / MODEL | 固定的模型入口和模型目录中已授权的模型名 |
| MODEL_AUTH / MODEL_KEY | 产品 LiteLLM 网关默认 2c，按 Run 授权。其他端点默认 key，此时必须提供 MODEL_KEY |
| PROVIDER | 默认 openai，也可选 anthropic |
| PREFIX / SHARDS | 默认 box 和 16。须与 2c 保持一致，变更前先排空原分片 |
| CONCURRENCY | 实例前台总并发 C，1–512，默认 8。外部等待预算自动按 C 计算。修改后重启生效 |
| GRANT_SLOTS | 默认 1，允许 0–64。等待人工开权时，允许其他会话借用的额外并发。按会话计数，包括人工开权在内最多持有 2 × CONCURRENCY + GRANT_SLOTS 条会话。设为 0 只关闭人工开权的额外预算 |
| TENANT_CONCURRENCY | 实例内单租户常规并发上限，默认 0 表示不限制。正数最大 512。模型和工具等待继续计入租户额度，人工开权等待时保留租约并暂时归还租户额度。已有执行者可直接接收停止、撤权和待决答复，单独的控制任务及到期取消核对可走专用限制路径。失主的普通主轮即使收到停止也要先取得常规名额再恢复。集群级配额仍由 2c 统一控制 |
| DB_POOL_SIZE | 每个进程最大 PostgreSQL 连接数，默认 3。独立于活跃会话上限 |
| LEASE_SECONDS / DRAIN_SECONDS | 默认各 30 秒，续租间隔为租期三分之一 |
| MEMORY | on 开启，off 关闭自动加载、候选提取与全部记忆工具 |
| BIND / PORT | 默认 0.0.0.0 和 8080。Lab 使用 127.0.0.1。GET /live、/ready、/metrics 返回 JSON |

### 部署和故障接管

- 默认 `all` 在[启动时分配并发](../../box_agent/cloud/supervisor.py)。取可用 CPU、总并发除以 2 向下取整、4 和已启用的单租户上限中的最小值，至少 1。CPU 按系统核数、进程亲和性与容器可见的 CPU 配额取小值。检测到容器内存上限时，按每进程 256 MiB 估算，包含多进程时的收发主进程。该估算用于限制进程数，长上下文还需额外内存。单 Worker 时收发和执行同进程。多 Worker 时主进程负责收发、探针和子进程管理。父子进程共用现有管道传递会话提示、控制通知、可用名额、待发布信号、心跳和退出请求。心跳使用独立写入线程，事件循环仍负责生成报告。无需额外监听端口。
- 内存充足且使用默认租户设置时，总并发 8 在 1、2、4 核上分别分配为 1 × 8、2 × 4、4 × 2。总并发 10 在 4 核上分为 3、3、2、2。余数按顺序分摊。额外开权名额和租户上限也按实例分摊，不能跨进程临时调借。默认 1 个额外名额只在首个 Worker 等待开权时可用。
- 各 Worker 只借出本进程内的名额。等待期间继续持有并续签 PG 会话租约和 Mongo 写权。已收到响应的会话按就绪次序优先恢复，跳过暂时没有租户额度的请求。PG 领取中的任务预占一个名额。同一会话同时最多借出一个名额，达到在途上限时只停止接新会话，已有会话仍可交还名额。
- 主模型开始等待后使用一个 30 毫秒计时器，连续正文不反复重置。让位后仍由原会话流式处理并经进程内有界队列发送。首段直接发送，后续按 80 毫秒、64 段、16 KiB 中先到的条件合并。切换消息、遇到可见工具事件或结束时先刷新余文。网络和调度可能增加实际间隔。
- 思考、工具参数、混合元数据、正常结束、流耗尽和读取错误都先恢复前台名额。摘要客户端保持原有借还规则。慢消费者处理上一段文字的时间不会算作供应商超时。旧读取仍在清理时，重试先取得名额。
- 默认会话租期 30 秒，约每 10 秒续租一次。续租失败会取消执行，但无法撤回已经发往网络的命令。实时发送还会在 Redis 中检查截止时间、代次和 Run。PG 主动释放与新实例登记 Redis 标记之间存在时间差，切换前应先排空旧写者，故障演练要覆盖在途迟到包。
- 等待恢复名额的时间不计入模型无响应时限。设备回执先按原期限接收，提交操作结果后才能把执行结果交还主循环。多目标等待、并行工具、后台任务、主动取消和对账不额外借位。人工开权仍有原定时限，收到答复后等待恢复不挤占审批和后续复查的期限。
- 连接池按进程计。多 Worker 情况下，N 个执行进程加主进程的 PG 连接池上限为 `(N + 1) × DB_POOL_SIZE`，MongoDB 每节点业务池上限为 `N × MONGO_POOL_SIZE + 1`，额外 1 条供主进程探针使用。4 个 Worker 的默认上限分别为 15 和 33，另计 Mongo 监控连接。单 Worker 情况下默认分别为 3 和 8。扩副本前核算总连接、内存和模型额度。
- `/metrics` 的 `worker_concurrency` 为实例常规总额度，`worker_processes` 为计划执行进程数，`workers_ready` 为当前就绪数。子进程首次上报限时 60 秒，随后超过 5 秒无心跳判未就绪，15 秒无心跳强制回收。退出后按退避策略补齐，见 `worker_restarts` 和 `worker_timeouts`。等待替换时其他进程继续领取。主进程异常退出时内部执行进程随管道关闭退出。原会话等待租约到期后由可用实例接管。
- 独立 `runner` 仍为单进程，需要访问 Redis 发送实时更新。独立收发角色无需模型、2c 和 MongoDB 凭证。切换到 `all` 时核算新旧执行额度，保持分片数不变。内部子进程在启动事件循环前按配置预加载数据库与模型 SDK，再执行 `gc.collect()` 和 `gc.freeze()`。请求对象仍正常参与垃圾回收，需观察首次就绪和驻留内存。
- `/live` 仅说明探针可响应。`/ready` 检查当前角色所需的数据服务，执行进程还要核对日志迁移积压。分角色后，单个健康实例无法证明整条链路可用。观测 `/metrics` 中对应循环的 `*_polls`、`*_failures` 增量与端到端探针。停机先停止抢租，在排空预算内保留在途请求的收发，超时后由接替者从持久状态恢复。
- 设备首次开权沿用同一轮请求和原会话写权。人工等待时保留原会话顺序，其他会话可按额外预算执行。授权答复或超时后，按原租约重新取得常规名额和租户额度，再继续处理。多个设备同时询问只按一个会话借出或收回名额。允许执行前必须重新查目录。已经委派的审批和问题卡通过持久记录释放原执行者。前者与后者的并发预算不能混算。
- 升级前请审查 [PG 建表与迁移](../../box_agent/cloud/database.py)，包括 Outbox 分发序列、未发送索引、可靠发布队列和触发器。存量大表先在等量副本测量 DDL、锁等待和回填时间。先部署可读两种输出的消费者，排空旧包与旧写者再切换，防止旧发布者继续逐段写入。新部署优先隔离 PG、MongoDB 和 Redis 前缀。

## 执行日志迁移与定期清理

2c 单独保存、读取和清理面向用户的历史。CloudService 只处理本次 ACP 输入、授权任务及记忆能力，在自己的 MongoDB 库保存执行日志。禁止借用展示历史、检索原始问答或降级到空日志。PG 的 Inbox、Outbox 及操作凭据用于可靠交付与对账。

1. 准备专属 MongoDB 副本集，确认可建索引、执行事务及多数派读写。停旧程序领取，排空写者，备份 PG 和专属 MongoDB。旧镜像不了解新的存储绑定，禁止新旧写者并行。
2. 新会话首次领取后建立绑定。存量执行日志默认拒绝读取，启用导入后，按原作用域读取 CloudService 的 `agent_session_events`，逐页复制并校验已写前缀和每页内容，再提交绑定及输入凭据。先用副本演练，大日志初次全读需在租期内完成，分页期间续租，超时或内容不一致应隔离排查。保留旧表只作审计与对照。
3. 先验证冷开、接管、原号重试、停止和补投。MongoDB 头负责裁定每次提交。PG 的 `agent_sessions.log_size` 只记录业务位置。MongoDB 领先时接管方补齐输入凭据。已迁移后遇到缺头、缺块、位置落后、代次不符时停止执行，禁止回读旧表。回退到兼容同一格式的版本，已产生新日志时不可直接切回 SQL。
4. 独立验证备份、恢复和删除策略后，按需将 `LOG_COMPACT_INTERVAL` 设为正数。维护线程从 PG 到期索引领取空闲会话，不持有 PG 事务等待 MongoDB。跳过未完结的任务、挂起、待答卡、控制、待处理收件和未知结果。新消息在准备期间到达时，发布前复查并让路。会话 ID 保持不变。
5. 当前只重写已成功生成格式 2 摘要的闭合纯问答，精简被覆盖的旧请求与步骤记录，保留输入、答复、摘要和终态。含设备、工具、历史修订或依赖不明的日志保持原样。维护读取限定 8192 条、32 MiB，候选限 4096 条、8 MiB。开关不会主动生成摘要。热会话、超限或不支持的日志仍可能增长。
6. 预览通过后使用 `apply`，MongoDB 原子发布新一代并标记上一代退役。PG 在维护前后核对代次和大小，切换途中退出由下次接管修复。单独开启 `LOG_GC` 后，等待保护期结束，在首次删除前冷开验证新版本的原始发布区间。首批删除成功才清验证标记。后续分批回收，旧代未回收前不再重写。发现异常先关闭维护，保留两端事实和新收件，按作用域核对后向前恢复，禁止回拨指针。

维护按首次达到门槛的实际时间调度。每读 128 条算一页，第一页、末页和扫描途中约每 50 毫秒复查新输入和租期。遇到前台请求就让行。一次正在进行的 MongoDB 操作、压缩计算和替换事务仍会增加排队时间。冷开对完整生效日志进行投影，超出维护预算的大日志仍会占用内存。

### 迁移故障处理

- 当待处理会话的日志后端与配置冲突，或日志已隔离，调度器跳过该会话。`/ready` 返回 503 并报告阻塞量，`/metrics` 中的 `migration_blocked` 和 `migration_oldest_seconds` 表示无法领取的会话数和最早就绪时间距今的秒数。其他符合条件的会话可继续被内部 Worker 领取。避免把就绪失败配置为存活探针重启条件。
- 先核对后端和导入开关。对已绑定的缺头、版本不符、代次异常、已确认前缀丢失、损坏的 SQL 事件或同一输入 ID 的种类与指纹冲突，查 `agent_log_quarantine`。该表只存 sid、原因类型和时间。停止该作用域的写入并备份，逐项对照原始执行日志、输入凭据和恢复位置。修复并在副本冷开验证后，按确切 sid 与 detected 时间解除该条隔离，观察下一次领取和回放。禁止批量解除或借用展示库补齐。
- PG 从获得行锁后起算有效期。跨库绑定和续租扣除连接、锁等待和请求耗时。MongoDB 使用固定到期时间与本地单调时钟，在写头和提交前校验。撤销失败时等 PG 自然过期。已发出的提交回包丢失仍属未知，接管方必须以实际日志头和已提交分块为准。

集成测试使用单独的测试副本集，将连接串放在 `BOX_CLOUD_TEST_MONGO_URI`。测试会创建并清理随机命名的临时库。Linux 测试环境另需 pgserver 与 redislite。以下负载对照固定 8 并发，每轮 5 次输出，分别执行 2 次与 16 次落盘。记录业务 SQL 调用和写语句计数、吞吐与 P95，不代表线上容量。

~~~sh
uv run --no-sync python -m pytest tests/cloud/test_mongo_log.py tests/cloud/test_log_binding.py tests/cloud/test_service.py -q -rs
BOX_CLOUD_BENCH=60 uv run --no-sync python -m pytest tests/cloud/test_log_binding.py -k independent -s
~~~

## 云端 LiteLLM

Test 使用 `BOX_CLOUD_MODEL_URL=https://code-test.xiaohuanxiong.com/api/web/llm/v2`、`BOX_CLOUD_PROVIDER=openai`、`BOX_CLOUD_MODEL_AUTH=2c`。每个部署配置一个已授权的目录模型 ID。使用 [Box-Agent 的模型客户端](../../box_agent/cloud/models.py)，沿用普通会话的 API 格式、工具流、客户端头、组织计费头及云端 `X-Raccoon-Client-Type: web` 标记。API 基址来自部署配置，用户消息和模型参数均不能覆盖。

2c 须为每轮 `model.authorize` 校验 scope、模型权限、ownerEpoch 和额度，通过受信任的 HTTPS 内部通道返回仅用于该轮的访问授权。个人账号的 orgCode 明确传 null，组织账号传授权的组织代码。缺失组织字段、凭据不合法、授权失败时终止本轮并返回错误。启动进程不读取本机登录文件。主模型与压缩模型在同一 Run 中使用同一个客户端，结束时关闭。凭据不进入工具、输入流、Run 快照、Session Log 或 Outbox。2c 和反向代理须对该方法禁用请求/响应体日志及缓存。凭据需覆盖一次 Run 的执行时长，服务不会用其他用户的凭据续期。

/ready 校验 PostgreSQL、Redis 和已启用的 MongoDB 主节点，排空时返回 503。/metrics 包含当前 active、累计 processed、queue_ms、busy_ms、first_token_ms、streams、recoveries、recovery_ms、lost_lease 和失败计数。active 包含等待。waiting_model 包含正在流出正文、已让位的会话。waiting_model、waiting_tool、waiting_grants 统计已让位且尚未恢复的会话，resuming 是其中已就绪的子集，不能重复扣除。model_yields 和 tool_yields 按借出次数统计，同一轮可能多次让位。用 resume_ms 和 resumed 的增量计算平均恢复等待，单次耗时向下取整到毫秒。resume_abandoned 统计已排队但在恢复前结束的会话。计时为累计值，采样时取差分。扩容增加同配置进程即可。收 SIGTERM 后停止领新工作，等待活跃 Run，到期中断未完成的计算，其他实例接续数据库中的批次。Outbox 允许后续进程续投。回滚先停止入口，排空或保留工作队列，再切换到能读取同一版事件的进程。

### 中断与恢复

同一批次发生三次处理异常后，前台 Run 进入 `blocked`，等待原请求恢复，后续提问仍可入队。后台 Run 进入 `suspended`，同一会话可继续聊天。后台运行明确返回错误时也会挂起。正常缩容和租约接管不计为处理异常。

1. 服务在挂起事务里写入 `_session/event` 通知。2c 收到 `type=run.interrupted`、`payload.state=needs_recovery` 后，按 scope 和 runId 记录待恢复项。前台 turnId 对应原主轮，后台 turnId 等于 runId，另带可信输入的 `triggerEventId`。这条通知不创建可见对话，也不代表前台 RPC 已完成。
2. 运维人员先检查依赖及操作回执。未确认的外部写入只查回执，按 2、10、60、300 秒退避，仍不明确时保留待核对记录。
3. 修复后可通过已授权的数据库连接调用 `Database.resume(scope, run_id)`。服务持锁校验有效写者、其他活跃或阻塞批次和日志位置。租约过期后允许清除失效写者，下一次领取使用新的 epoch。
4. 日志已前进时，仅允许尚未写入对话、未发起外部写操作的定时触发和已确认的设备进度在新历史后继续。已持久化的设备状态可保留。其他情况返回 false，需核对原日志及回执，避免重复执行。

接管先看已提交的终态和交互记录。待答卡、取消与预算停止保留原决定。前台正文已经开始，或 Redis 标记未知且输入已持久化时，无法证明正文完整送达。此时尊重有效的停止请求，否则返回中断错误，不重放、不续发，也不再调用模型补尾。能证明尚未发送的已完成答复可整体投递。可靠信封已经提交的，由发布器继续处理。见[接管测试](../../tests/cloud/test_recovery_fixes.py)与[停止竞争测试](../../tests/cloud/test_control_recovery.py)。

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
| 身份 | 每次由 2c 绑定 route.payerKey。后台设备及定时事件如需发卡也要携带原付款绑定。缺失时不注册交互工具。后台 `model.authorize` 用 `triggerEventId` 指向原始可信事件，由 2c 校验。 |
| 文本输入 | 使用 `requestType=input`、`decisionKind=missing_input`、`customText`，原卡片的 missingFields 不能更改。单选可按 allowFreeform 改用自定义文本。 |
| 限时默认 | 复用普通工具的 autoSubmit。仅当 allowed 为 true、推荐项匹配且已过 effectiveSeconds，才接受 `trigger=timeout`。客户端或 2c 负责触发并提交，CloudService 不在进程中等待。默认值和手动选择共用同一个认领事务。高风险或缺少必要信息时必须人工回答。 |
| **可选 ACP 扩展** | 只有 2c 确认终端支持并设置可信路由 `richCards=true`，才向模型开放多选和纯文本预览。原 rawOutput 可增加 `selectionMode=multiple`、`preview`，多选答复带 `selectedOptionIds` 数组且仅限手动。旧端仍用单选和文本。接入端需同步补充多选数组校验。 |
| 回执 | 格式错误、选项无效、跨作用域、付款方不符、重复答复均返回 -32602。传输重试沿用 eventId。用户主动改选通过新消息说明。 |
| 存储 | 服务启动创建 agent_questions，按 sid 和 request_id 定位交互，保留原运行、可信付款标识、发卡时间、卡片投影和被受理的答复事件 ID。历史与模型上下文仍来自 Session Log。 |
| **委派任务的 ACP 扩展** | 主助理沿用上述客户端答复格式。设备通过 `_device/event` 上报完整 `inputRequest`，通过 `_device/request` 新增的 `input.respond` 接收用户手动答复。目标从服务端绑定恢复，模型不能代答。见[报文与接入说明](CLOUD_SERVICE_DEVICES_CN.md#主助理处理委派卡片)。 |

### 补充、取消与委派结果

- 2c 在 route.turnId 绑定原轮。`_inject` 返回 pending 表示已入队，`session/update` 的 `update._meta.inputStatus` 再返回 injected、cancelled 或 discarded。相同 injectionId 的不同正文不能覆盖原输入。仅已消费的补充授予附件引用。
- `session/cancel` 在排队期间仅撤回指定输入。运行中的合批回复由首条 primaryTurnId 控制。次要轮次的取消只返回带 primaryTurnId 的更新，不会停止整批。携带 operationId 的定向取消需命中该轮的委派，未知操作不会转成主轮停止。停止主轮不会连带撤销已接单任务。
- 恢复时区分已提交的交互、业务终态和可能中断的正文。未完成的原轮先处理已入队的主停止与记忆撤权，再申请模型授权和初始化记忆。主停止可唤回符合恢复条件的阻塞轮。阻塞期间只为指定子任务放行停止和对应回查，后续提问继续排队。
- 主轮结束后仍按原主轮和操作号核验子任务，向设备发出停止前复核当前授权。设备目录超时保留取消意图。`accepted=true` 只进入 `cancellation_pending`，收到取消终态才标停。若完成或失败先到，保留真实结果。`accepted=false` 结束该笔取消，不能据此伪造任务终态。
- 查询到的子任务结果需要模型可见回执、完整回复和同一笔输出事务才推进消费位置。回调乱序时根据原委派核对接单记录。暂停、取消、截断回复保留未汇报结果。

## 2c 生产输入

### 专属有序流与 ACP

客户端沿用现有 ACP WebSocket 和 `session/prompt`。2c 在登录、会话归属、付款与权限校验后，按持久化的会话身份二选一分流。助理的每个主会话独占一个输入流。该流只交给 CloudService 的接收器，普通 Gateway 和原消费组不读取、不确认助理包。普通会话仍走原有通道。保留连接阶段提前启动沙盒的行为。

生产侧需要 2c 在普通 Prompt 的忙碌检查和入队前完成分流，并保存多个待处理请求的关联；客户端需要支持同一助理会话内的待处理 Prompt。下文是 BoxAgent 已实现的对接契约，生产 2c 和客户端接入尚待验证。

Redis 条目以 `packet` 与 `route` 为必填字符串，确认和限额可选用内部字段 `ack` 和 `quota`。业务层只读取 `packet`，它保存完整的 ACP JSON-RPC 包。

~~~json
{
  "jsonrpc": "2.0", "id": "web/101", "method": "session/prompt",
  "params": {"sessionId":"s1", "_meta":{"turnId":"t1"},
    "prompt":[{"type":"text","text":"汇总销售数据"},
              {"type":"resource_link","name":"sales.xlsx","uri":"asset://file-1"}]}
}
~~~

另一个字段 `route` 仅供传输层使用。入站时由 2c 按已验证身份和授权资源生成。

~~~json
{
  "agentKind": "assistant", "eventId": "m-01", "payerKey": "personal",
  "scope": {"tenantId":"tenant","userId":"user","workspaceId":"ws","sessionId":"s1"},
  "resources": {"asset://file-1": "file-ref-1"}
}
~~~

- `session/new` 的 `_meta.agentKind` 必须为 `assistant`，2c 预绑定 scope.sessionId。新会话使用空 mcpServers。重连时 `session/resume` 以 2c 已认证的路由为准。初始化、历史查询与客户端鉴权由 2c 接入层处理。
- 前台每条 Prompt 均有独立的 RPC id、turnId 与可信 eventId。重投使用原 eventId，RPC id 可为数字或 2c 关联过的字符串。跨付款方分批，模型授权由 2c 根据原 turnIds 复核。付款标识及原始 _meta 不进入模型。仅接收文本与 2c 已授权的资源引用，内联图片需先由 2c 转换成受权引用。禁止读取 Worker 主机文件。
- 消息补充与取消的受理、实际消费和停止范围见[补充、取消与委派结果](#补充取消与委派结果)。
- 内部触发使用 2c 专属 `_session/event` 通知，route.source 必须是 `system`，params 带 sessionId、type、payload。客户端不得透传该通知或自行提交 route。下表列出内部事件语义。Redis 入口拒绝旧实验的 `event` 字段。切换前须排空旧收件箱和 Outbox，或使用隔离数据库与 Redis 前缀。

1. 输入为单元素数组 `[scope]`，其中 scope 按字段名排序。用无空白 UTF-8 JSON 编码，保留非 ASCII 字符，禁止多余的 HTML 转义。取 SHA-256 小写十六进制字符串 sid。分片号是前 8 位按十六进制转整数后对 SHARDS 取余。互操作样例 `[{"sessionId":"direct","tenantId":"lab","userId":"synthetic","workspaceId":"workspace"}]` 的 sid 为 `9d868e43da9de918a91319ec0dc2fbd2753f73bcc35ec8289c6e6f4ef3b48cbe`。
2. 根键形如 `box:{assistant-0}`。按 [enqueue_packet](../../box_agent/cloud/transport.py) 使用同槽的三个 KEYS，依次为 `<root>:in:<sid>`、`<root>:ready`、`<root>:quotas`。ARGV 前四项为 sid、packet 的 JSON 文本、route 的 JSON 文本及 `confirm` 或空字符串。`ENQUEUE` 在同一脚本中执行 XADD、PERSIST 和 ZADD NX。单独追加输入无法保证唤醒。
3. [收件循环](../../box_agent/cloud/transport.py)在 Redis 的 `:ready` 中预留待收件的会话 ID，按流顺序读取。预留 15 秒，到期可重取。[接入事务](../../box_agent/cloud/relay.py)按会话与事件 ID 去重，将待执行事件正文写入 PG 的 `agent_inbox` 并标记 `agent_sessions.ready`，提交后才从 Redis 执行 XDEL。非法输入仅把源键和位置送入 `<root>:rejected`，由 2c 从原始事件排查重投。2c 保留入口事件直到确认，按平台可承受的丢失窗口配置 Redis 持久化与故障恢复。
4. [执行循环](../../box_agent/cloud/worker.py)有空位时通过 [PG 租约](../../box_agent/cloud/database.py)领取到期会话，更新 owner、epoch 和 expires，取得日志写权后读取该会话的待处理批次。Redis 入口清空时，PG 仍可能有待执行、等待接管或到期复核的工作。两处积压需要分开看。默认模式下，同进程直接提示，跨本地进程按剩余名额发给一个 Worker。连续尝试 8 次定向领取后优先尝试一次全局最早就绪项。名额释放、启动和空闲约 800 毫秒时也做全局补位。独立 runner 缺少本地收件通知，空闲约 150 毫秒补查。未领到会话时不会更新会话行。
5. 首批正常结算后，若已有待办，协调器可立即尝试在当前租约上启动下一批。复用窗口从首批提交后起算 1 秒，记忆提取和锁等待计入窗口。后续结算不延长窗口，最多 4 批，每批独立建 Run。租约释放后到达的追问需要重新领取。停机、恢复、配额不足、已就绪的等待者或更早的其他会话可阻止复用，单纯等待模型的会话不占前台名额。
6. Redis 多分片收件按最多 32 个分片一组并行探测，只有实际处理时才用原子脚本预留单个会话。若上一轮在中途命中，会先扫完该页剩余位置，再按新探测结果扫一轮，避免把已就绪的分片推迟到下一次轮询。收件后的 2 秒内保留 40 毫秒空轮询间隔，持续空闲再逐步退避至 120 毫秒，发布由落库通知唤醒并短暂合并，空闲兜底至 200 毫秒。模型启动前先注册唤醒，再读取控制。初读为空时，控制循环复用已注册的通知并按初读起点计算下一次复查。模型请求和记忆工具访问前仍重新检查控制。活跃控制约 150 毫秒复查，反向 RPC 等待从 80 毫秒退避至 400 毫秒。以上均为等待间隔，另计查询、排队、续租及故障重试。
7. 跨实例共用分片 0 的 `<root>:wake` 频道。普通溢出只广播有待办，控制只传实例随机标识、执行者编号和会话摘要。消息可能丢失或重复，消费者必须复读持久状态。允许该频道的 PUBLISH 和 SUBSCRIBE 即可加速。权限被拒后退回补查，恢复权限后重启进程重试。预留脚本优先 EVALSHA，缓存丢失或命令禁用时使用原有 EVAL。

可选的入口保护由 [EventSource.enqueue_packet](../../box_agent/cloud/transport.py) 提供参考实现。确认所有接收者已升级后再启用，旧版双键写入仍有效。

- `confirm=True` 要求接收端在 PG 提交后写入 24 小时有效的接收凭据。2c 用 `input_confirmed(scope, event_id)` 核验，收到凭据仅表示云端已受理。若凭据丢失或过期，保留原始待发包，以同一身份重投。非法信封不发确认。
- 传入 `IngressLimits` 后，普通新对话请求在 XADD 前按会话、分片内租户、整个分片分别限制条数和传输字节数，并限制会话流最老条目的等待毫秒数。超限返回 `IngressBusy`，由 2c 对尚未承诺的请求返回可重试状态。答复、审批、撤权和停止不占普通消息预算。容量按 PG 入站前的积压计算，PG 待执行队列及全局模型额度需要另行监控。按实测流量配置各项正数上限，同一分片所有入口必须遵守相同约定。
- 即使不启用配额也传入第三个同槽键。启用限额时，在第四个参数后追加 `digest(tenantId)`、三个条数上限、三个字节上限和最大等待毫秒数。上限均按会话、租户、分片排列。停用前先排空带额度标记的旧流，禁止单独删除输入流或计数器。

| 2c 内部通知 | 关键字段及语义 |
| --- | --- |
| timer.triggered | scheduleId、scheduledAt。新版同时携带版本、时区、触发实例和有效期。按[触发实例约定](CLOUD_SERVICE_SCHEDULE_NOTIFICATIONS_CN.md#触发实例)复核 |
| memory.revoked | 立即清除本实例当前可用的记忆快照。2c 同步撤销授权并使旧版本失效 |

## 双向 ACP

[RedisACPConnection](../../box_agent/cloud/rpc.py) 复用普通设备协议。输入和输出的 packet 都是原始 ACP JSON。以下是助理用 `_device/request` 发起首轮委派时的 packet。设备发现使用同一方法，operation 为 `list`。助理可单独提供 `session_search`，对应 operation 为 `session.search`。2c 必须在服务端限定为授权的设备执行任务索引，拒绝返回助理主会话、展示历史和消息正文。`session.read` 与 `session.get_turn` 仅面向授权执行任务，需校验会话、设备及轮次归属。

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

2c 依据外层路由做身份校验、幂等和分派。接单后恢复原始 id，将下列 packet 写入同一主会话输入流。

~~~json
{"jsonrpc":"2.0","id":"as-101","result":{"deviceId":"managed-01","sessionId":"child","turnId":"t2","status":"accepted"}}
~~~

- 反向请求的 route 另外带 runId、ownerEpoch 和 deadlineAtMs（Unix 毫秒）。2c 校验写者代次和剩余时间，按 scope 与 operationId 幂等。常规接单最多 10 秒，需要开机的派发最多 30 秒。排队消耗同一预算，实例与 2c 需校时。超时后禁止补发尚未执行的动作。
- 2c 校验回应方、原调用和归属后，生成 route.source 为 `system` 的回包，保留原 scope 并分配唯一 eventId。客户端不得指定 route。成功只带 result，失败只带 error。任一实例可将回包按 scope 与 RPC id 匹配到 agent_acp_calls。等待方短时查询共享库，等待期间释放连接。普通回包不排入模型队列。
- 设备端进度和终态使用带 id 的 `_device/event`，经过 2c 验证后同样走 system 路由。共享委派模块按原操作、设备、子会话和轮次校验，在 Session Log 持久化和处理乱序后回复 recorded。无确切派发结果时等迟到回包或可信设备事件，禁止重新发起同一任务。
- 设备开权和执行审批共用 `session/request_permission`。前者确认后重新读取目录。后者允许释放 Worker，回包只触发审批处理，检查原请求、选项、过期、取消和最新子轮，再以 `permission.apply_decision` 经 `_device/request` 下发。
- 按普通会话的 `_meta.device={"version":1,"stateUpdates":1}` 协商 `_session/device_state_update`。仅发送共享模块筛选后的卡片快照。完整字段和选项见[设备委派协议](../DEVICE_DELEGATION_BACKEND_HANDOFF_CN.md)。

## 2c 支持服务

`POST /internal/assistant/v1/operations` 使用服务令牌，仅承载上下文、模型授权、记忆、计划等支持服务。HTTP 方法表和 Schema 拒绝设备委派、设备授权和设备审批调用。每次调用带 scope、runId、ownerEpoch、operationId、method 和 params。

| 方法 | 处理要求 |
| --- | --- |
| context.get | 当前 time、timezone、approvals、schedules。如已包含结构化 devices，则仅取 deviceId 与 deviceName 协助识别，不要求每轮查询。在线状态和授权在执行时核验 |
| model.authorize | 请求携带 params.model，前台同时提供 params.turnIds，后台提供 params.triggerEventId。result 包含 accessToken、orgCode，可带 clientInfo |
| operation.get | 核对支持服务未确认的写入，已确认时返回 `result.state=recorded` 和原始回执 `result.result`。仅对目录显式声明 [device.operation.get](CLOUD_SERVICE_DEVICES_CN.md#cloudservice-的可选设备能力) 的原委派，后台可追加只读核对 `session.start` 或 `session.send`，须回显原方法、操作号及 Run，禁止重派 |
| memory.snapshot | 每轮校验身份和权限。支持 ifVersion，返回 enabled、version、instructions、index，可用 unchanged 或 needsInitialization |
| memory.initialize / memory.extract | 2c 记忆服务异步消费已授权来源与消息引用，按来源去重。仅创建候选。数据来源由 2c 依授权管理，禁止向助理返回问答原文。详见[候选记忆的提交与恢复](#候选记忆的提交与恢复) |
| memory.read / memory.search / memory.write | 核心读取返回 path、content、exists、revision、read_id。写入包含 read_id、base_revision、content_sha256、model_request_id 和内容。服务端按 scope 校验授权，单次消费读凭证并拒绝版本冲突。检索请求省略 mode、固定 include_qa=false，禁止检索或返回展示问答。2c 需在服务端隔离数据，客户端过滤仅作补充 |
| schedule.list / schedule.draft | list 查询计划。draft 支持创建、更新、取消，以及目录声明后的暂停和恢复。变更旧计划时必须复核标识和版本。2c 返回 draftId 并等待本人确认。详见[触发实例与通知约定](CLOUD_SERVICE_SCHEDULE_NOTIFICATIONS_CN.md) |

写操作先记录意图，网络超时后用原操作号查询。服务内部写入校验租约和日志长度。2c 还应在接受外部操作时按 scope 校验有效写者代次，原子记录操作号及接单结果。重投返回同一结果，过期代次不能产生新副作用。401、403、409、400、404、422 表示明确拒绝。2c 能证明确实未发出且已阻止迟到派发时才返回 `delivery=not_sent`。本地超时、5xx 和响应绑定不匹配均视为执行结果未知。禁止把“已入队”解释为“已执行成功”。

### 候选记忆的提交与恢复

正常完成且本轮已获记忆授权时，CloudService 在同一轮结算事务保存可靠输出和 `agent_extractions(sid,rid,input_ids)`。只登记普通输入及补充，不含人工决策、设备问题的答复、定时与设备事件。主停止、撤权等情形不新增候选。

事务提交后答复即可发布。Worker 在原租约内为本轮 `memory.extract` 预留最多 0.5 秒网络等待，只传 `inputIds` 和 `candidatesOnly=true`。提取故障单独统计为 `extraction_failures`，不会重开已完成的对话。2c 在接收和生效时须再次核实授权、输入归属及操作号，按来源去重。已完成轮次的执行授权只对同一作用域、有效租约代次、原 Run 与已登记且未确认的候选请求开放。

若实例在登记操作前退出，下一持有者只根据待办 ID 补交。操作已登记后，超时、回包丢失和接管仅通过 `operation.get` 查原结果。无法证明已提交时保留未决状态，不重复发起写入。撤权或禁用时清除未发送的待办。详见[候选记忆回归](../../tests/cloud/test_memory_extraction.py)。

## 2c 消费输出

消费助理专属分片 `<root>:out`，按 Redis Stream 顺序处理 `packet` 和 `route`。两类包都包含 `agentKind=assistant`、`scope` 和 `eventId`，按来源和事件号去重。客户端只收到对应的 ACP 报文。不能使用可靠序号重排整条流。

| 输出 | 识别方式 | 2c 处理 |
| --- | --- | --- |
| 实时正文和临时工具更新 | 无 `route.sequence` | 按会话、轮次和 `messageDisplay` 关联，保持到达顺序，不推进可靠水位 |
| 正式消息、RPC 终态、待答卡、审批、设备命令等可靠信封 | 有 `route.sequence` | 按会话可靠序号核对，复用原 ACP 展示、授权或设备路由。反向操作还要核验有效写者及期限 |

- 前台回复使用 `session/update`，内容块和工具状态绑定首个 turnId。按每个原始请求 ID 各回一个 result 或 error。result._meta.turnId 保留各自轮次，primaryTurnId 指向共享回复的首轮。2c 仅投影一份回复，避免多条重复展示。
- 后台只投递需要展示的最终内容。沿用原有 `_session/state_update` running → `session/update` → idle，使用同一个后台 turnId。静默批次不新建可见轮次。授权请求按原 ACP id 独立处理。
- 送达、已读、重连恢复和推送由 2c 独立维护。新入口仅接受 `timer.triggered` 与 `memory.revoked` 两种系统事件。停止生产 `delivery.updated`，旧版已经进入 PG 的该类回执仅静默排空。

### CloudService 发布与重试

**实时路径**　每个执行进程使用一个有界 `asyncio.Queue` 和流水线发送器。打开前台轮次时写入有效代次、Run 及状态。首段正文先置为 `started`，普通后续正文在一次 Lua 调用中执行 `TIME`、`GET`、`XADD`。有前序可靠包时还要核对其发布位置。每次等待自身的追加结果。脚本未加载时可以回退到 EVAL，遇到结果不明的 XADD 不自动重试。实时路径不逐段写 PG，不保存正文发送偏移。见[过期与迟到写入测试](../../tests/cloud/test_live_fencing.py)。

**结算路径**　同一执行者仅在已发正文与最终文本前缀、消息身份一致时补齐尚未发出的尾部。存在冲突时不得报告完整成功。正常完成的流式答案在一个终态信封内保存完整 `message`，该内部字段不会作为第二份正文发给 2c。未曾流式发送的完整答复直接写成可靠正文。设备命令、审批、待答卡、输入回执和终态仍需持久化。见 [finish_acp](../../box_agent/cloud/relay.py)。

**可靠发布**　以下重试规则仅适用于有 `sequence` 的 PG Outbox 信封。

- 发布器按 Redis 分片执行脚本，收到整数 1 才能结算该分片。脚本完成追加，或发布游标已覆盖本次序号时，均返回成功。脚本缓存丢失时只对未命中的分片回退至 EVAL。某分片失败或回退超时，其他已成功的分片仍然结算。整批应答丢失或数量不符时，按原 ID、序号和游标重试。
- 发布租约默认 3 秒。发送仍未完成时每等待 1.5 秒尝试续租，最多续 9 次，第 10 次等待仍未完成则取消本次发布。另计数据库和取消耗时。失效租约不能续期或结算。对账时跳过读取失败的确认位置，下轮再查。
- 观察 /metrics 中的 `publish_shard_failures`、`replay_shard_failures`、`confirmation_read_failures`、`slow_publications`、`unsettled_publications`。前三项依次统计初发失败分片、补发失败分片和确认位置读取失败的会话，后两项统计慢发布批次和 Redis 已成功但本次未结算的消息。整批异常另计 `published_failures`。结合待发数与最老消息年龄排查，禁止手改 sent 或删除游标。

### 私有接收确认和写权校验

新版 `check_authority` 在私有授权队列达到 256 项时直接拒绝新请求。接收端通过 Redis 的短期时间标记识别排队超过 250 ms 的新请求，省去过期查询的 PG 写入。旧版请求沿用原校验方式。2c 在实际事务受理前仍须检查本地单调时钟和原操作期限，不能仅依赖服务端预检。

以下接口供受信任的 2c 消费者使用。默认发送验收截止于 Redis 明确接收。第 1–3 项说明旧版可选确认机制，仅在专门启用 `OUTPUT_ACK=on` 的可靠信封链路使用。第 4 项的外部操作写权校验独立生效。2c 无需连接 CloudService 数据库。

1. 2c 按 scope、sequence 与 eventId 校验并去重。若开启可选机制，则在接收事务提交后按序为可靠信封调用 `confirm_output(route)`，重复包也重发确认。`:confirmed` 按会话连续推进。无序号的实时包禁止调用此接口。
2. 开启 `OUTPUT_ACK` 后，PG 的 `agent_output_progress` 每会话一行。Redis 发布位置与接收位置分开维护。最早未确认包等约 30 秒后进入核对，每批最多 64 个会话，每会话最多补发前 8 个缺失包。保留原包、路由、事件 ID、写者代次与原截止时间。Redis 确认位置丢失时，以 PG 已确认的连续位置为下界恢复。监控 `replayed`、`replayed_failures` 和 `published-confirmed` 差额。持续积压先排查接收端，勿重置序号。
3. 对有历史流量的分区，停发布并核对双方连续接收位置，以 PG 的已发送上界和 2c 已持久化的连续前缀初始化 `agent_output_progress`，缺口置为到期。核对 Redis 游标后再统一切换。新建分区可从零开始。仅切开关不会追溯切换前已发出的全部历史。回退时保留 Outbox、接收凭据和水位。
4. 对有副作用的请求，2c 先锁定授权与幂等记录，核验原请求、期限和授权。新操作在受理事务内调用 `check_authority(scope, run_id, epoch, operation)`。请求走第 0 分片的私有 `:authority` 队列，响应绑定随机数和请求摘要。CloudService 持锁检查当前 PG 写者和运行状态。2c 在调用前按单调时钟设置 250 毫秒的受理截止时间，PG 在该窗口内延后交接。租约不足 250 毫秒时拒绝授权。超时、冲突或校验失败时禁止执行。2c 必须在此截止时间和原操作期限内原子完成去重与受理，迟到包只能查证已受理结果。丢失响应不能作为执行依据。

本仓库只提供 CloudService 和接收端参考调用。真实 2c 的接收事务、权限、计费、去重以及故障重试均须联调。未通过前保留旧配置，禁止宣称端到端恰好一次。
- [独立流测试](../../tests/cloud/test_infrastructure.py) 覆盖有序分批、两个接收器和 Gateway 隔离。[双进程测试](../../tests/cloud/test_service.py) 覆盖故障接管和后续对话。

## 验证与容量

[当前版本对照](CLOUD_SERVICE_ACCEPTANCE_CN.md#当前版本对照)列出首轮、连续输入、PG 和 Redis 成本。该文档还保留早期压测及故障实验，以下仅供旧 SQL 基线参考。

~~~sh
uv run --extra cloud --extra dev python -m pytest tests/cloud -q
uv run --extra cloud --extra dev --with pgserver --with redislite python -m pytest tests/cloud -q
BOX_CLOUD_BENCH=150 uv run --extra cloud --extra dev --with pgserver --with redislite python -m pytest tests/cloud/test_infrastructure.py -qs
~~~

后两条在 Linux 使用测试进程专属的临时 PostgreSQL 和 Redis。模型与支持服务使用本机 HTTP 替身，设备请求走 Redis 双向 ACP。容量测试的每个样本包含领件、申请租约、启动批次、打开日志、两次日志提交、五次增量输出、终态提交和释放。结果只描述这一负载。真实部署按峰值活跃会话、每秒持久化频次、平均历史长度、下游延迟和目标分位延迟重新测试。

### 本期开发环境测量

以下数据仅对应旧 SQL 日志路径。2026-12-17 在 WSL Ubuntu 24.04、Python 3.12.3、PostgreSQL 16.2 上测量，fsync 和 synchronous_commit 均开启。原始基线每个并发档使用 150 个独立的新主会话，连接池上限 16。下表只计[数据库路径](../../tests/cloud/test_infrastructure.py)的工作量，未经过模型推理、Redis 传输、2c 或真实执行端。

| 并发线程 | 每秒完成样本数 | P50 | P95 |
| --- | ---: | ---: | ---: |
| 1 | 42.5 | 23.3 ms | 26.6 ms |
| 8 | 42.6 | 174.2 ms | 350.3 ms |
| 16 | 44.4 | 353.5 ms | 414.7 ms |

### 瓶颈和优化后的结果

加入分段计时后，原实现 16 线程复测为 44.7 个样本/秒，P95 为 411.2 ms。平均每个样本 350.8 ms，其中 5 次输出共 127.7 ms，两次日志提交共 50.7 ms。43 次业务 SQL 调用在单线程时累计约 8 ms，16 线程时累计约 279 ms，包含驱动、线程调度、网络等待和数据库处理，不能直接当作数据库执行时间。仅把池上限改成 2，16 线程下已达到 80.2 个样本/秒。说明同一进程内连接和线程竞争是重要限制。

单进程默认连接数减为 3。接收输入改用一次批量插入和条件唤醒，领取工作用单条原子 SQL。控制轮询、租约读取和历史查询使用一致性快照，避免占用写锁。流式输出把租约校验和序号分配合并，对同时可用的文本及工具事件合并事务，独立保留各自序号。首段文本仍立即发送。原样本的 SQL 数降至 32，5 条输出已同时可用时降至 24。释放会话仍先锁定再查收件箱，避免漏掉并发新消息。

| 配置 | 总并发 | 样本数 | 每秒完成样本数 | P50 | P95 |
| --- | ---: | ---: | ---: | ---: | ---: |
| 1 进程，5 次独立输出 | 1 | 150 | 50.2 | 19.4 ms | 23.6 ms |
| 1 进程，5 次独立输出 | 8 | 150 | 100.5 | 77.8 ms | 92.1 ms |
| 1 进程，5 次独立输出 | 16 | 150 | 102.0 | 154.5 ms | 169.3 ms |
| 1 进程，5 条输出一次提交 | 16 | 150 | 140.1 | 110.7 ms | 129.0 ms |
| 4 进程，共用同一数据库，5 次独立输出 | 16 | 480 | 335.2 | 45.6 ms | 58.9 ms |

运行上面的第三条命令可复测单进程。设置 `BOX_CLOUD_BENCH_BATCH=1` 单独测试一次提交 5 条的情形。移除该选项，设置 `BOX_CLOUD_BENCH=480 BOX_CLOUD_BENCH_PROCESSES=4` 可测多进程。用 `BOX_CLOUD_BENCH_POOL` 改变每进程连接池上限。多进程样本从各进程均已就绪开始，共享一个临时 PostgreSQL，结束时核对完成批次数和每轮 6 条输出。

单进程约占 0.9 个 Python CPU 核，4 进程共用数据库约占 3.4 核。优先按队列积压扩 Worker 副本，控制总连接数。继续用真实历史长度和实际输出节奏压测，采集连接池等待、锁等待、WAL 刷盘和模型首字耗时。本结果无法直接推算生产用户容量，也没有比较 MongoDB。
