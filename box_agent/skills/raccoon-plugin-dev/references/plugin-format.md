# 插件格式与入口

新插件用 [Agent Plugins 1.0.0 清单](https://agent-plugins.org/schemas/1.0.0/plugin.schema.json)。根目录的 `plugin.json` 声明 `$schema`、`name`，建议提供语义化版本和简短说明。标识使用小写英文字母、数字、点或短横线，首尾是字母或数字，不连续使用两个点或两个短横线，最多 64 个字符。避开内置标识 `browser`、`computer-use`、`video` 和 `raccoon-usage-monitor`。

技能名规则更窄。插件可以叫 `team.report`，技能请用 `team-report`。放在 `skills/team-report/SKILL.md`，文件头必须有相同的 `name` 和非空的 `description`（最多 1024 字符）。可对照[会议待办指令](../assets/sample-meeting-actions/skills/sample-meeting-actions/SKILL.template.md)。技能名含点、下划线或连续短横线会导致技能和对应入口被跳过。

## 小浣熊入口

以下字段放入 `extensions["com.raccoon"]`。参考[完整清单](../assets/sample-session-stats/plugin.json)。新建扩展时不需要声明来源或系统组件。

| 目标 | 写法和检查方法 |
| --- | --- |
| 列表 | `displayName` 填用户看到的名称，根清单的 `description` 说清能完成什么。 |
| 输入框 | 在 `slots` 中放 `{"type":"composer_toggle","skill":"extract-actions","title":"提取待办"}`。选择后发一条测试消息，验证技能实际生效。 |
| 右侧面板 | 在 `slots` 中放 `{"type":"aux_pane","tool":"show_bar_chart","title":"条形图"}`。使用服务声明的原始工具名，区分大小写。工具必须返回 MCP App 视图，仅返回文字不会生成交互页面。 |
| 会话标题栏 | 每包一个 `conversationHeader` 对象。正文为纯文本，`title` 和 `content` 分别最多 80、512 个 UTF-16 单元。可选 `icon` 和 `locales`。 |

每包最多 32 个 slots，同类目标不能重复，标题非空、最多 256 字符。标题栏图标可选 Activity、Gauge、Info、ChartNoAxesCombined、Plugin。翻译可填 zh、zh-TW、en、ja，每项仅含 title 和 content。避免控制字符，分行用 JSON 转义 `\u2028`。本机宽窗口下，从标题栏「本机插件」菜单选择名称，右侧会打开说明或对应面板。只有一个带动态读数的插件时，可直接点读数。窄窗口或旧版若显示弹层入口，收起右栏后悬停预览，点击固定，Esc 关闭。

| 正文变量 | 含义 |
| --- | --- |
| `{{model}}` | 当前选择的模型。无法据此推断实际路由供应商。 |
| `{{cacheHitRate}}` | 最近完成的回复中，缓存命中输入量除以总输入量。明确未命中显示 0.0%，缺数据或分母无效显示“—”。 |
| `{{tokensPerSecond}}` | 同一轮输出 token 数除以整轮秒数，含工具等待时间。缺少有效数据时显示“—”。 |

这些变量由客户端替换，技能无法从中取得对话对象或真实读数。动态面板需要配套的 MCP App，使用 `ui://` 资源。只有提供 `resourceUri` 后才可关联 `server`、`tool`、`badgeTool`，或设置宽度 300–560、高度 240–640。不能用任意网页替代受支持的资源。

## 需要调用程序时

交互图表示例有四个配合工作的文件。保留这一套通信方式，只改与需求有关的部分。如果换成到访人数等具体业务，同步修改技能指令、服务提示、页面标题和单位。用新的 `title` 和 `items` 生成测试 JSON，放在插件目录外。

- [mcp.json](../assets/sample-bar-chart/mcp.json) 声明本机通过标准输入输出启动的工具服务（MCP）。示例用 `python`，需要 Python 3，无第三方依赖。若客户端只能找到 `python3`，改副本里的 `command` 并复测。插件自带文件通过 `${PLUGIN_ROOT}` 定位，需保留的数据写入 `${PLUGIN_DATA}`。不要写死开发机路径。
- [绘图指令](../assets/sample-bar-chart/skills/sample-bar-chart/SKILL.template.md) 描述何时调用工具、参数和失败时的反馈。服务可能在选中技能后才连接。不要把完整对话或凭据发给服务。
- [server.py](../assets/sample-bar-chart/server.py) 在 `tools/list` 声明工具和 `_meta.ui.resourceUri`，`tools/call` 返回本次数据 `structuredContent`，`resources/read` 提供对应的 `text/html;profile=mcp-app` 页面。标准输出只写协议消息。服务名、工具名、页面地址分别核对。面板入口的 `tool` 必须匹配工具原名，不加 `mcp__服务名__` 前缀。`preferredDisplayMode: "panel"` 仅表达偏好。
- [chart.html](../assets/sample-bar-chart/chart.html) 完成 `ui/initialize` 握手后从父窗口接收 `ui/notifications/tool-result`。只渲染这次结果。用 `textContent` 显示用户文本，切换占比只更新本页。不要依赖浏览器直接打开 HTML 来验收宿主交互。

**实测顺序**　先用输入框入口发一组数据 A，等工具返回后打开图表。再发另一组 B，从原消息重开 A。数据应仍为 A，重开和切换不增加绘图调用次数。新会话中还没调用工具时，面板可能没有可看的结果。若只收到文字，检查是否真的调用工具、返回了对应资源、客户端支持交互视图。

## 排查

- 安装后没入口时，先检查是否已启用，安装的是不是刚修改的副本，入口指向的技能或工具是否真实存在。查看诊断结果里有没有被跳过的资源。
- 安装预览显示缺少程序时，先确认客户端能找到所需命令。若用户选择仅安装可用部分，技能可用也不代表图表服务已安装。补齐依赖后从完整目录重新安装并核对服务。
- 提示缺文件时，保留原工程和数据，从完整插件目录重装。提示同名冲突时，先查已安装的包、用户技能与服务，避免覆盖别人的内容。
- 状态待确认时先刷新，工具运行中等它结束。切换账号不能解决本机插件冲突。云端的兼容性、授权和同步另行验证。
