# Repository Guidelines

## 开发原则

- 默认信任项目自行打包、随产品发布的内部文件。不要无依据地假设其版本错误、内容损坏或被篡改，不要额外增加运行时哈希校验、版本清单比对等执行门禁。资源与版本的一致性应在测试、构建和发布阶段保证；实际加载或执行失败后，再按具体错误处理。
- **任何场景下，业务代码都不得替 Agent 决定提前终止任务。** 这条原则适用于所有功能和执行阶段，包括输入准备、模型请求、工具调用、重试和会话恢复。遇到状态变化、校验失败、权限拒绝、超时或其他异常时，禁止直接结束整轮对话、取消整个任务或退出进程。
- 将影响限制在具体操作，保留已完成的结果和可恢复的上下文，把发生了什么、哪些操作受限以及仍有哪些选择返回给 Agent。由 Agent 结合用户意图决定如何继续。能独立推进的步骤继续执行，确实缺少必要信息时保留进度并向用户询问。
- 持续执行必须尊重用户主动停止的指令及权限、计费和数据安全边界。不得绕过限制、无限重试或重放结果不明的写入。新增异常处理时，测试应验证受影响操作失败后，Agent 仍能获得反馈并继续处理其他步骤。
- 例如，用户修改已上传的原件后，由 Agent 判断沿用已读内容还是重新读取新版。写入冲突只阻止本次覆盖。用户拒绝文件访问后，同轮不得换工具重复申请同一路径。

## Project Structure & Module Organization

`box_agent/` contains the application code: `agent.py` drives the execution loop, `cli.py` exposes the CLI, `llm/` wraps model providers, `tools/` holds built-in tools, `acp/` hosts the ACP server, and `config/` stores example config files. `tests/` contains the automated test suite, with files such as `test_agent.py` and `test_mcp.py`. `examples/` provides runnable demos, while `docs/` and `docs/assets/` hold contributor-facing documentation and images. Treat `workspace/` as runtime scratch space, not committed source.

## Code Discovery & Understand Anything

For architecture, ownership, dependency, onboarding, and change-impact questions,
use this default order:

1. Check the committed `.understand-anything/knowledge-graph.json` and read its
   `project.gitCommitHash` as the analyzed source baseline. Compare that
   baseline with later source changes before treating the graph as current.
   Cross-check `.understand-anything/meta.json` for the refresh timestamp,
   baseline commit, graph version, and analyzed file count. If present, inspect
   `.understand-anything/last-run-summary.json` for refresh status.
2. Use `.understand-anything/knowledge-graph.json`, or the most relevant
   `.understand-anything/domain-graphs/*knowledge-graph.json` when such a graph
   exists, as the initial codebase index.
3. Extract only the relevant nodes, edges, layers, or tour steps with `jq`,
   `rg`, or a focused keyword search. Do not load or summarize the entire graph
   when a narrow query is sufficient.
4. Open the smallest useful set of real source files and verify the graph-based
   conclusion with direct reads, `rg`, focused tests, logs, or runtime probes as
   appropriate.

Treat every graph as a navigation index, not the source of truth. If the graph,
metadata, or tooling is missing or stale, state the limitation and continue
with normal source search when the task can still proceed; recommend a refresh
when it would materially improve the result.

Keep the shared `.understand-anything/knowledge-graph.json`, `meta.json`,
`fingerprints.json`, `.understandignore`, and `config.json` in Git. The graph,
metadata, and fingerprints form one refresh baseline and must be regenerated
and reviewed together; do not hand-edit them. Keep `last-run-summary.json`,
intermediate files, dashboard tokens, trash, and caches local. Add any future
shared domain graph to Git intentionally together with its scope documentation.

## AI Development Workflow

Automated coding assistants must treat this section as the default execution
protocol for repository work.

### Before Editing

1. Read the user request literally and keep inspect, analyze, review, and status
   requests read-only. Do not edit, commit, merge, package, install, or publish
   unless the user asked for that action.
2. Run `git status --short --branch` before changing files. Preserve unrelated
   tracked, staged, and untracked work. Do not reset, clean, stash, switch the
   user's branch, or rewrite existing changes to make the task easier.
3. Classify the behavior before choosing files:
   - host/protocol translation belongs in `box_agent/acp/` or `box_agent/cli.py`
   - tools, skills, providers, storage, and domain workflow policy belong in
     their capability modules or self-contained Skills/plugins
   - shared contracts and loop invariants belong in the stable API/kernel layer
