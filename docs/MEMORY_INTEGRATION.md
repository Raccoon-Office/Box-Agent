# Memory System Integration Guide

## 可选桌面记忆后端

`memory_backend_type: desktop` 已注册到共同的 CLI/ACP 装配；私有配置为
`memory_desktop.bootstrap_file` 和 `memory_desktop.identity_epoch`。构造及会话打开不访问代理，
每真实轮次按 Host 返回的固定来源读取；不构造本地 MemoryManager、不加载纠错、不启动本地提取维护。
宿主通过私有启动元数据选择此后端，并提供兼容的原生代理；具体桌面产品的发布状态不由本仓库声明。
默认 local 配置保持原行为，不需要桌面服务。不要将通用 memsense 配置指向桌面代理。
启动、协议协商与恢复约定见 [Desktop memory contract](DESKTOP_MEMORY.md)。

传输仅支持固定的 loopback 协议 V2，首次请求才读取私有 bootstrap，并固定 identity_epoch；
无环境代理、重定向或 HTTP 重试。超时覆盖文件读取至响应体，已派发变更的失败保留 unknown。
POSIX 校验文件归属、权限与链接；Windows 使用句柄及私有 ACL 校验。
对应自动化测试包含可移植的 Win32 接口替身；条件用例跳过不等于 Windows 实机通过。

`CoreVisibilityGuard` 通过 `ModelInputGuard` 接入最终模型输入投影。完整读取仅形成 pending；
实际请求提交且模型成功响应后才激活资格。准备新请求时先撤销旧资格，新请求仍包含完整结果时可重新激活。
Session Log 工作线程负责组装请求，授权通知由发起会话 I/O 的事件循环调度。实际写入会消费资格。
`DesktopInputGuard` 先缩减可选预载，再检查完整读；模型 tokenizer 未精确适配时采用
已有 usage 估算与完整 UTF-8 JSON 字节上界的较大值，并保留 1,024 token 余量，可能保守拒绝大全文。
普通请求仍使用共享的模型 token 预算，不因启用在线记忆而套用 UTF-8 字节上界。
只有实际核心读取准入报 `CORE_CONTEXT_TOO_LARGE`，才通过 `budget_blocked` 请求本轮最多一次
共享压缩；信号在重新投影前消费，之后不再用字节上界阻断普通请求。模型可接收失败结果，
必要时重新显式读取；读取准入仍严格检查，不能因压缩过就获得写入资格。不自动重放工具。
图片使用共享的像素 token 估算，不将 base64 传输字节算作文本；传输大小仍由图片预检独立检查。
`CORE_CONTEXT_TOO_LARGE` 保留错误码，并说明是完整请求预算不足，不能据此要求用户删除记忆。
新增读取结果自身放不下时仍拒绝；本次恢复针对基础历史超限，不承诺任意大小的记忆都能读取。
宿主仍须实现代理和 commit/revoke 回调及最终写入门禁；合成 Host 测试不能代替真实宿主验收。
最终 QA 捕获原轮次来源与事件键，只交接合格在线云端轮次；HTTP 超时不自动重发，
durable_unknown 不计为云端已保存。确认 QA 后，后台 `ExperienceRuntime` 可向宿主领取任务，
使用固定证据和独立、无工具的模型请求生成提案，再通过宿主推进 Fact 和 Observation 保存。
宿主负责持久任务、租约、证据和版本校验、幂等及未知结果恢复；Box-Agent 不直接写远端存储。
没有可复用候选时可正常结束；不将助手声明本身当作执行成功证据。
桌面轮次沿用普通会话的日志设置和 trace 格式。可在 `llm.request` 查看本次请求使用的记忆，在 `tool.request` 和 `tool.response` 核对工具参数与结果。诊断输出会遮盖可识别的凭证值。POSIX 下，运行日志目录、新建的会话日志目录及详细日志文件限制为所有者访问。Windows 写入正文前检查文件权限。已有共享权限的文件可能仍被其他账号打开，写入端会跳过。桌面轮次的 stderr 保留事件元数据。
私有 core/mutate 只返回 revision/正文摘要等元数据，由工具核对原候选，不回传另一份全文；
原始 core/read 及 mutate 请求允许解码后 32 MiB，JSON 线上预算容纳最坏六倍转义。
全文从最终投影移除后必须重新读取，恢复旧工具消息不能重新激活；认证/身份/关闭记忆信号清除预载和资格。
测试入口包括 `tests/test_desktop_memory_transport.py`、`tests/test_desktop_memory_visibility.py`、
`tests/test_desktop_memory_evidence.py` 和 `tests/test_desktop_memory_experience.py`。
源码测试覆盖传输、真实执行循环中的读取资格及后台生产者；不代表发布包已构建、安装、重启，
也不代表任一外部宿主或后端已完成端到端验收。

