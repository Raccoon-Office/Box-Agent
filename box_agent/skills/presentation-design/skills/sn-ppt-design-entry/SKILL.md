---
name: sn-ppt-design-entry
description: 接收新建或继续 SenseNova PPT 演示文稿的请求，准备材料和唯一大纲，统一交给 sn-ppt-dsl 生成 XML 坐标页面及可编辑 PPTX。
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

唯一生成流程：**Entry 收集内容与视觉依据 → Story 编排章节、逐页内容和整册设计 → 用户确认 outline.md → sn-ppt-dsl 制作 XML → 本地校验与 PPTX 导出 → 实际成品预览**。用户已授权跳过确认时直接继续；只要求大纲或设计方案时，在 Story 完成后停下，不进入生图和页面制作。所有设计风格共用这条流程；页面内容、布局和后续编辑都以 XML 为基线。

这是 Skill 入口，使用宿主 Agent 的文字和视觉能力。普通搜索、搜图和生图优先使用宿主原生工具，缺失或一次调用失败后才使用同级 `sn-ppt-design-tools`。不另配文字模型接口或重造调度器。除非用户明确要求，整个任务由当前 Agent 完成。

将本文件所在目录记为绝对 `ENTRY_SKILL_ROOT`，其父目录是 skills 根。脚本使用绝对路径调用；所有任务产物写入同一个绝对 `DECK_DIR`，跨技能逐字复用该路径。

在 Box-Agent 中，本入口承接公共技能 `pptx` 已确认的设计模式。尚未确认模式的新任务返回 `get_skill(skill_name="pptx")`。通过 `get_skill(skill_name="sn-ppt-design-story")` 读取大纲规则，再通过 `get_skill(skill_name="sn-ppt-dsl")` 读取写页和验收规则。已有大纲确认或用户已明确授权自动继续时，沿用该选择。

## 既有 PPTX 的小范围保真编辑

用户仅要求修改上传 PPTX 的标题、个别文字、页码，或新增目录页且保留原正文与版式时，沿用公共入口 `pptx` 的编辑分流，用户确认后调用 `ppt-fast` 做局部 OOXML 编辑，并保留原文件。此类任务不强制迁移整册到 SML，也不运行外部研究或重新编排正文；迁移可能破坏合并单元格、组合形状、动画和母版。仅编辑明确指定的形状、关系和页序，新增页复用原主题，记录原页码与新页码映射。验收须核对总页数、每个指定标题、目录页码，以及未指定正文/图表/媒体不变；有本机 PowerPoint 时可用实际 PowerPoint 导出 PDF 验收。下述统一生成流程用于新建、重构整套，或已有 SML 项目。

直接编辑已有 PPTX 时，把原文件作为输入。在本轮已有的第一次保存代码里，用标准库为这次改稿分配独立路径，例如 `out = Path(tempfile.mkdtemp(prefix="rev-", dir=output_dir)) / filename`（output_dir 是任务内已建好的输出目录）。本轮的修正、渲染和看图都用这个 out。最终回复链接到 out 的完整路径。下次用户要求修改时另存一份。用户只想重发，直接用上次回复的路径发布同一份文件。

## 任务选择

需要制作成品的新建／重构任务使用 `xml_pptx`，不提供其他生成格式分支。用户只要求资料、大纲或设计方案时，以本次要求的阶段为结束点。只按任务需要确定以下两项；用户已经明确的信息不再询问。

- 执行深度：`draft` 尽快成稿，默认不搜索；`standard` 默认，先定向补充外部证据；`deep` 先运行 `sn-deep-research` 再写大纲。根据事实时效性和材料完整度推荐，用户可以覆盖。
- 设计丰富度：`restrained` 克制、`rich` 丰富（默认）、`high_creative` 高创意。丰富度影响配色、构图和素材投入，不改变 XML → PPTX 流程，也不把整页生成图作为页面源文件。

## 唯一任务目录

