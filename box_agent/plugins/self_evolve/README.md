# Box-Agent 自进化插件

插件从主会话工具报错学习，在实际使用 Skill 后召回关联的历史操作经验。长期 Fact 和 Observation 保存在 MemSense，会话内召回状态及请求投递以 Session Log 为准。
服务端接口见 [MemSense 接口需求](MEMSENSE_API_REQUIREMENTS.md)。

在仓库根目录运行 `uv run python -m pytest -q box_agent/plugins/self_evolve/tests` 可验证插件。

## 运行时接入

插件通过 SESSION 和 RUN 扩展点绑定原生 Agent。操作经验随实际读取的 Skill 正文末页进入同一条工具消息，计入请求预算和普通压缩。Session Log 记录召回与实际主模型投递。

```python
from box_agent.agent_session import AgentSession
from box_agent.plugins.self_evolve import create_runtime

config.agent.enable_memory = True
config.plugins["self_evolve"] = {"enabled": True, "mode": "assist"}
runtime = create_runtime()
session = await AgentSession.open(config=config, runtime=runtime, options=options, host=host)
# 使用 session.agent.add_user_message(...) / session.run_events()
# 关闭顺序：session.aclose()，runtime.aclose()。
```

图片编辑适配继续独立于经验模式和学习开关生效：非 /images/gen 端点的 multipart 编辑请求携带 model，
/images/gen 保留原表单格式；工具权限、尺寸处理、输出与水印仍复用内置图片工具。

## CLI 使用

插件 CLI 使用 `profile="python"` 的原生会话，默认加载系统提示词和工具，直接运行传入的用户任务。
模型、工具、Skill、权限、步数和上下文配置从配置文件继承。
入口显式启用 Python 执行沙箱，并复用普通 CLI 的 `resolve_cli_shell_python()` 绑定 shell Python；
第三方 Skill 获得 `BOX_AGENT_PYTHON` 和 `BOX_AGENT_PYTHON3`，会话提供 `execute_code` 工具。

```sh
uv run python -m box_agent.plugins.self_evolve '当前任务' --config /absolute/config.yaml --mode assist
```

记录执行轨迹并关闭学习：

```sh
uv run python -m box_agent.plugins.self_evolve \
  --config /absolute/config.yaml \
  --workspace /absolute/workspace \
  --base-url http://your-memsense \
  --tenant RSI --user user-001 \
  --mode assist --no-learn \
  --record-dir /absolute/trajectory --state-dir /absolute/experience-state \
  --session-id session-001 --json -- '用户任务'
```

`--no-learn` 保留召回和注入，禁用当前调用的自进化学习，并关闭普通记忆自动提取、维护和推广。
CLI 中配置 `plugins.self_evolve.learn: false` 具有相同效果。
SDK 的 `create_runtime(learn=False)` 禁止插件学习，不受配置中 `learn: true` 影响。
CLI 自动开启插件所需的记忆总开关。
`--headers-env` 可指定保存 MemSense 请求头的环境变量名称；不在命令行传递凭据正文。

`--record-dir` 保存完整主/子 Session Log、模型 trace、事件、provider HTTP 调试、插件诊断、
原生执行日志、初始/系统提示词和 `cli-summary.json`。模型 trace 记录主模型、子代理和学习用量；
摘要的 steps/tool_calls 仅计主循环，elapsed_seconds 包含资源关闭。
未指定 `--record-dir` 时使用默认 Session Log 和 trace 配置。
记录路径只决定数据落盘位置，不改变工具权限。日志包含任务内容，不提交到 Git。

可用 `--resume --session-id <会话ID>` 向已有会话追加新的用户消息，必须使用该会话的 `--record-dir` 和工作目录。
插件通过原生 Session Log 恢复，保留已有消息、Skill 状态与产物，trace 和事件继续追加。初始任务和基础系统提示词文件保持首轮记录。
`cli-summary.json` 表示最近一次调用，完整多轮用量应以 trace 为准。

`--auto-select-first`：收到成功的结构化 `request_user_decision` 后，
以“选择第一项：<选项标签>”回复并继续同一会话，不追加其他任务提示或设置续跑轮数上限。
原始问题、选项与回复保存到 `user-interactions.jsonl`，每轮边界保存到 `turns.jsonl`。
缺少事实的 `request_user_input` 保留 `pending_input` 并返回 `runStatus=awaiting_input`；
可通过 `--resume` 传入真实答复。未启用自动选择时，结构化决策也等待用户答复。
`--memory-dir` 指定普通记忆目录，自进化远端 scope 由 tenant/user 决定。
摘要的 `remote_calls` 记录远端请求次数。

