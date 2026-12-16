# CUA 插件使用指南

## 安装与授权

在 macOS ARM64 的独立 CLI 中安装 Driver，无需预先配置模型。可以使用默认下载源，或指定可信发布方提供的配套包与收据。

```bash
box-agent install-cua
# 镜像内容须与内置下载哈希匹配
RACCOON_CUA_DOWNLOAD_BASE_URL=https://cdn.example.com/computer-use/ box-agent install-cua
# 使用本地构建产物
box-agent install-cua --archive /path/to/driver.tar.gz --manifest /path/to/driver-release.json
```

默认下载 0.38.0，下载时按内置 SHA-256 校验压缩包。安装和复用官方驱动时检查版本，不重复计算可执行文件哈希，也不主动调用 Gatekeeper。macOS 自身的安全策略仍然生效。REPL 不再额外绑定 Driver 的源码提交、版本或后台程序哈希，也不要求提供 `doctor` 或 `health_report` 构建信息；运行时只检查原有的启用状态、连接和系统权限。本地包仍比对收据中的平台、大小和可执行文件哈希。测试用 ad-hoc 包须在本地包命令末尾显式加 `--allow-development-signature`，并通过代码签名校验。

CLI 与 REPL 通过用户资源目录中的 `current-repl.json` 找到安装。默认目录是 `~/.box-agent/resources/cua-driver/`，可用绝对路径 `RACCOON_CUA_RESOURCE_DIR` 覆盖。旧安装若只有 `current.json`，请重新运行安装命令，以便验证归档并建立收据。校验通过后才会原子切换记录。其他平台保留通用 Driver 下载方式。

按 CLI 输出的路径执行 `"<驱动绝对路径>" permissions grant`，完成授权后重启 CLI。小浣熊桌面端使用「桌面控制」设置安装与授权，由客户端提供 Driver 路径和 endpoint，重启消费该 runtime 的宿主后在新会话验收。

## 工具调用

