---
name: sn-ppt-dsl
description: 为 SenseNova PPT 任务生成或修改本地可编辑 PPTX；常规页用语义配方展开 XML，重点页保留自由坐标，复用重叠、遮挡、溢出校验。用于 Entry 和 Story 已完成后的 PPTX 出口，以及恢复已有 XML 页面任务。
metadata:
  user_visible: false
  allow_override: false
  project: SenseNova-Skills-local
  category: scene
---

# 本地原生 PPT：视觉设计与语义页包

常规页用语义内容与配方生成 SML，重点页继续使用自由坐标 SML；共用原生编译、数据验证和成品检查。所有生成、检查与导出均在本地完成，不使用飞书、Kimi 网页服务或额外文字模型接口。

将本文件所在目录记为绝对 `SKILL_ROOT`，Entry 传入的现有任务目录记为绝对 `DECK_DIR`。所有脚本使用绝对路径。新请求缺少 `task_pack.json`、`info_pack.json` 或 `outline.md` 时先调用同级 `sn-ppt-design-entry` 与 `sn-ppt-design-story`；已有完整 XML 项目可以直接修改、检查和重建。不得另建第二份大纲或任务目录。

下文的 `python` 是宿主所声明的技能解释器。优先原样执行工作流回执给出的 `produce_command` / `finish_command`；Windows 下当宿主 PATH 已指向技能运行时 Python 时可直接用 `python "<脚本绝对路径>"`，否则替换为运行时提供的实际绝对路径字面量（如 `& 'C:\实际运行时\python.exe' '脚本绝对路径' ...`），不要使用动态 `$env:` 可执行命令。依赖在运行前准备；缺少依赖时报告具体项，不在制作过程中更改宿主环境。

## 开始前