## 后端选择与外部接入

默认 `memory_backend_type: local` 使用原有本地记忆。`memsense` 提供原生接入；
`generic` 提供可配置 HTTP 映射；`mem0`、`memu` 当前是使用 generic 的占位类型，
需要自己配置对应服务的操作，尚不支持它们的完整原生工作流。

```yaml
enable_memory: true
memory_backend_type: memsense
memory_tenant_id: default
memory_user_id: default
memory_external:
  base_url: "http://127.0.0.1:8787"
  timeout_seconds: 30
  max_retries: 1
  context_max_chars: 16000
  date_memory_load_days: 2 # 仅 MemSense；0 关闭日期预载
  save_queue_limit: 128
  shutdown_timeout_seconds: 45
  # headers: {} # 按部署要求配置认证头，凭证只保存在本地配置中
```

| 行为 | local | memsense |
| --- | --- | --- |
| 核心上下文 | 会话开始加载本地核心和目录摘要 | 每个真实用户轮次开始读取两个核心文件及近期日期摘要 |
| 搜索 | 本地 topic/关键词检索 | `/v1/memory/resource_search`，检索会话标题和历史记忆 |
| 保存 | 原有工具写入及本地 LLM 提取 | 整轮结束后，后台调用 `/v1/memory/save` 保存用户输入和最终回答 |
| 文件修改 | 保留 `memory_write` | `memory_write` / `memory_edit`，仅两个核心文件 |

MemSense 的 `memory_read`、`memory_write`、`memory_edit` 都要求必填 `path`，
只接受 `user.md`（用户画像）和 `memory.md`（长期记忆）。模型参数不使用
`memory://` 前缀，后端内部转换为服务端路径。三个工具不开放日期、会话、事实
或原始 QA 路径；`memory_search(query, limit=6)` 保留外部搜索协议和结果。
核心文件交给模型前保留 `<mem>...</mem>` 条目及正文，去掉 `time`、`priority`
等存储属性；自动注入和显式读取使用同一视图转换。
当前 MemSense 服务将 `qa_chunk` 搜索类型兼容映射到事实记忆；原始 QA 仍通过
save 保存，搜索结果保留服务实际返回的类型和资源路径。
`enable_memory_extraction` 和维护、晋升配置只作用于 local。纠错工具仍保存到
同身份的本地存储，不修改远端文件。

子代理按实际工具实例检查权限：外部 `memory_read/search` 要求网络权限，
MemSense `memory_write/edit` 还要求外部副作用权限。现有公开委派协议不授予
外部副作用权限，因此不会向子代理开放远端修改；本地记忆和纠错工具维持原策略。
MCP 等第三方工具即使注册为同名 memory 工具，也不能借用本地记忆的委派权限。
`box-agent config --set` 默认隐藏 `memory_external.headers` 的所有值，包括
设置整个 headers 或后端对象时的回显；只有显式 `--show-secrets` 才展示原值。
校验、YAML 和普通类型转换错误不回显原始输入，配置写入失败仍回滚。

### MemSense 核心文件工具

修改前必须在同一会话显式 `memory_read` 目标文件；自动记忆
预载不解锁修改，读取另一文件也不能解锁目标文件。工具描述说明这一要求，
执行时同样强制校验。read 的完整 JSON 结构进入模型的工具消息，例如：

```json
{
  "path": "user.md",
  "exists": true,
  "content": "<mem>用户希望被称呼为刀客塔。</mem>",
  "memory_edit_write_rules": "条目格式和追加、替换、删除、完整重写规则",
  "user_profile_update_rules": "用户画像的内容更新规则"
}
```

读取 `memory.md` 时，最后一个字段是 `long_term_memory_update_rules`。
规则不混入 content，不写入远端文件，不加入 system prompt；只在显式 read
返回。raw_output 保留同一结构供宿主查看，规则也真实进入模型消息。

```json
{"name": "memory_read", "arguments": {"path": "user.md"}}
{"name": "memory_edit", "arguments": {"path": "user.md", "old_text": "", "new_text": "<mem>用户偏好先讨论方案，再确认修改。</mem>"}}
```