1. 新任务先执行 `pwd -P`，实际返回的完整绝对路径就是 `workspace_root`；不得根据会话标签自行删除末尾的 `output` 或 `workspace`。
2. 创建唯一任务目录，写入 `task_pack.deck_dir`。同一任务已经建好目录时沿用原路径；新任务遇到同名目录时另取唯一后缀。
3. 此后所有文件写入同一 `deck_dir`，包括材料、研究、大纲、XML、素材、校验和成品；不使用第二个工作区、Skill 目录或临时目录交付。
4. 无法创建时报告权限问题，不擅自换目录。已有任务复用任务包中的绝对目录。生成期间保留旧项目、备份和用过的预览。需要私有临时目录时直接建本次目录，不清空旧目录，也无需向用户申请删除。

Box-Agent 的文件工具根可能是会话 workspace 下的 `output`，须以 `pwd -P` 为准。每次文件工具返回的绝对路径必须位于同一 `deck_dir`；不一致时先修正路径。

## 任务包与材料包

新建目录后写入 `task_pack.json`，阶段边界只更新有关字段：

```json
{
  "schema_version": "ppt_task_v2",
  "deck_id": "topic_20260922_143015",
  "deck_dir": "/absolute/workspace/ppt_decks/topic_20260922_143015",
  "workspace_root": "/absolute/workspace",
  "ppt_mode": "dsl",
  "params": {
    "role": "...", "audience": "...", "scene": "...",
    "page_count": null, "language": "zh-Hans", "image_source": "auto"
  },
  "request": {"query": "...", "source_files": []},
  "choices": {"execution_depth": "standard", "output": "xml_pptx", "design_richness": "rich"},
  "state": {
    "status": "preparing", "current_stage": "entry", "completed_stages": [],
    "research": {"required": false, "executor": null, "mode": null},
    "capabilities": {}, "artifacts": {}, "last_error": null, "updated_at": "ISO-8601"
  },
  "created_at": "ISO-8601"
}
```

`ppt_mode` 固定为 `dsl`，`choices.output` 固定为 `xml_pptx`。开始阶段写 `current_stage/status/updated_at`；完成后登记真实文件绝对路径并更新 `completed_stages`；失败写 `last_error`。真实文件优先于滞后的状态字段。

`page_count` 在用户指定时写实际要求；未指定时保持 `null`，由 Story 根据内容、章节与演讲时长确定。示例值或初始化值不作为页数目标。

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

1. **识别任务**：确定主题、受众、场景、页数、语言、附件、研究深度和设计丰富度。用户已指定的受众与场景直接沿用。介绍现实品牌或产品而用户未指定受众时，先以“初次了解该对象的潜在使用者”暂定，不凭记忆锁定职业或某个旧子产品；首轮按对象原名查明官方主体与当前范围，再在同一次资料整理中细化主要读者和他要完成的判断，更新任务包。研究围绕这个判断展开；新报道不自动扩展读者，主体或产品范围已变化时应修正初始假设。修改已有 XML 项目时直接按下文恢复；用户只有已有 PPTX 时先读取实际内容及版面，将其作为迁移参考建立 XML，不能承诺未支持对象的无损往返，也不能切回其他生成器。
2. **建立目录和任务包**：按唯一目录规则写入文件。
3. **解析附件**：PDF、DOCX、MD、TXT，以及已下载的 HTML／HTM 使用：

   ```bash
   python "<ENTRY_SKILL_ROOT>/scripts/parse_user_docs.py" \
     --files <absolute paths...> \
     --output "<DECK_DIR>/raw_documents.json" \
     --asset-dir "<DECK_DIR>/source_assets"
   ```

   保留正文、表格、本地图片与内嵌图片。PDF 取图从 `raw_documents.json` 中的 `figure_index` 进入。它列出每页标题及明细路径。选中材料页后，明细提供原页上可见图片 F 编号、文字 T 编号、原文和位置。每张图的 `nearby_text` 列出附近文字编号，作者结合原页判断哪些属于图注。
   - 用 `python "<ENTRY_SKILL_ROOT>/scripts/pdf_figures.py" sheet --index "<figure_index>" --page N --out "<DECK_DIR>/source_assets/pN.jpg"` 看带编号的原页。作者需辨认素材时，调用 `inspect_images(image_paths=[...], question=...)`，说明需要辨认的素材。
   - 独立原图用同一脚本的 `image --index ... --page N --ids F2 --out "<DECK_DIR>/assets/figure.png"`，保留原像素和透明层。说明、图例或单位在图外时，用 `region` 与对应的 F、T 编号一起导出。扫描页或矢量图可用编号页图上的 `--grid B2-D6` 选区；需要整页时省略选区。导出按材料与页码命名。同一选区已有可用文件时直接复用。
   解析结果含 `figure_index_warning` 时仍可读取正文并使用已提取的图片。
