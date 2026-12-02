# PPT 语义配方 v1

在已有任务目录内一次编写全册 `content.json`，把大纲确定的标题、论点、数据与讲者备注填入配方。`catalog` 的 `example` 可直接复制并改为本任务内容。展开生成 `slides/slide_*.xml`，随后继续走现有 SML 检查、构建、预览与成品审阅。封面与实例页可在配方内使用已登记的图片。复杂关系图、特定品牌模板与自由构图页可先提交自由 SML，再逐页注明原因。

```bash
python "<SKILL_ROOT>/scripts/recipes.py" catalog
python "<SKILL_ROOT>/scripts/recipes.py" produce "<DECK_DIR>" --input content.json --binding-revision "<DISPATCH_REVISION>" --preview
```

`produce` 依次展开、构建和预览。省略 `--preview` 时在构建后返回。成功时输出 `expand`、`build` 和 `preview` 结果。失败时停止，标准错误会标明 `stage`。如已构建 PPTX，还会返回 `built_path`。构建和预览优先使用有效的 `BOX_AGENT_PYTHON` 绝对路径。返回的 `runtime_python` 可用于后续 DSL 命令。按成品审阅流程检查生成的页图。

也可单独运行以下命令排查问题，或检查待提交的自由页。

```bash
python "<SKILL_ROOT>/scripts/recipes.py" expand "<DECK_DIR>" --input content.json --binding-revision "<DISPATCH_REVISION>"
python "<SKILL_ROOT>/scripts/dsl.py" check "<DECK_DIR>" --pages 1
python "<SKILL_ROOT>/scripts/dsl.py" build "<DECK_DIR>"
```

`task_pack.json` 标有 `task_contract.authoring_mode: "semantic-pages-v1"` 的新任务使用派工收到的大纲修订号，`content.json` 必须覆盖已批准的全部页。发布前运行 `produce` 或 `expand` 生成当前修订的 `recipe-state.json`。自由页先通过 `dsl.py bind-page` 提交，然后可用 `dsl.py check ... --pages N` 单页检查。绑定任务的配方页省略 `title` 时继承批准的大纲标题 `## 第 N 页：标题`，显式填写时须与之匹配。没有绑定记录的历史目录省略 `--binding-revision` 并逐页填写 `title`。`--input` 接受任务目录内 `content.json` 的文件名或绝对路径。

标有 `task_contract.title_policy: "compact-v1"` 的大纲在 `outline-hash` 和冻结时检查全部标题。普通标题优先 4–12 个中文字，超过 18 个等宽字时改写大纲，把完整主张放入「核心信息」及现有 `subtitle`、`takeaway` 或正文。用户明确锁定的原题按批准的原文排版，配方槽位放不下时使用能容纳原题的宽标题布局或自由页。此模式的自由页使用一个 `id="slide-NN-page-title"` 的原生标题形状，例如第 5 页为 `slide-05-page-title`，文字与批准标题一致，可按语义分段。已有无此标记的任务沿用原标题规则。

## 内容结构

```json
{
  "version": 1,
  "theme": "editorial",
  "pages": [
    {
      "page": 1,
      "id": "quarterly-brief",
      "recipe": "cover",
      "title": "地区项目交付计划",
      "subtitle": "审核进度与下一步安排",
      "media": {
        "path": "assets/assembly.png",
        "role": "scene_illustration",
        "focal_point": "center",
        "caption": "装配场景示意"
      },
      "notes": "先说明本次会议覆盖的地区和项目。"
    },
    {
      "page": 2,
      "id": "regional-net",
      "recipe": "chart",
      "title": "各地区签约净额出现分化",
      "chart_type": "column",
      "data_ref": {"path": "data/net.csv", "name": "净额", "filter": {"口径": "已核验"}},
      "stat": {"value": "{{value:净额|华南}}", "label": "华南签约净额（万元）"},
      "notes": ["净额包含合同修正。", "华南为 {{value:净额|华南}} 万元。"],
      "source": "来源为季度签约台账。"
    },
    {"page": 3, "id": "customer-evidence", "recipe": "free", "reason": "附件原图需要按比例排版"}
  ]
}
```

主题 `editorial` 以暖白纸底、衬线标题和陶土色强调建立层级。照片引入现场，结论页给决定留出空间，数据页用原生图表、对齐的数字栏和紧凑表格承担论证。证据、对比与流程都采用平面构图。原有主题 `paper-teal` 与 `midnight-amber` 可继续使用。

### 将选定参考落实到整册