`memory_edit(path, old_text, new_text)` 的空 old_text 表示追加；空 new_text
表示删除；非空 old_text 必须是一个或多个连续完整条目并唯一匹配。重复
条目要用更多连续条目消除歧义。`memory_write(path, content)` 创建或完整
重写文件，content 必须包含全部条目，不能只提交新增部分。read 明确返回
exists=false 时只允许 write 创建，不允许 edit。

模型只能提交不带属性的完整 `<mem>...</mem>`；time/priority 由后端转换维护。
未变条目继承原属性，新条目生成时间和 priority=1。priority<1 的条目不能
修改或删除；含保护条目的文件拒绝完整重写，但可 edit 其他非保护条目。
核心 edit 转换后也通过 `/v1/memory/files/write` 提交完整存储内容。

现有文件携带内部保存的 base_revision，不暴露覆盖开关。成功修改更新内部
版本，后续编辑可继续使用；冲突、失败、取消或无法验证的响应清除读取记录，
必须重新 read。修改请求不自动重试；read/search/save 保留配置的有限重试。
读取记录仅保存在独立会话后端中，重开会话需要重新读取。

此版本收紧了 MemSense 模型工具接口：旧的省略 path、带 memory:// 前缀或读取
任意搜索资源的 memory_read 调用需改为两个必填短路径。后端内部资源读取
和日期自动预载保留，local/generic 的工具参数和行为不变。

### 自动记忆的注入位置

六种内置后端把自动预载的记忆放入实际发给模型的 `system` 消息。
内置 system prompt 用 `{MEMORY_BLOCK}` 指定位置，默认模板
`box_agent/config/memory_block_default.md` 提供 `Memory Rules` 和 `Memory Content`。
默认模板的 `{MEMORY_CONTENT}` 接收后端正文，例如 `local` 的核心记忆和搜索路由摘要。
直连 `memsense` 和 `desktop` 的 `cloud` 来源共用 `box_agent/config/memory_block_memsense.md`。
用户明确要求删除某条记忆时，该模板引导模型先加载 `memory-guide` 并用当前会话的工具处理，
验证删除成功后才确认结果。
`desktop` 的 `legacy_read_only` 和 `unavailable` 来源使用默认模板。
自定义提示可使用同一占位符指定位置，旧模板继续支持原有的正文注入方式。
Desktop cloud 会话使用当前授权范围内宿主提供的第一份可用快照。跨天续聊、重新打开会话或压缩历史后，仍复用这份快照。
新建会话可使用后台刷新的画像和新增条目。如果原先可见的分区消失、用户维护条目被移除或其可见正文被改写，
下一轮会按当前可见内容重建快照。条目也可能因列表长度限制而移出。宿主只返回纯文本，或引用无法与每条正文一一对应时，
用户维护分区的正文一旦变化就会重建快照。升级前的会话在首次使用时重新固定快照。
其他后端以及桌面只读来源在新会话首轮或本地日期跨天后的首轮加载，当天重新打开会话时从 Session Log 恢复。
当正文为空时，当前模板保留记忆规则，`Memory Content` 留空。记忆关闭或 Desktop 授权不可用时，
使用默认模板并留空正文。Desktop cloud 首轮尚未取得任何分区时，后续轮次可重试。
按日固定的后端首次加载失败时记录日志，当天运行中的会话留空该范围的记忆，同日重新打开可再次尝试。
历史压缩会排除自动记忆，新模型请求会继续使用该授权范围的会话快照。旧版追加的自动记忆用户消息
会从模型请求和摘要中滤掉。自动记忆快照也不会作为用户发言提交到记忆后端。

`local` 预载 `MEMORY.md` 和 `memory_summary.md`，按记忆目录隔离。按问题自动匹配的项目经验
仍是本轮请求上下文。`desktop` 每轮调用宿主的 `context` 接口确认当前授权和来源。
授权不可用时本轮留空记忆正文，切换授权范围时使用对应范围的快照。模型预算不足时
也可能临时省略正文。

`generic`、`mem0` 和 `memu` 配置 `recall` 后才加载，外部请求使用各自的 HTTP 映射。
快照按后端、身份和召回连接配置隔离。默认模板的 `Memory Rules` 约束回复和产物中的记忆表述。

