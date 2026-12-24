# CloudService 接入清单 · 2c 后端

[服务设计](CLOUD_SERVICE_CN.md) · [连接与 ACP 报文](CLOUD_SERVICE_OPERATIONS_CN.md#2c-生产输入) · [联调与压测](CLOUD_SERVICE_ACCEPTANCE_CN.md)

本页列出 **2c 待实施项**，按 `2c-backend@c9bae7d5a` 核对。路径以 `internal/` 为根，ACP 源文件位于 `pkg/acp/`。CloudService 的本地测试使用模拟对端，真实 2c、终端、云沙盒和模型授权须联合验收。

## 共用收发逻辑

沿用 `MessageTransport`、`WebSocketTransport`、`MessageProxy`、`NewProxyWithReady`、ACP SDK 及现有 `FrontendHook`、`GatewayHook`。复用请求 ID 转换、反向 RPC、正文拼接、`messageDisplay`、工具状态和审批处理。保留 `GatewayHook` 现有的断连收尾及设备授权分支。运行环境决定启动、鉴权、路由、准入及展示归属。

## 第一阶段　接通助理

| 编号 | 2c 改动与入口 | 联合验收 |
| --- | --- | --- |
| B01 | `service/http/web/cloud_agent.go` 在建连时通过助理专用入口或已验证的会话绑定选择运行环境。复用 Connect，分别配置启动、在线检查、保活及权限策略 | 首次聊天、心跳和重连均不调用沙盒 StartGateway。仅委派时按需启动沙盒 |
| B02 | `cloud_agent.go`、`relay_transport.go` 按用户选择实例。支持 HTTP 初始化后回连及 2c 直接连入。验证服务身份和一次性握手后，把连接交给同一 ACP 代理。受理 `POST /internal/assistant/wake` 并合并同用户唤醒 | 两个方向都能完成 ACP `initialize`。终端无法指定回连地址、身份或系统事件。多端登录共用一条助理连接 |
| B03 | `relay_gateway.go`、`stream.go`、`gateway_instance.go`、`storage_worker.go` 按账号和运行环境隔离消息流、消费租约、在线标记与实例代次 | 同用户的助理和沙盒同时在线。切换任一实例只影响该环境的旧请求，设备回包回到正确的主会话 |
| B04 | `session_routes.go`、`relay_gateway.go` 绑定稳定的主会话与 Agent 会话 ID。通过能力协商选择 `session/new` 与 `session/resume`，按实际能力开放历史操作和附件 | 重复打开同一助理不重复创建主会话。切换工作区前释放旧绑定。2c 独立维护展示历史 |

## 第二阶段　连续输入与主动汇报

| 编号 | 2c 改动与入口 | 联合验收 |
| --- | --- | --- |
| B05 | `relay_frontend.go` 在普通会话忙碌判断前分流助理。为每个请求保存 RPC id、turnId、原客户端、是否已派发及截止时间，按顺序转发给 CloudService。由助理 Inbox 统一排队与合批 | 同一会话允许多个待处理请求。普通沙盒沿用单轮准入。明确补充和撤回使用原有 `_inject`、`_cancel_inject` |
| B06 | `relay_projection.go`、`running_snapshot.go`、`storage_hook.go` 及会话数据层把待处理请求与当前展示轮次分开。按 turnId 关联正文和工具，按原 RPC id 分别结算。共享答复以 primaryTurnId 归属主轮 | 两次输入合批时只展示一份答复，两个请求都有终态。客户端回显、空关联更新、无正文终态不会创建空回复。存储消费延迟时仍能正确结束上一轮 |
| B07 | `agent_turn.go`、`turn_deadline.go` 独立管理每个已派发请求的超时和中断。按[已有自主轮次](CLOUD_SERVICE_SCHEDULE_NOTIFICATIONS_CN.md#能力目录与后台汇报)登记后台汇报，按稳定 turnId 去重 | 首段到达前超时也可撤回。已登记前台输入时后台结果仍可见。静默完成不产生空消息 |
| B08 | `relay_acp.go`、`relay_gateway.go` 校验定向停止的操作号。SDK 的 `CancelNotification` 只保留 `sessionId` 和 `_meta`，在解码前将经验证的目标放进 `params._meta.operationId`。保留反向请求原始 id | 排队取消、主轮停止和子任务停止分别测试。定向操作缺少目标或目标冲突时拒绝操作，不能误停主轮。仍有效的子任务审批按原 RPC id 重新送出时只展示一份，只采纳一次决定 |
| B09 | `turn_payer.go`、`relay_frontend.go` 逐轮鉴权。2c 清理终端自报的受信元数据，按授权写入 `_meta.org`、`turnId`、`resources`、`richCards`。按原轮次复核付款方与工具权限 | 不同付款方不合批、不串账。未授权资源、其他租户的答复和伪造的系统事件无法进入助理 |

## 第三阶段　设备、支持服务与故障

| 编号 | 2c 改动与入口 | 联合验收 |
| --- | --- | --- |
| B10 | `relay_devices.go`、`relay_gateway.go`、`relay_device_grant.go`、`biz/sub_agent_device.go` 在分页目录中提供受管云沙盒，按设备路由 `_device/request`。按作用域和 operationId 去重，派发前[校验写权](CLOUD_SERVICE_OPERATIONS_CN.md#派发写权校验)。校验来自设备的 `_device/event`、审批与交互目标 | 设备离线时可发现，仅受管沙盒可自动启动。普通接单最多 10 秒，含开机最多 30 秒。设备开权与单次审批分开。桌面及云沙盒可并行首派、续接、等待、答题及精确停止 |
| B11 | 接入[2c 支持服务](CLOUD_SERVICE_OPERATIONS_CN.md#2c-支持服务)。复用 `biz/cloud_agent_auth.go`、云记忆和计划服务。按授权提供任务索引、成果访问和上下文。模型授权核验原 turnIds 或 triggerEventId。定时任务只走一个入口。重连或定期调用[后台汇报核对](CLOUD_SERVICE_SCHEDULE_NOTIFICATIONS_CN.md#后台汇报核对) | 执行索引排除主会话、历史正文及未授权成果。凭据不进入会话。记忆写入校验版本及读取凭证。计划确认后方可执行。后台正式汇报不重不漏 |
| B12 | `gateway_instance.go`、`turn_deadline.go` 区分终端离线与助理连接失效。按绑定代次中断旧连接已派发且未结束的普通请求，拒绝迟到的结果，保留未决设备操作和审批 | 断流前已收到的正文保留并显示中断。新请求可更换助理实例并使用新 turnId。结果未知的操作仅核对原业务回执 |

## 上线核对

1. 先用隔离账号跑通两个建连方向、首问、连续追问、停止、切换工作区与重连。核对同一用户的沙盒会话不受影响。
2. 联调[设备委派与卡片](CLOUD_SERVICE_DEVICES_CN.md)和[定时触发与汇报](CLOUD_SERVICE_SCHEDULE_NOTIFICATIONS_CN.md)。未通过联调的能力在目录和授权层关闭。同时验证旧绑定迟到、撤权、进程宕机与外部操作结果未知。
3. 确认部署版本和数据库兼容，排空写者、备份业务库和执行日志后按用户灰度。发现串会话、重复扣费、重复执行或错误成功，立即停止新增流量并保留未决操作。按[部署规程](CLOUD_SERVICE_OPERATIONS_CN.md#部署和故障接管)回退。
