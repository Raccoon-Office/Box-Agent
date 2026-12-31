---
name: data-analysis-workflow
description: "制作、修改、重算 Excel 工作簿（xlsx、xlsm、公式、格式、图表），处理 CSV/TSV、多 Sheet 和大表。清洗数据、跨表对账、关联去重、分组汇总与排名核验，核对简报数值和单位，分析留存、转化、时区和观察窗口。从 PDF、Word、PPT、扫描件、图片和图表跨文件提取并核对数据。"
keywords: [excel, xlsx, xls, xlsm, csv, tsv, spreadsheet, formula, 表格, 电子表格, 数据透视, 公式, 报表, 数据分析, 表格分析, excel分析, 大文件, parquet, 流式读取, 数据清洗, 汇总统计, 透视表, 分组统计, 异常值, 留存率, 转化率, 观察窗口, 时区, cohort, retention, timezone, pdf解析, 扫描pdf, word分析, 合同分析, 发票提取, ppt提取, 图表提取, 表格识别, ocr, data analysis, large excel, chunked, document analysis]
license: Excel components are proprietary. See LICENSE.txt for terms.
metadata:
  legacy_names: [xlsx]
---

# 表格与数据分析

按用户要求确定交付文件、字段和计算口径。简单任务直接做。只规划原题需要的内容和检查。要求解释边界或排除原因时直接写规则。没有要求举例时，不添加个案、额外统计或对数据分布的断言。仅在需要时读取对应参考文档，文档中的路径相对于本技能根目录。

## 生成

- 先看源表头、样本和数据范围。用 `validate_table` 按实际字段规则检查 CSV/TSV 原件，预览不能替代扫描。保留原始值、文本编号和时间偏移。未获授权时只标出疑点。
- **Excel** 用 openpyxl 在一次 `execute_code` 中完成小表。编辑时保留未要求修改的内容、格式和原有打印设置。仅交付工作簿时，不另设打印区域或安排 PDF 预览。只有用户要求预览或排版需看图时，按 `references/preview.md` 用 `scripts/preview_excel.py`，不自写渲染脚本。确需看多张表时按该指引分开调用，独立预览可放后台。新建时按顺序写表头，从实际表头建列名映射，从实际写入行确定首尾。需要联动的值用公式。分组从源数据取完整且唯一的标签，每个标签一行，按标签汇总同一段明细。记录汇总区首尾行，图表的标签和指标共用这对行号，排除表头和总计。复杂公式、模板和多表导出见 `references/excel.md`。
- **分析** 先确定去重顺序、分母、分组、时区和边界。表格和说明从同一份结果生成，按编号取整条记录插入文字，最后换算单位、舍入。对账、排名和时间窗口见 `references/analysis.md`。完整观察窗口要求起点加时长不晚于截止时刻，按参考文档里的命令运行 `scripts/check_windows.py` 核对导出结果。同一事件表用 `--log`，已分成两表才用 `--events`。
- **跨文件提取** 按来源逐份覆盖相关页、表和记录，保留出处供复核。统一字段与单位后合并。按需读 `references/pdf-analysis.md`、`references/word-analysis.md`、`references/ppt-analysis.md` 或 `references/image-data-extraction.md`。图片用 `inspect_images`，不猜数值。
- 复杂表头与日期见 `references/excel-patterns.md` 和 `scripts/inspect_dates.py`。十万行起读 `references/large-excel.md` 并分块处理。只有另需制作文档、演示或看板时再用 `docx`、`pdf`、`pptx` 或 `data-dashboard`。

## 核对并交付

- 从 CSV/TSV 新建公式表时，明细保留原始列名，公式列另取名，汇总表沿用明细的分组列和求和列名。按用户要求改名时，仍用原件和最终工作簿，只在工具支持相应字段时按列名映射传 `header_map`（如 `{"id":"编号"}`），汇总表单独传 `summary.header_map`，不用改名副本。工具不支持映射时，按实际表头单独核对原始行、汇总和图表引用。
- 保存 .xlsx 后优先用 `verify_excel`，只传当前工具支持的字段。旧版 Agent 没有此工具时，运行 `"$BOX_AGENT_PYTHON" "scripts/validate_xlsx.py" "实际文件.xlsx"`，按源数据核对数值用 `--expect checks.json`，仅追加时用 `--preserve 原文件.xlsx`。等结果回来再决定是否缺证据，勿并行安排另一套检查。
- 使用 `verify_excel` 按原始列名逐行核对 CSV/TSV 时，一次传入 `source`、`sheet`、`key`、`rules`。有汇总就加 `summary`（`sheet` 为汇总表，`by` 用原始列，`sum` 只选 `rules` 中的计算列，有图加 `chart` 指向其中一列），有说明页加 `text_sheet`。仅追加内容时传 `preserve` 指向原工作簿，直接查看 `added_formulas`。只传路径时，按返回的 `formula_check` 确认是否重算，不能据此认定业务逻辑正确。无法用规则表达的业务条件需另行核对。参数示例和工具未覆盖的检查见 `references/verification.md`。
- 对照原题看 `acceptance.verified`。原生图表看系列和引用，PDF 分页或裁切不能证明工作簿有错。`text_key_facts` 是实际编号的原始输入和规则结果，按编号核对说明中的数字。图表有误时按 `expected` 修正对应引用，再检查新版本。提取结果按来源核对条数、编号和顺序。
- 检查失败时，先区分数据不符和检查方法出错。自选检查有误且原题已有证据时，舍弃该检查并交付。缺哪项只补哪项。用户未要求时不补缓存、截图、改表演示或第二套验证脚本。明确要求写入缓存时用 [recalc.py](recalc.py)。如实说明未核实的部分。