云端模板依次渲染 `Long-term Memory`、`User Profile`、`User-maintained Memory` 和 `最近几天的记忆摘要`。
各分区有正文才显示标题、Markdown 正文围栏和使用规则。
直连 MemSense 从 `memory://memory.md`、`memory://user.md` 和日期文件读取，省略用户维护记忆分区。
Desktop cloud 对应宿主的 `automatic`、`profile`、`user_items` 和 `dates`。生成快照时，
`user_items` 为空、读取失败或只返回过期片段，会省略整节。召回经验可按需检索。
直连 MemSense 的日期按旧到新排列，
自动注入只保留日期标题和摘要正文；模型工具不开放日期文件的显式读取或修改。
`date_memory_load_days` 仅用于 MemSense，默认 2（UTC 今天和昨天），范围 0～31。新会话首轮或按
Box-Agent 本地日期跨天后的首轮，随记忆快照加载 `memory://date-memory/YYYY-MM-DD.md`。
文件范围按加载时的 UTC 日期计算，包含 UTC 当天和此前若干天。同一会话当天复用已有快照。
服务端确认不存在或为空的文件不生成分区。
日期预载只读取已有摘要，不会等待后台保存或代替服务端生成摘要。
`context_max_chars` 限制后端上下文总长度；MemSense 截断保留完整 mem 条目
边界；核心文件截断时提示通过 memory_read 获取完整内容，日期只标记摘要截断。

MemSense 的会话文件路径要求 UUID。已有 UUID 会话标识保持不变，CLI/ACP 等
非 UUID 标识在后端内结合 tenant/user 稳定映射为 UUID；本地 Session Log 和
日志继续使用原始标识。generic 不执行此映射。切换前已用非 UUID 保存的远端
数据不会自动迁移。

tenant/user 为空时分别取 `default`。本地 `default/default` 使用旧目录；其余
身份使用 `memory_dir/identities/<身份摘要>/`。Python 管理会话可以通过
`SessionOptions(memory_tenant_id=..., memory_user_id=...)` 覆盖身份；ACP 可在
`session/new` 的 `_meta` 中指定：

```json
{"memory": {"tenant_id": "tenant-a", "user_id": "user-a"}}
```

未提供的会话字段继承配置，空字符串使用 default。身份在会话创建时绑定，
记忆工具、纠错存储和上下文均使用该身份。身份字段是宿主提供的路由上下文，
不是认证授权机制；远端服务仍需按实际部署执行访问控制。

通用协议示例（外部服务不需要 tenant/user 字段）：

```yaml
memory_backend_type: generic
memory_external:
  base_url: "http://memory-service.example"
  search:
    path: /lookup
    method: POST
    request:
      query: "${query}"
      count: "${limit}"
    response_path: results
  save:
    path: /conversations
    request:
      messages: "${messages}"
    response_path: ""
```

`recall`、`read`、`search`、`save` 都是可选操作；缺省的操作不发送请求，对应
工具不注册。每项操作支持 GET（query params）或 POST（JSON），默认 POST。
请求模板仅替换完整的 `${变量名}` 值，支持嵌套对象和数组，不执行代码。
可用变量包括 `tenant_id`、`user_id`、`agent_id`、`session_id`、`turn_id`，以及
操作相关的 `query`、`limit`、`path`、`user`、`assistant`、`messages`、`timestamp`。
`messages` 是 user/assistant 两条消息。generic 不默认发送任何身份字段；
需要跨身份隔离的服务，应在请求中映射其身份字段，或为不同身份使用独立实例
及连接配置。内部身份不会自动赋予不支持身份的外部协议隔离能力。

`response_path` 使用点分字段路径（如 `data.results`，数组下标也可用），空串
表示整个响应。HTTP 非成功状态始终视为错误；如服务有应用层状态，还可配置
`success_path: ok`、`success_value: true`。read/recall 将选定内容渲染为文本，
search 保留结果对象。不要把 MemSense 的 `{ok,data}` 格式当作 generic 默认。
未配置响应字段或成功标记时，也接受 HTTP 204 等无正文的成功响应。

CLI 和 ACP 的自动续跑共享外层用户轮次：开始时刷新一次，最后只调度一次 QA
保存。单次 Python `AgentService.start()` 对应一轮；需要组合多次运行时可用
`box_agent.memory.memory_user_turn(session, user_text=..., session_id=..., turn_id=...)`
作为异步上下文管理器。底层 `Agent.run_events`/`AgentSession.run_events` 不会
自行推断宿主的真实用户轮次，外部保存应通过共享服务边界调用。

