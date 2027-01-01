# MCP Apps：Lab / Box-Agent 对接契约

Lab 与 Box-Agent 配套升级。ACP 宿主固定启用 MCP Apps，不使用内部能力协商，
`initialize` 不要求或返回 `_meta.mcp_apps`。CLI 保持非 UI 模式。
Box-Agent 连接 MCP Server 时仍声明标准 `io.modelcontextprotocol/ui` extension，
支持的 MIME 为 `text/html;profile=mcp-app`。

## 生图服务选择

CLI、ACP 和 Python SDK 共用提示层的 Image Generation Routing：普通生图、改图及
HTML/PPT 位图配图默认使用 Box-Agent 内置工具及当前生图配置。仅当用户明确指定
Seko，或继续该指定任务的图片修改时使用 Seko；无关新任务恢复默认。连接、授权、
发现工具及此前调用均不代表用户指定；提示模型在失败或拒绝费用确认后不得自动切换服务。

内置工具描述声明默认用途；Seko 生图工具的模型描述和搜索目录在原描述前补充使用条件。
匹配连接器 ID `seko`；无连接器 ID 的手动配置兼容服务名 `seko`、`seko-mcp`、
`seko-canvas`，工具原名为 `generate_image` 或旧代理别名 `seko_generate_image`。
原 descriptor、参数 schema、UI 元数据、可见性和调用路径保持不变；此规则不增加执行层限制，
也不修改 Seko 服务端。更新 runtime 并重启后需在新任务中验证真实模型选路效果。

## 本机标准插件的统一入口

已安装插件沿用安装时批准的技能和工具。列出、启用和启动插件时不比对文件摘要，也不按新版解析器重新判定旧授权。升级后原有能力可继续使用，新增授权通过显式更新插件获得。

本机原生包采用 `extensions["com.raccoon"].ui`。版本 1 的 `entries` 最多有 32 条。技能可选择 `menu`、`toolbar` 或二者同时显示。标题栏用 `header`，工具返回的交互视图用 `panel`。同一技能在两个位置共用一组设置，标题栏说明和已就绪的工具结果可以分别打开。
详见[配置示例与迁移](../../box_agent/skills/raccoon-plugin-dev/references/plugin-format.md)和[四入口清单](../../box_agent/skills/raccoon-plugin-dev/assets/sample-bar-chart/plugin.json)。

Agent 只把已发现的技能和服务映射到原有 `composer_toggle` 和 `aux_pane`。标题栏随已安装列表返回。Lab 读取安装副本，按授权范围校验排序、文案和表单。展现配置不进入模型工具权限，也不自动调用工具。旧清单的 `slots`、`composer`、`conversationHeader` 继续兼容。新旧声明共存时，本机以受支持的整份 `ui` 为准。外部格式转换及云端投影不增加入口授权。

## 本机标准插件的会话标题栏

插件通过根目录 `plugin.json` 声明入口。服务按 MCP Apps 协议在工具的
`_meta.ui.resourceUri` 中公布同一页面，返回 `text/html;profile=mcp-app`。
下面以日历插件为例。只有一个 MCP 服务时可省略 `server`，多个服务必须明确选择一个。

```json
{
  "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
  "name": "calendar",
  "version": "1.0.0",
  "extensions": {
    "com.raccoon": {
      "ui": {
        "version": 1,
        "entries": [
          {
            "placement": "header",
            "title": "日历",
            "content": "查看当天安排",
            "server": "calendar-local",
            "resourceUri": "ui://calendar/panel",
            "tool": "calendar_refresh",
            "badgeTool": "calendar_badge"
          }
        ]
      }
    }
  }
}
```

- `tool` 和 `badgeTool` 可分别省略。两者都需要允许 `app` 调用。
  初始参数有 `sessionId`，按可用性附带 `liveTurns` 和 `sessionPoints`。
  徽章另有 `runningCount`，应只读，返回例如
  `{"structuredContent":{"segments":[{"key":"today","text":"3 项安排"}]},"content":[]}`。
  其他业务参数的默认值由插件决定。浮窗使用标准的 `tools/call`，只可访问同一服务。
- 桌面主进程从当前账号的启用记录和已安装声明生成 `header`，包含
  `id`、`version`、`activation`、`serverName` 和 `resourceUri`。
  ACP 的 `_mcp/apps/resource` 和 `_mcp/apps/call` 支持在真实 `sessionId` 下
  传入此对象，和历史卡片的 `toolCallId` 互斥。没有授权绑定时仅允许读取声明的
  页面和调用声明的徽章工具。Box 核验本机启用记录并按需连接，读取页面成功后
  返回 `headerBinding`。主进程在本次浮窗请求的 `header.binding` 中带回它，
  不向页面暴露。切换会话、重新启用插件或替换连接后需要重新打开。
- 调用复用现有 App 工具可见性、权限协商、执行检查与 `_mcp/apps/cancel`。
  这条路径不发模型请求，不生成聊天卡片。每次调用使用新的 `interactionId`，
  结果不明时不得自动重放。徽章拒绝后暂停轮询。普通卡片仍从历史调用恢复。
- 需配套更新客户端与 Agent。更新前支持静态标题栏的客户端可继续显示文本。
  不支持此协议时客户端不得直接启动服务。同类新插件只需实现上述声明和服务。

## 本机插件的子任务进度与卡片资源

两个扩展均按需启用。普通工具、云端投影、其他 MCP 服务和未声明扩展的本机插件沿用原行为。
注册有效进度通道后，下一次模型请求会提供 `plugin_delegate`。若已有工具或别名占用该名称，本轮保留原工具，插件委派入口不可用。
已有插件需把传递进度通道和收取结果的调用从 `sub_agent` 迁移到 `plugin_delegate`。普通 `sub_agent` 只接受 `task` 和 `run_in_background`。

