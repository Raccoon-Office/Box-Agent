# Box-Agent 本地自进化插件

每轮对话可以分别选择是否学习、是否使用经验。开启学习后，插件会在主会话的一轮对话结束后，从会话日志中提取工具报错事实（Fact），整理成操作经验（Observation），保存在本地 JSON 中。每个 Skill 独立学习，整理好就保存并更新它的用户副本。原始 `SKILL.md` 保持不变。

经验提取（`experience_extract`）和整合（`experience_consolidate`）沿用本轮主请求的会话 ID。插件把它写入会话日志的 `experience/subjects.request_session_id`，日志自身的 ID 仍用于定位证据。旧记录没有该字段时沿用日志 ID。即使其他会话恢复了队列，或用户手动重新提取，也按原会话发送。每个提取窗口或整合批次按来源问答、调用类型和操作标识生成稳定的 UUIDv5 `turn_id`，同一操作重试时复用。模型调用时缺少会话 ID 只告警并继续请求。第三方端点仍不发送内部请求头，服务端限流规则保持不变。

[通用埋点插件](../analytics/README.md) 默认关闭。单独开启后，学习任务保存有效的 Skill 经验时会向极光发送事件，唯一的业务字段是原始 `session_id`。错误和经验正文留在本地。

| `learn` | `use_experience` | 本轮读取 | 闭合后学习 |
| --- | --- | --- | --- |
| `false` | `false` | 原始 Skill | 跳过 |
| `true` | `false` | 原始 Skill，记录基础版本 | 学习 |
| `false` | `true` | 已发布的用户版 | 跳过 |
| `true` | `true` | 已发布的用户版 | 学习 |

同一租户下，同一用户的经验跨模型、跨会话共享。启用学习或使用经验后，读取或同步 Skill 时直接比较版本号。版本号变了就清空该用户在这个 Skill 下的旧事实、经验和已发布副本。切回旧版也从零开始。每次确定版本时，只保留当前版本的事实、经验和副本，其他版本的残留一并删除；已经加载进会话的内容不受影响。其他 Skill、其他用户和原始对话不受影响。

带独立 Skill 包的专家会话按宿主登记的包目录和顺序单独保存整套会话经验。这样专家包中的同名 Skill 不会覆盖普通会话的建议，也不会被误判为普通 Skill 升级。同一用户使用相同包目录和顺序的会话仍可跨模型复用经验。更换包目录或顺序会使用新的目录，原有记录保留。没有独立包的专家继续使用普通会话的经验。

新旧版本始终按相同规则计算专家目录。启动时不扫描磁盘、不迁移数据库。回退程序后停用的建议，再升级时沿用同一份撤回结果。

如果两次目录读取的时间重叠，不能据此判断版本先后。此时保留已确认版本的经验，等下一次独立读取确认换版或回滚后再清理。

桌面端安装的 Skill 优先使用所属安装包的 `versionId`。本地 Skill 使用 `SKILL.md` 文件头的 `version` 或 `metadata.version`。本地 Skill 暂时缺少版本号时沿用上次确认的版本。一直没有版本号时，按未标版本处理。市场安装位置已确认过 `versionId` 后，即使安装标记暂时消失，也不会用文件头里的版本清理经验。无法确认版本时可先返回原文，标记恢复后重新核对。只改正文、描述或安装路径都不会清空经验。旧任务迟到的学习结果不会写回当前版本。原始对话仍保留在会话历史中。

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

## 学习与失败处理