配置示例见 [CUA 插件配置与启动边界](CUA_PLUGIN.md#配置与装配)。独立 CLI 使用 `tools.allow_full_access`，macOS ACP 的标准、扩展及完整权限均可使用 CUA；标准和扩展权限需要可用的 worker 沙箱。两者均需要启用 MCP、可信 REPL 并能解析 Node。桌面端还需要开启桌面控制。

旧 MCP 配置里，`computer-use` 或 `plugins.cua.server_name` 对应条目的 `disabled: true` 仍然优先，即使桌面宿主开启了 CUA。刷新配置后，已有 REPL 的下一次桌面操作也会被拒绝。移除禁用设置并刷新后，新会话按插件、宿主和会话权限决定是否开放 CUA。

1. 读取 `computer-use` Skill。本次工具列表直接提供 `cua_repl_js` 时，按 schema 传入参数；已有当前 `tool_ref` 时，通过 `call_tool` 调用，把目标参数序列化一次放进字符串 `arguments_json`。缺少入口或引用失效时，先用 `tool_search` 搜索 `cua_repl_js`。
2. 新会话的第一格可以用 `var app = await cua.getApp("Calculator");` 绑定计算器。每次执行 CUA JS 前都会先检查 Driver 与 daemon。CLI 管理自己的 daemon，external 模式连接桌面宿主的 daemon。
3. 读取返回的手册和初始窗口状态。下一格可用 `await app.getAXState();` 观察当前窗口。界面改变后用新观察里的元素 ID；坐标操作使用手册指定的截图及坐标空间。
4. 若收到 `CUA_SETUP_REQUIRED`，本格 JS 尚未执行。根据具体原因恢复安装、权限或连接，再重试。工具尚未注册时先检查会话权限、Node 和可信代码配置。

## 模型识别和图片注入

插件不会仅因为模型名称看起来像视觉模型就无条件发送图片。它按以下顺序读取模型的图片输入能力：

| 检查来源 | 结果 |
| --- | --- |
| LLM adapter 的 `supports("image_input")` | 明确返回 `true` 或 `false` 时优先使用 |
| LLM adapter 的 `capabilities["image_input"]` | 明确声明时使用 |
| 当前模型候选的 `tags` 包含 `vision` | 判定为支持图片 |
| 模型名包含 `vision` 或 `deepseek-vl` | 作为兼容性启发式判定为支持 |
| DeepSeek API 或 `deepseek-*` 文本模型 | 判定为不支持 |
| 其他情况 | 能力未知，不发送图片 |

只有最终结果为 `true` 时，CUA 截图才会进入下一次模型请求。结果为 `false` 或 `None` 时，模型仍能看到 CUA 工具返回的文本状态，但不会收到图片。这是为了避免把图片块发送给普通文本模型。

截图保留 Driver 返回的字节和像素尺寸，Box-Agent 不再进行二次缩放。图片随本次 REPL 调用的结果进入视觉链路。截图明确无效或采集失败时只保留工具状态；下一次请求消费图片后，后续请求不会自动复用旧截图。

如果接入自定义模型，推荐在 LLM adapter 或模型目录中明确声明 `image_input: true`，或给对应模型候选增加 `vision` tag；不要依赖模型名称猜测。

### 在 `config.yaml` 登记自定义模型的图片能力

对于 OpenAI 兼容的自定义网关（例如 TokenHub），可以在主模型配置中显式登记能力。当前 Box-Agent 的 `config.yaml` 使用顶层模型字段，因此这里写成 `image_input`，不是再包一层 `llm:`：

```yaml
api_base: "https://tokenhub.sensetime.com/v1"
provider: "openai"
model: "你的模型名"
api_key: "YOUR_TOKENHUB_API_KEY"
image_input: true
```

`api_key` 只应保存在本机配置或 `auth.json`，不要把真实 key 提交到仓库。配置写入后，可以先确认 Box-Agent 读取到了声明：

```bash
box-agent config --json | jq '{config_file, model: .llm.model, image_input: .llm.image_input}'
```

`image_input` 只接受布尔值：

- `true`：允许 CUA 插件把最新截图作为图片输入发送给该模型；
- `false`：明确禁止图片输入，即使模型名包含 `vision` 也不会注入截图；
- 不写该字段：按上面的 adapter、模型候选和兼容性规则判断；最终能力仍未知时不发送截图。

该字段用于 CLI 和 ACP 默认模型 client，并随 `for_model` 绑定保留。ACP 宿主使用模型 profile 时，还需满足下文的 profile 能力规则。它只是 Box-Agent 对模型能力的声明，不会探测或修改服务端模型能力；填写 `true` 前应先确认该模型的接口确实接受 OpenAI 风格的图片消息。API 的 `/models` 返回能力元数据时，也需要由操作者核对具体模型是否支持图片输入，Box-Agent 不会自动把任意 `image` 字段转换成该声明。

### ACP 会话使用模型 profile 时

ACP 的 profile 绑定会创建独立模型 client。图片能力按以下规则传递：

1. 宿主生成的 profile 可显式提供布尔字段 `imageInput`；该声明对 profile 的 `defaultModel` 生效，`false` 也会保留并优先于主模型配置。
2. profile 没有对当前模型声明能力时，只有其 **provider、API 地址和会话选中的 model** 都与 `config.yaml` 默认 client 一致，才继承该 client 显式声明的 `image_input`。API 地址末尾的 `/` 不影响匹配。
3. 切换到不同模型、provider 或接口时，不继承其他模型的声明；该模型按自身能力规则判断。profile 的 `imageInput` 不自动扩展到同一接口下的其他模型。

例如，当前 ACP 会话与 `config.yaml` 都选择相同接口上的 `gpt-5.6-sol/azure_L/sfa`，顶层设置 `image_input: true` 后，匹配的 profile client 会保留该声明。若宿主管理另一模型，需在宿主生成对应 profile 时声明其能力，例如以下 profile 字段：

```json
{
  "defaultModel": "你的视觉模型名",
  "imageInput": true
}
```

这只是 profile 字段片段，不是完整 registry。模型 profile revision 由宿主管理，不要手工覆盖生成的 registry 或修改已有 revision。使用这些规则需要包含该修复的 Box-Agent runtime；更新源码后，需重新构建、安装并重启 ACP 宿主，再新建会话验收。`box-agent config --json` 显示默认模型配置，不能单独证明宿主 profile 会话的实际能力。

## 会话截图

`persist_images` 为真且会话有 SessionLog 时，图片可保存为 `images/<sha256>.<ext>`，工具结果中的 `raw_output.mcp_image_references` 保存引用。可在对应的 `~/.box-agent/sessions/<session>/session.jsonl` 中核对路径。

图片进入模型请求还要求截图有效、`feed_screenshots` 开启且模型明确支持图片输入。符合条件的图片随工具结果后的下一次请求发送，保留 Driver 原始尺寸。排查坐标问题时，应以当前窗口最近一次有效截图为依据。

## 验收与排错

在新会话发送「用计算器算 23 × 7，从计算器界面读回结果」。在调用记录中确认目标是 `cua_repl_js`，并从最后的 AX 观察或截图核对结果 161。安装命令和 `box-agent doctor` 各自只覆盖执行链的一部分。

| 现象 | 如何核查 |
| --- | --- |
| 找不到工具 | 检查 macOS、会话权限、可信 REPL、Node 和 CUA 运行配置。可用的模型入口包括 `cua_repl_js` 和用于清除 JS 会话状态的 `cua_repl_reset`。 |
| 出现组件恢复卡 | 回执为 `runtime_component_required`，含 `component_id=computer-use` 和 `code=CUA_SETUP_REQUIRED`。按具体原因在桌面控制设置中安装、授权或恢复服务。 |
| 升级后仍连接旧版本 | 检查实际 Driver 路径、安装收据及宿主正在运行的 daemon。桌面端显式路径优先；替换 runtime 后重启宿主并新建会话。 |
| 模型没有收到截图 | 先确认截图成功，再检查 `plugins.cua.feed_screenshots`、`BOX_AGENT_CUA_VISION` 和当前模型的图片能力。启用 `persist_images` 且有 SessionLog 时，可用 `raw_output.mcp_image_references` 核对图片文件、哈希和尺寸；实际收图须核对工具调用后的模型请求。 |
| 关闭桌面控制 | CLI 可设置 `plugins.cua.runtime.enabled: false` 后重启；桌面端使用桌面控制开关。只需关闭模型图片输入时，设置 `feed_screenshots: false` 或 `BOX_AGENT_CUA_VISION=false`。 |
