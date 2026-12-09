# Box-Agent 本地自进化插件

启用后，主会话每结束一个用户 QA，插件就从 Session Log 提取工具报错 Fact，整理为 Observation，并写入本地 JSON。定时任务把适用于当前正文版本的前 20 条经验写入用户自己的 `SKILL.md`。普通 Skill 工具直接读取该文档。

## 运行

```sh
uv run python -m box_agent.plugins.self_evolve \
  --config /absolute/config.yaml --workspace /absolute/workspace \
  --tenant RSI --user user-001 --state-dir /absolute/experience-state \
  --record-dir /absolute/trajectory --session-id session-001 --json -- '用户任务'
```

专用 CLI 启动即启用插件。模型、权限、步数和上下文设置继承配置文件。CLI 使用原生 Python 会话和执行沙箱，复用普通 CLI 的 shell Python 选择。图片编辑端点适配仍由插件独立装配。

SDK 通过 `create_runtime()` 显式装配插件，配置默认关闭。

```python
from box_agent.agent_session import AgentSession
from box_agent.plugins.self_evolve import create_runtime

config.plugins["self_evolve"] = {
    "enabled": True,
    "state_dir": "/absolute/experience-state",
    "skill_sync_interval_seconds": 86_400,
}
runtime = create_runtime()
session = await AgentSession.open(config=config, options=options, host=host, runtime=runtime)
try:
    session.agent.add_user_message("用户任务")
    async for event in session.run_events():
        pass
finally:
    await session.aclose()
    await runtime.aclose()
```

`enabled` 是经验功能的唯一开关。关闭时会话使用原始 Skill。SDK 优先使用宿主提供的 Session Log，启用插件且宿主省略日志时使用该身份状态目录中的原生 Session Log。普通记忆后端由 `agent` 自身配置控制。

## 学习与恢复

- 每个状态根下，`tenant/user` 对应独立队列和经验库。同一会话按轮次，不同会话按闭合后成功入队的顺序处理。不同身份可并行。子会话和辅助模型请求不产生学习 QA。
- 按调用 ID 配对原始工具调用与回执。同一模型步骤内有明确 `success=false` 时产生一个窗口，包含前一工具步骤、全部失败步骤内容以及后续最多五个工具步骤。每条 Fact 保存所在 QA、报错步骤和实际失败调用的来源。无报错的 QA 直接完成。
- 由报错步骤开始前最近一次成功的 `get_skill` 或 `skill_view` 确定归属。同一步内刚读到的 Skill 从下一步开始生效。读取回执中的 `base_revision` 固定当时的正文版本。无归属记录单独归档，只有名称的历史证据可按名称保存。
- 同一 QA 的 Fact 按 Skill 名称与正文版本分组。同组每批最多 8 条，不同组最多 4 组并行。同组后续批次可以读取前一批的整理结果。新增或改写的 Observation 关联本批 Fact，改写保留原来源，原样保留的条目沿用原修订，遗漏的条目停用。
- 所有组完成模型整理后，先保存本轮写入决定，再原子替换各 Skill 的 JSON。重启时恢复已登记日志中漏入队的 QA 和未完成写入。单个 QA 可重试错误最多尝试 3 次，持续失败会记录 QA ID 和错误并继续处理下一条。已准备好的多文件提交如遇磁盘 I/O 故障，会保留队首断点，在下次唤醒或启动时补齐。

## 文件与同步

显式配置 `state_dir` 时，插件使用其下的身份子目录。默认使用 `agent.memory_dir` 对应该身份的 `self_evolve/` 子目录。专用 CLI 的 `--json` 摘要中 `experience_dir` 给出实际路径。

| 相对路径 | 内容 |
| --- | --- |
| `records/skills/<skill>.json` | 该 Skill 所有版本的 Fact，按 ID 索引的 Observation 修订列表，以及真实支撑 `fact_ids`。 |
| `records/unassigned.json` | 没有 Skill 归属的 Fact 和 Observation。 |
| `local-learning.sqlite3` | 队列、来源游标、中途提取或写入断点、关联与遗忘状态。 |
| `skill-documents/<skill>/<来源目录标识>/<正文版本>/SKILL.md` | 已发布过经验的用户文档。脚本、资源、元数据及权限仍使用当前加载器选中的原始来源。 |

正文版本取 YAML 头之后、路径展开之前的 Markdown，统一换行并按 Skill 解析规则处理首尾空白，排除插件生成的经验区块，再计算 SHA-256。普通分页与复用回执的 `revision` 仍标识实际展示的完整文本。

启用时立即同步一次，之后默认每 24 小时检查一次。可通过 `skill_sync_interval_seconds` 按秒调整间隔。短会话的待发布变更会在下次启用时同步。候选须属于同一 Skill 名称与正文版本，处于活动状态，其全部支撑 Fact 有效且归属一致。

一个独立证据片段是一个 `(source_qa_id, 报错步骤)`。同一步的多个失败调用或多条 Fact 只计一次，不同 QA 的相同步骤分别计数。按片段数降序、同分按 `observation_id` 升序取前 20 条。用户文档的受管区块保留 `## 操作经验`、使用提示及每条的 `scenario` 和 `content`。展示结果相同保留文件修改时间，撤回或失效会触发递补或清除区块。JSON 中保留全部记录。

## 纠正与遗忘

通过 `session.plugin_session.activation.registry.require(ExperienceRuntime)` 获取 `box_agent.plugins.self_evolve.runtime.ExperienceRuntime`。`reextract_facts()` 可以从原始 QA 提取有独立 ID 的替代事实。`correct_fact()` 和 `invalidate()` 将错误 Fact 标为失效并让依赖经验进入 `pending_review`。`disable()` 停用指定 Observation。`forget()` 接受明确的 Fact 或 Observation ID，处理关联的历史修订、断点以及已发布的用户文档。宿主管理的原始日志清理通过 `source_cleanup` 确认，外部副本覆盖通过 `coverage_confirmed` 表达。返回的限制和状态指明剩余范围。

## 轨迹与迁移

`--record-dir` 保存主、子会话日志、模型 trace、事件、provider 调试与 `cli-summary.json`。`--resume --session-id <ID>` 使用相同记录目录和工作目录续聊。`--auto-select-first` 可在收到结构化选择时自动选择第一项，缺少事实时仍等待用户输入。退出码为 0（正常结束）、2（等待输入或未完成）、1（错误）或 130（中断）。

旧配置中的 `mode`、`learn`、召回相关设置及自进化专用 MemSense 配置需移除。CLI 移除 `--mode`、`--no-learn`、`--base-url` 和 `--headers-env`。SDK 使用无 `learn` 参数的 `create_runtime()`。新队列从本地后端标记的 QA 开始，旧服务数据与远端写入 journal 保留为历史。`bench005` 中直接调用 MemSense 或传入 `assist --no-learn` 的脚本需要单独适配。

在仓库根目录运行 `uv run python -m pytest -q box_agent/plugins/self_evolve/tests` 验证插件。