4. Inspect the nearest existing implementation and its tests before adding a
   new helper, abstraction, directory, dependency, or configuration surface.
5. Define the observable success condition and the smallest check that proves
   it. Distinguish requirements from assumptions and state any assumption that
   materially affects behavior.

### While Editing

- Make the smallest reviewable change that solves the requested behavior.
  Avoid unrelated refactors, formatting churn, renames, and speculative
  compatibility layers.
- Implement shared behavior once behind a shared contract. Keep CLI and ACP as
  adapters; do not maintain parallel copies of the same runtime policy.
- Do not modify `core.py` or another stable-kernel file for product-specific
  behavior that can be expressed through a Tool, Skill, Hook, event consumer,
  run option, or plugin. Session Log is the only durable session-state source;
  domain state machines belong in their owning Skill or plugin.
- Preserve public API compatibility unless the task explicitly changes the
  contract. Prefer additive event and option changes; document migrations for
  removals or semantic changes.
- Add or update a direct regression test for every behavior change. Test names
  should describe observable outcomes rather than internal implementation.
- Do not hand-edit generated manifests, lock state, timestamps, or packaged
  artifacts when a repository generator or installer owns them.
- Never put secrets, tokens, local config, user data, logs, `workspace/`
  contents, caches, or temporary analysis artifacts in a patch.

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

### Verification Matrix

Select checks by change type during development and before local commits. Run
focused checks first, then broaden only when the affected behavior requires it;
the matrix is not a checklist to run in full before every commit.

| Change type | Minimum proof |
| --- | --- |
| Tool behavior | Direct success-path and important failure-path tool tests |
| Provider or LLM wire behavior | Focused provider tests, including malformed/error responses when relevant |
| Memory or persistence | Focused persistence tests and configuration-gating checks |
| CLI-only behavior | Focused CLI test or captured command output; confirm ACP behavior was not duplicated |
| ACP, events, or host metadata | Focused ACP/protocol tests and stdout/stderr boundary checks |
| MCP loading or configuration | Loader/config tests plus a bounded status or connection probe when applicable |
| Built-in Skill | Focused matcher/loader tests, regenerate `_manifest.json`, and inspect its diff |
| Shared core, scheduling, cancellation, or security invariant | Focused regression tests plus related core/ACP tests; expand further when justified by impact |
| Runtime packaging | Build/install/probe evidence, or an explicit statement that validation stopped at source |
| Documentation only | Link/path/command checks and `git diff --check` |

If a broad test fails because of an unrelated baseline problem, report the
focused result and the exact baseline failure separately. Do not describe the
repository as clean when only focused checks passed.

### Runtime and Deployment Truth

For behavior consumed by officev3 or another packaged host, report each state
separately:

```text
source changed -> source tests passed -> runtime built -> runtime installed
-> probe passed -> host restarted -> fresh live task verified
```

Never claim that source tests prove packaged behavior. Installing a runtime into
an officev3 checkout does not update an installed application, and a running
ACP process does not hot-reload a newly installed runtime. If the task stops at
any boundary, name the last completed boundary and the remaining validation.

### Commit and Pull Request Protocol

- Do not commit, push, merge, tag, or publish without explicit user authority.
- Before a local commit, inspect `git status --short --branch`, the intended
  diff, and `git diff --cached` once. Stage explicit paths; never use
  `git add -A` in a dirty checkout. Run `git diff --cached --check`.
- For behavior changes, confirm that the focused checks selected from the
  verification matrix passed. Documentation-only changes need link/path/command
  checks and diff checks, not the Python test suite.
- Reuse recorded test results when the code, dependencies, and test environment
  have not changed. Staging files or writing a commit message alone does not
  require rerunning tests.
- Full Preflight (`bash general_review/ci/preflight.sh`) is a PR merge gate for
  the current PR Head SHA. Ordinary local commits do not require full dependency
  synchronization, whole-project compilation, the full test suite, package or
  runtime builds, or full PR review by default. Select manifest and runtime
  checks only when required by the change type. PR status reuse still requires
  the exact Head SHA and configuration version defined in the review standard.
- Before opening or updating a pull request, rebase the contributor branch onto
  the base repository's latest `main` (`upstream/main` for forks or `origin/main`
  for direct clones). Do not merge `main` into the contributor branch. After
  rebasing a published branch, push only with explicit user authority and use
  `--force-with-lease`; never use `--force`.
