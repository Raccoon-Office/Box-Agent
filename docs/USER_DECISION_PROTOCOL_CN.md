# 用户决策协议

`request_user_decision` 是内置工作流和用户 Skill 共用的公共声明式决策能力。
Skill 只提供文本与稳定选项 ID；交互宿主负责渲染、计时和续跑，Box-Agent 运行时负责校验超时策略。
Skill 不能通过该协议注入自定义 UI。

只有 2-6 个选项会实质改变用户可见的交付范围、格式或内容方向时才使用该工具。
内部实现与恢复细节由模型自行决定；缺少必要事实使用 `request_user_input`；任务结束
后的输入框推荐继续使用 `follow_up_suggestions`。

工具参数 `allow_freeform` 默认为 `true`：省略时，请求中的 `allowFreeform` 为 `true`，宿主可展示自定义输入框。显式传入 `false` 仍会关闭自由输入。此默认值仅影响新请求，不修改已有会话中保存的请求。

## 请求事件

工具成功后通过 `update_tool_call.rawOutput` 发送：

```json
{
  "type": "user_decision_request",
  "schemaVersion": 1,
  "requestId": "decision_...",
  "status": "waiting",
  "question": "请选择交付范围。",
  "decisionKind": "delivery_scope",
  "options": [
    { "id": "keep_full", "label": "保持完整版本" },
    { "id": "prototype", "label": "先交付原型" }
  ],
  "allowFreeform": true,
  "defaultOptionId": "keep_full",
  "autoSubmit": {
    "allowed": true,
    "requestedSeconds": 30,
    "effectiveSeconds": 30,
    "behavior": "submit_default"
  },
  "resumeBehavior": "continue_existing_task"
}
```

模型可以申请超时，但只有调用声明低风险、可回退并保持用户明确意图时，运行时才会
启用。认证、授权、删除、付费、购买、发布和外部消息决策永不自动提交。无效或宿主
不支持的超时数据降级为人工选择。

决策遵循“安全主路径优先推进”：如果模型能在不改变用户可见结果的前提下自行选择，
就不应弹卡；如果确需展示选择，但其中一个选项能安全延续用户的明确请求，应将其设为
默认项并申请 15-30 秒超时。只有没有明确安全默认项或涉及敏感决策时才保持纯人工选择。
“技术上可执行”本身不足以自动提交，默认路径还必须低风险、可回退并保持用户意图。

## ACP 根据宿主身份选择默认交互方式

ACP 新建、重新绑定和跨进程恢复会话时，复用既有的
`_meta.host_client_info.platform` 判断缺省模式。当前连接的 `initialize` 或本次会话请求
携带 `desktop-` 开头的平台标识时，默认 `interactive`，保留宿主的确认卡和倒计时。
Raccoon 桌面客户端已发送该标识，无需新增配置；不会仅凭标准 `clientInfo.name` 或
计划审批开关推断有没有界面。不完整的会话身份不能遮蔽连接初始化时已有的桌面身份。

没有桌面身份声明的 ACP 默认 `auto_default`，无需点击或补发确认文本。
这不是通用的 UI 探测：自定义有界面宿主应声明桌面平台，或明确指定 `interactive`。
`initialize._meta.user_decision_defaults.versions` 包含 `1` 表示支持该能力；旧 runtime
需要更新才能使用此默认行为。显式会话配置优先于上述缺省判断，例如：

```json
{
  "method": "session/new",
  "params": {
    "cwd": "/absolute/workspace",
    "mcpServers": [],
    "_meta": {"user_decision_mode": "interactive"}
  }
}
```

请求提供该字段时，创建及恢复回执返回实际采用的 `_meta.user_decision_mode`；
省略时按宿主身份选择模式，并保持原回执格式。显式 `auto_default` 也被接受；
未知或类型错误的值降级为 `interactive`，轻量 `utility` 会话不启用自动决策。
该模式是会话级配置，不接受通过 `session/prompt` 临时切换。恢复时使用本次请求的配置，
不继承旧日志中的模式。连接初始化已声明桌面身份时，恢复无需重复声明；只在会话请求
中声明身份的宿主应在恢复时继续提供身份或显式模式。宿主使用显式自动模式时，需要
正确处理下述已解决事件。

启用后，`request_user_decision` 仅对 `autoSubmit.allowed=true` 且默认选项有效的请求，
立即在当前执行轮次采用默认项，不等待真实倒计时、不需要点击或补发文本。
例如 PPT 制作模式和大纲确认可在同一个 `session/prompt` 内连续完成。
工具事件记录 `status=auto_submitted`、`selectedOptionId` 及 `resumeBehavior=continue_in_turn`；
已有 `trigger=timeout` 表示采用自动默认策略，不代表用户点击，也不代表等待了对应秒数。
宿主不得为这些已解决的事件再次显示等待卡或补发确认。

没有默认项、未申请超时、用户要求亲自确认而省略安全声明、或运行时拒绝自动提交时，
仍返回 `waiting_for_user`。该模式不启用 CLI 的“由模型自选”回退，也不影响缺必要信息、
权限、收费、发布、删除等等待；取消仍由原 ACP 取消流程处理。
`autoApprovePlan` 等计划审批开关不控制此模式。是否完成仍以实际执行回执为准，
自动选择不代表 PPTX 已生成或验收通过。

## 宿主回传

宿主通过同一个 ACP session 发送隐藏 prompt，并在
`session/prompt._meta.user_decision` 中回传以下数据；也接受 `userDecision` 别名：

```json
{
  "request_id": "decision_...",
  "tool_call_id": "call_...",
  "decision_kind": "delivery_scope",
  "selected_option_id": "keep_full",
  "selected_option_label": "保持完整版本",
  "trigger": "user"
}
```

`trigger` 为 `user` 或 `timeout`。自由输入使用 `custom_text`，不传
`selected_option_id`。旧宿主可以显示工具文本降级并等待人工回复，但不得自行构造或
静默提交默认项。

宿主应在 Skill 声明的业务选项之外固定提供“取消并直接对话”。取消只关闭卡片、停止
倒计时并将焦点交还输入框，不得伪造成业务选项，也不得自动发送隐藏续跑消息。用户的
下一条普通消息解除等待，并在同一任务中继续。

## Skill 编写规则

Skill 可以要求模型调用 `request_user_decision`，但工具调用后不得再用 Markdown 重复
同一组选项。选项使用稳定 ASCII ID，并说明用户可感知的差异；超时字段只是申请，不
是保证。Skill 没有声明超时也不妨碍模型按上述通用原则为安全主路径补齐默认项和超时
申请。协议 v1 不要求 Skill manifest 声明能力；未实现卡片的宿主保留人工降级路径。
