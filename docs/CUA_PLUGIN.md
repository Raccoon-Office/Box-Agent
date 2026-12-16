# CUA 插件配置与启动边界

Box-Agent 的原生 macOS 应用入口是 `cua_repl_js`。安装命令、模型图片能力配置和验收步骤见 [CUA 插件使用指南](CUA_PLUGIN_GUIDE_CN.md)。

## Driver 与宿主

| 场景 | Driver 来源 | daemon 归属 |
| --- | --- | --- |
| 独立 CLI（macOS ARM64） | `box-agent install-cua` 将通过校验的版本发布到用户资源目录。REPL 从 `current-repl.json` 定位安装，并读取安装记录。 | CLI 按需启动并清理自己持有的 daemon。 |
| 小浣熊桌面端 | 宿主通过 `BOX_AGENT_CUA_RUNTIME_CONFIG` 提供启用状态、Driver 绝对路径和私有 endpoint。显式路径优先。 | 桌面端管理安装、系统权限和 embedded daemon。Box-Agent 在 external 模式连接该 endpoint。 |

REPL 和原有固定工具共用 Driver 的连接与系统权限检查，不额外绑定源码提交、版本或后台程序哈希。Driver 不需要提供 `doctor` 或 `health_report` 构建信息。官方下载只在下载时校验压缩包 SHA-256，安装和复用时检查版本。自备包继续按收据校验文件和签名。桌面端有独立的资源清单，更新 Box-Agent 源码后，已安装的客户端仍使用其随包 runtime 和配置。

## 配置与装配

独立 CLI 配置示例适用于你愿意授予本地代码完整访问权限的会话。ACP 使用宿主传入的会话档位。

```yaml
tools:
  enable_mcp: true
  allow_full_access: true
plugins:
  repl:
    trusted_local_code: true
  cua:
    server_name: computer-use
    feed_screenshots: true
    persist_images: true
    runtime:
      enabled: true
      mode: standalone
```

`initialize_base_tools` 准备内部 CUA 服务。`prepare_repl` 检查 macOS、Node、可信代码设置和会话权限后注册模型工具。ACP 的标准、扩展和完整权限均可用 CUA。标准和扩展权限使用受 macOS 沙箱限制的 worker。桌面宿主的连接参数由内部服务持有。迁移时可移除原先为 CUA 添加的手工 MCP 配置。

## 一次调用如何执行

1. 模型读取 [computer-use Skill](../box_agent/skills/computer-use/SKILL.md)。如果当前工具列表提供 `cua_repl_js` 就直接调用；如果已拿到对应的 `tool_ref`，就按返回的 schema 用 `call_tool`；两者都缺少时，先用 `tool_search` 搜索 `cua_repl_js`。
2. 每次执行 CUA JS 前，运行时调用 `CuaService.prepare()`，校验 Driver 与 daemon。就绪后才把本格 JS 交给 worker。App adapter 通过 Driver 的内部连接执行原生操作。
3. 如果准备失败，调用返回 `runtime_component_required`，其中 `component_id` 为 `computer-use`、`code` 为 `CUA_SETUP_REQUIRED`，并携带原因。支持此协议的桌面端据此显示恢复入口，本格 JS 尚未执行。
4. 成功观察的文本和图片通过 REPL 返回。截图保存由 `persist_images` 和会话日志决定；下一次模型请求能否收到图片，还取决于 `feed_screenshots` 和模型的图片输入能力。模型可见的 App 方法、元素 ID 与截图坐标约定见 Skill 和绑定 App 时返回的 REPL 手册。
