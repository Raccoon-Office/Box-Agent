# 共享 Run 接口与迁移

宿主拥有 Session 的创建和清理；桌面保持独立 Agent 和第三方模型能力。以下调用均使用现有 Session。

## 只取结果

```python
from box_agent.api import RunRequest, RunDeliveryOptions
from box_agent.sdk import AgentClient

client = AgentClient(session)
result = await client.run(
    RunRequest("run-1", "session-1", "执行任务"),
    delivery_options=RunDeliveryOptions(),
)
```

`run()` 使用仅结果模式并返回 `RunResult`；执行/交付失败通过 `status="failed"` 和 `error` 返回。`error` 只记录致命错误；回答旁的非致命提示（如表格校验未核验的 `COMPLETION_GATE_UNSATISFIED`）放在 `warnings` 中，不表示运行失败，因此 `status="completed"` 时 `error` 为空。失败的运行若没有致命错误事件，`error` 取最后一条提示。`start()` 返回 handle 后直接等待 `result()` 也选择此模式。内部消费者持续排空事件，不保留供稍后重放的副本。

## 流式消费

```python
handle = await client.start(RunRequest("run-2", "session-1", "执行任务"))
async with handle:
    async for envelope in handle.events():
        await render(envelope.payload)
    result = await handle.result()
```

首次实际迭代 `events()` 登记唯一流式消费者。登记后可并发等待 `result()`，它不会抢走事件；重复订阅报错。若 `result()` 先登记，仅结果模式不可切回流式。只创建异步生成器对象不算登记。

取消单个 `handle.result()` 等待者不取消运行；显式使用 `cancel()` 或 `aclose()` 结束运行。提前退出流式消费应关闭迭代器或使用 handle 的上下文管理器。

## Skill 自进化开关

在默认的 `await AgentSession.open(config=config)` 会话中，`AgentClient.start()` 和 `AgentClient.run()` 均支持在提交用户输入时传入本轮设置。

```python
result = await client.run(RunRequest(
    "run-3", "session-1", "使用原始 Skill 完成任务并学习",
    metadata={"self_evolve": {"learn": True, "use_experience": False}},
))
```

`learn` 控制是否从本轮轨迹学习，`use_experience` 控制是否使用已发布的 Skill 经验。两项均为布尔值。未传的字段各自继承 `config.plugins["self_evolve"]` 中的默认值，显式覆盖只对本次请求生效。完整配置与原生事件流示例见[自进化插件说明](../../../box_agent/plugins/self_evolve/README.md)。

## 终止与错误

`status` 和 `stop_reason` 保留旧映射。新增只读派生字段 `termination_kind` 随 `to_dict()` 输出：

| stop_reason | termination_kind |
| --- | --- |
| end_turn | normal |
| max_steps、max_tokens | budget_exhausted |
| interrupted | interrupted |
| cancelled | cancelled |
| waiting_for_user | waiting_for_user |
| error | failed |
| 未知原因 | unknown |

`COMPLETED` 或 `normal` 只代表该回合结束，不证明用户目标已经验收。宿主需要自己的目标验收逻辑。

流式交付失败会在 `events()` 抛出 `RunDeliveryError` 子类，同时结果中保留结构化错误；仅结果模式检查 `result.error`。稳定错误码：`RUN_EVENT_TOO_LARGE`、`RUN_EVENT_CONSUMER_TIMEOUT`、`RUN_EVENT_DELIVERY_FAILED`。ACP 保留现有线协议，交付异常进入现有请求错误路径。

## ACP 会话与后台任务

用 `job_list` 查看任务 ID、类型、标签、状态、开始时间，以及已有的退出码和结束时间。
列表不再返回 `lifetime` 和 `cause`。启动或超时转入后台时，从结果的
`raw_output.job_id` 取任务 ID，传给 `job_output` 或 `job_kill`。
Bash 结果使用 `job_id`，旧 Python 调用仍可通过只读属性 `bash_id` 取值。已注册通道的本机插件通过 `plugin_delegate` 使用 `wait_for` 和
`read_result` 收取结果，避免同一任务被重复消费。

- Bash 接受 `command`、`run_in_background`、`service` 和 `lifetime`。旧调用请移除 `timeout` 和 `temporary_files`。脚本临时输出可写入 `$BOX_AGENT_SCRATCH_DIR`。前台等待时间由 `bash_default_timeout_seconds` 配置。超时转入后台时，使用返回的 `job_id` 查询进度，避免重复执行。
- Bash 普通后台任务会等到结果交付。启动预览服务时同时传 `run_in_background=true` 和 `service=true`，本轮无需等服务退出。默认 `lifetime=turn`，本轮结束或取消时清理。仅当用户需要跨轮访问时，主会话才加 `lifetime=runtime`，服务持续到调用 `job_kill` 或运行时退出。
- Bash 以主进程退出码为准，退出后最多再收集 500ms 的标准输出和错误输出。需要等子进程时，请在命令中显式等待，例如 `bash(command="build & wait $!")`。
- 运行时重启后不会自动重跑任务。若日志只有启动记录且找不到原任务，会标记为 `lost`。重试可能有副作用的操作前，应先检查实际结果。

