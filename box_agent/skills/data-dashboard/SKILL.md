---
name: data-dashboard
description: 将数据、指标或分析结果做成 HTML 经营看板、交互式报表或可视化报告。负责指标口径、图表选择、筛选联动和离线交付。
keywords: [dashboard, 数据看板, 经营看板, 看板, 仪表盘, 交互式报表, 可视化报告, html报告, management demo, 数据可视化]
---

# HTML 数据看板与报告

用于以数据分析、比较、筛选或图表为核心的网页。普通网页、菜单和活动邀请使用 html-templates。不要因为交付 HTML 或内容里有数字就套用看板。

一次性脚本、数据副本和自检截图放在 `$BOX_AGENT_SCRATCH_DIR`，由运行时清理。交付 HTML、运行依赖和跨 Agent 共享的构建输入保留在任务目录，不为收尾删除。

## 规模、交付顺序与内容验收

- 默认由一个 Agent 生成紧凑报告，用单页分组与锚点导航承载相关内容；只有内容确需独立浏览时才拆页。用户明确要求的页数与结构优先，不要把每项验收要求都扩成一个页面，也不要为了并行而增加页面。
- 同时要求 XLSX、Markdown 等交付物时，先完成共享数据计算，生成并校验这些核心交付物，再生成 HTML；所有格式复用同一份计算结果，避免看板生成与视觉微调阻塞其余交付。
- 生成前逐项建立“用户要求 → 计算或校验结果 → 交付物中的工作表/列/章节”对应关系，结束前检查最终可见内容。数据只存在于中间 JSON、隐藏 JS 数据或最终总结中，不算已在用户指定的交付物中展示。
- 比较基准与当前预测、多个情景或多个方案时，逐项交付用户要求的每套指标；例如要求两套关键路径、总时差和目标余量，不能只在最终表格展示预测总时差。

## 1. 先确定问题和计算口径

默认用一张连续的报表。把比较对象排成行、同口径数字对齐成列；需要图形时可把短条放进对应行。不要把合计、目标、差额、说明逐个包成卡片。页面已经有表格时，避免旁边再画一组只重复表格内容的图。

- 先回答读者的关键问题，再给出支持判断的数字。比较对象少时用对齐的数字、表格或直接标数的条形图。趋势看时间序列，差异看同尺度对比，只有需要精读时才附明细。按需参考 `references/design-spec.md`。
- 用同一份源数据和一个计算函数驱动当前筛选下的标题、结论、总计、图表和表格。明确差额方向、分母、单位和阈值。先合计再算达成率，分母为零标明不可计算。区分百分比与百分点。不得猜测因果、统计显著性或不存在的日期。
- 交互变化时从同一状态重新渲染所有相关内容。标题可用固定主题；含数值或判断的标题必须随状态更新，不手写第二份结论。保留用户指定精度，默认千分位、百分比一位小数。

## 2. 交付方式

- 默认交付单文件，内联 CSS、数据和脚本，无需后端。简单图用语义 HTML、CSS 或内联 SVG，保留可直接读取的数值。复杂交互图优先使用随包 ECharts 6.0.0，由打包器内联源码和许可。禁止引用 CDN、在线字体或容器路径。不要全盘搜索、临时安装或用静态截图顶替交互。
- 使用项目字体、随包字体或系统中文字体。桌面、平板、手机均可读。不要直接输出 pandas 默认表格。

### 2.1 大文件落盘契约

- 若预计最终 HTML / CSS / JS 正文无法容纳在一次模型输出中，从一开始就对同一路径
  使用 `write_file` 有序分块：首块 `chunk_index=0, final=false`，后续递增索引，
  最后一块 `final=true`；每个生成块建议不超过 24,000 字符。
- `execute_code` 只用于数据计算、短小的文件修正和交付校验；禁止把整份 HTML、
  CSS、JS 或模板正文放进 `execute_code`。同样禁止用 `bash` heredoc、base64 或超长
  命令写页面正文。
- `bash` 可以执行短小的目录准备、合并脚本和校验命令，但页面正文必须来自分块文件
  写入，或来自已经落盘的 fragments / template 文件。

## 3. 按规模选择结构

单页直接写紧凑的 HTML，按内容组织标题、比较和明细，不要求侧栏、概览图、固定数量的指标或独立总结区。

多页可复用 `assets/template.html` 的导航、格式化工具、按页渲染与图表缓存。每页只读 `D[id]`、写自己的 `#page-{id}`。切页和窗口缩放时只对可见图表调用 `resize()`。

