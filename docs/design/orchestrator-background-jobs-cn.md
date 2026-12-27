# Orchestrator 后台任务的等待与清理

**当前采用方案 2。** Worker 和 Specialist 给出不带工具调用的最终回复时，只有未完成的后台 Specialist 会让本轮保持打开。派发结束会停止仍在运行的后台工具进程。Classic 沿用[原有等待规则](async-background-jobs-cn.md)。需要让预览服务跨轮存活时，才涉及下文的方案 1。

## 预览服务为什么会卡住派发

`c9014b4b` 引入统一后台任务，Bash 当时允许用 `lifetime="runtime"` 让进程越过本轮结束点。`5c4f49ee` 移除了模型可传的 `lifetime`，Bash 后台命令统一归本轮管理。宿主仍可单独持有运行时服务。

例如，Worker 在后台执行 `python -m http.server`，完成页面检查后直接回复。原先 `_park_for_background_jobs()` 会等所有本轮任务结束。服务在等待下一次请求，只有派发退出时的清理会主动停止它，派发却要等服务先退出。没有用户干预或外部终止，Root 就一直收不到派发结果。调整 shell 退出后的管道排空时限对仍在运行的服务无效。

## 方案 2 的生效边界

[Conversation.run](../../box_agent/orchestration_run.py) 为带派发记录的两种角色传入 `park_job_kinds=frozenset({"specialist"})`。Root 沿用默认值，Root 向 Worker 派发后由 [OrchestrationSession](../../box_agent/orchestration_session.py) 独立收集结果。

- [内核](../../box_agent/kernel/loop.py) 从 `active_turn_jobs()` 取得当前运行拥有的活跃任务。参数为 `None` 时全部等待，空集合时全部放行，其他集合只等待类型匹配的任务。结束判断、停泊循环和 `waiting_on_background_jobs.active_jobs` 使用相同筛选。用户补充、取消、预算和已排队通知仍按原规则处理。
- Worker 后台派发 Specialist 后即使回复 `waiting`，也会等到结果通知，再由 Worker 汇总给 Root。普通工具在派发期间完成仍可投递通知。派发结束时，关闭事件流会触发 [工具引擎](../../box_agent/tools/engine/engine.py) 的 `aclose()`，正常退出按 `session_end` 取消本轮剩余任务，用户取消按 `turn_cancel` 处理。清理范围不受等待过滤影响。
- 后台计算、自动转入后台的长命令和预览服务遵守同一规则。依赖结果时先调用 `job_output(job_id=…, wait=True)`，检查返回状态，超时或被用户输入唤醒时任务可能仍在运行。预览服务只需读取就绪输出，检查完可用 `job_kill` 主动关闭。不能把启动回执当作完成证据，也不能承诺派发结束后链接仍然可用。

代价是模型若过早总结，尚未完成的有限任务也会被取消。命令文本和静默时间均不能可靠区分常驻服务与长计算。当前按显式任务类型和模型的等待调用决定是否继续。

## 其他运行时如何处理后台工作

