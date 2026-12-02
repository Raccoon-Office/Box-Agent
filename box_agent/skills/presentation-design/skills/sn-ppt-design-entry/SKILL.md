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

新建演示使用现有原生 SML → PPTX 管线。当前受管理工作流只有一个任务目录、一个可编辑 outline.md、一份 content.json。读取同级 [批量工作流](../sn-ppt-dsl/references/workflow-v1.md) 后按顺序执行；新建无需再加载旧的逐步 Entry/Story/DSL 操作说明。

## 新建只走这一条流程

1. 一次读取用户原件。表格按宿主 validate_table 要求验证；原始字节保持。业务事实、单位、数字和日期回到原件。材料完整且用户要求只用附件时用 draft；需要补充外部证据时按 standard/deep 完成研究后再写大纲。
2. 在最初的工作区写 request.json（若题目附带参考 `.pptx` 模板，将其一并列入 `sources`；若用户要求静态网页演示设 `"output":"static_html"`，要求同版 HTML 与 PPTX 双格式交付设 `"output":"html_and_pptx"`，默认 `"xml_pptx"`），用宿主 Bash 工具执行 `python "<DSL>/scripts/workflow.py" prepare --spec request.json` **一次**。它创建唯一 DECK_DIR、捕获当前用户原请求并返回按题材智能排序的 11 套 `ready_families`（若含用户 `.pptx` 模板，还会自动提取品牌色板并返回 `user_template_analysis.matched_family_id` 与现成 `template_preview_images`，直接查看并使用，无需自行转换原模板）。后续一直使用返回路径，不要先跑 init_task，不在已有 DECK_DIR 中再次 prepare，不用阅读技能内部 `.py`/`.xml` 源码。
3. 根据材料确定受众、核心观点、证据推进和最后行动。直接选用 `ready_families` 排在首位、最契合本题气质的设计族（如深海流金 `ocean-gold`、森屿古铜 `emerald-bronze`、曜石电青 `obsidian-cyan`、蓝黄标尺 `blue-yellow`、星际蓝紫 `blue-purple`、钴蓝海报 `cobalt-poster`、炭黑青柠 `lime-ledger`、冷青琥珀 `thermal-study`、墨铜经营 `ledger-study` 等；最多查看 1 张主预览，**无需逐张浏览 `native-templates` 缩略图**）。写唯一 outline.md 与 visual-plan.json：**整册须贯彻麦肯锡咨询报告级信息密度与统一版式节奏**——全册优先统一使用语义配方（封面 `cover` 配 `kpis` 基线指标条、数据页 `chart` 配右侧深色拆解栏 `stat`+`breakdown`+`insights`、表格页 `table` 必配顶部 `summary_stats` 与 `insights`、论证页 `evidence` 配多层 `metric`+`bullets`+`tag` 及右侧 `summary_panel`、双/三栏 `comparison`、步骤卡 `process`、条件映射 `rules`、逻辑门控 `gate`、图文页 `feature`），在中段转折或结尾安排 1–2 页带 `pillars` 支撑卡的暗色 `statement` 页（或设置 `"tone":"dark"`），避免连续 3 页使用同一配方；尽量少用或不用多槽位原生 `template` 以免发生槽位截断返工。大纲的 `## 第 N 页：业务标题` 就是最终可见标题，普通标题宜 6–15 字直陈核心判断，用户锁定原题完整保留。用户已授权自动继续时，核对后直接 `commit-plan --approve-current`。
4. **按咨询报告 Slide-Standalone（单页自足）高密度标准一次填完 `content.json`**（严禁大字号一句话空页，但所有事实与数值必须 100% 忠于源材料，绝不虚构未提供的数字、日期或职责，绝不将并列事项写成先后步骤，绝不把无对照相关性写成因果）：
   - **每页正文三层结构**：顶层填 `eyebrow`（章节定位）+ `subtitle`（25–55 字量化导语行，交代数据范围、样本口径或前提边界）；底层填 `takeaway`（一句可执行判断/边界结论）+ `source`（明确表名或材料来源）。
   - **主体多维拆解**：`cover` 填 `kpis`（2–3 个核心指标卡）；`statement` 必填 `pillars`（2–4 张支撑卡片，禁止只留标题副标题的空页）；`evidence`/`comparison`/`process` 每项除 `heading`、`body` 外，积极填 `metric`（关键数值/变化量）、`bullets`（2–4 条源自材料的具体分层事实或检查项）与 `tag`（口径/范围/角色），2–3 项 `evidence` 可加右侧 `summary_panel`；`chart` 右侧栏同时填 `stat` + `breakdown`（2–4 行分项数值与增减）+ `insights`（2–3 条归因判断）；**3–6 行紧凑 `table` 务必同时填写 `summary_stats`（3 张顶部指标卡）与 `insights`（2–3 条关键拆解，6 列宽表会自动排为表下横向洞察卡，彻底消除短表留白）**；`gate` 右侧动作框补充 `bullets` 执行细则。
   - 图片先实际获取并登记（10 页汇报优先生成 **1 张** 高表现力封面主视觉即可，禁止生成文字水印）。执行 `review-input`：程序检查容量、图片、标题和原生源，再给独立只读 `sub_agent` 参数（直接调用原生 `sub_agent` 工具，无需 `tool_search`）。**独立内容复核最多 2 轮封顶**：第 1 轮 pass 直接执行 `produce_command`；若第 1 轮返回 fix，一次修完指出的硬性事实/逻辑点后再跑第 2 轮；若 `review-input` 返回 `converged_after_rounds`（`sub_agent_call: null`），无需再调 `sub_agent`，直接执行 `produce_command`。
