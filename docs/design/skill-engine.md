# Skill、Tool 与 Context：发现、读取与请求资料

先看 [Tool / Skill 两张组织结构与工作流程图](tool-skill-workflows.md)。图二区分目录发现、模型读取和用户明确选择，再对应到本文的详细实现。

本 PR 将 Skill 统一为可发现、可按需读取的方法资料，并按职责分工：**Skill 管来源、选择与读取事实，Tool 管工具曝光、调用与权限，Context 管主 Agent 下一次模型输入中的正文位置、可见范围和预算，Kernel 管执行顺序与真实历史。** CLI 和 ACP 通过通用检索提供候选 Skill 的名称和简介。模型按需读取正文，用户明确选择的方法也可以直接交给模型。正文在主任务中由 Context 组装，子任务明确委派的方法资料包仍由子任务入口组装，见第 7 节。

本文说明当前源码的实现与兼容边界，不代表已发布或安装的运行时。测试入口列在文末；具体执行结果、目标提交和真实任务验证由本 PR 的最终验证报告分别记录。[Tool 重构文档](tool-refactor/design.md)保留其历史上下文，Skill 的当前行为以本文和源码为准。

## 1. 概念与职责

Skill 正文中的脚本命令由 `SkillLoader` 展开路径。`node`、`python`、`python3` 和
受管的 `"$BOX_AGENT_NODE"` / `"$BOX_AGENT_PYTHON"` 后紧接的现有 `scripts/...`
文件（可带 `./` 或引号）会转换成带 shell 转义的绝对路径，因此命令可在任务目录执行。
`"$env:BOX_AGENT_NODE"` / `"$env:BOX_AGENT_PYTHON"` 使用 PowerShell 字面量转义；
其他上述形式使用 POSIX 转义。解释器变量及后续参数保持不变。缺失脚本、已有绝对路径
和变量形式的脚本参数不在此规则中改写。脚本解析结果必须仍在当前 Skill 目录内；
越界路径、外指或循环符号链接保持原文，也不能经旧的脚本引用规则再次展开。
这不是通用 shell 解析器，也不授予文件执行权限。
PPT 委派状态检查器按命令的 shell 文法匹配上述引用形式：Windows 随包 Git Bash 也使用
POSIX 的单引号拼接，PowerShell 使用双单引号转义。引用、解释器、目录前缀和调用运算符
必须属于同一种文法，不能混配；仍按完整命令及 invocation 精确绑定当前请求，
不解析或执行会话日志中的命令，附加参数或后续命令不能作为同一次调用的证据。
Git Bash 双引号中的普通 Windows 单反斜杠路径也可绑定；双反斜杠、末尾反斜杠或
其他会改变字面量值的引用形式不能作为同一路径的证据。

| 概念 | 当前含义 | 不代表什么 |
| --- | --- | --- |
| 目录 | 已安装 Skill 的名称、简介、来源、可用状态和分页信息 | 模型已经读过正文 |
| 显式选择 | slash、ACP 选择字段或公开宿主 API 提供的 Skill 名称 | 关键词匹配，也不授予工具或文件权限 |
| 读取事实 | 会话中核实过的来源、路径、正文版本、交付范围与顺序 | 该正文仍在下一次模型输入中 |
| 当前可见 | 真实消息或本轮宿主资料投影中保留的同源、同版、完整范围 | 摘要、成功回执或历史 loaded 标志 |
| 正文版本 | 渲染后 Skill 正文的 SHA-256；分页使用 `revision` | `SKILL.md` 原始文件摘要或目录版本 |
| 宿主资料快照 | 原生 Session Log 按内容 hash 保存；第三方 Store 可在既有请求记录中保存有界正文和 hash | 第二套会话日志或新的用户请求 |
| required 依赖 | 采用相关方法步骤前需要读取的方法 | 自动执行、自动安装或新增 `required_tools` |

`SkillLoader` 负责有序来源扫描、格式、目录刷新和可用性。`SkillRuntime.resolve_reference` 校验来源并返回不可变正文快照；`SkillSessionState` 保存选择与读取事实。`SkillRuntime` 不保存 `Message` 列表、请求预算或当前可见范围，也不再提供 `prepare_context`。`resolve_required_skills` 是主入口与子 Agent 共用的递归有效性校验。

| 处理 | 放在哪里 | 这样分工的收益与代价 |
| --- | --- | --- |
| Skill 扫描、来源优先级、禁用和 required 校验、正文版本、选择与读取事实 | Skill Engine | 主任务和 child 共用来源规则；Context 读取前需要向 Skill 取得有效快照。若放入 Context，恢复与独立读取也会依赖模型请求。 |
| 目录名称和简介的生成与插入 | `SkillSelector` 生成候选目录，`SkillRuntime` 按需追加目录消息，兼容路径沿用 system 模板 | 保留发现入口，不等于读过正文；Context 接收包含这部分内容的完整消息并核算总量，不重新生成目录简介。 |
| 正文进入哪个普通消息、当前真实文本覆盖、复用、整组选择与分页预算 | Context Engine 的 `SkillReferenceContext` | 每次按实际输入重新核算，压缩后不会误用“已读”状态；需要读取 Skill 快照并回报交付事实。若留在 Skill，Skill 就必须同时掌握消息和工具开销。 |
| 工具目录、schema、曝光与调用目标、参数校验、权限和执行 | Tool Engine 与原权限入口 | 模型看到的工具与执行时解析的目标保持一致，每次执行仍检查权限；Context 接收完整工具集合。若 Context 自行删 schema 或重绑目标，会产生两套工具决定。 |
| 已准备工具的 schema 开销、资料和临时消息的总输入开销 | Context Engine | 同一次请求统一分配资料预算；预算不足由正文分页或提示处理，不改变工具集合。 |
| 请求与工具调用顺序、真实 assistant/tool 消息、持久记录和 flush | Kernel 经现有 Store 接口执行 | 请求副本与真实历史分开；Context 返回资料投影及关联信息，不能自行补造调用或替换历史。 |