- 每个状态根下，`tenant/user` 对应独立队列和经验库。会话在开始前登记日志，结束后由后台扫描并入队，前台无需等待扫描。同一模型配置按入队顺序学习。不同身份可并行。子会话和辅助模型请求不产生学习 QA。
- 每轮按实际使用的服务地址、提供方、模型与自动路由候选模型生成标识，日志和队列中只记录该标识，不写入地址或凭据。只允许匹配的后台服务提取或重新提取原始报错。切换服务后，尚未开始的任务等待匹配的服务恢复，不影响当前服务处理自己的任务。已发布的建议仍可跨模型读取。
- 旧队列中缺少模型标识的待学习任务保留在本地，不自动提交给任何服务。自定义 SDK 模型应提供稳定的 `api_base` 和 `model`，并在后台任务完成前保持绑定不变。无法识别地址或地址含用户信息、查询参数、片段时只允许本次后台任务处理，重启后不会交给其他实例。
- 按调用 ID 配对原始工具调用与回执。同一模型步骤内有明确 `success=false` 时产生一个窗口，包含前一工具步骤、全部失败步骤内容以及后续最多五个工具步骤。每条 Fact 保存所在 QA、报错步骤和实际失败调用的来源。无报错的 QA 直接完成。
- 由报错步骤开始前最近一次成功的 `get_skill` 或 `skill_view` 确定归属。同一步内刚读到的 Skill 从下一步开始生效。读取回执中的 `base_revision` 固定当时的版本号，`base_generation` 记录该 Skill 切换版本的次数。读取开始时如果还没发生最近一次换版，即使签发回执时又回到了同一版本，也不会把这次读取归入新的代次。保存时还会在锁内核对版本代次。无归属记录单独归档，只有名称的历史证据可按名称保存。
- 同一次 ACP 请求内的自动续轮可以补充报错后的恢复证据。请求结束后再入队，使用不同模型服务的片段分开处理。
- 同一轮按 Skill 分开提取报错、整理、保存和发布。最多 4 个 Skill 并行。同一 Skill 按版本分组，每批最多整理 8 条新事实和 10 条已有经验。后续批次可以读取前一批的结果。
- 每条经验只关联本批实际支持它的报错事实。模型用临时编号 `fact_refs` 指明来源，程序校验后换成真实的事实编号。已有经验保留历史依据，建议没变也可以追加新依据。正文和依据都没变时沿用原修订。
- 合并旧经验时，模型通过 `retired` 指明每条旧经验合并到哪一条，单独停用的填 `null`。保留的经验继承所有被合并条目的历史依据。来源不明或相互矛盾时整批不写入，保留上一次发布的版本。
- 每个 Skill 整理成功就保存自己的 JSON 并立即发布。学习请求只发一次。模型超时、返回无效内容或经验写入失败时，跳过本次更新，保留已成功的结果，继续处理后面的任务。前台对话和工具调用沿用原有的重试设置。
- 后台在发出请求前记录本轮学习已开始。程序中途退出后，已开始的学习不再重发，可能少学一次。旧版队列的失败重试和未完成写入也不自动重放。排队中尚未开始的任务仍可处理。

## 文件与同步

显式配置 `state_dir` 时，插件使用其下的身份子目录。默认使用 `agent.memory_dir` 对应该身份的 `self_evolve/` 子目录。有独立 Skill 包的专家会话在此基础上进入 `experts/<包目录列表完整摘要>/`。专用 CLI 的 `--json` 摘要中 `experience_dir` 给出实际路径。

| 相对路径 | 内容 |
| --- | --- |
| `records/skills/<skill>.json` | 当前版本号、已确认的市场安装位置摘要、版本确认时间、最近的重置时间、该版本的事实、经验修订和支撑事实编号。 |
| `records/skills/<skill>.lock` | 第 0 字节是跨进程锁（各平台都无限等待；Windows 轮询 `LK_NBLCK`，释放前显式解锁）。现有的跨进程锁也保存同版副本的最近确认时间及发布时的版本代次。本地 Skill 读取同版副本无需打开经验 JSON。市场 Skill 还需记录安装位置摘要。 |
| `records/unassigned.json` | 没有 Skill 归属的 Fact 和 Observation。 |
| `local-learning.sqlite3` | 队列、来源游标、学习状态、纠正和停用记录。 |
| `skill-documents/<skill>/<来源目录完整摘要>/v-<版本号>/SKILL.md` | 已发布过经验的用户文档。编码后的目录名超过 255 个字符时沿用 `h-<完整摘要>`。Windows 读写经验记录和副本时使用扩展路径，支持本地盘和网络共享。磁盘上的目录和文件名保持不变。写入因路径过长失败时，`self_evolve.degraded` 事件的 `reason` 为 `path_too_long`。脚本、资源、元数据及权限仍使用当前加载器选中的原始来源。 |

发布和读取都复用原生加载器校验过的正文，用户副本只提供经验区块。经验模块不会再次打开插件安装路径。普通分页的 `revision` 只用于确认展示的文本是否一致，不参与经验清空。

读取 Skill 时，原文校验和用户副本读取共用一次超时预算。原文校验成功后，如果副本读取超时或已有读取还没结束，本次返回原文，保留能确认的 `base_revision`。无法读取市场安装标记时，不会把文件头里的版本当成市场版本。版本代次无法确认时，回执的 `base_generation` 为空。相关报错会在本地学习记录中标明 `unconfirmed_version`，跳过本次提取和上报。后续读取可以重新加载经验。原文校验失败时，仍返回原有错误。

