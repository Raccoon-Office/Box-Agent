---
name: sn-ppt-dsl
description: 为 SenseNova PPT 任务生成或修改采用 XML 坐标布局的本地可编辑 PPTX；复用重叠、遮挡、溢出校验。用于 Entry 和 Story 已完成后的 PPTX 出口，以及恢复已有 XML 页面任务。
metadata:
  user_visible: false
  allow_override: false
  project: SenseNova-Skills-local
  category: scene
---

# 本地 XML PPT

使用 SML XML 描述自由坐标布局，程序检查后直接导出可编辑 PPTX。所有生成、检查与导出均在本地完成，不使用飞书、Kimi 网页服务或额外文字模型接口。

将本文件所在目录记为绝对 `SKILL_ROOT`，Entry 传入的现有任务目录记为绝对 `DECK_DIR`。所有脚本使用绝对路径。新请求缺少 `task_pack.json`、`info_pack.json` 或 `outline.md` 时先调用同级 `sn-ppt-design-entry` 与 `sn-ppt-design-story`；已有完整 XML 项目可以直接修改、检查和重建。不得另建第二份大纲或任务目录。

## 开始前

1. 读取当前任务包、材料索引、唯一 `outline.md`、已有页面与素材；保留大纲确定的页数、顺序、标题和核心结论。首次写 XML 前，确认新大纲已经写明逐页作用与整套叙事检查；缺失时返回 Story 补齐，不能由出口即兴重排。
   分章稿先读大纲唯一章节表，目录条目及章首页上的可见章号、章名直接使用表中值，按覆盖页码保留逐页归属；需要显示章号时，背景图和眉签不替代编号。已确认的旧大纲没有此表时，按其既定章节和页序对应，不要求重写；用户或模板明确的编号展示方式优先。无章节稿不补章节。新大纲的表、目录与逐页内容矛盾时，在原有Story核对步骤对齐后再写页，不在出口临时猜一套结构。
   新大纲按“对外标题”和“上屏内容”制作页面；“编排说明”“制作说明”用于理解与构图，不复制成页面文字。必要的对象、日期、单位、适用条件与来源仍随相应事实显示。历史大纲未分栏时，在现有读稿步骤识别这两类内容，沿用已确认的核心内容；无需重写历史大纲或增加一轮确认。
2. 首次写 XML 时读取 [本地格式与能力](references/xml-local.md)，需要详细语法时查看 `vendor/doubao/references/xml/xml-schema-quick-ref.md`。本地支持范围以 `xml-local.md` 和编译器报错为准；上游规范中的飞书命令和云端资源步骤不执行。
3. 读取 [设计与素材](references/design.md)。沿用大纲“整册设计”确定的品牌标识、色板、章节导航与视觉方向，复用已取得的官方素材，再补主图与具体构图；设计参考只细化表达，不重选身份与配色。先落实大纲里的主图页：真实对象与证据取得原图，规划的情境或概念画面调用已配置的生图能力；查看素材后按主体位置留出图幅，再写 XML。生图与原图可在同册分别承担作用，不把未执行的主图统一替换为原生卡片。未指定图片但要求图文结合时，可在已有页的视觉设计中补充贴题主图。以大纲确定的短标题上屏，其余数字与条件放在对应图注或正文。按场景选择一份设计参考。
4. 当前 Agent 逐页完成任务。除非用户明确要求，不使用 subagent。使用宿主模型的文字/视觉能力；搜索和生图按同级 `sn-ppt-design-tools/references/capability-policy.md` 路由，不新配模型接口。

## 逐页生产

页面源文件固定为 `DECK_DIR/slides/slide_01.xml`、`slide_02.xml` 等。每个文件只有一个 `<slide>`；图片放入 `DECK_DIR/assets/`，XML 用相对本页文件的路径，例如 `../assets/photo.png`。对每张实际引用的图片，在 `assets/sources.json` 登记文件、用途角色与真实来源。颜色、字体和网格全册统一；每页保留演讲者备注。整理原生生图和附件图片时，在登记素材的同一条 Bash 命令中运行 `python "<SKILL_ROOT>/scripts/review_image.py" "<DECK_DIR>"`。把返回的 `inspect` 路径用于看素材，XML 始终引用原图。备用下载和生图脚本会直接返回这两个路径。