取消、失败、等待用户或无最终回答的运行不保存。远端失败记录日志，
取消会中断正在等待的远端预载，并等待请求清理后沿用宿主的取消结果；下一轮可重新刷新。
不改变主任务结果；日志不记录 QA 正文和认证头。CLI 将 memory 日志写入
`~/.box-agent/log/memory_<进程号>.log`（设置 `BOX_AGENT_HOME` 时使用该目录下
的 `log/`），按 5 MiB 轮转，保留 3 个备份。重试、最终失败和退出
清理均不向终端显示提示。日志目录或磁盘不可写时无法保留相关记录，但仍不会
打断输入或主任务。ACP 和 Python 宿主继续使用其原有日志路由。
连接使用有限超时、重试，后台保存有队列上限，会话关闭时有限等待。进程崩溃
可能丢失尚未完成的保存，本期
没有额外持久队列；MemSense 的传输重试复用请求内容和时间戳，仍受服务端现有
去重语义约束。以下章节描述 `local` 的原有行为。

兼容既有 Python 宿主：显式通过 `HostBindings` 借用本地 manager 时，仍保留
宿主提供的能力；`enable_memory` 控制自动创建的本地记忆及外部后端访问。

Box-Agent provides persistent cross-session memory with core memory plus topic-sharded context memory:

| Type | Purpose | Recall behavior | Storage |
|------|---------|-----------------|---------|
| **Core memory** | User identity, explicit preferences, local defaults, durable behavioral rules | Loaded into the system prompt on the first turn of the session or of a new day | `~/.box-agent/memory/MEMORY.md` |
| **Memory summary** | Lightweight routing guide for deciding whether a request should search memory | Injected with core memory; does not contain full context entries | `~/.box-agent/memory/memory_summary.md` |
| **Context / experience memory** | Project context, task templates, historical notes, decisions, deadlines, prior pitfalls | Topic-routed search on demand via `memory_search`; weak auto-match may surface v2 hits | `~/.box-agent/memory/v2/experiences/<topic>.md` |

This split keeps high-signal user facts always available while giving the model a small Codex-style routing summary for deciding when `memory_search` is worth calling. Full project/history notes stay out of the prompt unless searched.

Compatibility policy: v2 is an overlay, not a migration. Pre-v2 `CONTEXT.md` and `context/<topic>.md` files remain on disk and are searched only as a read-only fallback for explicit `memory_search`; they are not auto-matched, not rewritten, and not eligible for promotion.

---

## 1. Configuration

Add these values to `config.yaml` if you need to override the defaults:

```yaml
enable_memory: true                    # Enable memory tools and startup core recall
memory_dir: "~/.box-agent/memory"      # Memory storage directory

enable_memory_extraction: true         # Auto-extract useful memory from agent lifecycle points
memory_extraction_cooldown: 300        # Seconds between extraction attempts
memory_extraction_step_interval: 10    # Extract every N agent steps
```

Set `enable_memory: false` to disable the memory manager and memory tools.

---

## 2. Tool interface

### `memory_write` — write persistent memory

```json
{
  "name": "memory_write",
  "arguments": {
    "content": "- 用户偏好中文回答\n- Q2 goal: launch data dashboard by 6/30",
    "category": "context",
    "mode": "append"
  }
}
```

| Parameter | Type | Required | Description |
|-----------|------|----------|-------------|
| `content` | string | Yes | Markdown bullet-style memory content |
| `category` | `core` or `context` | No | `core` for explicit user identity/preferences/rules; `context` for project/task history. Default: `core` |
| `mode` | `append` or `overwrite` | No | `append` merges/appends; `overwrite` replaces the target file |
| `topic` | string | No | Context bucket when `category="context"`, for example `preferences`, `project`, `feedback`, or `general` |

#### Core writes

`category="core"` writes to `MEMORY.md`.

Use core only when the user explicitly states durable personal information or preferences, for example:

```text
- User prefers concise Chinese responses
- User is a product manager in the data platform team
- 用户用于本地查询的默认城市是北京
- Do not add emoji in final answers
```

#### Context writes

`category="context"` writes to topic-sharded v2 experience memory under `v2/experiences/<topic>.md`.

When an LLM client is available, append-mode context writes are model-merged with existing memory:

1. Box-Agent sends the candidate memory plus current `MEMORY.md` and context memory to the LLM.
2. The LLM returns a structured operation plan: `add`, `replace`, `drop`, or `noop`.
3. Code applies the plan safely:
   - `replace` and `drop` require an exact full-line match.
   - `add` is line-deduped against both Core and Context.
   - Invalid model JSON falls back to append-with-dedup.

When no LLM is available, context writes use append-with-dedup directly.

### `memory_read` — read all persistent memory

```json
{
  "name": "memory_read",
  "arguments": {}
}
```

Returns both `MEMORY.md` and context memory when present.

### `memory_search` — search context memory

```json
{
  "name": "memory_search",
  "arguments": {
    "query": "weekly report"
  }
}
```

Search is case-insensitive and ranks exact matches first, then multi-term overlap for longer natural-language queries. Both explicit search and automatic matching require complete English/ASCII tokens, including compound names such as `box-agent` and `cache_store`: `user`/`use` do not match `/Users`, and `and` does not match `Understand`. Chinese phrases retain substring matching. Automatic matching uses the host-sanitized current request when supplied, excluding ACP-added UI-language instructions and wrapped history. When `topic` is omitted, Box-Agent first uses the topic sidecar index (`v2/experiences/_index.json`) to route the query to likely topic files, then falls back to all v2 topics if the routed search finds nothing. If v2 has no match, explicit `memory_search` falls back to legacy context read-only. Core memory is already present in the prompt, so `memory_search` only searches context / experience memory.

Models should call `memory_search` with short durable keys instead of whole action sentences. For example, `排产平台融资 ppt 的演讲稿发我` should become searches such as `排产平台`, `融资路演`, or `ppt`; `上次 EACCES 怎么修` should become `EACCES`, `npm cache`, or `runtime install`.

---

## 3. CLI integration

No additional integration code is needed. When `enable_memory: true`:

- **Startup.** Recall adds core memory from `MEMORY.md` and a routing summary when available. If a context transaction is busy, recall uses the cached routing summary and includes cached core memory only while the file revision still matches. Core and routing can degrade independently if either read fails. The same behavior applies when creating an ACP session.
- **During a session**: the agent can call `memory_write`, `memory_read`, and `memory_search`.
- **Lifecycle extraction**: when `enable_memory_extraction: true`, the agent loop asks the LLM to extract cross-session-useful memory at protected lifecycle points. Explicit user profile/preferences/local defaults can go to core; project and task history go to topic-sharded v2 experience memory.

Manual editing is also possible:

```bash
vim ~/.box-agent/memory/MEMORY.md
vim ~/.box-agent/memory/v2/experiences/preferences.md
```

`memory_summary.md` is generated from the v2 topic index and legacy-presence marker; inspect it when debugging routing, but do not treat manual edits as durable because the manager refreshes it.

---

## 4. ACP / Runtime integration

Memory tools are registered as normal tools and are available through standard ACP tool calls.

### 4.1 Writing memory

A host can prompt the agent to remember something:

```python
prompt_text = "请记住：用户偏好简洁的中文回答"
```

The agent may then call:

```text
memory_write(content="- 用户偏好简洁的中文回答", category="core", mode="append")
```

For project context:

```text
memory_write(content="- Weekly report format: progress/issues/next week", category="context", mode="append")
```

With an LLM-backed memory tool, context writes return a strategy label such as:

```text
Memory updated (context, applied). Current context memory: ...
Memory updated (context, no_change). Current context memory: ...
Memory updated (context, fallback_appended). Current context memory: ...
```

### 4.2 Automatic recall

On the first model turn of a session or of a new day, Box-Agent:

1. Reads `MEMORY.md` and `memory_summary.md` for local memory.
2. Saves the formatted system memory block in the Session Log for reuse that day.
3. Appends the block to the system message of each model request.

Format:

```text
--- MEMORY START ---

[Core Memory]
- 用户偏好中文回答
- 用户希望结果简洁

--- MEMORY END ---
```

Full context memory is not injected automatically. The model sees only `memory_summary.md` as a routing guide, and should call `memory_search` when the current request may depend on saved preferences, historical decisions, repo conventions, previous pitfalls, specific paths/errors, or recurring workflows.

---

## 5. Storage layout

