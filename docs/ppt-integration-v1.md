# PPT Turbo 0.6.6 首版整合（实验版）

本分支基于 `1aaeeaa0bea6bef09a0194761fe50c8e1f4b7a5e` 的0.6.6。先冻结[四题测试集](ppt-integration-v1-benchmark.md)，再迭代作者接口、原生导出和验收。运行产物、API配置和测量日志不进入源码补丁。

## 本版实现

| 环节 | 行为 |
|---|---|
| 任务准备 | `init_task.py`从实际工作区创建唯一目录，原样复制附件，区分图片／文档，保留材料分析待办 |
| 叙事与修订 | 沿用唯一outline；开放任务比较短主线，保留证据、行动状态及用户锁定逻辑。冻结大纲／任务约束，拒绝旧修订提交 |
| 默认作者接口 | 新任务声明`semantic-pages-v1`，完整content.json覆盖每页。六类语义配方、两套主题；特殊页显式free并解释原因 |
| 原生生成 | `recipes.py produce`批量展开、绑定、检查和构建，按需预览。图表与工作簿、原生表格、文字和分段备注均可写出 |
| 修改保护 | 配方内容／数据为可写源，展开XML只读；自由稿显式提交。发现漂移拒绝构建，精确匹配的中断写入可重试 |
| 输出兼容 | 表格垂直对齐按PptxGenJS表格API映射；等价重复段落属性规范化；讲稿保留段落、列表文本及段内换行 |
| 实际验收 | 默认LibreOffice；Windows可选PowerPoint导出PDF。逐页文字与带符号数字核对、页图、审阅记录及当前源状态共同决定交付 |

```mermaid
flowchart LR
    A[原始材料] --> B[唯一大纲与证据链]
    B --> C[冻结修订]
    C --> D[全册语义页包]
    D --> E[六类配方]
    D --> F[有明确原因的自由页]
    E --> G[原生 SML 编译]
    F --> G
    G --> H[可编辑 PPTX 与分段讲稿]
    H --> I[实际 Office 渲染]
    I --> J[全部单页看图与证据登记]
    J --> K[当前修订验证及交付]
    J -->|具体问题| D
```

## 研究结果如何进入这一版

| 参考工作 | 本版采用的机制 | 后续接入点 |
|---|---|---|
| Dashi、Presenton | 内容与版式分开；容量硬校验；不静默截字或缩字 | 布局候选检索与更多经中文实稿验证的配方 |
| Gorden | 明确字段和原内容绑定，减少逐对象重写 | 用户原模板精确槽位编辑与容量校准 |
| slides_maker、Guizang、Beautiful HTML Templates、Frontend Slides、html-ppt-skill | 把视觉层级、页角色和整册节奏转成原生组件，先落六种关系配方和两套主题 | 多种真正不同的构图系统、场景页序与素材策略 |
| PPTAgent | 按实际成品检查，源修订及审阅图片哈希绑定 | 更完整的编辑影响和叙事复核 |
| PPT Master | 保留原生对象与讲稿、专项原包编辑测试的实现方向 | 原包私有依赖克隆、同拓扑图表编辑、PPTX 原生时序 |

本版按上述机制独立实现小范围接口。第三方模板资产、原包编辑模块和动画模块尚未并入源码；完整来源与许可核查保留在工作区调研报告。

## 新任务入口

在实际任务工作区运行，`--source`可重复：

```text
python <entry>/scripts/init_task.py --topic review --pages 10 --query <任务> --audience <受众> --depth draft --richness restrained --source <附件>
```

沿既有Story流程准备大纲，读取并冻结同一修订。填写`content.json`后：

```text
python <dsl>/scripts/recipes.py produce <DECK_DIR> --input content.json --binding-revision <本次派工revision> --preview
```

绑定配方页可省略 `title`，直接继承批准的大纲标题。预检一次返回各页独立错误，全部通过后写入页源。Windows 的 `python` 应替换为宿主声明的解释器绝对路径字面量，避免进入 ACP runner 的子环境。

`dsl.py review-plan <DECK_DIR>` 提供全部单页图，每批最多4页。实际原生看图后填写空观察表，用 `review-file <DECK_DIR> --input observations.json` 一次登记。自动模式核验图片进入当前会话成功模型调用的轨迹，人工登记单列来源。最终 `verify` 须满足视觉通过、无待修页及新任务 `current_source=current`。自由页与历史入口见对应 SKILL 和 `references/recipes-v1.md`。

## Windows开发验证

源码环境通过仓库的uv锁定依赖准备；PPT技能还需runtime extra中的PDF／图片库及锁定Node依赖。PowerPoint后端使用以下进程配置：

```powershell
$env:PYTHONUTF8 = '1'
$env:BOX_AGENT_PPTX_RENDERER = 'powerpoint'
$env:BOX_AGENT_OFFICE_PYTHON = '<安装pywin32的Python>'
$env:BOX_AGENT_PDFTOPPM = '<pdftoppm.exe>'
```

PDF提取可用pdftotext，或技能Python中的pypdf。PowerPoint预览只读打开独立临时副本，只关闭该文档，不退出可能共享的Office应用。原子文件替换先关闭Windows临时句柄。提升态进程的私有日志新文件明确当前用户owner，既有文件的所有者和ACL仍按原严格规则验证。

真实Agent测试只走`test_workspace/run_acp_eval.py`；配置与凭据放repo之外。输入与oracle分开；固定模型、附件、运行条件，记录源码指纹、recipe命中、失败和返修。首个PPTX写出时间与完整生产QA完成时间分别报告。原成品打不开、缺稿或无有效验收时不计合格达时。

## 当前迭代范围

本版集中验证静态原生PPTX、讲稿和生成后复核。HTML同版编辑、完整用户原PPTX模板回写、原生动画／视频操作仍按架构方案分阶段接入，另有专项测试题。历史无marker的SML目录保持原入口；受管理新任务使用完整任务目录构建。未执行桌面运行时打包、安装或重启。
