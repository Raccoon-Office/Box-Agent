# 批量生产工作流

使用当前宿主的文字、视觉和原生素材工具。程序负责元数据、选型约束、绑定、编译及审阅提交；Story 负责唯一 `outline.md`，标准语义配方页由确定性几何与 PDF 文字门禁自动验通直出（仅自由页/风险页按需看图）。

## 1. 准备一次

写 `request.json`，字段如下。材料路径相对于实际 workspace。深度和锁题来自用户要求，完整材料任务可用 draft；standard/deep 按 Entry 规则完成研究。可选 `"output"` 支持 `"xml_pptx"`（默认）、`"static_html"`（交付自包含整册 `present.html`）或 `"html_and_pptx"`（同版同步交付 `present.html`、PPTX 与 PDF）。

```json
{"topic":"report","pages":10,"audience":"汇报受众","depth":"draft","richness":"rich","output":"xml_pptx","image_source":"auto","sources":["facts.csv","context.md"],"locked_titles":{}}
```

```text
python <DSL>/scripts/workflow.py prepare --spec request.json
```

宿主自动模式会捕获本次完整原请求，无需模型再复制 query；独立手工 CLI 使用时加 query。topic 仅用于目录名，程序自动规范化。锁定原题写成 `"locked_titles":{"1":"用户要求完整保留的封面原题"}`；不要在锁定原题里手加换行，排版由模板处理。

返回唯一任务目录、原样复制的材料，以及按本题语义匹配度排序的 11 套完整 `ready_families`（若输入含 `.pptx` 参考模板，还返回 `user_template_analysis.matched_family_id` 与已渲染好的 `template_preview_images`）。优先选用排名前列、最契合本题场景的设计族（如 `ocean-gold` 深海流金、`emerald-bronze` 森屿古铜、`obsidian-cyan` 曜石电青、`blue-yellow` 蓝黄工程、`blue-purple` 星际蓝紫、`cobalt-poster` 钴蓝海报、`lime-ledger` 炭黑青柠、`thermal-study` 冷青琥珀、`ledger-study` 墨铜经营等），查看封面与 1–2 张正文预览即可，无需用 `bash`/`read_file` 遍历模板库源码目录。新任务只调用一次 prepare，全部后续命令使用它返回的 DECK_DIR。

## 2. Story 与逐页视觉节奏一次提交

按 Story 规则完成唯一 `outline.md`，核对受众、核心观点、证据增量、每页推进、行动状态和最后落点。写 `visual-plan.json`（可选加 `design_overrides` 微调主题参数）：

```json
{"style_id":"ocean-gold","reference_ids":["ocean-gold.hero-cover","ocean-gold.chart-ledger"],"design_brief":"深海靛蓝与琥珀金主次对比；采用咨询报告级紧凑高密度版式，每页兼具量化导语、多层拆解卡片/侧栏与明确行动结论，穿插 1–2 页暗色高对比节点","page_visuals":[{"page":1,"recipe":"cover"},{"page":2,"recipe":"chart"},{"page":3,"recipe":"table"}]}
```

`page_visuals` 必须覆盖全部大纲页。**构建咨询报告级高密度整册节奏**：
- 优先采用整册页眉、字阶与页码胶囊完全统一的**高密度语义配方**（`cover` 配底部 `kpis` 指标栏、`chart` 配右侧深色 `stat`+`breakdown`+`insights` 拆解栏、`svg_chart` 高级瀑布/漏斗/四象限图、`table` 配顶部 `summary_stats` 与右侧 `insights`、`evidence` 多层要点卡配可选右侧 `summary_panel`、`comparison` 双/三栏多维对照、`process` 串联步骤卡、`rules`/`gate` 精细化门控卡、`feature` 场景图文页）；原生 `template` 仅在类别数与各槽字符上限完全匹配时选用 0–2 页。
- 在 10 页中安排 1–2 处**暗色高对比呼吸点**（使用带 2–4 张 `pillars` 支撑卡的 `statement` 章节/结论页，或在重点页 `content.json` 加 `"tone":"dark"`），严禁出现只有一句口号的空白过渡页，避免连续 3 页重复同一版式。

选页型与填内容时贯彻 **Slide-Standalone（单页自足）原则**：将原材料中的真实分项数值、对比维度、触发条件、例外边界与日期结构化呈现到页面可见区（`subtitle` 量化导语、`metric` 核心指标、`bullets` 2–4 条分层事实、`breakdown`/`insights` 侧栏拆解、`takeaway` 底部判断、`source` 数据口径），切勿把关键依据全部藏进讲稿而让画面空洞；同时严守事实红线，不虚构源材料之外的数字、日期或岗位职责。

```text
python <DSL>/scripts/workflow.py commit-plan <DECK_DIR> --approve-current
```

该命令一次捕获当前大纲与任务指纹、冻结修订，返回选中模板的全部槽位容量、中文建议字数和通用高密度字段提示，并写 `qa/page-jobs.json`、`content-skeleton.json`。需要调整已提交计划时使用 `--approve-current --revise`，程序沿用上次持有的修订；也支持显式 `--previous-revision`。骨架不会覆盖现有 content。按返回约束和原材料一次填完高密度 `content.json`；保留骨架中的 id、recipe、template_id、theme/design。标题省略即可继承批准原题。普通标题宜 6–15 字。讲稿通常每页 1–2 个聚焦段落，解释证据推导与上下页承接，用户有额外要求时遵守。

## 3. 素材就绪后写页

模板中 `required:false` 的辅助文字可省略、留空或传 null，程序移除对应文字框；必要数字、单位、动作和来源仍按各自合同填写。

原生生图完成后，将实际请求文本保存为文件，再一次登记来源、复制原图并生成看图副本：

