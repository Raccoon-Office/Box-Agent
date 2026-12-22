# Tool Result 回传问题清单

核对基线为 `codex/tool-result` 的 `8a873d8e`。本轮只处理以下四项已复现的问题，保持 `success` 的语义和取值不变。

| 进度 | 优先级 | 出现位置 | 现象 |
| --- | --- | --- | --- |
| 1 · 已修复确认范围 | P0 | 共享处理层 · 失败 | 模型只收到错误，丢失部分成果或替换正文 |
| 2 · 已修复 | P1 | 共享处理层 · 成功 | 搜索命中的源码保持原文，由 `execute_code` 处理已确认的图表标记 |
| 3 · 正文已修复 | P1 | 工具层 · 成功 | `search_files` 区分空页和零匹配，熔断计数暂未调整 |
| 4 · 已修复 | P1 | 工具层 · 失败 | `write_file` 通过 `model_context` 区分追加回滚和最终替换失败 |

## 判断和验证方法

结合工具定义、调用参数和已有上下文，模型能否判断实际取得了什么、哪里失败了，以及哪些事实会影响下一步选择？只记录已观察到的信息缺失或失真。

- `content` 保留实际取得的结果，包括部分成果。`error` 保留失败原因。
- 默认回传可见的 `content` 和 `error`。两者可以同时存在。需要脱敏、去重或补充解释时，由工具提供完整的 `model_context`，包含影响模型下一步判断的结果和原因。
- 验收时对照工具返回的 `ToolResult` 和下一轮请求里的 `role=tool` 消息。保留现有可见性、脱敏和长度限制，无需将全部 `raw_output` 交给模型。

