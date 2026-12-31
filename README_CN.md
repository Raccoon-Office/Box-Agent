<p align="center">
  <h1 align="center">Box Agent</h1>
  <p align="center">通用 AI Agent 框架，支持沙箱代码执行、子 Agent 并行和多 LLM 提供商。</p>
</p>

<p align="center">
  <a href="https://pypi.org/project/box-agent/"><img src="https://img.shields.io/pypi/v/box-agent?color=orange" alt="PyPI"></a>
  <a href="https://pypi.org/project/box-agent/"><img src="https://img.shields.io/pypi/dm/box-agent?color=brightgreen" alt="Downloads"></a>
  <a href="https://pypi.org/project/box-agent/"><img src="https://img.shields.io/pypi/pyversions/box-agent?color=blue" alt="Python"></a>
  <a href="https://github.com/Raccoon-Office/Box-Agent/blob/main/LICENSE"><img src="https://img.shields.io/github/license/Raccoon-Office/Box-Agent?color=green" alt="License"></a>
  <a href="https://github.com/Raccoon-Office/Box-Agent/releases"><img src="https://img.shields.io/github/v/release/Raccoon-Office/Box-Agent?color=blue" alt="Release"></a>
</p>

<p align="center">
  <a href="./README.md">English</a> | 中文
</p>

---

**30 秒快速上手：**

```bash
uv tool install box-agent   # 或: pip install box-agent (需 Python 3.10+)
box-agent setup              # 交互式配置向导
box-agent                    # 开始对话
```

或执行单次任务：

```bash
box-agent --task "分析 sales.csv — 按收入展示前 10 名产品的柱状图"
```

---

## 为什么选择 Box Agent？

大多数 Agent 框架要么太简单（无沙箱、无工具），要么太复杂（依赖臃肿、架构僵化）。Box Agent 恰好取得了平衡：

| 特性                 | Box Agent                                           | Open Interpreter     | Aider              |
| -------------------- | --------------------------------------------------- | -------------------- | ------------------ |
| 沙箱代码执行         | 隔离 venv 中的 Jupyter 内核                         | 在宿主 Python 中运行 | 不支持             |
| 子 Agent 并行        | 多个子 Agent 并发运行                               | 不支持               | 不支持             |
| 多 LLM 提供商        | Anthropic、OpenAI、DeepSeek、SiliconFlow 及任何 API | OpenAI + 少量其他    | OpenAI + Anthropic |
| MCP 工具集成         | 原生支持                                            | 不支持               | 不支持             |
| ACP 协议（嵌入应用） | 完整支持                                            | 不支持               | 不支持             |
| 独立二进制           | PyInstaller 运行时，无需 Python                     | 不支持               | 不支持             |
| 上下文压缩           | 分阶段自动压缩 + LLM 摘要                            | 手动                 | 基于 Git           |

## 核心特性

### 本地视频读取

内置 `read_video` 只分析带时间戳的画面，不提取或转写音轨。支持按时间段读取和长视频分段继续。
需要 ffmpeg、ffprobe 和可用的视觉模型，详见[视频读取说明](docs/VIDEO_READING.md)。

### 子 Agent 并行

调用 `sub_agent` 时用 `task` 说明目标、输入文件和输出路径，可选 `run_in_background`。
子 Agent 继承主 Agent 的权限和执行上限。并行任务应分配不同的输出路径，由主 Agent 合并和验证。

```
用户: "分别分析 data1.csv、data2.csv 和 data3.csv，然后给出综合总结"

┌─ 子 Agent 1 ──────┐  ┌─ 子 Agent 2 ──────┐  ┌─ 子 Agent 3 ──────┐
│ 读取 data1.csv      │  │ 读取 data2.csv      │  │ 读取 data3.csv      │
│ 运行统计分析        │  │ 运行统计分析        │  │ 运行统计分析        │
│ 生成图表            │  │ 生成图表            │  │ 生成图表            │
│ → 摘要: ...         │  │ → 摘要: ...         │  │ → 摘要: ...         │
└─────────────────────┘  └─────────────────────┘  └─────────────────────┘
                              ↓ 并行 ↓
                    ┌─ 父 Agent ────────────┐
                    │ 汇总 3 份摘要          │
                    │ 生成最终报告           │
                    └─────────────────────────┘
```