### 显式分配单向进度通道

1. 本机标准插件的 stdio 工具在自身描述中设置 `_meta["com.raccoon/progress"] = true`。
   主模型调用该工具且具有会话和轮次标识时，Agent 在调用的同名元数据中传入
   `{"version":1,"scope":"<64 位小写十六进制值>"}`。该值由本次插件绑定和会话共同决定，
   可用于隔离持久数据。不要根据它推断真实账号或路径。App 页面发起的工具调用不接收这项能力。
2. 工具成功返回时，在结果的同名元数据中列出可用的进度工具名，每次最多 32 个。
   每个名字必须完整匹配 `report_progress_[0-9a-f]{16}`。插件自行生成随机值、管理分派与撤销。
   主模型还需要在可读工具结果中拿到目标成员对应的名字。例子如下。

   ```json
   {
     "content": [{"type": "text", "text": "Use report_progress_0123456789abcdef for this task."}],
     "_meta": {"com.raccoon/progress": ["report_progress_0123456789abcdef"]}
   }
   ```

3. 主 Agent 在 `plugin_delegate.required_tools` 中显式选择一个名字，同时列出执行任务需要的常规工具。
   只对收到该通道的子任务提示上报已核实的进展。子任务只能向所选通道发送 `{"message":"一条简短进度"}`，长度为 1 至 320 字符。
   不授予任何插件工具、额外文件读写、进程或网络能力。只匹配当前会话、轮次、父级可见工具和连接代次。
   一次调用只能选择一个进度通道。多个不同服务声明同名通道时拒绝分派。
   每个工具最多记住 256 个绑定。跨轮次继续时，先由原插件重新返回仍有效的通道。
4. Agent 向原服务发送 `notifications/com.raccoon/progress` 通知。参数为
   `{"scope":"…","channel":"report_progress_0123456789abcdef","state":"progress","message":"已核对来源"}`。
   `started`、`returned`、`failed`、`cancelled` 由执行器报告，消息为空。只有 `progress`
   携带成员显式提交的消息。不要发送原始请求、凭据、内部思考或未经核实的结果。
   `returned` 表示成员已返回，验收仍由调用方完成。通知没有业务回执，单次发送限时 250 毫秒。
   失败不重试，不改变子任务执行结果。插件需忽略未知、重复或已失效的通道，不能靠进度通知触发业务操作。

旧 Agent 不会发送上述元数据。插件应继续允许主 Agent 记录进度，并省略需要直接上报的通道。
禁止根据客户端版本号猜测通道是否可用。

### 可选的执行状态、取消与展示面板

- 对上述本机工具，在描述的 `_meta` 里设置 `com.raccoon/progressActivity: true` 可接收
  `model`、`tool`、`retrying` 状态，消息为空，不发送思考内容、工具名称或参数。
  `com.raccoon/progressEffort: "fast"` 只关闭显式选用该通道的一般子任务的扩展思考。
  主会话与未选该通道的任务沿用自己的设置。子任务仅思考就耗尽输出时，下一次重试会要求先给行动或短答。
- 工具结果的 `_meta["com.raccoon/turnProgress"]` 可额外返回一个 `turn_progress_` 加 16 位小写十六进制的随机通道。
  主任务取消时原服务收到 `turn_cancelled`，此通道不能被模型选为工具。
  插件应按会话验证并在跨轮更新后废弃旧通道。进程被强制关闭或断连时不保证送达。
- 主任务需要展示活动时，同一个本机工具的描述和返回结果均须声明 `_meta["com.raccoon/turnActivity"] = true`，
  并在结果中提供上述 turnProgress 通道。仅在本轮向该服务当前订阅的通道发送
  `turn_model`、`turn_tool`、`turn_retrying`，不含文本或工具参数。连续相同状态间隔至少 20 秒，
  没有新事件时不发送心跳。返回 false 停止订阅活动，不影响取消通知。
- 仅展示状态的本机标准插件侧栏可在工具描述中声明 `_meta["com.raccoon/displayOnly"] = true`。
  该卡片不要求额外发起或停止跟进。已有跟进和需要用户操作的卡片照常处理，结果内容不能开启此选项。

### 限定单张卡片可以读取的资源

本机标准插件可在某次工具结果的 `_meta["com.raccoon/viewResources"]` 中放入额外资源 URI 数组。
例如 `["example://view/<随机地址>"]`。原 UI 入口沿用已保存的声明，其他地址必须和本次结果中的一项
完全一致，且通过原有服务、连接和会话校验。空数组或类型不符会拒绝所有额外资源。
同服务的其他卡片不能借用本次结果的地址。未提供此字段时保留原有行为。

这项限制只适用于 ACP 卡片的资源读取。旧 Agent 不检查额外资源清单。插件仍需生成独立、难猜的地址，
只向对应的卡片返回，只读资源中不应包含写入凭据。该机制不会替代本机文件权限或构成独立的系统沙箱。

## 消息标识与完整快照

可信 MCP 工具执行捕获成功后，ACP `tool_call_update._meta.mcpApp` 为：

```json
{"version":1,"resourceUri":"ui://flight-fixture/search.html","title":"Flight search"}
```

`title` 可省略。标识随原 `toolCallId` 发送，历史重放也恢复它。
消息 stage 只携带此小型标识；不能从经过脱敏、截断的 `rawOutput` 重建组件数据。