5. **按风险门禁快速交付（发布后立即停机收尾）**：`produce` 一次完成编译、回渲、PDF 缺字/边界核验，并在 `static_html` / `html_and_pptx` 模式下自动同步导出同版 `<DECK_DIR>/present.html`。**当返回 `"ready_to_publish": true` 且 `"inspect_images_calls": []` 时，标准配方页已全部自动验通，严禁再对 `preview/` 或 `qa/previews/` 调用 `inspect_images`，严禁运行 `review-plan` 或 `finish`——直接在同一响应中发出全部 `publish_artifact_calls`（按输出契约发布 PPTX/PDF、`present.html` 或同版双格式产物），一旦发布成功立即回复总结并结束本轮（严禁在 `publish_artifact` 后继续看图、重绘封面图或重跑 `produce`）**；仅当含自由页/风险页返回非空 `inspect_images_calls` 时，按返回的批次看图写 `observations.json` 后执行 `finish_command` 再发布。

## 运行与效率纪律

- Windows 下 PATH 已配好 `python`，直接用 `python "<脚本路径>" ...` 或原样执行回执给出的 `produce_command` / `finish_command`；禁止在 PowerShell 中用 `$p=...` 动态拼接可执行文件，禁止使用 `head`/`tail` 等 Unix 命令。
- **严禁翻阅技能内部源码**：不要用 `read_file`/`search_files`/`bash` 去读 `recipes.py`、`design_library.py`、`workflow.py` 或 `dsl.py` 源码，也不要在 `execute_code` 中 `import recipes` 自测排版像素；`prepare` 已返回全部 `design_overrides` 合法键名，`commit-plan` 已返回全部 `field_char_budgets` 安全字数上限，直接按其一次写完 `content.json`。

## 唯一大纲格式

```markdown
# 演示主题

## 整体思路
受众、核心观点、证据推进与结尾行动。

## 第 1 页：实际业务标题
- 核心信息：本页增加的判断与适用范围。
- 内容与依据：材料位置、具体事实、条件及它约束的行动。
- 页面表达：先看什么、用图表还是关系图。

## 第 2 页：实际业务标题
...
```

页面和讲稿沿用同一证据与作用范围。既定承诺、观测量和触发条件分别表达；日期只绑定原材料规定的事件；并列事项使用并列关系。讲稿通常每页1–2个聚焦段落，用户有特别要求时遵守。保留证据增量，避免连续用同一内容改写成多页。

## 运行与恢复