1. 读取任务包、材料索引、唯一 `outline.md` 与已有素材；保留已确定的页数、顺序、标题和核心结论。大纲要能查到整套主线、每页信息增量及支持依据。沿用已有合格大纲，不为改变章节格式重写。
2. 按 [设计库流程](references/design.md#用设计库确定整册方向) 应用用户指定的自有模板与品牌，或由当前 Agent 调用 `design_library.py query`、落地并查看候选预览。借助主参考提炼原则，先按本题定义画面表达、统一风格和素材槽位，再填写语义内容。
3. 默认作者文件是完整的 `content.json`。自有条目支持原生填槽且容量适配时用模板配方；其他常规页用适合本题的配方。外部参考用于独立构图，需要时用 [原生自由SML](references/xml-local.md) 落实，并在该页说明实际用法和原因。
4. 当前 Agent 一次组织全册语义内容并批量提交，复杂自由页单独制作。编译前按工作流用宿主 `sub_agent` 做独立只读内容复核，修正后需要时再复核；页面写作保持批量执行。使用宿主模型的文字／视觉能力，不新配文字模型接口。

## 视觉与素材计划

新建任务优先按 [批量工作流](references/workflow-v1.md) 执行 `prepare → commit-plan → review-input → produce`（`ready_to_publish: true` 时直接 `publish_artifact` 交付，仅当 `inspect_images_calls` 非空时才看图并调 `finish`）。这些命令复用本技能的绑定、配方和审阅门槛，并记录确定性步骤耗时；采用它们后**严禁**再手动调用下文的哈希、冻结、`build`、`preview`、`review-plan`。选型由每页固定的 page-job 约束，通用图表和表格继承所选设计族的字体与色板。Story 仍先完成唯一大纲，素材仍需真实获取和查看；常规语义配方页由确定性几何与 PDF 文字门禁自动验通直出。

在唯一任务目录保存简短 `visual-plan.json`。它记录主参考设计族、实际查看的条目 ID、页面采用方式和素材作业。看过外部参考后先写简短的 `design_brief`，交代所学原则、本题核心关系、自己的构图及色彩编码和装饰作用，以及实际改造。直接使用自有模板时，说明模板如何适配本题。大纲、正文、数据、讲稿及图片来源沿用各自源文件。计划字段示意如下。

```json
{"style_id":"<主参考设计族 ID>","reference_ids":["<实际查看的条目 ID>"],"design_brief":"<所学原则、本题关系、新构图与色彩编码、装饰作用和实际改造>","page_visuals":[
  {"page":1,"role":"opening","visual_kind":"scene_illustration","design_entry_id":"<采用的条目 ID>","design_usage":"reference_adaptation","asset_job":{"method":"generate","status":"requested"},"ratio":"4:5","crop":"cover","focus":"center"},
  {"page":2,"role":"evidence","visual_kind":"native_chart"}
]}
```

- `style_id` 用主参考设计族。来自库的页面记录具体 `design_entry_id` 和 `design_usage`（`native_template`、`native_recipe` 或 `reference_adaptation`）。少量辅助参考可提供适合的设计原则，实际字阶、分区和节奏统一为本题方案。直接使用用户自有模板或在索引不可用时使用现有配方，登记实际方式。
- 根据图片用途选择 `provided`、`search` 或 `generate`。完成实际调用并查看图片后才将 `asset_job.status` 改为 `ready`，登记任务内 `path`；来源详情只写 `assets/sources.json`。失败写具体状态并选择有依据的替代表达，不把未取得的图片记为就绪。
- 真实产品、场景证据和用户资料优先原图或核实后的搜图；氛围、概念和插画可生图。标题、数据、标签保留原生对象。图片的比例、裁切和主体安全区随版式确定。
- 尊重 `params.image_source=provided|none` 与用户锁定模板。无相片的数据任务把原生图表、预警矩阵、对照或决策分流作为主视觉。丰富模式应落实鲜明的画面焦点和构图变化，不连续退化为同样的文字卡片。
- 版式和内容适配时一次写完页包。标准语义配方页通过 `workflow.py produce` 返回 `ready_to_publish: true` 后直接发布，不额外逐页看预览图；仅自由构图（`free`）、原生填槽（`template`）或 `inspect_images_calls` 非空的风险页按返回批次看图验收。

## 冻结当前大纲与任务约束

新任务在既有流程确认大纲后、写页前运行：

```bash
python "<SKILL_ROOT>/scripts/dsl.py" outline-hash "<DECK_DIR>"
python "<SKILL_ROOT>/scripts/dsl.py" freeze-outline "<DECK_DIR>" --outline-sha256 "<刚确认的大纲hash>" --contract-sha256 "<刚确认的任务hash>"
```

保留返回的 `revision` 作为本次派工的 `binding_revision`。已有绑定需要重新冻结时，同时传入此前的 `--binding-revision`；只使用刚核对的输入。大纲或固定要求改变后，先按原有确认规则处理，再重新派工。编译会拒绝过期大纲、任务要求或未提交的页源，不以页数相同认定同一内容。没有绑定记录的历史目录继续兼容原 XML 工作流；不能自动给旧页补签新大纲。

## 默认作者接口：全册 content.json

在 `DECK_DIR/content.json` 一次填写全部大纲页，给出稳定页ID、内容、讲稿与数据。已绑定页继承已批准的大纲短标题；完整主张放在可见的副题、结论或正文。按实际页役把批准的用户原题放到能容纳的槽位或自由页。新任务的 `task_contract.authoring_mode=semantic-pages-v1` 要求该页包及展开状态。详细容量、数据引用和可复制样例见 [配方接口](references/recipes-v1.md)，或运行 `recipes.py catalog`。

| recipe | 适用关系 | 内容字段（除page/id/recipe/title/notes） |
|---|---|---|
| template | 可直接执行的原生库模板 | template_id、slots；需要图片或图表时按该槽位规范填 media、data 或 data_ref |
| cover | 封面或单一主张 | 可选eyebrow、subtitle、media |
| feature | 图片主导的图文解释 | media、body；可选eyebrow、stat、takeaway |
| statement | 突出一句结论或观点 | 可选eyebrow、subtitle |
| evidence | 论点与依据 | items：1–4个{heading,body}，可选takeaway |
| comparison | 同基准的两项比较 | columns：2个{heading,body}，可选takeaway |
| chart | 原生柱／条／折线 | chart_type；data或data_ref；可选source、takeaway、stat、show_values |
| table | 原生表格 | headers、rows：2–5列，按实际行高适配；可选column_weights、highlight_rows、source、takeaway |
| process | 有依据的先后步骤 | steps：2–4个{heading,body}，可选takeaway |
| rules | 平行的条件与对应动作 | rules：2–4个{when,then}，可选baseline；不暗示各行互斥或依次发生 |
| gate | 多个条件汇入同一动作 | conditions：2–4个短条件；mode=all或any；action、detail；可选takeaway |

以下示意 `pages` 内的字段。根对象含 `version`、`theme`、`pages`，可选 `design`。其中 `theme` 使用 `recipes.py catalog` 支持的常规配方配置；库设计族记录在 `visual-plan.json`。普通配方选择 `editorial` 布局族时，用顶层 `design` 将本次选定的标题/正文字体、数字字体、粗细、配色、`flat|panels` 构图和可选强调渐变落实到原生对象，详见[任务设计参数](references/recipes-v1.md#将选定参考落实到整册)。仅写视觉计划不会改变实际输出。模板与自由稿使用同一设计计划统一字阶、色彩语义与基线；避免在同一套稿里混用未调整的默认风格。实际 `pages` 覆盖本题全部页，使用本题内容、数据和已就绪的图片。`notes` 数组的每项是可直接讲述的一个原生段落。

```json
[
  {"page":1,"id":"opening","recipe":"cover","subtitle":"本次汇报目的","media":{"path":"assets/hero.png","role":"scene_illustration","crop":"cover","focal_point":"center","caption":"场景示意"},"notes":["今天先核对本次材料中的关键变化。","随后明确需要复核的事项和行动条件。"]},
  {"page":2,"id":"evidence","recipe":"evidence","items":[{"heading":"第一项依据","body":"来自本题材料的具体事实"},{"heading":"第二项依据","body":"解释它为何支持本页结论"}],"notes":["我们先看材料中这两项可以核对的事实。","这些事实支持本页判断；后续动作还需满足本题给出的具体条件。"]}
]
```

使用 `recipe:"template"` 时，将设计库的 `capability.template_id` 填入页包的 `template_id`，并在当前 `recipes.py catalog` 的 `native_templates` 核对该值和槽位。库条目 ID 用于查找和落地参考。各版式字段和容量以实际目录、槽位规范及[配方接口](references/recipes-v1.md)为准。图文配方的 `media` 使用任务内素材路径。图表内嵌数据格式为 `{"categories":["类别"],"series":[{"name":"系列","values":[1]}]}`，正式数值来自任务材料，优先用 `data_ref` 绑定已准备数据。

```bash
python "<SKILL_ROOT>/scripts/recipes.py" produce "<DECK_DIR>" --input content.json --binding-revision "<本次派工revision>" --preview
```

`produce`顺序完成展开、批量绑定、构建与实际预览；任一步失败即停止并返回阶段。构建已包含完整检查，常规配方无需先分别运行十次check。通过受控 `workflow.py produce` 调用且返回 `ready_to_publish: true`（`inspect_images_calls: []`）时，直接执行 `publish_artifact_calls` 并结束回复，无需查看预览图；失败时修对应内容，不能将未展开的旧页作为本次成品。`expand`仍可单独使用以调试页源。

## 自由页只处理配方未承载的表达

字段超出容量、数据域或表达能力时，保留必要内容并换合适配方，或在同一页包声明`{"page":3,"id":"custom-evidence","recipe":"free","reason":"本页需要保留附件原图的特殊构图"}`。理由应对应本页实际约束，不为省略内容强套配方。用户锁定模板和内容优先。

自由页先写 `DECK_DIR/drafts/slide_NN.xml`。标有 `compact-v1` 的任务每页使用一个 `id="slide-NN-page-title"` 的原生标题形状，`NN` 为本页页码，例如 `slide-05-page-title`。形状文字沿用批准标题，然后在同一派工修订提交。

```bash
python "<SKILL_ROOT>/scripts/dsl.py" bind-page "<DECK_DIR>" --pages N --page-source "<DECK_DIR>/drafts/slide_NN.xml" --binding-revision "<本次派工revision>"
```

修改配方内容或数据后重新展开，修改自由页后重新提交；随后复用下述 `check → build → preview → review`。数据变化时复核关联判断、总结和讲稿；显式绑定数值由配方同步，语义是否成立仍需核证，人工讲稿按用户允许范围处理。

自由页须先有当前修订的已提交XML，再对全册运行produce。原配方页晋升自由页时亦如此。`recipe-state.json`是只读派生记录，不能手改；配方的唯一可写源是`content.json`与引用数据。

## 逐页生产

用于编译的页面源固定为 `DECK_DIR/slides/slide_01.xml`、`slide_02.xml` 等。每个文件只有一个 `<slide>`；配方页由展开器写入，自由页由提交命令写入。图片放入 `DECK_DIR/assets/`，XML 用相对本页文件的路径，例如 `../assets/photo.png`。对每张实际引用的图片，在 `assets/sources.json` 登记文件、用途角色与真实来源。颜色、字体和网格全册统一；每页保留演讲者备注。整理原生生图和附件图片时，在登记素材的同一条 Bash 命令中运行 `python "<SKILL_ROOT>/scripts/review_image.py" "<DECK_DIR>"`。把返回的 `inspect` 路径用于看素材，XML 始终引用原图。备用下载和生图脚本会直接返回这两个路径。

全册字阶、信息分组与阅读顺序按设计计划一致。自由页需要自行填写坐标；配方页由程序安排。允许有意叠放，正文遮挡、裁切和越界必须修复，不以缩字、删证据或整页截图代替。

未经验证的自由构图可先检查其代表页，成功后批量制作相近结构；已验配方以本次produce的容量、原生构建和实际预览检验内容适配。每页继续承担大纲安排的任务。

```bash
python "<SKILL_ROOT>/scripts/dsl.py" check "<DECK_DIR>" --pages 1
python "<SKILL_ROOT>/scripts/dsl.py" check "<DECK_DIR>" --pages 3 4 6
```

每页独立返回结果。只修失败页，根据其错误和报告中的 `hint`、`related_objects`、`measurement` 定位，修后检查相应页码。需修改公共生成代码时，一并复查它实际改写的页。清零后再复用该结构。警告逐条判断，不把告警总数当美学评分。对确有意图的叠放应通过重新组织元素消除歧义，或报告当前检查器的限制；不得删除校验代码、忽略退出码或绕过导出入口。

## 构建与成品检查

默认用上面的produce一次完成确定性步骤。下面两个独立命令用于调试或仅自由页修改后的重建；produce成功后不重复构建与预览。

```bash
python "<SKILL_ROOT>/scripts/dsl.py" build "<DECK_DIR>"
python "<SKILL_ROOT>/scripts/dsl.py" preview "<DECK_DIR>/presentation.pptx"
```

`build` 会重新检查整套 XML，验证本地导出支持的属性和素材，生成后检查实际 PPTX 页数、原生文字与对象，并核对原生图表的源数据、导出缓存与内嵌工作簿。成功后原子替换 `presentation.pptx` 并使旧视觉记录失效；失败保留之前的成品。

`preview` 用宿主配置的渲染器打开并渲染实际 PPTX，逐页核对中文、英文、拼音、数字和单位的保真；缺失详情写入 `qa/rendered-text.json`。它输出 PDF、逐页 PNG、审阅用单页 JPG、总览和 `manifest.json`，其中记录实际渲染器与版本。PPTX 重建后使用新版本目录，保留历史图片。若渲染依赖不可用，保留 PPTX，状态记为 `partial` 并报告缺项。

**仅当未使用 `workflow.py produce` 自动门禁（如独立手工调试自由页/历史纯 XML 任务），或 `workflow.py produce` 返回非空 `inspect_images_calls`（含 `free`/`template`/风险页）时**，才执行以下人工/视觉审阅流程（若 `workflow.py produce` 已返回 `ready_to_publish: true`，严禁再跑 `review-plan` 或对 `preview/`、`qa/previews/` 调用 `inspect_images`，也严禁在 `publish_artifact` 成功后继续看图或重建）：

1. 运行 `dsl.py review-plan "<DECK_DIR>"`。返回当前 `pptx_sha256`、每批不超过4页的 `inspect_paths` 和逐页空观察表。
2. 由当前写稿 Agent 对每批待审单页 JPG 调用 `inspect_images(..., strategy="native")`。按实际收到的图片核对文字、图表、换行和承接；总览用于浏览，不替代单页检查。
3. 将 `{ "pptx_sha256": "当前hash", "observations": [...] }` 写入 `observations.json`。每页保留计划中的 `page/evidence_image`，填写实际 `status=pass|fix` 和具体 `finding`，不得预填通过。
4. 一次运行 `dsl.py review-file "<DECK_DIR>" --input "<DECK_DIR>/observations.json"`。输入全部有效才登记。自动审阅模式还核验单页图是否确实进入当前会话的成功模型调用；缺图时先补看对应图片。

所有记录绑定当前 PPTX 与图片哈希。人工命令行使用会明确记录 manual 来源；生产自动审阅沿用宿主模式，不切换模式规避缺失证据。详细规则见 [成品验收](references/qa.md)。

不自动启动浏览器、在线编辑器或工作台。直接用宿主文件/图像查看能力检查需要人工抽检的风险页或自由页。

需要视觉抽检的风险页/自由页发现明确遮挡或越界时，先登记 `fix` 和具体观察，再修改对应内容源：配方页改 `content.json`，自由页改草稿并提交。重新 `produce` 后仅查看新版受影响页并登记；每页最多两轮返修，失败保留上一份成品。预算耗尽且缺陷仍在，交付现有 PPTX 并列出具体页和问题。旧成品的审阅只属于该版本；`dsl.py page-source presentation.pptx --pages N` 可查当时的只读页源。

## 修改、恢复与交付

- 用户提出一项新的修改请求时，在当前唯一任务目录、写稿前运行 `dsl.py edit-start "<DECK_DIR>"`。先由入口按用户要求判定本次是编辑操作；命令核验宿主的原始用户请求及会话/turn 身份，重复调用复用同一事务。它保留全部旧问题、观察和返修历史。本次编辑首次正式预览前的写稿构建不扣自动返修预算；该预览后的自动修复或显式 `repair-start` 仍以每页两轮为限。无改动构建不消耗用户初次编辑。状态查询、同一请求内的失败重试、编译器更新、重冻大纲均不启动新事务。宿主未提供当前请求轨迹时不能凭自行编造的标识开启事务。
- 先识别页面源：配方页编辑内容绑定或数据后展开，自由页修改草稿后带当前派工修订提交；无绑定的历史任务可直接修改XML。局部编辑复用已有素材，无需再次检索、生图或重写大纲。
- 自由页的讲稿以其 SML `<note>` 为源；配方页讲稿以 `content.json.notes` 为源。修改讲稿时读回对应源段落，并在导出的 PPTX 备注中核对实际新句。不要只删除不匹配的重复 `notes` 字段而留下 SML 中待修的旧讲稿。标题、页序或主张需要修改时，同步改唯一大纲并重新冻结，再提交本次内容，不能为了保持旧绑定而保留错误标题。
- 改动后重新检查对应页面，再重建整份 PPTX。保留无关页内容。最终预览必须对应最新 PPTX；旧图片不能作为新版本的验收依据。
- 交付 `presentation.pptx`（在 `static_html` / `html_and_pptx` 契约下同步交付经核验的自包含整册 `present.html`），同时提供源目录、PDF/预览（存在时）。附带一句验证范围；不要声称 XML 校验等于 PowerPoint/WPS 全平台验收。
- 交付时沿用当前 PPTX 的审阅结果。生成和逐页保真检查通过、`dsl.py verify` 返回 `visual_review=passed` 且没有待修页时，还须核对 `current_source`：新绑定／配方任务必须为 `current`；历史独立文件为 `legacy` 时仍检查未导出改动。满足后记 `complete` 并调用 `publish_artifact`。`stale`、`unverified` 或仍有待审／待修页时记 `partial`，说明具体范围并交付现有 PPTX。旧PPTX的视觉通过只属于该版本。
- 历史静态 HTML 项目（含 `slides/slide_NN.html` 或 `present.html` 且无 XML 源）沿用原目录运行 `workflow.py legacy-html "<DECK_DIR>"` 原地续作并输出 `present.html`（及所需的同版 `presentation.pptx`）；其余仅含整页位图的历史任务复用材料、大纲和局部素材，在原任务目录建立 XML 后继续。

## 运行环境

桌面端使用宿主 Python、Node.js 和随包安装的锁定依赖。字体位于 `assets/fonts/`，默认使用 Noto Sans CJK SC。`dsl.py preview` 默认用 LibreOffice。Windows 宿主可设置 `BOX_AGENT_PPTX_RENDERER=powerpoint`，并用 `BOX_AGENT_OFFICE_PYTHON` 指向已安装 pywin32 的 Python。两个后端都从所生成的 PDF 核对实际文字，然后用 Poppler `pdftoppm` 生成审阅图。可用 `BOX_AGENT_PDFTOPPM` 指向该程序。PPTX 不嵌入字体。在其他电脑上编辑时可安装同一字体，或改用目标电脑已有字体后重新看图。
