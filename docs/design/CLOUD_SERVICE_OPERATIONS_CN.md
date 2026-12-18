# 云端个人助理运行与 2c 接入

本页记录 feat/cloud-service 的运行方式和 2c 接入契约。[设备工具](CLOUD_SERVICE_DEVICES_CN.md)、[JSON Schema](../../box_agent/cloud/contracts)、[服务测试](../../tests/cloud/test_service.py) 与本地 helper 已同步。生产 2c 需要接入下述生产者、消费者和内部 RPC。这些方法不向客户端 ACP 注册。旧实验数据需先排空并使用新的数据库或 schema 和 Redis 前缀，避免混用旧目标回执。

## 启动和退出

使用独立 PostgreSQL 数据库或 schema，Redis 使用独立前缀。启动时在 PostgreSQL 事务锁内首次建表，账号需要建表和读写权限。后续结构变更需要先迁移。生产进程拒绝 SQLite。开发单测使用 SQLite 和同一套日志、租约、事务与调度接口。服务端口仅在集群内部暴露。生产连接使用受控网络、传输加密和密钥管理。

~~~sh
uv sync --frozen --extra cloud --no-default-groups
uv run --no-sync python -m box_agent.cloud
docker build -f docker/cloud/Dockerfile -t box-agent-cloud:local .
~~~

启动前注入以下环境变量，所有名字均加前缀 `BOX_CLOUD_`。运行容器时通过部署平台的 Secret 注入凭证。

| 名称 | 含义 |
| --- | --- |
| DATABASE_URL / REDIS_URL | PostgreSQL DSN 与 Redis URL。所有副本使用同一数据源 |
| BACKEND_URL / SERVICE_TOKEN | 2c 服务根地址与服务身份 |
| MODEL_URL / MODEL | 固定的模型入口和模型目录中已授权的模型名 |
| MODEL_AUTH / MODEL_KEY | 产品 LiteLLM 网关默认 2c，按 Run 授权。其他端点默认 key，此时必须提供 MODEL_KEY |
| PROVIDER | 默认 openai，也可选 anthropic |
| PREFIX / SHARDS | 默认 box 和 16。须与 2c 保持一致，变更前先排空原分片 |
| CONCURRENCY | 单进程最大活跃主会话数，默认 8 |
| DB_POOL_SIZE | 每个进程最大 PostgreSQL 连接数，默认 3。独立于活跃会话上限 |
| LEASE_SECONDS / DRAIN_SECONDS | 默认各 30 秒，续租间隔为租期三分之一 |
| MEMORY | on 开启，off 关闭自动加载、候选提取与全部记忆工具 |
| BIND / PORT | 默认 0.0.0.0 和 8080。Lab 使用 127.0.0.1。GET /live、/ready、/metrics 返回 JSON |

## 云端 LiteLLM

Test 使用 `BOX_CLOUD_MODEL_URL=https://code-test.xiaohuanxiong.com/api/web/llm/v2`、`BOX_CLOUD_PROVIDER=openai`、`BOX_CLOUD_MODEL_AUTH=2c`。每个部署配置一个已授权的目录模型 ID。使用 [Box-Agent 的模型客户端](../../box_agent/cloud/models.py)，沿用普通会话的 API 格式、工具流、客户端头、组织计费头及云端 `X-Raccoon-Client-Type: web` 标记。API 基址来自部署配置，用户消息和模型参数均不能覆盖。

2c 须为每轮 `model.authorize` 校验 scope、模型权限、ownerEpoch 和额度，通过受信任的 HTTPS 内部通道返回仅用于该轮的访问授权。个人账号的 orgCode 明确传 null，组织账号传授权的组织代码。缺失组织字段、凭据不合法、授权失败时终止本轮并返回错误。启动进程不读取本机登录文件。主模型与压缩模型在同一 Run 中使用同一个客户端，结束时关闭。凭据不进入工具、输入流、Run 快照、Session Log 或 Outbox。2c 和反向代理须对该方法禁用请求/响应体日志及缓存。凭据需覆盖一次 Run 的执行时长，服务不会用其他用户的凭据续期。

/ready 校验数据库和 Redis，排空时返回 503。/metrics 包含当前 active、累计 processed、queue_ms、busy_ms、first_token_ms、streams、recoveries、recovery_ms、lost_lease 和失败计数。计时为累计值，采样时取差分。扩容增加同配置进程即可。收 SIGTERM 后停止领新工作，等待活跃 Run，到期中断未完成的计算，其他实例接续数据库中的批次。Outbox 允许后续进程续投。回滚先停止入口，排空或保留工作队列，再切换到能读取同一版事件的进程。

