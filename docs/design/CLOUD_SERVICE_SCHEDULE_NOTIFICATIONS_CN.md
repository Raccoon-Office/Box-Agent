# 助理计划草稿、触发复核和通知联调

本页面向 2c 与 CloudService 联调。客户端沿用既有 ACP。2c 负责计划确认、执行入口选择、授权、跨端去重和推送，CloudService 不读取或管理用户可见聊天历史。

## 计划草稿

1. 2c 在本轮 `context.get` 结果中按实际支持范围返回 `scheduleDraftActions`，可选值为 `pause` 和 `resume`。缺省时仅保留原有创建、列表、更新和取消能力。
2. 从当前 `schedules` 或 `schedule.list` 的 `items`、`schedules` 获取 `scheduleId`、`version`、`timezone` 和 `status`。只有 `active` 可暂停，只有 `paused` 可恢复。时区沿用原计划，创建仍默认 `Asia/Shanghai`。
3. 仅向 `schedule.draft` 提交相应动作与已核对的标识、版本、时区。暂停与恢复的 ACP 工具回执仅带 `draftId`，不打开创建窗口。2c 展示实际差异，经本人明确确认并再次核验授权与版本后才能保存。

## 触发实例

2c 为每个计划和预定时刻选择唯一执行入口。需要助理判断的计划通过该用户的有效 WebSocket 提交，离线时按[接入流程](CLOUD_SERVICE_OPERATIONS_CN.md#2c-生产输入)建连。2c 核验计划、用户、版本和付款方后，用不带请求 id 的 `_session/event` 通知触发助理。禁止转发终端自报的系统事件。

```json
{
  "jsonrpc": "2.0",
  "method": "_session/event",
  "params": {
    "sessionId": "s1",
    "type": "timer.triggered",
    "payload": {
      "scheduleId": "workday",
      "version": "v3",
      "timezone": "Asia/Shanghai",
      "triggerId": "morning-20261219",
      "scheduledAt": "2026-12-19T09:00:00+08:00",
      "expiresAt": "2026-12-19T09:10:00+08:00"
    }
  }
}
```

CloudService 将带时区的预定时刻转为 UTC，按 `digest("timer", scheduleId, scheduledAtUTC)` 生成[稳定触发标识](../../box_agent/cloud/plans.py)，写入 Inbox 去重。上例对应 UTF-8 紧凑 JSON 数组 `["timer","workday","2026-12-19T01:00:00Z"]`，其 SHA-256 为 `b0f2d520ed1f1ed1f3fc1bd0bc4a45acfa09138f4827916e77080f99aaf6259b`。由 2c 统一控制跨入口幂等。网络状态不确定时，保留同一计划实例及其预定时刻，不得创建第二份任务。

首次执行及恢复都在申请模型前复核。服务在 `context.get` 中提供 `triggerEventId`，2c 按该标识查找授权，返回唯一匹配的计划。除示例中 payload 的六个字段外，须提供 `status=active`、`executionMode=assistant`、`confirmed=true`。已撤销或删除时返回空列表。当前时刻须落在从预定到过期的左闭右开区间。过期、停用、版本或实例不符时静默结束。核验服务不可用时保留待处理状态。2c 还需在签发模型授权和真正派发时复核撤权。

## 能力目录与后台汇报

`context.get` 可提供 `assistantCapabilities` 数组。[能力目录](../../box_agent/cloud/notifications.py)只向模型提供已授权的 `session.start`、`session.search`、`schedule.draft` 固定说明。

后台任务有正式结果时，2c 复用沙盒已有的自主轮次。按同一主会话及 `params._meta.turnId` 依次处理以下内容。

1. `_session/state_update` 进入 running，建立展示轮次。已登记但尚未输出的前台请求仍独立跟踪。
2. `session/update` 承载正式正文或需用户处理的卡片。静默完成不创建空消息，后台草稿不发送。
3. `_session/state_update` 进入 idle，按终态和 `messageDisplay` 结束本次汇报。2c 依据账号、静默时段、当前会话和其他终端处理结果决定是否提醒。

## 后台汇报核对

[业务核对接口](../../box_agent/cloud/reports.py)仅处理后台正式汇报，普通前台请求不调用。2c 重连后或定期用服务令牌请求 CloudService 的 `POST /internal/assistant/reports`，按授权作用域提交**已经可靠处理**的后台 turnId。首次查询可传空数组。

```json
{
  "scope": {"tenantId":"t1","userId":"u1","workspaceId":"w1","sessionId":"s1"},
  "completed": ["report-1"]
}
```

成功时返回尚待处理的完整业务结果。示例中的 turnId 代表另一条未确认的汇报。

```json
{
  "reports": [
    {"turnId":"report-2","text":"销售分析已完成，结果见任务详情。","cards":[]}
  ]
}
```

每次最多提交 32 个 turnId，按序返回最多 32 项。卡片保留原 `toolCallId` 和 `rawOutput`。2c 按作用域和 turnId 去重，已收到完整内容时只更新处理状态，中断时用完整业务结果补齐，避免把部分正文重复追加。处理成功后在下一次请求中列入 `completed`，继续获取剩余结果。响应丢失时可重试同一批确认。任何一端都不逐段回放 WS 消息。

后台正式结果在业务结算时进入 Outbox。当前连接仍在发送时暂缓核对。写入完成、连接关闭或绑定到期后，可直接查到整条结果，无需等用户再发消息。核对与实时到达可能交错，2c 必须用相同的作用域和 turnId 合并两条路径。

## 本地复验

```sh
uv run --extra cloud --extra dev python -m pytest -q tests/cloud/test_schedule_guard.py tests/cloud/test_acp_gateway.py tests/cloud/test_notification_routes.py tests/cloud/test_websocket.py
```

使用模拟 2c 和模型核对草稿、过期、撤权、重复触发、设备回调乱序和静默完成。对后台汇报额外验证丢失终态、跨实例重连、重复确认和卡片归属。真实 2c 与推送通道仍需独立联调。