| 运行时 | 后台工作与回复的关系 | 结果与清理边界 |
| --- | --- | --- |
| [Claude Code](https://code.claude.com/docs/en/sub-agents) | 后台子代理的 shell 命令可跨过它的轮次结束点 | 命令结束通知子代理，子代理结果在后续轮次通知主代理 |
| [Codex CLI](https://developers.openai.com/codex/cli/slash-commands/) | 使用 `unified_exec` 时可独立查看后台终端 | `/ps` 查看近期输出，`/stop` 停止当前会话的后台终端 |
| [Antigravity CLI](https://antigravity.google/docs/subagents/) | `/agents` 管理子代理，`/tasks` 列出后台命令等任务 | 可以查看标准输出并停止选定进程 |
| deepseek-harness（`e8f7b93a`） | [无界面运行入口](https://github.com/deepseek-ai/deepseek-harness/blob/e8f7b93a344964de3dca1ace9e72b6e4d6de87cb/packages/bundle/headless/src/index.ts#L423-L432) 等待子代理树收敛 | [通知投递](https://github.com/deepseek-ai/deepseek-harness/blob/e8f7b93a344964de3dca1ace9e72b6e4d6de87cb/packages/jobs/tool-jobs/src/index.ts#L372-L410) 区分空闲和运行中，[所有者释放](https://github.com/deepseek-ai/deepseek-harness/blob/e8f7b93a344964de3dca1ace9e72b6e4d6de87cb/packages/jobs/jobs-local/src/index.ts#L655-L671) 时取消、等待结算并移除任务 |

Codex 和 Antigravity 的公开命令能证明后台任务可单独管理，无法据此推断其内部唤醒或退出算法。方案 2 仅对齐 deepseek-harness 等待子代理树的行为。跨轮通知和所有者清理属于下一阶段。

## 方案 1 的演进设计（待实施）

目标是让 Classic 和 Orchestrator 共用一套会话级任务管理。预览服务可以在下一轮继续访问，有限任务完成后也能找到原接收方。为此需要同时改变任务归属、通知投递和退出清理。

1. **确定所有者。** 在 `agent_session.py` 和 `orchestration_session.py` 持有会话级注册表。Classic 的所有者是会话中的 Agent 实例，Worker 是可恢复的成员实例，每次派发仍有独立的来源 ID。用会话、成员和实例代次隔离同名 Worker。仅在所有者仍有效且权限与工作区一致时允许跨轮读取或停止任务。短命 Specialist 默认随实例释放，需跨派发保留的工作由长寿命所有者启动。
2. **拆分轮次结束与实例释放。** 在 `tools/jobs/registry.py` 区分仅本轮有效和归所有者管理的任务。由宿主按工具能力选择归属。调整 `tools/engine/engine.py` 的关闭逻辑，轮次结束只解绑注入队列、清理本轮任务。跨轮任务的输出、权限和资源不能依赖已关闭的运行上下文。Bash 可先迁移，Jupyter 在内核、文件写入和取消责任能同步移交前仍按轮次关闭。插件自管任务保留原收集协议。
3. **投递结果。** 生产者只结算一次，注册表为尚未领取的结果保留通知。所有者运行中通过 `injections.py` 注入，空闲时由会话调度器执行 `followup`，串行启动带运行时来源的新 Turn。让用户输入优先，合并同一所有者的并发完成通知，限制连续自动唤醒次数，预算耗尽则留待下次输入。关闭轮次时复查队列，避免完成与解绑竞态。Worker 回传按原派发关联，追加后续结果，保留已交付的历史和账本。
4. **防止重复与误唤醒。** 以所有者代次和任务 ID 去重，`job_output` 领取与通知消费互斥。模型主动停止、用户取消或退出清理不触发新轮。沿用 `session_log.py` 的 `job/registered`、`job/settled`、`job/notice` 记录，在消息提交后确认投递。恢复时只补报未投递结果，失去进程的任务标记为 `lost`，不自动重放命令。
5. **释放所有者。** 会话关闭、成员回收或明确停止所有者时执行幂等的 `disposeOwned`。先禁止新任务和唤醒，再取消所属任务、终止进程树、等待结算并释放输出。超时未确认时保留清理责任和写入隔离，向宿主报告未知状态。不得影响其他所有者。CLI、ACP 只有在能接收异步回复并正确处理断开与重连时才启用空闲唤醒。

**迁移门槛。** 先在显式启用的宿主验证跨轮读写、用户输入与完成竞态、重复通知、停止与重连、所有者隔离和进程回收，再逐步开放 Orchestrator 和 Classic。未启用的入口继续使用方案 2 或 Classic 默认值。回退前停止接收跨轮任务并清理存量所有者，避免遗留无人管理的进程。仅关闭停泊会让原有轮末清理提前取消任务，无法实现跨轮存活。

**现阶段回归入口。** [内核等待与通知](../../tests/test_async_background_jobs.py)、[进程回收与执行账本](../../tests/test_orchestrator_session.py)、[三级派发和中止](../../tests/test_orchestrator_controls.py)、[长命令转后台](../../tests/test_orchestrator_duration.py)。
