# 助理计划草稿、触发复核和通知联调

本页面向 2c 与 CloudService 联调。客户端沿用既有 ACP。2c 负责计划确认、执行入口选择、授权、跨端去重和推送，CloudService 不读取或管理用户可见聊天历史。

## 计划草稿

1. 2c 在本轮 `context.get` 结果中按实际支持范围返回 `scheduleDraftActions`，可选值为 `pause` 和 `resume`。缺省时仅保留原有创建、列表、更新和取消能力。
2. 从当前 `schedules` 或 `schedule.list` 的 `items`、`schedules` 获取 `scheduleId`、`version`、`timezone` 和 `status`。只有 `active` 可暂停，只有 `paused` 可恢复。时区沿用原计划，创建仍默认 `Asia/Shanghai`。
3. 仅向 `schedule.draft` 提交相应动作与已核对的标识、版本、时区。暂停与恢复的 ACP 工具回执仅带 `draftId`，不打开创建窗口。2c 展示实际差异，经本人明确确认并再次核验授权与版本后才能保存。

## 触发实例

2c 为每个计划和预定时刻选择唯一入口，直接执行的计划不再发往助理。新版 `timer.triggered` 载荷使用以下字段，示例仅表达格式。

```json
{
  "scheduleId": "workday",
  "version": "v3",
  "timezone": "Asia/Shanghai",
  "triggerId": "morning-20261219",
  "scheduledAt": "2026-12-19T09:00:00+08:00",
  "expiresAt": "2026-12-19T09:10:00+08:00"
}
```

首次执行及未完成的恢复均在申请模型前复核。只要载荷出现 `version`、`triggerId` 或 `expiresAt`，服务便在 `context.get` 的请求参数中附加可信入口的 `triggerEventId`。2c 应按该事件查找当前授权，并在 `schedules` 返回唯一匹配的计划，带齐上述六个字段及 `status=active`、`executionMode=assistant`、`confirmed=true`。已撤销或已删除时返回空列表。当前时刻须落在从预定到过期的左闭右开区间。过期、停用、版本或实例不符均静默结束，核验服务不可用则走可恢复中断。2c 仍须在签发模型授权和真正派发时核对撤权。

带时区的预定时刻统一转为 UTC 后参与 Inbox 去重，原始事件号与时间表示仍保留。旧版只提供计划号和时间时，若 2c 返回了计划列表，服务仍检查停用和撤销。旧主机既不返回列表也不携带实例信息时，沿用可信入口已核验的约定，无法独立证明该实例有效。切换前应排空使用旧时间表示的在途重投，并由 2c 统一控制跨入口幂等。

## 能力目录与后台汇报

`context.get` 可提供 `assistantCapabilities` 数组。[能力目录](../../box_agent/cloud/notifications.py)只向模型提供已授权的 `session.start`、`session.search`、`schedule.draft` 固定说明。旧版 `recommendation` 不触发新增消息或推送。

后台轮次需要面向用户汇报时，2c 按既有 `_session/state_update`、`session/update`、`_session/state_update` 接收开始、正式内容和结束。静默完成不生成空消息，后台草稿不发送。需要用户选择或授权时按原有交互报文处理。

| 可信来源 | 后台末包 route 的关联字段 | 2c 的处理 |
| --- | --- | --- |
| 定时触发 | `triggerEventId` | 从原始受信事件查计划与实例，复核授权、过期和去重 |
| 设备执行回报 | `operationId` 和 `seq` | 根据原委派与事件序号反查，处理乱序及补齐结果。`seq` 与可靠输出的 `sequence` 分开使用 |

关联字段见 [relay.py](../../box_agent/cloud/relay.py) 和 [transport.py](../../box_agent/cloud/transport.py)。同一可靠信封重投保持 `eventId` 不变。2c 根据业务事实和交互状态决定是否提醒，发送前检查静默时段、账号频次、当前会话和其他端处理结果。无需 `route.notification`、新的分类字段或 `delivery.updated`。

## 本地复验

```sh
uv run python -m pytest -q tests/cloud/test_schedule_guard.py tests/cloud/test_notification_routes.py
```

用本地 SQLite、模拟 2c 和模型、真实 Worker 与 ACP 消息检查草稿、拒绝、恢复及乱序设备回调。Redis 发布使用模拟管道，真实 2c 服务及推送通道需单独联调。
