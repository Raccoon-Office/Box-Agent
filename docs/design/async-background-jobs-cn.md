# 后台任务入门

这次改动把 Bash 专用的后台管理能力扩展到了 Python 和子 Agent。三个工具各自执行工作，
共用一套查询、等待和停止接口。主 Agent 拿到任务 ID 后可以继续处理其他工作，任务结束时自动收到结果。

## 1. 工具增删与 Schema 变化

删除 `bash_output`、`bash_kill`，新增 `job_list`、`job_output`、`job_kill`。
旧工具名没有保留别名。启动任务仍然调用原工具，通过 `run_in_background` 选择是否立即返回任务 ID。

| 执行工具 | 本次输入变化 | 使用限制 |
| --- | --- | --- |
| `bash` | 保留必填的 `command` 和可选的 `run_in_background`、`service`、`lifetime`。 | 前台等待时长由配置决定。后台命令默认归当前轮次管理。脚本临时输出可写入 `$BOX_AGENT_SCRATCH_DIR`。 |
| `execute_code` | 新增 `run_in_background: boolean`。仍需 `code: string`，可选 `timeout`。 | 显式后台执行遵守 `timeout` 指定的执行秒数。前台允许转后台时，`timeout` 是前台等待时间。同一 Python 内核忙时返回 `KERNEL_BUSY`。等待任务完成后再使用该内核。 |
| `sub_agent` | 只接受必填 `task: string` 和可选 `run_in_background: boolean`，默认前台。 | 继承主 Agent 的权限和执行上限。同一轮所有子任务默认共享 512 次工具执行额度。需要交互确认计费的工作放在前台。 |

三个执行工具的 `run_in_background` 都默认为 `false`。后台启动或转入后台后，
从 `raw_output.job_id` 取得任务 ID。Bash 结果仍保留同值的 `bash_id`，新管理工具统一接收 `job_id`。

| 管理工具 | 必填参数 | 可选参数与默认值 | 用途 |
| --- | --- | --- | --- |
| 新增 `job_list` | 无，传 `{}` | 无 | 列出当前会话可见任务的 ID、类型、状态和标签，保留未读输出。 |
| `bash_output` → `job_output` | `job_id: string` | `wait: boolean = false`、`timeout_ms: integer = 30000` | 默认立即读取进度。开启等待后等任务结束，期间有新输出也会继续等待。 |
| `bash_kill` → `job_kill` | `job_id: string` | `reason: string` | 请求停止任务，返回当前状态和可用的剩余输出。适合在预览结束后关闭服务器。 |

迁移时，Bash 调用去掉 `timeout` 和 `temporary_files`，`job_output` 去掉 `wait_for` 和 `filter_str`。
后台任务的工具结果去掉了 `lifetime` 和 `will_survive_turn_end`，`job_list` 也去掉了 `cause`。
`tools.bash_default_timeout_seconds` 决定 Bash 在前台等待多久才转入后台，默认 300 秒。
旧配置中的 `tools.bash_max_timeout_seconds` 会被忽略，可以删除。

例如，等待任务结束最多 5 秒的调用从第一行改为第二行。

```text
bash_output {"bash_id":"bash-123","wait_seconds":5,"wait_for":"completion"}
job_output  {"job_id":"bash-123","wait":true,"timeout_ms":5000}
```

`timeout_ms` 取值为 1 至 300000 毫秒，只限制本次等待。超时或用户补充消息时，等待提前返回，任务可继续执行。
需要筛选时，在读取后处理。完整字段见 [管理工具 Schema](../../tests/fixtures/tool_engine/background_output_schema_changes.json)。

## 2. 工具如何异步执行、判断结束和交付输出

### 任务怎样进入后台

如果已知任务耗时较长，传入 `run_in_background=true` 即可**直接在后台启动**。工具返回
`BACKGROUND_JOB_STARTED` 和 `job_id`，主 Agent 随即可以处理其他工作。

