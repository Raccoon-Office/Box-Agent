---
name: html-templates
description: 设计、生成或美化 HTML 网页，包括活动邀请、菜单、产品页、文章和图文报告，处理响应式布局与视觉验收。也为海报和已确定制作模式的演示提供风格参考。HTML slide decks start with pptx.
keywords: [html, website, landing page, template, visual, style, poster, posters, 网页, 网页设计, 网页美化, 落地页, 去 AI 味, 视觉风格, 模板]
---

# HTML 网页设计与风格参考

## 先区分交付物

For a request to create a PPT/PPTX or HTML slide deck, first use
`get_skill(skill_name="pptx")` unless its production mode has already been confirmed by the
user's explicit fast/design mode request, an explicit dynamic presentation request, or a host
fast/design mode-card response. A detailed outline or visual brief
does not confirm a production mode. Complete the entry's mode-selection step before composing slides. Choosing a visual profile does not
choose a production mode. An established presentation workflow may use this reference without
repeating mode selection. Choose a visual profile without asking the user. This applies only to visual-profile selection.

- 海报、已选定制作流程的幻灯片读取 `references/slides-and-posters.md`，保留原有 32 套模板和匹配规则。以下网页规则不用于这两类产物。
- 以比较指标、筛选、图表或数据分析为主的看板和报告，使用 `get_skill(skill_name="data-dashboard")` 负责数据、交互与验收。若已在该流程中，沿用现有方案，只补所需网页建议，跳过模板匹配。
- 普通网页直接按下文制作。自主设计先复用 `visual-design`，尚未读取时用 `get_skill(skill_name="visual-design")`。已有品牌、样式或原稿优先。建议不可用时继续按需求制作。

## 从内容排版

1. 首屏给出读者最关心的内容。列表用共同的列、基线和间距，文章用连续正文。只给有独立操作或需要明确边界的对象加容器。标题已说清判断时不再做结论卡。
2. 用字体、比例和留白表现风格。普通内容块、提示和摘要不用粗色边（包括 border-left、伪元素竖条和内阴影）。需要强调时用行内字重或对齐。去掉装饰短横线、浅底圆角框、标签堆叠和无操作的按钮。保留焦点、选中状态和数据标记。不要补造期号、日期、活动规则或数字来填版面。
3. 宽屏按内容安排列宽，窄屏按阅读顺序重排，核对中文标题断行。复杂布局、已有页面改版或修复模板感时按需读 `references/web-design.md`。

### 可选风格参考

已有明确方向可直接实现。需要灵感时运行 `"$BOX_AGENT_PYTHON" "<Skill Root Directory>/scripts/web_styles.py"` 浏览风格名和气质，在命令末尾追加一个风格名可查配色与字体。只取适用部分，按语言、内容密度和对比度调整。网页无需读取幻灯片素材或套用固定组件。

## 在已有预览中验收

- 自包含网页优先运行 `"$BOX_AGENT_NODE" "<Skill Root Directory>/scripts/preview.cjs" <HTML文件>`。脚本复用宿主浏览器，分别预览桌面和手机页面，手机端模拟触屏。已有项目预览时沿用现有流程。环境不可用时核查 CSS 并说明未实测项，不全盘搜索或安装浏览器。
- 脚本返回首屏截图路径、横向溢出（`overflow`）和可疑侧边框（`sideAccents`）。如果手机布局宽度（`layoutWidth`）大于屏幕宽度（`width`），即使没有溢出，也要检查 `<meta name="viewport">` 是否缺失或配置不当，导致整页缩小。
- 查看截图和 `sideAccents` 对应元素，包括首屏以外的内容。删掉仅为强调而画的色条，保留用户指定的样式、交互状态和数据标记。核对主要操作、断行、对比度和裁切，只复查有问题的部分，避免反复换风格。

## Attribution

Web guidance independently summarized from [Google Gemini Frontend Design](https://github.com/google-gemini/demolab/tree/main/skills/gemini-frontend-design) (Apache-2.0).


Visual DNA was distilled from [`zarazhangrui/beautiful-html-templates`](https://github.com/zarazhangrui/beautiful-html-templates) (MIT, © 2026 Zara Zhang). The original license is preserved at `references/UPSTREAM_LICENSE`.
