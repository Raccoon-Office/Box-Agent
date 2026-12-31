# 开发指南

## 目录

- [开发指南](#开发指南)
  - [目录](#目录)
  - [1. 项目架构](#1-项目架构)
  - [2. 基础使用](#2-基础使用)
    - [2.1 交互式命令](#21-交互式命令)
    - [2.2 已集成的 MCP 工具](#22-已集成的-mcp-工具)
      - [Tavily - 网页搜索与内容抽取](#tavily---网页搜索与内容抽取)
      - [Memory - MCP 知识图谱服务器](#memory---mcp-知识图谱服务器)
      - [Playwright - 浏览器自动化](#playwright---浏览器自动化)
  - [3. 扩展能力](#3-扩展能力)
    - [3.1 添加自定义工具](#31-添加自定义工具)
      - [步骤](#步骤)
      - [示例](#示例)
    - [3.2 添加 MCP 工具](#32-添加-mcp-工具)
    - [3.3 内置 Skills](#33-内置-skills)
      - [officev3 推荐 Skills](#officev3-推荐-skills)
    - [3.4 添加新的 Skill](#34-添加新的-skill)
    - [3.5 自定义系统提示词](#35-自定义系统提示词)
    - [3.6 复用埋点插件](#36-复用埋点插件)
      - [可定制内容包括：](#可定制内容包括)
  - [4. 故障排查](#4-故障排查)
    - [4.1 常见问题](#41-常见问题)
      - [API 密钥配置错误](#api-密钥配置错误)
      - [依赖安装失败](#依赖安装失败)
      - [MCP 工具加载失败](#mcp-工具加载失败)
    - [4.2 调试技巧](#42-调试技巧)
      - [启用 Debug 日志](#启用-debug-日志)
      - [使用 Python 调试器](#使用-python-调试器)
      - [监控工具调用](#监控工具调用)

---

## 1. 项目架构

层级所有权、依赖方向以及稳定接入 API 以[分层架构](ARCHITECTURE_CN.md)为准。
新增共享运行时行为前请先阅读该文档。

```
box-agent/
├── box_agent/              # 核心源代码
│   ├── core.py              # 执行核心 — run_agent_loop()（Agent 循环本体）
│   ├── agent.py             # 公共 API 封装（Agent 类）
│   ├── runtime.py           # 组装入口与 Core 稳定桥接
│   ├── session_log.py       # 通用会话事实的持久化与回放
│   ├── artifacts.py         # 共享产物契约工具
│   ├── turn_policy.py       # 共享轮次分类策略
│   ├── llm/                 # Provider 客户端和 LLM 包装器
│   ├── acp/                 # ACP 服务与宿主对接
│   ├── cli.py               # 命令行接口
│   ├── config.py            # 配置加载
│   ├── tools/               # 工具实现（文件、Bash、MCP、技能等）
│   └── skills/              # 内置 Skills 与 manifest
├── tests/                   # 测试代码
├── docs/                    # 文档
├── workspace/               # 工作目录
└── pyproject.toml           # 项目配置
```

## 2. 基础使用

### 2.1 交互式命令

在交互模式 (通过 `box-agent` 启动) 下运行 Agent 时，您可以使用以下命令：

| 命令                   | 说明                                             |
| ---------------------- | ------------------------------------------------ |
| `/exit`, `/quit`, `/q` | 退出 Agent 并显示会话统计信息                    |
| `/help`                | 显示帮助信息和可用命令                           |
| `/clear`               | 清除消息历史并开始新会话                         |
| `/clear_all`           | 清除消息历史并关闭沙箱 kernel                    |
| `/history`             | 显示当前会话的消息数量                           |
| `/stats`               | 显示会话统计信息（步数、工具调用、使用的 Token） |
| `/sandbox_status`      | 显示沙箱会话状态                                 |
| `/log`                 | 显示日志目录或读取指定日志文件                   |
| `/goal`                | 查看或管理当前工作区的持久目标                   |
| `/memory review`       | 审阅可升级为核心记忆的候选条目                   |

CLI 管理命令也可以脚本化使用：

```bash
box-agent --goal "完成发布检查" --task "运行验证"
box-agent --goal "完成发布检查" --task "运行验证" --no-goal-autopilot
box-agent goal status --json
box-agent goal progress "已更新 ACP 文档"
box-agent goal complete --evidence "uv run pytest tests/ -q passed"
```

### 2.2 已集成的 MCP 工具

项目在 `box_agent/config/mcp-example.json` 中提供默认禁用的 MCP 示例配置。
运行 `box-agent install-browser` 会尝试把 Playwright Node SDK 安装到托管 Skill 工具目录（`BOX_AGENT_HOME/skill-tools`），并用它下载匹配版本的 Chromium。SDK 安装不可用或失败时，命令会回退到 `npx playwright install chromium`；即使 Chromium 安装成功，如果宿主和托管目录都没有 SDK，PPT 的 HTML→PPTX 导出仍不可用。Chromium 安装成功后，命令会尝试在用户配置中启用 Playwright 入口。Skill 子进程优先使用宿主注入的 `BOX_AGENT_PLAYWRIGHT_MODULE_PATH`，否则在托管 SDK 存在时使用它；浏览器运行时也可用时，CLI 即可导出 PPT。
其它 MCP server 需要在 `~/.box-agent/config/mcp.json` 中显式启用。

#### Tavily - 网页搜索与内容抽取

**功能**：通过 Tavily MCP 提供网页搜索和内容抽取。

**状态**：默认禁用；需要在 MCP URL 中配置 Tavily API key。

#### Memory - MCP 知识图谱服务器

**功能**：可选的 Model Context Protocol memory server。

**状态**：默认禁用。Box-Agent 内置记忆工具与这个 MCP server 是两套能力，由 `enable_memory` 控制。

#### Playwright - 浏览器自动化

**功能**：通过 `@playwright/mcp` 提供浏览器自动化。

**状态**：默认禁用。运行 `box-agent install-browser` 会安装 Chromium，并把用户 MCP 配置中的 `mcpServers.playwright.disabled` 改为 `false`。

**配置示例**：

```json
{
  "mcpServers": {
    "tavily": {
      "description": "Tavily - Web search and content extraction",
      "url": "https://mcp.tavily.com/mcp/?tavilyApiKey=YOUR_API_KEY",
      "type": "streamable_http",
      "disabled": false
    },
    "playwright": {
      "description": "Playwright - Browser automation (Chromium)",
      "command": "npx",
      "args": ["-y", "@playwright/mcp@latest", "--isolated"],
      "disabled": false
    }
  }
}
```

**每个 agent session（以及每个 sub_agent 运行）一个独立浏览器上下文**

当 `playwright` 入口是带 `--isolated` 的 stdio 命令（且没有 `--shared-browser-context`、`--user-data-dir`、`--port`、`--host`、`--allowed-hosts`）时，Box-Agent 不再通过 stdio 与它通信，而是：

1. 用同一条命令只拉起一个进程，追加 `--port <空闲端口> --host 127.0.0.1 --allowed-hosts 127.0.0.1:<端口>`（仅回环地址）；
2. 用一个短命 MCP 客户端列出工具后立刻关闭（发现阶段不会启动浏览器）；
3. **每个 agent session 首次调用时**各自建立一个 MCP 客户端，**每个 `sub_agent` 运行**再派生 `{父session}:{sub_agent_id}` 客户端。`@playwright/mcp` 会给每个 HTTP 客户端一个独立的 `BrowserContext`（共享一个 Chromium 进程），因此并发的 ACP 会话和同一会话内并行的子 Agent 拥有各自的标签页、Cookie 和存储，互不阻塞；有头模式下每个活跃上下文对应一个独立窗口。子 Agent 返回时关闭其上下文。

自定义 `--config`、CDP／远端连接、扩展接管以及浏览器／传输环境变量覆盖会保留共享 stdio 模式，因为这些配置无法保证每个会话独立拥有上下文。参数检查同时覆盖 `--flag value` 和 `--flag=value`。关闭标签页或整个池时收到取消，仍会完成 MCP client 的资源清理；池关闭后不能再创建 client。

可在 `config.yaml` 的 `tools.mcp` 下调节：

| 配置项 | 默认值 | 含义 |
| --- | --- | --- |
| `playwright_per_session_context` | `true` | 设为 `false` 回到单个共享 stdio 会话（不同 turn 串行，出现 `BROWSER_RUNTIME_BUSY`）。 |
| `playwright_max_session_clients` | `8` | 同时存在的浏览器上下文数（含 sub_agent 子上下文）。空闲会话按 LRU 回收；全部忙时工具返回 `BROWSER_SESSION_LIMIT`。 |
| `playwright_session_idle_timeout` | `1800` | 会话上下文闲置多少秒后关闭，`0` 关闭回收。 |

`mcp_config(action="inspect_browser")` 会输出 `per_session_context=true|false (<原因>)`；ACP 扩展方法 `_mcp/status` 返回 `browser` 对象（`mode`、`activeClients`、`pid`、`url`）。持久 profile（不带 `--isolated`）的配置沿用今天的单一共享会话，加载器会在 stderr 打出原因。

## 3. 扩展能力

### 3.1 添加自定义工具

#### 步骤

1.  在 `box_agent/tools/` 目录下创建一个新的 Python 文件。
2.  在文件中定义一个新类，并继承 `Tool` 基类。
3.  在类中实现所需的属性和方法。
4.  在 Agent 初始化时注册你的新工具。

运行时通过 `Tool.invoke(arguments)` 校验参数 Schema，再调用工具的
`execute()`。如果 ACP 等适配器必须在 Agent loop 之外确定性调用工具，而且该
工具可能返回权限请求，应使用
`box_agent.runtime.invoke_tool_with_permissions()`；它会复用 Schema 校验、宿主
权限协商、有界重试和重复请求保护。只有确定不会触发运行时权限请求时，适配器
才应直接调用 `Tool.invoke()`。

`tool_search` 的对外参数 Schema 使用普通对象，不包含顶层 `anyOf`，以兼容
拒绝顶层联合约束或要求完整分支定义的模型接口。关键词统一使用 `queries` 数组，
单个词也写作 `{"queries":["天气"]}`。调用入口兼容旧 `query` 字符串。
`queries`、`tool_names`、`server_name` 和 `connector` 至少提供一个非空输入。
字段类型、数组长度
和未知字段由 `Tool.invoke()` 校验，缺少搜索输入则由 `execute()` 在访问目录、
激活工具之前拒绝。该兼容处理仅针对 `tool_search`，不会删除其他 MCP 工具的
Schema 约束。

#### 工具名称与别名

`Tool.name` 是 Provider 工具 Schema 中唯一暴露的 canonical name。工具还可以
声明仅用于执行兼容的别名：

```python
class MyTool(Tool):
    aliases = ("legacy_my_tool",)
```

对于 canonical name 和每个显式别名，Box-Agent 都接受原始名称，以及把所有
下划线替换为连字符的变体。例如上面的声明接受 `my_tool`、`my-tool`、
`legacy_my_tool` 和 `legacy-my-tool`。转换是单向的：显式声明的连字符名称
不会反向生成下划线形式。

别名仅在当前模型步骤实际开放的工具集合中解析，并在权限检查、循环保护、
重复调用去重和执行前转换回 canonical name。别名不会加入 Provider Schema。
空别名、重复别名，以及 canonical/alias/自动生成名称之间的冲突，都会在构建
当前工具索引时失败关闭。canonical name 与完整调用名称空间冲突的 deferred MCP
工具会在激活前被拒绝；其他冲突会在构建工具索引时抛出 `ValueError`。

内置工具接受下列来自 OpenClaw 和 Hermes 同等能力的兼容名称：

| Box-Agent canonical name | 兼容名称 |
| --- | --- |
| `read_file` | `read`（OpenClaw） |
| `write_file` | `write`（OpenClaw） |
| `edit_file` | `edit`（OpenClaw） |
| `bash` | `exec`（OpenClaw）、`terminal`（Hermes） |
| `generate_image` | `image_generate`（OpenClaw、Hermes） |
| `sub_agent` | `sessions_spawn`（OpenClaw）、`delegate_task`（Hermes） |
| `request_user_input` | `clarify`（Hermes） |
| `get_skill` | `skill_view`（Hermes） |

这些映射只兼容工具名称。调用参数仍须符合模型实际收到的 Box-Agent canonical
参数 Schema；别名不会转换其他 Agent 的参数格式。`read_file`、`write_file`、
`search_files`、`execute_code`、`memory_search` 等已经同名的等价工具无需额外别名。

#### execute_code

模型调用只需传入 `code`（最多 8,000 个字符），可选的 `timeout` 为 1 到 600 之间的整数秒，默认值从 60 秒调整为 300 秒。新调用省略 `session_id` 和 `python_path`，由当前会话复用内核和解释器。已有 Python 调用仍可传入这两个参数。需要检查解释器时，使用 `local_environment` 的 Python `load` 操作。

工具对外继续返回 `ToolResult`。直接调用 `JupyterKernelSession.execute`、`InProcessKernelSession.execute` 的代码及测试替身需要将旧的 `(stdout, images, error)` 三元组迁移到 `KernelResult(status, output, images, error=None)`。按 `ExecutionStatus` 判断结果，错误文本仅用于诊断。

| 状态 | 可以确认的事实 | 继续方式 |
| --- | --- | --- |
| `NOT_STARTED` | 本次用户代码尚未提交 | 处理环境或初始化问题 |
| `COMPLETED` | Python 正常结束 | 使用结果，留意清理或文件发现提示 |
| `FAILED` | Python 报错，此前的语句可能已经生效 | 查看输出和 traceback，只补做必要步骤 |
| `TIMED_OUT` | 等待执行结果超过时限 | 核实已写文件，在新内核中恢复所需状态 |
| `UNKNOWN` | 通信中断等原因导致结果无法确认 | 先核实副作用，避免重复写入 |

检查模型实际收到的内容时，需要区分 Jupyter 的 IOPub 消息、工具事件的 `content` 和下一轮请求里的 `role=tool` 消息。Session Log 中的工具结果已经过处理。验证原始输出时，应使用相同的解释器、输入和调用顺序，在独立工作目录回放经审核的代码，直接观察内核消息。

工具先整理模型需要的完整文本。相同的字体回退警告保留次数和实际字重，相邻的缺字警告按调用位置和字体合并，并列出缺失字符。省略 PIL 对象的内存地址和识别出的内嵌图片数据，保留图片模式、尺寸、说明和显示文件引用。仅在本次生成对应 PNG 时移除图表元数据。正文已包含明确文件路径时，省略重复追加的同一路径。普通数据行、数值警告、失败前的部分输出和异常诊断仍会保留。

结果钩子处理完毕后，`ToolResultStorage` 对整理后的文本应用一次单条预算。4,000 字符以内直接交付。超限时完整保存到会话的 `tool-results` 目录，预览最多保留开头 800 字符和结尾 1,200 字符，尽量保留整行，并标明实际省略的字符数和文件路径。`ToolResult.model_context` 保留单次调用的交付文本。后续批量预算可缩短预览并沿用同一文件。使用 `read_file` 从 `byte_offset=0` 开始按 `next_byte_offset` 读取，可恢复整理后的全文。合并警告本身不会触发存储。内核采集层对超过 32 KiB 的原始流另有内存保护，先暂存到工作区，整理时读取完整文件。显示图片保留单独的文件引用。

`ToolResult.error` 保留采集到的异常记录。对标准 IPython 堆栈，模型收到异常原因、出错语句和用户函数调用链。语法错误指示符、异常链和无法识别的格式保留原有细节。整理后的异常和报错前的输出合并计算预算，超限时通过统一返回的路径读取整理后的全文。

业务代码不自动重放。正常的 Python 异常允许继续使用内核。超时、结果不明或保护措施清理失败时，工具弃用该内核。新内核可以读取原工作区的文件，不能恢复原进程的变量。文件识别是辅助反馈，写入目标可能不完整，关键文件仍需读回验证。跨调用的动态读取会按当次授权检查常规 Python 文件打开操作。该检查不提供操作系统级隔离，无法撤回已读入内存的数据或覆盖所有原生库和子进程。

缺包时，模型可以在获得安装许可后调用 `install_python_packages(packages=["python-slugify"])`。该工具接受 Python 发行包名，拒绝 pip 参数、路径和 URL。普通 ACP 连接自动准备的独立环境将依赖安装到自己的虚拟环境中，打包版在此环境中检查包名允许名单。安装后应重试导入，从失败处继续，避免重复已经完成的写入。工具不会自动重放代码，也不会改动显式指定的自定义解释器。

使用宿主 Python 时，依赖安装到 Box-Agent 用户目录的 `runtime-packages`。当 Bash 与内核配置的解释器路径一致时，Bash 也能从该目录导入包。内核优先使用宿主自带的包，Bash 遵循 `PYTHONPATH` 顺序，存在同名包时应核对实际加载的文件。

宿主提供的 `BOX_AGENT_SANDBOX_PYTHON` 应指向已具备 `ipykernel` 的解释器。独立开发环境也可显式准备专用沙箱。以下命令会按需创建虚拟环境并安装依赖，仅在允许安装时运行。

```bash
uv run python -c "import asyncio; from box_agent.tools.jupyter_tool import SandboxEnvironment; asyncio.run(SandboxEnvironment().ensure_ready())"
```

#### 修改已有文本

`edit_file` 用 `old_str` 和 `new_str` 做精确替换，可以只替换一行中的片段，也可以跨行。
默认只接受唯一匹配。多处相同时，
可把相邻文字一起放进两个参数来确定位置，或显式传 `replace_all=true` 全部替换。

`apply_patch` 接受一个字符串参数 `patch`。同一文件多处修改可重复写 `@@`，
多个文件可重复写 `*** Update File:`。例如一次修改页面标题、按钮和样式，可以传入以下文本。

```diff
*** Begin Patch
*** Update File: page.html
@@
-<h1>旧标题</h1>
+<h1>新标题</h1>
@@
 <footer>
-  <button>发送</button>
+  <button class="primary">提交</button>
*** Update File: page.css
@@
-.submit { color: blue; }
+.primary { color: blue; }
*** End Patch
```

每行首字符分别用空格、`-`、`+` 表示上下文、删除和新增。每段需带原文，全部按修改前
的同一版本定位。先精确匹配整行，找不到时仅忽略行末空格和制表符。多处匹配需补充上下文，
不要依赖行号。相邻两段可共享未修改的上下文。

对普通工作区文件，`edit_file` 和 `apply_patch` 按调用时的磁盘内容匹配。上次读取后其他位置的改动
不会单独阻止编辑。`replace_all=true` 会替换当前文件中的所有非重叠匹配，包括新出现的匹配。
用户选中的附件原件仍受版本保护，读取后原件发生变化时需重新读取。

`apply_patch` 仅更新工作区已有普通文本文件，拒绝符号链接。硬链接只允许用户选中且已读取的附件原件。
原地编辑会影响所有仍指向同一文件的名称，批量替换只更新所选路径。一次最多 24,000 个字符、
32 个文件、128 段，单文件最多 10 MiB 和 250,000 个换行，原文件合计最多 32 MiB。
如果补丁中的原文只是长行中的片段，`NO_MATCH` 会提示改用 `edit_file` 或提供完整行。
新文件使用 `write_file`。

在 macOS 上，`edit_file` 和 `apply_patch` 按磁盘上的实际路径拼写获取既有文件锁。
大小写别名共用锁，区分大小写的卷上两个独立文件仍可分别编辑。其他工具沿用原有路径处理。
批量修改先按路径排序加锁，再按设备和文件编号锁住共享原件。通过不同名称写入同一原件时需依次执行，
等待期间原件已变化则要重新读取。同一批次不能重复指向同一原件。所有文件通过预检后逐个原子替换。
受保护的 `execute_code` 也使用同一把原件锁，直到本次调用的写入句柄完成清理。若原件正被其他写入占用，
返回 `ATTACHMENT_WRITE_IN_PROGRESS`，应等写入结束后重新读取再编辑。
保留末尾空行。若改动会将原本独立的 CR 和 LF 合并为一个换行，两种编辑工具都会在写入前拒绝。
写入失败时会在释放锁前尝试恢复已写文件，只恢复内容仍与本次写入相同的文件。
恢复硬链接时还要确认原件未被其他名称改写，恢复成功后各名称仍指向同一文件。
跨文件没有原子性保证。写入期间取消时，中断回执的 `rollback` 会记录每个文件的恢复状态。
若所有写入已验证完成，在清理临时链接期间取消，回执仍保留已确认的文件变更。
若调度器结束等待时写入或恢复仍在进行，状态为 `unconfirmed`。它与 `skipped_external_change`、
`rollback_failed` 都会列入 `needs_review`，并撤销对应产物的旧验证标记。重试前先检查这些路径。
成功回执的 `write_verified=true` 表示已核对落盘字节，
版式和业务要求仍需单独验证。

#### Windows 工具输出中的产物路径

脚本返回工作区内已变更文件的路径时，Windows 支持正斜杠或反斜杠的相对
路径，以及原生或正斜杠形式的绝对路径。匹配仍要求完整路径边界，不能用
文件名的一部分、`.bak` 后缀或子路径关联另一个文件。此兼容不改变正式产物
发布与中间文件过滤规则；安装版需更新 Box-Agent runtime 并重启后生效。

#### 宿主模型选择与辅助调用

ACP 宿主可在 `initialize._meta.llm_binding` 传入默认模型绑定，格式与
`session/new._meta.llm_binding` 相同。启动记忆导入和维护等待握手后再启动，
使用该绑定；未提供此字段的独立宿主保留配置模型的兼容行为。

会话的显式绑定优先于握手默认值。标题、上下文压缩、追问、记忆和子 Agent
复用会话模型及 Auto 候选池：手动绑定保持模型不变，Auto 仅在宿主提供的池内
选模。宿主改变默认选择后，新的后台请求应携带最新的 `llm_binding`，不得靠
修改进程配置影响正在执行的会话。无会话的记忆整理也接受 `_meta.llm_binding`。

#### 生图与编辑图的登录态

`generate_image` 的生图与编辑图请求共用登录态处理：使用小浣熊端点且没有
显式 `image_generation.api_key` 时，请求前检查登录态；`auth.json` 中的 JWT
进入五分钟过期窗口且有 `refresh_token` 时，复用共享认证模块刷新。
使用认证文件的请求收到 HTTP 401 或业务码 `200003` 后，会强制刷新并最多
重试一次；再次被拒绝时提示重新登录。编辑图重试保留原始 multipart 请求体。
图片下载失败不会触发生图重试。显式 API key、第三方端点和仅来自环境变量的
token 不参与认证文件的自动刷新重试。

#### 示例

```python
# box_agent/tools/my_tool.py
from box_agent.tools.base import Tool, ToolResult
from typing import Dict, Any

class MyTool(Tool):
    @property
    def name(self) -> str:
        """工具的唯一名称，需保持独一无二。"""
        return "my_tool"

    @property
    def description(self) -> str:
        """工具用途的详细描述，帮助 LLM 理解其功能。"""
        return "我的自定义工具，用于完成特定任务"

    @property
    def parameters(self) -> Dict[str, Any]:
        """参数模式（JSON Schema 格式）。"""
        return {
            "type": "object",
            "properties": {
                "param1": {
                    "type": "string",
                    "description": "第一个参数"
                },
                "param2": {
                    "type": "integer",
                    "description": "第二个参数",
                    "default": 10
                }
            },
            "required": ["param1"]
        }

    async def execute(self, param1: str, param2: int = 10) -> ToolResult:
        """
        工具执行的核心逻辑。

        Args:
            param1: 参数一。
            param2: 参数二，包含默认值。

        Returns:
            返回一个 ToolResult 对象。
        """
        try:
            # 在此实现你的逻辑
            result = f"处理了 {param1}，param2={param2}"

            return ToolResult(
                success=True,
                content=result
            )
        except Exception as e:
            return ToolResult(
                success=False,
                content=f"错误: {str(e)}"
            )

# 在 cli.py 或 Agent 的初始化代码中
from box_agent.tools.my_tool import MyTool

# 创建 Agent 实例时，将新工具加入列表
tools = [
    ReadTool(workspace_dir),
    WriteTool(workspace_dir),
    MyTool(),  # 添加您的自定义工具
]

agent = Agent(
    llm=llm,
    tools=tools,
)
```

在命令行 `--task` 模式和 ACP 会话中，如果一轮自然结束时 Goal 仍处于 `active` 状态，Box-Agent 会在同一会话中自动继续。续跑不受累计时长限制。Goal 完成、受阻、用户取消、达到续跑次数上限（`goal_autopilot_max_turns`）或连续多轮未记录到进展（`goal_autopilot_no_progress_turns`）时，自动续跑停止。

### 3.2 添加 MCP 工具

编辑 `mcp.json` 文件，即可添加新的 MCP 服务器：

```json
{
  "mcpServers": {
    "my_custom_mcp": {
      "description": "我的自定义 MCP 服务器",
      "type": "stdio",
      "command": "npx",
      "args": ["-y", "@my-org/my-mcp-server"],
      "env": {
        "API_KEY": "your-api-key"
      },
      "disabled": false,
      "notes": {
        "description": "这是一个自定义 MCP 服务器。",
        "api_key_url": "https://example.com/api-keys"
      }
    }
  }
}
```

### 3.3 内置 Skills

内置 skills 已提交在 `box_agent/skills/` 下，并通过 `box_agent/skills/_manifest.json` 加载。
正常开发不需要执行 git submodule 初始化。

当前 manifest 只列出 12 个核心内置 skills：

- **系统基础**：`memory-guide`、`browser-use`、`mcp-config`、`scheduled-task`
- **Office 核心**：`docx`、`pdf`、`xlsx`、`pptx`
- **核心产物**：`data-dashboard`
- **工作流契约**：`roadmap`、`research-synthesis`
- **网页设计与海报风格参考**：[`html-templates`](../box_agent/skills/html-templates/SKILL.md) 为自包含网页提供桌面和模拟触屏的手机预览。包含 `poster` 或 `posters` 的英文请求可在首轮推荐中看到此 Skill。

`scripts/generate_skills_manifest.py` 中的 `BUILTIN_SKILL_NAMES` 是显式白名单。
仓库中其他 skills 在市场迁移期仍可随 wheel/runtime 存在，但不会进入
`_manifest.json`，普通会话也不会把它们识别为内置技能。

如果内置 skills 发生变化，发布前需要重新生成并提交 manifest：

```bash
uv run python scripts/generate_skills_manifest.py
```

#### 市场 Skills

新增的专业、第三方或社区技能默认属于市场，不应加入内置白名单：

1. 将技能目录放到 `box_agent/skills/<skill-slug>/`。`SKILL.md` frontmatter 需要包含完整的 `name`、`description`，需要署名时填写 `author`。
2. 不要把技能名加入 `scripts/generate_skills_manifest.py` 的 `BUILTIN_SKILL_NAMES`。只有宿主运行时或核心 Office 工作流直接依赖的技能才能进入该白名单。
3. 重新生成 manifest：

   ```bash
   uv run python scripts/generate_skills_manifest.py
   ```

   确认脚本输出 `info: excluding '<skill-slug>/SKILL.md'`，并确认 `box_agent/skills/_manifest.json` 中没有这个技能。
4. 通过 Skill 市场发布和安装市场包。安装后的技能位于 `~/.box-agent/skills/`，由用户来源动态加载。

市场迁移期间，已有推荐/专家安装链路依赖的技能目录暂时继续随 runtime 打包。
从 `_manifest.json` 排除只负责隔离内置加载，不代表市场包已经从 ACP 物理移除。

#### 对话式 Skill 市场安装

ACP 宿主在会话请求的 `_meta` 中声明市场能力。只需搜索时省略 `skillhubInstall`。

```json
{
  "hostCapabilities": {
    "skillhubSearch": 1,
    "skillhubInstall": 1
  }
}
```

工具按需加载时，先用 `tool_search(tool_names=["search_skillhub"])` 查找市场工具。
宿主支持安装时，查到任一项就会同时返回搜索和安装工具。下一步使用各自的 `tool_ref`
通过 `call_tool` 调用。旧会话中直接提供工具名时，按名称调用。

`search_skillhub` 只在当前会话中保留宿主真实返回的候选项。`skillhub_*`
是 Skill 市场协议的兼容标识，不是面向用户的产品名称。直接来源和广泛发现由
共享系统提示负责路由；市场空结果只代表该来源未命中，不能终止其他已请求的发现。
未指定来源的 Skill 查找或安装请求默认包含来源发现：可以先查询市场，未命中或
不可用时继续搜索 GitHub 等公开来源并核对仓库和 `SKILL.md`；只有用户明确限定
仅从市场安装时才限制来源。市场查询可使用 `explicit_marketplace_request`，
该协议值不表示用户限定了来源。外部来源不能转换为虚构的市场 `skill_id`，
外部安装仍遵守权限规则，不能绕过已拒绝的安装授权。
`install_skillhub_skill` 只接受其中一个精确 `skill_id`，先发起一次性 ACP
权限确认，得到同意后才调用 `session/skillhub_install`。宿主负责带认证下载、
完整性校验、冲突处理以及安装到 `~/.box-agent/skills/`。反向请求包含
`sessionId`、`skillId`、`slug`、`displayName`、`publisherDisplayName` 和推荐
`version`。成功响应为
`{"status":"installed","skill":{"name":"<skill-slug>"}}`，已安装则返回
`status: "already_installed"`；失败可返回 `status: "failed"` 和受限长度的
`error`，宿主不可用时返回 `status: "unavailable"`。成功后 Box-Agent 刷新
当前 `SkillLoader`，通过 `get_skill` 加载新 Skill，并继续原任务。模型生成的
名称、slug、URL 或普通文本选项都不能单独决定安装目标。

**更多信息：**

- [Claude Skills 官方文档](https://docs.claude.com/zh-CN/docs/agents-and-tools/agent-skills)
- [Anthropic 博客：为真实世界装备智能体](https://www.anthropic.com/engineering/equipping-agents-for-the-real-world-with-agent-skills)

### 3.4 添加新的 Skill

您可以按照以下步骤创建自定义 Skill：

```bash
# 在用户 skills 目录下创建新技能
mkdir -p ~/.box-agent/skills/my-custom-skill
cd ~/.box-agent/skills/my-custom-skill

# 创建技能描述文件 SKILL.md
cat > SKILL.md << 'EOF'
---
name: my-custom-skill
description: 这是一个自定义技能，用于处理特定任务。
allowed-tools:
  - read_file
---

# 概述

该技能主要提供以下功能：
- 功能 1
- 功能 2

# 使用方法

1. 第一步...
2. 第二步...

# 最佳实践

- 实践 1
- 实践 2

# 常见问题

问：问题 1
答：答案 1
EOF
```

完成以上步骤后，Agent 将在下次启动时自动加载并识别这项新技能。

`allowed-tools`（也兼容 `allowed_tools`）会在加载时归一化、去重并排序。它是
skill catalog 中的路由元数据；子 Agent 选择该 Skill 时不会自动增加工具或扩大
派生策略，调用方仍需显式点名需要的工具。只声明 Skill 真正需要的最小工具集。
依赖 Skill 写入 `required_skills`；`related_skills` 只是推荐项，不会自动加载。
详见[子 Agent 委派](SUB_AGENT_DELEGATION_CN.md)。

### 3.5 自定义系统提示词

系统提示词文件 (`system_prompt.md`) 定义了 Agent 的核心行为、能力边界和工作指南。您可以根据具体应用场景，对其进行深度定制。

#### 可定制内容包括：

1.  **核心能力**：添加或修改工具的描述，以影响 Agent 的工具选择。
2.  **工作指南**：定义特定的工作流程或决策偏好。
3.  **领域专业知识**：注入特定领域的知识，提升 Agent 的专业性。
4.  **沟通风格**：调整 Agent 与用户交互时的语气和风格。
5.  **任务优先级**：设定处理任务时的优先级和策略。

完成修改后，请重启 Agent 以使新配置生效。

定制 `system_prompt.md` 或 `analysis_prompt.md` 时，请保留包内
模板随版本管理的占位符；`agent.*_prompt_path` 指定的改名文件或绝对路径也会检查。
占位符缺失或未知时会在 stderr 告警，仍使用原覆盖文件。`box-agent doctor`
（含 `--json`）会报告差异，以及不可读或非 UTF-8 的模板。请对照报告中的包内文件，
保留团队规则并更新占位符。恢复包内模板时，删除默认文件名的覆盖文件；若配置了
自定义路径，还需把对应配置恢复为默认文件名。

### 3.6 复用埋点插件

Box-Agent 已有[通用埋点插件和事件表](../box_agent/plugins/analytics/README.md)。新增事件前先按业务含义查重。自进化已经在有效经验保存后发送 `skill_experience_learned`，读取 Skill、发布副本和客户端接收通知时不用再发。

1. 在插件描述中声明 `process.analytics` 依赖，从 `context.dependencies` 取出实例。按当前配置调用 `bind`，得到的 `tracker` 可能为空。
2. 在业务结果确定处调用 `tracker.track`。启动异常可以没有会话。采集平台协议、队列和网络发送由埋点插件统一处理。
3. 同步更新事件表，写清触发位置、允许字段和去重范围。在测试中拦截发送，验证关闭、网络异常和重复触发场景。

## 4. 故障排查

### 4.1 常见问题

#### API 密钥配置错误

```bash
# 错误消息
Error: Invalid API key

# 解决方法
1. 检查 `config.yaml` 文件中的 API 密钥是否填写正确。
2. 确保密钥前后没有多余的空格或引号。
3. 确认该 API 密钥是否仍在有效期内。
```

#### 依赖安装失败

```bash
# 错误消息
uv sync failed

# 解决方法
1. 升级 uv 至最新版本：`uv self update`
2. 清理 uv 缓存：`uv cache clean`
3. 再次尝试同步依赖：`uv sync`
```

#### MCP 工具加载失败

```bash
# 错误消息
Failed to load MCP server

# 解决方法
1. 检查 `mcp.json` 文件中的服务器配置是否正确。
2. 确保您的开发环境已安装 Node.js (大部分 MCP 工具的运行需要)。
3. 确认所需服务的 API 密钥已正确配置。
4. 运行 MCP 测试并查看详细日志：`pytest tests/test_mcp.py -v -s`
```

### 4.2 调试技巧

#### 启用 Debug 日志

```python
# 在 cli.py 或相关测试文件的开头添加以下代码：
import logging

logging.basicConfig(
    level=logging.DEBUG,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
```

#### 使用 Python 调试器

```python
# 在需要暂停执行的代码行处插入断点：
import pdb; pdb.set_trace()

# 或者使用 ipdb 以获得更佳的调试体验：
import ipdb; ipdb.set_trace()
```

#### 监控工具调用

```python
# 在 Agent 代码中添加日志，以便实时查看工具的调用详情：
logger.debug(f"工具调用: {tool_call.name}")
logger.debug(f"工具参数: {tool_call.arguments}")
logger.debug(f"工具结果: {result.content[:200]}")
```

交付文件默认跟随当前用户提问的语种，资料语种不改变交付语种，用户明确指定的
输出语种优先。对话回复和进度说明跟随宿主的界面语种（如 ACP `ui_language`）。
CLI、Python SDK 和 ACP 共用回合提醒生成器；只有有足够英文线索的原始请求触发
额外提醒。其他语言和混合语言请求沿用系统语言规则，避免参考正文触发日语覆盖；
utility 会话和自动续跑不添加提醒。
宿主若把内部生成的续跑文字作为 `RunRequest.user_message` 传入，应设置
`metadata={"synthetic_continuation": True}`；普通 SDK 用户请求不设置此标记。