- 优先原样执行工作流回执给出的 `produce_command` / `finish_command`；当宿主 PATH 已配置技能运行时 Python 时可直接用 `python "<脚本路径>"`，否则使用宿主声明的绝对解释器路径（禁止在 PowerShell 中用 `$p=...` 动态拼接可执行文件）。所有脚本从同级 sn-ppt-dsl/scripts 调用，交给 Bash；execute_code 仅做数据计算。
- 要修改已确认大纲或页型，改同一 outline/visual-plan 后 `commit-plan --approve-current --revise`；程序持有旧修订。不要手写 qa 派生记录、哈希或改检查器。
- `review-input` 技术预检失败时一次修所有字段，再调用。通过后再付出独立审稿成本。复核报告未通过时保留原件、修具体错误，不把 decision 自行改成 pass。
- produce 失败按其 stage 和 errors 定点修复；已有 PPTX 的预览恢复由程序处理。已完成步骤不重复探索目录或重建。
- 对既有 SML 任务做编辑，沿用原目录先运行 `workflow.py edit-start <DECK_DIR>`。它沿用真实用户编辑事务，将本次修改要求纳入审稿和计时。只改指定内容/讲稿；大纲或页型变化才重新 commit-plan --approve-current --revise，再接 review-input → produce → finish。素材及未改页的已验证视觉记录由程序复用。对上传存量 PPTX 的原位保真修改（如单位/数值及内嵌图表工作簿同步换算、局部排版调整，或仅抽取指定单页做成 1 页独立可编辑 PPTX 并保留原背景配色），直接使用 Python（`python-pptx` / `zipfile` + OOXML）在原包基础上无损编辑或克隆重构，并用 LibreOffice 转 PDF 核验后直接 `publish_artifact`，切勿调 `prepare` 推倒重生成新风格模板；而当用户上传的是「参考模板/母版 PPTX」要求按其视觉风格组织新材料时，走新建 `prepare` 自动提取并继承该母版色板与构图。
- 二进制材料解析、外部研究和旧任务兼容参考 [既有准备流程](references/legacy-entry.md)，在当前唯一目录补材料；不要重复初始化任务。PDF 图像与题注提取可调用 `scripts/pdf_figures.py`（若解析结果含 `figure_index_warning`，仍可正常读取正文并使用已提取的图片）；如需分步兼容流程，也可按 `get_skill(skill_name="sn-ppt-design-story")` 与 `get_skill(skill_name="sn-ppt-dsl")` 执行，交付时提供最终 PPTX 的可点击文件链接。
- **静态 HTML、同版双格式与旧静态项目续作**：新建任务要求静态网页时在 `request.json` 传 `"output":"static_html"`（仅发布整册 `present.html`），要求同时交付 HTML 和可编辑 PPTX 时传 `"output":"html_and_pptx"`（同版同步发布 `present.html` 与 `presentation.pptx`）。续作历史静态 HTML 项目（`ppt_mode="standard"` 或含 `slides/slide_NN.html` / `present.html` 且无 XML 源）时，直接在原 `DECK_DIR` 编辑 `slides/slide_NN.html`、`base.css` 或 `speech.md`，再执行 `python "<DSL>/scripts/workflow.py" legacy-html "<DECK_DIR>"`（需要同版 PPTX 时加 `--export-pptx`，若原 `task_pack.json` 含 `static_postprocess:["pptx"]` 或 `html_and_pptx` 会自动开启），原位生成经校验的 `present.html` 与同版 `presentation.pptx` 并按返回的 `publish_artifact_calls` 发布，不丢弃既有 HTML 页面。
- **动态演示模式（`dynamic_html` / `dazzle`）**：当用户明确要求制作“动态 PPT / 动态演示 / 带动效的 HTML 幻灯片”时，在同一 `DECK_DIR` 完成材料整理（`task_pack.json` 写入 `choices.output="dynamic_html"`、`ppt_mode="dazzle"`，生成 `info_pack.json`）并通过 `get_skill(skill_name="sn-ppt-design-story")` 生成唯一 `outline.md` 后，调用 `get_skill(skill_name="sn-ppt-dazzle")` 完成单文件动态 `deck.html` 制作与逐页渲染验收。

## 客户端大纲确认

当用户未明确要求跳过确认、且客户端需要交互确认大纲时，先展示当前 `outline.md` 的可点击链接和叙事概括，并调用 `request_user_decision`（收到 `approve` 后继续写页；用户原话已明确“直接完成/无需确认大纲”时直接 `commit-plan --approve-current`）：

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
