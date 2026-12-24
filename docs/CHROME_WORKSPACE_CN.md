# Chrome 本机工作区测试版

Windows 上使用 Chrome、Git for Windows、Python 3.10–3.14 和 uv。前端构建使用 Node.js 24 和 pnpm 10.18.2。以下 PowerShell 命令假设 Box-Agent 和 raccoon-lab 在同一父目录中，两边均已切到包含测试版的源码。

本机服务使用 Starlette 和 Uvicorn，当前锁定的 `mcp==1.19.0` 会在 Windows 上一并安装。网页切换目录需要 Python 的 `tkinter` 和 Tcl/Tk，可用 `uv run python -I -S -c "import tkinter; print(tkinter.Tcl().eval('info patchlevel'))"` 检查 Tcl。缺少该组件时，仍可用 `--workspace` 启动和使用指定目录。

## 构建

从 Box-Agent 根目录执行。将网页产物单独放在同级目录 chrome-dist，避免把源码、测试配置或工作文件作为静态资源发布。

```powershell
uv sync --frozen
uv run python scripts/browser_worker/build.py --output ../chrome-dist/runtime
Push-Location ../raccoon-lab
pnpm install --filter @raccoon/office-desktop... --frozen-lockfile --ignore-scripts
node apps/office-desktop/chrome-workspace/build.mjs ../chrome-dist
Pop-Location
```

构建脚本从项目虚拟环境打包 MCP SDK 及其纯 Python 依赖，从 npm 和 jsDelivr 下载 Pyodide 0.28.3 和配套包（含 SQLite）。运行时从网页同源加载。可追加 `--cache ../previous-dist/runtime` 复用**另一个**同版本目录，缺失的包会在构建时下载。离线重建需先备齐这些文件。共享源码、提示或 Worker 变更后要重建 runtime，新目录和资源需列入 [modules.txt](../scripts/browser_worker/modules.txt)。

升级时请结束旧服务，关闭旧页面，重新启动后再打开。已运行的 Worker 不会热更新。`--open-chrome` 在端口已有工作区服务时会直接打开旧页面。

## 启动

先准备一个独立的 Box-Agent 测试目录和一个单独的工作区。测试目录的 `config/config.yaml` 顶层需有测试模型名 `model` 和固定的 `api_base` 值 `https://code-test.xiaohuanxiong.com/api/web/llm/v2`。由测试环境登录流程写入同目录的 `auth.json`。登录文件缺失时页面可打开，模型不可用。不要使用生产配置。

将示例里的目录替换为实际路径。从 Box-Agent 根目录执行以下命令。

```powershell
uv run python scripts/browser_worker/start.py --web-root ../chrome-dist --workspace D:/demo/work --test-profile D:/demo/test-profile --open-chrome
```

