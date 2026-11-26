# MemSense 开发任务：支持三类自进化记忆

请在现有经验记忆服务上完成以下改造，供 Box-Agent 当前自进化方案使用。旧版自进化记忆数据将统一丢弃，按空数据接入，不实现旧数据迁移或兼容逻辑。

## 1. 扩展 Observation

Observation 需要保存以下字段：

| 字段 | 要求 |
| --- | --- |
| memory_type | 必填，取 user_preference（PPT 用户偏好）、round_experience（轮次级经验）、operation_experience（操作级经验）之一 |
| scenario | 必填非空字符串，描述适用场景，用于检索 |
| content | 必填非空字符串，保存具体偏好或执行建议 |
| rationale | 必填非空字符串，保存形成该记忆的事实依据，独立于 content |

`observations/save` 的 `operations[*].record` 支持以上字段；写入、更新和历史修订都完整保存。停用及被合并替代的记录保留原类型和正文，合并保留项按新内容更新，沿用现有状态与合并关系处理。

原有 observation_id、revision、scope、fact_ids、entities 等字段及幂等、修订冲突、原子批次语义保持。entities 使用名称字符串数组。

## 2. 支持按类型检索 scenario

接口：`POST /v1/memory/experience/observations/search`。

Box-Agent 对每个启用类别分别请求 dense、sparse、keyword 三个通道。以下是 dense 请求。

```json
{
  "scope": {"tenant": "example-tenant", "user": "example-user"},
  "query": "局部修改 PPT 标题，处理目标选择器未命中",
  "search_field": "scenario",
  "filter": {"memory_type": "operation_experience", "status": "active"},
  "channels": ["dense"],
  "top_k": 30
}
```

服务端需要：

- 在指定 scope、memory_type 和 active 状态内搜索，各类别和通道请求可并行执行。
- 为 scenario 建立语义、稀疏、关键词索引，使用请求指定的单个通道返回该路排序结果。
- 按 observation_id 去重后最多返回 top_k 条。指定通道不可用时返回错误。
- 创建、更新、停用、合并、Fact 失效和遗忘后，同步维护搜索可见性。

响应沿用 `{"ok":true,"data":{"items":[...]}}`，每条结果包含以下五个必填字段，不返回 rationale：

```json
{
  "observation_id": "O-example",
  "revision": 1,
  "memory_type": "operation_experience",
  "scenario": "局部修改 PPT 标题时，目标选择器未命中。",
  "content": "重新读取页面，确认标题元素和选择器后再修改。"
}
```

无命中返回空 items；服务失败按现有错误协议返回，不能冒充无命中。

## 3. 完整读取与现有接口

`observations/get` 继续支持按 ID、ID + revision、实体名称过滤及分页读取：

- 完整记录包含 memory_type、scenario、content、rationale，以及原有 scope、revision、fact_ids、entities、状态等字段。
- 指定 revision 时返回该修订的完整字段，不拼接当前版本的数据。
- `filter={entities:[...],status:"active"}` 跨三类返回实体关联记录。传入 `filter.memory_type` 时再按类别过滤，供召回的独立实体路使用。名称折叠空白、忽略大小写后精确匹配，多个名称任一命中。
- 保留 `status:"all"` 查询；status_reason、superseded_by 不适用时返回 null。

Fact 接口维持现状。现有认证、tenant/user 隔离、失效和遗忘能力覆盖全部三类记忆。

Query 重写、Fact 提取、Observation 整理和会话工作记忆均由 Box-Agent 负责。Box-Agent 也负责将每类的三个文本通道和实体路做 RRF 融合，取每类 Top 3。

完成后确认三类记录能完整写入和按修订读回，scenario 搜索能按类别返回指定单路的排名，实体过滤能按类别分页，已停用、失效、被替代或遗忘的记录从 active 结果中移除。