本地通过 `run_agent_loop` 和记录请求的模型替身检查下一轮消息，并用[结果处理函数](../../box_agent/tools/engine/results.py#L138)核对失败分支。以下区分仓库文件实测和测试夹具模拟。已有测试作为复现入口，部分只断言工具侧字段，不能单独证明模型已收到这些信息。未验证线上宿主或真实模型的后续行为。

## 1. 失败时只回传错误

基线版本用执行状态决定保留哪个字段。遇到 `success=False` 就返回 `Error: {visible_error}`，导致已取得的结果和专用模型正文丢失。部分工具为弥补这个问题，把输出再复制进错误字段。

现在[共享处理层](../../box_agent/tools/file_result_adapter.py#L180)优先使用工具提供的完整正文。没有专用正文时，保留可见的结果和错误。失败缺少原因时使用 `Tool reported failure.`，保留已取得的内容。[下一轮模型请求测试](../../tests/test_tool_result_pipeline.py#L283)同时核对宿主事件和模型消息。结构化 Hook [明确保留正文、仅补充诊断](../../tests/test_hook_plugins.py#L360)时，模型仍能收到产物暂存路径和提交所需的 `write_id`。[旧式 Hook 的脱敏处理](../../tests/test_hook_plugins.py#L606)继续生效，已替换的结果不会再附带[原始完整输出的文件引用](../../tests/test_tool_result_pipeline.py#L305)。

**宿主日志的可见性**　[Chromium 安装失败](../../tests/test_hook_plugins.py#L641)时，宿主保留原始响应。若 Hook 只更新错误提示，模型只收到新提示，原始日志不会写入模型可读的结果文件。新旧 Hook 混用时同样逐个字段核对。详见 [Hook 文本处理规则](../HOOKBUS.md)。

**失败消息的长度限制**　工具提供的 `model_context` 可能包含整份错误日志。[单条 MCP 报错](../../tests/test_tool_result_pipeline.py#L162)超过上限时，模型收到首尾预览和全文路径。保存失败时只显示预览并说明原因。[同批多条报错](../../tests/test_tool_result_pipeline.py#L196)也受总长度限制。缩短和保存这类诊断时，只使用允许模型看到的正文，避免带回已过滤的宿主信息。

[同批 8 条 Bash 失败日志](../../tests/test_tool_result_pipeline.py#L359)分别覆盖原本直接显示和已经保存全文的输出。批次超限时，已有全文文件的消息只缩短预览，保留原路径和退出原因。保存失败的预览也计入同批长度，提示全文不可用。恢复中断会话后仍检查尚未发送的消息，已经发给模型的历史保持原样。结果存储接口和旧会话格式不变。

| 场景与复现入口 | 修复前模型收到 | 修复后模型收到 |
| --- | --- | --- |
| [前台 sub_agent 报错或中断](../../tests/test_sub_agent_execution.py#L47) | 错误或中断提示 | 保留已有的[部分结果](../../box_agent/tools/sub_agent_tool.py#L1373)，标明不完整。[长结果](../../tests/test_sub_agent_execution.py#L61)保留首尾和失败原因，全文另存供读取。无有效内容时只返回错误 |
| [tool_search 只有名称冲突](../../tests/test_mcp_tool_search.py#L1054) | 通用 MCP 重名错误 | [错误摘要](../../box_agent/tools/mcp_tool_search.py#L954)列出工具名、服务名和冲突原因，完整查询 JSON 留在 `content` |
| [read_video 未取得视觉分析](../../tests/test_video_tool.py#L294) | 仅 `Error: VIDEO_UNDERSTANDING_UNAVAILABLE` | [模型正文](../../box_agent/tools/video_tool.py#L284)包含总错误、视频元数据、采样记录、视觉原因和音频状态，区分禁用和无音轨 |
| [get_skill 加载 hyperframes-video](../../tests/test_video_plugin_recovery.py#L70) | 仅安装要求或能力不可用的错误 | [组件提示](../../box_agent/tools/runtime_components.py#L23)说明由宿主提供安装，安装前可以继续写脚本、分镜。已跳过安装时不再申请 |
| 缺少媒体或桌面组件 | 只有组件错误 | `read_video`、`ensure_cua_ready` 和 `cua_repl_js` 返回[组件错误和已有恢复指引](../../box_agent/tools/runtime_components.py#L43) |
| [Bash 进程以非零状态退出](../../tests/test_tool_result_pipeline.py#L324) | 错误字段最多附带约 8,000 字符的输出，较长结果中间部分丢失 | 标准输出、标准错误和退出原因共用 8,000 字符的预览，退出码只报告一次。预览省略内容时另存完整输出，附上读取路径 |
| [Jupyter 单元格报错](../../tests/test_python_environment.py#L189)和[表格校验未完成](../../tests/test_validate_table_tool.py#L164) | 依靠错误字段中的输出副本获取结果 | 默认正文保留部分输出与失败原因，错误字段无需再复制结果 |
| [Python 准备未完成](../../tests/test_runtime_environment_tool.py#L271) | 错误包含宿主状态和原始日志 | 宿主保留状态 JSON，模型只收到选取的诊断信息、脱敏日志和恢复指引 |
| [MCP 返回文本与结构化错误](../../tests/test_mcp.py#L767) | 独立的文本结果丢失 | 保留独立结果，纯错误只报告一次 |
| [桌面工具重连被取代](../../tests/test_cua_ready_tool.py#L13) | `Error: None` | 说明已有更新的连接尝试，需要重新确认就绪状态 |

**后续提示的优先级**　有些工具在请求授权或收到远端回复时已生成模型正文。遇到[授权被拒](../../tests/test_chat_references.py#L461)、[浏览器标签页不匹配](../../tests/test_browser_target_selection.py#L59)或[搜索参数需要修正](../../tests/test_mcp.py#L675)时，模型也要收到最新提示。拒绝访问后，本轮不得换工具重试同一路径，其他工作可以继续。标签页不匹配时不得自动重放输入。

**后台输出读取失败**　[回归测试](../../tests/test_loop_convergence_guards.py#L165)核对下一轮消息中的输出首尾、错误、状态和退出码。输出和错误合计超过 8,000 字符时保留预览，将完整输出交给共享存储。错误本身被缩短时，保存的文件也包含完整错误。再次读取不会重复返回已取出的内容。

**范围**　Bash 超时分支在构建工具结果之前就没有取回先前的输出，仍只返回超时原因。本轮不改变超时处理。

## 2. 成功的搜索结果被图表清理改写

**修复前实测**　在基线版本的 `tests/test_tool_result_pipeline.py` 中搜索 `PLOT_DATA`。分别调用 `search_files`、`grep` 和 `bash` 下的 `grep -n`，三次均成功并命中两行，宿主事件保留了两处标记，下一轮模型消息中的两处标记都消失了。

以第一处命中为例，工具取得的源码为

```python
("execute_code", '<!--PLOT_DATA:{"type":"bar"}-->', "图表已生成")
```

模型读到的源码为

```python
("execute_code", '', "图表已生成")
```

**根因**　共享层从普通成功结果中匹配并删除图表标记，无法判断它是源码还是绘图数据。同时，真实的 `execute_code` 已将原文写进 `model_context`，共享层优先返回这份正文，导致真正的图表数据仍传给模型。

**修复**　[共享层](../../box_agent/tools/file_result_adapter.py#L180)不再解析图表标记或顺带裁剪首尾空白。[execute_code](../../box_agent/tools/jupyter_tool.py#L2420) 保留宿主 `content`，成功时按[绘图约定](../../box_agent/config/analysis_prompt.md#L77)生成完整的 `model_context`。[图表识别](../../box_agent/tools/jupyter_output.py#L30)要求独立一行的 JSON 对象、非空字符串 `type`，且 `filename` 与本次执行中新建或改写的工作区顶层非空 PNG 文件名一致。缺少文件证据时保留原文。

**验收**　[三种搜索](../../tests/test_tool_result_pipeline.py#L130)的下一轮模型正文与工具事件逐字一致，单独命中标记时也不会误报生成图表。[代码示例及无效标记](../../tests/test_python_environment.py#L155)保留原文，[保存失败](../../tests/test_python_environment.py#L178)保留已打印的内容和错误。

通过真实 Jupyter 内核运行 Matplotlib，首次[绘图](../../tests/test_python_environment.py#L117)后宿主仍有图表 JSON，模型仅收到 `Saved chart1.png` 和 `[chart1.png]` 两行。[覆盖同名文件](../../tests/test_python_environment.py#L135)时，若正文仅有已确认的图表标记，模型收到“图表已生成”。

## 3. search_files 将空页报告为零匹配

**仓库文件实测**　以 [box_agent/tools/sub_agent_handoff.py](../../box_agent/tools/sub_agent_handoff.py) 为 `path` 调用 `search_files`，三次均成功。

| pattern | offset | total_matches | returned_matches | 工具正文与模型消息 |
| --- | ---: | ---: | ---: | --- |
| `^class `（末尾有空格） | 0 | 2 | 2 | 两条类定义 |
| `^class `（末尾有空格） | 10 | 2 | 0 | `Found 2 matches in total. This page is empty (offset=10).` |
| `^class BashTool` | 0 | 0 | 0 | `No matches found.` |

第二次搜索曾与第三次返回相同的零匹配提示。现在[工具生成正文](../../box_agent/tools/file_tools.py#L634)时区分总匹配数与当前页返回数。按文件分页时报告匹配文件数。扫描超时且已有匹配时，只报告已知下限。

**验收**　已核对上表三次调用的下一轮模型消息，并覆盖[正常分页](../../tests/test_tools.py#L727)、[空页与零匹配](../../tests/test_tools.py#L749)和[超时前已发现匹配](../../tests/test_tools.py#L908)。本轮未修改[空搜索判断](../../box_agent/loop_guards.py#L186)，空页仍会计入[连续空搜索次数](../../box_agent/tools/engine/engine.py#L579)。

## 4. write_file 分块失败后缺少已保留的进度

**文件系统故障模拟**　先写入 `A`，再用 `chunk_index=1, final=true` 写入 `B`。两种失败都返回 `WRITE_FILE_FAILED: storage unavailable`。此前只有 `raw_output` 记录了进度。现在 [write_file](../../box_agent/tools/file_tools.py#L1038) 通过 `model_context` 告知模型目标文件尚未提交、草稿保留的字节数和恢复方法，原有状态和错误字段保持不变。

| 故障与复现入口 | 失败后保留的状态 | 测试验证可行的恢复操作 |
| --- | --- | --- |
| [追加过程中失败并回滚](../../tests/test_file_tool_size_guard.py#L477) | 草稿为 `A`，保留 1 字节 | 用原始内容 `B` 和原来的 `final` 值重发 `chunk_index=1` |
| [接收第 1 块后最终替换失败](../../tests/test_file_tool_size_guard.py#L405) | 草稿为 `AB`，保留 2 字节 | 以 `chunk_index=2, content="", final=true` 再次提交 |

**验收**　通过 `run_agent_loop` 核对失败后紧接着的模型请求。模型替身按正文指引恢复，两次最终文件都恰好为 `AB`。[草稿无法核实或达到分块上限](../../tests/test_file_tool_size_guard.py#L452)时，不提示用空块重试。