**不使用 ECharts 的独立单页**无需引入图表库或占位符。将数据、样式、图片和脚本内嵌，交付前执行 `"$BOX_AGENT_PYTHON" "<Skill Root Directory>/scripts/check_resources.py" < dashboard.html`，修正外部依赖后再验收。

**使用 ECharts 或分片合并时**，在草稿或模板 head 中保留唯一的 `<!-- DASHBOARD_RUNTIME:ECHARTS -->`，不要手写库源码。模板自带此标记。

**单页使用 ECharts 时**，将一次性草稿写入 `$BOX_AGENT_SCRATCH_DIR/dashboard.html`，再执行以下命令生成最终文件。多页 fragment 模式使用下文合并命令，已包含相同的打包步骤，无需二次处理。

```bash
DATA_DASHBOARD_SKILL_DIR="${BOX_AGENT_DATA_DASHBOARD_SKILL_DIR:-${DATA_DASHBOARD_SKILL_DIR:-{skill_dir}}}"
"${BOX_AGENT_NODE:-node}" "$DATA_DASHBOARD_SKILL_DIR/scripts/merge_dashboard_fragments.js" \
  --standalone "$BOX_AGENT_SCRATCH_DIR/dashboard.html" --out dashboard.html
```

对于上述打包流程，只验收和发布打包成功的 `dashboard.html`。修改时编辑草稿或 fragment 后重新打包。打包失败时保留草稿并反馈错误，不要交付缺少图表库的文件。

打包器会检查 HTML 与 CSS 的资源引用。图片、字体、样式和脚本必须内嵌，不能依赖相邻文件、远程地址或 CSS @import。允许普通资料来源链接、正文 URL 和页内锚点。不要用 fetch、动态脚本或 JS 拼接外部资源绕过检查。断网验收时确认切换筛选项后也无额外请求。

### 3.1 大看板分片模式（5+ 页时启用）

默认仍由一个 Agent 生成小看板。只有同时满足以下条件时，才使用子 Agent 并行分片：

- 按实际内容或用户指定结构，看板确需 **5 页或更多**，没有为达到门槛而拆页；
- 每页的图表、数据和 DOM 都能以 `P1`、`P2` 等页面 ID 隔离；
- 并行生成的收益明确高于子 Agent 启动、重复读取上下文、等待与合并成本。

不要把多个子 Agent 指向同一个 `dashboard.html`。父 Agent 先串行确定页面、数据口径、主题 token、导航和共享交互；再让 **2–3 个**子 Agent 并行写各自独占的 `drafts/P*.json`。在每个委派的 `task` 中写明唯一的 fragment 输出路径。父 Agent 不得把 fragment 正文读回后用模型拼接，而应运行 `scripts/merge_dashboard_fragments.js` 生成唯一的最终 HTML。

父 Agent 先写 `drafts/dashboard-contract.json`：

```json
{
  "title": "经营总览",
  "brand": "Northstar",
  "initialPage": "P1",
  "note": "数据截至 2026-07-14",
  "pages": [
    {"id": "P1", "label": "总览", "group": "概览"},
    {"id": "P2", "label": "趋势", "group": "经营"}
  ]
}
```

每页只写一个 fragment，各子 Agent 独占其分配的文件，字段如下：

```json
{
  "pageId": "P1",
  "data": {"kpis": [], "trend": []},
  "html": "<section class=\"page\" id=\"page-P1\">...</section>",
  "renderer": "() => { const d = D.P1; /* only render #page-P1 */ }",
  "css": "#page-P1 .local-panel { display: grid; }"
}
```

硬约束：`pageId` 必须在 contract 中且每页恰好一个 fragment；HTML 只能是一段对应 `#page-Pn` 的 `.page`，不得含 document-level 标签或 `<script>`；内部 `id` 必须以 `Pn-` 开头；renderer 只能是函数表达式，不得声明 `D`、`renderers` 或共享状态；局部 CSS 必须以 `#page-Pn` 开头，不能修改 `body`、`:root`、导航或主布局。页面排序永远以 contract 为准，不以文件传入顺序为准。

合并命令（先解析当前 skill 目录；不要假定当前工作目录）：