前台执行的任务也可以**中途转入后台**。当 Bash 超过前台等待阈值（默认 300 秒）、Python 单元格超过前台等待时间，
或并行子 Agent 超过批次时限时，运行时可以接管原进程或原任务，返回 `BACKGROUND_JOB_PROMOTED` 和 `job_id`。
Bash 已收集的输出随本次回执返回，之后只收集新增内容。沿用该 ID 即可，重复执行原命令可能导致重复写入。

每个会话默认最多同时运行 8 个后台任务。显式启动遇到 `BACKGROUND_JOB_LIMIT` 时，先查看活跃任务或读取积压结果。
若 Bash 前台超时时已无接管名额，运行时会停止进程树并报告超时。

### 谁判断任务结束

**执行者负责判定结束，`job_output` 只负责读取或等待。** 即使模型从未查询，后台任务也能独立完成。

- **Bash** 的监控协程以主进程退出码判定成败。退出码为 0 表示成功，非 0 表示失败。主进程退出后，`stdout` 和 `stderr` 共用 500 毫秒的收尾时间，两条管道都关闭就提前完成。运行时保留进程组信息用于清理。需要等子进程时，应在命令中显式使用 `wait`，例如 `build & wait $!`。
- **Python 和子 Agent** 由运行时监听原任务的完成事件，按工具返回的结果记录 `completed` 或 `failed`。

调用 `job_kill` 后，如果执行者尚未退出，状态可能是 `stopping`。此时仍保留任务名额和写入权限。
确认取消后才记录 `cancelled`，若任务已成功写完文件，最终状态仍可能是 `completed`。

### 后台任务与服务的区别

一次用户请求到最终回复构成一个轮次，同一会话可有多个轮次。Bash 通过 `service` 声明是否需要等待进程退出，通过 `lifetime` 指定何时清理。下面三种调用都使用 `run_in_background=true`。

| 用途 | 其他参数 | 是否等待退出 | 清理时机 |
|---|---|---|---|
| 计算、导出或测试 | 无 | 等待结果 | 正常完成或用户取消 |
| 临时预览 | `service=true` | 不等待 | 验收后用 `job_kill` 停止，最迟在本轮结束或取消时清理 |
| 用户要求持续访问 | `service=true, lifetime="runtime"` | 不等待 | 主动停止或运行时退出 |

启动成功只表示进程已经创建。用 `job_output` 读取端口并实际访问页面，确认服务可用。普通任务与服务并存时只等待普通任务。省略 `service` 的旧版跨轮调用继续有效。

用户明确需要在回复后继续访问预览时，在主会话调用 `bash`，传入 `run_in_background=true`、`service=true` 和 `lifetime="runtime"`。用当前 shell 的托管 Python 启动服务，例如在 Bash 中执行 `"$BOX_AGENT_PYTHON" -u -m http.server 0 --bind 127.0.0.1 --directory preview`，在 PowerShell 中将命令开头换成 `& "$env:BOX_AGENT_PYTHON"`。只提供预览目录，从 `job_output` 读取实际端口，验证页面后告知用户地址和 `job_id`。

服务由运行时管理，无需 tmux，不阻塞本轮结束。同一会话后续可用 `job_list` 查询、`job_kill` 停止，运行时退出会清理服务。服务如果在两轮之间结束，下一轮不会补发完成通知，需要用 `job_output` 主动查询结果。默认 `lifetime="turn"`，不允许前台命令或仅供子任务使用的临时任务列表持有跨轮服务。

### 主动读取和完成通知如何配合

普通后台任务运行期间，主 Agent 可以继续调用其他工具。如果暂时无事可做，主循环保持本轮打开，
等任务完成或用户补充消息再继续。完成通知通过已有消息队列进入模型上下文，无需模型反复轮询。

下面用一次故意失败的检查说明两条交付路径。在启用 Bash 的 macOS 或 Linux 会话中，第二行使用第一行返回的实际 ID。