先按 references/design.md 确定并记录全册字阶、每页信息分组与阅读顺序，再填写坐标；成品按 references/qa.md 的层级与阅读顺序逐页判断。允许有意叠放，但正文相互遮挡、内容裁切、主体超出画布必须修复。不要靠无限缩小字号、删除证据或整页截图掩盖问题。

首次使用准备复用的结构时，直接用一次 Bash 把该页完整 XML 从标准输入交给 `dsl.py submit`。收到 `saved: true` 后再写同类页。失败回执给出出错元素及可用的尺寸、修正提示，修该元素后再提交。其余独立页可同批写入并一次运行 `check --pages`。每页按大纲构图，批量大小由内容和输出容量决定。

```bash
python "<SKILL_ROOT>/scripts/dsl.py" submit "<DECK_DIR>" --pages 1 <<'XML'
<slide xmlns="https://www.larkoffice.com/sml/2.0">…本页完整 XML…</slide>
XML
python "<SKILL_ROOT>/scripts/dsl.py" check "<DECK_DIR>" --pages 3 4 6
```

每页独立返回结果。只修失败页，根据其错误和报告中的 `hint`、`related_objects`、`measurement` 定位，修后检查相应页码。需修改公共生成代码时，一并复查它实际改写的页。清零后再复用该结构。警告逐条判断，不把告警总数当美学评分。对确有意图的叠放应通过重新组织元素消除歧义，或报告当前检查器的限制；不得删除校验代码、忽略退出码或绕过导出入口。

## 构建与成品检查

先核对标题、正文、图表、脚注和备注里的数字。用原材料独立计算推算值，替换某一分项时把新值与其余各项重新求和，区分分项上限和总体目标。无法复算的附加推断删去。页面校验只证明版面和导出情况。

```bash
python "<SKILL_ROOT>/scripts/dsl.py" build "<DECK_DIR>"
python "<SKILL_ROOT>/scripts/dsl.py" preview "<DECK_DIR>/presentation.pptx"
```

`build` 会重新检查整套 XML，验证本地导出支持的属性和素材，生成后检查实际 PPTX 页数、原生文字与对象，并核对原生图表的源数据、导出缓存与内嵌工作簿。成功后原子替换 `presentation.pptx` 并使旧视觉记录失效；失败保留之前的成品。

`preview` 使用 LibreOffice 渲染实际 PPTX，逐页核对中文、英文、拼音、数字和单位的保真；缺失详情写入 `qa/rendered-text.json`。它输出 PDF、逐页原始 PNG、可直接看图并登记的 JPG、整册总览、清晰的分批审阅图和当前预览目录的 `manifest.json`。首次预览写入 `preview/`，PPTX 重建后默认使用新版本目录，不覆盖已看过的图片。按 [成品验收](references/qa.md) 看总览与分批图，只对风险页和可疑区域看原尺寸；实际看过后用 `dsl.py review ... --pages 1 2 --status pass --finding "标题正文清楚，无遮挡或裁切" --evidence-image "<实际打开的批图完整路径>"` 记录结论；风险页必须提供预览返回的对应单页 JPG。记录绑定当前 PPTX 与图片哈希，同一页的 PNG 与原看图证据可验证时可复用旧结论，即使同批其他页有变化。文字核对失败时，回执保留同版本 PDF、诊断图和差异；直接使用这些路径核对具体文字，诊断图的存在不代表检查通过。若渲染依赖不可用，保留可用 PPTX，状态记为 `partial`，说明未完成视觉验收。

全页看图时，按 [成品验收](references/qa.md) 的“成品逻辑复核”核对实际结论与依据、图示关系及全册承接；已有大纲自审和程序通过不能替代这一步。逻辑疑点按同一返修流程记录、修复并复验，未解决时保留 `partial`。

不自动启动浏览器、在线编辑器或工作台。直接用宿主文件/图像查看能力检查生成结果。

