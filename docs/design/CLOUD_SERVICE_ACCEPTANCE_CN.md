# 云助理本地验收与性能复测

[运行和接入](CLOUD_SERVICE_OPERATIONS_CN.md) · [2c 配套改动](CLOUD_SERVICE_2C_CN.md) · [验证记录与实测结果](CLOUD_SERVICE_VALIDATION_CN.md)

## 当前版本对照

本页给出验收条件、可复现命令和统计口径。用例启动真实的 CloudService 进程、PostgreSQL 和专属 MongoDB，模型、2c 和设备由本地测试对端模拟。通过本地验证后还需使用实际网关、模型授权和设备服务联调。对外发布的结论须注明源码版本、传输方向、实例数、实际进程布局及未运行的场景。

对照测试分别冻结服务源码及匹配的测试对端。在同一机器交替执行，保持每实例总并发、用户数、每用户轮数、数据库版本、模型延迟、响应正文、故障注入条件及计时边界一致。按实例数和场景分别保留原始输出和重复次数。计时统一截止于对端收到对应的 ACP 消息。数据不齐时标明样本量与缺失项。

## 准备

在 Linux 的仓库根目录执行。测试需要可用的 `uv`、独立的事务型 MongoDB 测试副本集，以及可在本机启动测试 PostgreSQL 的环境。通过环境变量 `BOX_CLOUD_TEST_MONGO_URI` 注入测试连接串。测试会创建和清理随机数据库，禁止指向生产库。使用普通用户运行，以便初始化临时 PostgreSQL。涉及进程故障的用例需要 Linux `/proc` 和至少两个实际可用执行进程。

~~~sh
run_cloud_checks() {
  uv run --extra cloud --extra dev --with pgserver \
    python -B -m pytest -q -s -rs --tb=short "$@"
}
~~~

缺少 MongoDB 测试连接、`pgserver` 或可用核数时，相关用例可能跳过。先核对 `-rs` 的原因。性能测试默认不运行，需单独设置下文的环境变量。

## 功能和故障验证

先执行当前改动涉及的分组，再做跨模块回归。未知回执、进程中断、租约过期和重复消息必须检查数据库、对端实际收到的内容和模型调用次数。

~~~sh
run_cloud_checks tests/cloud/test_websocket.py tests/cloud/test_acp_exchange.py tests/cloud/test_reverse_acp.py \
  tests/cloud/test_connections.py tests/cloud/test_ingress.py tests/cloud/test_output_recovery.py
run_cloud_checks tests/cloud/test_dispatch.py tests/cloud/test_supervisor.py \
  tests/cloud/test_worker.py tests/cloud/test_fair_reuse.py tests/cloud/test_lease_reuse.py \
  tests/cloud/test_wait_capacity.py tests/cloud/test_grant_capacity.py \
  tests/cloud/test_remote_wait_service.py tests/cloud/test_control_wakeup.py
run_cloud_checks tests/cloud/test_live_service.py tests/cloud/test_live_fencing.py \
  tests/cloud/test_live_edges.py tests/cloud/test_control_recovery.py tests/cloud/test_recovery_fixes.py
run_cloud_checks tests/cloud/test_mongo_log.py tests/cloud/test_log_binding.py \
  tests/cloud/test_log_migration.py tests/cloud/test_log_fencing.py tests/cloud/test_log_compaction.py
run_cloud_checks tests/cloud/test_mock_client.py tests/cloud/test_service.py tests/cloud/test_service_supervision.py
run_cloud_checks tests/cloud
~~~

| 场景 | 应观测到的行为 |
| --- | --- |
| 正向 WS 和 HTTP 初始化后回连 | 连接建立后只交换一次握手信息，然后直接发送 ACP `initialize`。匹配绑定和原始请求 id。身份不符、错误 scope、重复用户连接被拒绝 |
| 输入幂等和隔离 | 同一会话中的相同 turnId 只执行一次。不同付款方的输入分开处理。跨会话资源和反向 RPC 回包不能串用。旧连接迟到的关闭事件不影响新绑定 |
| 连续输入和控制 | 合批时每个请求独立结束，一份回复只展示一次。停止和补充始终命中原轮。定向停止不能退化为停止主轮。无效通知不影响后续正常请求 |
| 实例内调度 | 空闲执行器不从 PG 全局查找工作。已绑定用户按本地队列触发定点预留。执行器满载时控制和授权回复仍可唤醒原持有者 |
| 远程等待 | N 个模型或远程工具调用未返回时，第 N+1 个普通会话排队。流式输出、回执和停止仍能处理。普通设备开权可暂时让位，`session.wait` 的审批始终计入 N。租户和额外名额不因进程数增长 |
| 流式与正式输出 | 第一段正文可在模型结束前收到。正文、工具调用与终态顺序正确。2c 按消息身份拼接内容，无重复正文或空回复。后台汇报按稳定 turnId 去重和核对 |
| 连接故障 | 在预留、日志绑定、模型等待和首段输出后分别断开。验证原前台请求中断、用户新一轮可用、旧连接无法产生新写入。已委派任务保留，未知外部写入只查原操作号 |
| 进程监管 | 子进程退出或停止报告时，就绪检查失败，存活检查仍成功。执行进程暂停在持锁事务内时，PG 回滚未提交写入，原连接续期成功。重启后总并发恢复，原连接继续提问能读取已提交执行日志 |
| 存储边界 | PG 校验 Inbox 去重与 Outbox 正式结果。MongoDB 保存服务自己的 Session Log。验证导入中断、版本冲突和维护期间新消息抢占。禁止读取 2c 的展示历史 |