- Keep one commit focused on one behavior or subsystem. Use a conventional
  subject such as `feat(tools): ...`, `fix(acp): ...`, `test(memory): ...`, or
  `docs: ...`.
- Regenerate owned artifacts before committing and include them only when the
  source change requires them. Version changes must remain consistent across
  all repository-owned version surfaces and lock state.
- Every non-trivial PR must use TPR: Task states behavior and scope, Proof lists
  exact checks and runtime evidence, and Risk covers compatibility, packaging,
  configuration, migration, rollback, and cross-repository follow-up.

### Required Handoff

End implementation work with a concise report in this form:

```text
Changed: files and observable behavior
Proof: exact tests, checks, probes, or artifacts inspected
Runtime status: source/build/install/probe/restart/live-task boundary reached
Not verified: skipped checks and why
Risk: remaining compatibility, packaging, migration, or follow-up concerns
```

## Build, Test, and Development Commands

Use `uv` for local development.

- `uv sync`: install project and dev dependencies during setup or after dependency changes.
- `uv run python -m box_agent.cli`: run the CLI in development mode.
- `uv tool install -e .`: install `box-agent` and `box-agent-acp` as editable local commands.
- `uv run pytest tests/test_agent.py -q`: run a focused subset while iterating.
- `bash general_review/ci/test.sh`: run the full test suite when broader verification is justified.
- `bash general_review/ci/preflight.sh`: run full Preflight before PR merge, including install, compile, tests, and package build.

If you need bundled skills, run `git submodule update --init --recursive` before testing skill-related changes.

## Coding Style & Naming Conventions

Follow PEP 8 with 4-space indentation. Use type hints for public functions and async interfaces. Keep modules and functions in `snake_case`, classes in `PascalCase`, and test files named `test_<area>.py`. Match the existing style in `box_agent/tools/` and `box_agent/llm/`: short docstrings where needed, small focused helpers, and minimal unrelated refactors.

## Testing Guidelines

Pytest is the test runner, with `pytest-asyncio` enabled for async tests. Add or update tests for every behavior change, especially around tool execution, MCP loading, session memory, and CLI flows. Name tests after observable behavior, for example `test_bash_tool_rejects_outside_workspace`. There is no stated coverage gate, but changed code should have direct regression coverage.

## Collaboration & Review Rules

Use TPR in every non-trivial PR description: Task (what changed and what is out of scope), Proof (tests, probes, logs, screenshots, or generated-manifest checks), and Risk (compatibility, packaging, migration, config, or rollback notes). Keep PRs scoped to one behavior or subsystem. For shared behavior, prefer changes in the shared core (`core.py`, shared tools, config, or schema) and keep CLI / ACP code as thin adapters. If a change affects packaged runtime behavior used by officev3, call out whether source-only tests are enough or whether a runtime rebuild/install/probe is required.

## Automated Review Contract

Repository-specific review policy lives in `docs/PR_REVIEW_STANDARD.md` and
`docs/PR_REVIEW_STANDARD_CN.md`. The deterministic local CI command lives at
`general_review/ci/preflight.sh`. Deployment configuration for the generic
`teamwork_review_agents` service is maintained outside this repository.

Before reviewing a pull request:

1. Read `docs/REVIEW_GUIDE_CN.md` and `docs/PR_REVIEW_STANDARD_CN.md`.
2. Treat `general_review/ci/preflight.sh` as the source of truth for the local
   `teamwork/local-ci` gate.
3. Review the complete merge-base diff between the supplied target and change
   refs, not only the latest commit or current checkout.
4. Use the deployment-configured `general-reviewer` role. Its reusable Prompt
   lives only in the `teamwork_review_agents` checkout and covers design,
   history/target-branch consistency, and security in one review.
5. Use `.understand-anything/` only as a navigation index and verify findings
   against current source, Git history, tests, logs, or probes.
6. Keep all automated Review Agents read-only. Human maintainers retain final
   merge authority.
7. Never commit deployment configuration, credentials, logs, or generated
   local state.

## Commit & Pull Request Guidelines

Recent history uses conventional-style subjects such as `feat(cli): ...`, `fix(skill): ...`, and `docs: ...`. Keep commits small and scoped. For pull requests, include a clear summary, link related issues when applicable, note config or skill-submodule impacts, and list the test command(s) you ran. Update `README.md`, `CONTRIBUTING.md`, or `docs/` when user-facing behavior changes.