```text
bash       {"command":"echo START && sleep 2 && echo CHECK_FAILED >&2 && exit 7","run_in_background":true}
job_output {"job_id":"bash-123"}
```

如果在第一行写出后、命令退出前读取，就会拿到 `START` 和 `running`。两秒后主进程退出，任务状态变为 `failed`，退出码为 7。
剩下的 `CHECK_FAILED` 交给谁，取决于此时模型是否正在读取。

| 时机 | 交付方式 |
| --- | --- |
| 模型已再次调用 `job_output` 并传入 `wait=true` | 直接返回 `CHECK_FAILED` 和最终状态，跳过自动通知。 |
| 完成通知仍在队列中，模型先发起读取 | 撤回通知，将为通知暂存的输出交给这次读取。 |
| 完成通知已经交给模型 | 通知包含 `CHECK_FAILED`。再次读取返回 `(no new output)` 和最终状态，之前的两行都不会重发。 |

**Bash 输出按行增量读取，Python 和子 Agent 的最终结果在记录保留期间可重复查看。**
通知默认最多携带 2 KiB 结果。超过上限时，Bash 通知提示用 `job_output` 读取未读内容，Python 和子 Agent 的通知提供结果预览。

## 3. 模块如何分工，旧逻辑去了哪里

新增的 [`tools/jobs/`](../../box_agent/tools/jobs/) 集中管理任务。每个会话有一张任务注册表，
记录任务归属、状态和未读结果。主循环从已装配的工具中获取同一张表，嵌套的子 Agent 单独隔离，
保持 `KernelServices` 原有的能力契约。

| 模块 | 旧逻辑的去向和当前职责 |
| --- | --- |
| 新增 [`jobs/registry.py`](../../box_agent/tools/jobs/registry.py) | `BackgroundJob` 和 `BackgroundJobRegistry` 接替 `BackgroundShell` 和 `BackgroundShellManager`，统一处理任务登记、容量、状态、取消和通知。进程启动、管道监控和进程组清理仍由 [Bash 工具](../../box_agent/tools/bash_tool.py) 负责。 |
| 新增 [`jobs/tools.py`](../../box_agent/tools/jobs/tools.py) | 将原来只支持 Bash 的读取和停止操作推广到三类任务，新增任务列表。三个管理工具共用会话归属检查和结果格式。 |
| 扩展 [`output_capture.py`](../../box_agent/tools/output_capture.py) | 把 Bash 私有的输出缓冲和裁剪逻辑抽成通用组件。未读流式输出默认超过 256 KiB 后转存临时文件，大结果沿用已有存储机制。 |
| 扩展 [工具引擎](../../box_agent/tools/engine/engine.py) 和 [调度器](../../box_agent/tools/engine/scheduler.py) | 沿用参数校验、权限检查、结果钩子和取消机制。转后台时移交原任务，保留进度。 |
| 改造 [`background_delegation.py`](../../box_agent/tools/background_delegation.py) | 插件的 `TurnJobs` 复用注册表管理生命周期，保留进度通道和写入范围。注册有效通道后，插件通过 `plugin_delegate` 的 `background`、`wait_for`、`read_result`、`cancel_job` 管理委派，通用工具隐藏这些任务，避免重复收取结果。 |
| 扩展 [主循环](../../box_agent/kernel/loop.py) 和 [消息队列](../../box_agent/injections.py) | 复用已有的消息注入和唤醒机制，协调完成通知、主动读取和用户补充消息。 |
| 扩展 [ACP](../../box_agent/acp/__init__.py) 和 [Session Log](../SESSION_LOG_FORMAT_CN.md#327-jobregisteredjobsettledjobnotice) | 用户取消时按轮次清理，ACP 退出时清理各会话及默认注册表中的存活任务。日志记录任务注册、结束和通知投递。恢复时若只找到注册记录且找不到原任务，标记为 `lost`，提示模型核查，避免自动重跑有副作用的操作。 |