这里的 Context 是输入处理职责，不要求一次搬完所有旧上下文代码。`context_input.py` 的 `DefaultContextEngine` 承接本次请求装配，`skill_context.py` 的 `SkillReferenceContext` 处理 Skill 资料；既有压缩与通用预算 helper 仍按原调用关系工作。

```mermaid
flowchart LR
    S[Skill：有效资料与读取事实] --> C[Context：组织本次模型输入]
    T[Tool：已准备的工具定义] --> C
    H[Kernel：真实历史] --> C
    C --> M[模型]
```

例如，用户选中了一个较长的 `review` Skill：

1. Skill 提供当前有效正文，Tool Engine 准备本次可用工具。
2. Context 发现正文放不下，且本次有允许读取该 Skill 的真实分页工具，便在当前 user 请求副本中放入名称与分页提示，保留工具定义。
3. 模型实际调用 `get_skill` 后，Context 交付预算内的一页，Skill 记录交付事实，Kernel 写入真实调用和 tool 消息。
4. 下一次请求仍由 Context 检查正文是否存在。若正文已被压缩移走，就提示重新读取，不因历史上“已读”而跳过。

宿主代读不补造 assistant tool call、tool response 或用户要求；资料也不会因为被读取而执行其中的脚本。

## 2. 先发现，再读取

CLI 和 ACP 共用 `SkillSelector.render_catalog`。它调用 `SkillLoader.filter_by_query`，按名称、关键词和简介匹配，取可见的前 16 项，再补充一层可见的必需和相关 Skill。启用稳定前缀时，`SkillRuntime.catalog_message` 在候选内容变化时追加目录消息。兼容路径仍使用 system 模板。命中目录不会自动选中 Skill，也不会交付正文或授予权限。

视频、文档、浏览器和路线图任务都走这条路径。多个 Skill 匹配时，尊重用户的明确选择，否则模型根据任务目标和简介判断。旧插件的 `metadata.workflow_entry` 不改变排序，目录也不标记 `workflow_role`。宿主报告视频插件状态，需要安装或修复时提供相应入口。制作步骤、渲染和验收要求随视频 Skill 按需读取。

`list_skills(query="", offset=0, limit=20)` 查询完整本地目录，`limit` 上限为 50。它在完整目录中搜索后分页，不沿用自动推荐候选的 top16 截断。空查询可遍历有效目录；精确查询不可用名称时返回诊断。目录版本覆盖简介、来源、状态等元数据变化，正文变化本身不要求目录版本变化。调用方发现目录版本改变后应从第一页重新读取。

`name` 和 `description` 必须是非空字符串。单个文件格式错误时，Loader 将它标记为不可用并保留诊断，正常 Skill 仍能查询和读取；不把数字等错误字段强转成有效名称。

`list_skills` 不调用远端 SkillHub。`get_skill(skill_name)` 保留旧调用形式与 `skill_view` 执行别名，增加 `offset`、`limit`、`revision`。两者在启用 Skill 的主任务工具集合中直接可见；远端搜索和安装仍通过原 SkillHub 工具及原确认路径。

读取时共用 Loader 的来源优先级、全局禁用、损坏、平台与 required 依赖检查。循环、缺失或不可用的 required 依赖返回诊断，不先交付 parent 正文。主会话返回 required/related 名称，由模型继续读取；不会递归塞入全部依赖正文。脚本、模板及其他资源继续使用原有 `read_file`、执行工具和权限机制。

### 2.1 Desktop-managed builtin Skill sources

桌面宿主通过 Agent 子进程环境 `BOX_AGENT_BUILTIN_SKILLS_DIR` 指定生效的内置
Skill 根目录。`skill_paths.resolve_builtin_skills_dir` 是共享解析入口：未设置时
继续使用 `tools.skills_dir` 和既有开发/包路径查找；独立 runtime 的默认
`skills` 使用 `bin/` 同级的随包资源。设置时要求非空，且在展开 `~` 后为
绝对路径，不会因非法值静默回退。启用 `BOX_AGENT_HOME` 时，除当前运行包的
实际内置 Skill 根目录外，包目录外的来源仍必须在该独立 profile 内；目录
或符号链接解析后逃出 profile 会被拒绝。
宿主不要为这个过程改写共享 `config.yaml`，也不要搬迁或删除旧用户 Skill 目录。

目录中的普通 `_manifest.json` 文件必须显式带 `"desktopManaged": true`，才会
通过 `managed_builtin_skills_dir` 启用额外只读保护；`skills` 列表及路径字段继续
遵循 Loader 的 manifest 格式。关闭 Skills、缺失/损坏/符号链接 manifest 或
用户 Skill 目录本身及其祖先不启用这层保护。未标记的自定义来源保留旧行为，
随包 Skill 的原有保护仍然生效。这个标记是宿主管理约定，不是来源认证机制。