学习和发布都在后台进行。`use_experience=true` 时，新经验发布后，当前会话和其他已打开的会话下次读取该 Skill 时即可使用。学习尚未完成时继续读取已发布的版本。后续对话、切换开关和 ACP 的 `session/close` 都无需等待。

开启学习和后台定期检查时（默认每 24 小时，可用 `skill_sync_interval_seconds` 调整），插件刷新独立的 Skill 目录并核对版本。即使前台没有读取新版，只要同步时观察到了换版，也会清空旧经验。切换版本前会核对记录和同版副本的最近确认时间。只有在上次确认结束后才开始的读取可以清理其他版本。同步只根据已保存的 JSON 更新用户副本，不调用模型。技能市场的安装标记只在自进化流程读取，普通目录扫描和标准插件加载不会为此打开安装标记。如果在正文校验和读取安装标记之间发生升级，无法确认两者来自同一版本时，本次只返回原文，不标注经验版本，也不切换或清理已存经验。

后台任务由进程级插件管理。ACP 服务或应用持有的 `PluginRuntime` 退出时，按 `shutdown_timeout_seconds` 限时收尾，超时中断的学习不重试。Python SDK 默认会话关闭后，已入队的任务可在当前事件循环中继续运行。需要在退出前等待收尾的 SDK 宿主可以显式传入共享的 `runtime`，在应用退出时调用 `await runtime.aclose()`。Box-Agent 会为后台学习单独创建并关闭原生模型连接。自定义 SDK 模型由宿主管理，需在后台任务结束前保持可用。插件只调用一次自定义模型，模型内部的网络重试由宿主控制。

手动纠正事实或停用经验时，直接按已保存的记录更新现有副本。即使市场安装标记暂时缺失，也能撤回失效建议。撤回操作不会切换 Skill 版本或创建新副本。

候选须属于同一 Skill 名称与版本号，处于活动状态，其全部支撑 Fact 有效且归属一致。

每个 Skill 最多保存 10 条经验，旧修订和停用记录也计入上限。相同建议合并依据，优先保留有更多独立报错步骤支持的建议。同一轮的同一步只算一次，同分按 `observation_id` 升序排列。旧文件在下次同步或写入时按这套规则缩减，超过上限的建议和仅供它们使用的依据会被移除。撤回后不会恢复排在第 11 位的建议。

每条的场景和建议合为一行，最多 100 个字符。过长的历史报错说明只留在本地。整个展示区块最多 800 个字符，包含标题、提示、列表符号、换行和区块标记。空间不足时跳过整条，继续尝试后面的建议。只读会话读取旧副本也遵守这些限制。

## 纠正与停用

仅开启 `use_experience` 时，日常读取无需创建学习队列。显式停用或纠正时按需打开本地存储，不启动学习或调用模型。重新提取需要开启学习，并使用与原对话匹配的模型配置。

通过 `session.plugin_session.activation.registry.require(ExperienceRuntime)` 获取 `box_agent.plugins.self_evolve.runtime.ExperienceRuntime`。可从经验目录下 `records/skills/<skill>.json` 的 `facts` 或 `observations` 中查找对应的键。没有归属的记录在 `records/unassigned.json` 中。

- `disable()` 停用指定经验。下次读取 Skill 时不再展示这条建议。
- `correct_fact()` 和 `invalidate()` 将错误事实标为失效，让依赖它的有效经验进入 `pending_review`。其他经验仍可使用未失效的证据。
- `reextract_facts()` 可以从原始对话轮次提取有独立 ID 的替代事实。

关闭学习或关闭经验读取也不会清空已有记录。

## 轨迹与迁移

`--record-dir` 保存主、子会话日志、模型 trace、事件、provider 调试与 `cli-summary.json`。`--resume --session-id <ID>` 使用相同记录目录和工作目录续聊。`--auto-select-first` 可在收到结构化选择时自动选择第一项，缺少事实时仍等待用户输入。退出码为 0（正常结束）、2（等待输入或未完成）、1（错误）或 130（中断）。

旧配置中的 `mode`、召回相关设置及自进化专用 MemSense 配置需移除。旧 CLI 参数 `--mode assist --no-learn` 改为 `--no-learn --use-experience`，移除 `--base-url` 和 `--headers-env`。SDK 将 `learn` 传给 `run_qa()` 或写入配置。新队列从本地后端标记的 QA 开始，旧服务数据与远端写入 journal 保留为历史。`bench005` 中直接调用 MemSense 的脚本需要单独适配。

在仓库根目录运行 `uv run python -m pytest -q tests/test_self_evolve_*.py` 验证插件和宿主入口。