同一轮的子 Agent 默认共享 512 次工具执行额度。完整参数、限制和宿主诊断见
[子 Agent 委派契约](docs/SUB_AGENT_DELEGATION_CN.md)。

### 沙箱代码执行

`execute_code` 在独立的 Jupyter 子进程里运行 Python。同一会话可以复用变量和导入的包。打印内容、展示结果和最后一个表达式按顺序返回。代码报错时，工具保留此前的输出，并从标准 Jupyter 堆栈中提取异常原因、出错行和用户函数调用链，一并计入结果预算。

结果超过 4,000 字符时，默认向模型展示预览和整理后全文的文件路径，可按路径分页读取。流式输出超过 32 KiB 时，内核采集端还会将原始流暂存到文件。保存失败会明确提示哪些内容无法恢复。

工具使用已准备好的运行环境，缺包时不会自动安装或重跑代码。中断后请先核对文件变更。若内核已退出，需要重新构建内存中的变量。独立运行的准备方式见[开发指南](docs/DEVELOPMENT_GUIDE_CN.md#execute_code)。

### 用 `run_code` 批量调用工具（可选）

使用 Python 3.11 或更高版本，将默认关闭的 `tools.enable_run_code` 设为 `true`，
用 `uv run --extra run-code python -m box_agent.cli` 启动。
脚本使用 JavaScript（ES2023），由 `quickjs-rs` 在独立的 Python 子进程内运行
QuickJS-NG WebAssembly。每次调用使用全新环境，JS 堆上限为 64 MiB。无需 Node，
沙箱不提供 `fs`、`fetch` 或 `process`。每个工具接收一个对象，调用时要用 `await`。
如果每一项都必须成功，用 `Promise.all`。独立的联网请求可用 `Promise.allSettled` 保留成功结果和各项错误。
每个任务有多个步骤时，把后续调用放在该任务内部，让先完成的任务可以立即继续。

```js
for (const path of ["a.md", "b.md", "c.md"]) {
  const text = await tools.read_file({path});
  console.log(path, text.split("\n").filter(line => line.includes("TODO")));
}
```

日志和可 JSON 序列化的返回值合并后，按通用工具输出规则交付。
工具结构化结果中超出 JavaScript 安全整数范围的整数会转为 `BigInt`。
写脚本时用 `9007199254740993n` 或 `BigInt("9007199254740993")` 保留精度。
工具参数、日志和返回值会将 `BigInt` 保留为 JSON 整数，遇到超出安全范围的整数 `Number` 会报错。
脚本中的 `read_file` 和直调按相同规则分页，脚本拿到不带行号的正文。删除旧脚本里的 `with_meta`。
看到截断提示时，用 `offset` 或 `byte_offset` 从提示的位置续读。`glob` 匹配完整时返回路径列表，
结果不完整时返回原生警告文本。

先在脚本外用 `tool_search` 发现 MCP 工具，按返回的方式调用。
对标明使用 `tools.call` 的工具，V3 用返回的完整名称调用 `await tools.call(name, args)`，
V2 用返回的 `tool_ref` 调用 `await tools.call(ref, args)`。两者的 `args` 都是符合
`input_schema` 的 JavaScript 对象。子调用沿用主循环的权限、
审批、Hook 和预算。批准后继续执行等待中的调用，拒绝后脚本停止。

设置 `max_tool_calls` 后，调用一次 `run_code` 和脚本内每次调用工具各计一次，与直调共用总额度。
主模型运行脚本不消耗子 Agent 的委托额度。子 Agent 直调或运行脚本仍受上级委托额度限制。

当本轮提供 `write_file`、`edit_file`、`append_file`、`apply_patch` 和 Bash 工具时，
脚本会串行执行这些调用。后续失败不会回滚已完成的写入，重试前先看回执。
`await tools.bash({command})` 返回 `stdout`、`stderr` 和 `exit_code`，退出码非零时也会返回。
若 Hook 改写了结果，脚本只收到过滤后的文本。耗时命令可用 `run_in_background: true` 直接在后台启动。
如果 Bash 的前台等待时间先于脚本到期，命令也可能自动转入后台。
两种情况下都可用返回的 `job_id` 调用 `job_output` 或 `job_kill`。

在 `coexist` 和 `hide_all_eligible` 模式下，JavaScript 累计执行时间上限为 60 秒。
脚本总限时 `timeout` 默认 360 秒，最多 600 秒。等待工具返回只计入总限时，等待权限审批时暂停计时。

通过 `tools.run_code_exposure_mode` 选择实验组。未配置时沿用 `tools.enable_run_code`，显式设置模式后以模式为准。

| 模式 | 外层工具 |
| --- | --- |
| `off` | 保留原有工具，关闭 `run_code`。 |
| `coexist` | 开启 `run_code`，保留全部外层工具。 |
| `hide_readonly` | 将本轮可用的 `web_search`、`web_extract`、`read_file`、`search_files`、`glob`、`grep` 转到脚本内调用。 |
| `hide_all_eligible` | 可用快捷工具和已发现且支持脚本调用的 MCP 工具均在脚本内调用。发现、交互和其他只能直调的工具保留在外层。 |

隐藏模式下，`run_code` 的说明会列出本轮转入脚本的工具。全隐藏模式始终拒绝直接调用这些工具。
在 `hide_readonly` 模式下，`tools.run_code_direct_call_policy` 默认值 `strict` 会拒绝误直调并提示脚本写法。
选用 `remind` 时，按原流程执行并提醒模型，在响应轨迹记录 `direct_call_fallback`。
两种策略均沿用原权限。缺少 QuickJS 时不会隐藏工具。
`todo_write`、`memory_write` 和三个 Obsidian 笔记工具复用当前会话的后端，串行执行。

### 多 LLM 提供商

一份配置，任意切换：

```yaml
# Anthropic
api_base: "https://api.anthropic.com"
provider: "anthropic"
model: "claude-sonnet-4-20250514"

# DeepSeek
api_base: "https://api.deepseek.com"
provider: "openai"
model: "deepseek-chat"

# 任何 OpenAI 兼容端点
api_base: "https://your-api.example.com/v1"
provider: "openai"
model: "your-model"
```

### 分阶段上下文压缩

- **Layer 0 — 大型工具结果**：生成型产物的读取结果在进入模型历史前压缩；工具调用参数不再被单独压缩，在整段历史摘要替换其所在轮次前会保留原文。
- **Layer 1 — 微压缩**：每一步自动将更旧的工具结果替换为简短占位符。零成本，无需 LLM 调用。
- **Layer 2 — 自动摘要**：当 Token 数超过推导阈值时触发（用户自配 endpoint 默认约 104k token），由 LLM 对对话进行摘要。原始数据保留在日志中。
- **旧历史安全保护**：如果模型错误地把旧版或外部 session 中的内部历史占位符当成文件或代码参数复用，Box-Agent 会拒绝执行并请求一次干净重生成，避免占位符被写入磁盘。

### 更多特性

- **MCP 工具**：接入任何 [MCP 服务器](https://github.com/modelcontextprotocol/servers) — 网页搜索、知识图谱、数据库
- **Claude Skills**：内置运行时、Office 与内容创作技能，可从技能市场安装 [dynamic-motion-design](box_agent/skills/dynamic-motion-design/SKILL.md) 制作由页面进度驱动的连续镜头视觉故事，或安装 [raccoon-poster-media](box_agent/skills/raccoon-poster-media/SKILL.md) 制作文字独立分层的 HTML/SVG 动态海报。生图使用宿主提供的能力，视频生成需要已连接的 SEKO 画布 MCP 并由用户确认，本地媒体处理需要 FFmpeg/FFprobe。
- **ACP 协议**：通过 JSON-RPC over stdio 将 Box Agent 嵌入 Electron 应用、Zed 编辑器或任何 ACP 兼容宿主
- **独立运行时**：PyInstaller 二进制打包 Python 及所有依赖。无需外部 Python — 下载即用
- **跨会话记忆**：持久化记忆让 Agent 在多次对话间保留关键信息
- **安全防护**：危险命令检测、工作区范围控制、文件修改前自动备份。工作区外访问支持交互式权限协商（CLI 终端询问用户，ACP 反向 RPC 询问宿主）
- **文档转换权限**：宿主通过 `BOX_AGENT_RENDER_RUNTIME` 和 `BOX_AGENT_SOFFICE` 指定的受管 LibreOffice 可直接执行，输入文件和输出目录仍按会话权限检查。`--convert-to`、`--print-to-file` 省略 `--outdir` 时检查当前目录的写权限；内置技能目录保持只读。可在工作目录正常转换，或用 `--outdir` 输出到工作目录、已授权目录。
- **结构化计划**：内置 Plan 工具，支持宿主渲染目标、范围、步骤、验证方式和风险
- **任务追踪**：内置 Todo 工具，支持多步骤任务分解与进度跟踪

## 演示

### 任务执行

_Agent 创建网页并在浏览器中打开。_

![演示: 任务执行](docs/assets/demo1-task-execution.gif)

### Claude Skill — PDF 生成

_Agent 使用技能创建专业文档。_

![演示: Claude Skill](docs/assets/demo2-claude-skill.gif)

### MCP 网页搜索

_Agent 搜索网页并总结结果。_

![演示: 网页搜索](docs/assets/demo3-web-search.gif)

## 安装

> **需要 Python 3.10+。** 如果系统 Python 版本较低（如 3.9），请使用 `uv tool install` — 它会自动管理 Python 版本。

### 快速安装（uv，推荐）

[uv](https://docs.astral.sh/uv/) 会自动管理 Python 版本，无需升级系统 Python：

```bash
# 安装 uv（如尚未安装）
curl -LsSf https://astral.sh/uv/install.sh | sh

# 安装 box-agent（如需要会自动下载 Python 3.10+）
uv tool install box-agent
box-agent setup    # 交互式配置向导
box-agent          # 开始对话

# 后续升级
uv tool upgrade box-agent
```

### 快速安装（pip）

如果已有 Python 3.10+：

```bash
pip install box-agent
box-agent setup
box-agent
```

### 从源码安装

```bash
git clone https://github.com/Raccoon-Office/Box-Agent.git
cd Box-Agent
uv sync
uv run python -m box_agent.cli
```

## 新协作者快速开始

如果你是新加入的协作者，改代码前先从这里开始：

```bash
git clone https://github.com/Raccoon-Office/Box-Agent.git
cd Box-Agent
git submodule update --init --recursive   # 使用内置 skills 时需要
uv sync
uv run python -m box_agent.cli --help
uv run pytest tests/test_core.py -q
```

建议先读这几个文件：

- `AGENTS.md` — 仓库本地开发规则、范围控制和验证要求。
- `CONTRIBUTING_CN.md` — 贡献流程、PR checklist 和提交信息格式。
- `docs/REVIEW_GUIDE_CN.md` — 维护者 review 顺序、阻塞项和 proof 要求。
- `docs/DEVELOPMENT_GUIDE_CN.md` — 更完整的架构与开发说明。
- `docs/INTEGRATION.md` — ACP / 独立运行时与宿主应用集成说明。

项目地图：

| 模块 | 入口文件 |
| ---- | -------- |
| Agent 执行循环 | `box_agent/core.py`、`box_agent/agent.py`、`box_agent/events.py` |
| CLI 与配置 | `box_agent/cli.py`、`box_agent/config.py`、`box_agent/config/` |
| LLM Provider | `box_agent/llm/` |
| 内置工具 | `box_agent/tools/` |
| ACP 服务与运行时嵌入 | `box_agent/acp/`、`box_agent/build_runtime_cli.py` |
| Skills | `box_agent/skills/`、`box_agent/tools/skill_loader.py` |
| 测试 | `tests/test_<area>.py` |

日常开发循环：

```bash
# 迭代时先跑最小相关测试
uv run pytest tests/test_bash_tool.py -q

# 交付前跑更宽的测试
uv run pytest tests/ -q

# 检查空白字符和 patch 格式问题
git diff --check
```

按改动范围选择测试：工具改动看 `tests/test_*_tool.py`，LLM 行为看
`tests/test_llm*.py` / `tests/test_error_messages.py`，ACP 看
`tests/test_acp*.py`，memory 看 `tests/test_memory*.py`，运行时打包看
`tests/test_build_runtime.py` / `tests/test_cli_runtime.py`。需要真实 provider
凭据的 integration 测试在没有对应 API key 时会跳过。

如果改动会影响宿主应用使用的独立运行时，只改源码还不够：需要重新打包运行时、
安装到宿主应用、重启正在运行的 ACP 进程，然后探测已安装的运行时。本地打包命令：

```bash
uv run box-agent-build-runtime
```

### 配置

运行 `box-agent setup` 后，配置文件位于 `~/.box-agent/config/config.yaml`：

```yaml
api_key: "your-api-key"
api_base: "https://api.anthropic.com"
model: "claude-sonnet-4-20250514"
provider: "anthropic" # "anthropic" 或 "openai"
max_parallel_tools: 8
# parallel_tool_timeout_seconds: 1800 # 单步并行工具批次超时，单位为秒
goal_autopilot_enabled: true
goal_autopilot_max_turns: 3
goal_autopilot_no_progress_turns: 2
```

主 Agent 不限制每轮的总步数和工具调用总数。单个工具的使用限制、单次请求超时和共享委派额度仍然有效。

```bash
box-agent config                    # 查看当前配置摘要
box-agent config --get model        # 打印单个配置值
box-agent config --set max_parallel_tools 8
box-agent config --set goal_autopilot_max_turns 5
box-agent config --json             # 机器可读配置摘要
box-agent config --edit             # 用编辑器打开配置
box-agent doctor                    # 检查环境与 API 连通性
box-agent doctor --json             # 机器可读健康检查
```

可选桌面记忆后端从当前轮次的真实 Session Log 固定有界、脱敏的证据，通过原生控制凭据交接；普通工具不能上传证据。宿主将 QA 意图与证据一起持久化，证据缺失不阻止普通 QA，结果未知保留原输入恢复。确认 QA 接收后，后台生产者可基于宿主固定的证据生成新经验提案，并通过宿主校验依次推进 Fact、Observation 保存。默认 local 后端不依赖桌面服务。参见 [桌面记忆契约与验证边界](docs/DESKTOP_MEMORY.md)、[证据采集](box_agent/desktop_memory/evidence.py) 与 [生产者回归测试](tests/test_desktop_memory_experience.py)。打包宿主须重新构建、安装并重启运行时，不能将源码测试通过视为外部宿主或后端已完成端到端验收。

## CLI 用法

```bash
# 交互模式
box-agent
box-agent --workspace /path/to/project
box-agent --no-sandbox           # 关闭 Jupyter 沙箱

# 非交互模式（CI/CD、脚本）
box-agent --task "分析 data.csv 并生成报告"
box-agent --task "分析 data.csv" --json          # 追加执行摘要 JSON
box-agent --task "本地文件任务" --no-verify-api  # 跳过启动时 API 探测
box-agent --task "生成一份 PPT" --force-plan-start  # 工作前先发布计划
box-agent --task "生成一份 PPT" --no-completion-gate
box-agent --goal "补齐 CLI 能力" --task "跑完测试"
box-agent --goal "补齐 CLI 能力" --task "跑完测试" --no-goal-autopilot
box-agent --deep-think --task "审查这个仓库"      # 支持时启用 thinking 模式

# 子命令
box-agent setup             # 配置向导
box-agent config            # 查看/编辑配置
box-agent doctor            # 健康检查
box-agent log               # 打开日志目录
box-agent trace-viewer      # 打开离线 Agent Trace 诊断页面
box-agent goal status       # 查看当前工作区持久目标
box-agent goal complete --evidence "测试已通过"
box-agent install-browser   # 安装 Playwright SDK 与 Chromium（浏览器工具、PPT 导出，约 200MB）
box-agent install-node      # 安装技能脚本使用的托管 Node.js 运行时（macOS）
```

### Agent Trace 诊断

运行 `box-agent trace-viewer` 可打开随包发布的离线开发者诊断页。打开 `~/.box-agent/log/sessions/` 可先查看按时间从新到旧排列的全部 trace 总览，再选择一次运行查看单轮指标、LLM/工具 Waterfall、原始事件，以及本轮用户输入、模型回复和工具调用；也可以直接打开单个 `.jsonl` 文件。

默认情况下，`llm.request` 只记录消息数、工具数和请求元数据。要查看系统提示和历史消息，可在启动前设置 `BOX_AGENT_SESSION_TRACE_FULL_REQUESTS=1`。离线 ACP 评测默认开启此选项。全局调试开关 `BOX_AGENT_LOG_FULL_PAYLOAD=1` 也会记录完整请求。完整记录可能包含敏感内容并显著增加磁盘占用。

ACP 和 CLI 都会自动创建 session trace。每次 CLI 启动写入独立的
`cli-<唯一标识>.jsonl`；交互模式的各次用户输入使用不同的 turn ID。
`/clear` 只清空对话历史，不删除诊断文件；Goal autopilot 续跑归入最初的用户回合。
CLI 原生 trace 包含输入、LLM/工具调用、最终输出、内部停止原因和回合耗时，
无需测试脚本注入 writer。启动探测和回合之间的 CLI 命令不属于回合 trace。
设置 `BOX_AGENT_SESSION_TRACE_DIR` 可修改目录，设置
`BOX_AGENT_SESSION_TRACE_ENABLED=0` 可关闭记录。CLI trace 初始化或写入失败不会中断任务。
这些文件包含敏感任务数据；CLI 沿用 ACP 的脱敏和保留策略，保留设置见
[英文诊断说明](README.md#agent-trace-diagnostics)。

如果内置浏览器不提供原生文件选择器，可启动仅监听本机回环地址的服务，并在页面中输入 trace 目录路径：

```bash
uv run python -m box_agent.trace_viewer.server --port 8766
```

离线模式由浏览器直接读取文件；服务模式只读取输入目录当前层级的 `.jsonl` 文件，每秒检查一次文件元数据，并在文件新增或变化时刷新总览；只有元数据变化后才会通过 `127.0.0.1` 重新读取 trace 正文。服务会拒绝 `Host` 或 `Origin` 不是当前回环地址的请求，避免 DNS rebinding 页面读取本地 trace。两种模式都不会访问外部网络。Chromium 和 Edge 在用户授权文件句柄后可持续跟随新增记录；拖放和普通文件选择器加载的是静态快照。Session trace 可能包含 prompt、工具参数、输出和业务数据，应按敏感诊断资料处理。

会话内命令：`/help`、`/clear`、`/clear_all`、`/history`、`/stats`、`/sandbox_status`、`/log`、`/goal`、`/memory review`、`/exit`

使用 `/goal <目标>` 或 `--goal "<目标>"` 可以给当前工作区设置持久目标。CLI 会把目标保存到 `~/.box-agent/goals/`，后续 turn 会自动带上；可用 `/goal pause`、`/goal resume`、`/goal block <原因>`、`/goal complete <证据>`、`/goal clear` 管理，也可以用 `box-agent goal ...` 做脚本化管理。

在命令行 `--task` 模式和 ACP 会话中，如果一轮自然结束时 Goal 仍处于 `active` 状态，Box-Agent 会在同一会话中自动继续。续跑不受累计时长限制。Goal 完成、受阻、用户取消、达到续跑次数上限（`goal_autopilot_max_turns`）或连续多轮未记录到进展（`goal_autopilot_no_progress_turns`）时，自动续跑停止。单次运行可用 `--no-goal-autopilot` 关闭续跑，也可以在配置中设置 `goal_autopilot_enabled: false`。

## ACP 与编辑器集成

在本地代码会话中，ACP 宿主可[把本次任务交给本机 Codex](docs/INTEGRATION.md#委托本机-codex)。Codex 直接修改项目、运行测试，并把结果返回给 Box-Agent。它使用本机 Codex 的账号、额度和权限，可能访问项目以外的文件，并将相关代码发送到外部服务。桌面入口需要客户端另行接入。独立部署时，可在用户配置中将 `tools.codex_acp_path` 设为可信适配器的绝对路径。项目配置不能指定适配器。

主聊天请求收到小浣熊网关返回的 HTTP 429 时，`200103`、`200108`、`200109`、`200110` 四个业务码使用服务端提供的展示文案。ACP 轮次结果的 `_meta.error` 携带同一文案。收到 `200109` 时，当前轮次立即结束，`_meta.errorDetails.retryable` 为 `false`。

Box Agent 支持 [Agent Client Protocol](https://agentclientprotocol.com/)，可嵌入编辑器和应用。

**Zed Editor** — 在 `settings.json` 中添加：

```json
{
  "agent_servers": {
    "box-agent": {
      "command": "/path/to/box-agent-acp"
    }
  }
}
```

**Alma（macOS）**

使用支持[展示事件协商](docs/integration/acp-sdk-0.12.md#展示事件协商)的 Box-Agent 版本即可直连。普通 ACP 客户端能收到正文和真实工具结果，不会把模型输出、用量等额外通知显示成工具卡片。

1. 在本仓库根目录运行 `uv sync --frozen --extra runtime`，再用 `printf '%s\n' "$PWD/.venv/bin/box-agent-acp"` 查看命令路径。使用此路径时需保留仓库和虚拟环境。也可以填写已安装且支持该能力的程序绝对路径。
2. 在 Alma 添加自定义 ACP 服务提供商，命令填上述路径，参数留空。若已登录商汤小浣熊，可将该服务的 `BOX_AGENT_HOME` 设为 `printf '%s\n' "$HOME/Library/Application Support/office-raccoon/agent"` 输出的绝对路径。这样会共用小浣熊的登录状态、模型配置和本地会话存储。留空则使用 Box-Agent 自己的配置。
3. 通常无需填写 Python 路径。首次执行 Python 时，Box-Agent 会在本地准备独立环境，后续连接可以复用。若产品已有专用 Python，也可[显式指定运行环境](docs/integration/acp-sdk-0.12.md#python-执行环境)。
4. 重新获取模型并启用 `default`，新建连接。先测试纯文本回复和 `pwd`，只有后者应显示工具卡片。再让它通过 `execute_code` 执行 `print(6 * 7)`，确认工具卡片显示成功且输出为 `42`。

**独立运行时** — 用于 Electron 应用和其他宿主：

```bash
# 下载预构建二进制（最新发布；省略 tag 即自动取最新版本）
gh release download --repo Raccoon-Office/Box-Agent --pattern "box-agent-runtime-*.tar.gz"

# 或从源码构建（当前平台）
uv run box-agent-build-runtime

# 在 Apple Silicon 上构建 macOS Intel/x64 运行时
# 需要单独的 x86_64 venv —— PyInstaller 无法把 arm64 wheel 塞进 x64 产物。
# 一次性准备：
#   arch -x86_64 /bin/bash -c 'curl -LsSf https://astral.sh/uv/install.sh | INSTALLER_NO_MODIFY_PATH=1 UV_INSTALL_DIR="$HOME/.local/bin-x64" sh'
#   UV_PROJECT_ENVIRONMENT=.venv-x64 arch -x86_64 ~/.local/bin-x64/uv sync
# 已有 .venv-x64 时直接使用其 Python，不依赖 x64 uv 的安装路径。
# 独立输出目录避免与 ARM 构建的中间产物相互覆盖；可加 --version X.Y.Z。
.venv-x64/bin/python -m box_agent.build_runtime_cli --target darwin-x64 --output dist/runtime-darwin-x64
```

运行时通过 JSON-RPC over stdio 通信。stdout = 纯协议数据，stderr = 诊断信息。

## 测试

```bash
uv run pytest tests/ -v          # 所有测试
uv run pytest tests/test_core.py -v   # 核心 + 上下文压缩
uv run pytest --cov              # 带覆盖率
```

## 常见问题

**SSL 证书错误**：`pip install --upgrade certifi` 或在测试环境设置 `verify=False`。

**模块未找到**：确保在项目目录下运行：`cd Box-Agent && uv run python -m box_agent.cli`

## 贡献

欢迎提交 Issue 和 Pull Request！详见 [贡献指南](CONTRIBUTING.md)。

## 许可证

[MIT](LICENSE)

## 链接

- [文档索引](docs/README.md)
- [PyPI](https://pypi.org/project/box-agent/) · [GitHub](https://github.com/Raccoon-Office/Box-Agent) · [Releases](https://github.com/Raccoon-Office/Box-Agent/releases)
- [Anthropic API](https://docs.anthropic.com/claude/reference) · [MCP Servers](https://github.com/modelcontextprotocol/servers) · [ACP Protocol](https://github.com/nichochar/agent-client-protocol)

---

**如果这个项目对你有帮助，请给它一个 ⭐！**
