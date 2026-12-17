# Box-Agent 本地自进化插件

每轮对话可以分别选择是否学习、是否使用经验。开启学习后，插件会在主会话的一轮对话结束后，从会话日志中提取工具报错事实（Fact），整理成操作经验（Observation），保存在本地 JSON 中。每轮学习完成后，插件立即更新相关 Skill 的用户副本，原始 `SKILL.md` 保持不变。

| `learn` | `use_experience` | 本轮读取 | 闭合后学习 |
| --- | --- | --- | --- |
| `false` | `false` | 原始 Skill | 跳过 |
| `true` | `false` | 原始 Skill，记录基础版本 | 学习 |
| `false` | `true` | 已发布的用户版 | 跳过 |
| `true` | `true` | 已发布的用户版 | 学习 |

同一租户下，同一用户的经验跨模型、跨会话共享。经验按 Skill 名称和正文版本匹配，正文更新后不会沿用旧版经验。用户副本按来源目录分别保存，缺少匹配的可读副本时使用原始 Skill。开关只影响这轮新读取的内容，已经发给模型的消息保留在会话历史中。

## 普通 CLI、Python SDK 和 ACP

三种入口都从 Box-Agent 主配置 `config.yaml` 的顶层 `plugins` 读取默认值。已有 `plugins` 时合并下列字段。

```yaml
plugins:
  self_evolve:
    learn: true
    use_experience: false
```

两个字段分别按本轮显式参数、同名配置、旧字段 `enabled`、`false` 的顺序取值。显式 `false` 优先于 `enabled: true`。未配置时两个开关都关闭，普通记忆的配置与它们独立。

普通 CLI 支持交互、单次任务和恢复会话。命令行参数仅作用于本次启动，`config --set` 保存默认值。

```sh
box-agent config --get plugins.self_evolve --json
box-agent config --set plugins.self_evolve.learn true
box-agent --learn --no-use-experience
box-agent --no-learn --use-experience --task '用户任务' --json
```