### 中断与恢复

同一批次发生三次处理异常后，前台 Run 进入 `blocked`，等待原请求恢复，后续提问仍可入队。后台 Run 进入 `suspended`，同一会话可继续聊天。后台运行明确返回错误时也会挂起。正常缩容和租约接管不计为处理异常。

1. 服务在挂起事务里写入 `_session/event` 通知。2c 收到 `type=run.interrupted`、`payload.state=needs_recovery` 后，按 scope 和 runId 记录待恢复项。前台 turnId 对应原主轮，后台 turnId 等于 runId，另带可信输入的 `triggerEventId`。这条通知不创建可见对话，也不代表前台 RPC 已完成。
2. 运维人员先检查依赖及操作回执。未确认的外部写入只查回执，按 2、10、60、300 秒退避，仍不明确时保留待核对记录。
3. 修复后可通过已授权的数据库连接调用 `Database.resume(scope, run_id)`。服务持锁校验有效写者、其他活跃或阻塞批次和日志位置。租约过期后允许清除失效写者，下一次领取使用新的 epoch。
4. 日志已前进时，仅允许尚未写入对话、未发起外部写操作的定时触发和已确认的设备进度在新历史后继续。已持久化的设备状态可保留。其他情况返回 false，需核对原日志及回执，避免重复执行。

实例在最终回复写入 Session Log 后退出时，接管者依照 Outbox 的最后一条模型消息边界补发缺失正文。过程说明、工具调用、补充输入回显和状态回执单独处理。消息边界只在数据库中保留，不扩展客户端 ACP。见[恢复回归](../../tests/cloud/test_recovery_fixes.py)。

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
- 查询到的子任务结果需要模型可见回执、完整回复和同一笔输出事务才推进消费位置。回调乱序时根据原委派核对接单记录。暂停、取消、截断回复保留未汇报结果。

## 2c 生产输入

### 专属有序流与 ACP

客户端沿用现有 ACP WebSocket 和 `session/prompt`。2c 在登录、会话归属、付款与权限校验后，按持久化的会话身份二选一分流。助理的每个主会话独占一个输入流。该流只交给 CloudService 的接收器，普通 Gateway 和原消费组不读取、不确认助理包。普通会话仍走原有通道。保留连接阶段提前启动沙盒的行为。

生产侧需要 2c 在普通 Prompt 的忙碌检查和入队前完成分流，并保存多个待处理请求的关联；客户端需要支持同一助理会话内的待处理 Prompt。下文是 BoxAgent 已实现的对接契约，生产 2c 和客户端接入尚待验证。

Redis 条目有两个字符串字段。业务层只读取 `packet`，它保存完整的 ACP JSON-RPC 包。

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
2. 根键形如 `box:{assistant-0}`。同一次 EVAL 的 KEYS 依次为 `<root>:in:<sid>` 和 `<root>:ready`，ARGV 依次为 sid、packet 的 JSON 文本、route 的 JSON 文本。使用 [ENQUEUE 脚本](../../box_agent/cloud/transport.py) 同时 XADD 和 ZADD NX。切勿单独写入流。
3. Worker 预留就绪成员，按流序接收并在数据库提交后才 XDEL。预留超时可重取，数据库唯一键消除重复。非法输入仅把源键和位置送入 `<root>:rejected`，由 2c 从原始事件排查重投。2c 保留入口事件直到确认，按平台可承受的丢失窗口配置 Redis 持久化与故障恢复。

| 2c 内部通知 | 关键字段及语义 |
| --- | --- |
| timer.triggered | scheduleId、scheduledAt、指令与目标。同一计划在同一预定时刻只触发一次 |
| delivery.updated | outputEventId、status。同一输出的回执按 sent、failed、delivered、read 取最高确认等级。投递失败可覆盖已发出，只有送达或已读能覆盖失败 |
| memory.revoked | 立即清除本实例当前可用的记忆快照。2c 同步撤销授权并使旧版本失效 |

## 双向 ACP