标准包调用的标识和 `_mcp/apps/snapshot` 可附带 `standardPlugin: {id, version, server, tool}`。
调用时包的 `aux_pane.tool` 匹配原始工具名时，二者附带 `auxPane: true`。工具声明
`_meta.ui.preferredDisplayMode: "panel"` 时，二者独立附带 `preferredDisplayMode: "panel"`。
偏好不是入口，入口也不要求工具指定偏好。历史只用原快照，活动历史中同一 `toolCallId` 对应多次
调用时不返回标识或快照，不能猜测是哪一次。宿主仍须核验当前目标的入口、会话和调用。
`standardBinding` 只存于内部快照。

原工具 descriptor、原始 arguments、完整 `CallToolResult`（包含其 `_meta`）
写入原 Session Log 的 `mcp-app/snapshot` 事件，设置 `ignorable: true`。
这是宿主数据，不作为模型消息或通用工具 stage 内容；模型继续接收工具文本结果。
历史恢复读取已保存事实，不重新执行原业务工具。已撤销历史或清空 surface 的调用不可打开。

## ACP 方法

以下是 wire 方法名。Python `ext_method` 接收到的方法名不带开头的 `_`。
所有 `sessionId` 都是现存 ACP session ID；`toolCallId` 是产生该 UI 的原工具调用 ID。

| 方法 | 参数 | 返回 |
| --- | --- | --- |
| `_mcp/apps/snapshot` | `{sessionId, toolCallId, retryConnection?: boolean, allowReadOnly?: boolean}` | `{version:1, resourceUri, tool, arguments, result, readOnly?: true}` |
| `_mcp/apps/resource` | `{sessionId, toolCallId, uri}` | `ReadResourceResult`：`{contents:[...]}`；读取历史入口 UI 时另返回 `resolvedResourceUri` |
| `_mcp/apps/call` | `{sessionId, toolCallId, interactionId, name, arguments}` | 标准 `CallToolResult` |
| `_mcp/apps/cancel` | `{sessionId, interactionId}` | `{cancelled:boolean}` |

快照中的 `tool` 保留原 descriptor，至少包含 `name`、`inputSchema`，可包含
`description`、`_meta` 等字段；`arguments` 是对象，`result` 是完整 MCP 工具结果。
`name` 使用该 MCP Server 的原始工具名，不能填宿主内置工具名或其他服务的路由名。

### 请求级连接器状态

`snapshot`、`resource`、`call` 可携带 `connectorContext`，字段复用宿主元数据：
`selected_connector_ids`、`connector_statuses`（`id`、`name`、`status`）及
`connector_status_unavailable`。Lab 每次请求只从前端接收选择 ID，连接状态由主进程
连接器服务重新读取，第三方 iframe 不能声明授权状态。

提供此字段时，仅本次请求中已选且原生状态为 `connected` 的 connector 可用；状态缺失、
不可用或未连接时不回退到会话旧授权，格式错误直接拒绝。省略字段的旧宿主仍使用原会话选择。
实际 MCP 连接、单次请求的连接一致性及工具可见性校验继续执行。该上下文不写回
`selected_connector_ids` / 模型状态，不触发 `session/resume`，不改变思考配置或已有卡片；
正常会话恢复仍只在 Agent 会话不存在时执行。客户端与 Box-Agent 需配套升级。

### 标准插件重新启用后的只读历史

仅 `_mcp/apps/snapshot` 接受布尔值 `allowReadOnly: true`。原会话的有效历史必须能唯一定位调用，
已保存的 `standardPlugin` 须与原服务和工具匹配。当前同名服务必须通过连接和授权检查，且由
本地 `standard-plugin` 来源加载，包 ID 和版本均与原标识一致。云端 `user` 别名即使有相同的
包标识也不能授权只读恢复。原快照还须有匹配当前账号投影、原绑定和插件标识的本机来源摘要；
旧快照缺少此摘要时，只允许绑定不变的正常读取。新旧 `standardBinding` 均为有效的 64 位小写十六进制
摘要且不同，满足以上条件时才返回原公开快照
（含原 `standardPlugin` 和展示偏好）并附加 `readOnly: true`，不返回内部绑定。
绑定变化但未明确选择只读或不符合上述条件时，仍报 `APP_SERVER_CHANGED`。
绑定相同或普通 MCP 卡片沿用原流程；服务不可用、授权失败或历史无效时不降级。

收到 `readOnly: true` 时，桌面只以纯文本展示原结果，不打开视图、不读取资源、不向新服务
或 AppBridge 发送原输入或结果。只读返回不重跑工具，也不授予 `resource`、`call` 或后续查询权限。

### 页面升级后的历史恢复