`job_output(job_id="bash-123")` 立即读取已有输出，适合查看进度或获取预览服务端口。
`job_output(job_id="bash-123", wait=true, timeout_ms=5000)` 最多等 5 秒，期间出现新输出会继续等待，
任务结束或用户补充消息时提前返回。`timeout_ms` 默认 30000，范围 1 至 300000。
等待超时会返回已有输出，任务仍可继续。查询成功时仍需检查任务状态和退出码。
旧的 `job_output` 调用请移除 `wait_for` 和 `filter_str`，需要筛选时在读取后处理。

停止请求发出后，任务可能处于 `stopping`。执行者退出前仍占用名额和写入权限。
例如，收到停止请求后仍成功写完文件的任务，最终状态可以是 `completed`。
任务失败为 `failed`，确定取消为 `cancelled`。

Bash 输出按行增量读取，未换行的尾部在下一次换行或输出结束时可读。
每个任务的输出缓冲默认超过 256 KiB 后转存临时文件。
普通后台任务的完成通知默认最多展示 2 KiB 结果。用 `job_output` 可以读取剩余内容。
配置了工具结果存储时，超过 64 KiB 的非流式结果会保存到文件，`job_output` 返回预览和文件路径。

每个会话默认最多同时运行 8 个后台任务，保留 64 条普通已结束记录。
有未读输出的任务占用历史名额，优先清理已读记录。已结束且有未读输出的任务达到
64 个，或未读输出总量达到 64 MiB 时，新任务返回 `BACKGROUND_JOB_LIMIT`。
未读输出包括流式输出和等待 `job_output` 读取的最终结果。已保存到文件的最终结果只计算预览和路径。
先用 `job_output` 读取输出再重试。已运行的任务仍可继续写入，磁盘占用可能超过该阈值。

## 容量与权限

`RunDeliveryOptions` 默认 `max_events=1024`、`max_bytes=4194304`、`congestion_timeout_seconds=30`。统计完整事件 envelope 的紧凑 JSON UTF-8 大小，包括编号字段；每个入队事件计算一次。两项积压均降到 50% 且待写事件可放入时恢复。上限只覆盖通道积压，不是进程总内存上限；序列化临时对象、模型内部缓冲和结果聚合另外占用内存。

超大事件立即失败，不自动裁剪工具结果。调用方可通过宿主交付选项提高额度，或使用已有工具结果引用机制。参数不进入 ACP 协议或用户配置文件。

使用 `PermissionBroker` 时，流式消费者通过 `handle.send(ControlCommand.permission_response(...))` 回复。仅结果模式调用配置的 `on_request`，回调必须在返回前回复请求，可以异步等待宿主；没有回复即拒绝。普通宿主 negotiator 的等待也受共享 Run 取消控制。ACP 继续使用现有权限反向 RPC。

## 委派硬预算

`sub_agent` 仅接受 `task` 和可选的 `run_in_background`。子任务沿用主 Agent 的权限和执行上限，显式配置的 `max_steps` 与 `max_tool_calls` 在每个循环内独立计数。

标准 Agent 每轮默认允许 512 次委派工具执行。直接调用 `run_agent_loop` 时用 `max_delegated_tool_calls` 指定额度。所有前台和后台子任务共享该额度，主 Agent 直接调用工具独立计数。仅申请权限的尝试释放预留额度，实际执行后失败或取消仍计一次。详见[子 Agent 委派](../../SUB_AGENT_DELEGATION_CN.md)。

SDK 集成请移除 `HostBindings.capability_state_provider` 及工作区工具工厂的同名参数。Skill 访问过滤继续通过 `HostBindings.skill_access_filter` 绑定到会话读取工具，无需再传给 `add_workspace_tools`。子任务每次启动时读取会话的可用工具。

自定义同名 `sub_agent` 必须支持调用上下文、声明 `supports_delegated_budget=True`，并在子作用域绑定 `context.child_budgets`、使用共享工具调用入口。声明属于可信插件契约，不是安全隔离；未接入的实现会被明确拒绝。未配置父级委派限制时保留旧行为。

## 自定义工具的批内去重

`Tool.deduplicate_within_batch` 默认为 `False`。同一模型响应中的同参调用默认分别准入、执行和计费；其中一次失败不会仅因参数相同而吞掉另一调用。既有权限、预算、交互终止、搜索专项策略和无进展保护仍然生效。

可信工具可显式声明 `deduplicate_within_batch = True`，允许同批同参调用共享一次执行与结果（包括失败）。重复项保留独立 call_id 的隐藏结果，不单独运行执行前 Hook 或消费执行额度。许可在请求准备时固定，执行前发生变化会拒绝调用；别名按规范名称判断，不跨模型响应缓存结果，也不会自动重试失败。

只读、幂等或 `parallel_safe=True` 均不等于可合并：文件读取可能夹在写操作之间，重复写可能表达用户要求，外部查询可能产生计费或审计副作用。MCP annotations 不授予许可。内置工具本轮保持默认值；插件作者确认可共享结果与上述 Hook 语义后再开启。模型 schema、ACP 字段及前端接入方式不变，调用次数和预算耗尽时机可能变化。方案和验证见 [T12](T12-explicit-tool-deduplication.md)。