[RedisACPConnection](../../box_agent/cloud/rpc.py) 复用普通设备协议。输入和输出的 packet 都是原始 ACP JSON。以下是助理用 `_device/request` 发起首轮委派时的 packet。设备发现使用同一方法，operation 为 `list`。助理可单独提供 `session_search`，对应 operation 为 `session.search`，由 2c 在授权范围内检索。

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
| operation.get | 仅核对支持服务未确认的写入。已确认时返回 result.state 为 recorded，result.result 为原始回执 |
| memory.snapshot | 每轮校验身份和权限。支持 ifVersion，返回 enabled、version、instructions、index，可用 unchanged 或 needsInitialization |
| memory.initialize / memory.extract | 2c 记忆服务异步消费已授权来源与消息引用，按来源去重。仅创建候选。冷启动限制为近 30 天的云端输入和问卷 |
| memory.read / memory.search / memory.write | 核心读取返回 path、content、exists、revision、read_id。写入包含 read_id、base_revision、content_sha256、model_request_id 和内容。2c 以服务身份和用户 scope 校验授权与原文摘要，单次原子消费读凭证，拒绝版本冲突。无需启动沙盒 |
| schedule.list / schedule.draft | list 查询计划。draft 使用 action=create、update 或 cancel。更新与取消带 scheduleId、version。创建与完整更新共用 name、prompt、trigger_type、cron_expr 或 fire_at。时区 Asia/Shanghai。2c 返回 draftId 并等待用户确认，模型无直接保存接口 |

写操作先记录意图，网络超时后用原操作号查询。服务内部写入校验租约和日志长度。2c 还应在接受外部操作时按 scope 校验有效写者代次，原子记录操作号及接单结果。重投返回同一结果，过期代次不能产生新副作用。401、403、409、400、404、422 表示明确拒绝。2c 能证明确实未发出且已阻止迟到派发时才返回 `delivery=not_sent`。本地超时、5xx 和响应绑定不匹配均视为执行结果未知。禁止把“已入队”解释为“已执行成功”。

## 2c 消费输出

从助理专属分片 `<root>:out` 读取 packet 和 route。route 含 agentKind、scope、eventId、会话级 sequence。2c 按会话顺序落库，以 eventId 去重，按 method 区分委派、审批、状态和展示消息，只有面向客户端的报文经原 ACP 链路下发。输出流独立于原 Gateway 的 stdout，2c 负责关联、展示存储和重连恢复。

- 前台回复使用 `session/update`，内容块和工具状态绑定首个 turnId。按每个原始请求 ID 各回一个 result 或 error。result._meta.turnId 保留各自轮次，primaryTurnId 指向共享回复的首轮。2c 仅投影一份回复，避免多条重复展示。
- 后台只投递需要展示的最终内容。沿用原有 `_session/state_update` running → `session/update` → idle，使用同一个后台 turnId。静默批次不新建可见轮次。授权请求按原 ACP id 独立处理。
- PostgreSQL 的 sent 表示成功发布到 Redis。2c 持久消费与用户实际收到分别确认。用户投递回执通过 delivery.updated 回送。保留窗口和 2c 持久消费后的补拉仍需双方约定。
- [独立流测试](../../tests/cloud/test_infrastructure.py) 覆盖有序分批、两个接收器和 Gateway 隔离。[双进程测试](../../tests/cloud/test_service.py) 覆盖故障接管和后续对话。

## 验证与容量

~~~sh
uv run --extra cloud --extra dev python -m pytest tests/cloud -q
uv run --extra cloud --extra dev --with pgserver --with redislite python -m pytest tests/cloud -q
BOX_CLOUD_BENCH=150 uv run --extra cloud --extra dev --with pgserver --with redislite python -m pytest tests/cloud/test_infrastructure.py -qs
~~~

后两条在 Linux 使用测试进程专属的临时 PostgreSQL 和 Redis。模型与支持服务使用本机 HTTP 替身，设备请求走 Redis 双向 ACP。容量测试的每个样本包含领件、申请租约、启动批次、打开日志、两次日志提交、五次增量输出、终态提交和释放。结果只描述这一负载。真实部署按峰值活跃会话、每秒持久化频次、平均历史长度、下游延迟和目标分位延迟重新测试。

### 本期开发环境测量

2026-12-17 在 WSL Ubuntu 24.04、Python 3.12.3、PostgreSQL 16.2 上测量，fsync 和 synchronous_commit 均开启。原始基线每个并发档使用 150 个独立的新主会话，连接池上限 16。下表只计[数据库路径](../../tests/cloud/test_infrastructure.py)的工作量，未经过模型推理、Redis 传输、2c 或真实执行端。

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
