# Session Log 中固定指令的后续处理清单

本清单追踪 Box-Agent 或客户端生成、随后以消息正文写入 `session.jsonl` 的指令。依据为 Box-Agent `feat/device-subagent-main`（基线 `f57556d5`，含本地唤醒修订）和 raccoon-lab `bugfix/device-delegation-controls`（基线 `9d2996f5d`）。下列五项均待处理或确认。

## 已验证的参照行为

设备委派结果触发父会话续跑时，`device/wake` 记录待消费的子任务结果批次，`device/wake_started` 记录接纳续跑的轮次。Harness 在组装此次模型请求时加入指令。恢复通过行为和结果消费记录判断是否需要继续，游标回放用续跑的 `turnId` 归属助手回答和工具事件。四组跨端审批产生的 12 份物理日志均未写入正常唤醒或崩溃恢复的固定指令。[设备委派实现](../box_agent/device_delegation.py) · [恢复与游标回放回归](../tests/test_device_delegation.py)

验收时分别看物理 JSONL、模型实际收到的请求和 ACP 回放。模型可以收到临时的 `role=user` 指令；磁盘上的 `user/message` 还要区分 `source=user` 与 `source=runtime`。只检查聊天窗口会漏掉恢复时会再次进入模型历史的文字。

## 1. Goal Autopilot 自动续跑

- **现状**　目标仍处于 active 且前一轮结束时，ACP 会调用 `goal_autopilot_prompt()`，再把结果交给 `aadd_user_message()`。CLI 同样生成续跑 prompt。`synthetic_continuation` 当前影响提示策略。ACP 实测 JSONL 出现 `source=user` 的 “Goal autopilot continuation 1/2…”，按普通用户消息回放。[模板](../box_agent/agent.py) · [ACP](../box_agent/acp/__init__.py) · [CLI](../box_agent/cli.py) · [CLI 执行入口](../box_agent/agent_service.py)
- **处理与验收**　ACP 和 CLI 共用同一续跑语义。保留目标、触发原因和续跑计数，组装请求时生成指导文字。分别验证自然结束后继续、次数用尽和恢复；日志与回放均能区分用户最初提出的目标和自主续跑。[现有 ACP 用例](../tests/test_acp.py)

## 2. 点击切云生成交接指令

- **现状**　收到 `cloudHandoff:true` 后，Box-Agent 将整理任务、输出 JSON、列出 `dependency_paths` 的模板放入 prompt，随原输入保存。中英文样本都以 `source=user` 落盘，回放能看到展开后的正文。这是现有交接测试明确要求的行为。[模板](../box_agent/cloud_handoff.py) · [已有验收](../tests/test_acp_cloud_handoff.py)
- **待定口径**　先确认用户历史是否需要展示完整模板。若改为展示“切换到云端”，保留用户原文、附件、按钮动作和助手实际生成的交接结果；语言及输出格式提示在请求组装时生成。验证切云成功、失败后继续本地对话，以及已有历史回放。依赖文件的上传链路单独验收。

## 3. 内置同步 `sub_agent` 的子日志首条消息

- **现状**　父 Agent 调用内置 `sub_agent` 后，子任务包装为 “## Delegated task …”。启用父 Session Log 时，子日志头标有 `origin=subagent` 和父会话 ID，首条任务正文仍保存为 `user/message`、`source=user`。本机设备委派走另一条入口，首条输入已有 `device_delegation` 来源。[子会话创建与任务包装](../box_agent/tools/sub_agent_tool.py) · [独立子日志回归](../tests/test_sub_agent_tool.py)
- **处理与验收**　保存父 Agent 真正下发的任务及其来源，让组装层生成章节标题、技能和文件说明。独立打开子日志时应能辨认委派来源；恢复后仍能取得任务原文和依赖，并保留父会话关联。

## 4. 客户端决策卡与计划批准按钮

- **现状**　决策卡会发送“用户选择……请按该选择继续原任务”或“超时后按默认项选择……”，同时携带结构化决策信息。计划批准也可发送“继续执行”。委派子轮中，由超时触发的补答已标 `source=runtime`，正文依旧持久化；普通本地会话按原 prompt 写入。这里的决策卡用于任务补答或选择，工具权限卡走标准 `session/request_permission`。[决策模板](https://gitlab.bj.sensetime.com/sensecode/raccoon-lab/-/blob/9d2996f5d1ce8fa296c977a6b671220e95a2bb4a/apps/office-desktop/runtime/shared/agent/decisions/decisionActions.ts#L88) · [计划与决策按钮](https://gitlab.bj.sensetime.com/sensecode/raccoon-lab/-/blob/9d2996f5d1ce8fa296c977a6b671220e95a2bb4a/apps/office-desktop/app/local-agent/conversation/actions.ts#L88)
- **处理与验收**　分别保留用户自由输入、手动所选动作、计时器采用默认项三种来源。用户填写的原文应可回放，按钮操作可显示语义明确的短标签；自动超时应显示为系统行为。用普通会话和委派子会话各走一遍，检查恢复后决定仅生效一次。

## 5. 循环纠偏、续写和工具恢复提示

- **现状**　预算收尾、计划纠偏、无进展、输出截断续写、部分流式或工具调用修复会将提示加入长期消息列表，随后以 `user/message`、`source=runtime` 写入。重新打开用过工具的会话时，也可能写入 “The session was restored. Earlier tool_ref values have expired…” 的 `tool_context`。物理样本确认了预算收尾、截断续写和工具恢复三类。普通 ACP 回放通常跳过这类 runtime 消息，模型恢复会读取有效历史。[循环注入点](../box_agent/kernel/loop.py) · [消息注入](../box_agent/injections.py) · [工具恢复提示](../box_agent/agent.py) · [Session Log](../box_agent/session_log.py)
- **处理与验收**　逐类区分仅当前请求需要的指导和重启仍需执行的约束。后者保留重试次数、截断位置、工具引用失效等必要事实，再按需生成文字。覆盖截断发生后重启、预算即将用尽及工具引用失效，确保有界重试、回答拼接和工具重新发现仍然生效。

## 排查边界

`request/header` 保存系统提示和工具定义，压缩记录可保存摘要模板，工具调用被中断后还可能生成表示结果未知的 `tool/result`。它们分别用于请求诊断、上下文恢复和补齐工具调用。检查固定文字时要先核对事件类型、来源和用途，不能按字符串批量删除历史记录。[请求记录](../box_agent/kernel/loop.py) · [压缩投影](../box_agent/kernel/context_engine.py) · [中断恢复](../box_agent/session_log.py)