`snapshot.resourceUri` 始终是原调用保存的地址，`tool`、`arguments`、`result` 也保持原样。
非只读卡片打开时优先读取该历史 URI，不要求它仍出现在当前工具声明或资源列表中。
ACP 根据有效 Session Log 中的原调用定位当前已选服务。首次打开最多等待目标服务 15 秒，
遇到已续期的托管登录时通过现有连接管理器重连。等待后重新核对会话、历史和连接。
用户手动重试时，宿主可为本次快照请求传入 `retryConnection: true`。如果原卡片的服务连接
已失败且配置仍启用，ACP 在同一等待期限内尝试重连一次。连接器仍须在本次选择中。
同一服务的并发重试共用一次尝试。鉴权失败返回授权错误，恢复只读取历史快照和页面。
手动重试若遇到旧连接正在异常关闭，会在同一次等待期限内等清理完成，再确认授权、配置和重连状态。
产品登录更新不会在普通对话中触发重连。历史卡片的打开或手动重试仍可对原服务做有界恢复，包括私有部署的回环地址。配置刷新读取到服务已删除或禁用时，运行时撤下工具并关闭旧连接，退出时等待传输清理完成。
主窗口的网络状态变化通过 `_mcp/network_state` 传入布尔值 `online`。重新上线后，
Box-Agent 为曾成功连接、传输异常退出且当前配置仍匹配的远程 HTTP/SSE 服务发起重连。
若上线时 DNS/TCP 仍未就绪，建连失败后分别等待 2 秒、5 秒再尝试，总共最多三次。
每次继续核对网络状态、配置和最新连接状态；鉴权失败、配置变化或其他请求已完成恢复时结束自动尝试。
上线时仍存活的旧连接若随后报告断流，也可使用这次恢复机会。手动和自动恢复共用服务级重连。
网络通知不会启动 Agent、重新授权、提交工具操作或重新挂载卡片。
`_mcp/network_state` 返回 `{reconnected: number}`，计入本次请求等待期间已经恢复的服务。
窗口每次加载都以 `initial: true` 上报当前状态。首次采样建立基线，后续采样可补报重载期间的上线。
旧握手期间再次上线会等待该服务的握手结果。旧握手失败时，仍有效的最新上线事件可以重试一次。
接收流已关闭，或携带原会话 ID 的 HTTP POST 返回 404 时，运行时可确认传输失效。工具自己的 JSON-RPC 错误只影响当前请求。
普通模型工具调用收到与当前请求、会话匹配的 HTTP 404 后，在原执行期限内等待连接恢复，但不在底层重放原业务操作。工具返回明确的恢复结果，模型通过 `tool_search` 重新发现工具后再决定下一次调用。WebSearch 原有只读重试保持不变。
重连前等待同连接已发出调用和旧传输清理，最多 30 秒；传输关闭与显式撤销分别判断。等待期间撤销、禁用或修改配置时停止恢复，结果未知的操作不会重放；MCP Apps 保留原有授权绑定和手动恢复语义。
连接恢复由现有后台恢复任务管理；单个调用取消或超时只结束等待，不取消其他会话共享的握手。状态通知在恢复任务完成时发送，全局退出仍会清理这些任务。
原执行期限在恢复期间到期时，工具明确返回恢复等待超时及“原调用未执行”，并提示通过 `tool_search` 检查当前可用性；后台恢复继续运行。
每次恢复结算会发送 `_mcp/status_changed` 通知，桌面重新读取连接状态，包含网络请求返回后的后台恢复。
通知由 ACP 在后台发送。手动快照请求成功时，若本次已重连或等到了其他请求的新连接，
响应另带 `retryConnectionUsed: true`。若需刷新连接器状态，该回执随 `APP_CONNECTOR_DISABLED` 的错误数据传递。
状态刷新后的快照请求继续携带本次手动重试标记和已消费的回执，机会已用完时只检查当前连接。
桌面仅在读取页面才发现连接不可用、且本次还有重试机会时，
重新读取快照和页面。该回执只属于本次请求，保存的快照与传给卡片的工具结果均不含该字段。
桌面若在等待前读到了断开的连接器状态，会重新读取状态；确认已连接后最多再取一次快照。
原工具改名、下线或移除 UI 声明时，原页面仍可由当前 MCP 提供。

