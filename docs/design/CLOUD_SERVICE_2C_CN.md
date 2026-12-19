# CloudService 与 2c 联调清单

2026-12-20 · [服务设计](CLOUD_SERVICE_CN.md) · [部署与协议](CLOUD_SERVICE_OPERATIONS_CN.md) · [本地验收](CLOUD_SERVICE_ACCEPTANCE_CN.md)

本表列出 **2c 的待接入项与验收条件**。截至本次源码核对，2c 的 `master@8ae939b7b0` 和 `release/cloud-agent-v4@1468214e6b` 在 `relay_frontend.go` 仍使用普通 Gateway 的 stdin/stdout 和单会话忙碌检查。可复用现有展示与设备服务，尚未核实助理分片收发与内部支持接口已部署。以下 Go 路径以 2c 仓库的 `internal/` 为根，ACP 文件位于 `pkg/acp/`。

## 第一阶段　基础对话

| 编号 | 2c 改动与入口 | 联合验收 |
| --- | --- | --- |
| B01 | `relay_frontend.go`、`session_routes.go`、`data/cloudsession` 校验助理身份，分配稳定 sessionId 并持久绑定路由 | 两端并发建会话和重连回到同一绑定。普通会话路径保持原样，伪造和越权均被拒 |
| B02 | `storage_prompt.go`、`meta.go` 在普通 `ACP_SESSION_BUSY` 和入队前分流。为每个请求绑定 RPC id、turnId、付款方和附件授权 | 同会话允许多个待处理输入。不同付款方不合批。补充与停止只命中原轮 |
| B03 | `relay_transport.go` 增加[分片输入生产者](CLOUD_SERVICE_OPERATIONS_CN.md#2c-生产输入)。作用域由受信身份生成，原子写入输入流和就绪索引，重投使用原 eventId | Go 和 Python 对相同作用域算出相同 sid 和分片。PG 已提交、Redis 尚未清除时重启，不重复入账 |
| B04 | `relay_projection.go`、`storage_output.go` 增加[分片输出消费者](CLOUD_SERVICE_OPERATIONS_CN.md#2c-消费输出)。同一流按到达顺序接收无序号实时更新与带序号可靠信封，按来源和 eventId 去重 | 不把无序号正文当作丢包，不要求逐段确认。旧写者迟到、断流接管与可靠重投均无重复正文和虚假成功 |
| B05 | `agent_turn.go`、`device_state_update.go`、`data/cloudsession` 用 primaryTurnId、各自 turnId 和消息标识关联共享答复。维护可见历史、已读与重连 | 两条可合并输入只展示一份回复，两个 RPC 各有一个终态。重连不重复计费。后台静默不产生空消息 |
| B10 | `biz/cloud_agent_auth.go` 适配[内部 HTTPS 接口](CLOUD_SERVICE_OPERATIONS_CN.md#2c-支持服务)的 `context.get`、`model.authorize`、`operation.get`。前台核对原 turnIds，后台核对 triggerEventId | 个人、组织、后台授权互相隔离。额度不足或撤权时拒绝。超时只查原操作，模型凭据不进入 Redis 或会话日志 |

先开一个隔离账号，完成登录、新建、首问、连续追问、取消、断线恢复。验证两个待处理请求能够独立结束后，再启用同付款方合批。2c 独占展示历史，CloudService 的 MongoDB 执行日志和 PG 运行记录独立维护。

## 第二阶段　设备、交互和业务服务

| 编号 | 2c 改动与入口 | 联合验收 |
| --- | --- | --- |
| B06 | `relay_devices.go`、`biz/sub_agent_device.go` 将受管云沙盒纳入分页设备目录，返回稳定标识、在线状态、授权与能力 | 离线可发现，只有受管设备可由 2c 自动开机 |
| B07 | `relay_gateway.go`、`session_routes.go` 路由 `_device/request`。按 scope 和 operationId 去重，受理时校验写权与原期限 | 桌面与云沙盒并行首派、续接、等待及精确停止。常规受理最多 10 秒，需开机最多 30 秒。未知结果不重派 |
| B08 | `relay_device_grant.go`、`device_state_update.go` 校验回应者和原请求，转回带 id 的 `_device/event`。设备开权与单次审批分开 | 两端答复只采纳一次，其他端同步关卡。乱序不回退，过期或撤权后不执行 |
| B09 | 为 `session.search` 提供授权执行任务索引，按设备、执行会话和轮次校验读取与成果访问 | 同名任务可区分，撤权后不可见，搜索不返回主会话历史或正文，主会话不能成为委派目标 |
| B11 | `biz/desktopmemory`、`handler/cloudmemory` 提供快照、候选提取、读取、检索及带版本写入 | `include_qa=false`，服务端排除历史问答。候选去重、拒绝冲突与撤权写入，未知提取结果可核对 |
| B12 | `biz/schedule_task.go`、`relay_schedule.go` 支持计划查询、待确认草稿与单入口触发 | 确认前不执行。按计划和预定时刻去重。定时任务只走直接执行或助理唤醒之一 |

按[设备接单与审批](CLOUD_SERVICE_DEVICES_CN.md)和[计划与汇报](CLOUD_SERVICE_SCHEDULE_NOTIFICATIONS_CN.md)分别联调。未通过的能力在目录和授权层关闭。2c 按账号、原始事件、静默时段和已处理状态决定提醒。客户端沿用现有 ACP。

## B13　可靠性与放量

1. 在隔离环境验证分片积压、故障接管、迟到请求、撤权、操作结果未知、两项任务逆序完成和跨端重连。核对主会话、委派、计费与实际执行各自唯一。分别观测 Redis 发布、2c 持久消费及客户端首字。
2. 先升级 2c 消费者。核对旧包及接收进度，停止旧回执生产，排空旧发布者，再启用新路径。默认 `BOX_CLOUD_OUTPUT_ACK=off`，不发送 `delivery.updated`。涉及外部副作用时仍要执行[写权校验](CLOUD_SERVICE_OPERATIONS_CN.md#私有接收确认和写权校验)。
3. 按账号灰度。发现串会话、重复执行、重复扣费或错误成功时停止新增，保留路由绑定、未决操作与可靠信封。回退版本必须能读取当前 MongoDB 日志，不能把已迁移会话直接切回 SQL。验收备份、恢复与过期回收后再启用实际清理。