普通 CLI 在 `--task --json` 摘要的 `self_evolve` 下返回两个开关。ACP 的 `initialize` 返回能力及默认值，`session/prompt` 的 `_meta.selfEvolve` 可用 `learn` 和 `useExperience` 逐轮覆盖，详见 [ACP 对接说明](../../../docs/integration/acp-sdk-0.12.md#skill-自进化开关)。

### 专用 CLI

```sh
uv run python -m box_agent.plugins.self_evolve \
  --config /absolute/config.yaml --workspace /absolute/workspace \
  --tenant RSI --user user-001 --state-dir /absolute/experience-state \
  --learn --no-use-experience \
  --record-dir /absolute/trajectory --session-id session-001 --json -- '用户任务'
```

专用 CLI 默认两项都开。`--learn` / `--no-learn` 和 `--use-experience` / `--no-use-experience` 分别覆盖配置文件中 `plugins.self_evolve` 下的同名设置。上例使用原始 Skill 积累经验。下一次运行可改用 `--no-learn --use-experience` 读取已发布的经验。模型、权限、步数和上下文设置继承配置文件。CLI 使用原生 Python 会话和执行沙箱，复用普通 CLI 的 shell Python 选择。

### Python SDK

默认的 `AgentSession.open()` 已包含自进化插件。需要自定义学习条件或让多个会话共享后台学习任务时，可用 `create_runtime()` 并将其传给 `AgentSession.open(runtime=...)`，使用结束后关闭该运行时。

使用 `AgentClient.run()` 或 `AgentClient.start()` 时，在 [RunRequest.metadata](../../../docs/design/shared-runtime/SDK.md#skill-自进化开关) 的 `self_evolve` 中传入两个开关。直接消费原生事件流时可用 `run_qa()`。

```python
from box_agent.agent_session import AgentSession
from box_agent.config import Config
from box_agent.plugins.self_evolve import run_qa

config = Config.load()
session = await AgentSession.open(config=config)
try:
    async for event in run_qa(session, "使用原始 Skill 完成任务并学习", learn=True, use_experience=False):
        pass
    async for event in run_qa(session, "使用已发布的经验", learn=False, use_experience=True):
        pass
finally:
    await session.aclose()
```

`run_qa(session, prompt, *, learn=None, use_experience=None, options=None)` 提交用户输入并返回原生事件流，`options` 可传入 `session.build_run_options()` 的结果。调用时固定两项设置，预选 Skill、工具分页读取和闭合后学习沿用同一选择。期间修改内存配置从下一次提交生效，磁盘上的 YAML 需重新加载。既有的 `add_user_message()` 和 `run_events()` 分步调用仍可使用会话默认设置。需要逐轮切换时使用 `run_qa()` 或 `AgentClient`，以便在添加用户消息前完成切换。

SDK 优先使用宿主提供的 Session Log，开启学习且宿主省略日志时使用该身份状态目录中的原生 Session Log。关闭学习的 QA 仍可由宿主记录，之后开启学习时会跳过这些 QA。普通记忆后端由 `agent` 自身配置控制。

## 学习与恢复

- 每个状态根下，`tenant/user` 对应独立队列和经验库。会话在开始前登记日志，结束后由后台扫描并入队，前台无需等待扫描。同一模型配置按入队顺序学习。不同身份可并行。子会话和辅助模型请求不产生学习 QA。
- 每轮按实际使用的服务地址、提供方、模型与自动路由候选模型生成标识，日志和队列中只记录该标识，不写入地址或凭据。只允许匹配的后台服务提取或重新提取原始报错。切换服务后，原任务等待匹配的服务恢复，不影响当前服务处理自己的任务。已经整理并保存写入决定的任务可直接完成本地写入。已发布的建议仍可跨模型读取。
- 旧队列中缺少模型标识的待学习任务保留在本地，不自动提交给任何服务。自定义 SDK 模型应提供稳定的 `api_base` 和 `model`，并在后台任务完成前保持绑定不变。无法识别地址或地址含用户信息、查询参数、片段时只允许本次后台任务处理，重启后不会交给其他实例。
- 按调用 ID 配对原始工具调用与回执。同一模型步骤内有明确 `success=false` 时产生一个窗口，包含前一工具步骤、全部失败步骤内容以及后续最多五个工具步骤。每条 Fact 保存所在 QA、报错步骤和实际失败调用的来源。无报错的 QA 直接完成。
- 由报错步骤开始前最近一次成功的 `get_skill` 或 `skill_view` 确定归属。同一步内刚读到的 Skill 从下一步开始生效。读取回执中的 `base_revision` 固定当时的正文版本。无归属记录单独归档，只有名称的历史证据可按名称保存。
- 同一 QA 的 Fact 按 Skill 名称与正文版本分组。同组每批最多 8 条，不同组最多 4 组并行。同组后续批次可以读取前一批的整理结果。
- 每条经验只关联本批实际支持它的报错事实。模型用临时编号 `fact_refs` 指明来源，程序校验后换成真实的事实编号。已有经验保留历史依据，建议没变也可以追加新依据。正文和依据都没变时沿用原修订。
- 合并旧经验时，模型通过 `retired` 指明每条旧经验合并到哪一条，单独停用的填 `null`。保留的经验继承所有被合并条目的历史依据。来源不明或相互矛盾时整批不写入，保留上一次发布的版本。
- 所有组完成模型整理后，先保存本轮写入决定，再原子替换各 Skill 的 JSON。重启时恢复已登记日志中漏入队的 QA 和未完成写入。单个 QA 可重试错误最多尝试 3 次，持续失败会记录 QA ID 和错误并继续处理下一条。已准备好的多文件提交如遇磁盘 I/O 故障，会保留队首断点，在下次唤醒或启动时补齐。

## 文件与同步

显式配置 `state_dir` 时，插件使用其下的身份子目录。默认使用 `agent.memory_dir` 对应该身份的 `self_evolve/` 子目录。专用 CLI 的 `--json` 摘要中 `experience_dir` 给出实际路径。

| 相对路径 | 内容 |
| --- | --- |
| `records/skills/<skill>.json` | 该 Skill 所有版本的 Fact，按 ID 索引的 Observation 修订列表，以及真实支撑 `fact_ids`。 |
| `records/unassigned.json` | 没有 Skill 归属的 Fact 和 Observation。 |
| `local-learning.sqlite3` | 队列、来源游标、中途提取或写入断点、关联与遗忘状态。 |
| `skill-documents/<skill>/<来源目录标识>/<正文版本>/SKILL.md` | 已发布过经验的用户文档。脚本、资源、元数据及权限仍使用当前加载器选中的原始来源。 |

正文版本取 YAML 头之后、路径展开之前的 Markdown，统一换行并按 Skill 解析规则处理首尾空白，排除插件生成的经验区块，再计算 SHA-256。发布和读取都复用原生加载器校验过的正文，用户副本只提供经验区块。经验模块不会再次打开插件安装路径。普通分页与复用回执的 `revision` 仍标识实际展示的完整文本。

读取 Skill 时，原文校验和用户副本读取共用一次超时预算。原文校验成功后，如果副本读取超时或已有读取还没结束，本次返回原文，保留 `base_revision`。后续读取可以重新加载经验。原文校验失败时，仍返回原有错误。

学习和发布都在后台进行。`use_experience=true` 时，新经验发布后，当前会话和其他已打开的会话下次读取该 Skill 时即可使用。学习尚未完成时继续读取已发布的版本。后续对话、切换开关和 ACP 的 `session/close` 都无需等待。

开启学习、后台定期检查（默认每 24 小时，可用 `skill_sync_interval_seconds` 调整）以及停止学习或关闭会话后队列处理完毕时，插件还会核对所有副本，补发之前未能写入的经验。发布失败不会重复调用模型学习。

后台任务由进程级插件管理。ACP 服务或应用持有的 `PluginRuntime` 退出时，按 `shutdown_timeout_seconds` 限时收尾，未完成的任务在该用户下次开启学习时恢复。Python SDK 默认会话关闭后，已入队的任务可在当前事件循环中继续运行。需要在退出前等待收尾的 SDK 宿主可以显式传入共享的 `runtime`，在应用退出时调用 `await runtime.aclose()`。Box-Agent 会为后台学习单独创建并关闭原生模型连接。自定义 SDK 模型由宿主管理，需在后台任务结束前保持可用。

候选须属于同一 Skill 名称与正文版本，处于活动状态，其全部支撑 Fact 有效且归属一致。

展示时，文字相同的建议合并计算依据。每个 `(source_qa_id, 报错步骤)` 只计一次，按独立报错步骤数从多到少排列，同分按 `observation_id` 升序排列。

每个 Skill 最多展示 10 条。每条的场景和建议合写为一行，最多 100 个字符。整个经验区块最多 800 个字符，包含标题、提示、列表符号、换行和区块标记。超长或剩余空间不足时跳过整条，继续尝试后面的建议。撤回或失效后由后续建议递补。只读会话读取旧副本也遵守这些限制。展示上限不删除 JSON 中的历史记录。

## 纠正与遗忘

仅开启 `use_experience` 时，日常读取无需创建学习队列。显式停用、纠正或遗忘时按需打开本地存储，不启动学习或调用模型。重新提取需要开启学习，并使用与原对话匹配的模型配置。

通过 `session.plugin_session.activation.registry.require(ExperienceRuntime)` 获取 `box_agent.plugins.self_evolve.runtime.ExperienceRuntime`。`reextract_facts()` 可以从原始 QA 提取有独立 ID 的替代事实。`correct_fact()` 和 `invalidate()` 将错误 Fact 标为失效并让依赖经验进入 `pending_review`。`disable()` 停用指定 Observation。`forget()` 接受明确的 Fact 或 Observation ID，处理关联的历史修订、断点以及已发布的用户文档。宿主管理的原始日志清理通过 `source_cleanup` 确认，外部副本覆盖通过 `coverage_confirmed` 表达。返回的限制和状态指明剩余范围。

目前只有 Python SDK 提供遗忘入口。关闭学习或关闭经验读取都会保留已有记录。在该用户已开启至少一个开关的会话里，从经验目录下 `records/skills/<skill>.json` 的 `facts` 或 `observations` 中查找对应的键。没有归属的记录在 `records/unassigned.json` 中。下面的例子假设已选好 `fact_id`，并为本次请求生成了唯一的 `request_id`。

```python
from box_agent.plugins.self_evolve.runtime import ExperienceRuntime

runtime = session.plugin_session.activation.registry.require(ExperienceRuntime)
receipt = await runtime.forget(
    [{"record_type": "fact", "record_id": fact_id}],
    identity=request_id,
)
```

遗忘一条事实会撤下依赖它的经验，并阻止从原始对话轮次重新提取事实。共用的其他证据仍可支持独立经验。要直接遗忘一条经验，使用 `{"record_type": "observation", "record_id": observation_id}`。

重试时沿用原请求编号和目标。返回 `local="derived_cleaned_raw_source_pending"` 表示本地派生记录已清理，原始对话仍需宿主处理。宿主通过 `source_cleanup` 按轮次确认原始日志已清理，并在核实外部副本后传入 `coverage_confirmed=True`。两项未全部确认时，`status` 仍为 `pending`，具体缺项见 `limitations`。

## 轨迹与迁移

`--record-dir` 保存主、子会话日志、模型 trace、事件、provider 调试与 `cli-summary.json`。`--resume --session-id <ID>` 使用相同记录目录和工作目录续聊。`--auto-select-first` 可在收到结构化选择时自动选择第一项，缺少事实时仍等待用户输入。退出码为 0（正常结束）、2（等待输入或未完成）、1（错误）或 130（中断）。

旧配置中的 `mode`、召回相关设置及自进化专用 MemSense 配置需移除。旧 CLI 参数 `--mode assist --no-learn` 改为 `--no-learn --use-experience`，移除 `--base-url` 和 `--headers-env`。SDK 将 `learn` 传给 `run_qa()` 或写入配置。新队列从本地后端标记的 QA 开始，旧服务数据与远端写入 journal 保留为历史。`bench005` 中直接调用 MemSense 的脚本需要单独适配。

在仓库根目录运行 `uv run python -m pytest -q tests/test_self_evolve_*.py` 验证插件和宿主入口。
