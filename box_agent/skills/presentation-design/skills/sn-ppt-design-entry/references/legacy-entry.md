---
name: sn-ppt-design-entry
description: 接收新建或继续 SenseNova PPT 演示文稿的请求，准备材料和唯一大纲，统一交给 sn-ppt-dsl 编排语义页包、展开配方或自由页并生成可编辑 PPTX。
metadata:
  user_visible: false
  allow_override: false
  project: SenseNova-Skills-local
  tier: 1
  category: scene
triggers:
  - "生成 PPT"
  - "做一套 PPT"
  - "做一份演示"
  - "继续生成 PPT"
  - "sn-ppt-design-entry"
---

# SN PPT 统一入口

唯一生成流程：**Entry 准备材料 → Story 编排 outline.md → sn-ppt-dsl 选视觉风格并落实素材 → 写全册语义页包 → 配方批量展开与原生导出 → 实际成品预览**。视觉方案和素材确定后写 `content.json`。常规页使用配方，特殊布局在页包中声明自由页及原因。配方内容和已提交自由 SML 共用原生编译器。

这是 Skill 入口，使用宿主 Agent 的文字和视觉能力。普通搜索、搜图和生图优先使用宿主原生工具，缺失或一次调用失败后才使用同级 `sn-ppt-design-tools`。页面由当前 Agent 批量写作；编译前用宿主 `sub_agent` 的只读文件批次做独立叙事与事实复核，复用宿主模型路由，不另配文字模型接口。

将本文件所在目录记为绝对 `ENTRY_SKILL_ROOT`，其父目录是 skills 根。脚本使用绝对路径调用；所有任务产物写入同一个绝对 `DECK_DIR`，跨技能逐字复用该路径。

新建原生 PPT 默认使用同级 `sn-ppt-dsl/references/workflow-v1.md` 的批量工作流。先读 Story 与 DSL 规则，再用 `workflow.py prepare --spec request.json` 一次初始化并获得设计候选；不要再重复运行 init_task。完成唯一大纲和逐页设计后，程序统一处理哈希、冻结、编译、回渲和审阅提交。用户已授权自动继续时直接推进。下文手动状态和单步命令用于既有任务兼容与排错。

技能脚本通过宿主的命令工具运行，JSON、Markdown和源码优先用文件工具写入。Windows宿主目录不映射成`execute_code`沙箱中的`/workspace`；不在沙箱里创建宿主PPT项目或调用宿主编译器。需要数据计算时可写标准库Python脚本，再通过同一宿主命令工具执行。

下文命令中的 `python` 指运行时声明的技能解释器。Windows 使用该解释器的实际绝对路径字面量调用，如 `& 'C:\实际运行时\python.exe' '脚本路径' ...`，避免裸 `python` 进入其他工具的虚拟环境。不要把 `$env:` 变量作为可执行文件。缺少运行依赖时报告具体项，由宿主准备环境。

在 Box-Agent 中，本入口承接公共技能 `pptx` 已确认的设计模式。尚未确认模式的新任务返回 `get_skill(skill_name="pptx")`。通过 `get_skill(skill_name="sn-ppt-design-story")` 读取大纲规则，再通过 `get_skill(skill_name="sn-ppt-dsl")` 读取写页和验收规则。已有大纲确认或用户已明确授权自动继续时，沿用该选择。

## 既有 PPTX 的小范围保真编辑

用户仅要求修改上传 PPTX 的标题、个别文字、页码，或新增目录页且保留原正文与版式时，沿用公共入口 `pptx` 的编辑分流，用户确认后调用 `ppt-fast` 做局部 OOXML 编辑，并保留原文件。此类任务不强制迁移整册到 SML，也不运行外部研究或重新编排正文；迁移可能破坏合并单元格、组合形状、动画和母版。仅编辑明确指定的形状、关系和页序，新增页复用原主题，记录原页码与新页码映射。验收须核对总页数、每个指定标题、目录页码，以及未指定正文/图表/媒体不变；有本机 PowerPoint 时可用实际 PowerPoint 导出 PDF 验收。下述统一生成流程用于新建、重构整套，或已有 SML 项目。

## 任务选择