## 在途并发与流式输出验收

[模型等待压测](../../tests/cloud/test_model_wait_pressure.py) 为每个用户创建独立连接，用户数按实例数等比例增加。每个用户收到自己的终态后继续下一轮，用户之间不设轮次屏障。单独统计首轮与追问，检查后到的追问是否绕过父进程队列。下面的长回复场景每实例 32 个在途名额、48 个用户，每人 4 轮。模型首段目标 600 ms，后续 550 个间隔各 12 ms，合计约 7.2 秒。单实例共 192 轮，三实例共 576 轮。

~~~sh
for instances in 1 3; do
  BOX_CLOUD_MODEL_WAIT=$((48 * instances)) BOX_CLOUD_MODEL_INSTANCES="$instances" \
    BOX_CLOUD_MODEL_SLOTS=32 BOX_CLOUD_MODEL_ROUNDS=4 BOX_CLOUD_MODEL_SCALE=1 \
    BOX_CLOUD_MODEL_CONTINUOUS=1 BOX_CLOUD_MODEL_RAW=1 BOX_CLOUD_TAKE_REVERSE=0 \
    run_cloud_checks tests/cloud/test_model_wait_pressure.py
done
~~~

- 比较容量时固定负载，每次只改变每实例在途名额。比较事件循环时只更换服务进程的循环，记录网关、所有执行进程及发压端的实际循环类型。
- 设置 `BOX_CLOUD_TAKE_REVERSE=1` 复测 HTTP 初始化后回连，按建连方向分开报告。压测先建立连接再计时，握手延迟单独观察。
- 将 `BOX_CLOUD_MODEL_CONTINUOUS` 设为 0 可模拟离散响应及慢请求。`BOX_CLOUD_MODEL_SCALE=0.01` 仅用于冒烟验证，不用于推断真实等待时间。
- 核对每个请求的原始 ID、作用域、完整正文、独立终态与模型请求数。记录 WS 消息数、有效载荷字节数、模型在途峰值和正常结束后未释放的执行权。一条连接写入受阻时验证另一用户仍可回复。

## 连续输入与数据库负载

[短消息压测](../../tests/cloud/test_scheduler_pressure.py) 分别测空闲、冷启动、已完成会话追问，以及第一轮尚在执行时的第二条输入。这里每实例 64 人，分批并行 8 人。每轮重复创建一组新会话。`BOX_CLOUD_PRESSURE` 必须是每批并行数的整数倍。

~~~sh
for instances in 1 3; do
  BOX_CLOUD_PRESSURE=$((64 * instances)) BOX_CLOUD_PRESSURE_INSTANCES="$instances" \
    BOX_CLOUD_PRESSURE_PARALLEL=$((8 * instances)) BOX_CLOUD_PRESSURE_SLOTS=8 \
    BOX_CLOUD_PRESSURE_REPEAT=3 \
    run_cloud_checks tests/cloud/test_scheduler_pressure.py
done
~~~

| 指标 | 计算和解释 |
| --- | --- |
| 长回复吞吐 | `cloud_turns_s` 截止于对端收到最后一条终态。`turns_s` 包含测试端后续处理。各轮时间重叠，不能相加 |
| 首段及终态 | `cloud_first_body`、`cloud_terminal` 从发出请求算起。`model_first_to_2c`、`model_last_to_2c` 从模拟模型发包算起。`followup_ms` 仅统计非首轮 |
| 连续输入 | `second_body_p95_ms`、`second_terminal_p95_ms` 仅统计尚有前一轮任务时送入的第二条消息，不能与等待前一轮结束后的追问混用 |
| 执行等待 | 分开报告输入持久化、排队、执行准备、模型首段、结算和发送。排队时间可能包含名额不足，不能直接解释为 Python 调度开销 |
| PG 读取 | 服务表顺序扫描读取行和索引抓取行之和为 `pg_reads`。共享缓冲区命中及未命中读块分别为 `pg_blks_hit`、`pg_blks_read`。两者之和是逻辑块访问量，未命中读块可能命中操作系统缓存 |
| PG 写入 | 以服务表稳定后的插入、更新和删除行数为准。单列 WAL、事务及空闲采样区间，区分测试对端与服务端写入。`service_xacts_estimate` 是扣除空闲估计值后的事务次数 |
| 对照结果 | 对每个配置分别保存吞吐、平均值、P50、P95、P99、完整性断言和失败数。延迟降幅按 `(旧值－新值) / 旧值` 计算，吞吐提升按 `(新值－旧值) / 旧值` 计算。缺少同口径旧值时只报告新值 |

## 发布前核对

1. 核对运行镜像和测试快照。验证端口、并发、日志后端、反向连接开关、监控和服务鉴权。
2. 使用测试环境真实的 2c 和模型网关，按两种方向逐一核验鉴权、绑定冲突、前台首轮及连续追问、授权拒绝、工具回调与离线唤醒。
3. 切换一次实例，核对原会话历史、后台正式汇报、重复输入和迟到回执。确认故障时没有第二个有效写者，没有重复副作用。
4. 先逐步扩展用户范围，再核对数据库容量、进程常驻内存和模型并发峰值。安装、重启、联调及生产发布状态与本地源码测试分开记录。