`resources/read` 返回资源不存在时，从同一工具的当前 descriptor 取得新 URI，
重新检查本次请求的连接和历史后最多读取一次。旧错误码 `-32002` 表示缺页。
`-32602` 同时用于缺页和其他参数错误，`data.uri` 只标明请求的资源。
历史入口只有在收到已识别的缺页消息（包括 `Resource not found`、`未知卡片资源`、
`リソースが見つかりません`）且工具已声明新地址时才回退一次。
缺少必填参数、无法识别的消息、URI 不匹配或附带其他诊断字段时，保留读取错误。
参见 [MCP Resources 错误约定](https://modelcontextprotocol.io/specification/2026-07-28/server/resources#error-handling)
及 [SDK ResourceNotFoundError](https://ts.sdk.modelcontextprotocol.io/v2/api/index/@modelcontextprotocol/client/#resourcenotfounderror)。
鉴权失败、传输 HTTP 404、超时、空内容、MIME/正文不合法和普通内部错误不触发回退。
缺页返回 `APP_RESOURCE_NOT_FOUND`；可识别的 HTTP 401/403 返回 `APP_AUTH_REQUIRED`，
超时返回 `MCP_APP_REQUEST_TIMEOUT`。服务端任意诊断文本不透传到宿主错误提示。

资源读取失败时，stderr 日志输出 `MCP App resource read failed`，包含 session/tool call ID、
服务和工具名称、资源 URI 的 SHA-256、是否入口 UI/回退读取、异常链的类型与栈位置，
以及可用的 MCP 原始错误码、HTTP 状态码和响应结构校验错误类型。
URI 只记录摘要，不记录路径、查询参数或片段；异常消息、响应正文、校验输入、
凭证和栈中的源码/局部变量不写入诊断。成功和主动取消不产生失败日志，原有错误返回、
页面回退与业务调用行为不变。这些日志用于区分协议错误、传输错误及响应解析错误。

入口读取成功时，ACP 覆盖返回 `resolvedResourceUri` 为实际选定地址，不能由服务端正文
伪造。Lab 使用它校验、加载 HTML 和其 CSP，并在视图内单独记录；历史快照地址不改写。
AppBridge 仍回放原输入和完整结果，恢复不会重跑原业务工具或代确认。
新页面解释旧数据的兼容性由 MCP 服务负责；宿主不猜版本号或迁移服务业务字段。

发送流拒绝交付、或当前操作因会话失效被 HTTP 404 明确拒绝时，回执为 `APP_SERVER_UNAVAILABLE`。已交付但因断线丢失回包时，回执为 `MCP_APP_OUTCOME_UNKNOWN`。已收到的成功回包或业务错误优先于本地执行超时。断流后若执行时限先到，仍按该请求的交付证据记录结果。同一 `interactionId` 在重连后仍返回原回执。

卡片不再持有跨请求的连接 `bindingId`。每次资源读取或工具调用都由
`sessionId` 和 `toolCallId` 定位有效历史中的原调用，再使用当前同名 MCP 连接。
重连或工具目录重新发布后，已打开的卡片可以继续交互，无需重新读取快照或重建页面；标准插件仍须匹配原绑定。
历史授权签名、旧连接器 ID、HTTP origin 和 UI 命名空间均不参与匹配，HTML 不落盘。
AppBridge 回放快照中的输入和完整结果；恢复不会重跑原工具。

单次请求仍固定其开始时解析的连接，执行前继续校验连接器授权、工具可见性和取消状态。
宿主更新或清除凭据后，尚未被替换的旧连接仍拒绝访问；完成重连后的新请求使用新连接。
连接在确认或执行期间变化时，不自动转移或重放该操作。
工具调用回包前再次核对本次请求开始时的连接身份与目录代次；当前连接已被替换或目录
重新发布时返回 `APP_BINDING_EXPIRED`。已完成的远端交互仍保留结果用于去重，
后续使用当前连接的同一 `interactionId` 请求可读取完成回执，不重新执行业务工具。
会话关闭、历史删除和客户端窗口/view 生命周期校验保持有效。

协议变更：`snapshot` 响应以及 `resource` / `call` 请求移除 `bindingId`，
客户端与 Box-Agent 必须配套升级；旧宿主要求该字段时无法直接使用新版响应。

## 执行与授权边界

- 沿用 Box-Agent 已有 MCP 连接及认证，不由 renderer 新建连接或获取凭据。
- App 调用限定原服务、单次请求解析的当前连接及当前请求获准的 connector（未提供请求级状态时使用会话选择）。
  `visibility` 必须包含 `app`；仅含 `app` 的工具不进入模型发现/调用目录。
- App 调用使用会话配置的调用前 Hook，并执行参数 schema、聊天文件保护及连接有效性检查。
  Hook 拒绝返回 `MCP_APP_TOOL_DENIED`，Hook 调整后的参数继续经过调用检查。
  Hook 上下文不可用时返回 `MCP_APP_UNAVAILABLE`。`readOnlyHint` 仅供界面呈现参考。
  completion gates 由模型工具执行器用于模型任务，包括模型发起的 MCP 工具调用。
  App 交互独立于模型任务的检查状态，适用于运行中、等待用户及历史卡片。
  会话已经开始准备新回合且授权上下文还未就绪时，返回 `MCP_APP_SESSION_BUSY`。
  打开组件不会授予跨服务、跨会话或内置工具执行权限。
- UI 操作不创建 LLM turn，也不追加没有模型 tool-call 配对的 `role=tool` 消息。
  `mcp-app/interaction` 以独立、可忽略事件记录来源、参数、状态及结果。
- `interactionId` 在会话内幂等：相同调用返回已保存结果；改变工具、原调用或参数报冲突。
  幂等记录从完整 Session Log 查询，不随历史编辑回退；已完成或结果未知的远端操作
  不会因编辑后续消息或恢复会话而再次执行。卡片入口仍受当前有效历史约束。
  在途操作可单独取消；会话重绑定和关闭会取消其操作，不借用 prompt 的取消身份。
- 初版接口不提供宿主计费授权桥接。内置收费工具不在同服务 MCP 目录中；
  第三方 MCP 自身的收费规则仍属于服务端/连接器授权，不能通过工具名称推断。

## 模型的状态判断与卡片交接

支持 MCP Apps 的宿主加载带有效 UI 资源的模型可见工具时，在模型工具说明中附加
通用处理指引。识别仅依赖 MCP UI 元数据，不按服务名或业务字段做专用适配。
搜索匹配和简短目录仍使用原始能力说明，避免通用指引干扰状态查询工具的发现。
远端原始 descriptor、工具结果和 App 快照保持原样；App-only 工具仍不进入模型目录。

模型结合每项操作和关联任务的实际结果判断是否仍需跟进。有待处理工作时，先在
第一条回复中给出简短进度，再调用跟进工具。需要用户操作时，按卡片当前控件和状态
引导用户，只有出现新操作或此前未说明时才提示。不得代为确认、绕过 App-only 限制、
另起重复确认或自动重提业务操作。
没有 `mcp_app_followup` 时，只用已发现的模型可见只读工具和真实 ID 核实已提交或
状态不明的任务。避免重复轮询，遵守服务端查询间隔及步数、超时、取消和权限边界。
普通交接只用简短操作引导说明卡片入口及下一步，不复述“尚未生成／未完成／待处理”、
报价、费用、积分、请求参数或提示词细节，相关信息以卡片当前显示为准。
已有最终业务结果或失败、用户明确询问状态／费用／参数时，仍以最新证据如实回复；
状态查询失败不能直接当作业务失败。交接不等于业务完成，不承诺回复结束后的后台监控。

这项指引不会把普通 MCP 改成 UI 工具，也不证明 iframe 已加载。未显式登记跟进时，
后续卡片交互仍不自动同步到模型。实际模型是否选择跟进以及最终措辞仍需真实模型验收。

## 卡片回包驱动的任务跟进

ACP 普通会话提供 `mcp_app_followup`，utility 会话不提供。本轮新卡片在最终回复前
都需要作出跟进决定，无需用户另行要求。等待沿用当前 Agent 工具循环，不创建额外
模型会话，不在最终回复后自动续跑。跟进工具没有独立的五分钟限制，客户端原有三小时
整轮上限及提前收尾逻辑保持不变。停止跟进不取消远端业务任务。

- 有待办时，在首条进度所在的回复中，已知原卡片调用的 `tool_call_id` 就直接 `start`，
  缺少该 ID 才先 `list`。核对匹配的卡片后，仍有待办再用找回的 ID 登记，不重复交接。
  登记无需业务任务 ID。先检查 `start` 返回的已有变化，后续操作使用返回的 `watch_id`。
- 完成检查根据现有 Session Log 的本轮事件位置识别新卡片；尚未登记或明确结束时，
  通过既有续跑机制要求模型处理，不允许只回复“请确认”就成功结束。本轮以外的历史
  卡片不会自动重新进入等待；不持久化或恢复此入口检查的订阅状态。
- 登记前用 `stop(tool_call_id, disposition, reason)` 结束跟进时，缺少 ID 也要先用 `list` 核对。
  全部结束用 `final`，仅展示且无待办用 `display_only`，确实无法观察才用 `unavailable`。
  等待用户确认仍属待办。
- 登记后按卡片的 `card_closed` 和实际业务结果选择操作。未关闭时，对待用户操作、排队
  或执行中的项目用 `wait` 复用卡片回包。状态未知或查询失败时，只有明确卡片仍在获取
  相关更新才继续等待，单凭 `card_closed=false` 不能判定会有更新。
- 所有项目均已确认结束（含取消）时调用 `stop(watch_id)`，即使卡片仍打开或整体请求
  尚未完成，也不等待可能的修改或重试。无法继续核实时说明未确认的结果，其他项目
  都无需跟进时停止观察。
- `list` 返回当前有效历史中的卡片调用 ID 和近期公开观察；`start` 按会话和
  `tool_call_id` 订阅整张卡片的回包，包括确认、取消、查询和配置工具。
  `query_name`、`match_arguments` 只用于卡片关闭后的主动查询接管，不过滤被动回包；
  不同会话、卡片仍隔离。重复 start 或细化任务选择不增加订阅，也不能恢复已停止的跟进。
  重复 start 省略 `match_arguments` 时保留已有接管任务约束；仅显式传入时更新，显式 `{}` 表示清空。
  每个会话最多 8 项跟进。被动 `start/wait` 不读取当前 MCP 连接或工具目录，
  也不按连接期的标识过滤卡片新回包；正常断线、重连不影响已有观察的交付。
- 卡片 `_mcp/apps/call` 的成功回包在原返回路径旁更新内存观察，不等待模型处理。
  观察只包含工具 `content` 的文本和 `isError`；`structuredContent`、`_meta` 和
  非文本内容保持卡片私有，不把卡片调用参数自动注入模型；仅回显模型自己提供的
  任务选择参数。若服务只在私有数据中返回任务状态，模型会收到
  `observation_unavailable`，仅表示本次回包缺少公开数据，跟进仍有效。服务需在公开文本中
  提供必要的状态数据。
  对原卡片请求参数不再额外施加 4 KB 限制；近期缓存最多保留 32 条。
  合法公开结果完整参与变化比较，不再因超过 32 KiB 整包置空；既有 1 MiB MCP 回包
  上限、缓存条数和会话清理仍有效。返回模型时复用通用 ToolResultStorage，大结果
  保存完整公开内容并提供预览和读取位置；私有字段不进入该文件。预览未包含所需
  状态或产物时，模型先读取保存的结果，再判断是否继续等待或结束。
- 文本中的 JSON 在 `observation.result.data` 中作为不可信参考数据返回。
  模型根据实际结构选择相对该 data 的 `compare_paths` JSON Pointer，例如
  `/operation/status`、`/task/status`、`/result`，空路径代表完整公开值。
  已知样本能证明误加了 `/data` 前缀时自动修正，并在回执返回实际路径；结构化样本中
  所选路径全部不存在时返回明确错误，保留原订阅，不悄悄退回完整数据比较。
  忽略仅时间戳变化；直接比较最新观察和上次已交付观察的字段值，不生成指纹、哈希
  或序列化比较键。`wait` 可调整这些字段但不重建订阅；两份观察始终使用相同的字段
  选择，避免重复交付旧状态，也不会丢掉模型处理期间收到的新状态。没有字段选择时，
  比较当前状态来源的完整公开数据；其他来源仍作为上下文交付。
  不含所选状态字段的配置、查询错误或新结构回包通过 `context_update` 交给模型，
  不覆盖已知任务状态。模型看到新任务结构时可调整字段；配置变化不代表业务状态变化。
- 同一卡片按工具名与完整参数的直接相等比较区分请求来源；每个来源独立比较和记录
  已交付结果。只有同一来源按请求开始时间合并，不能用另一任务的回包或比较基线
  消去未消费的结果。较早的不同参数回包作为 `context_update` 交付，并标记
  `earlier_request=true`，不覆盖最新已知状态；模型按公开任务信息解释其归属，信息不足
  时不猜测，卡片私有参数仍不进入模型。同一任务的参数变体也可能多交付一次上下文。
  `start/wait/query` 一次交付当前已收到的变化：主结果沿用 `observation`，其他变化放在
  `additional_observations`（每项带自己的 `status`），不重复主结果，不加凑批定时器。
  模型须一起检查所有变化再判断该卡片是否仍需跟进；大回执沿用通用结果保存/预览和
  总量预算，不为每个已到达的结果单独调用模型。比较直接使用真实观察值，不生成来源指纹。
  `wait` 通过可取消事件等待变化，没有独立截止计时器或额外轮询。
  观察时间与查询间隔继续使用事件循环单调时钟。尝试提前收尾时，完成检查提醒模型根据
  卡片状态等待、接管查询或停止跟进。原有步数、取消及权限边界仍有效。
- 原生宿主通过 `_mcp/apps/view` 上报
  `{sessionId, toolCallId, viewId, open: boolean}`。通知按同一 view 的打开/关闭顺序
  发送，最多等待 2 秒，失败不阻塞卡片。未知 view 的关闭不会启动接管；同一原始
  调用的最后一个已知 view 关闭后，等待返回 `card_closed`。通知不唤醒休眠会话。
- `card_closed=true` 时不再调用 `wait`。仍需核实时，可通过 `query` 接管，提供同一服务的
  工具原名、真实任务参数和服务建议的 `poll_interval_seconds`。仅允许模型可见且声明 `readOnlyHint=true`
  的工具；只读声明不是授权，仍执行连接器、参数、Hook、聊天文件保护和 completion
  gates。查询仍受当前轮次取消和单次 MCP 请求超时控制，同一跟进不重叠请求；重新打开卡片后不再发起接管查询。
  接管间隔等待同时响应已有卡片事件，重开或停止跟进时及时交回控制，不等下一次查询时间。
  接管回包未改变所选状态/结果时，继续在同一次工具等待中查询，不重复调用模型；
  查询错误或缺少可用公开状态时交回模型处理，不解释为任务终态。
- 有意义的业务状态变化由模型在本来就要处理结果的响应中输出简短过程文案，
  沿用现有文本流；不硬编码业务句子，也不为刷新文案额外调用模型。
  请求已可结束且需要结果上报时，指引模型在同一响应中发出 `stop` 和
  `report_execution_result`，两者仍走原有工具校验和回执流程，随后生成最终回复。
  这减少一轮模型往返，实际模型是否遵循及耗时收益仍需真实任务验证。
  客户端按工具语义显示等待/查询/结束跟进，基础标签支持中英日，不归为运行命令。
- 宿主超时或取消只表示当前跟进结束，不证明业务失败或没有成片。旧版 `expired`
  回执中的 `last_observation` 是历史数据，非终态历史状态不能用于要求重新提交。
  `stop` 回执不重发旧观察覆盖模型刚读到的结果。
- `changed`、`context_update`、`expired`、`card_closed` 是跟进工具的状态；
  `mcp-app/interaction.status=completed` 是 RPC 回执状态。它们都不能替代任务的
  成功/失败/取消等业务状态判断。跟进状态只在当前会话运行时内存中保存，不自动跨重启恢复。

### 跟进中的卡片保活

成功的 `mcp_app_followup` 工具回执通过既有 `session/update` 携带
`_meta.mcpAppFollowup = {type: "mcp_app_followup", toolCallId, active}`。
该标记仅由本地跟进工具生成，不包含卡片私有数据，也不依赖模型文案。
客户端按真实会话和 prompt ID 管理保活，忽略历史重放和旧轮次回执。

工作台的卡片运行实例独立于消息组件；切换会话、离屏或消息卸载时，通过现有
原子 DOM 移动把原容器放入隐藏托管区域，保留 iframe、AppBridge、viewId 和原会话
连接器上下文。返回时接回同一实例，不重新握手、不重放初始工具结果或业务操作。
跟进期间不参与三张闲置离屏卡片的淘汰；未跟进的卡片沿用原有释放策略。
后台卡片不能借当前会话的展示控制器打开到前台。

`stop` 解除保活；done/cancelled/error/paused 清理对应轮次的保活，工作台销毁时统一
清理。可见结果继续展示，离屏实例允许释放。客户端不增加状态查询请求，仍消费卡片
自己的轮询；网页自身是否允许后台轮询需由具体 App 支持。页面重载和客户端重启
不会恢复订阅或偷偷重提任务。

## App 模型上下文的生命周期

`ui/update-model-context` 由桌面宿主在实例内存中保存最新文本/结构化值，
不调用 ACP，不写 Session Log，也不在重启、重新打开 App 时自动恢复。
实例关闭、离屏回收或工作台卸载后清理；显式空更新清空当前实例的值。
已发送或已入队消息仍保留当时的 `inputContext.appshot` 快照，不受后续清理影响。

普通任务打开、发送和入队不依赖任何 App 上下文恢复接口。
合并当前 App 上下文超限时仅省略本轮可选 App 数据，保留原输入与引用。
旧版本曾写入的 `mcp-app/model-context` 属于 ignorable 事件，保留原文件且不再投影；
已移除 `_mcp/apps/context`、`_mcp/apps/contexts`，调用返回不支持。
这不改变原工具结果快照或 App 工具交互记录的持久化，也不改变工具调用授权。

## 失败、历史与限制

协议/授权失败返回 JSON-RPC error，`data.code` 是稳定的 `MCP_APP_*` 或 `APP_*` 代码；
工具业务错误可返回 `CallToolResult.isError: true`。ACP 适配层的本地异常仅返回固定代码；
服务端返回的工具正文仍按业务结果处理。

`cancelled: true` 仅确认本地发出了取消，不能证明远端未执行。
超时、断线、取消或执行后无法交付完整结果都可能表示结果未知。
宿主不得自动重试业务调用；同一 `interactionId` 的未知结果也不会重新执行。

历史默认展示已保存的结果/入口，由用户显式打开组件后才运行 HTML/JS。
仅禁用 `tools/call` 不能保证已运行脚本没有网络副作用；宿主负责沙箱、CSP、
消息来源校验和视图生命周期。会话恢复和读取快照本身不会重跑业务工具。

入口 UI 必须是 `ui://` URI，MIME 必须精确匹配上述类型；同时兼容旧的
`_meta["ui/resourceUri"]`，存在新版字段时以新版为准。
资源正文未提供 UI 元数据时，在同一读取超时内沿 `resources/list.nextCursor` 查找
目标资源的静态 CSP；找到目标、分页结束或游标重复即停止，正文 UI 元数据保持优先。
App 可通过原服务的已认证连接读取其他 MCP 资源，保留标准文本、base64、MIME、
多内容项及元数据；所有读取仍校验会话、binding、连接代次和 connector 权限。
URI 始终交给该 MCP Server 处理，不在宿主解释为本地文件或另建网络连接。
资源读取和 App 的 `tools/call` 均不启动模型轮次；`ui/update-model-context`
是另一条由 App 显式发起、供宿主未来对话引用的可选协议能力。
当前支持固定 MCP session，
不为专用 session-lease 浏览器池增加 UI 支持。
完整快照、App 工具结果及资源的序列化上限为 1 MiB；App 调用参数上限为 256 KiB。
MCP 层按 UTF-8 JSON 计量；ACP 快照、调用参数及调用结果另按 ASCII-safe JSON 计量，
以先达到的上限为准。
超限时不把截断数据当完整结果；保留文本降级或明确失败，不重跑工具。

## 离线联调与验证边界

在本仓库执行：

```sh
uv run --no-sync python tests/fixtures/mcp_apps_agent.py --state-dir /tmp/mcp-apps-acceptance
```

该入口使用真实 `BoxACPAgent`、ACP stdio 及 `mcp_apps_server.py` 的 MCP stdio，
模型为固定脚本，不读取用户配置、登录 token 或调用模型网络端点。
正常 `initialize` 后轮询 `_mcp/status`，等待 `flight-fixture.state == "connected"`；
`session/new` 的 cwd 使用上述目录内的 `workspace`，再发送一次普通 `session/prompt`。
原调用 ID 固定为 `flights-original`；`refresh_flights` 是 App-only 工具，
`calls.jsonl` 记录实际执行，可用来核对刷新及历史恢复没有重复调用。

直接回归为 `tests/test_mcp_apps.py`、`tests/test_acp_mcp_apps.py`。
源码测试和离线 fixture 只证明对应源码及协议链路；不证明正式 runtime 已构建、
安装或发布。客户端原生验收、正式打包与部署状态应分别记录。

### Turn-scoped background delegation

A local server supporting direct progress can opt in when the host advertises
`background: true` on the progress request. Return boolean `com.raccoon/backgroundDelegation`
in result metadata with registered progress channels. This extends the next
turn-local `plugin_delegate` definition. Each background call needs one of those
channels, explicit tools, and disjoint write scopes. Only general read or
path-scoped file jobs without interactive prompts are eligible. Foreground
calls and servers that do not negotiate support keep the existing contract.

Start with `background=true` and optional `seconds` (default 240). The child
uses the parent execution limits and shared delegated budget. For example,
given a registered channel, call `plugin_delegate` with these arguments.

```json
{"task":"Compare docs/a.md and docs/b.md","required_tools":["report_progress_0123456789abcdef","read_file"],"background":true}
```

Use task wait with wait_for any, all, or a job ID for once-only collection.
Use task read with read_result and offset for longer results, or task cancel
with cancel_job. At most four jobs run concurrently and 48 can start per
turn. Ending the owning turn cancels outstanding jobs and discards handles.
No remote job IDs or persistent worker processes are created.

Resolve required user choices before launching jobs. If a turn-ending
interactive tool is requested with outstanding results, the host returns
instructions to collect or cancel first. The question is not submitted or
automatically answered by this guard. With no outstanding results normal
interactive behavior applies.

### Per-assignment dispatch policy

A local standard tool with progress and background delegation can additionally
advertise `com.raccoon/autoDispatch: true`. Only when the host sends
`autoDispatch: true` in the progress request may its response metadata map
`com.raccoon/autoDispatch` to a dictionary of offered progress names and default
durations (integer seconds, 1–900). A response alone never starts work.

A new `plugin_delegate` call explicitly selecting one such channel in `required_tools`
returns a job receipt for eligible reads and disjoint scoped writes, even when
the caller omits background. Existing permission, scope, concurrency, and deadline
checks apply. Interactive and other ineligible calls remain synchronous.
An explicit background=false keeps synchronous behavior. Collect with wait_for=any
and review each completed result before waiting again. The worker reports
background_started on these negotiated channels. For a fixed foreground tool
list, supply progress_channel separately to observe invocation start and outcome
without granting a reporter to the child. Unselected calls retain their contract.

### 可选的协作检查

支持后台委派的本机标准插件可在工具描述和返回的 _meta 中同时指定
`com.raccoon/batchChecks: true`。只有本轮实际提供有效进度通道时才启用。
内置文件读取默认可与相邻且兼容的搜索调用并发，无需插件提供此选项。
逐项权限检查、写入顺序和交互保护仍生效。详见[工具执行流程](../design/tool-skill-workflows.md)。
成功的长命令输出及检索正文在进入历史前保留可回读的摘要，原文保存失败时保留原内容。
不改写此前已发送的消息。该选项随主回合结束失效，不继承到子回合。