4. **理解材料**：完整阅读原文、表格和图片索引，缓存相关图片说明，写入 `info_pack.json`。长材料可以分段读取，但不能只看开头。
5. **完成证据补充**：
   - Draft 默认跳过外部研究；明确要求核查的事实按需搜索。
   - Standard 由当前 Agent 做定向普通搜索；用户未禁止联网且搜索可用时，至少实际搜索一次。优先一手来源，把支持结论的原文要点、URL、日期和适用范围写入 `<DECK_DIR>/research/report.md`，用简短来源编号供大纲引用，同时保留工具提供的原始引用标记。按待回答的问题判断资料是否充分，不以搜索成功或结果条数作为结束条件。不自动升级完整深度研究。
   - Deep 调用 `sn-deep-research`，传同一目录下的 `report_dir=<DECK_DIR>/research`，通常 `mode=normal`，复杂任务可用 `heavy`；不因该技能引用角色而默认启用 subagent。
   - 用户要求仅使用给定材料时不联网，记录 `skipped_reason=user_forbidden`。原生和内置搜索均不可用时记录 `skipped_reason=search_unavailable` 与事实覆盖边界，不伪造研究报告。
   - **品牌／产品介绍与推广**：先读取官方产品页或用户指南正文，核实当前主体、产品范围及真实使用任务，再用新闻补充更新。品牌官网与集团新闻站不等价；集团产品页链接到独立官网时继续读取。首轮搜索使用用户给出的对象名称，不把尚未核实的旧称、子产品或职业限定加入查询；核实范围后再定向补查选中任务。
   - **核对时效与口径**：用户指定历史时期、资料版本或仅用给定材料时遵守该范围；其余现状介绍以本次任务日期为准。对产品定义／版本、规模、价格与套餐、排名等易变事实，在同一 `report.md` 中分别记录资料发布日期或更新时间、事实／数据所属时期、实际核对日期与适用对象。当前官网产品说明、指南、套餐页和更新公告优先于旧报道与搜索摘要；同口径有现行依据时替换旧值，不挑最大数字。无明确发布日期的现行页面写“官网现行页面，核对于×日”，不从搜索索引日期、页脚年份或本机访问日期推造发布日期。旧资料仅用于明确标年代的历史、趋势或案例；跨版本／口径的数值分开使用。未取得当前依据的易变说法标为缺口，不把旧值写成当前事实。
   - **确保读到了正文**：搜索摘要用于定位来源。原生网页提取返回空白、无关回答或只有导航／问题标题时，该次提取未取得正文。优先复用已下载 HTML，调用本入口现有脚本 `python "<ENTRY_SKILL_ROOT>/scripts/parse_user_docs.py" --files "<DECK_DIR>/research/source.html" --output "<DECK_DIR>/research/source-text.json"`，读取返回的 `documents[].text`；多个已下载页面可在同一次 `--files` 中传入。脚本按 HTML 文本节点提取，不执行网页脚本；不要仅用正则猜测 `children`、`title` 等 JSON 字段。核对提取文本是否包含主题说明及所引用事实的上下文；仍是空壳时使用宿主可用的浏览器读取渲染正文，或定向取同一官方主体的有效页面。仍缺正文时记录具体缺口，不由摘要补写“官网现状”。来源核查与本轮资料整理一起完成，不新增独立审批或固定多轮研究。
   - **组织研究材料**：沿用同一 `report.md`，先写主要读者的判断与内部研究问题，再写证据表和来源索引。先整理已取得的原文。定位、规模、比较结果等非任务事实继续记录“原始事实或结论｜对象、时期、单位与条件｜出处”，不强填任务链。任务类材料按下表逐项保留，来源相同也不压成一行名称清单；来源没有的细节明确标缺口，不推定客户收益：

     | 任务及事实编号 | 对主要读者有什么用 | 输入或工作起点 | 关键动作／比较维度 | 可见成果或交付物 | 类型、范围与原文位置 |
     |---|---|---|---|---|---|
     | 同一任务一行，重复报道合并 | 支持哪个具体判断；主线或补充 | 原文给出的材料、对象或条件 | 保留有区分度的处理过程 | 保留原文给出的成果形态；有真实结果才写效果 | 产品功能／任务示例／客户实绩；对象、时期、单位、条件、来源编号及段落 |

     先选与主要读者相关、能体现不同工作价值且材料充分的任务作为主线候选；其余能力可保留总览。入选任务的输入、关键动作、成果在原文中已有时，必须带入本表。缺少关键环节时先回读已取得的来源段落，再定向补取相关官方说明或成果样例；围绕这些缺口合并处理，任务已能讲清就停止补查。把缺口留在研究说明中，不编造界面、客户实绩或收益数字填满表格。

     内部研究问题只用于检索与选材，不作为对外章名。产品形态、能力、任务和交付物分别说明关系；采用规模、评价结果与客户成效分别记录。日期、对象、单位及适用条件随事实保留。报告仍在本步骤一次整理，不新增研究文件或审批环节。
   - **同时取得视觉依据**：涉及现实品牌时，在这一轮读取官网时取得标识和用色依据，不留到写页时重新猜。先用用户品牌规范；否则从已核实官网的页面、HTML 内图片地址与样式引用查找实际 logo、主视觉及主要按钮／标题色。下载选定 logo 到 `assets/`，使用同级 sn-ppt-design-tools 加载回执中实际绝对根目录下的 `scripts/fetch_image.py`，并在 `assets/sources.json` 登记来源页面、资源地址、用途和实际使用条件。黑白 logo 不负责推导品牌主色；从品牌指南或页面实际主色取值，并在报告中区分“官方指定”和“官网观察”，不要把 CSS 中任意出现的色值当成品牌色。产品页与集团页冲突时明确所属主体。
   - 在报告的“视觉依据”中给出实际 logo 文件、适用背景、主色与来源，以及已找到的产品图／界面／IP 候选地址。下载选定 logo 后实际查看；只取确认身份与设计方向需要的现有素材，生图和批量配图留到大纲批准后。未找到资源时写明查过的页面与缺口，不用生成吉祥物代替官方身份，不把“未找到”写成“不可商用”。
   - 用户禁止联网或官方资料不可得时沿用给定材料，缺少视觉依据时提供明确标为自拟的中性方案及文字标识。只补影响本次主要表达的缺口，不穷举所有功能、报道和素材。上述整理与现有研究报告一次完成，不新增研究文件或审批阶段。
   - 将真实报告路径写入 `info_pack.research_report` 与 `state.artifacts.research_report`，同步 `state.research.required` 与实际选择。需要的研究尚未完成时，不能先写正式大纲。