新建/重构任务默认输出 `xml_pptx`；用户明确要求静态网页演示时设 `choices.output="static_html"`（交付 `<DECK_DIR>/present.html`），明确要求同版 HTML 与 PPTX 双格式交付时设 `choices.output="html_and_pptx"`（或 `static_postprocess=["pptx"]`，同版交付 `present.html` 与 `presentation.pptx`），明确要求动态网页演示时设 `choices.output="dynamic_html"`（`ppt_mode="dazzle"`）。其余按任务需要确定以下选项；用户已经明确的信息不再询问。

- 执行深度：`draft` 尽快成稿，默认不搜索；`standard` 默认，先定向补充外部证据；`deep` 先运行 `sn-deep-research` 再写大纲。根据事实时效性和材料完整度推荐，用户可以覆盖。
- 设计丰富度：`rich` 默认。`restrained` 用于用户指定的克制风格，`high_creative` 用于高创意要求。用户指定自有模板时按要求保留其主题、版式和必用素材。丰富度影响配色、构图和素材投入，与研究深度、资料密度及沟通场景分开选择。
- 设计族：先落实用户指定的模板、品牌和视觉约束，其余任务由出口按本题选择。用户明确希望挑选，或关键信息缺失会改变品牌与呈现时，再提供本题相关候选。
- 图像来源：`auto` 默认，按各页视觉任务落实图片来源和文件。`provided` 用于只使用用户材料中的图片，`none` 用于明确禁用图片。用户要求整册仅用给定材料时采用 `provided`。若只限制事实来源而允许补充插画，按用户要求规划。原生图表、表格、公式和结构图按内容需要使用。用户明确要求复用的素材进入视觉计划。

## 唯一任务目录

1. 使用宿主实际工作目录。POSIX可执行 `pwd -P`，Windows用 `Get-Location`；不得把范例的 `/workspace` 或 `/absolute/workspace` 当成本机路径，也不得删去末尾的 `output` 或 `workspace`。
2. 新任务用下方初始化脚本创建唯一目录和任务包，逐字复用其返回的绝对 `deck_dir`。创建后以 `write_file` 等文件工具更新JSON或大纲；不把大段JSON嵌入跨Shell变量和字符串拼接。
3. 此后所有文件写入同一 `deck_dir`，包括材料、研究、大纲、XML、素材、校验和成品；不使用第二个工作区、Skill 目录或临时目录交付。
4. 无法创建时报告权限问题，不擅自换目录。已有任务复用任务包中的绝对目录，不新建副本。

Box-Agent 的文件工具根可能是会话 workspace 下的 `output`，须以实际工作目录为准。每次文件工具返回的绝对路径必须位于同一 `deck_dir`；不一致时先修正路径。

```bash
python "<ENTRY_SKILL_ROOT>/scripts/init_task.py" --topic "<英文短主题>" --pages 10 --query "<用户任务>" --audience "<受众>"
```

按本题填写页数、场景和受众。有附件时追加 `--source "<工作区内附件路径>"`，可重复；按实际需要覆盖 `--depth`、`--richness` 或 `--image-source`。省略 `--workspace` 时使用脚本实际工作目录。脚本复制已给材料、返回绝对路径并创建空材料索引。CSV 可用标准库 `csv` 读取。

仅在用户明确要求保留指定页的完整原题时追加 `--locked-title "<页码>:<完整原题>"`，可重复。脚本将原题哈希写入任务契约。普通标题按 Story 的短标题规则编写。

## 任务包与材料包

初始化脚本已写入任务包与材料索引。阶段边界只更新有关字段，保留`task_contract.authoring_mode=semantic-pages-v1`；该模式要求整册语义计划覆盖全部大纲页。手工恢复时沿用如下结构：

```json
{
  "schema_version": "ppt_task_v2",
  "deck_id": "topic_20260922_143015",
  "deck_dir": "/absolute/workspace/ppt_decks/topic_20260922_143015",
  "workspace_root": "/absolute/workspace",
  "ppt_mode": "dsl",
  "params": {
    "role": "...", "audience": "...", "scene": "...",
    "page_count": 8, "language": "zh-Hans", "image_source": "auto"
  },
  "request": {"query": "...", "source_files": []},
  "task_contract": {"authoring_mode": "semantic-pages-v1", "title_policy": "compact-v1"},
  "choices": {"execution_depth": "standard", "output": "xml_pptx", "design_richness": "rich"},
  "state": {
    "status": "preparing", "current_stage": "entry", "completed_stages": [],
    "research": {"required": false, "executor": null, "mode": null},
    "capabilities": {}, "artifacts": {}, "last_error": null, "updated_at": "ISO-8601"
  },
  "created_at": "ISO-8601"
}
```