`editorial` 也是可定制的布局族。参考库选定设计方向后，可在 `content.json` 顶层加 `design`，把视觉计划中的字体、色彩语义和构图写进实际编译输入。仅在 `visual-plan.json` 写风格不会改变配方。按本次内容和受众选择参数，不必沿用下面的示例配色。

```json
"design": {
  "body_font": "Noto Sans SC",
  "display_font": "Noto Sans SC",
  "numeral_font": "Aptos",
  "title_bold": true,
  "composition": "panels",
  "palette": {
    "background": "rgb(249,250,252)",
    "surface": "rgb(236,241,247)",
    "ink": "rgb(25,40,57)",
    "accent": "rgb(29,104,122)",
    "series": ["rgb(103,119,135)", "rgb(29,104,122)", "rgb(169,107,53)", "rgb(101,87,142)"]
  },
  "accent_gradient": ["rgb(29,104,122)", "rgb(77,153,157)"]
}
```

`composition: "panels"` 将证据页改为按条目排列的容器、对比页改为两块独立区域、规则页改为条件与动作容器，并在页眉、封面及结论页使用短色带。`flat` 保持平面构图。`accent_gradient` 是可编辑原生渐变，仅用于强调色带。配色字段见 `catalog.design.palette_keys`；颜色为 `rgb(r,g,b)`，图表 `series` 填四种颜色。旧版/新版系列、预警、承诺、日程需要清楚的颜色语义，不应全用同一强调色。模板页与自由页保持其源样式，作者需按同一设计计划统一字体、颜色和标题基线。

三项并列证据采用三列，避免留下空白的第四格。设置基础配色后，未显式填写的暗色结论页、表头、辅助字色和网格随该配色派生，保持全册一致；已明确填写的颜色仍按原值使用。锁定的长封面标题超过常规封面容量时使用自由版式，完整保留原题并按语义分行。

按咨询报告 Slide-Standalone 标准组织页面信息层级：正文页以 `eyebrow` + `25pt` 紧凑标题 + `13pt` 量化导语行（`subtitle`）开篇，主体使用多层结构化字段（`metric`、`bullets`、`tag`、`breakdown`、`insights`、`summary_stats`、`pillars`），底部以 `takeaway` 与 `source` 收束；讲者备注用于串联叙事逻辑与口头过渡，不要为了“留白”而把本应上屏的关键数据拆解、对比项和执行边界删成空洞短句。

配方页必填 `page`、`id`、`recipe` 与 `notes`。批准大纲可提供 `title`。`page` 对应大纲页码，`id` 在修改与重排时跟随语义页面，使用字母开头的 ASCII 字母、数字、连字符或下划线。`notes` 接受一个字符串或字符串数组。数组各条目和字符串内空行分隔的内容分别写成原生讲者备注段落。关闭自动缩字，内容超出容量时可调整信息结构、拆页或改用自由 SML。

配方展开会检查整册可以独立核验的页和字段，再写入 XML 与记录。失败时 `errors` 列出错误的 `page`、`field` 和具体说明。显式标题不匹配时，该项也会提供 `expected`。可按整组报告修正后重试。

标题、封面副标题及证据、对比和流程正文以原生段落排版。断行遵守常见中文标点禁则，并把 `YYYY-MM-DD` 日期、数字与相连的常见中文单位保留在同一行。