6. **调用 Story**：把同一个绝对 `DECK_DIR` 传给 `sn-ppt-design-story`，在唯一 `outline.md` 中完成章节结构、逐页内容和整册设计；不得自行绕过 Story 即兴生产页面。
7. **大纲交互**：展示章节与页序、主要内容以及配色、logo 和页面表达安排。用户只要求大纲／设计方案时在此交付并停下；否则 Draft 默认继续，Standard/Deep 调用下方确认卡并结束，收到批准回执再开始写页。用户原话已明确“大纲不用确认”或“自动完成”时可直接继续。选中设计模式仅决定制作方式。继续前重读磁盘大纲，确认包含章节总览、整册设计、逐页内容与依据；缺口回到对应步骤修正。
   只交付大纲／设计方案时，返回 `outline.md`、研究报告及已取得的视觉依据，状态保留 `story_ready`；本次规划工作已完成，不因未制作成品记为 `partial`。以下第 8–10 步仅用于本次要求继续制作成品的任务。
8. **规划素材并生成 XML**：调用唯一出口 `sn-ppt-dsl`，传入同一绝对 `DECK_DIR`。先按每页图片承担的作用选择用户素材、可信搜图、生图或原生形状；需要准确辨认的实物不能用模型生成图充当证据，氛围插画不能在生图失败后悄悄改用手绘 SVG。页数、顺序、标题、核心结论以 Story 为准；出口不能重新研究或重排叙事。
9. **导出与验收**：使用 sn-ppt-dsl 加载回执中实际技能根目录下的 `scripts/dsl.py`，以绝对脚本路径检查 XML、生成 `presentation.pptx`，再渲染实际 PPTX。逐项处理重叠/溢出错误，检查预览中的字体、换行和遮挡；静态检查成功不等于视觉验收完成。
10. **交付**：用最终 review 或 verify 返回的 `delivery_path` 发布并链接本轮 PPTX（制作和返修仍用工作稿）。同时交付 `slides/` XML 源文件及实际存在的 PDF/预览。登记真实路径；导出和预览检查全部完成才写 `complete`，否则写 `partial` 与具体原因。失败保留 XML、素材和上一份可用 PPTX。