退出码：正常 `end_turn` 为 0；原生步骤等边界或等待用户导致未完成为 2；错误为 1；键盘中断为 130。
错误和资源关闭失败会写入摘要；`completed` 仅表示会话正常结束，不代表产物质量。`--json` 在输出末尾打印摘要。

`observe` 只学习，`shadow` 学习并筛选但不注入，`assist` 学习并注入。
学习开关独立于模式：`observe --no-learn` 关闭学习和召回，`assist --no-learn` 仅召回和注入。

## 配置

```yaml
plugins:
  self_evolve:
    enabled: true
    learn: true
    enable_operation_experience_recall: true
    mode: assist
    storage: memsense
    base_url: "https://your-trusted-gateway.example"
    headers_env: BOX_AGENT_SELF_EVOLVE_HEADERS
    state_dir: "/absolute/user-state-root"
    remote_timeout_seconds: 30
    remote_retries: 2
    model_timeout_seconds: 180
    query_timeout_ms: 30000
    shutdown_timeout_seconds: 20
    max_extraction_input_chars: 512000
```

`enable_operation_experience_recall` 控制 Skill 召回。用户级和轮次级工作记忆已停用，包括召回、整理、恢复和注入。旧版分类开关、查询改写、候选数、页数和工作记忆预算配置仍可读取，已退出实际请求路径。
`query_timeout_ms` 限制一次 Skill 全量分页以及修订、Fact 的核验。学习辅助调用同时受模型声明的上下文窗口和 `max_extraction_input_chars` 约束。

服务地址依次读取插件 `base_url`、`BOX_AGENT_SELF_EVOLVE_URL` 和 `agent.memory_external.base_url`。复用普通记忆地址时可继承其请求头。由 `headers_env` 指定的环境变量可提供覆盖值。
接口前缀是 `/v1/memory/experience`，支持在服务地址中直接包含该前缀。scope 由可信 SessionOptions 或 Agent 配置中的 tenant 和 user 决定。同一用户跨工作区共享长期记录和学习 journal。

## 从工具报错学习

1. 主会话每个 QA 闭合后，从原始 Session Log 匹配 `tool/call` 和 `tool/result`，按调用 ID 去重。`data.result.success` 为 `false` 的明确回执进入失败判定。缺少明确回执或因中断产生的结果未知单独记录。
2. 同一模型回复的工具调用组成一轮。每个报错轮独立提取同一 QA 内的前一工具轮、报错轮和最多五个后继工具轮。同轮多个失败共用窗口，窗口可以重叠。无失败 QA 直接完成学习任务。
3. Fact 提取读取窗口内的工具名、参数、原始回执 `data.result`、错误和证据编号。每条 Fact 的 `evidence_ids` 对应自己的失败调用。同一轮的其他失败、错误中提到的依赖和之后的补读可以作为事实描述。模型侧页尾建议不进入提取窗口。
4. 在线与归档使用同一归属规则。失败的 `get_skill` 或 `skill_view` 指向可识别的 Skill，或命令实际调用了已知 Skill 目录的脚本时，该 Skill 是直接归属。无法唯一确定时，取同一主会话在调用发起前最近一次成功读取的规范名称。分页和具名复用回执都算读取。宿主选中、列举、失败及显式暂缓都不会推进最近读取。此前没有成功读取就保留无归属的 Fact。
5. 一条 Fact 引用多个失败时，先检查这些调用是否唯一指向同一个 Skill。如果直接目标有歧义或没有直接目标，以最早被引用的失败发起时间取最近读取。新 Fact 的首个实体是归属 Skill，之后可跟工具、格式等普通实体。无归属的 Fact 使用空实体列表。学习快照和 MemSense 共用原有的 `source_refs`。核对归属时，用 `source_qa_id` 找到原 QA，用 `evidence_id` 区分重叠的窗口，再用 `call_id` 和 `event_seqs` 定位原始调用与回执。按同一规则可复算判定依据、失败调用序号及所用的最近读取回执序号。
6. 同一个 QA 的新 Facts 按 Skill 归属分组，无归属的单独成组。不同组可并发整理，同一组按提取顺序每次最多处理 8 条。每批重新读取该组全部有效的 Observation 及其支撑 Facts，上一批写入的经验可供下一批更新。完整输入超过模型预算时，该批保留待重试。同一 Skill、同一操作的 Facts 可以跨 QA 支撑同一经验。`create`、`update`、`merge`、`disable` 都校验来源和目标归属。新 Observation 的 `entities` 只存该 Skill 名，或在无归属时为空。`scenario` 用“在……时，”写出调用前的适用条件，`content` 写应核对、准备或满足的条件，`rationale` 记录失败、调整和验证范围。没有增量时返回 `{"operations":[]}`。

## Skill 召回与投递

