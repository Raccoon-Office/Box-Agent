# 子 Agent 委派

用 `sub_agent` 把一项能独立验证的工作交给子 Agent。子 Agent 有自己的消息历史，沿用主 Agent 的权限和执行预算。主 Agent 负责分配输出路径、合并结果并验证最终交付物。

## 工具参数

新会话默认用 `tool_search` 查询 `{"tool_names":["sub_agent"]}`，再用 `call_tool(name="sub_agent", arguments={...})` 调用。恢复旧会话时沿用原协议。V2 使用搜索返回的 `tool_ref` 和 `arguments_json`，V1 直接调用。

| 参数 | 类型 | 用法 |
| --- | --- | --- |
| `task` | 非空字符串，必填 | 写明目标、必要背景、输入路径、输出路径和验收条件。 |
| `run_in_background` | 布尔值，默认 `false` | 前台等结果。设为 `true` 时立即返回 `job_id`，完成后自动通知主 Agent。 |

例如，主 Agent 可以在核对引用的同时委派一项文档比较工作。

```json
{
  "task": "比较 docs/a.md 和 docs/b.md 的接口变化。把差异和对应行号写入 review/api.md，返回需要人工确认的项目。",
  "run_in_background": true
}
```

子 Agent 按需读取这两个文件。主 Agent 可用 `job_output` 读取结果、`job_list` 查看状态、`job_kill` 停止任务。前台子任务可以并行执行。需要计费确认时，宿主依次询问，等待时间不计入并行批次超时。转入后台后不能再发起计费确认。具体行为见[后台任务](design/async-background-jobs-cn.md)。

## 权限与隔离

委派最多一层。主 Agent 的深度为 0，可并行创建多个深度为 1 的子任务。子任务和通过 SDK、ACP 恢复的子会话都看不到 `sub_agent` 和 `plugin_delegate`。运行时取当前深度与会话日志中 `delegationDepth` 的较大值。若直接调用仍试图创建第二层子任务，执行入口返回 `SUB_AGENT_DEPTH_LIMIT`，当前任务可以继续使用其他工具。

- 每次委派从当前会话取可委派的工具。子任务沿用主会话的工具调用前后 Hook 和原工具的权限检查。父会话负责审批，批准后重试，拒绝后把失败反馈给子 Agent，它可以继续其他工作。
- 子 Agent 通过可用的 `list_skills` 和 `get_skill` 查找和读取方法，沿用会话的身份和访问限制。主 Agent 的聊天记录和已加载的 Skill 正文不会自动复制。
- 子任务不能读写主会话的待办（`todo`）和目标（`goal`）。单独恢复子会话时，它只使用自己的状态。
- 每个子任务有独立的后台任务列表，复用现有的 `job_list`、`job_output` 和 `job_kill`。例如，子任务在后台运行 Bash 时，可以用 `job_output` 读取超过 2 KiB 的输出。主 Agent 和其他子任务看不到这个 Bash 任务。
- 子任务不能操作用户浏览器或桌面。只开放支持隔离的托管浏览器操作，排除文件上传。普通 MCP 工具不会自动开放。
- Python 变量和托管浏览器上下文按子任务隔离，结束时单独清理。Python 环境和工作区文件共享。缺少独立进程内核时，`execute_code` 返回 `ISOLATED_KERNEL_UNAVAILABLE`，可通过 `BOX_AGENT_SANDBOX_PYTHON` 配置独立解释器。
- 并行任务应使用不同的输出路径。例中的 `review/api.md` 由一个子任务写入，其他子任务可写 `review/tests.md`，由主 Agent 合并。任务描述中的路径只用于分工，不构成权限边界。
- 每个子任务独立记录 `read_file` 读到的文件版本。覆盖已有文件前须由该子任务先读。假设两个子任务都读了 `report.md`，第一个写入后，第二个使用 `write_file`、`edit_file`、`append_file` 或 `apply_patch` 会收到 `FS_STALE_VERSION`。它可以重新读取并合并改动，其他任务照常执行。该检查只保护这些文件工具，Bash 和 Python 脚本仍需自行协调写入。

## 预算与结果

CLI 和 ACP 默认不设每轮总步数和直接工具调用次数上限。SDK 显式指定的 `max_steps`、`max_tool_calls` 在每个子循环中按相同上限独立计数。搜索等专项限制继续生效。

同一轮的前台、后台和并行子任务共用 `tool_limits.general.max_delegated_tool_calls`，默认 **512 次实际工具执行**。例如两个子任务分别用了 300 次和 212 次，下一次委派工具执行会被拒绝，主 Agent 仍可自行核验。仅触发权限申请的尝试不占额度，批准后执行计一次，进入执行后失败或取消仍计一次。

手动选模时沿用主模型，自动选模时按任务从宿主允许的模型中选择。每个子任务按实际模型推导上下文预算，`sub_agent_token_limit` 可设额外上限。

子任务用完总工具额度、共享委派额度或显式步数后，收尾请求不再提供工具，并请求关闭思考。支持单次输出限制的模型最多使用 32,768 个输出 token，原有更小限制仍然有效。限时批次进入预留时段后，已有工具进展的子任务可在原截止时间内尝试一次简短交接。某个工具单独达到上限不会限制其他工具。

如果子任务把工具调用写进正文，纠正后仍未发出标准调用并以同样的问题结束，主任务会收到未完成状态和保留的正文。正文中的参数不会执行。

收尾正文达到输出上限或传输中断时，子任务把已经收到的公开正文交给主任务，并标明未完成。正文超过 2,000 字符时可通过工具结果存储或后台分页读取全文。硬超时只能保证保留已收到的有限片段。

交接结果可含最近五条子任务主动提供的公开进展（`checkpoints`）和未完成的答复片段（`partial_answer`）。这些信息只供主 Agent 复核，不代表任务成功。子任务没有提供公开结论时，可能只有文件记录或失败原因。

子任务使用通用 Agent 循环和独立 Session Log。结果包含工具调用统计、模型路由和可用的停止原因。异常、中断和取消会保留已取得的部分输出。若并行批次交接返回 `SUB_AGENT_WRAPUP` 或 `SUB_AGENT_TIMEOUT`，主 Agent 应核对记录的文件，确认旧任务已停，再分派剩余工作。[宿主进度事件](integration/host-progress-events.md)使用 `task` 的前 50 个字符生成标题。

## 旧调用迁移

未声明的字段会返回 `INVALID_TOOL_ARGUMENTS`。调用方需删除 `title`、`files`、`skills`、`required_tools`、`write_scope`、`budget`、`work_items`、`resume_from`。把必要信息写入 `task`，批量读取也走通用循环。移除旧配置 `tool_limits.sub_agent` 和 `sub_agent_batch_synthesis_timeout_seconds`。

本机插件在本轮注册有效进度通道后，才提供 `plugin_delegate`。如果已有工具或别名占用这个名称，保留原工具。原先通过 `sub_agent` 传递通道的插件需迁移到[插件委派接口](integration/mcp-apps.md#本机插件的子任务进度与卡片资源)。普通委派始终只接受表中的两个字段。