`ppt_mode` 默认为 `dsl`（动态演示为 `dazzle`），`choices.output` 支持 `xml_pptx`（默认）、`static_html`、`html_and_pptx` 或 `dynamic_html`。开始阶段写 `current_stage/status/updated_at`；完成后登记真实文件绝对路径并更新 `completed_stages`；失败写 `last_error`。真实文件优先于滞后的状态字段。

`info_pack.json` 只记录材料事实，不复制任务状态：

```json
{
  "user_query": "...",
  "user_assets": {
    "reference_images": [], "reference_image_captions": {},
    "reference_docs": [], "reference_docs_failed": []
  },
  "document_digest": {
    "topic_summary": "...", "key_sections": [], "key_points": [],
    "data_highlights": [], "conflicts": [], "open_questions": [],
    "inherited_tables": [], "inherited_images": []
  },
  "raw_documents": "/absolute/deck/raw_documents.json",
  "research_report": null
}
```

由宿主 Agent 阅读完整材料后生成摘要，保真数字、单位、日期、专有名词和冲突。上传图片的理解缓存到 `reference_image_captions[absolute_path]`，文档内图片说明缓存到 `raw_documents.documents[].inherited_images[].visual_summary`。图片未变且已有缓存时复用，不重新调用 caption 服务。

## 执行流程

1. **识别任务**：确定主题、受众、场景、页数、语言、附件、研究深度、设计丰富度、素材约束和模板要求。修改已有 XML 项目时直接按下文恢复；用户只有已有 PPTX 时先读取实际内容及版面，将其作为迁移参考建立 XML，不能承诺未支持对象的无损往返，也不能切回其他生成器。
2. **建立目录和任务包**：按唯一目录规则写入文件。
3. **解析附件**：PDF、DOCX、MD、TXT 使用：

   ```bash
   python "<ENTRY_SKILL_ROOT>/scripts/parse_user_docs.py" \
     --files <absolute paths...> \
     --output "<DECK_DIR>/raw_documents.json" \
     --asset-dir "<DECK_DIR>/source_assets"
   ```

   保留正文、表格、本地图片与内嵌图片。PDF 取图从 `raw_documents.json` 中的 `figure_index` 进入。它列出每页标题及明细路径。选中材料页后，明细提供原页上可见图片 F 编号、文字 T 编号、原文和位置。每张图的 `nearby_text` 列出附近文字编号，作者结合原页判断哪些属于图注。
   - 用 `python "<ENTRY_SKILL_ROOT>/scripts/pdf_figures.py" sheet --index "<figure_index>" --page N --out "<DECK_DIR>/source_assets/pN.jpg"` 看带编号的原页。作者需辨认素材时，用 `inspect_images` 显式指定 `strategy="native"`。
   - 独立原图用同一脚本的 `image --index ... --page N --ids F2 --out "<DECK_DIR>/assets/figure.png"`，保留原像素和透明层。说明、图例或单位在图外时，用 `region` 与对应的 F、T 编号一起导出。扫描页或矢量图可用编号页图上的 `--grid B2-D6` 选区；需要整页时省略选区。导出按材料与页码命名。同一选区已有可用文件时直接复用。
   解析结果含 `figure_index_warning` 时仍可读取正文并使用已提取的图片。
4. **理解材料**：完整阅读原文、表格和图片索引，缓存相关图片说明，写入 `info_pack.json`。长材料可以分段读取，但不能只看开头。
5. **完成证据补充**：
   - Draft 默认跳过外部研究；明确要求核查的事实按需搜索。
   - Standard 由当前 Agent 做定向普通搜索；用户未禁止联网且搜索可用时，至少实际搜索一次。优先一手来源，记录支持结论、URL、日期和未解决限制，写入 `<DECK_DIR>/research/report.md`。不自动升级完整深度研究。
   - Deep 调用 `sn-deep-research`，传同一目录下的 `report_dir=<DECK_DIR>/research`，通常 `mode=normal`，复杂任务可用 `heavy`；不因该技能引用角色而默认启用 subagent。
   - 用户要求仅使用给定材料时按该范围工作，外部研究记 `skipped_reason=user_forbidden`。原生和内置搜索均不可用时记录 `skipped_reason=search_unavailable` 与事实覆盖边界。任务允许凭现有材料继续时，将 `state.research.required` 设为 `false` 并保留用户选择的深度。必须核实的事实缺少证据时返回具体缺口。
   - 将真实报告路径写入 `info_pack.research_report` 与 `state.artifacts.research_report`。需要的研究尚未完成时，不能先写正式大纲。