## 客户端大纲确认

以下确认卡仅用于本次要求制作成品的任务；只要大纲／设计方案时交付后停止，不发自动进入制作的卡片。Standard / Deep 先展示当前 `outline.md` 的可点击链接和叙事概括。用户已明确跳过大纲确认时进入写页；其余 Standard / Deep 任务在此调用 `request_user_decision`，调用成功即结束本轮。写页在客户端返回 `approve` 后开始。若用户要求亲自确认或必要信息有缺口，省略默认选项、超时和三项安全声明，等待答复。完整大纲可用以下卡片。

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

按同级 `sn-ppt-design-tools/references/capability-policy.md` 的 `native → bundled → none` 顺序选择。已安排主图而输入没有现成文件时，在素材步骤按用途取图。实际取不到合适图片时，再为受影响页改用示意、图表或文字构图。

生图和搜图仅提供嵌入 XML 的局部素材。按 `sn-ppt-dsl/references/design.md` 逐页判断图片用途，将实际使用的图片、来源、许可或模型写入 `assets/sources.json`；图片可跨页复用。能力状态记录到 `state.capabilities`，只含来源、状态、非敏感错误摘要和时间；不得记录密钥和鉴权头。配置问题调用 `sn-ppt-design-doctor`，不在入口重复配置模型。

## 恢复与迁移

- 读取现有任务包、材料、磁盘大纲和真实产物；不重复已经完成的研究或材料解析。
- 已有 XML 的局部改稿直接加载 sn-ppt-dsl，按用户点名的页和对象修改。最终审阅沿用脚本核实过的旧页结论，并实看本次受影响页。
- 历史任务尚无 XML：复用材料、大纲和素材，在同一任务目录逐页建立 XML。原产物仅作参考，不再按旧生成方式续跑；成功生成新 PPTX 后才更新交付状态。
- 统一任务包的 `ppt_mode=dsl` 与 `choices.output=xml_pptx`，移除不再适用的旧后处理选择。文件缺失时从最早必需阶段补齐，不把历史成品算作本次 XML 导出成功。
- 只缺 PPTX 时重跑 XML 构建；只缺预览时渲染现有最新 PPTX。不能因为状态滞后重写未变的 XML。
- 不创建第二份大纲、任务包或 deck 目录。已有用户文件不因流程迁移而删除。

## 论文限时汇报

- 先安排主讲；Q&A驻留页和备查附录仅在用户要求或有明确必要时设置，沿用 Story 的“非必要不设附录”规则。实际存在时分别计页，均计入用户总页数上限。用代码加总逐页建议秒数，备注标累计时间；必要附录不纳入主讲。
- 论文原文及其附录均需阅读，固定arXiv版本；先核对论文表格再重绘，不把搜索摘要、当前仓库结果和论文排行榜混用。保留一份数值JSON，导出后回读PPT原生表格逐格对照原论文。
- 解释评估口径时区分二元通过率和软评分、逐次择优和多次平均、失败案例内占比和全体错误率；把汇报者推论与作者报告分开。
- 每页写可讲述的备注和建议时长，另交付时间表与QA页码索引；明确时长需真人彩排，不能仅由字数声称已实测12分钟。

## 进度与边界

在聊天中报告材料准备、研究、大纲、XML 页面生产、导出和验收进度。长时间执行期间持续给出有意义的阶段更新，不自动启动工作台或浏览器。

事实缺口回到材料/研究/Story 处理，不用示例数字冒充事实。编译器不支持的对象应明确说明，或在不改变内容的前提下用支持的 XML 元素重构；不能跳过校验或换生成流程。Skill 安装目录只读，任务产物全部写入 `DECK_DIR`。
