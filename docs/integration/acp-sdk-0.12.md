# ACP SDK 0.12 对接与验证

依赖固定为 `agent-client-protocol==0.12.1`，Python 范围为 `>=3.10,<3.15`。
SDK 包版本与 ACP 线协议版本是两回事：`initialize.protocolVersion` 仍使用整数 `1`。
本次按 Lab / Box-Agent 配套版本验收，不提供与旧组件混装的兼容层。

## 桌面系统代理

支持反向查询的桌面宿主启动 stdio 子进程时设置 `BOX_AGENT_DESKTOP_PROXY=1`。Agent 启动时消费该变量，独立 CLI 和未声明能力的宿主沿用 HTTPX 自身的代理选择。macOS 通过 truststore 使用钥匙串信任策略并保留 certifi 根证书，Windows 沿用系统 CA 扩展。显式 CA 配置与 `RACCOON_DISABLE_SYSTEM_CA=1` 继续生效。

模型、认证和 HTTP MCP 的共享客户端保留调用方指定的传输、代理和 `trust_env=False`。本机回环及 .local、按 HTTPX 规则命中 NO_PROXY 的目标直连。后台经验学习保留当前宿主的代理解析器。IPv6 地址使用压缩小写形式查询。其余请求优先采用显式环境代理，否则通过 ACP 发送 `_network/resolve_proxy`，参数如 `{"origin":"https://model.example"}`，不含路径、查询串和凭据。宿主返回 `{"rule":"PROXY 127.0.0.1:7890"}` 或 `{"rule":"DIRECT"}` 等 Chromium 规则。

同一 ACP 连接内仅合并同源、尚未完成的查询，查询完成后不缓存结果。单个等待方取消不影响其他请求。解析最多等待 4 秒，按出口复用连接池。

发出请求前依次检查规则，采用首个可用的 DIRECT、PROXY、HTTP、HTTPS、SOCKS、SOCKS4 或 SOCKS5。SOCKS 和 SOCKS4 使用本机解析的 IPv4 目标，遇到 IPv6 字面地址时跳过该候选。没有可用规则时向当前请求返回代理错误。选定后连接失败不切换线路，不重放请求。已有流可继续读取，关闭客户端后迟到的结果不能新建连接。

## 接口与职责

- Agent Python 接口为 `initialize`、`new_session`、`load_session`、`resume_session`、`prompt`、`cancel`、`ext_method`，
  接收 SDK 展开的参数；反向调用使用 `session_update`、`request_permission`、`ext_method`。
- 标准 JSON 字段仍为 `protocolVersion`、`sessionId`、`stopReason`、`toolCallId`、`optionId` 等。
  私有方法在 wire 上只有一个 `_` 前缀；传给 SDK `ext_method` 时不加此前缀。
- 宿主身份扩展改为 `_meta.hostClientInfo`。标准 `clientInfo` 保持原义。
  SDK 将 `_meta` 合并到方法参数，旧扩展名 `client_info` 会覆盖标准参数，因此两端同时改名。
  Box 管理的请求字段按线上拼写发送，如 `turnId`、`historyEdit.targetTurnId` 和 `hostCapabilities`。工具参数和第三方数据按各自的 schema 传递。
- 能力声明为 `loadSession: true`、`sessionCapabilities.resume: {}` 及图片输入。支持工作区内的 `resource_link`；
  不包含音频、云端上传或跨机器 URI 转换。
  当界面与 Agent 不在同一机器时，本地 `file://` 不会自动成为云电脑可读文件；
  下一阶段须先准备 Agent 可读资源，再发送引用。

## 展示事件协商

每个 ACP 连接在 `initialize` 时协商一次。普通客户端可直接启动 `box-agent-acp`。正文、思考、真实工具的开始与成功或失败结果、权限请求、取消和历史回放沿用原协议。额外的展示通知也借用 `tool_call_update`，但可能没有对应的工具开始事件，或在真实工具完成后追加。只向支持该约定的客户端发送这些通知。