| 配方 | 必填内容字段 | 可选高密度增强字段 |
|---|---|---|
| `cover` | 通用字段即可，适用于封面 | `eyebrow`、`subtitle`、`media`、`kpis`（1–4 个 `{"value","label","detail"}` 指标卡）、`tone` |
| `feature` | `media`、`body`，用图说明具体场景或案例 | `eyebrow`、`subtitle`、`bullets`（1–5 条要点）、`stat`、`takeaway`、`source`、`tone` |
| `statement` | 通用字段即可，适用于章节结论与行动共识 | `eyebrow`、`subtitle`、`pillars`（2–4 个 `{"heading","body","metric"}` 支撑卡，推荐必填）、`takeaway`、`source`、`tone` |
| `evidence` | `items`，1–4 个条目（必填 `heading`、`body`，支持可选 `metric`、`bullets`、`tag`） | `eyebrow`、`subtitle`、`summary_panel`（右侧深色综合判断栏 `{"heading","metric","body","bullets"}`）、`takeaway`、`source`、`tone` |
| `comparison` | `columns`，2–3 个对比栏（必填 `heading`、`body`，支持可选 `metric`、`bullets`、`tag`） | `eyebrow`、`subtitle`、`takeaway`、`source`、`tone` |
| `chart` | `chart_type`（原生 `column`/`bar`/`line` 配 `data_ref`/`data`；或矢量 `waterfall`/`funnel`/`quadrant`/`marimekko`/`sankey`/`percent_grid`/`gantt` 配 `svg_spec`） | `eyebrow`、`subtitle`、`axis`、`stat`（`{"value","label"}`）、`breakdown`（1–5 行 `{"label","value","delta"}`）、`insights`（1–4 条解读要点）、`show_values`、`source`、`takeaway`、`tone` |
| `table` | `headers`（2–6 列）与 `rows` | `eyebrow`、`subtitle`、`summary_stats`（顶部 1–4 个 `{"label","value","detail"}` 指标条）、`insights`（右侧 1–5 条拆解要点）、`column_weights`、`highlight_rows`、`takeaway`、`source`、`tone` |
| `process` | `steps`，2–5 个按顺序步骤（必填 `heading`、`body`，支持可选 `metric`、`bullets`、`tag`） | `eyebrow`、`subtitle`、`takeaway`、`source`、`tone` |
| `rules` | `rules`，2–4 个条件映射（必填 `when`、`then`，支持可选 `impact`、`owner`） | `eyebrow`、`subtitle`、`baseline`、`takeaway`、`source`、`tone` |
| `gate` | `conditions`（2–4 条）、`mode`（`all`/`any`）、`action`、`detail` | `eyebrow`、`subtitle`、`bullets`（动作框内 1–5 条执行细则）、`takeaway`、`source`、`tone` |
| `free` | `page`、`id`、`recipe`。新任务另填非空 `reason`，对应 XML 页须已绑定 | 历史任务可选 `reason`，也可填写与现有 SML 备注一致的 `notes` |

表格按列宽、段落行数和字号测算逐行高度。标题、来源或页尾结论也占用画布空间。`editorial` 用较大的字与行距展示至多四行的对照表，五行以上使用紧凑字阶，数字列右对齐。短单元格通常可排超过六行。需要为说明列留空间时，可用 `"column_weights":[2,2,5]`，各权重为 1–20 的整数，数量与列数一致。展开超出高度会给出所需和可用尺寸，便于调整列宽或拆页。

`highlight_rows` 按数据行编号，从 1 开始。明确填入业务上要强调的行，例如 `"highlight_rows":[1]`。单元格仍在同一个原生表格中。

`rules` 中的箭头只连接同一行的条件和动作。可在 `baseline` 写一条适用于全页的约束。例如，`{"when":"超过现有承诺","then":"提交额外审批"}`。按时间顺序发生的步骤用 `process`。

多个条件共同指向同一动作时用 `gate`。`all` 显示「全部满足」，`any` 显示「任一触发」；条件通过原生连线汇入一个动作框，动作只出现一次。例如：`{"recipe":"gate","conditions":["削峰量低于 0 kW","温度偏离超过 2.0 °C"],"mode":"any","action":"终止试行","detail":"切到本工况已通过双门槛的保守方案。"}`，再填通用页码、ID、标题与备注。条件写清实际量名、比较方向和单位，长解释放在备注。规则、普通表格和这种汇合结构优先使用相应配方。

## 信息量与版式容量

分析正文先核对可见内容是否完成页面任务，再选择容量相符的布局。`statement` 用于有意安排的过渡或独立强调；
需要解释总量与结构差别的正文选可容纳证据分解的原生模板。规则页应把条件、实际例子和对应判断放在同一视区。
类别少、系列少的图表优先采用紧凑图加解释区，标明单位、基准和关键门槛；有多系列比较需求时保留足够图宽。
满宽图用于数据关系确实需要该空间的页面。每页一个主要任务可以用多个证据共同完成，避免把“一个主张”写成“一个数字”。
可见信息不足时先补原材料已有的比较、计算或实例；保留必要留白，逐页检查证据增量和阅读顺序。

## 图片与版式

`media` 对象的 `path` 为任务目录相对路径，图片放在 `assets/` 下，支持 JPG、PNG、WebP。`role` 使用 `fact_photo` 或 `scene_illustration`，与 `assets/sources.json` 中该文件的角色一致。生成的场景图登记为 `scene_illustration`。按现有素材规则记录用户原图、搜图或生成来源，生成图一并保留提示词文件。

`crop` 可省略，默认 `cover`。`focal_point` 指定保留画面的位置，支持 `center`（默认）、`top`、`bottom`、`left`、`right`。图有解释价值时可填写一到两行 `caption`。有标题、数据或操作步骤时，将文字填在相应配方字段中，以便在 PowerPoint 中编辑。图片以独立图片对象存在。