```bash
DATA_DASHBOARD_SKILL_DIR="${BOX_AGENT_DATA_DASHBOARD_SKILL_DIR:-${DATA_DASHBOARD_SKILL_DIR:-{skill_dir}}}"
${BOX_AGENT_NODE:-node} "$DATA_DASHBOARD_SKILL_DIR/scripts/merge_dashboard_fragments.js" \
  --template "$DATA_DASHBOARD_SKILL_DIR/assets/template.html" \
  --contract drafts/dashboard-contract.json \
  --out dashboard.html \
  drafts/P1.json drafts/P2.json drafts/P3.json
```

合并器在写入最终 HTML 前检查每个 renderer 和合并后内联脚本的 JS 语法；失败时按报错文件修正，不要跳过检查或覆盖已有可用交付物。

合并后父 Agent 先核对内容验收与数据一致性，再做唯一的浏览器验收：所有 contract 页面存在、无 JS 错误、375/768/1440px 三档不裂、切页和 resize 后图表正常。图表还须核对任务条/数据点数量及关键标注，不能仅凭无 JS 错误判定通过。若子 Agent 失败，仅重试对应 fragment；不要重做已通过的页面。

核心功能通过后停止扩页与改风格；字体、留白、标签位置等非阻塞视觉微调最多两轮，仍有不足就保留可用产物并说明限制。语法错误、用户要求的图表不显示、内容缺失或数据不一致必须修复或明确报告缺口，不能按视觉微调跳过。

## 4. 使用 ECharts 时

- 若会话提供 BOX_AGENT_PROJECT_FONTS，用托管 Python 运行该脚本的 --css --text-file <可见文字清单>，
  把生成的 CSS 放进模板的 project-fonts 样式块。清单包含坐标轴分类、图例、提示和格式化后会出现的中文。
  这是单文件交付，CSS 只带获准分发的字体。模板在字体加载之后才启动图表；图表中的局部字体设置也沿用主题字体。

- 注册主题：`echarts.registerTheme('app', themeObj)`，所有 `echarts.init(dom, 'app')`。主题统一了背景、坐标轴、tooltip、palette。
- **每张图必给**：`title.text`（图名）、`tooltip`（hover 详情）、`grid` 留白（top/bottom/left/right ≥ 40）。
- **palette 不超过 8 色**，按数据语义映射（正向 / 负向 / 中性 / 高亮）。
- **适合用 ECharts 的复杂图**：桑基（sankey）、关系（graph）、地图（map）、漏斗（funnel）、热力（heatmap）、雷达（radar）、treemap、parallel。
- 漏斗：优先用 `series.type='funnel'`；如果想要"宽度按值缩放 + 步骤转化率标注"的横向漏斗，可以用 `series.type='bar'` + `yAxis.type='category'` + 自定义 label。
- 图表容器：固定高度 `height: 320px`（KPI 行）/ `420px`（主图）。不要用 `height: auto` 否则 ECharts 报 0 size 警告。

## 5. 排版

自主设计时复用 `visual-design`，尚未读取时按名调用 `get_skill(skill_name="visual-design")`。有品牌或现有页面就沿用。需要额外的网页布局建议时按需调用 `get_skill(skill_name="html-templates")`，已读取则直接复用，跳过模板匹配。不为参考不可用中断制作。

让同类数字共用基线，用字重、列距和单位区分主次。用户未另行指定时，指标、结论和图表区域共用页面底色，容器采用 `background:transparent; border:0; border-radius:0; box-shadow:none`。按需在行组之间加细分隔线，去掉彩色侧边框和装饰短线。保留有明确含义的阈值线、选中状态和焦点。表格数字右对齐，系列含义在切换后保持一致。

## 6. 在同一次预览中核对

- 逐项核对用户要求、各情景及所有交付物。按源数据独立复算总计和差额，核对标题中的方向、符号与图表明细。模拟数据要注明。单文件小于 2 MB，双击可打开。
- 在浏览器实际操作筛选。少量选项逐个切换再切回，检查标题、图表、表格、图例和选中状态是否同步。检查脚本错误、图形数量、标签、单位、空值和离线打开。图表按窗口宽度重绘，交互图检查提示信息。
- 看桌面、平板和 375px 手机页面。若截图中每个数字、每段结论都被框住，去掉这些容器的底色、描边和圆角，再检查文字裁切与整页横向滚动。可用 `$BOX_AGENT_NODE` 加载 `require(process.env.BOX_AGENT_PLAYWRIGHT_MODULE_PATH || "playwright")`，用 `process.env.BOX_AGENT_PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH` 指定 Chromium。缺少预览时说明未验证项。
- 功能与数据通过后停止反复调整。只复查有改动的部分，视觉微调最多两轮。遇到未解决的问题保留可用内容，说明具体影响。