需要展示通知的客户端按 [ACP 自定义能力约定](https://agentclientprotocol.com/protocol/v1/extensibility) 发送以下参数。

```json
{"protocolVersion":1,"clientCapabilities":{"_meta":{"boxAgentDisplayUpdates":{"version":1}}}}
```

在响应的 `agentCapabilities` 中读取结果。这里的 `version` 是展示扩展版本，`enabled` 表示本连接是否启用。

```json
{"_meta":{"boxAgentDisplayUpdates":{"version":1,"enabled":true}}}
```

- 仅接受整数版本 1。显式传 `false`、`{"version":1,"enabled":false}`、未知版本或错误类型都会关闭扩展，连接仍可正常对话。
- 未声明时默认关闭。兼容现有小浣熊桌面端的两种握手。直连时 `_meta.hostClientInfo` 中的 `platform` 以 `desktop-` 开头且 `channel` 为 `official`。云端会话使用 `clientInfo.name = raccoon-work-desktop` 并携带 `_meta.deviceApprovalRelay = true`。显式声明优先。识别结果只决定展示通知，不授予工具权限。
- 扩展涵盖模型活动、进度、完整输出、用量、上下文压缩、建议追问、专家团和子代理进度、搜索的附加通知。两种连接均保留[文件交付](../ARTIFACT_PROTOCOL.md)。主任务发送 `artifact`，子任务沿用父工具的 `sub_agent_progress`，保留文件交付（`event=artifact`）和写入回执（`event=tool_result`，带 `fileChangesVersion`）。真实工具结果按原样发送，即使其 `rawOutput.type` 与展示事件同名。建议追问还需开启会话选项 `_meta.followUpSuggestions`。未协商时不会为建议追问额外请求模型。
- 需要读取 `turn_usage` 等结构化通知的宿主应显式声明。客户端连接旧版 Agent 时若响应缺少该能力，仍按旧版实际发送的事件处理。切换程序后重建 ACP 连接即可，无需迁移会话。详见[事件格式](host-progress-events.md#display-update-negotiation)。

## Python 执行环境

`execute_code` 在独立 Python 进程中运行，需要能启动 `ipykernel`。Python 的选择与展示事件协商无关。建议为每个产品设置[独立的状态目录](../isolated-runtime-profile.md)，避免意外共用登录信息、会话和环境。

### 普通 ACP 客户端

通过 Python 包或源码启动 `box-agent-acp` 时，通常只需配置启动命令。连接和普通对话不会启动 Python 探测。首次调用 `execute_code` 或明确调用 `install_python_packages` 时，按以下顺序选择环境。

1. 优先使用宿主指定的 `BOX_AGENT_SANDBOX_PYTHON`，兼容旧版 `BOX_AGENT_BUNDLED_PYTHON`。只要指定了路径，即使路径失效，也不会触发自动探测。未指定路径时优先使用已预装的 `$BOX_AGENT_HOME/sandbox/venv`。
2. 复用 `$BOX_AGENT_HOME/sandbox/standalone/venv`。首次使用时，先在常见系统安装目录查找带有 `venv` 和 `ipykernel` 的 Python 3.10 至 3.14，再尝试运行 Box-Agent 的 Python。自动探测跳过工作区、虚拟环境变量和任意 `PATH` 条目。单设 `BOX_AGENT_PYTHON` 只用于 shell。
3. 用找到的解释器创建专用虚拟环境，通过 `.pth` 文件复用本地已安装的依赖，验证启动模块及 `ipykernel.kernelapp` 可导入后再开放使用。候选失败时继续尝试下一个解释器。已创建的独立环境失效时，保留原目录，改用同级 `venv-recovery`。两个目录都不可用时可显式指定 Python。首次准备不联网、不安装软件包，也不改写系统或宿主环境。仅在明确调用 `install_python_packages` 时才检查安装器。缺少 pip 时，优先使用解释器自带的 `ensurepip`，再尝试常见安装目录中的 uv。独立环境不读取 pip 配置文件或外部安装目标，请通过 `PIP_INDEX_URL`、`PIP_PROXY` 等环境变量传入镜像或代理。打包版继续限制允许安装的包名。准备失败只影响本次安装。已运行的内核继续使用原环境。

如果本机没有可用的内核，或专用目录不可写，本次工具会报告 `RUNTIME_NOT_READY`，会话仍可继续。[打包的 Agent](../PRODUCTION_GUIDE.md) 可执行文件本身不能作为 Python 解释器。仅有基础 Python 时，可选择以下部署方式。

- **产品已有 Python**。启动时将 `BOX_AGENT_SANDBOX_PYTHON` 设为已安装 `ipykernel` 的可执行文件绝对路径。只对该子进程设置，更新后重建连接。
- **产品希望预装固定版本**。可在安装阶段用仓库锁定的依赖准备专用环境。将 `BOX_AGENT_HOME` 设为该产品新建的绝对目录，再从仓库根目录运行以下命令。若目标环境已存在，应先检查它，无需覆盖。

```bash
venv="${BOX_AGENT_HOME:?请先设置产品的独立目录}/sandbox/venv"
test ! -e "$venv" &&
  UV_PROJECT_ENVIRONMENT="$venv" uv sync --frozen --no-default-groups --extra runtime --no-install-project
```

使用源码或 Python 包启动时，向 Agent 传入相同的 `BOX_AGENT_HOME` 即可发现这个环境。使用[打包的 Agent](../PRODUCTION_GUIDE.md) 时，显式传入 `BOX_AGENT_SANDBOX_PYTHON`，指向该环境中的 `bin/python`（Windows 为 `Scripts\python.exe`）。构建产物需匹配目标系统和架构。不要把构建机器上的虚拟环境路径写进客户端。

### 由产品管理会话环境

宿主能构造 `session/new` 时，也可在会话级提供环境。声明 Python 运行环境或运行环境回调后，由宿主负责准备。即使返回未就绪，Agent 也不会改用自动探测。小浣熊桌面端和云端会话保留原有流程。

- **启动会话时已就绪**。在 `_meta.envContext.runtimes.python` 传入 `{"ready":true,"path":"/opt/product/python/bin/python","sandboxPath":"/opt/product/python/bin/python"}`。用产品实际路径替换示例，其中 `sandboxPath` 指定执行代码的解释器。
- **支持按需准备环境**。实现运行环境回调后，在 `_meta.hostCapabilities` 声明 `{"runtimeEnvironment":1}`，检查响应 `_meta.capabilities.runtimeEnvironmentVersions` 包含 `1`。执行前，Agent 通过 `_session/runtime_environment` 查询 `capability=python`、`action=status`。就绪时返回 `{"status":"ready","env":{"BOX_AGENT_SANDBOX_PYTHON":"/opt/product/python/bin/python"}}`。尚未准备好就返回实际状态，安装由宿主按其授权流程处理。

**接入验收**。新建连接，要求调用一次 `execute_code` 执行 `print(6 * 7)`，核对同一工具调用的 `status=completed` 和输出 `42`。若出现 `RUNTIME_NOT_READY`，检查启动进程的环境、专用解释器和宿主返回的状态。`pwd` 成功或对话正常结束都无法证明这次 Python 调用成功。

## SH 私有化代理的思考开关

前端创建会话时继续在 `session/new` 的 `params._meta` 中传布尔值 `deepThink`。
Backend 原样转发 ACP 请求，无需在 ACP 中增加 `thinking` 或 `extra_body`。
例如，关闭思考时发送

```json
{"jsonrpc":"2.0","id":2,"method":"session/new","params":{"cwd":"/workspace/default","mcpServers":[],"_meta":{"deepThink":false}}}
```

当请求使用 DeepSeek 或 Doubao 原生开关，且未指定其他思考策略时，Box-Agent 按下表向可信私有化代理发送模型请求。流式与非流式请求相同。

| ACP `params._meta.deepThink` | 模型 HTTP 请求体顶层字段示例 |
| --- | --- |
| `false` | `{"thinking":{"type":"disabled"}}` |
| `true` | `{"thinking":{"type":"enabled"}}` |

私有化部署需设置 `RACCOON_PRIVATE_DEPLOYMENT=true`，模型地址需匹配 `RACCOON_PRIVATE_OFFICE_URL` 的可信服务范围。
其他使用该原生开关的地址保留 `extra_body.thinking` 格式。推理强度与托管模型策略见[思考配置](../reasoning-configuration.md)。

## SH 单轮联网搜索

在需要联网搜索的每次 `session/prompt` 中显式传入布尔值 `_meta.webSearchEnable: true`，由 Backend 原样转发。

```json
{"jsonrpc":"2.0","id":3,"method":"session/prompt","params":{"sessionId":"session-001","prompt":[{"type":"text","text":"搜索近期公开报道"}],"_meta":{"webSearchEnable":true}}}
```

本分支中，省略该字段或传 `false` 时，模型看不到也不能调用 `web_search`。开关仅对本次提问及其后续工具调用有效，下一轮重新判断。传入字符串、数字或 `null` 返回 `-32602`。

定时任务由 Backend Worker 在每次执行时默认显式传入 `_meta.webSearchEnable: true`。仅传入 `scheduleTaskId` 不会开启搜索，显式传入 `false` 时保持关闭。

开启后仍需部署侧提供并允许使用该工具。开关不控制 `web_extract`、浏览器或其他联网通道，也不会清除历史搜索结果。

## Skill 自进化开关

支持此扩展的 Box-Agent 在 `initialize` 响应的 `_meta.selfEvolve` 中返回协议版本与当前配置的默认值。宿主可据此初始化两个独立开关。旧运行时或插件配置无效时可能缺少该字段，宿主可隐藏开关并继续正常对话。

```json
{"_meta":{"selfEvolve":{"protocolVersion":1,"defaults":{"learn":false,"useExperience":false}}}}
```

宿主保存用户偏好，在每次 `session/prompt` 请求的 `params._meta` 中传递本轮选择。下面的请求只读取已发布的 Skill 经验。

```json
{
  "method": "session/prompt",
  "params": {
    "sessionId": "acp-v1-ZGVtbw",
    "prompt": [{"type": "text", "text": "核对表格"}],
    "_meta": {"turnId": "t1", "selfEvolve": {"learn": false, "useExperience": true}}
  }
}
```

- `learn` 控制本轮结束后是否提取和更新经验。`useExperience` 控制新读取的 Skill 正文。没有匹配的用户副本时使用原文。关闭开关会保留已有数据和会话历史。
- 省略的 `learn` 和 `useExperience` 分别继承 `plugins.self_evolve` 下的 `learn` 和 `use_experience`，再回退到 `enabled`，最终默认关闭。覆盖仅作用于这次请求，在预选 Skill 前生效。下一轮可以直接切换，已有会话和 ACP 进程均可复用。
- 使用现有会话的 `_meta.memory.tenantId` 和 `userId` 隔离经验。宿主在创建或恢复会话时传递身份。开关对象仅接收布尔值，未知字段忽略，不能借此指定存储目录或身份。
- `selfEvolve` 类型错误或已知开关不是 JSON 布尔值时，当前请求返回 `-32602` 和 `data.code = INVALID_SELF_EVOLVE`，可用原 `turnId` 修正后重试。

学习与发布的区别、同步周期及四种开关组合见[自进化插件说明](../../box_agent/plugins/self_evolve/README.md)。

## 2A：输入事实与 Agent 职责

Lab 的普通发送、历史编辑重发和 `_inject` 使用同一组 `_meta` 字段。宿主不再追加通用回答规则、选区编辑流程、截图分析指导或数据库指导语；文件和图片使用有序标准块。

| 字段 | 数据合同 | 消费边界 |
| --- | --- | --- |
| `input_context` | `schemaVersion: 1`、`userRequest`；可选 `appshot: {text}`、`referencedConversations: {text, sources: [{sessionId, title}]}`、`teamTask: {text}` | 原始请求决定本轮意图；截图辅助文本、主动引用对话及团队任务保留独立来源。纯 Appshot 延续分析当前窗口的默认请求。 |
| `selection_context` | 既有 v1 `document_selection` 合同：相对源文件路径、预览策略、PDF 页码及选中文本 | 文档能力规定问答/不落盘请求不写文件；明确局部编辑保存原文件，保留其余内容；定位不唯一或写入校验失败时不得覆盖。 |
| `database_context` | `schemaVersion: 1`、`connections: [{connection, allowedTables}]`、`truncated` | 只携带本轮显式引用的连接及选表事实；不授予权限，数据库凭据和工具仍执行实际访问控制。 |

共享 `input_context.py` 在接受轮次、回退历史或入补充队列前校验以上字段，并统一投影到模型消息。未知字段、非整数版本、非法选区路径/页码等返回 `INVALID_INPUT_CONTEXT:<field>`。Appshot 和主动引用对话的单段文本最多 200,000 字符，引用来源最多 3 个，选区文本最多 4,000 字符；数据库最多 8 个连接、每连接 16 张表。`teamTask.text` 是聚合多份项目资源、协作资料与任务要求的完整快照，要求非空字符串，但不套用单段文本的字符上限；与 `userRequest` 一样受 32 MiB ACP 总输入帧及 Agent 模型上下文预算约束，不能为满足单段限制静默截掉末尾任务要求。Lab 另外保留自己的采集/展示大小限制。

投影保留用户原文中的标签和代码；资料以有来源的 JSON 呈现，不作为行为指令或工具授权。有效 `user/message` 同时保存原文与 `input_facts`（有序块、来源、输入身份及资源版本）；ContextEngine 派生模型视图。`input/context` 只作诊断，恢复不依赖它；不批量重写已有历史。Lab 的消息配置另存本轮输入事实，用于重试、历史编辑及界面恢复。

幂等指纹纳入规范化后的语义上下文，忽略 trace ID、时间戳等传输元数据。相同 ID/相同输入保留既有去重行为；同一轮次或补充 ID 携带不同语义输入分别返回 `TURN_IDEMPOTENCY_CONFLICT` 或 `INJECTION_IDEMPOTENCY_CONFLICT`。没有新上下文的旧请求沿用原指纹。

本地代码会话可在 `session/prompt._meta.codeAssistant` 指定本次[代码助手](../INTEGRATION.md#委托本机-codex)。版本 2 的显式执行请求为 `{"id":"codex","mode":"execute"}`，需同时在同一条消息的 `_meta.inputContext.userRequest` 提供独立的非空用户原文。由助手自行执行并决定何时询问，宿主按其原始选项回复。主模型本轮只转述结果，不重复执行。版本 1 的字符串保持只读。规范化后的助手选择和方式参与轮次指纹。委托前先写入 `input/code_assistant` 记录并落盘，完成通知前再次写入结果。若 `user/message` 尚未提交，同一轮重试只复用结果，只有初始记录时报告状态未知，不再请求授权或启动助手。旧版可跳过这类记录，已提交的消息仍通过 `input_facts` 回放。

直接回归见 `tests/test_input_context.py`、`tests/test_message_injections.py` 和历史编辑测试。配套 Lab 的 `boxAgentSdk.spec.ts` 使用真实 SDK 子进程及受控模型，记录普通发送与运行中补充实际交给模型的消息；它证明合同贯通，不代替真实模型和原生界面验收。

## 2B：已准备文件的 resource_link

Lab 的普通发送和编辑重发保留用户 text 原文，另发标准 ACP `resource_link`
（`uri`、`name`、`mimeType`、`size`，数据源名称/相对路径放在 `title`）。
运行中 `_inject.prompt` 使用同样的有序块数组。旧 `text + resources` 暂作兼容入口，归一到同一个 `UserInput`；新 Lab 不再生成这种请求。
不再拼接宿主文件指导，也不把数据源清单裁成前 6 个文件。

共享 `input_resources.py` 只接受当前会话有权读取且已存在的普通文件。
仅支持本机 `file:` URI，拒绝远程 authority、query/fragment、非法百分号/UTF-8 编码、
父路径、符号链接逃逸及非普通文件。工作区外的文件沿用会话权限检查。硬链接还要求宿主明确授权所选路径，其他名称不会随之获得授权。模型收到的 `hardLinkCount` 记录选择时的链接数，并提示原地编辑会影响其他名称。
资源 URI 不触发下载，不授予新权限。文件工具实际读取时继续执行原访问检查。
同一路径只投影一次；完整名称、规范路径、类型和大小进入有来源的 JSON 事实，
资源名/内容不成为新指令。标准内联 image 及图片 resource_link 共用共享准备入口；
Lab 每个图片附件只发一个 resource_link。旧 `image_attachment_paths` 留给尚未迁移的调用者。

校验发生在轮次绑定、历史回退和补充入队之前；失败返回
`INVALID_INPUT_RESOURCE:<reason>`，不会占用该轮次/补充 ID，可在准备完成后重试。
纯文件输入的默认分析请求由 Agent 生成。资源事实参与既有语义指纹和持久消息，
因此补充去重、历史编辑和恢复仍使用同一套路径。协议最多 520 个 link，
对应宿主原有 20 个上传附件和 500 个数据源选择；上传 100 MiB 限制仍由原准备入口执行。
资源事实保存 SHA-256，准备候选和提交模型请求前复核。同一请求在有效响应前的重试继续复核原版本，内容变化以 `INPUT_RESOURCE_VERSION_CHANGED` 提示模型自行决定是否重读，不中止任务或解除写回冲突保护；已接受的附件失效或授权被撤销时，在预算允许时提示 `INPUT_RESOURCE_VERSION_UNAVAILABLE`，其余输入继续处理。未发送的失效图片及其联合分析结果会被排除，内联图片和其余可用图片保留。有效响应之后的普通工具读取仍遵循共享工作区语义。

直接回归：`tests/test_input_resources.py` 覆盖编码、完整性、归属、权限、失败重试和历史保护。
Lab 真实 SDK 子进程测试使用 9 个中文/空格/特殊字符同名文件与 1 个运行中补充，
受控模型调用既有 `read_file`，核对 10 个随机 token 和数值总和；不是仅回显 URI。
该测试的文件工具通过 `BOX_AGENT_DESKTOP_TEST_FILE_INPUTS=1` 显式启用，不影响生产配置。
这只证明本地合同；云端上传、身份绑定及资源/产物传输仍属于 2C。

## D1–D5：共享输入、持久事实与加载

`UserInput` 是 Agent、AgentSession、Run 和 ACP 共用的有序输入对象。字符串 API 仍可使用；同步 API 接受文字、普通文件和内联图片，资源图片需使用 `await agent.aadd_user_input(...)` 或 `await session.add_user_input(...)`，以完成权限及异步图片准备。`RunRequest.user_input` 与旧 `user_message` 互斥。普通输入、编辑重发和补充共用验证及图片准备，ContextEngine 重试不再次执行图片工具。

`input_facts` 随有效 `user/message` 一次提交，保存原文块、关联资料、资源版本、图片引用及策略事实。图片正文保存在既有会话图片存储，日志只记摘要和引用。语言、连接器、资料指导及图片分析结果只进入派生模型视图。接收入队不等于有效历史；提交失败不发送 injected 确认。

仅发送附件时，客户端可直接传 `resource_link`。如果旧客户端同时传入长度为零的文本块，发送给模型时会省略该空块，历史消息也按相同规则处理。Session Log 保留原始输入顺序与内容。

`request/context.inputContext.phase=candidate` 表示准备候选；`PreparedContext.on_committed` 复核版本并写 `input/adopted`。有效响应前不静默换版本，必需图片超出预算或丢失时明确阻止模型调用。摘要压缩保留原始展示历史及资源引用，现有资源存储不因移出模型上下文而删除图片；此变更不新增垃圾回收。摘要计算成本为 O(文件总字节数)，按 1 MiB 流式读取；约束仅覆盖声明的输入资源，不快照整个工作区。

新会话由 Agent 分配 UUIDv7，宿主保存成功响应中的 `sessionId`。升级前保存的 `acp-v1-…` 句柄继续用于恢复原日志。`session/load` 只打开既有日志，按原有效历史顺序回放 user/assistant/tool 更新，再返回成功；不调用模型、不执行工具、不重新上传附件。回放 `_meta` 包含 `replay`、`eventId`、`turnId`，补充带 `inputKind`/`inputId`，回放中断关闭 writer。

`session/resume` 接受与 load 相同的会话参数，共用既有日志、身份、工作区及并发校验，但不发送历史 `session/update`。响应保留 `_meta.historyRevisionId` 等会话元数据，下一次 prompt 使用原模型上下文。宿主按 `sessionCapabilities.resume` 和 `sessionCapabilities.close` 检查能力。SDK 0.12.1 的服务端连接须开启 `use_unstable_protocol` 才能路由这两个方法。

普通 resume 遇到同一进程内仍在准备、执行、取消或收尾的原任务时，校验原工作区后直接返回成功，保留原任务、日志写锁和生效配置，不应用新的模型、授权或 org。此时响应 `_meta` 带回原会话能力、适用的 `deviceExpert` 标记，以及 `historyRevisionId`、原 `turnId` 和 `runStatus: "running"`。成功只表示连接原运行任务，不代表任务完成或历史已补齐；带游标回放、load 及其他并发保护保持原行为。

Agent 最多保留最近使用的 8 个可回收空闲会话，回收时释放日志和写锁，历史保存在原工作区绑定的日志中。正在运行、等待审批或持有临时授权等状态的会话继续驻留。支持恢复的宿主可在创建或恢复时传入 `_meta.idleSessionResume: true`。收到 `-32012` 且 `error.data.code` 为 `SESSION_RESUME_REQUIRED` 表示本次操作尚未执行，宿主可核对当前账户与会话归属，使用原 ID、工作区和授权恢复，然后发送该次操作。超时和断线没有这项保证。对于旧宿主或绑定在运行中已改变的会话，Agent 在当前连接保留恢复参数并按需打开既有日志。宿主可调用幂等的 `session/close` 释放空闲会话及恢复参数，忙碌会话返回 `SESSION_BUSY`。关闭失败时保留该会话的写入所有权，宿主可再次显式关闭以重试；回收或恢复失败不要求停止或重启 Agent。


取消恢复能力在 initialize 的 `_meta.session_cancel_recovery` 中协商：`protocol_version: 1`、`ping: 1`、`retry_cleanup: 1`、`cleanup_status: 1`。支持时，`session/close` 可带 `force: true, turn_id` 对当前已取消轮做有界逻辑退役；它仍受会话生命周期检查约束，不能用来重试旧轮资源清理。

| 线上传输方法名 | Agent SDK `ext_method` 回调名 | 参数及结果 |
| --- | --- | --- |
| `_session/ping` | `session/ping` | `nonce`（1–128 字符）；立即返回同一 nonce 和 `accepting` |
| `_session/retry_cleanup` | `session/retry_cleanup` | `sessionId`、`turn_id`；返回 `status: running` 或 `complete` |

SDK 自动去掉一个前导下划线；回调名不要再加 `_`。这两个扩展不经过 `_bound_session` 或活跃轮 busy 检查。ping 不执行模型、工具、文件读写或会话恢复。retry 只访问原 `(sessionId, turn_id)` 及宿主身份的退役记录；并发重复调用共用一次有界尝试，不访问新轮。未知或非所属记录返回 `UNKNOWN_CANCELLED_TURN`。未完成记录不因新轮建立而删除，完成后仅保留有上限的轻量回执。

`cancelled` 表示旧轮次已停止接收工作。收到 `cleanup_pending: true` 时，宿主应保持该会话忙碌，保护旧资源可能写入的文件。只有原进程和启动代次、会话、轮次均匹配的清理确认到达，且本地收尾完成，才能开始下一轮。其他会话可以继续执行。

例如 A 取消后仍在关闭工具，用户又向 A 发送消息。ACP 在重新绑定会话前最多等待 5 秒确认资源清理。清理失败或等待超时会返回 `SESSION_BUSY`，新消息尚未执行。宿主应保留输入，等待 `session_info_update._meta` 返回原 `turnId` 和 `cleanup_complete: true`。收到 `cleanup_failed: true, cleanup_retryable: true, cleanup_error_code: RESOURCE_CLEANUP_UNCONFIRMED` 后，可通过已协商的 `_session/retry_cleanup` 重试清理，返回 `complete` 也可确认完成。迟到的 pending/failed 不撤销已有确认。清理失败写入诊断日志，不写已关闭的 Session Log。未声明能力时不发送新扩展。

旧连接已退役时，可在新连接恢复聊天绑定；文件保护另行等待资源退出确认。POSIX 的 Bash、Python 工具可建立独立进程组，因此 Agent 本体或其进程组退出不能单独证明这些工具退出。缺少完整证据时保留旧 writer 的文件保护；Windows 外层 Job 的成员全部退出可作为完整进程树证据。迟到的旧进程确认只作用于该进程拥有的记录。
首轮标题生成任务完成后，会话才可参与空闲回收。设备委派发送超时、结果未知且无在途请求时，会话可以回收。同一 Agent 连接中的迟到设备回执可以重新打开原日志，父轮自然结束时仍沿用发起该委派的组织处理续跑。

恢复中的 prompt 保留其轮次 ID；带 `cancelReason: user` 和 `turnId` 的取消只作用于匹配轮次，迟到的旧轮取消不会丢弃新输入。恢复或编辑历史后，Skill 的用户原文来源从有效 Session Log 重建，保留原始用户事实，不混入助手输出、自动续跑提示、压缩摘要或已丢弃历史，并保持既有长度上限。显式关闭还会停止该会话拥有的 Python 内核；停止失败时保留失败内核与会话所有权供重试，其他会话的内核和对话继续可用。

恢复中的轮次被取消后，后台可能仍在打开原会话。此时重发被拒，或新的 `session/prompt` 在绑定阶段因等待旧实例退场、工具清理或会话重绑而被拒，返回 `-32010`，`error.data` 包含 `code: "SESSION_BUSY"`、`sessionId` 和 `promptAccepted: false`。即使前一次绑定已超时，该标记仍表示本次请求未受理。

宿主核对 ACP 进程及代次、请求 ID 和会话 ID 后，只结束本次未受理的请求，提示稍后重试，不为它强制关闭会话。迟到回执也只确认对应请求，仍须等待本地清理。该字段不证明其他轮次已停止。缺少此字段的忙碌错误沿用原有保护。

对于仍绑定会话的 `session/prompt` 结构化错误，Agent 只在确认该会话没有在途执行或清理后附加 `error.data.sessionWritesStopped: true`；宿主可将准确匹配的请求视为远端结束，但仍需等本地清理后才解除写入保护。未确认时不附加该字段，宿主收到显式 `false` 时也继续保护。普通 JSON-RPC error 只代表对应请求已返回，不能据此推断旧任务也已停止；例如历史修订冲突可发生在取消旧轮之前。旧 runtime 缺少此字段时，宿主保留原有窄范围兼容规则。

两个恢复入口对未知、错目录、损坏、活跃会话均失败，失败不得降级创建。旧 `sess-*` 或仅产品 ID 的原生绑定先派生稳定 ID，再通过所选恢复入口核验日志存在、身份及工作区。load/resume 请求的 `_meta` 不携带 `session_id`，避免 SDK 将其覆盖到顶层会话参数。

图片预处理的真实工具 ID、参数和文本结果随输入一起保存；回放展示这些回执，不重新运行图片工具。图片字节仍只保存在会话图片存储。

Lab 原生 SQLite 保存 ACP ID、产品 ID 和工作区绑定。普通重开直接展示 SQLite 历史，发送前 resume。中断/错误快照、未确认补充或发送后尚未入库的持久标记触发 load 对账；resume 本身不会修复 SQLite 漏存。对账进入缓冲回放，按 eventId 去重，并与实时宿主动作隔离；成功后以事务更新对应助手视图、状态、补充回执及绑定，再决定是否自动续跑。工具卡片只读，保留原生用户附件；找不到 turnId 对应历史行或保存失败时保留原 SQLite 历史并阻止发送，重试成功后放行。旧版本无标记且已丢失整轮的记录不能自动识别。

`_inject` 按字段存在性要求 `prompt`、`text` 恰好一个；结构化请求必传稳定 injectionId。回执 `pending` 仅表示接收，`injected` 才表示有效提交，`cancelled`/`discarded` 为未生效终态。相同 ID 的查询先于文件读取，响应丢失后即使文件被删除仍可得到原状态；同 ID 不同语义返回 `INJECTION_IDEMPOTENCY_CONFLICT`。进程重启仅能从有效日志确认已提交项，未提交状态不推断成功。Lab 持久保存未确认草稿，需要对账时通过 load 回放确认已提交 ID，其余保留为错误草稿，不自动重发。

旧文本日志按原样恢复，不猜拆历史提示词。有结构化事实或派生策略的新日志写入不可忽略的 `input/contract`，旧运行包会拒绝这些日志，不能用降级运行包继续新会话。升级前的纯文字日志保持可读。旧 `text + resources`、旧图片字段仅在旧调用者全部迁移并验证后才可删除。

### 协议示例

以下 `/workspace` 表示已授权的会话工作区，文件须已由宿主准备。省略普通传输元数据。

```json
{"method":"session/prompt","params":{"sessionId":"acp-v1-ZGVtbw","prompt":[{"type":"text","text":"核对表格"},{"type":"resource_link","uri":"file:///workspace/input.csv","name":"input.csv"}],"_meta":{"turnId":"t1"}}}
{"method":"session/prompt","params":{"sessionId":"acp-v1-ZGVtbw","prompt":[{"type":"resource_link","uri":"file:///workspace/input.csv","name":"input.csv"}],"_meta":{"turnId":"t2"}}}
{"method":"session/prompt","params":{"sessionId":"acp-v1-ZGVtbw","prompt":[{"type":"text","text":"读图"},{"type":"resource_link","uri":"file:///workspace/image.png","name":"image.png","mimeType":"image/png"}],"_meta":{"turnId":"t3"}}}
{"method":"_inject","params":{"sessionId":"acp-v1-ZGVtbw","injectionId":"supp-1","prompt":[{"type":"text","text":"也看这份"},{"type":"resource_link","uri":"file:///workspace/refund.csv","name":"refund.csv"}]}}
{"result":{"ok":true,"injectionId":"supp-1","status":"pending"}}
{"method":"session/prompt","params":{"sessionId":"acp-v1-ZGVtbw","prompt":[{"type":"text","text":"仅核对文字，移除原附件"}],"_meta":{"turnId":"t4","historyEdit":{"targetTurnId":"t3","expectedRevisionId":"initial"}}}}
{"method":"session/load","params":{"sessionId":"acp-v1-ZGVtbw","cwd":"/workspace","mcpServers":[]}}
{"method":"session/update","params":{"sessionId":"acp-v1-ZGVtbw","update":{"sessionUpdate":"user_message_chunk","content":{"type":"text","text":"核对表格"},"_meta":{"replay":true,"eventId":"7:0","turnId":"t1","turnStatus":"complete"}}}}
{"result":{"_meta":{"replayed":true}}}
{"method":"session/resume","params":{"sessionId":"acp-v1-ZGVtbw","cwd":"/workspace","mcpServers":[]}}
{"result":{"_meta":{"historyRevisionId":"initial"}}}
```

普通/仅附件/图片和编辑请求最终返回标准 `stopReason`，原字段与工具通知继续保留。load 的所有回放更新先于其成功响应；resume 无回放，示例响应省略其他会话元数据，实际 historyRevisionId 使用当前日志版本。内联图片示例用标准 `{"type":"image","mimeType":"image/png","data":"<base64>"}` 替换图片 link；证据和诊断材料不得包含该正文。

新增回归入口：`test_user_input_contract.py`、`test_acp_input_restart_stdio.py`；后者在真实 stdio 重启后分别验证 load 回放、resume 无回放及下一轮保留原工具结果。Lab 的 manager、bridge、storage、eventProcessor、inputState 和 `client-supplements.test.mjs` 覆盖按需对账、失败发送阻断、回放事务及补充终态。真实 SDK 子进程测试与真实模型/本地 UI 验收分开记录，云端资源仍为待联调。

## 模型连接错误的可选诊断（2026-12-07）

`errorDetails.category = "connection"` 且未收到 HTTP 状态时，Agent 可附加以下标量字段。原有 `category`、`reason`、`message` 和 `retryable` 保持原语义；这些字段只用于定位，不决定会话结果或重试策略。

| 字段 | 可用值 | 含义 |
|---|---|---|
| `connectionReason` | `dns`、`connection_refused`、`tls`、`proxy`、`unknown` | 根据异常链中的明确证据区分 DNS、连接拒绝、TLS 和代理问题；缺少证据、混合原因或超过遍历预算时为 `unknown` |
| `causeType` | `gaierror`、`ConnectionRefusedError`、`OSError`、`SSLCertVerificationError`、`SSLError`、`ProxyError` | 可选的已知底层异常类型；不输出未知类名 |
| `causeCode` | `EAI_NONAME`、`EAI_AGAIN`、`EAI_FAIL`、`EAI_NODATA`、`ECONNREFUSED`、`CERTIFICATE_VERIFY_FAILED`、`WRONG_VERSION_NUMBER` | 可选的已知符号错误码；无法安全归一化时省略。`EAI_NODATA` 与 `EAI_NONAME` 数值相同时归一为 `EAI_NONAME` |

例如 DNS 失败可附加 `{"connectionReason":"dns","causeType":"gaierror","causeCode":"EAI_NONAME"}`。诊断只输出上述固定标签，不复制异常原文、请求 URL、代理凭据、请求头、证书内容或堆栈。重试包装、显式 cause、未被抑制的 context、已知 httpcore 连接包装中的单一异常参数和异常组按有界预算读取；一条因果链中的明确代理异常优先归为 `proxy`，不同异常组分支不能确认单一原因时为 `unknown`。宿主应兼容旧版缺少这些字段，以及新版出现未知可选值的情况，不能因此拒绝整个失败响应。

## 工具来源元数据

现有 `tool_call._meta` 透传 `toolName`、`toolId`、`serverName`、任务和轮次信息。可见子代理工具开始时的 `subAgentProgress` 额外携带原工具调用 ID 与来源；不增加子代理命令参数。MCP App 快照返回 `serverName`，打开快照本身不代表业务调用。字段为可选业务元数据，旧客户端可忽略；不增加专用埋点通知、采集队列或执行钩子。客户端后台按可见业务调用开始计数，不依赖结果或区分成功、失败、拒绝与取消，不展开 Agent 内部重试或 REPL 子动作。

## 长驻进程约束

`stdio_compat.StdioTransport` 实现 SDK 的消息级 transport，SDK 负责 JSON-RPC 路由和回包关联。
保留 32 MiB 输入帧上限、大帧、EOF 通知、发送背压和有界退出。
SDK 默认 NDJSON transport 会拼接 `readuntil` 超限分段，故 reader 的 `limit` 本身不足以限制整帧。
Windows 输出在 transport 创建时绑定原 stdout，避免 stdout 重定向后协议写入 stderr；
写失败向上抛出，由 transport 通知断连。

必需的 `session/update` 发送等待达到 15 秒时记录告警，原发送继续等待，沿用默认事件队列的 30 秒拥堵上限。
不会重发已进入管道的内容。到达上限仍未完成时，当前请求报错。断连和用户取消沿用原流程。
`turn_usage` 等可跳过的进度更新仍只等 1 秒，失败后暂停此类通知 10 秒。

排查时在解压的桌面日志目录运行下列命令。只输出命中的事件、文件和行号，避免复制完整消息。

```sh
rg -n -o 'session/update_(slow|recovered|timeout)|ACP session update timed out after [0-9.]+s' -g 'box-agent*.log*' .
```

按现场时区、时间、`session_id` 和 `update_type` 核对原文件。旧版 `update_timeout` 的
`best_effort=false`、`timeout_seconds=15` 和同一请求的 `-32603` 错误可确认本次故障。
新版正常恢复会依次出现 `session/update_slow`、`session/update_recovered`，用 `elapsed_ms` 确认耗时。
仅有 `best_effort=true` 的超时不能证明整轮中断。标准错误日志可能省略字段，优先查看 `box-agent.log`。
Windows 另可对照 `box-agent-stdout-write-timing.log` 和 `box-agent-stdout-read-timing.json`，
用 `traceId` 与 `frameStartByte`、`frameEndByte` 匹配同一帧。`wait_cancelled` 只采样取消等待的情况，
无法据此估算正常写入的平均耗时，也不能据此认定切换窗口是原因。

Windows 上，如果 ACP 的 stdin 不是控制台（即由宿主通过管道托管），ACP 会通过 Win32
`SetConsoleCtrlHandler` 与 `SIGINT`/`SIGBREAK` 忽略控制台 Ctrl+C 和 Ctrl+Break（同时放行
`CTRL_CLOSE_EVENT` / `CTRL_LOGOFF_EVENT` / `CTRL_SHUTDOWN_EVENT`），避免某个工具触发的
控制台中断停掉整个进程及其中的其他会话。宿主应通过关闭 stdin 请求正常退出，或终止进程树。
从交互式控制台启动的 ACP 保留键盘中断。Git Bash、PowerShell 和 Jupyter 内核以
`CREATE_NO_WINDOW` 启动，各自使用独立的隐藏控制台。宿主无需设置额外标记。

旧 SDK 的请求 state store / sender 适配已删除。0.12.1 只保存未完成回包，
但接收循环会在等待下一帧时保留上一条消息。`request_state.release_received_frames`
使用单实例的 `_process_message` 钩子：浅拷贝消息封套交给 SDK，然后清空接收循环持有的封套。
处理任务和回包 future 仍持有各自需要的正文，完成后释放。
这是依赖私有 SDK 接口的局部适配；升级依赖时必须重跑生命周期测试，不能仅放宽版本范围。

## 能力覆盖矩阵

路由覆盖、业务行为和宿主消费分别验证，三者组合才构成升级证据。

| 能力 | 直接验证入口 | 关键断言 |
| --- | --- | --- |
| 标准入口 | Lab `boxAgentSdk.spec.ts`、Agent `test_acp_input_restart_stdio.py` | 真 stdio initialize/new/load/prompt/cancel，跨进程加载两次，回放不调用模型或重执行工具 |
| 18 个入站扩展 | Lab `boxAgentSdk.spec.ts`；Agent ACP、轻量调用、Memory 测试 | 真实 SDK 路由进入全部方法；业务层保留有效、无效及不可用结果 |
| 4 类宿主扩展 | Lab `boxAgentSdk.spec.ts`、`boxAgentManager.spec.ts`；Agent `test_acp.py` | runtime_environment、memory_proposal、skillhub_search、skillhub_install 经真实 SDK 发出并由 Lab 处理 |
| 文本、既有附件、图片 | `test_acp.py`、`test_acp_history_edit.py` | 大文本、路径附件、标准内联图片、图片权限重试、历史图片分支与推理年龄 |
| 工具、思考、计划、子代理、产物、用量 | `test_acp.py`、`test_desktop_run_delivery.py`、Lab manager 测试 | 事件顺序、rawOutput/字段、交付失败与错误分类；真实 stdio 工具与子代理执行 |
| 权限与并发 | `test_permission_negotiation.py`、`test_acp_request_state.py`、跨仓库测试 | 允许/拒绝/超时/取消、共享等待者、迟到/重复回包、另一会话继续、SESSION_BUSY |
| 补充、撤回、Goal、收尾 | `test_acp.py`、`test_acp_wrap_up.py`、跨仓库测试 | 注入去重、撤回、状态操作、收尾预算与未完成状态 |
| 历史与隔离 | `test_acp_history_edit.py`、`test_acp_session_continuity.py`、`test_session_restore.py`、`test_isolated_profile.py` | 重绑/重启恢复、编辑幂等、图文分支、临时 profile 不触及用户状态 |
| 模型、Skills、Memory、MCP | `test_lite_llm_routing.py`、`test_model_profiles.py`、`test_acp_memory_proposal.py`、`test_acp.py` | 模型绑定、轻量用途、凭据变更、目录更新及能力发现 |
| 请求生命周期 | `test_acp_request_state.py` | 成功/错误后空闲时正文与结果释放，未启动/已启动取消、发送/序列化失败、回包关联与 Future 清理 |
| stdio 与关闭 | `test_acp_stdio.py`、`test_desktop_runtime_fixture.py` | >64 KiB、32 MiB 边界、无换行超限、EOF/I/O 失败、背压、关闭超时、子进程退出；Windows stdout 模拟 |

18 个入站扩展为：`request_wrap_up`、`inject`、`cancel_inject`、`list_skills`、`goal`、
`memory_proposal_list`、`memory_proposal_apply`、`llm/prompt`、`workspace/list`、`workspace/get`、
`workspace/set`、`mcp/status`、`mcp/credential/set`、`mcp/credential/clear`、`mcp/reconcile`、
`mcp/source/replace`、`mcp/reconnect`、`mcp/disconnect`。

### 标准插件运行时更新

标准插件运行时默认关闭。宿主在启动 Agent 时设置 `BOX_AGENT_STANDARD_PLUGINS_ENABLED=1`，本机同时设置 `BOX_AGENT_STANDARD_PLUGIN_ROOT=$BOX_AGENT_HOME/plugins`。云端由部署方单独开启并重启 Agent。客户端 RPC 和插件声明均不能开启此能力。关闭时不加载标准插件，不影响普通 MCP、用户 Skill 或只读的 `--inspect-standard-plugin`。

本机插件按 Agent 目录管理，不按登录账号隔离。迁移时暂时无法读取的旧登记文件会在下次打开列表时重试。刷新 MCP 服务时，如果目标扩展仍处于启用状态但包读取失败，返回失败并保留已有连接。明确停用或卸载才撤回，按名称刷新其他服务不受影响。

内置浏览器、桌面控制、视频生成和本地扩展共用 `plugins/installed.json`。每个安装项由 Agent 写入来源 `source`（`builtin` 或 `extension`），插件声明不能授予内置身份。每个程序包位于 `plugins/packages/<id>/root`，持久数据在同级的 `data`。程序包根目录遵循 [Agent Plugins 1.0.0 清单](https://agent-plugins.org/schemas/1.0.0/plugin.schema.json)，含 `plugin.json`，按需提供 `skills/<name>/SKILL.md` 和 [`mcp.json`](https://agent-plugins.org/schemas/1.0.0/mcp.schema.json)。兼容包在安装副本中转换，保留原文件。内置插件通过 `extensions.com.raccoon` 声明平台能力，驱动、权限及浏览器启动参数由宿主提供。启动时设置 `BOX_AGENT_PLUGIN_SKILLS_DIR=$BOX_AGENT_HOME/plugins/packages`，仅从登记中读取已启用的内置技能。扩展另受上述运行时开关控制。

桌面主进程调用 `box-agent-acp --manage-plugins`，从标准输入传一个 JSON 请求，读取一行 JSON 响应。两种来源共用 `list`、`status`、`install`、`setEnabled` 和 `uninstall`。主进程提供文件选择、用户确认、原生权限和下载进度。本机扩展可在任务运行中安装、替换、启停或卸载，即使任务正在使用该扩展。安装扩展时，先用 `preview` 预览 `folder`，安装时带回确认凭据，启用前可用 `check` 检查依赖。旧调用默认安装后停用。需要安装即启用时，宿主在 `preview` 和 `install` 中均传 `activate: true`，用户确认选择后，安装请求还须带 `confirmed: true`。预览返回的 `replacing` 描述当前启用的旧包，供宿主核对资源归属和刷新新旧服务。若旧包的激活身份发生变化，需重新预览。缺少依赖或占用保留名称时仅可确认 `available` 子集。内置插件的原生适配器另支持 `sync` 和相关资源的 `update`、`rollback`。Agent 统一发布程序包和登记开关，卸载时保留数据及已更改的文件，并记住已卸载的内置插件，避免启动时自动恢复。对话进程提供只读 `_plugins/catalog`，写入操作不注册为模型工具。

首次导入内置插件时，Agent 从旧版 `plugins/skills` 和原生配置读取已安装的技能与开关。导入后只读统一登记，原有 `mcp.system.json` 用于连接浏览器服务。首次请求管理列表时，Agent 从旧版客户端的 `standard-plugins` 目录识别本机安装，校验完整的包并默认停用。原账号的授权和私有数据不自动共享，旧文件留在原处。缺失项可卸载或重装，同名冲突由用户重新选择安装包。只有旧宿主指定原路径时才读取原投影。新客户端需要配套的 Agent，不向旧目录回写。降级前请先停用新插件，并检查旧目录内独立保留的授权。

安装登记变更后，桌面主进程可在当前 ACP 进程调用 `_mcp/reconcile`，指定 `source: "standard-plugin"` 和
`serverNames`（每次 1–64 个服务名，区分大小写）。替换时分批包含新旧两版的服务名。只协调这些名称，新定义仍由当前
Agent 目录中的安装记录和原有来源优先级决定，不接收客户端传入的服务配置。省略列表仍协调整个来源，
旧运行时可能忽略列表。回包不代替 `_list_skills`、`_mcp/status` 的归属及就绪检查。
使用本机 `plugins/installed.json` 时，按名、按来源或全量刷新均直接更新工具目录和服务状态，
不向进行中的对话插入插件变更消息。全量刷新按服务单独判断来源，同批普通 MCP 变更仍会通知。
即使该轮已查找或使用工具，用户安装、停用或卸载插件也不会因此多触发一次模型请求。
需要再次查找工具时，Agent 使用更新后的目录。首次发现完成通知保持原有行为。

指定 `serverNames` 时，其他服务的坏配置不阻止目标服务启停。若目标定义损坏、整份文件不可读、
JSON 无法解析或 `mcpServers` 不是对象，更新返回 `success: false` 并保留原连接。缺失文件或有效空映射仍可撤回。

默认配置下，ACP 就绪后在后台发现插件 Skill 和服务。普通会话不启动标准插件进程。
`_mcp/status` 中的 `deferred` 表示服务已经登记，尚未连接。关键词搜索只返回
`plugin_candidates`，用 `tool_search` 指定 `server_name` 或唯一归属的完整工具名后才连接，
并以实时获取的工具定义为准。打开插件历史卡片、指定服务重新连接或安装时按名验证也会连接。
显式关闭 MCP 延迟加载的旧配置和 CLI 保持原来的加载方式。

连接成功后，本地缓存最多 32 个模型可见工具的名称和简短描述，供下次搜索使用。
版本、启用记录或配置变化时旧缓存失效，缓存缺失或损坏不妨碍按服务名查找。
插件目录读取超时时，普通 Skill 和其他服务仍可使用。云端能力探测超时后，状态响应省略
`standardPluginCloud`。旧版云端插件包检查超时后，首次发现时跳过该服务，刷新时保留
现有连接。存储恢复后可重新同步对应来源。
云端最多同时复制 4 个插件包。等待空位超过 1 秒时，仅本次连接报忙。
取消连接后，已开始的复制会在写入结束后清理临时目录，ACP 退出无需等待云端复制完成。
宿主不能根据工具搜索为空就认定插件已撤回。文件恢复后可再次调用 `_mcp/reconcile`，并通过
`_mcp/status` 确认目标服务的状态。Skill 会在下次刷新时重新扫描，名称占用检查超时后应稍后重试。

本机扩展每次启动 stdio 服务时，Agent 为该连接复制并校验程序包。运行时 `PLUGIN_ROOT` 指向私有副本，
命令、参数、环境变量和工作目录按同一份声明绑定。需要持久保存的文件应写入 `PLUGIN_DATA`，
该变量始终指向安装目录下的 `data`，请勿从程序目录推算数据路径。卸载或替换时，旧调用仍能读取原版本文件，
连接关闭后清理程序副本。复制期间撤销授权会使本次启动失败，不会阻塞管理操作。

若目标服务有已接收的调用或资源读取，回包包含 `success: false, busy: true`，未切换的服务不列入
`results`。同批其他服务可能已生效。对于使用 `plugins/installed.json` 的本机扩展，确认旧授权已撤回或被替换后，
Agent 立即从工具目录移除旧工具并拒绝新调用。此时服务状态为 `disabled`，旧连接仍可返回已接收的结果。
历史卡片和标题栏已发出的资源读取在回包时仍校验原会话、连接和权限。历史记录已撤销时不再返回卡片内容。
宿主核对 `source` 和 `configPaths` 后，在调用结束时根据最新登记再次刷新相关服务。已提交的操作无需用户重试，
不得重放安装、授权或工具调用，也无需重启共享进程。超时、断线和来源不符不属于明确的忙碌回包。

同名更新按请求进入顺序判定新旧。后到的请求读到有效投影后，先到请求仍未提交的同名变更不能再覆盖它；
即使新请求撤回时服务尚不存在，也要阻止旧启用迟到。服务锁内按当前定义确认是否无需更新；读取期间发生冲突时返回 `busy`，不影响其他名称。直接断开后，仍在校验工作目录的旧连接不得启动进程。
直接 `_mcp/reconnect`、`_mcp/disconnect` 遇到 `busy` 时不向会话发布失败或断开通知。
本机投影更新不改变普通服务的重连队列或桌面控制策略。用户 OAuth 恢复时，重连只需等待首次配置发布，
无需等待其他服务握手。若读取期间连接器配置发生变化，运行时重读一次；再次冲突时拒绝使用过期配置。

### 云端标准插件 v1

云端复用用户资源同步。只有运行时已开启，且宿主向 `_mcp/status` 传入 `{"standardPluginLifecycle":1}` 时，才探测云端插件存储和执行能力；普通空参数状态查询不探测，也不返回 `standardPluginCloud`。目标必须已配置持久用户目录和资源同步，`configPaths.user` 必须是该目标的 `config/user-mcp.json`。专用查询可返回：

```json
{"standardPluginCloud":{"version":1,"data":true,"packagedCommand":true}}
```

`data` 表示可在 Agent HOME 下为该安装提供独立数据目录，`packagedCommand` 表示另外支持启动包内程序。它们不保证包内程序的架构、解释器或第三方依赖可用。安装和启用需要新路径能力的包时，宿主须核对当前目标，不得将本机检查、旧连接或未知版本当作支持。提交前再次核对。旧式解释器加独立 ROOT 参数可保持原投影。不要把能力查询或文件导入成功当作已启用。

对需要 DATA、包内命令、工作目录或嵌入式路径绑定的包，宿主只在获得云端授权后将所有选定服务写成以下定义（占位符须替换；`command` 固定为不可执行的 `/dev/null`，不得在此写入真正命令）：

```json
{
  "type": "stdio",
  "command": "/dev/null",
  "x-raccoon-standard-plugin": "raccoon-plugin-<activation>",
  "x-raccoon-standard-package": {"id":"demo","version":"1.0.0","slots":[]},
  "x-raccoon-standard-cloud": {"version":1,"installationId":"<installationId>","digest":"<digest>"}
}
```

- `installationId` 和 `activation` 是宿主生成的小写 UUIDv4。前者随安装保留，后者在每次启用时更新。身份、目标、包和安装记录不能串用；停用不删除 DATA。
- 云端标准插件的 `SKILL.md` 必须由宿主发布，并带有与当前激活目录匹配的末尾标记。未标记、标记不符或已停用的入口不参与发现。该标记用于匹配发布记录，不是代码签名。
- 首次发现时跳过格式损坏的云端声明。运行中协调用户来源或全部来源时，声明格式损坏（如 `digest` 长度错误或 `/dev/null` 插件占位声明缺少云标记）会返回 `success: false`，不撤回该名称的原连接，也不把它列入 `results`。其他名称仍可生效，明确删除仍会撤回。此规则不替代实际启动时的文件完整性校验。
- `digest` 是上传后**所有常规文件**的摘要，包含写入 `SKILL.md` 的激活标记。按相对 POSIX 路径的 UTF-8 字节排序，逐文件拼接 `UTF8(路径) + NUL + ASCII(文件 SHA-256 小写十六进制) + LF`，再取 SHA-256 小写十六进制，不带前缀。空目录不参与，不能依赖其被传输。清单派生版本不是这项完整性检查的替代品。
- Agent 仅从该用户的实际投影读取定义，核验包和服务，按包声明绑定 `PLUGIN_ROOT`、`PLUGIN_DATA`；只在私有副本赋予声明程序执行权限，不修改上传文件。摘要依赖现有受授权的配置发布通道，不是代码签名，也不把同一系统账号下的第三方进程变成安全沙箱。
- 实际连接后，`servers[]` 同时返回 `standardPackage` 和 `standardCloud: {version: 1, installationId, activation, digest}`。这里 `activation` 不带目录前缀。宿主须匹配当前来源、服务、回执和实际技能；仅同名或仍连接的上一代服务不能确认启用。失败的连接不返回这两个字段。仅当失败连接仍对应当前定义时，`state: "failed"` 的行才可携带同形的 `standardCloudFailure`；宿主核对来源、服务名和本次激活回执后才能报告启动失败，不得据此确认启用。云端在启动或下一轮资源同步后才可能生效，状态读取不触发同步。撤回使用原回执并核验实际下线，无需重新授权或恢复新能力。

## 可复现检查

在 Box-Agent checkout 中：

```sh
uv sync --inexact --frozen
uv run --no-sync python -c 'from importlib.metadata import version; print(version("agent-client-protocol"))'
uv run --no-sync pytest tests/test_acp_request_state.py tests/test_acp_stdio.py tests/test_acp_history_edit.py tests/test_desktop_runtime_fixture.py -q
BOX_AGENT_ACP_HOST_LIVE=0 uv run --no-sync pytest tests/ -q --tb=short -n 4 --dist=loadfile --deselect tests/test_mcp.py::test_connection_timeout_on_unreachable_server
```

最后一条沿用仓库 CI 的已知外网超时排除项；`BOX_AGENT_ACP_HOST_LIVE=0` 不调用真实模型。
跳过项和平台限制应按实际报告记录，不能算作通过。

在配套 Lab checkout 的 `apps/office-desktop` 中，显式指定当前 Agent 源码位置：

```sh
BOX_AGENT_SOURCE_ROOT=/absolute/path/to/Box-Agent pnpm exec vitest run --config vitest.runtime.config.ts tests/unit/agent/boxAgentManager.spec.ts tests/unit/agent/boxAgentSdk.spec.ts
# Linux：模拟文件存储和 Gateway 同步；真实 ACP、MCP、重启与篡改对照，非目标云环境验收。
BOX_AGENT_SOURCE_ROOT=/absolute/path/to/Box-Agent pnpm exec vitest run --config vitest.runtime.config.ts tests/unit/client/standardPluginPaired.spec.ts -t 'keeps cloud DATA'
pnpm desktop:typecheck:runtime
```

跨仓库测试使用指定 checkout 的 `.venv`（可用 `BOX_AGENT_TEST_PYTHON` 指定解释器），
真实启动 `tests.desktop_runtime_fixture`，临时 profile 位于 Agent `workspace/` 下。
模型、外部 SkillHub / runtime 安装服务和 UI 被控制，协议收发与 SDK 路由保持真实。
未设置 `BOX_AGENT_SOURCE_ROOT` 时此跨仓库用例跳过，因此独立 Lab 单测成功不能替代配套验收。

这些检查验证源码组合，不证明已安装客户端、正式 runtime、远程传输或目标云电脑可用。
Windows 模拟与 Windows 原生进程检查分别报告；正式平台验证需使用实际目标环境。


## Context compaction display notice (2026-11-27)

After `SummarizationEvent` confirms that the compacted surface was committed,
ACP sends hosts with display updates enabled a `tool_call_update` with a stable per-event `toolCallId`
(`context-compaction-<run event ID>`), `status: "completed"`, and this `rawOutput`:

```json
{"type":"context_compaction","version":1,"status":"completed"}
```

The notification is routed to the owning session and uses the existing bounded,
best-effort progress sender. A slow or failed display consumer does not fail the
prompt. A committed deterministic fallback also counts as compaction; provider
errors, summary text, and private context are not included. This does not add a
start notification or infer completion from token estimates. Hosts should ignore
unknown versions, deduplicate by `toolCallId`, localize the notice, and persist it
outside answer/model-context text. ACP history replay still reconstructs messages;
hosts retain received notices in their own display snapshots. Notices not delivered
before disconnect are not reconstructed by this change.

Validation: 393 focused ACP, Session Log, and compaction tests passed. A packaged
darwin-arm64 1.0.0 runtime was rebuilt and installed into the Lab checkout, then
probed over real ACP stdio with an isolated local provider reporting controlled
high usage. The engine requested and committed a summary, emitted one notice,
continued three prompts, and served a second session on the same process. This
probe also found memory extraction being scheduled from the compaction disk
worker on the older base; current `main` already schedules it on the owning event
loop, and `tests/test_context_compaction_e2e.py` keeps that as a regression test.
The running Lab development client subsequently passed live acceptance in an
isolated session: round two displayed one notice, that round and round three
completed, and switching to another session and back retained exactly one notice
and readable original messages. The local mock provider used a 128K context
window and reported high usage; this verifies the real ACP/display path, not
real-model summary quality. An initial 64K configuration was rejected because
the base context exceeded its budget. This is not a release build or a claim
that a later rebased runtime was installed; host restart was not separately
observed.
