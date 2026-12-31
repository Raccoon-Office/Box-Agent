# Box-Agent

## 开发原则

- 默认信任项目自行打包、随产品发布的内部文件。不要无依据地假设其版本错误、内容损坏或被篡改，不要额外增加运行时哈希校验、版本清单比对等执行门禁。资源与版本的一致性应在测试、构建和发布阶段保证；实际加载或执行失败后，再按具体错误处理。
- **任何场景下，业务代码都不得替 Agent 决定提前终止任务。** 这条原则适用于所有功能和执行阶段，包括输入准备、模型请求、工具调用、重试和会话恢复。遇到状态变化、校验失败、权限拒绝、超时或其他异常时，禁止直接结束整轮对话、取消整个任务或退出进程。
- 将影响限制在具体操作，保留已完成的结果和可恢复的上下文，把发生了什么、哪些操作受限以及仍有哪些选择返回给 Agent。由 Agent 结合用户意图决定如何继续。能独立推进的步骤继续执行，确实缺少必要信息时保留进度并向用户询问。
- 持续执行必须尊重用户主动停止的指令及权限、计费和数据安全边界。不得绕过限制、无限重试或重放结果不明的写入。新增异常处理时，测试应验证受影响操作失败后，Agent 仍能获得反馈并继续处理其他步骤。
- 例如，用户修改已上传的原件后，由 Agent 判断沿用已读内容还是重新读取新版。写入冲突只阻止本次覆盖。用户拒绝文件访问后，同轮不得换工具重复申请同一路径。

## LLM 请求会话归属

- 新增或修改模型调用时，明确 `session_id` 的来源、`turn_id` 的复用范围和 `call_kind`。标题生成、经验提取和整合等已有会话的派生请求沿用主会话的上游 ID。真正独立的任务需说明其会话边界。
- 后台任务逐次从来源任务或 Session Log 取值。跨会话排队、恢复、重试和切换模型时，禁止借用当前活跃会话、改写共享客户端上下文或临时生成会话 ID。
- 请求关联信息缺失时只做有限告警，继续原调用，不额外重试、跳过学习或中断对话。保留鉴权、数据完整性校验和第三方端点的请求头隔离。按评审标准第 6 节补充回归测试。

## 版本分支与 PR

**当前功能和修复 PR 的目标分支是 `feat/agent-1.0.12`。**

- 创建或更新 PR 时，在 GitHub 的 `base` 下拉框选择上面的版本分支，并在 PR 描述中写明同一分支名。不要直接向 `main` 提交功能或修复 PR。
- 如果维护者已指定新的目标分支，以最新指定为准。如果上面的版本已发布、远端分支不存在或目标不明确，先向维护者确认当前目标，不要根据包版本号猜测或自行建分支。
- 发版时由维护者统一将版本分支合入 `main` 并打标签。发版后，从该发布提交创建下一版的 `feat/agent-<版本号>` 分支，并在新分支的本节更新 PR 目标。

## Scope

- Keep inspection, analysis, review and status requests read-only. Before editing,
  run `git status --short --branch`. Preserve staged, unstaged and untracked work.
  Never reset, clean, stash or switch branches for convenience.
- Edit, package or install only as requested. Require explicit authorization for
  commits, pushes, merges, tags and releases. Confirm deletions, payments,
  external sends and irreversible actions.
- Keep secrets, local config, user data, logs, `workspace/`, caches and temporary
  files out of patches. Use generators for owned artifacts and locks. Keep
  versions consistent across package metadata, manifests and lock state.
- For current frontend behavior and integration, use `raccoon-lab` (usually
  `../raccoon-lab`). Consult `officev3` only when explicitly requested.

## Implementation

- Check nearby code and tests. State material assumptions and define observable
  success. Make minimal, compatible changes. Document migrations for explicit
  contract changes. Follow [CONTRIBUTING_CN.md](CONTRIBUTING_CN.md) for style
  and ownership.
- Keep CLI and ACP thin. Implement shared behavior once. Domain workflows belong
  in capabilities, Skills or plugins, outside the stable kernel. Session Log is
  the only durable session-state source.
- For architecture, ownership, dependencies, onboarding or impact analysis, use
  the [graph guide](docs/UNDERSTAND_ANYTHING_CN.md). Check the baseline against
  later changes, query narrowly and verify in source. If the graph is missing
  or stale, disclose the limitation and continue with source search.

### ACP Failure Isolation

- Validate required fields at the narrowest boundary that owns the request.
  Return a structured error for the affected operation. Accept compatible
  legacy inputs, ignore unknown optional metadata, and omit or degrade an
  unavailable optional capability when the core request can still proceed.
  Enforce session identity, authorization, and durable-state integrity.
- Preserve readable history and completed output on a session failure. Keep
  unconfirmed side effects marked as unknown and retain write ownership until
  the writer has stopped or a fenced recovery is safe.
- Keep blocking pipe, filesystem, and diagnostics work off the shared event
  loop. Bound sending, draining, cancellation, and shutdown while preserving
  frame order and memory limits. Keep optional telemetry and diagnostics
  best effort. Scope invalid or oversized frames to the request when the
  stream can be safely resynchronized within a bounded budget. Treat failed
  transport and unrecoverable framing as connection-wide faults.
- For changes to shared validation, timeouts, or transport, verify over a
  real ACP connection that one stalled or rejected request leaves a second
  session able to reply in the same process. Cover genuine disconnects
  separately.

## Verification and delivery

- Use `uv`. Add direct regression tests for behavior changes. Select checks by
  impact from [the review standard, section 6](docs/PR_REVIEW_STANDARD_CN.md).
  For ACP, check stdout/stderr separation. For MCP changes, test loading and
  configuration and run a bounded connection probe when applicable.
  Reuse results only when code, dependencies and environment are unchanged.
  For docs only, check links, paths, commands and `git diff --check`.
  Report unrelated baseline failures separately.
- For commits and PRs, follow the [development workflow](CONTRIBUTING_CN.md#开发流程)
  and [TPR template](.github/pull_request_template.md). Stage explicit paths.
  Check `git diff --cached --check`. Never use `--force`. Reserve full
  [Preflight](general_review/ci/preflight.sh) for PR merges. Reuse PR checks
  only for the exact Head SHA and review configuration.
- For PR reviews, read the [review guide](docs/REVIEW_GUIDE_CN.md) and
  [review standard](docs/PR_REVIEW_STANDARD_CN.md). Use the deployment-configured
  `general-reviewer` and review the full merge-base diff. Automated reviewers
  are read-only. Humans decide merges.
- Report implementation work as Changed / Proof / Runtime status / Not verified /
  Risk. Distinguish source changes, tests, build, install, probe, host restart
  and fresh live task. State the last verified stage and remaining gaps.