```text
python <DSL>/scripts/workflow.py image <DECK_DIR> --file <实际返回图片> --name hero.png --prompt-file <实际请求文本文件>
```

返回 `media_path` 和 `inspect`。按实际工具结果登记，原图仍用于 PPTX，查看副本核对主体和裁切。原生工具已有完整来源回执时保留该回执；不要先手写另一份冲突记录。这个命令只用于实际生图结果；用户原图和搜图按其真实来源登记。模型名称未披露时记录工具名和 `model_disclosed:false`。

## 4. 编译前独立反问

填完全部内容和真实素材路径后调用；程序先检查标题、字段容量、图片和原生源，全部通过才形成独立审稿输入：

```text
python <DSL>/scripts/workflow.py review-input <DECK_DIR>
```

按返回的 `sub_agent_call` 调用宿主 `sub_agent`，只给 `read_file` 和固定文件（超长材料由程序自动按原件哈希切分为 `semantic-review-source-*.json` 多文件批次，超大规模或扫描件可按提示写入绑定 `qa/input-hashes.json` 的 `qa/evidence-digest.json`），使用批量读取的一次模型判断，不派生逐页写作任务。这一步检查原材料（含 PDF/DOCX/XLSX/PPTX 提取正文与图片说明）、大纲、实际页面字段和全部讲稿：数量/绝对值、阈值对象、条件与行动、因果、日期状态、页面增量和图示顺序。复用当前宿主模型路由。

收到 fix 时一次修完指出的硬性事实/逻辑问题（大纲或页型改变则同步 visual-plan 并重新 commit-plan），然后重新运行 `review-input` 验证修正结果：**独立内容复核最多允许 2 轮发现 + 1 次终验封顶**——pass 后直接执行返回的 `produce_command`；若封顶后仍有未解决的硬性事实问题或存在未复核的新改动，程序会停止自动发布（`ready_to_publish: false`、`publish_artifact_calls: []`）并返回 `user_decision_call` 交由人工决定，绝不将 `fix` 伪造为 `pass` 或静默发布已知错误。程序从当前宿主的真实子任务回执自动提取、绑定并保存报告；仅 JSON 排版变化会复用同一内容审稿指纹。

## 5. 一次生成与按风险门禁交付

```text
python <DSL>/scripts/workflow.py produce <DECK_DIR>
```

程序校验材料指纹、设计计划、每页实际 recipe/template_id、当前大纲修订及字体色板，调用现有 produce 完成展开、构建、PowerPoint/宿主回渲及 PDF 缺字/边界核验。不要再次运行 build、preview、outline-hash 或 review-plan。一次预检会汇总各页字段错误；修实际内容源后重试同一命令。

- **标准配方页自动放行（快速直出，严禁自发看图与返工）**：当 `produce` 返回 `"ready_to_publish": true` 且 `"inspect_images_calls": []` 时，说明全册配方页已通过确定性几何与 PDF 文字完整性核验，**严禁再对 `preview/` 或 `qa/previews/` 调用 `inspect_images`，严禁运行 `dsl.py review-plan` 或 `workflow.py finish`**——必须立即在同一响应中发出返回的全部 `publish_artifact_calls` 发布 PPTX 和 PDF，随后直接简短回复结束本轮。
- **风险页/自由页按需看图**：仅当包含 `free`/`template` 页或风险页（`inspect_images_calls` 非空）时，按返回的 `inspect_images_calls` 原样调用宿主工具，填写 `observations.json` 后执行返回的 `finish_command`：

```text
python <DSL>/scripts/workflow.py finish <DECK_DIR> --input observations.json
```

程序沿用自动模式的真实送图轨迹门槛，提交观察并核验当前源。`ready_to_publish:true` 后在同一响应中发出全部 `publish_artifact_calls`，发布 PPTX 和 PDF，使用宿主返回的链接简短交付。**真实发布回执即最终完成节点：一旦 `publish_artifact` 成功，严禁在同一轮继续查看预览目录、重绘封面图、修改 `content.json` 或重复 `produce`。**

`qa/workflow.json` 记录确定性阶段耗时；宿主设定目标时，每次命令返回从用户输入开始计算的 elapsed/remaining。十页汇报优先完成 **1 张** 承担封面主视觉的生图即可，用原生可编辑图形和图表表达其余关系；保留编译前叙事核对（最多 2 轮）与确定性门禁核验，一旦 `ready_to_publish:true` 立即发布收尾，杜绝审美微调返工循环。

## 6. 继续编辑与旧静态项目续作

已有 SML 项目先运行 `workflow.py edit-start <DECK_DIR>`，沿用原任务目录、图片和参考，不再 prepare。只改本次要求的正文/讲稿/数据；需要改标题、主张或页型时同步唯一大纲和视觉计划，再 `commit-plan --approve-current --revise`。随后 review-input → 子任务复核 → produce。程序复用未改页的真实视觉证据，只返回待复核图片。看到需修页时先用短观察表登记 fix 和其余页的 pass，再改源，便于保留无关页验收。已核验的 SML 项目如需单独补导出整册静态播放器，可运行 `workflow.py export-html <DECK_DIR>`。

既有静态 HTML 项目（`ppt_mode="standard"` 或含 `slides/slide_NN.html` / `present.html` 且无 XML 源）直接编辑受影响的 `slides/slide_NN.html`、`base.css` 或 `speech.md`，再运行 `workflow.py legacy-html <DECK_DIR>`（需要同时导出同版可编辑 PPTX 时传 `--export-pptx`；若 `task_pack.json` 已声明 `html_and_pptx` 或 `static_postprocess:["pptx"]` 会自动启用），原位生成经校验的 `present.html`（及同版 `presentation.pptx`）并按返回的 `publish_artifact_calls` 发布。
