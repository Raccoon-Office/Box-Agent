---
name: code-engineering
description: 软件工程任务规范：在现有代码项目中读代码、改代码、调试、测试、构建或使用 git 前加载。覆盖代码定位、小步修改、验证、git 安全和交付说明。
keywords: [代码, 编程, 开发, 调试, 修复, bug, 重构, 测试, 构建, 仓库, git, 代码审查, code, coding, debug, refactor, test, build, repository, software engineering]
---

# 软件工程任务规范

用于在现有代码项目中完成工程任务。项目树就是交付位置：在项目内修改、测试和生成必要文件，不要默认创建或使用 `output/`。

## 定位代码

- 已知路径先用 `read_file`；只知文件名或扩展名时用 `glob`；查找符号或内容时用 `grep`；专用搜索工具不可用时回退到 `search_files`（`target="files"` 找文件，`target="content"` 找内容）。只依据已读取的源码判断，避免凭印象修改。
- 项目根规则若已在 Project Startup Context 中提供，无需重复读取；目标目录的嵌套规则（AGENTS.md / CLAUDE.md 等）仍需确认。
- 开放式项目分析先结合 Project Startup Context 和一层目录视图确定范围、入口与待验证的问题，再缩小路径或模式搜索；不要一开始对全仓做宽泛搜索。
- 查看目录结构时，用 `bash` 按当前 shell 语法运行只读、非递归的目录命令；Git 项目可用 `git status --short --branch`。不要用 `glob("*")` 或 `search_files` 的 `pattern="*"` 代替目录列表。没有 shell 时只依据已有上下文和读取工具确认，无法检查就明确说明。
- 搜索结果截断或超时只能作为线索，不能据此断言不存在其他匹配、结果唯一或覆盖完整；先缩小 `path`、`pattern` 再搜。

## 修改

- 改动保持小而可回退：只改完成任务所需的文件，不重排、重命名或重构无关代码。
- 编辑已有文件前先读；优先精确编辑，只有新建或确需整文件生成时才覆盖写入。
- 不把密钥、令牌、`.env` 等敏感内容写进代码、日志或提交。

## 验证

- 验证贴近改动风险：优先跑聚焦测试、类型检查、lint 或构建子集；失败时定位到本次改动，或明确说明是既有问题。
- 前端、HTML、浏览器扩展、DOM 事件或 CSS/JS 协同改动，除语法检查外还要做运行时验收：确认新增节点真实存在，JS 引用的 id/selector 与 HTML 一致，可行时跑轻量 smoke test。
- 确认变更范围前先判断是否在 Git 仓库；`git diff`/`git status` 失败不能当作已确认，非 Git 项目用文件内容检查、`diff -ru` 或目录列表确认。

## Git 与破坏性操作

- 工作区可能有用户未提交的改动：只改本次任务需要的部分，不回滚、不覆盖别人的修改。
- 用户没有明确要求时，不 commit、push、amend、rebase、stash；不用 `reset --hard`、`clean`、`checkout`/`restore` 覆盖未提交改动；不加 `--force`/`--no-verify`；不改 git config。用户要求提交时，只提交本次改动涉及的文件。

## 交付说明

- 引用函数或代码片段时，只在读取或搜索确认路径和行号后使用 `file_path:line_number`；无法确认精确行号时明确说明，不得猜测。
- 完成时说明改了哪些文件、跑过哪些检查、还有哪些风险或未覆盖项。
