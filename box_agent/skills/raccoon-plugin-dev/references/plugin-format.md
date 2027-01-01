# 插件格式与入口

新插件用 [Agent Plugins 1.0.0 清单](https://agent-plugins.org/schemas/1.0.0/plugin.schema.json)。根目录的 `plugin.json` 声明 `$schema`、`name`，建议提供语义化版本和简短说明。标识使用小写英文字母、数字、点或短横线，首尾是字母或数字，不连续使用两个点或两个短横线，最多 64 个字符。避开内置标识 `browser`、`computer-use`、`video` 和 `raccoon-usage-monitor`。

技能名规则更窄。插件可以叫 `team.report`，技能请用 `team-report`。放在 `skills/team-report/SKILL.md`，文件头必须有相同的 `name` 和非空的 `description`（最多 1024 字符）。可对照[会议待办指令](../assets/sample-meeting-actions/skills/sample-meeting-actions/SKILL.template.md)。技能名含点、下划线或连续短横线会导致技能和对应入口被跳过。

## 四个位置共用一份清单

在根目录 `plugin.json` 的 `extensions["com.raccoon"]` 下写 `ui.version` 和 `ui.entries`。下面是一个完整的扩展示例。它对应[随手画图](../assets/sample-bar-chart/plugin.json)，省略了翻译和排序表单。需要该示例中的技能、服务和网页才能运行。

```json
{
  "displayName": "随手画图",
  "ui": {
    "version": 1,
    "entries": [
      {
        "placement": ["menu", "toolbar"],
        "skill": "sample-bar-chart",
        "title": "画条形图",
        "icon": "Columns2",
        "order": -15
      },
      {
        "placement": "header",
        "title": "绘图说明",
        "content": "提供 1 至 12 组名称和非负数。",
        "icon": "Info",
        "order": -10
      },
      {
        "placement": "panel",
        "tool": "show_bar_chart",
        "title": "条形图",
        "order": -5
      }
    ]
  }
}
```

| placement | 最少填写 | 何时可见 |
| --- | --- | --- |
| `menu` | `skill`、`title` | 输入框左下角「＋」菜单 |
| `toolbar` | `skill`、`title` | 输入框底部工具栏 |
| `header` | `title`、`content` | 本机会话标题栏的「本机插件」菜单或浮窗 |
| `panel` | `tool`、`title` | 同一工具返回交互视图后，可从消息或宽窗口的「本机插件」菜单打开右侧结果 |

- 每个插件最多 32 条声明。每个技能只写一条，两处共用请用数组，顺序不影响行为。同一个工具只绑定一个结果入口，可有多个不同工具。每包一个标题栏。不要把 header 或 panel 放进输入区数组。菜单与底栏共用一个标签，撤销、设置、发送也只有一份。菜单里的弹窗应用后可在底栏重开。
- 标题栏和结果面板可以各自打开。一个工具多次出图时菜单显示一个最新可用结果，原消息仍能重开对应的旧图。面板出现前不会自动调用工具。在窄窗口，从消息查看结果或使用全屏，标题栏可悬停、点击固定。只放标题栏仍需至少一个有效技能或服务。
- 列表名用 `displayName`。同一位置的 `order` 为 −1000 到 1000 的整数，默认 0，小的在前，同值保持发现顺序。标题用纯文本或多语言对象，例如 `{"zh":"提纲","zh-TW":"大綱","en":"Outline","ja":"概要"}`，缺翻译时用 zh。标题最多 80 个 UTF-16 单元。标题栏正文同样支持多语言，最多 512 个单元，分行用 JSON 转义 `\u2028`。不写控制字符。
- 输入区图标可用 `Plugin`、`Columns2`、`SlidersHorizontal`、`FileText`、`ListChecks`。标题栏和结果可用 `Activity`、`Gauge`、`Info`、`ChartNoAxesCombined`、`Plugin`。省略时使用默认图标。
- `skill` 只指向本包的已安装技能。面板的 `tool` 使用原始工具名，区分大小写。配置入口不会新增工具、模型、权限或自动发消息。停用或卸载后所有位置一同撤下。

## 输入区设置

无 `dialog` 时点击选用，再点移除。要设置参数，给同一条输入区声明添加下面的 `dialog` 对象。标题和标签支持多语言。设置只随本条草稿，应用后由用户决定是否发送，取消保留原值。发送时模型会收到本条消息中 `plugin_settings` 列表的 `plugin`、`skill` 和 `values`，在技能中说明字段含义。不要收集密码、密钥或令牌。

```json
{
  "type": "form",
  "title": "提纲设置",
  "fields": [
    {"type": "text", "key": "audience", "label": "读者", "maxLength": 60, "required": true},
    {"type": "number", "key": "length", "label": "章节", "min": 1, "max": 10, "default": 3},
    {"type": "switch", "key": "summary", "label": "附摘要", "default": true},
    {"type": "select", "key": "tone", "label": "语气", "default": "plain",
     "options": [{"value": "plain", "label": "平实"}, {"value": "light", "label": "轻松"}]}
  ]
}
```

每个表单 1 至 16 个字段，`key` 用英文字母开头，可加数字、下划线和短横线，最多 48 个字符，不重复。文本 `maxLength` 为 1 至 1024。数字使用整数。单选 1 至 32 项，值唯一且默认值在其中。可在表单和字段上补充 `description`，最多 300 个单元。不能写执行脚本或网页地址替代弹窗。

多方案专用的 `dialog.type` 为 `variants`。需绑定本插件的一个 `panel` 工具，配置 `modes`、`counts`、`formats`、`styles` 和 `defaults`。这类工具必须实现候选生成与回传，并配套支持 `pluginVariants` 的运行时。普通设置用 `form`。

## 标题栏正文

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
- [server.py](../assets/sample-bar-chart/server.py) 在 `tools/list` 声明工具和 `_meta.ui.resourceUri`，`tools/call` 返回本次数据 `structuredContent`，`resources/read` 提供对应的 `text/html;profile=mcp-app` 页面。标准输出只写协议消息。服务名、工具名、页面地址分别核对。`placement: "panel"` 的 `tool` 必须匹配工具原名，不加 `mcp__服务名__` 前缀。`preferredDisplayMode: "panel"` 仅表达偏好。
- [chart.html](../assets/sample-bar-chart/chart.html) 完成 `ui/initialize` 握手后从父窗口接收 `ui/notifications/tool-result`。只渲染这次结果。用 `textContent` 显示用户文本，切换占比只更新本页。不要依赖浏览器直接打开 HTML 来验收宿主交互。

**实测顺序**　先用输入框入口发一组数据 A，等工具返回后打开图表。再发另一组 B，从原消息重开 A。数据应仍为 A，重开和切换不增加绘图调用次数。新会话中还没调用工具时，面板可能没有可看的结果。若只收到文字，检查是否真的调用工具、返回了对应资源、客户端支持交互视图。

## 排查

- 安装后没入口时，先检查是否已启用，安装的是不是刚修改的副本，入口指向的技能或工具是否真实存在。查看诊断结果里有没有被跳过的资源。
- 安装预览显示缺少程序时，先确认客户端能找到所需命令。若用户选择仅安装可用部分，技能可用也不代表图表服务已安装。补齐依赖后从完整目录重新安装并核对服务。
- 提示缺文件时，保留原工程和数据，从完整插件目录重装。提示同名冲突时，先查已安装的包、用户技能与服务，避免覆盖别人的内容。
- 停用后，菜单、底栏、标题栏和结果面板入口会一起撤下。当前任务可能失去这个插件的能力。看到历史卡片提示无法连接时，按卡片上的插件标识和版本，到「能力中心 → 插件」检查安装和启用状态，再点「重新加载」。
- 重新启用后，旧卡片可能只显示已保存的文字。这是正常的历史保护，不能用新连接替旧卡片执行操作。要验证交互面板，请用新数据再生成一张图。切换账号不能解决本机插件冲突。云端的兼容性、授权和同步另行验证。

## 迁移旧包

支持统一协议的本机客户端和 Agent 配套使用。新清单不需要 `slots`、`composer` 或 `conversationHeader`。当 `ui` 版本为 1 且列表有效时，以这一份为准，不把旧入口叠加进来。发现问题用 `scripts/check_entries.py` 检查生成后的目录，再用已配套的 Agent 检查实际投影。检查结果中的 `composer_toggle` 和 `aux_pane` 是内部绑定，菜单与底栏只对应一个绑定。标题栏在安装列表中核对。

| 原写法 | 迁移到 ui.entries |
| --- | --- |
| `slots` 中的 `composer_toggle` 及同技能 `composer.entries` | 合并为一行，去掉 type，补上 placement、skill、title，保留需要的 icon、order、dialog |
| `conversationHeader` | 加上 `"placement":"header"`，保留现有字段。原有 `locales` 可继续配合纯文本标题和正文使用 |
| `slots` 中的 `aux_pane` | 改为 `"placement":"panel"`，保留 title 和 tool |

旧包仍走原有入口。旧客户端或旧运行时可能只识别旧格式，需要兼容这类环境时保留独立的旧版安装包。在旧包基础上改版请提升版本、重新安装。云端继续按原有协议独立授权。
