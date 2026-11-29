---
name: memory-guide
description: 指导助手主动将用户信息保存到长期记忆，并在需要时检索相关上下文。加载此技能可了解何时以及如何使用 memory_write、memory_read 和 memory_search。
keywords: [memory, remember, 记忆, 记住, 保存, 长期记忆, 偏好]
---

# 记忆指南

使用当前会话提供的记忆工具。决定如何保存之前，先查看工具的参数定义。

## 按路径读写记忆

当 `memory_read` 和 `memory_write` 都要求传入 `path` 时，使用以下流程。

- `user.md` 保存用户明确表达的稳定身份信息、偏好和协作习惯。
- `memory.md` 保存已经确认的长期规则、用户要求保留的项目背景，以及会影响后续工作的已确认决定。

这两个路径是虚拟记忆路径，通过记忆工具访问。

编辑前先读取同一路径，并遵循读取结果返回的规则。对于已存在的路径，优先用 `memory_edit` 追加、替换或删除单个条目。每个非空的 `old_text` 或 `new_text` 都必须包含完整的 `<mem>...</mem>` 条目，正文不能为空，标签不带属性。替换或删除时，把原有连续条目的正文原样复制到 `old_text` 中，并确保能唯一匹配。追加时将 `old_text` 留空，删除时将 `new_text` 留空。遵守受保护条目的修改限制。

以下示例向已有的 `memory.md` 追加一条记忆。

```python
memory_read(path="memory.md")
memory_edit(path="memory.md", old_text="", new_text="<mem>用户已确认，进度报告应包含风险一节。</mem>")
memory_read(path="memory.md")
```

如果读取结果显示 `exists=false`，用 `memory_write(path="memory.md", content="<mem>已确认的长期规则</mem>")` 创建该路径。全文覆写必须包含全部条目，并且需要读取结果中的规则允许。写入或编辑成功后，先再次读取同一路径验证结果，再做下一次修改。

遇到 `CORE_READ_REQUIRED` 时，先对同一虚拟路径调用 `memory_read`，查看结果后再重试。遇到格式错误时，将出错的参数改为完整的 `<mem>正文</mem>` 条目后再重试。

当预载提示内容未展示或已截断，且任务需要这部分记忆时，用 memory_read 读取提示中的 memory:// 路径，例如 memory://date-memory/2026-11-27.md。如果工具支持 offset，使用返回的 next_offset 继续读取直到 eof。遇到版本冲突时，丢弃该文件已读的旧分页，从 offset=0 重新读取。重读结果带有 page_token 时，续页须同时传回该值和 next_offset。只读分页不用于授权编辑。

## 用户要求忘记某条记忆

当用户明确要求忘记或删除某条已保存的记忆，且当前会话提供按路径编辑的记忆工具时，按以下步骤处理。

1. 根据用户指明的内容，用 `memory_read` 读取 `user.md` 或 `memory.md`，定位对应条目。指代不清或有多个可能的匹配时，先确认具体要删除哪条。
2. 对唯一匹配且可编辑的条目，用 `memory_edit` 编辑同一路径。将读取到的原正文完整包在 `<mem>...</mem>` 中传给 `old_text`，并传入 `new_text=""`。
3. 再用 `memory_read` 读取同一路径，确认条目已删除后再告知用户。未找到条目、条目受保护、当前工具无法删除或无法验证结果时，如实说明。

```python
memory_read(path="user.md")
memory_edit(path="user.md", old_text="<mem>用户希望被称为 W。</mem>", new_text="")
memory_read(path="user.md")
```

## 按类别写入记忆

如果当前的 `memory_write` 工具提供 `category` 参数，用 `core` 保存用户明确表达的身份信息、偏好和长期行为规则。用 `context` 保存长期项目背景、重复出现的任务模式和经过验证的决定。写入时遵循当前工具的参数定义。

## 什么时候搜索记忆

当本轮请求可能依赖核心记忆之外的上下文时，调用 `memory_search`。

```python
# 写周报之前
memory_search(query="周报")
memory_search(query="Q2")

# 分析文档之前
memory_search(query="文档格式")
```

如果请求可能依赖已保存的用户偏好、此前的决定、仓库约定、过去踩过的坑、具体路径或报错，以及重复使用的工作流程，也应搜索记忆。对一次性的简单问题、轻量改写、询问当前时间或日期，以及凭当前可见对话就能完整回答的请求，跳过记忆。

如果用户原话包含 `send`、`write`、`help`、「发我」或「帮我」等动作词，搜索时省略动作词，从中提取 1 到 3 个含义稳定的名词短语，例如项目名、产品名、仓库或模块路径、原始报错、工作流程、产物类型或此前的决定。比如用户说「排产平台融资 ppt 的演讲稿发我」，可以搜「排产平台」「融资路演」或「ppt」。

## 哪些内容不应保存

- 临时任务细节，例如「读一下文件 X」或「修这个 bug」
- 从代码库本身就能得出的代码模式
- 密钥、凭证、令牌或私钥
- 已经保存的内容。如果不确定，先用 `memory_read` 核实
- 关于用户的推断中，用户未明确确认的内容