最终 PPTX 由当前写稿 Agent 亲自逐页审阅。保留 preview 回执中的完整 inspect 路径（用脚本筛选输出时也打印路径）。将同一地址传给看图与登记。对预览返回的分批 JPG 和风险页原图调用 `inspect_images(image_paths=[...], question=...)`，在实际接收图像的作者回复中给出具体观察，并紧接着用 `dsl.py review` 登记。首轮先完成当前整册的分批看图和问题收集，再集中修改；紧凑卡片、标注与正文接近的区域先看原尺寸，优先定位数字错误、缺字、裁切和重叠。只补缺失或看不清的相应页。按回执的 `next_action` 继续：`inspect_pending_pages` 看剩余页，`repair_recorded_issues` 集中修改，`publish` 使用交付路径发布。每页普通返修最多两轮。两轮后才发现的明确硬伤，先按 [成品验收](references/qa.md) 绑定问题与证据，再开启整册唯一一次集中硬伤纠错。可读成品上的可选润色在当前稿收口。构建失败保留上一次可用成品；修好构建错误后审新版。问题仍未解决时交付工作稿并列出具体页和缺口。在已有 PPTX 上补审时，未导出的修改单列，本次观察绑定当前 PPTX。需要取回其页面 XML，可用 `dsl.py page-source presentation.pptx --pages N` 查看只读副本。

## 修改、恢复与交付

- 用户指定几个文字或对象时，从目标页 XML 读取其唯一原文。用一次 Bash 将 JSON 数组 `[{"before":"原片段","after":"新片段"}]` 从标准输入交给 `dsl.py submit "<DECK_DIR>" --pages N --patch`，可同时替换多处。命令匹配原文、校验整页并保存。原文只要求突出数字或文字时，先在现有对象上改字重、字号和留白；只有现有框放不下才调整邻近对象。遇到 repair_limit 回执，继续审阅其中的 deliverable，交付本次已生效的修改。放大、加粗和配色由作者根据成品判断。
- 修改列表时，除非用户明确要求调整结构，保留原有条目的父子关系、层级和相对顺序。在某条目后新增同级条目，应放在该条目全部下级内容之后、下一个同级或上级条目之前；没有后续条目时放在列表末尾。保存后对照输入，从最终 PPTX 逐项核对原有条目的归属、层级和相对顺序，不能仅检查新文字存在或缩进同级。
- 改动后重新检查对应页面，再重建整份 PPTX。未改的 XML 不重写。最终预览必须对应最新 PPTX；旧图片不能作为新版本的验收依据。
- 工作稿是 `presentation.pptx`。最后一批 review 或已有的 verify 返回 `delivery_path` 后，用这一完整路径发布并写入回复。两者字节一致，无需再次渲染或看图。重发直接使用上次的路径。另提供 XML 源目录、PDF/预览（存在时）。附带一句验证范围；不要声称 XML 校验等于 PowerPoint/WPS 全平台验收。
- 交付时沿用当前 PPTX 的审阅结果。局部改稿优先看 preview 返回的 pages_to_inspect，跨页受影响的素材和母版会带入复查。最后一批 review 返回 `next_action=publish` 与 `delivery_path` 后直接调用 `publish_artifact`；发布结果需要重试时复用同一路径。临时转换目录或备份由宿主管理。仍有待审或待修页时，列出页码，明确标作工作稿；上次正式交付的链接继续有效。
- SN PPT 统一使用 XML → PPTX。历史任务只有旧页面或整页图片时，复用材料、大纲和局部素材，在原任务目录建立 XML 后继续；旧产物仅作参考，不调用其他生成流程。

## 运行环境

桌面端使用宿主 Python、Node.js 和随包安装的锁定依赖。字体位于 `assets/fonts/`，默认使用 Noto Sans CJK SC。`dsl.py preview` 调用宿主提供的 LibreOffice 和 Poppler，从回渲 PDF 核对实际文字，再生成供看图的页面。PPTX 不嵌入字体；在其他电脑上编辑时可安装同一字体，或改用目标电脑已有字体后重新看图。

文字抽取优先使用 `pdftotext -raw`；宿主仅提供图片转换器时，使用客户端已有的 `pdfplumber` 0.11.x 公共文字流接口，按文字方向分别读取，避免把不同对象的数字拼接。已验证 0.11.9、0.11.10；缺少该库时以 `pypdf` 严格抽取并在报告中记录实际抽取器和版本。库不在每题运行时安装，缺字与数值变化仍按原规则阻止通过。
