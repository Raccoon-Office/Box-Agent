# 可编辑 PPTX 导出器的源码与构建

`scripts/dom-to-pptx.bundle.js` 是生成文件，保留在技能内供用户直接导出。
它的源码在 [Raccoon-Office/dom-to-pptx](https://github.com/Raccoon-Office/dom-to-pptx)，
本次对应提交为 `2ef164e0091cae26fec4f4ddac2ceff7cf7220a9`。
源码变更见 [dom-to-pptx PR #1](https://github.com/Raccoon-Office/dom-to-pptx/pull/1) 与 [dom-to-pptx PR #2](https://github.com/Raccoon-Office/dom-to-pptx/pull/2)。

- `src/index.js`：DOM 位置、原生图表、列表间距、备注和换行。
- `src/utils.js`：字体、表格尺寸、内边距与文字样式。
- `vendor/pptxgenjs/src/gen-xml.ts`：富文本段落属性与 Unicode 字体写入。
- `rollup.config.js`：直接编译上述源码，生成脚本和配套校验清单。

保留的 PptxGenJS TypeScript 源码来自官方 v3.12.0，提交
`5a30b0f5c75a1b7495202155064e5b8595ecf8f8`，同时保留 MIT 许可证、类型和来源说明。
语法树对比确认，只有 `gen-xml.ts` 的段落与字体写入有本地行为修改。
没有修改已安装的依赖，也没有靠替换生成文件中的字符串实施修复。

## 重新生成

在转换器源码仓库中运行：

```sh
pnpm install --frozen-lockfile
pnpm test
pnpm build
```

将 `dist/dom-to-pptx.bundle.js` 和 `dist/dom-to-pptx.bundle.json` **一起**复制到
Box-Agent 的 `box_agent/skills/document-skills/pptx/scripts/`。
脚本与清单的配套关系由仓库测试和构建流程校验。
HTML 导出入口直接加载已存在的转换器，不以清单、功能标记或脚本哈希差异阻断导出；实际加载或执行失败时返回具体错误。
清单中的 `source_sha256` 覆盖转换器源码、保留的 PptxGenJS 源码、构建配置和锁文件。
构建不记录本机绝对路径，连续两次构建的脚本与清单应完全一致。

## 本次修复范围

- 去掉 institutional-grid 主题给图表、表格添加的 304 像素左缩进。
- 封面安全区域沿用外层边距，避免重复偏移；页码位于内容背景上层。
- 编号卡片保留独立的序号、分类、标题和正文区域，避免重复编号和文字相连。
- 根因树短分类使用完整宽度；密集表格从容器顶部排列，长说明列按内容分配宽度。
- `br` 写成同一段落内的换行。窄叙述字段沿用已测量的行和位置，不重复添加段内外边距；列表仍保留逐项间距。
- 窄叙述字段沿用浏览器换行，原生文本框避免再次把标点折到行首。
- 原生横条、竖柱沿用 HTML 数轴范围；整数与小数混合时不再出现 `5.` 标签。
- 保留可编辑文本、图表、表格、逐页备注、字体解析和已有导出接口。

## 验收边界

源仓库已验证 5 项回归、锁文件安装、两次相同构建和 CommonJS 接口加载。
Box-Agent 的验收覆盖浏览器布局、原生 PPTX 结构、字体、备注、列表与表格。

一份用户提供的 15 页 PPTX 用于本机逐页检查。因原始 HTML 与 deck.json 未提供，
验证副本从 PPTX 提取文字、图表数据、表格单元格与备注后，用现有主题重新排版；
它不是原主题的逐像素修复，也不证明新模型任务已经使用了更新后的运行包。
用户业务文件、截图、日志与临时夹具不进入仓库。

热力图矩阵在 6 个主题、standard/open 两种布局下，共 12 组截图与基线逐像素一致。
Antigravity 已在干净新会话、固定只读基线上完成独立诊断；该诊断不作为补丁批准。

本次到达源码、转换器构建及本机导出验证边界。未重打、安装或重启桌面 Agent，
未发布技能；未覆盖 Windows/Linux、WPS、Keynote 和完整仓库合并前检查。

## 验收记录：2026-12-07

- Box-Agent 相关回归 **179 项通过，无跳过**：`test_pptx_dom_to_pptx_bundle.py`、
  `test_pptx_html_export.py`、`test_pptx_presentation_system.py`、`test_pptx_render_quality.py`，
  技能内字体、备注、文字边界测试，以及 controlled-deck 的四项图表设计检查。
- 技能清单生成、加载和覆盖行为的 **54 项检查通过**。重新生成内置技能清单后，
  技能元数据保持一致；未纳入生成时间和本机安装版本引起的无关变化。
- 布局清单 `build_layout_manifest.js --check` 通过。
- 用户案例全部 15 页的 HTML 自检无问题和警告；文字、3 个原生图表的数据、
  2 个表格的单元格、15 页备注均与输入核对一致；原文件哈希保持不变。
- 在 PowerPoint 中逐页检查后，最终复查第 1、2、4、6、8、9、12、15 页：
  封面边距、叙述换行、图表留白、卡片分区、根因树边框内文字、混合数值标签和密集表格均正常。
- 原生文字提取验收使用本机正式版 LibreOffice，通过现有的
  `BOX_AGENT_TEST_SOFFICE` 参数指定。默认 LibreOfficeDev 包装命令在未修改基线上
  也存在中文提取差异；未为此修改运行配置或降低断言。
- 两个仓库的差异检查均通过。未纳入用户文稿、业务数据、本地环境文件或临时输出。

测试环境仍有既有的 pytest `cache_dir` 配置警告和 Vite 配置格式提醒；本次未修改这些配置。