| 配方 | 图片槽位 | 选图构图 |
|---|---|---|
| `cover` | 右侧通高裁切 472×540，有图注时 472×488 | 约 7:8 的竖幅，重要主体靠中心 |
| `feature` | 左侧 483×386，图注和页尾结论并存时 483×355 | 约 5:4 的横幅，内容主体可清楚辨认 |

没有适用图片时可用文字封面、证据、图表或结论配方。含 `stat` 的实例页把最关键的数字放在 `value`，用 `label` 说明口径和单位。正文与数字栏共用右侧空间，按标题实际行数安排。

## 原生图表与数据绑定

- `chart_type` 支持 `column`、`bar`、`line`。类别 1–10 个，其中折线图至少 2 个，系列 1–4 个。类别和系列名分别唯一。每个系列覆盖全部类别。字符较长时优先选条形图，并在回渲中检查标签空间。
- 已有结构化数据时优先使用 `data_ref`。`path` 使用任务目录内的相对路径，例如 `data/net.csv`。JSON 文件的数据结构为 `{"categories":["华南","华北"],"series":[{"name":"净额","values":[105,-5]}]}`。内嵌 `data` 使用同样结构。单系列 JSON 可选填 `data_ref.name` 作为图中该系列的名称，使用别名时，数值绑定也使用此名称。源文件及全部数据值保留。
- CSV 使用 UTF-8，长表格式每行提供类别、值和可选系列。默认列名 `category`、`value`，可用 `data_ref.category`、`data_ref.value` 指定其他列。多系列用 `data_ref.series` 指定系列列，单系列可用 `name` 指定显示名。类别和系列按筛选后首次出现顺序保留。
- `filter` 中各列条件同时满足，列值填字符串或字符串数组，按原值匹配。`aggregate: "sum"` 显式按系列与类别相加。出现重复单元而没有聚合，或筛选后存在缺失单元，展开会报错。数据应为有限数，单位与百分比口径照原材料写在系列名、图注或备注中。
- 数值轴自动覆盖零和全部数值，包括负数与超过 100 的数。设置 `show_values: true` 可显示原生图内数字，整数数据使用整数格式，含小数的数据使用通用数值格式。自动轴为数值标签留出空间。可选 `axis` 使用 `{"min":-20,"max":120}` 的整数边界，须覆盖零和全部数值。遇到显式范围不足以放置数值标签时，扩大相应边界或关闭图内数值标签。
- `editorial` 对包含正负值的图表显示零点基线。单系列名称放在绘图区上方，多系列保留图例。
- `stat` 接受 `value` 和 `label` 两个文本字段。在这两个字段、`notes`、`takeaway` 中使用 `{{value:系列名|类别名}}` 插入该数据点数值。按原值输出，可在文本中附加正确单位。系列名和类别名需精确匹配，不能包含绑定分隔符 `|` 或花括号。绑定不执行公式、代码或格式表达式。
- 数据点、系列或类别变化后，展开结果的 `semantic_review_pages` 会列出影响页。明确绑定的数字会随数据更新。重新核对标题结论、分析措辞、口径和未绑定数字，并审阅当前成品。

## 局部修改与转为自由 SML

`content.json` 是配方页的编辑源。`recipe-state.json` 记录展开时使用的编译器、作者输入、数据源、素材文件及来源记录、生成页哈希。修改输入、数据或素材后重新展开，再调用 DSL 检查与构建。生成的配方页 XML 用于检查与导出，直接改动会被标为漂移。自由页的 XML 与讲者备注按已有流程提交和检查。若在自由页计划填写 `notes`，展开会核对现有 SML 中的讲者备注，两者不一致时报错。该字段用于一致性校验，备注以已提交的 SML 为准。

更新已展开的配方页时，若 XML 已写出但提交记录写入中断，用原输入、数据和有效派工修订重新展开即可恢复。程序会比对已有 XML 和重新计算的结果。

将配方页改为 `{"page":3,"id":"customer-evidence","recipe":"free","reason":"附件原图需要按比例排版"}` 并重新展开，保留当前页 XML，后续从 XML 编辑。已绑定任务沿用该页在当前大纲修订的提交记录。大纲修订变化或 XML 改动后，先用 `dsl.py bind-page` 提交经复核的自由页源，再重新展开。将已有自由页切换到配方时，在对应页声明 `replace_sha256`，其值为需替换的现有 XML 哈希。展开前完整检查配方输入，确保不会因某个容量或数据错误只改了一部分页。
