# 插件格式与入口

新插件用 [Agent Plugins 1.0.0 清单](https://agent-plugins.org/schemas/1.0.0/plugin.schema.json)。根目录的 `plugin.json` 声明 `$schema`、`name`，建议提供语义化版本和简短说明。标识使用小写英文字母、数字、点或短横线，首尾是字母或数字，不连续使用两个点或两个短横线，最多 64 个字符。避开内置标识 `browser`、`computer-use`、`video` 和会话预览标识 `raccoon-header-demo`。

## 小浣熊入口

以下字段放入 `extensions["com.raccoon"]`。参考[完整清单](../assets/sample-session-stats/plugin.json)。新建扩展时不需要声明来源或系统组件。

| 目标 | 写法和检查方法 |
| --- | --- |
| 列表 | `displayName` 填用户看到的名称，根清单的 `description` 说清能完成什么。 |
| 输入框 | 在 `slots` 中放 `{"type":"composer_toggle","skill":"extract-actions","title":"提取待办"}`。选择后发一条测试消息，验证技能实际生效。 |
| 右侧面板 | 在 `slots` 中放 `{"type":"aux_pane","tool":"show_text","title":"查看结果"}`。使用服务声明的原始工具名，区分大小写。工具必须返回 MCP App 视图，仅返回文字不会生成交互页面。 |
| 会话标题栏 | 每包一个 `conversationHeader` 对象。正文为纯文本，`title` 和 `content` 分别最多 80、512 个 UTF-16 单元。可选 `icon` 和 `locales`。 |

每包最多 32 个 slots，同类目标不能重复。标题栏图标可选 Activity、Gauge、Info、ChartNoAxesCombined、Plugin。翻译可填 zh、zh-TW、en、ja，每项仅含 title 和 content。避免控制字符，分行用 JSON 转义 `\u2028`。多个插件共用标题栏入口，收起右栏，在可编辑会话里悬停预览，点击固定，Esc 关闭。

| 正文变量 | 含义 |
| --- | --- |
| `{{model}}` | 当前选择的模型。无法据此推断实际路由供应商。 |
| `{{cacheHitRate}}` | 最近完成的回复中，缓存命中输入量除以总输入量。明确未命中显示 0.0%，缺数据或分母无效显示“—”。 |
| `{{tokensPerSecond}}` | 同一轮输出 token 数除以整轮秒数，含工具等待时间。缺少有效数据时显示“—”。 |

这些变量由客户端替换，技能无法从中取得对话对象或真实读数。动态面板需要配套的 MCP App，使用 `ui://` 资源。只有提供 `resourceUri` 后才可关联 `server`、`tool`、`badgeTool`，或设置宽度 300–560、高度 240–640。不能用任意网页替代受支持的资源。

## 需要调用程序时

服务清单用根目录的 [mcp.json](https://agent-plugins.org/schemas/1.0.0/mcp.schema.json)。下面只演示声明，交付时还需实现对应脚本和工具。确认用户机器有相应程序，插件文件从 `${PLUGIN_ROOT}` 读取，需保留的数据写入 `${PLUGIN_DATA}`。

```json
{
  "$schema": "https://agent-plugins.org/schemas/1.0.0/mcp.schema.json",
  "mcpServers": {
    "standard-view": {
      "type": "stdio",
      "command": "python",
      "args": ["-I", "-S", "${PLUGIN_ROOT}/view_server.py"]
    }
  }
}
```

服务可能在选中技能后才连接。先检查依赖再验证真实调用。工具描述需声明 UI 资源，可用 `_meta.ui.preferredDisplayMode` 的 `panel` 表达偏好。宿主决定显示方式。用两次不同的调用结果 A、B 测试重开 A 仍展示 A，不能重复执行工具。不要把对话全文或凭据传给服务。

## 排查

- 安装后没入口时，先检查是否已启用，安装的是不是刚修改的副本，入口指向的技能或工具是否真实存在。查看诊断结果里有没有被跳过的资源。
- 提示缺文件时，保留原工程和数据，从完整插件目录重装。提示同名冲突时，先查已安装的包、用户技能与服务，避免覆盖别人的内容。
- 状态待确认时先刷新，工具运行中等它结束。切换账号不能解决本机插件冲突。云端的兼容性、授权和同步另行验证。