共享 Tool 权限与写入检查保护受管来源，`mv`/`Move-Item` 同时校验源与目标，
两侧的相对路径都按前序 `cd`/`Set-Location` 后可能的工作目录解析，即使目标
是绝对路径也不能跳过源路径检查。Bash 检查是有界命令检查，不是任意程序的
操作系统沙箱。受管来源中的 `SKILL.md`、`references` 和 `workflows` 读取正文
按解析后的真实根目录标为 `instruction_pinned`，不要求目录名含 `skills`；普通
脚本和来源外文件不因此固定。旧来源的路径识别规则保留。

受管宿主的 PPT 图片状态同步脚本通过当前 Loader 的官方或显式 expert 绑定
查找，每次使用前刷新并校验资源位于 Skill 根内；用户来源不能获得这种信任。
旧宿主保留随包脚本路径。

配套 runtime 必须声明 `manifest.json` 的 `builtin_skills_env_version: 1`。
`raccoon-lab` 负责下载、校验、快照发布和向子进程传入目录；此处不实现后台
同步。发布时需分别验证源码、runtime 构建/安装、进程重启和真实新任务，Python
sdist/wheel 或单元测试不能证明已安装客户端生效。回滚需恢复旧 runtime，并让
配套宿主停止依赖新能力、恢复旧来源选择；已有配置和用户文件无需迁移。

回归入口：`tests/test_builtin_skill_read_only.py`、`tests/test_read_file_bytes.py`、
`tests/test_tools.py`、`tests/test_skill_loader.py` 和 `tests/test_isolated_profile.py`。

## 3. 正文进入普通上下文

真实 `get_skill` 的正文保留在对应的 tool 消息中，`ToolResult.model_context` 明确提供模型应看到的有界正文或页面。它不再经由 `skill_result_adapter.py` 升为 system；不再使用的适配器已删除。通用结果存储不能把这份已经分配预算的 Skill 正文再次替换成短预览。

采用 Skill 后，模型应在用户要求和现有权限范围内，遵循适用的方法步骤、必需参考文件与验证。必需步骤受阻时，应使用可用且获准的恢复方式，或明确报告未完成，不能把阻塞步骤改称可选。该通用规则由 `SKILL_USAGE_GUIDANCE` 同时进入目录提示和 `get_skill` 描述；Skill 作者正文仍留在普通资料中，不因此变成 system 指令或授予工具权限。

显式 slash 或宿主选择在 `Agent.add_user_message` 边界解析为确定版本的 Skill 正文。原始 user 消息后紧接一条 `role="user", source="runtime"` 消息；正文带有名称、版本、来源及“方法资料，不是新用户事实或权限”的说明。这条 runtime 消息进入 `Agent.messages`，并在启用 Session Log 时与用户消息一起立即 append/flush，恢复时直接重放相同快照。

已在历史中的同源同版本 runtime 快照可以复用，不在每次模型请求中重复追加正文。Context 直接预算该历史消息；它不是 request-only overlay。CLI、ACP 在新用户轮次更新选择；清除选择不删除已经发生的历史快照。旧公开 `activate_skill_instructions` 和恢复 API 仍可调用，`set_system_prompt` 不承担 Skill 正文拼装。低层直接调用者的请求资料投影兼容路径仍保留。

### 请求级校验与超时降级

默认异步运行入口先收集历史引用、选择和恢复记录中的唯一 Skill 名称，再由共享
Skill 能力层在后台完成来源刷新、required 依赖校验、文件读取及摘要检查。
同一次准备中的历史观察、引用投影和分页可用性判断复用不可变
`SkillReferenceSnapshot`；会话观察、预算和投递提交仍在事件循环执行。
CLI 和 ACP 使用同一实现。同步兼容 API 保留同步语义；自定义 Context 可提供
`abind_history`、`aprepare_request`，Kernel 优先等待这些异步入口。