```text
~/.box-agent/memory/
├── MEMORY.md              # Core memory, always recalled at session start
├── memory_summary.md      # Generated routing summary for memory_search decisions
├── v2/
│   ├── state.json         # No-migration cutover marker
│   └── experiences/       # Searchable v2 experience memory by topic
│       ├── _index.json    # Topic routing index
│       ├── general.md
│       ├── preferences.md
│       └── project.md
├── context/               # Legacy fallback only; not auto-matched/promoted
│   └── ...
├── CONTEXT.md             # Legacy fallback only, if present
└── .openclaw_imported # Marker for one-time OpenClaw import, when applicable
```

`MEMORY.md` and topic files under `v2/experiences/` are plain UTF-8 markdown files. Bullet points are recommended because model merge and line-level safety checks operate on full lines. The topic files are buckets such as `preferences`, `project`, `feedback`, and `general`; they are not intended to grow one file per project.

---

## 6. Automatic memory extraction

When `enable_memory_extraction` is enabled, `MemoryExtractor` analyzes recent conversation at lifecycle points:

- before context summarization (`pre_summarize`)
- every configured step interval (`step_interval`)
- at loop end (`loop_end`) only when the turn has high-signal evidence such as explicit preferences, "remember" instructions, tool-backed work, verified fixes, root cause notes, or enough multi-turn substance

The extractor can write explicit user-stated profile facts, preferences, and local defaults to `MEMORY.md`. For example, if the user says they are in Beijing while asking for weather, the extractor should save a cautious default such as `- 用户用于本地查询的默认城市是北京`, not infer a permanent residence.

Project context, task patterns, historical notes, decisions, deadlines, and behavioral feedback still go to topic-sharded v2 experience memory. This keeps one-off task details out of core memory, and avoids running a memory extraction pass after every trivial stop.

Lifecycle extraction inherits the selected model's configured output limit; it does not
apply the generic 8,192-token utility cap. It requests concise JSON and validates the
complete response before writing. Truncated responses, invalid JSON, and malformed
operations count as failures; a valid response with empty arrays counts as success.
Request or validation failures get at most one retry with the same prepared input.
After a failed extraction, all triggers respect a separate 30-second failure backoff;
the successful-extraction cooldown and step counter are not reset. Persistence errors
are not retried within the call, and cancellation propagates. These background failures
do not stop the main task. Response diagnostics include the requested output limit,
finish reason, completion tokens, and reasoning tokens when the provider reports them,
without logging the extracted memory text. Failed batches are not durably queued;
later lifecycle triggers still use the latest conversation window.

New v2 experience entries may include provenance metadata in the entry header:

```text
<!-- ctx id=... source=extractor topic=project session_id=chat-a turn_id=chat-a-turn-17 trigger=loop_end -->
```

`session_id` is the host-owned conversation id from ACP `_meta.session_id`; `turn_id` is the host-owned user-visible turn id from ACP prompt `_meta.turnId` / `_meta.turn_id`; `trigger` records the lifecycle point that wrote the entry. These fields are optional and older entries simply omit them. They are for audit/debugging and future trace-back flows, not for search ranking or promotion eligibility.

---

## 7. One-time OpenClaw import

At startup, if memory is enabled, Box-Agent attempts a one-time import from:

```text
~/.openclaw/**/USER.md
~/.openclaw/**/MEMORY.md
```

The LLM filters those files for durable user identity/preferences/habits and appends useful results to `MEMORY.md`. A `.openclaw_imported` marker prevents repeated imports.

---

## 8. Python API

```python
from box_agent.memory import MemoryManager

mgr = MemoryManager(memory_dir="~/.box-agent/memory")

# Core memory
mgr.append_core("- 用户偏好中文")
print(mgr.read_core())

# Context memory
mgr.append_context("- Weekly report format: progress/issues/next week", topic="preferences")
print(mgr.search("weekly report", topic="preferences"))

# Startup recall block for system prompt injection
block = mgr.recall()

# LLM-assisted context merge
await mgr.update_context_with_llm(
    "- Weekly report should include progress, issues, and next-week plan",
    llm_client,
)
```

Legacy aliases remain for compatibility:

```python
mgr.read_manual_memory()
mgr.write_manual_memory("- 用户偏好中文")
mgr.read_all()
mgr.write_all("- 用户偏好中文")
```


---

## 9. Verified correction memory

Correction memory learns concrete repairs and supplies relevant guidance **before**
the model selects its next operation. It is separate from always-injected core memory.