省略 `--open-chrome` 可自行访问 [本机页面](http://127.0.0.1:8765/)。可用 `--port` 修改端口，用 `--bash` 指定 Git 安装目录下的 `usr/bin/bash.exe`。保持终端运行，用 Ctrl+C 退出。按需将启动命令保存为个人脚本，勿提交本机配置。

## 本机会话

在侧栏选择已有会话继续提问，或新建空白任务。Chrome 会按工作目录记住最后选择的会话。刷新或重新打开网页时，使用相同的 Chrome 个人资料、网页地址（含端口）和工作目录。未登录也可以查看已保存的历史。

- 会话记录只存入当前浏览器的 IndexedDB。没有历史读写接口或云端同步。其他浏览器、其他个人资料和不同端口各自保存历史。清除该站点数据会删除历史，无痕窗口关闭后不会保留历史。旧版仅在内存中的对话无法找回。
- 首次打开时 IndexedDB 从第 1 版升级到第 2 版，保留原有会话和消息。旧会话首次续聊时，Worker 将已有消息导入原生 Session Log。旧版本未记录的事件和文件无法补回。升级后旧版页面不能读取新版数据库。
- Worker 在私有内存文件系统中运行。主会话和子会话的 Session Log、工具结果文件、技能快照等与页面记录在同一事务提交。续聊用原生日志恢复上下文，侧栏展示按轮次保存的记录。启用记忆时，记忆文件跟随当前浏览器会话，其他会话和桌面端不会共享。
- 提交问题、工具调用前后、命令审批和一轮结束时保存进度。刷新不会重新执行命令，旧审批只能查看。中断时可能丢失尚未保存的流式文字。未收到结果的工具标为结果未知，续聊前请核对实际文件和进程。
- 同一会话同时只允许一个页面写入。遇到会话占用或版本冲突，请等其他页面完成后重新打开该会话。若浏览器阻止存储或磁盘空间不足，请先解决存储问题，再重新打开并核对已保存的内容。

## 模型与权限

输入框旁的模型菜单读取测试环境的可用模型和思考选项。选择按工作目录和会话保存在当前站点的 localStorage，下一轮开始生效。不会修改客户端配置。已选模型不可用时，请重新选择。模型请求会发送本轮提示、对话上下文和相关工具输出，请使用独立测试文件，避免处理敏感数据。

浏览器中的 Agent 管理权限，首次使用时默认选择**扩展文件权限**。标准和扩展两种选择保存在当前站点的 localStorage，加载页面时读取，已打开的其他页面不会自动切换。完全访问仅在当前页面生效，刷新后恢复上一次保存的标准或扩展模式。

| 模式 | 普通文件访问 | Bash 命令 |
| --- | --- | --- |
| 标准 | 工作区和已授权范围内可用。超出范围时，支持授权的工具可请求指定目录权限 | 普通命令按工具规则执行，高风险命令每次单独确认 |
| 扩展文件权限 | 可访问工作区外的普通目录 | 普通命令按工具规则执行，高风险命令每次单独确认 |
| 完全访问 | 需二次确认，可访问工作区外的普通目录 | 不再逐条确认高风险命令，工具的硬性限制仍然生效 |

- 目录授权可以仅限本轮，或授予当前会话。会话授权只保存在当前页面的 Worker 内存中。同一工作目录下切回原会话仍可使用。刷新、重开页面、更换工作目录或切换权限模式后需重新授权。历史中的审批结果只供查看，不能恢复权限。
- 同一页面、同一会话和权限模式下，连续多轮可复用本机 Jupyter 内核。切换权限模式时，Worker 会尝试释放该会话的本机资源。若另一页正在运行该会话，切换不会抢占它。刷新、换页或更改模式后，下一轮执行前须确认原会话资源已释放，未确认时不会复用旧进程。保存的随机标记只用于判断是否需释放资源，不包含权限模式或授权信息。
- Worker 根据执行端返回的真实路径判断目录范围，在浏览器内逐个处理审批。拒绝或等待超过 120 秒时，不会发送该工具的执行请求。关闭页面后，已发出的操作仍可能产生副作用，请先核实文件和进程再决定是否重试。
- **Bash 和 Python 直接以当前用户权限运行，没有系统级隔离。** 静态路径和命令检查无法覆盖任意程序的动态行为，浏览器审批也不能防止绕过网页直接调用本机服务。右侧文件预览仍只显示当前工作区内的文件。

## 运行范围

- Chrome Worker 使用 Pyodide 加载与本地 ACP 相同的 `AgentSession.open`（`profile="acp"`）、`AgentService`、工具引擎和 `SubAgentTool`。系统提示组装、工具发现与选择、上下文压缩、子任务调度、用户确认和会话恢复都在 Worker 内完成。页面通过 Worker 消息交互，不启动桌面 ACP 进程。用户澄清和选项问题以文字显示，下一轮输入答案继续。
- 本机服务只监听回环地址，校验测试模型和登录状态，转发 Worker 提供的模型请求及工具声明。文件、Bash、Jupyter 和 MCP 在本机执行，服务返回实际路径、可用工具、技能内容和执行结果。工具声明本身不能授权执行。登录凭据留在本机服务。
- 测试配置 `config/config.yaml` 的顶层参数包括 `enable_memory`、`enable_memory_extraction`、`tool_interface_version` 和 `sub_agent_token_limit`。`tools` 下可设置 `enable_file_tools`、`enable_bash`、`enable_todo`、`enable_sub_agent`、`on_demand_tool_exposure`、`enable_skills` 和 `enable_mcp`。按需加载时，工具可能要经 `tool_search` 发现后才能使用。接口第 2 版通过 `call_tool` 和返回的 `tool_ref` 调用这类工具。
- 启用技能后，本机服务发现仓库内置技能及测试目录中的 `skills`、`connectors/skills`。启用 MCP 后，服务从测试目录的 `config/mcp.json` 启动已启用的本地进程或连接远程服务，缺少配置时不加载示例。请仅保留可信服务。三种模式下，每次调用 MCP 工具都需批准，参数可能发送给第三方。修改技能或 MCP 配置后重启服务。
- 子任务沿用父任务的模型、文件权限和审批通道，受原生工具委派规则和写入范围约束。仅能使用父任务实际提供且允许委派的工具和技能。子任务的 Python 执行使用独立的本机 Jupyter 内核。重载页面不会恢复进程、进行中的任务或临时授权。
- 同一工作区的不同会话可并行执行，仍会访问同一批工作区文件。同一会话一次只运行一轮。准备、执行或释放操作期间不能切换工作区。其他页面切换工作区后，旧页面需重新加载。网页没有桌面端的定时任务、MCP 配置窗口、Obsidian 和图片生成工具。不会载入桌面用户的自定义 Hook 或插件配置。

## 验证边界

从 Box-Agent 根目录运行本机服务和 Worker 测试。

```powershell
uv sync --frozen --extra dev
$env:PYTHONUTF8 = '1'
$env:BOX_TEST_GIT_BASH = '1'
uv run --no-sync python -m pytest tests/test_browser_host.py tests/test_browser_host_execution.py tests/test_browser_parallel.py tests/test_browser_model.py tests/test_browser_capabilities.py tests/test_browser_child.py tests/test_browser_worker.py tests/test_session_log.py -q
```

本机服务测试检查同源限制、路径解析、工具目标、跨会话并行、取消隔离、断开后恢复和模型请求路由。能力测试使用临时配置、本地模拟 MCP 进程及模拟子任务模型。测试使用临时文件、模拟的目录对话框和模型传输，不需要登录。Windows 默认跳过真实 Git Bash 用例。上述环境变量启用它，需要在默认位置安装 Git for Windows，且允许 MSYS 创建 Windows 命名对象。该用例检查 `python` 和 `"$BOX_AGENT_PYTHON"` 是否都指向服务使用的解释器。

Worker 测试检查内核打包、权限切换、目录授权、命令审批、工具回传、取消、会话恢复、保存失败和测试配置。Node 可加载 Playwright 时，设置 `$env:CHROME_PATH` 为 Chrome 可执行文件路径，执行以下命令。

```powershell
node --test scripts/browser_worker/history.test.cjs
node scripts/browser_worker/smoke.cjs ../chrome-dist/runtime
```

两项检查均使用真实 Chrome 和 IndexedDB。第一项验证旧库升级、事务回滚、二进制文件和并发写入。第二项模拟本机接口及模型，启动真实 Pyodide Worker，检查按需发现与调用、原生父子会话记录、审批拒绝后继续、取消、权限切换时的资源回收，以及记忆写入和刷新后读取。

验证真实链路需要使用已登录的测试目录启动页面，在独立工作区请求读取已知内容。切到标准模式，要求列出工作区外专用测试目录中的文件，核对审批范围、返回结果以及重新打开会话后的记录。模拟测试无法证明网关登录、本机工具或界面集成正常。