6. **调用 Story**：把同一个绝对 `DECK_DIR` 传给 `sn-ppt-design-story`，生成唯一 `outline.md`。发确认卡或进入制作前，使用出口的 `dsl.py outline-hash` 检查页标题与任务指纹。超长页集中返回 Story 修正同一大纲。
7. **大纲交互**：Draft 默认继续并告知大纲路径；Standard/Deep 展示整体叙事和大纲路径，本轮调用下方的大纲确认卡并结束。收到批准回执再进入页面制作。用户原话已明确“大纲不用确认”或“自动完成”时可直接继续。选中设计模式仅决定制作方式。继续前重新读取磁盘大纲，确认全套主线、连续页序、逐页推进、证据和主要表达已经具备。
8. **先定视觉，再写语义页包**：调用唯一出口 `sn-ppt-dsl`，传入同一绝对 `DECK_DIR`。用户指定的自有模板按要求保留样式。其他项目按[出口的设计库流程](../sn-ppt-dsl/references/design.md#用设计库确定整册方向)查询、落地并查看相关预览，由当前 Agent 按受众、场景、资料和页角色选择主参考。外部案例提炼原则后为本题定制，自有原生模板按需要填槽。把本题的构图、色彩编码及素材计划写入 `visual-plan.json`，再写完整 `content.json` 及讲稿。页数、顺序、标题和核心结论沿用批准的大纲。
9. **导出与验收**：由 `sn-ppt-dsl/scripts/dsl.py` 检查 XML、生成 `presentation.pptx`，再渲染实际 PPTX。逐项处理重叠/溢出错误，检查预览中的字体、换行和遮挡；静态检查成功不等于视觉验收完成。
10. **交付**：交付 PPTX、`slides/` XML 源文件及实际存在的 PDF/预览。登记真实路径；导出和预览检查全部完成才写 `complete`，否则写 `partial` 与具体原因。失败保留 XML、素材和上一份可用 PPTX。

## 客户端大纲确认

Standard / Deep 先展示当前 `outline.md` 的可点击链接和叙事概括。用户已明确跳过大纲确认时进入写页；其余 Standard / Deep 任务在此调用 `request_user_decision`，调用成功即结束本轮。写页在客户端返回 `approve` 后开始。若用户要求亲自确认或必要信息有缺口，省略默认选项、超时和三项安全声明，等待答复。完整大纲可用以下卡片。

```json
{
  "question": "是否按此大纲继续？60 秒内未操作将按当前大纲继续制作；需要修改可直接填写意见。",
  "decision_kind": "outline_confirmation",
  "options": [
    {"id": "approve", "label": "按此大纲继续", "description": "沿用已展示的大纲制作页面。"},
    {"id": "revise", "label": "需要修改", "description": "先修改大纲，再开始制作。"}
  ],
  "default_option_id": "approve",
  "requested_auto_submit_seconds": 60,
  "risk_level": "low",
  "reversible": true,
  "preserves_user_intent": true,
  "allow_freeform": true
}
```

按宿主回执处理 `approve` 或 `revise`。有修改意见时继续编辑同一份大纲。批准后固定本轮页序与核心结论；确需改动已批准的大纲时，把原因交给用户决定。交付时提供最终 PPTX 的可点击文件链接。

## 可选搜索与素材能力

用出口的 `visual-plan.json` 逐项记录素材用途、主体、来源方式（复用、搜图、生图）、目标宽高比和焦点。题材丰富且有具体场景时，先为能定调或能帮助理解的主视觉落实素材。材料本身是数据、结构或公式时，按证据需要选图表、表格或示意为主视觉。

按同级 `sn-ppt-design-tools/references/capability-policy.md` 的 `native → bundled → none` 顺序获取。Box-Agent 暴露这些能力时，可用 `web_search` 的 `search_type="image"` 搜图、`generate_image` 生图。真实对象的证据图优先用材料原图或可核对的搜索结果，氛围和概念插画按需生图。尽早发起彼此独立的搜索、图像检查与生成，工具支持且服务限额允许时可并行。同一备用生图服务按其调用规则串行提交。每项写入实际经检查的本地路径与来源，或在失败后写明该页具体替代构图。恢复时复用仍可读且匹配任务的素材。

生图和搜图仅提供嵌入 XML 的局部素材。按 `sn-ppt-dsl/references/design.md` 逐页判断图片用途，将实际使用的图片、来源、许可或模型写入 `assets/sources.json`；图片可跨页复用。能力状态记录到 `state.capabilities`，只含来源、状态、非敏感错误摘要和时间；不得记录密钥和鉴权头。配置问题调用 `sn-ppt-design-doctor`，不在入口重复配置模型。

## 恢复与迁移

用户明确提出新一项编辑请求、且已有当前 SML 项目和 PPTX 时，交由 DSL 的 `edit-start` 开启当前宿主请求对应的编辑事务，随后在同一项目修改。旧返修历史保留；本次编辑首次正式预览后，每页仍最多两轮自动返修。同一请求内的重试或单纯查询进度不启动新的编辑事务。

- 读取现有任务包、材料、磁盘大纲和真实产物；不重复已经完成的研究或材料解析。
- 已有 XML：只修改受影响页，再校验、重建并渲染；预览必须对应最新 PPTX。若原任务包声明 `static_html` 或 `html_and_pptx`（或含 `static_postprocess=["pptx"]`），发布时自动从同一已核验版本同步重出 `present.html` 与所需 `presentation.pptx`。
- 历史静态 HTML 项目（`ppt_mode="standard"`，或存在 `slides/slide_01.html..slide_NN.html` / `present.html` 且无 `slides/slide_*.xml`）：**保留原静态 HTML 续作链路，不强制改建为纯 XML/PPTX，也不移除 `static_postprocess` 双格式契约**。直接在原 `deck_dir` 修改受影响的 `slides/slide_NN.html`、`base.css` 或讲稿，然后运行 `python "<DSL_SKILL_ROOT>/scripts/workflow.py" legacy-html "<DECK_DIR>"`（当任务包要求同版 PPTX 或传入 `--export-pptx` 时，同时从当前 HTML 页面导出同版可编辑 `presentation.pptx`），校验通过后按返回的 `publish_artifact_calls` 发布 `present.html`（及同版 `presentation.pptx`）。仅当用户明确要求整套重构为原生 SML 模板时，才在原任务目录建立 XML 迁移。
- 历史任务既无 XML 也无静态 HTML 源（例如仅有整页位图草稿）：复用材料、大纲和素材，在同一任务目录建立 XML 并生成新产物后更新交付状态。
- 只缺 PPTX 时重跑构建；只缺 `present.html` 时运行 `workflow.py export-html "<DECK_DIR>"` 或 `workflow.py legacy-html "<DECK_DIR>"`；只缺预览时渲染现有最新 PPTX。不能因为状态滞后重写未变的页面源。
- 不创建第二份大纲、任务包或 deck 目录。已有用户文件不因续作或迁移而删除。

## 论文限时汇报

- 把主讲、Q&A驻留页和备查附录分别计页；用户给总页数上限时三者都计入上限。用代码加总逐页建议秒数，备注标累计时间，附录不纳入主讲。
- 全文与附录均需阅读，固定arXiv版本；先核对论文表格再重绘，不把搜索摘要、当前仓库结果和论文排行榜混用。保留一份数值JSON，导出后回读PPT原生表格逐格对照原论文。
- 解释评估口径时区分二元通过率和软评分、逐次择优和多次平均、失败案例内占比和全体错误率；把汇报者推论与作者报告分开。
- 每页写可讲述的备注和建议时长，另交付时间表与QA页码索引；明确时长需真人彩排，不能仅由字数声称已实测12分钟。

## 进度与边界

在聊天中报告材料准备、研究、大纲、XML 页面生产、导出和验收进度。长时间执行期间持续给出有意义的阶段更新，不自动启动工作台或浏览器。

事实缺口回到材料/研究/Story 处理，不用示例数字冒充事实。编译器不支持的对象应明确说明，或在不改变内容的前提下用支持的 XML 元素重构；不能跳过校验或换生成流程。Skill 安装目录只读，任务产物全部写入 `DECK_DIR`。