```mermaid
flowchart LR
    A[Repeated failures] --> B[Changed operation succeeds]
    B --> C[Runtime evidence receipt]
    C --> D[Specific remedy and applicability]
    D --> E[Validate and remember automatically]
    E --> F[Match current tools and Skill revisions]
    F --> G[Bounded guidance before the next model request]
```

### What users see

There is no draft approval task for the user. Once a specific reusable remedy is
saved with matching runtime evidence, the tool reports:

> 已记住这个解决办法，下次遇到相同情况会提前提醒。

Users may say “忘掉这条” or “这个办法不适用了”; the agent uses the existing delete or
supersede tool. A failure by itself never produces a “saved” message. Internal staging
is a storage implementation detail, not a user-facing workflow.

### Learning and evidence

- Runtime observation requires actually executed tool calls. Denied calls and fabricated
  model statements cannot issue evidence.
- Two distinct failures for the same fingerprint and subject within one run, followed by
  a successful call with changed arguments or an observed file repair, can issue an opaque `verification_id`.
  Observations and receipts are bounded in-memory data with a six-hour validation window.
- Success must match the original tool/version and operation identity. File/URL targets
  must agree. Simple shell calls must retain their executable/script/subcommand identity;
  unrelated successful commands and help/version/dry-run calls do not verify a repair.
  `uv run` and `npm run` retain the actual script identity. An unchanged command may
  verify a repair only after an executed edit/append or committed write to its script/input
  in the same run. Compound or dynamic shell/code
  calls conservatively receive no receipt.
- A successful call proves an observed execution outcome, **not universal correctness**.
  The model must still provide specific repair steps, the failure they address, and their
  applicability. It must not infer “a known fix” merely from repeated failures.
- `memory_write_correction` requires the receipt, `lesson`, `error_fingerprint`, and
  `subject_name`. It verifies identity and evidence before saving and activating the
  remedy in one call. No `confirm` or `draft_id` round-trip is exposed by the tool.
- Receipts bind the tool and source-validated active Skills at execution time. A Skill
  remedy is stored against that exact source revision. The tool supports `tool` and
  `skill` subjects; other historic subject kinds remain readable through the storage API
  but are not automatically inferred from arbitrary model claims.
- Failure strings, lessons, and scope metadata pass the preference/credential checks.
  Raw commands and tool output are not copied into durable evidence; its record contains
  the executed call identifier and an argument digest. One-shot setup repairs must not
  be proposed as reusable lessons.

### Using remembered repairs

When memory is enabled, the default Context engine checks current offered tools and
selected/read, source-valid Skills **on every request preparation**, including the first
request. Matching uses exact subject identity and version/revision, with task text used
only to rank matching records. A versioned record is not used when the current version
is unknown or different.

At most three complete records and 1,800 characters are supplied, further bounded by
available request budget. Oversize records are omitted, never truncated into a different
instruction. Guidance is request-only reference data; it does not change durable history,
tool arguments, permissions, or user instructions. Revoked records disappear from the
next prepared request. Custom Context implementations may opt into `bind_memory`; their
existing contracts remain unchanged.

General user-text auto-match excludes corrections so it cannot bypass subject/version
checks. Explicit `memory_search` still finds verified active corrections, including their
error fingerprint even when `symptom` was omitted. No vector database or full correction
file injection into the system prompt is introduced.

### Storage, maintenance, and compatibility

- Records remain in `~/.box-agent/memory/v2/experiences/corrections.md` with their existing
  lifecycle and a new `verification` evidence field.
- Unverified and legacy active records without evidence stay inspectable, but are excluded
  from default search and automatic recall. Revalidate and save them with fresh evidence;
  do not silently bless old template lessons.
- Generic decay, deduplication, conflict arbitration and compaction do not alter correction
  records. Generic context overwrite/add/replace/drop cannot mutate their reserved topic
  or records. Corrections are also excluded from promotion into always-injected core memory.
- An evidenced replacement supersedes the previous record and retains its history. Used
  receipts cannot reactivate deleted/superseded records or authorize different remedies. Repeated
  failures and direct active writes cannot overwrite an existing concrete remedy with a template.
- Receipt expiry is not a TTL on remembered repairs. Active records remain until superseded,
  deleted, or excluded by subject/version applicability.
- The development PR's former `confirm`/`draft_id` tool schema is replaced by the one-call
  evidence contract. Hosts must rebuild/install the runtime and restart to adopt it. Source
  tests do not prove that an installed desktop client is using these changes.
