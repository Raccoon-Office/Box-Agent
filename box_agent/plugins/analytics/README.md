# Box-Agent 埋点插件

Box-Agent 自己向极光发送事件。命令行、Python 服务和 ACP 会话都可以用，不需要桌面客户端转发。插件默认关闭。

## 事件表

新增埋点前先查这张表，再搜索已有的事件名。一个业务结果只由负责保存或确认它的组件上报。新增事件时在同一处登记，避免各个入口分别发送。

| 事件名 | 状态与触发位置 | 允许的业务字段 | 发送次数 |
| --- | --- | --- | --- |
| `skill_experience_learned` | 已接入。自进化插件的 `ObservationConsolidator.process` 在本地保存生效后通知 `LearningQueue` | 仅 `session_id` | 每个学习任务至多一次 |
| `startup_failed` | 示例，尚未接入自动采集 | `stage`、`error_code`，无需会话 | 接入时由启动入口统一处理 |
| `runtime_error` | 示例，尚未接入自动采集 | `error_code`、可选的 `stage` 和 `session_id` | 接入时由处理错误的组件统一发送 |

业务代码调用 `Tracker.track` 即可。不要重复实现发送队列，也不要在业务插件里直接调用极光或其他平台的 HTTP 接口。修改事件时同步检查 `tests/test_analytics_plugin.py` 和对应业务的测试，例如 `tests/test_self_evolve_analytics.py`。

## 启用自进化埋点

把以下配置合并到 Box-Agent 的 `config.yaml`，由启动进程通过环境变量 `BOX_AGENT_JIGUANG_APP_KEY` 注入极光项目的 AppKey。请勿将密钥写进仓库或日志。缺少有效的 AppKey 或选择了未知的上报平台时，插件跳过发送。

```yaml
plugins:
  analytics:
    enabled: true
    provider: jiguang
  self_evolve:
    learn: true
```

学习和埋点分别控制。已经按轮开启学习的宿主只需配置 `analytics`。将 `plugins.analytics.enabled` 设为 `false` 并重启即可关闭上报，本地学习照常运行。

## 在极光里查什么

筛选事件 `skill_experience_learned`，取其唯一的业务字段 `session_id`，再用这个 ID 在有权限的会话日志里查具体错误。它取自原始会话日志头。不会上传对话、错误内容、经验正文、Skill 名称、用户 ID 或文件路径。

- 每个学习任务首次保存新增或更新的有效 Skill 经验时发送一次。多个 Skill 同时成功只发一次。只撤销、没有变化、未归属 Skill 或全部保存失败时跳过。同一会话可以有多个学习任务，统计会话数时按 `session_id` 去重。
- 只处理当时已经开启埋点的任务。本地日志用项目摘要标记发送目标。恢复任务时开关关闭、目标改变或缺少标记都会跳过。
- 极光采集地址为 `https://tongji.xiaohuanxiong.com/up`。协议还需要项目标识、时间、事件名和固定的 SDK 信息。匿名标识 `xwho` 固定为 `box-agent`，不适合用来统计用户数。
- 会话 ID 最长 255 个字符，只接受字母、数字、下划线、点、冒号和短横线，以字母、数字或下划线开头。不符合格式就跳过，避免截断后查错会话。

## 接入其他事件

插件通过 `process.analytics` 提供同一个后台队列。需要上报的组件调用 `bind` 绑定本次使用的配置，再调用 `track`。新增采集平台时，在插件内部实现对应的发送方法并在 `bind` 中选择，业务代码无需了解极光协议。

启动阶段还没有会话时，也可以直接创建并复用一个 `Analytics` 实例。以下示例假设宿主已经取得埋点配置 `settings`。目前没有自动采集启动错误或运行错误。

```python
from box_agent.plugins.analytics import Analytics

analytics = Analytics()
tracker = analytics.bind(settings)
if tracker is not None:
    tracker.track("startup_failed", stage="load_config", error_code="invalid_config")
```

事件名、阶段和错误码使用预先定义的短代码，以英文字母开头，限英文字母、数字和下划线，最长 99 个字符。不要传异常原文或堆栈。没有会话时省略 `session_id`。

`track` 返回真只表示成功入队。每个队列最多等待 128 条，后台按顺序发送，网络操作超时为 3 秒。队满或发送失败就丢弃，不落盘、不重试。进程退出不等待发送完成，启动失败后立即退出也可能丢失事件。