成功执行 `get_skill` 或 `skill_view` 时，每次读取记录一次召回。宿主显式选中的 Skill 正文出现在实际请求里也会触发。插件按规范名称匹配 Observation 的 `entities`，读完召回分页，核验活动修订、支撑 Fact、撤回和遗忘状态。

`assist` 只在这次实际返回全文或最后一页正文时追加 `## 操作经验`。在当前 Skill 的可投递集合内，先按不同支撑 Fact 的数量降序，再按 `observation_id` 升序。每条直接拼接已保存的 `scenario` 和 `content`。从分隔换行起，标题、列表符、正文和换行共用 2000 个 Unicode 字符。下一条放不下即停止，首条放不下就省略整个小节。

中间页、具名复用回执和宿主正文只触发召回。列举、失败和 `not_needed_reason` 暂缓不附加经验。`shadow` 只记录命中，`assist --no-learn` 仍照常召回与投递。经验参与普通压缩。恢复时只重建通过原生校验的正文，压缩后再次实际读到末页会按当时的候选重排。

`experience/skill_recall` 记录全部命中。`experience/operation_context` 关联主请求里的 `role=tool` 消息、原 `tool_call_id`、Skill、页范围及实际投递的 Observation ID 和修订。旧记录直接使用新排序。历史多归属记录继续按原有标签召回，获得新的单一归属需要从原始轨迹另行提取。

## 直接纠正、撤回和遗忘

运行时 API：

```python
await experience.correct_fact(fact_id, replacement_fact_ids=[saved_replacement_fact_id],
                              reason="extraction_error", identity="stable-correction-id")
# 从原始 QA 重新提取时，复用 Fact 提取提示词和 QA 来源，重新判断 Skill，生成新 Fact ID 并分批保存。
replacement_facts = await experience.reextract_facts(source_qa_id, identity="stable-reextraction-id")
await experience.disable(observation_id, reason, identity="stable-operation-id")
await experience.invalidate(fact_ids, reason, identity="stable-operation-id",
                            replacement_fact_ids=[new_fact_id])
result = await experience.forget(targets, identity="stable-forget-intent")
await experience.recover()  # 原来源可读时恢复任务；运行时也在下一 Run 启动恢复。
```

遗忘 targets 仅接受 `record_type=fact` 或 `observation`，不支持实体目标。
相同实体名称不建立记录间的遗忘依赖；关联清理仍由 Fact 来源、Observation 引用及已知合并/复制关系决定。

失效操作持久化固定 affected ID 集合和 cursor，同 facts/invalidate 只传 scope/cursor/limit
续页。入口先确认替代 Facts 已保存且有效，没有替代时传空数组；旧 Fact 不覆写。
远端把依赖经验改为 pending_review 后，插件停止召回、注入及普通整理，不创建后续复核任务或自动恢复。
后续新事实通过正常流程形成 active 经验。真实旧成功与新场景失败可以共存，不能因新失败撤销真实旧 Fact。
`correct_fact` 不再接收旧版 content/entities 提案；先保存有来源的新事实，再提交 replacement_fact_ids。

遗忘意图先落盘，再建立同用户学习/投递屏障，随后取得跨进程用户锁。插件：

1. 在每次 merge 提交前记录稳定操作身份、读修订、全部来源关联和可能的合并边；
   确认成功后确认边。未确认边仍参与正反向/多跳闭包，所有历史边保留。
2. 枚举当前对象以及按已知明确修订可读的历史，补全关联；已知复制关系可通过
   `store.register_copy(source_id, copy_id)` 登记，不凭共用 Fact 判为语义副本。
3. 扩展被合并 ID、保留 ID 和复制 ID，按最多200个 targets 分批；每批结果通过同接口分页。
   deleted 发现额外记录时继续扩展，直到目标集合稳定，逐批持久化并按 ID 核对不可读。
4. 清理对应 source_refs、提取快照、投递映射、待提交正文、相关回执和缓存；保留无原文来源标识，阻止同源重提取、
   保留证据再整理、换 ID 和重试已撤回的请求。范围外共享 Facts 不自动删除。
5. 分别返回 online/local/anti_relearn/backups 与 limitations。重启先恢复屏障，
   部分失败仍 pending，不把一次在线事务完成描述为所有范围彻底遗忘。

**原始日志与副本：**插件不能安全改写宿主正在使用的 Session Log，没有原文清理扩展 API。
插件可清除派生内容并阻止再次使用原来源，但若涉及原始日志，会保持
`host_session_log_redaction_required`，需要宿主提供经授权的 `source_cleanup(locators)`
回调，并对每个 QA ID 返回明确完成确认。
外部写入/未知副本也无法凭当前服务接口证明完整覆盖；只有有依据的
`coverage_confirmed=True` 可确认此边界。外部备份始终单列 `externally_managed`。
不确认这些条件时不会宣称完整成功，也不会撤销待处理屏障。
