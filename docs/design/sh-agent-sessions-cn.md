# SH 助手的实例生命周期与历史对话

依据 [box-agent-backend 概要设计](https://sensetime.feishu.cn/wiki/BU9rwkfYOiNhw3k05i3ckZNpn0d)。首期只补齐 Box-Agent 的会话列表与向前翻页。Go 服务的部署、身份认证和进程管理属于对接前提。

## 单机部署与数据边界

- Web 和桌面端通过 WebSocket 连接 Go 服务 box-agent-backend。该服务直接通过 stdio 启动本机 [Box-Agent](../../box_agent/acp/server.py)，无需单独部署 Gateway。它管理用户、工作区、Agent 进程、Skill 和 MCP，维护临时路由、订阅和短期补发缓存。
- 每个活跃用户独享一个进程。同一用户多个页面复用该进程，不同会话可以并发。同一会话可多端查看，只有当前写入端可提交、取消和审批。后端按身份和会话分发事件，映射各连接的 JSON-RPC 请求 ID，并将响应发回原页面。
- 宿主在启动前为每个可信身份指定独立、持久的 [BOX_AGENT_HOME](../../box_agent/user_paths.py)。查询范围是整个进程所属的数据目录。不得将不同用户路由到同一配置目录。目录配置无法替代系统账号或容器的文件与命令隔离。
- 工作目录为 `/data/box-agent/workspaces/{user_id}/{workspace_id}/`。同一用户多个会话可以共用工作区。后端根据登录身份校验工作区，将受控绝对路径作为 cwd 传给 Agent。会话文件、运行配置、工作文件分开保存。前端原样沿用 Agent 返回的 sessionId。配置显式 BOX_AGENT_HOME 时，[启动配置](../../box_agent/config.py) 中的默认 agent.workspace_dir 应位于该目录内。业务工作区通过 session/new 或 session/resume 的 cwd 单独指定。
- [Session Log](../../box_agent/session_log.py) 是唯一持久会话状态来源。用户文件及会话数据跨实例保留。后端无需另存聊天正文或会话映射。授权凭证按当前登录态获取，不能从历史重建。

## 断线和恢复

页面关闭只释放订阅，不代表用户取消任务。实例仍在线时重新鉴权、订阅并补发短期缓存。审批、任务、资源更新及写入清理完成后才可空闲回收。旧写入者未确认退出时禁止启动竞争写入者。

实例回收后，宿主以原身份目录重启并初始化，查询原会话，校验工作区后携原 sessionId、cwd 和宿主配置调用 session/resume。仅查看历史无需恢复。继续对话不传 replayFromTurnId，不重发旧 Prompt。若原目录不符或历史缺失，反馈恢复失败并保留原记录。结果未知的工具或模型请求不能自动重放。

## 第一期 ACP 接口

初始化返回的 `agentCapabilities.sessionCapabilities.list` 为空对象表示支持列表。扩展能力通过 `_meta.sessionHistory.protocolVersion` 声明版本 1。查询只读，不申请写锁、不启动模型、工具或 MCP，不更改会话绑定。以下 JSON 为示例。

### 会话列表

```json
{"jsonrpc":"2.0","id":1,"method":"session/list","params":{}}
```

```json
{"jsonrpc":"2.0","id":1,"result":{"sessions":[{"sessionId":"019b4d31-7b01-7000-8000-000000000001","cwd":"/data/box-agent/workspaces/10001/default","title":"交通日报","updatedAt":"2026-12-23T08:00:00Z"}]}}
```

可传绝对路径 cwd 精确过滤。一次返回所有有有效用户输入的会话，最近活动在前，不返回 nextCursor。无结果返回空数组。标题可缺省，由前端按标题过滤。列表不重新生成标题。updatedAt 是最后一条有效展示消息的 UTC 时间。仅恢复或查看不会将旧会话置顶。不要传 cursor。单个不可读的日志不阻塞其他会话。

### 历史分页

```json
{"jsonrpc":"2.0","id":2,"method":"_session/history","params":{"sessionId":"019b4d31-7b01-7000-8000-000000000001"}}
```

```json
{"jsonrpc":"2.0","id":2,"result":{"sessionId":"019b4d31-7b01-7000-8000-000000000001","historyRevisionId":"initial","hasMore":true,"nextBeforeTurnId":"T26","turns":[{"turnId":"T26","turnStatus":"complete","updates":[{"sessionUpdate":"user_message_chunk","content":{"type":"text","text":"生成日报"},"_meta":{"replay":true,"turnId":"T26","eventId":"101:0","turnStatus":"complete"}}]}]}}
```

上例只展示首轮的第一个事件。下一页请求如下。

```json
{"jsonrpc":"2.0","id":3,"method":"_session/history","params":{"sessionId":"019b4d31-7b01-7000-8000-000000000001","limit":10,"beforeTurnId":"T26","historyRevisionId":"initial"}}
```

- limit 默认 10，范围 1～50。按用户主动提问计数，补充输入、附件、工具调用和结果随轮返回。过滤压缩副本、已被编辑替换的分支及内部指令。每轮 updates 复用 ACP 回放事件结构，禁止据此重新执行工具。查询只返回一次响应，不发送实时通知。
- 首次从最新往前选，之后传回 nextBeforeTurnId，不含锚点。页内按时间正序，旧页插入顶部。35 轮依次为 26～35、16～25、6～15、1～5。相同游标可重试。hasMore 为 false 时省略下一游标。按会话、历史版本、事件 ID 去重。
- historyRevisionId 可选，建议翻页传回。编辑冲突返回 HISTORY_REVISION_CONFLICT，找不到锚点返回 HISTORY_CURSOR_NOT_FOUND。两者都应重新查询最新页，成功后再替换旧数据。普通追加不改变修订版本。
- 轮次状态为 complete、cancelled、error、interrupted 或 running。工具结果未知保留 toolOutcomeUnknown，失效图片降级为占位文本。空历史正常返回空数组。

## 错误和接入边界

| 场景 | JSON-RPC code | 处理方式 |
| --- | --- | --- |
| 非绝对路径、列表传入游标 | -32602 | 修正 INVALID_CWD 或移除 INVALID_LIST_CURSOR 对应的参数 |
| 页大小、游标、修订号格式错误 | -32602 | 按 INVALID_HISTORY_LIMIT、INVALID_HISTORY_CURSOR、INVALID_HISTORY_REVISION 修正对应字段 |
| HISTORY_CURSOR_NOT_FOUND | -32602 | 当前有效分支找不到唯一锚点，刷新首屏 |
| HISTORY_REVISION_CONFLICT | -32011 | data.historyRevisionId 为最新版本，刷新首屏 |
| UNKNOWN_SESSION_ID、SESSION_LOG_CORRUPTED | -32012 | 核对用户目录与会话 ID，保留原始文件，不自动创建同名会话 |

[查询实现](../../box_agent/acp/session_query.py) 在工作线程扫描当前用户的 sessions 和 recovered-sessions。仅列出有用户提问的顶层会话。首期没有持久索引，列表读取量随历史日志总量增长，分页读取量随单会话长度增长。单页按轮数限制，图片和工具结果仍可能产生大响应，联调时需核对 Go 与浏览器消息大小限制。

[协议回归](../../tests/test_acp_session_query.py) 覆盖运行中查询、分页和错误隔离。[跨进程回归](../../tests/test_acp_input_restart_stdio.py) 在恢复会话前通过 stdio 查询列表与历史。

## 后续计划

1. 验收两个用户独立数据目录、同用户两个页面、多工作区、运行中查询、断线重连、历史编辑、35 轮翻页和跨进程恢复。确认 Go 转发允许新增方法，列表 cwd 仍由后端复核。
2. 评估直达链接按 ID 查询原工作目录、归档、后台会话来源标记、大资源分块。session/close 只释放运行时。首期不增加独立索引或数据库。
3. 定时调度建议由常驻 Go 服务按需唤起实例，另行确认无人值守授权。模型代理、审计、调度均未纳入本次变更。