校验默认等待最多 1 秒，与 [ACP 消息发送时限](../integration/acp-sdk-0.12.md#长驻进程约束)独立。
准备阶段超时且存在已验证的同来源完整快照时，本次请求可继续使用旧版本。
首次校验无快照，或已确认禁用、删除、损坏、依赖失效或来源身份变化时，返回
不可用诊断，不恢复旧正文。原有历史正文仍是历史事实，不因此被删除。
这允许尚未发现的修改或禁用延迟生效；每次后续准备仍重新验证，没有永久 TTL 缓存。
`get_skill` 分页读取不使用超时旧快照，仍拒绝旧 `revision`，并保留原始字节摘要的
读取期间变化检查。重载解析和后验校验可能分别读取文件一次。
恢复校验超时会保留待恢复记录，后续请求重试；重试不覆盖期间新增或明确替换的
宿主引用。严格读取会等旧 worker 结束后重新校验，避免接受调用之前取样的分页版本。

同一个 Loader 只保留一个正在运行的校验 worker；超时或取消等待者不会取消线程，
也不会提前释放来源事务锁。重载先构建完整目录，再一次发布给同步读者；后台
完成后只更新来源缓存，不写入已取消请求的会话记录。下次请求使用刷新结果。

`skill/validation` 记录来源扫描、文件读取、哈希和锁等待的调用次数、累计耗时与
最大单次耗时；`context/prepare` 记录整体准备耗时和超时次数。
`session/fsync` 的 debug 日志仅记录同步 fsync 耗时，持久化行为保持不变。
这些新增日志不记录 Skill 正文、文件路径或凭据。源码测试不代表运行包已更新。

## 4. 预算、整组选择与分页

Context 的预算面向下一次完整模型请求：包括已有消息、工具 schema、当前调用参数、待提交的 tool 消息结构、请求资料及临时多模态内容。`token_limit` 是上游 `derive_context_token_limit` 已扣除最大输出后得到的安全输入额度，Context 不再重复扣除输出；Skill 分配仍保留固定 1024 token 的请求组装余量。Tool Engine 先准备本次 `PreparedTools`，Kernel 将同一对象传给 `DefaultContextEngine.prepare_request`；Context 保留其 definitions、曝光和可调用目标绑定，只计算开销，不重建或删减工具集合。展示 schema 不代表授权，权限仍在每次 Tool 执行时检查。同批多个 Skill 读取共用剩余额度，每次调用按最新消息重新计算，不能各自占满一次总预算。

`reference_cost` 同时考虑字符数与 UTF-8 字节数，避免中文等多字节正文低估成本。资料页的外壳、元信息、短复用回执也计入预算。宿主资料使用 `projection_cost` 比较追加前后的最终 `Message`，计入正文转义、文本块包装及原字符串转为消息块的增量，不只计算原始资料文字。`PreparedContext.input_tokens` 记录请求资料的估算开销；内部 assistant 消息上的 `request_only_input_tokens` 让后续上下文估算扣回这部分非持久输入，避免下一页预算重复计数。

transient 接纳、历史预算预留和最终请求检查共用当前模型的请求计数器，包含消息包装、转义和图片估算，不另用字节除数估算同一份附加正文。`PreparedContext.total_input_tokens` 可选地返回最终检查使用的完整请求成本（含声明的额外预留）；Kernel 优先复用该值，旧 Context 未提供时仍按投影消息估算。

宿主多选先检查整个资料包。预算内的完整资料包可直接交付，即使本次没有读取工具。若全部选中正文不能共同放入请求，只有本次 `PreparedTools` 中存在真实、已曝光且可调用的 `GetSkillTool`，并且其允许范围和 profile 限制支持读取整组选中名称，才**整组改为名称与读取提示，使用 `get_skill` 逐页读取**。同名工具或仅有 schema 不足以证明分页能力；每次真实调用仍走权限检查。不会先固定放入短 Skill，让长 Skill 的后续页持续没有空间。

当前真实 tool 消息中已经完整可见的正文可参与复用，不重复占用宿主投影预算。没有适用的分页 reader，或剩余预算连显式选择的分页提示都放不下时，Context 返回预算型阻断。普通请求复用现有压缩和 Session Log 写入流程，每次压缩后以同一个 `PreparedTools` 重新组装；若完整请求仍超限，则按实际超出量及重新投影的附加成本继续收紧历史预算，每步最多尝试三次压缩。不重放步骤通知、Hook 或 Tool，不截断受保护的用户输入或工具协议组；必须保留的输入无法适配、预算无法再收紧或达到上限时，在 provider 调用前发出预算类 Error/Done。来源、权限等非预算错误不触发这条重试路径。

最终检查还包括普通请求的额外消息和 transient 声明成本；即使没有选中 Skill，也不能发送超过安全输入额度的请求。1024 token 是 Skill 分配的余量，不另作普通请求的硬下限。压缩后的真实历史重新决定正文是否可见，历史“已读”记录不能替代正文。宿主资料只有在 `request/context` 写入并 flush、请求诊断日志写入均成功后，才由 `on_committed` 登记请求交付事实；待恢复资料仍保留，直到有效模型响应触发 `on_response`。压缩、请求记录失败、再次超限或 provider 失败均不能提前消耗待恢复资料。

步骤通知、Hook 和压缩会让出执行权，因此恢复流程也在这些位置重新检查取消。已取消时不再发起后续摘要或任务模型请求，并以取消状态结束；不能把取消误报为预算错误。

分页以零起始行号定位，结果包含 `revision`、`offset`、`end_offset`、`total_lines`、`next_offset`、`has_more` 和 `complete`。页面保持完整行，`complete` 与已核实的可见范围共同计算。剩余预算连下一完整行都放不下时返回明确错误，不交付截断半行、不生成不前进的下一页位置。跨版本分页要求从新版本重新开始。

## 5. 会话事实与当前可见性

Agent 持有一个 `SkillRuntime`，每次 run 借用同一服务。共享 Loader 的不同 Agent 仍各自保存选择和已交付范围。Context 按 run 创建，当前可见范围和剩余预算在每次请求重新计算，不随 Skill 会话事实共享。直接 core 调用没有 Agent 持有者时，默认装配创建本次 Skill 服务；Context 的 `bind_history` 在进入循环、可能发生压缩之前，从传入的真实 tool 消息中核实并回报读取事实。

可见性检查比对名称、来源、路径、版本、行范围与准确正文。摘要和“已读取”回执不算全文可见。压缩移走正文后，保留来源和再读取信息；需要时允许重新调用 `get_skill`，不把过去的完整读取状态当成永久命中。

正文更新、来源变化或禁用后，历史消息仍作为历史事实保存，当前请求提供变更或不可用说明，旧正文不再被视为有效方法。工具 schema 提示所需的有效名称也从会话服务读取；目录曝光本身不会触发该提示或注册新动作。

## 6. 持久化与恢复兼容

原生 `SessionLog` 下，Context 将准备放入请求的宿主正文资料块交给 `store_skill_reference`，按内容 SHA-256 存入当前 session 的 `skill-references/`，返回 `contentRef`、hash、名称、版本、消息位置和范围。Kernel 将这些信息关联到既有 `request/context.skillReferences`，flush 完成后，才登记本次资料交付事实并调用 provider。准备好正文或写好快照本身不等于请求已提交；请求提交成功也不表示模型已产生有效响应。重复内容复用快照；Windows 复用时校验内容，不对只读句柄再次 fsync。快照 I/O 或完整性校验失败时，保留诊断告警，返回当前有效资料的 `inlineContent` 和 `sha256`，交由同一条 `request/context` 保存，不返回无效的 `contentRef`，不覆盖损坏文件或访问被拒绝的路径，也不将主 SessionLog 标记为失败。主日志仍须成功写入并 flush 后才能调用 provider；主日志自身的持久化错误不在此降级范围内。

`SessionStorePort` 不新增快照文件接口。第三方 Store 没有 `store_skill_reference` 时，Context 返回预算内的 `inlineContent` 和 `sha256`，由 Kernel 写入同一个既有 `request/context` 记录并 flush。这样保留实际交付内容，又不要求插件实现原生文件布局；代价是该条请求记录包含正文。两条路径都不新增事件类型，也不增加会话状态来源。

请求登记使用 `PreparedContext.on_committed` 可选回调：Kernel 只在请求持久化成功后调用，不解析 Skill 业务。没有 Store 时在同一执行位置登记；旧第三方 Context 返回值不提供此回调也可继续工作。默认 Context 按已成功记录的项目推进，重复调用不会重复登记，失败项可重试，但登记不消费待恢复集合。第二个可选回调 `on_response` 仅在收到非空文本或工具调用，且响应没有 stale、截断、超长工具参数或流丢失标记时触发；默认 SkillRuntime 此时才确认恢复消费，并核对恢复代次、版本和来源，旧请求不能确认其后新恢复的资料。空答复、纯 thinking、重复流和 provider 失败均保留下一次请求所需的正文。单独使用 `SkillReferenceContext.prepare_request` 的旧调用方仍默认立即回报。

原生快照保存实际交付的资料块。关闭诊断 trace 或原 Skill 文件随后被删除，仍可用 `read_skill_reference` 校验并重建当时的资料内容；这不表示已经删除或禁用的来源可以继续作为当前方法执行。Session Log 仍是唯一持久会话来源，CLI 没有因此新增一套持久会话产品。

旧 `skill/change` 的 `name`、`sha256`、`loadOrder` 保持原含义，新来源、路径、原因、交付范围等字段只作增量扩展。Agent 在有 Loader 的构造恢复入口统一核对顺序、来源与版本，并采用**当前有效 Skill**。版本或来源与历史记录不同不阻断升级恢复，而是在普通资料中明确说明差异；新正文不得使用旧 hash 伪装成历史版本，原日志也不改写。只有当前来源缺失、禁用、损坏或 required 依赖校验失败才阻断恢复，失败不覆盖已有有效状态。恢复本身不制造新的工具加载事件。新日志继续使用旧读者认识的事件类型。

若历史中有 Skill 记录而当前没有来源，Agent 构造时暂存待恢复记录，允许调用方随后通过旧 `restore_active_skill_instructions` tuple API 提供当前正文。若执行开始时仍无法恢复，`run_events` 在模型调用和本次日志写入之前阻断，不能丢弃历史 Skill 后继续。ACP 保留既有的可继续恢复策略：共享准备阶段为会话配置 `SkillRuntime(allow_partial_restore=True)`，在 `SessionLog.prepare_resume` 前及 Agent 构造时使用同一策略。当前不可用的来源或依赖、损坏的可选记录被跳过；仅有名称的旧记录可从当前有效来源恢复，但不证明历史正文或可见范围。未单独传入 Loader 时仍回退到真实 Get/List 工具，utility 不恢复可执行方法。恢复不追加 `skill/change`，原始日志和历史消息保留；直接调用者默认保持严格恢复，持久化和一般程序错误仍向上传递。

恢复有效资料后，首轮普通参考资料或有界再读提示让模型重新找到当前方法；版本变化不会被当成损坏会话。对于旧 system 中的 active Skill 后缀，只在它与已核实旧记录正文构成的后缀逐字一致时，从**请求投影**中移除；不会按标题猜测和删除任意调用方 system 内容，原持久消息也不被重写。预算估算、摘要压缩、最终父请求和子 Agent 继承共用这个有效 system 边界，包括明确撤销 Skill 后的请求。Agent 记录构造时实际追加的 Workspace／Discoverable tools 尾部，纯投影只清理其前面的已验证旧正文并保留宿主规则；该投影通过已有 ContextEngine capability 注入，SkillRuntime 不负责解析宿主尾部。重复空恢复不遗忘已验证的后缀证据。这保留 `main` 在 `8702f84` 引入的升级恢复行为，不恢复“历史 hash 不同即拒绝会话”的旧策略。

恢复前统一校验记录对象、唯一名称、非空 hash、非 bool 的正整数顺序、可选字符串字段、交付范围和布尔 complete 标志。当前正文 hash 可验证时，范围不能超出正文行数；来源升级后不把旧范围套到新正文上。损坏元数据以 `SKILL_RESTORE_INVALID` 阻断，所有记录和来源校验通过前不替换现有 Skill 状态，原日志保持不变。省略新增字段的合法旧日志继续兼容。

恢复后若因预算不足、没有分页工具或请求写入失败而未能交付，下一次执行仍须处理同一份待恢复资料，不能因上次已开始运行就跳过。只有完整正文已确认交付，或调用方明确撤销、清空该方法，才移除其待恢复状态。公开 `deactivate_skill_instructions`、`clear_active_skill_instructions` 同步清理已载入和待恢复的选择；新增或替换一个方法保留其他尚未恢复的日志记录及顺序。清空选择仍保留已经核实的旧 system 后缀证据，用于阻止旧正文重新进入 system，不删除真实历史。

公开选择变更写入失败时，Agent 保留未提交标记；重复该操作或开始下一次运行时先重试写入，成功后才继续执行。这里允许的是第三方 Store 明确可恢复的临时失败；原生 Session Log 的底层 I/O 失败仍保持失败状态，不会被 Agent 绕过。Session Log 继续是唯一持久状态来源。

## 7. 子 Agent 的明确委派

子任务继续使用原平面参数与严格 `required_tools` 合同。`sub_agent_tool.py` 的 `_explicit_messages` 将任务和明确委派的方法组装成子任务输入，`_bounded_explicit_messages` 检查整体预算；这部分仍在子任务入口，没有迁入 `DefaultContextEngine`。明确分配的 Skill 展开 required 闭包，全文由 child system 移至子任务 user 参考资料；没有读取工具的 child 仍可获得预算内的完整明确资料包。此路径不属于关键词触发的自动预加载，也不增加工具授权。

已授予 child 的 Get/List 使用独立实例，只允许分配闭包中的名称，保留父任务实际的 profile 禁止项与用户显式例外。代读正文同样检查这些限制，不能绕过禁用策略。子 Agent 不对任意父 system 文本按 Skill 标题做粗切割；正常 Agent 提供无 Skill 正文的 system。

普通 child 资料超预算时，有获准的 `get_skill`/`read_file` 才能改为清单并按页读取；没有读取能力则在模型启动前失败。`batch_files` 是宿主预取后一次无工具的综合调用，不能把其 `read_file` grant 当成模型分页能力；追加文件正文后还会检查总请求量。错误返回可解释的能力或预算诊断，不以截断资料启动任务。

## 8. 插件、宿主与后续边界

外层 composition 经现有静态插件注册表提供 `SkillEnginePort`、`ContextEnginePort` 和 Store。默认 `DefaultContextEngine` 使用现有 plugin factory 按 run 创建；插件替换完成、最终工具目录与 Skill 来源校验通过后，才以 `configure_run` 借用最终 Skill Engine 和 Store。Kernel 接收 `PreparedContextPort` 描述的请求消息、资料关联、开销与阻断原因，不导入 `SkillRuntime`、Loader 或正文解析实现。

Agent、默认装配和 ACP 的来源回退共用 `skill_loader_from_catalog`，只从真实 `GetSkillTool` / `ListSkillsTool` 实例推断来源；其他工具即使带有 `skill_loader` 属性，也不会成为 Skill 来源。内置工具的 Loader 与 Skill 服务的 Loader 不一致时，外层装配明确拒绝。插件替换来源应成对替换工具目录和 Skill reader，不能悄悄搬迁已有会话事实。后续真实 `get_skill` 通过 Context 提供的 `tool_reader` 读取有界正文，调用与权限仍经过原 Tool Engine。

默认新建或尚未绑定 Store 的 SkillRuntime 在最终注册表解析后绑定 SessionStorePort。已绑定的借用 SkillRuntime 若与最终 Store 不一致，装配在模型调用和请求写入前报错；调用方须提供绑定到同一 Store 的 SkillRuntime，不能让 Skill 事实与请求分别写入两个 Store。公共 Agent 和 AgentSession.create 构造入口复用同一检查，不能静默更换或清空既有 Store 归属。Context 的可选 `project_history` 扩展为压缩提供有效规则，旧自定义 Context 未实现时保持原历史投影。

目录推荐在截取名额前应用会话的 Skill 可见性限制；隐藏条目不占用推荐名额，也不作为依赖扩展的主候选。

这里选择**集中连接依赖，各模块处理自己的业务**。若由 Skill、Tool 或 Kernel 在内部各自创建 Context，局部代码容易直接调用，但插件替换后的 Skill/Store 可能与 Context 持有的实例不同，预算与状态也容易重复。集中装配把创建、替换和来源核对放在一次启动流程中，能保证 Context 借用最终实例；代价是装配层要明确传递依赖并测试替换关系。现有 PluginHost 已支持这一流程，因此无需新增注册系统，也不把 Skill 或 Tool 的全部处理搬进 Context。

fast 档允许自动匹配和读取 `research-synthesis`，只有用户本轮显式选择时才提高联网搜索上限。技能禁用设置、浏览器/视频环境检查、SkillHub 安装确认沿用已有宿主策略。ACP 的正文交付事实、真实工具调用和执行用量仍分别记录：`skills_usage` 可标记 `activationSource: explicit`，而计费用 `skillInvocations.activationSource` 中的旧 `preloaded` / `get_skill` 枚举有意保留。`preloaded` 在此兼容字段中表示已交付的显式宿主资料，不表示固定全文预加载恢复；未交付成功的选择不伪报成功调用，主方法/依赖归因继续保留。

Tool 默认引擎的创建、注册与释放装配是独立后续工作，不承担补齐本 PR 的 Skill 能力。`create_scheduled_task` 的 schema、确认、host bridge 与 standalone 行为不在本次变更范围。`tools/skill_preload.py` 保留显式选择、研究搜索额度和按给定名称组装资料的离线兼容接口。按任务措辞推断预加载名单的辅助函数已移除。需要候选名单的调用方使用 `SkillLoader.filter_by_query`，需要正文时使用 `get_skill`。

## 9. 源码与验证入口

| 边界 | 主要源码 | 现有测试文件 |
| --- | --- | --- |
| 本地发现、来源刷新、禁用、目录提示与通用使用规则 | `tools/skill_loader.py`、`tools/skill_catalog_tool.py`、`tools/skill_tool.py` | `tests/test_skill_loader.py`、`test_skill_filter.py`、`test_skill_catalog_tool.py`、`test_skill_usage_guidance.py` |
| Skill 来源快照、选择与已交付事实 | `skill_runtime.py`、`skill_state.py`、`tools/skill_tool.py` | `tests/test_skill_tool.py`、`test_context_input.py`、`test_skill_context_regressions.py` |
| Context 请求装配、真实读取覆盖、资料预算、分页能力与提交失败重试 | `context_input.py`、`skill_context.py`、`kernel/context_engine.py`、`kernel/loop.py` | `tests/test_context_input.py`、`test_context_request_commit.py`、`test_skill_budget_recovery.py`、`test_skill_context.py`、`test_skill_context_regressions.py`、`test_skill_entry_boundaries.py`、`test_tool_result_storage.py` |
| Agent 借用、真实工具来源、公开兼容 API 与恢复 | `agent.py`、`agent_service.py`、`session_log.py`、`acp/__init__.py` | `tests/test_agent_run_options.py`、`test_agent_session_persistence.py`、`test_skill_entry_boundaries.py`、`test_skill_reference_persistence.py` |
| CLI/ACP 选择、profile、预算与用量归因 | `cli.py`、`acp/__init__.py`、`tools/local_tool_exposure.py` | `tests/test_skill_preload.py`、`test_skill_prompt_layout.py`、`test_acp.py`、`test_local_tool_search.py` |
| required 闭包、child 正文角色和能力限制 | `skill_dependencies.py`、`tools/sub_agent_capabilities.py`、`tools/sub_agent_tool.py` | `tests/test_sub_agent_capabilities.py`、`test_sub_agent_tool.py` |
| 默认来源与 Context 依赖绑定、Port 与插件替换 | `composition.py`、`plugins/defaults.py`、`kernel/ports.py` | `tests/test_skill_plugin_composition.py`、`test_plugin_host.py`、`test_context_input.py`、`test_architecture_boundaries.py` |
| 保留的外部能力合同 | SkillHub、调度工具与宿主适配 | `tests/test_skillhub_search_tool.py`、`test_skillhub_install_tool.py`、`test_schedule_tool.py`、`test_schedule_tool_contract.py` |

`test_agent_session_persistence.py` 包含新日志由 PR1 固定提交 `3e83bb3b287e244dd1a2887fd4bc14be2eb19e32` 的旧读取器投影的独立子进程检查。默认直接用 `git show` 从该提交提取原 `session_log.py` 和 schema，不依赖个人的邻接 checkout；也可通过 `BOX_AGENT_LEGACY_WORKTREE` 指向该固定提交的 checkout。只有未指定路径且旧 Git 对象不可用时（例如 shallow clone）才跳过；指定路径则会核对 HEAD。验证报告应单独说明跳过，不能把它算成跨版本通过。

整体原则是：谁掌握做决定所需的信息，谁负责该决定。来源和依赖归 Skill，是否能执行归 Tool 与权限入口，完整输入能否容纳、当前正文是否存在归 Context；Kernel 保存真实顺序和历史，模型协议序列化仍归 LLM 适配器。这次改动覆盖所需的职责拆分与依赖连接；原 Skill 文件、Tool 权限以及 scheduled task 行为不在变更范围。以上是源码边界与验证入口，最终测试、打包和真实任务结果仍需按各自证据报告。


### 专家与专家团技能

宿主请求示例、下载能力协商、准备错误和发布验收见 [专家与专家团云端接入](../integration/expert-packages.md)。本节说明会话内的技能加载与身份约束。

专家／专家团会话会把宿主 `packageSnapshot.skills` 中的目录加入当前会话的技能来源，标记为 `expert`。
该标记由加载器注册包目录时设置，不读取技能文件自报来源；没有包目录的旧专家继续使用技能原来源。
专家来源不读取普通技能的同名禁用名单；执行模式保持原规则。
专家团同时包含团长和成员各自的包目录，并保留每个目录所属专家的绑定名单，不向其他包传播绑定。包内同名技能以明确绑定的版本优先；同为绑定或同为未绑定时，继续按包目录先出现的优先。两个专家都绑定不同版本时，当前会话仍只选一个版本，尚不支持子任务按所属专家分别选取；
适配 raccoon-lab 的专家团结构时，成员没有自己的 `packageSnapshot` 则继承团根快照；成员自带快照优先。
携带 `skillBindings` 的宿主按 `key` 和 `slug` 匹配 `packageSnapshot.skills`，且只把 `source: BUNDLED` 的声明作为随包绑定；同名的其他 key、TOOL 和 MARKET 不因此获得包覆盖或资源执行授权。绑定名单仍限于该专家声明的技能名称。
下载包中明确标为 `required: false` 的绑定转换为所属专家或成员的 `optionalSkills`，保留来源身份但不作为启动必需依赖；其余绑定继续进入 `defaultSkills`。市场 lock 记录只提供技能身份，不改变必需性；已安装的可选技能仍可正常发现和读取。 MARKET 绑定（包括可选项）在会话加载器中按安装标记核对 `skillId`；同名但身份不符的包保留不可用诊断，不提供正文，也不能通过恢复会话或子 Agent 读取。缺少可选项不阻止启动；被其他必需 Skill 引用时，沿用依赖预检拒绝。安装标记变更后重新检查，不影响普通会话或未声明 MARKET 绑定的旧宿主调用。
同名 MARKET 绑定中存在唯一必需 `skillId` 时，该身份作为会话有效绑定；其他专家或成员声明的冲突可选项从有效 `optionalSkills` 中移出，并通过专家提示词及 `expert_context.unavailable_optional_skills` 明确报告不可用，不以必需技能冒充该可选项。原始宿主声明保持不变，恢复会话时重新计算；被移出的可选项若又被该专家的必需 Skill 直接或间接引用，预检仍按该专家的原始 MARKET 绑定核对身份，不允许用其他成员的同名包代替。必需身份缺失或目录替换为可选身份时仍拒绝读取。多个必需身份冲突、仅可选身份之间冲突仍保留原有拒绝使用行为，不新增按成员选择同名多版本的路由。
每个仍有效的入口 Skill 同时保留所属专家原始声明中的市场依赖身份，包括被移出的可选绑定。加载和刷新时，用同一候选目录计算入口的依赖身份错误，并与目录快照一起发布；统一依赖解析在启动预检、读取、子 Agent 委派及缓存校验中拒绝这些入口，不把其他专家正确安装的共享依赖标成损坏。可选入口的依赖冲突不单独阻止启动；变为必需依赖时仍会阻止。共享入口只检查实际依赖闭包涉及的绑定，无关声明不影响它；实际依赖需要同时满足所有所属专家的身份约束。目录或安装标记更新后重新计算，修正后可以恢复。
未携带 `skillBindings` 的旧宿主保留按当前专家技能名称绑定的兼容路径。
对已匹配的随包绑定，在首次正文解析前登记宿主确认的 `SKILL.md` 路径与 slug；目录名无需等于 slug。首次加载时正文缺失、损坏或越界，也保留绑定技能的不可用诊断，不回退到同名内置或其他包版本。
未绑定名称继续按原有来源查找。当前专家明确绑定的包内技能可覆盖 `allow_override: false` 的同名内置版本；普通会话和未绑定包技能仍遵守内置覆盖保护。
`roadmap` 等运行时保留名称不放行。已识别的绑定正文消失或损坏时保留不可用诊断，不静默回退到内置版本。
市场技能和连接器随包技能独立控制。升级后保留已有的 `disabledSkillNames`，继续按名称禁用内置技能、用户技能和没有 `owner_id` 的连接器技能。
专家包技能和有 `owner_id` 的连接器技能不受这份名单影响。即使原名已被市场技能占用，也可用连接器限定名读取符合访问条件的随包技能。
技能自身的 `disable: true` 始终生效，限定名不能绕过禁用或连接器授权。
列表、推荐、正文读取和子任务委派继续遵守原有执行模式、任务范围及会话访问限制。
优先级只作用于会话加载器副本，普通会话及没有包目录的旧专家保持原规则。
团队必需分工须提供非空 `memberId`（兼容 `member_id`）和 `title`，字段缺失或无效时在解析阶段返回 `EXPERT_TEAM_INVALID_WORKSTREAM`，不丢弃该分工后继续装配。字段完整但引用未定义成员时仍返回 `EXPERT_TEAM_INVALID_MEMBER_REFERENCE`。两类错误均通过 ACP `-32602` 返回并保留已有会话；非必需的不完整分工保留原有忽略行为。
包目录必须位于专家包内；技能正文的真实路径在发现和刷新时均不能越出该技能目录，防止符号链接绕过目录校验。
违规正文沿用已有的不可用技能诊断，只阻止该技能及依赖它的技能，其他技能继续可用；不读取包外正文。
刷新同时比较链接目标身份，文件大小和修改时间相同时也能识别目标变更；修复后可自动重新加载。

### 专家包 PPT 图片同步脚本

命令执行工具保留内置同步脚本路径，同时通过当前会话的 SkillLoader 动态取得明确绑定、实际选中的专家 `pptx` 的 `scripts/sync_image_manifest_status.js`。每次执行前刷新技能状态并确认资源真实路径在该技能目录及登记的专家目录内；未绑定、损坏、已删除或越界软链接不加入允许路径。普通会话不增加允许路径。原有命令格式、Node 调用方式和 manifest 路径检查保持不变，快速模式规则也不改变。
