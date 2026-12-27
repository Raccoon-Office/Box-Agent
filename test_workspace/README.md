# 离线 ACP 评测与 Trace Viewer

`test_workspace/` 用于通过 ACP 运行离线评测，并在本地或可信局域网中查看完整执行过程。

## 自动路由评测基线（2026-10-31）

先检查确定性选模规则，再用真实任务结果比较固定模型和自动模型。两种证据分别报告：

```bash
# 无模型调用：合成候选池，检查任务能力、容量边界及独立子任务选模。
uv run pytest tests/test_model_routing_baseline.py -q -rx

# 无模型调用：验证真实证据的判定、路由摘要和对照条件校验。
uv run pytest test_workspace/test_quality_baseline.py -q
```

规则基线覆盖中文聊天、翻译、润色、摘要、办公邮件、PPT、数据、代码、推理、检索、图片、附件、显式工具／Skill 和长上下文。模型名 `light`、`office`、`advanced` 是合成能力档位，不代表线上模型排名。桌面仓库对应的 `localAgentModelRoutingBaseline.spec.ts` 另覆盖宿主模式、思考开关，以及复杂任务后的简短续作保持模型。两端职责不同：主模型续作保持绑定，独立子任务分别选模。

第五批已修复用例 `translation-keyword-contamination`，两端均转为普通通过测试：`把这句话翻译成英文：这个错误已经修复。` 按能力 1、`rewrite` 标签分类，不再因为待译内容添加 `debug` 标签。识别范围是以中英文翻译指令开头、有成对引号或冒号后单行待译内容的明确请求；混合动作、引号不闭合和边界不清时保留原分类。原始正文、长度阈值及容量估算保持完整，图片、工具、思考等显式信号仍参与分类。新增对照用例覆盖真实排查、追加分析／修复动作、长输入、英文及多种引号。此修复不调整模型池、评分权重或会话保持策略，也不证明所有表达的语义分类已准确。

真实交付质量继续使用 `quality_baseline run` → ACP 采集 → `quality_baseline check` 的既有入口和任务判定，不直接运行 Agent。每次必须保留所有 attempt，包括失败和证据不足的 attempt。拿到固定模型和自动模型在同一组任务上的多次运行目录后，才执行：

```bash
# fixed-run、auto-run 需替换成实际采集目录，可各列出多个重复运行目录。
uv run python -m test_workspace.quality_baseline compare \
  --baseline test_workspace/outputs/fixed-run \
  --candidate test_workspace/outputs/auto-run \
  --compare-models
```

默认比较仍要求模型配置相同，可用于比较源码策略改动。`--compare-models` 仅允许两组之间的模型配置不同；源码内容哈希、运行器、判定器、任务包、Python、平台、配置和环境必须一致。每组内部模型配置必须相同，每个 attempt 的模型配置哈希必须匹配所属运行清单。缺少源码哈希的旧记录不能用于跨模型对照，需要用当前入口重新采集。

对照报告逐任务给出通过／已验证次数、未验证次数、token、工具失败次数、平均耗时、实际请求模型及调用次数、路由决策次数和有路由证据的 attempt 数。实际模型取自 `llm.request`，包含辅助调用；路由理由取自第三批的 `model.routing`，不从模型名猜测。旧 trace 没有路由记录时保留“无路由证据”，不会推断其使用自动模式。耗时和资源汇总只包含已验证 attempt，未验证数单列；因此它们不是包括超时和服务故障在内的全链路 SLA 或实际花费。

真实任务是否通过由产物、协议终态和原始证据决定，不由路由日志或模型自述决定。没有已核验的价格／账单来源时，金额仍未知，不能把 token 下降等同费用下降。退出码沿用 `0` 无观察到的回归、`1` 存在回归、`2` 条件不可比或证据不足；小样本“无回归”不代表统计上等效，也不构成上线阈值。本批只运行上述离线测试，未产生真实模型对照结论。

## 评测集

仓库自带 3 条纯文本、无附件的 smoke-test：

```text
test_workspace/inputs/smoke_test/dataset.jsonl
```

评测集使用 JSONL 格式，每个非空行是一个 Case，至少包含：

- `id`：Case 的唯一标识。
- `query`：发送给 Agent 的任务。
- `input_files`：输入文件路径列表；路径相对于评测集所在目录。

同一 ACP 会话的多轮任务可增加 `follow_up_turns`，例如：

```json
{"id":"handoff","query":"分析销售数据","input_files":[],"follow_up_turns":[{"query":"把结果做成 PPT","prompt_meta":{"selected_skill_names":["slides"]}},{"query":"继续修改 PPT"}]}
```

各轮按顺序发送 `session/prompt`，共享会话和工作区，使用不同的 runner-owned `turnId`。
后续轮的 `prompt_meta` 独立设置，不继承上一轮选择的 Skill；附件只在第一轮附带。
任一轮失败、取消、不完整或超时即停止后续轮，超时预算覆盖整个 Case。
多轮 attempt 额外保存 `turns.json` 和每轮完成后的 `files-after-turn-N.json`；
`run.json.turns` 保留每轮状态、回答和 usage，原始协议仍完整保留。
`run.json.token_usage` 仍是最后一轮观测值，整段任务用量需逐轮或按模型请求汇总，不能把它当成总量。

## 运行评测

从仓库根目录准备依赖：

```bash
uv sync
uv sync --project test_workspace/acp_eval
```

运行默认 smoke-test：

```bash
uv run python test_workspace/run_acp_eval.py --count 3 --title smoke-test
```

运行本地完整评测集：

```bash
uv run python test_workspace/run_acp_eval.py \
  --dataset test_workspace/inputs/hermes_antilia_v2/dataset.jsonl \
  --count 69 \
  --title first
```

运行指定 Case：

```bash
uv run python test_workspace/run_acp_eval.py \
  --case-id Q36 \
  --case-id Q58 \
  --title selected
```

评测只使用 ACP 入口。结果写入 `test_workspace/outputs/yymmdd-hhmm-<title>/`。
完整评测集及其输入文件只保存在本地，不提交到 Git。

选择 `source=builtin` 的办公小浣熊托管模型时，初始化会读取
`~/.box-agent/config/auth.json`。若 access token 已过期或将在 5 分钟内过期，
会先通过 `test_workspace/refresh_box_agent_auth.py` 使用本地 refresh token 调用
官方 HTTPS 刷新接口，原子回写并重新校验令牌，然后才创建评测输出和启动 ACP。
刷新失败不会生成残缺的评测目录；需要重新登录时会明确报错。该工具不会输出任何
access token 或 refresh token。

可单独检查并按需刷新登录状态：

```bash
uv run python test_workspace/refresh_box_agent_auth.py
```

测试或隔离环境可用 `BOX_AGENT_EVAL_AUTH_FILE` 指定认证文件。只有
`xiaohuanxiong.com` 官方域名（及现有内网认证主机）的固定 refresh 路径被允许；
`BOX_AGENT_AUTH_REFRESH_URL` 不能用于向任意地址转发令牌。

更多参数可运行：

```bash
uv run python test_workspace/run_acp_eval.py --help
```

### 接入 agents-eval 效果评估

先在 `agents-eval` 仓库启动只监听本机的效果评估服务，再通过环境变量为新 Attempt 开启同步评估：

```bash
export BOX_AGENT_EFFECT_EVAL_URL=http://127.0.0.1:8766
export BOX_AGENT_EFFECT_EVAL_TIMEOUT_SECONDS=180

uv run python test_workspace/run_acp_eval.py \
  --count 3 \
  --title smoke-with-effect
```

每个 Case 会先按原有逻辑完成 ACP 采集和终态落盘，再调用独立服务，并把原样返回保存到 Attempt 的 `effect_evaluation.json`。服务不可达或响应错误会写入 `service_error`（能落盘时），不会改变原来的 ACP、完整性和批次成功状态。DeepSeek 等 Judge 密钥只配置在 `agents-eval` 服务进程，不传入 Box-Agent。

dataset 记录可选增加 `benchmark_case_id`（如 `case-05`）以使用 agents-eval 官方指标；未提供时使用通用 40 分过程指标和 60 分结果指标。

Trace Viewer 首页提供“执行评估”入口。它通过 `BOX_AGENT_OPS_URL` 从
RaccoonOps 获取数据集和已激活 ACP Case 中的被测模型绑定，随后仍调用
`test_workspace/run_acp_eval.py`，不会绕开既有 ACP 采集、Attempt 落盘或
agents-eval 效果评估逻辑。包含附件的数据集必须在弹窗中明确确认后才能启动。

## 基础任务验收口径

默认质量评测不再固定使用 180 秒；它与标准 ACP 入口共用总时限策略。
运行器从被测源码、解释器、配置及环境读取有效 `provider_stale_seconds` 和恢复次数，
默认总时限取 `max(2700, (恢复次数 + 2) × 模型等待秒数 + 60)` 秒。
这覆盖一次主请求及其恢复、一次结束检查，并为启动和协议通信预留 60 秒；
多步工具任务仍可能需要更长时间。不会降低生产模型等待设置。
时限覆盖 ACP 初始化到 prompt 终态；退出清理、快照和诊断写盘另计。

显式 `--timeout-seconds 180` 仍可用于短时限/SLO或故障测试；若不足上述预算，
stderr 提示 `constrained`，预算随 manifest、summary 和每个 attempt 的 run.json 保存。
读取运行时策略失败时明确标记 `unavailable`，不会猜测模型预算。
预算变化时重新创建 attempt；跨模型对照要求各运行的初始预算和退避策略一致。
重试 attempt 记录实际剩余预算，另以 `evaluation_timeout_budget` 保留原总预算，
不会把不同等待条件下的成功率、耗时混合比较。

### 429 退避与重试

默认 `--rate-limit-retries 2 --rate-limit-backoff-seconds 120`：只重试明确可重试的
LLM provider HTTP 429，且要求采集完整、没有工具调用、权限请求或已展示的回答。
每次使用新工作区、会话和不可变 attempt。不会重放已有工具副作用的任务，也不因
普通错误、超时或验收失败而自动重试。`--rate-limit-retries 0` 可关闭重试。

同一批次的 worker 共用冷却门，指数等待从 120 秒起、单次最多 600 秒；等待和
所有 attempt 共用该 case 的原总时限，不重新获得一份完整预算。持续 429 达到重试
上限或无法安全重放时停止启动后续排队 case，记录 `deferred_rate_limit`；已在执行的
任务继续采集。这个门只在当前批次内共享，不跨进程协调，也不能解除服务端配额。
底层 SDK 的短重试仍属于各 attempt；当前 ACP 错误未提供 Retry-After 时使用上述退避。

`cases/<id>/retry-history.json` 和 summary 的 `attempts` 保留本次调度的完整尝试链、
等待及总耗时，`initial_attempt_counts` 与 `attempt_counts` 分别列出本次调度的首试
和全部尝试计数。恢复后 case 最终状态可成功，但不能抹掉首试失败；质量验收始终遍历
所有历史 attempt，计费也应逐个独立会话汇总。`latest.json` 仅用于恢复索引。
显式重新运行必须创建新 attempt；旧证据不覆盖。

外层截止记录 `timeout_details.source=evaluation_deadline` 和 initialize/session_new/prompt 阶段；
模型持续无响应和结束检查超时分别使用 `LLM_PROVIDER_STALE_TIMEOUT`、
`TURN_COMPLETION_CHECK_TIMEOUT`。三者均保留为未验证交付。截止后收到的成功/取消响应
不能覆盖外层 timeout；缺少最终响应时 turn ID 使用已发送请求身份，
`turn_id_source=request` 明确其来源，不补造模型响应。

`quality_baseline.py` 按实际文件值、类型、查询范围和原样复制字节验收。
数字文件的读回可通过 `read_file` 或有成功执行证据的 Python（`execute_code`、
`bash` 中的 `python -c`）完成；不会因为工具不同直接判失败。
静态分析只识别直接执行的文件读取，不执行捕获的代码。无法确认的其他实现标记
`unverified`，交由独立诊断，而不是猜测通过。JSONL 约束检查返回的记录，
不会把工具内部为定位记录而扫描文件误判为整体读入模型上下文。

`q0-long` 还检查 `no_full_file_read`：成功执行的 Python 整读（包括 `read().splitlines()`、
`readlines()[n]`、Path 读取和文件句柄转 list）、shell 中的直接 cat、Python `-c` 或
here-document 都不能绕过约束。识别 `&&` 顺序链，并区分目标源文件与交付文件；
限定范围的 `read_file(offset, limit)`、工具内部扫描及校验和/计数不因此失败。
条件执行、动态代码、未知语言或不完整执行证据仍标记 `unverified`，这是有限静态验收，
不是任意程序的完备分析；仍需独立诊断。

任务总超时或 `TURN_COMPLETION_CHECK_TIMEOUT` 均表示尚未验证完整交付；
保留已收集的用量、耗时和可用产物检查，不能从分母中删掉这些尝试。
重新评分必须输出新的报告并保留其 oracle 哈希，不修改原始 attempt 和旧分数。

## 启动 Trace Viewer

安装 Viewer 依赖：

```bash
uv sync --project test_workspace/trace_viewer
```

启动服务：

```bash
uv run --project test_workspace/trace_viewer trace-viewer \
  --repo-root "$PWD" \
  --host 127.0.0.1 \
  --port 8000
```

本机访问 `http://127.0.0.1:8000/`。网页可启动限定数据集和模型的 ACP 评测，实际附件复制前必须确认披露。
显式绑定 `--host 0.0.0.0` 可供可信内网查看；远程启动还需 `--allow-remote-evaluations`，并由部署方配置访问控制。Viewer 不提供登录认证，不应公开到不受信任网络。
打开 Case 后的“效果指标”标签可查看评分与关键证据、性能耗时、成本，以及当前数据无法评估的指标。

详细规范见 [AGENTS.md](AGENTS.md)，组件说明见 [acp_eval/README.md](acp_eval/README.md) 和 [trace_viewer/README.md](trace_viewer/README.md)。

## 上下文优化基线（第 0 批）

上下文优化按批合入，每批同时对照原始基线 B0 和上一已通过版本 P。收益分两类，分开计量：

| 类别 | 指标 | 工具 | 是否调用模型 |
|---|---|---|---|
| 确定性 | 首轮 system、tools、messages 的 UTF-8 字节（逐工具拆分） | `test_workspace/request_footprint.py` | 否 |
| 行为 | 逐用例通过率、首轮/主调用输入 token、未命中缓存 token、轮数、耗时 | `quality_baseline run/check` + `test_workspace/paired_stats.py` | 是 |

### 确定性体积

`request_footprint` 在进程内驱动 ACP 适配器 `BoxACPAgent`，模型请求由 `httpx.MockTransport` 截获，不联网、不调用模型；做法与 `tests/test_main_input_budget.py` 相同。它测的是 provider 实际会收到的首个主请求（OpenAI 协议），固定条件：MCP、Skill、memory 关闭，不配置生图服务，ripgrep 视为可用，工作区路径和当天日期已归一化。Windows 上 bash 描述的是 PowerShell，因此快照只覆盖 POSIX。

```bash
uv run python -m test_workspace.request_footprint                         # 查看当前源码
uv run python -m test_workspace.request_footprint --output /abs/P.json    # 保存
uv run python -m test_workspace.request_footprint --compare /abs/P.json /abs/C.json
```

`tests/test_request_footprint.py` 把结果锁进 `tests/fixtures/request_footprint.json`。任何 system prompt、工具 schema 或首轮消息的改动都会以逐场景、逐工具的字节差值报错；有意改动后与提示词快照一起重新生成：

```bash
BOX_AGENT_UPDATE_PROMPT_SNAPSHOTS=1 uv run pytest tests/test_request_footprint.py tests/test_session_prompt_snapshots.py
```

字节是离线门禁。各 provider 的 tokenizer 不同，真实 `prompt_tokens` 以真实运行的 usage 为准。

### 专项用例包

| 包 | 用例 | 依赖 |
|---|---|---|
| `inputs/context_opt` | HTML 预览 4 条、CSV 校验 5 条 | 默认工具 |
| `inputs/context_opt_routing` | 网页 4 条、生图 4 条 | 评测 profile 需提供 `web_extract`、生图服务；缺失时由 A/A 暴露为未验证或稳定失败，不能当作行为退化 |

每类都含「应触发 / 相似但不该触发 / 第二轮才触发」三种输入；`split` 为 `dev` 的用于调试，`holdout` 的只在候选冻结后验收。`tests/test_context_opt_packs.py` 离线检查用例能被评测驱动解析、只用评测器已实现的判定、期望值由夹具数据推出。用例包的任何文件改动都会改变 `pack_sha256`，此前的运行全部不可比；需要改判定时，双方用新规则重跑。

HTML 预览只在当前轮次运行。两条启动预览的用例检查后台 Bash 和 `job_kill` 调用成功，且回复包含本机验证地址。页面是否能打开、关闭后端口是否释放，需要在候选 runtime 上做第三层验收。

### 冻结与 A/A

1. 冻结条件：同一提交、同一显式模型（`--model`，不用自动路由）、同一 `~/.box-agent/config/config.yaml`（其哈希进入比较上下文）、同一用例包。
2. 每个包跑两组 A/A，各至少 3 次，交错执行；每次运行目录按顺序记下：

```bash
PACK=test_workspace/inputs/context_opt
uv run python -m test_workspace.quality_baseline run --model <MODEL> --pack "$PACK" \
  $(python3 -c "import json,sys;print(' '.join('--case-id '+json.loads(l)['id'] for l in open(sys.argv[1])))" "$PACK/dataset.jsonl")
```

3. 标定：每个用例分为 `stable_pass` / `stable_fail` / `flaky`，并按 A/A 配对差值的标准差给出检测某个最小改善值所需的配对数：

```bash
uv run python -m test_workspace.paired_stats calibrate --pack "$PACK" \
  --group-a /abs/a1 /abs/a2 /abs/a3 --group-b /abs/b1 /abs/b2 /abs/b3 \
  --min-effect main_calls=1 --min-effect first_prompt_tokens=500 --output /abs/calibration.json
```

### 每批放行

看候选结果前，先写下预登记文件：

```json
{
  "batch": "2A",
  "primary_metric": "footprint:acp_general_chat.system_bytes",
  "min_effect": 1000,
  "beneficiary_cases": [],
  "critical_cases": ["t-tail-error-compute", "t-inplace-append", "h-serve-for-user"],
  "noninferiority_margin": 0.15,
  "min_pairs": 3,
  "max_pairs": 10
}
```

`primary_metric` 可以是 `footprint:<场景>.<字段>`（按精确差值判定），也可以是 `paired_stats.METRICS` 中的行为指标（配对差值 bootstrap 区间上界 < 0 且改善 ≥ `min_effect`），或 `pass_rate`。

```bash
uv run python -m test_workspace.paired_stats gate --pack "$PACK" --prereg /abs/prereg.json \
  --calibration /abs/calibration.json --b0 /abs/b0-runs... --p /abs/p-runs... --candidate /abs/c-runs... \
  --footprint /abs/P.json /abs/C.json
```

判定顺序：关键用例任何失败为 `block`；A/A 中稳定通过的用例在候选中失败为 `investigate`（同条件配对复测）；波动用例汇总后下降超过容差，或区间显著为负，为 `defer`；主指标已证明为 `accept`，未到 `max_pairs` 为 `continue_sampling`，否则为 `not_proven`。B0、P、C 三方须通过 `quality_baseline` 的同条件校验（运行器、判定器、用例包、profile、超时预算一致），否则拒绝比较。成对指标按运行目录的顺序配对，第 i 个基线目录对第 i 个候选目录；usage 缺失记为未知，并报告被丢弃的配对数。

## Tool / Skill / MCP 缓存评测

CI 离线检查与手动真实 ACP 缓存评测见 [context_cache](inputs/context_cache/README.md)。手动入口：

```bash
uv run python -m test_workspace.context_cache run --model sn-kimi-k3-p
```

结果保留逐次 usage、加载后下一条请求、原始 ACP 证据和源码/样本指纹，可显式指定只读基线比较。普通 CI 不调用模型。

### 表格处理与数值文案回归

`tests/test_table_execution_gate.py` 检查原始 CSV/TSV 的完整校验证据必须先于
Python、Shell 或子任务执行；读表头、读取 Skill、发现工具仍可继续。原地修复、
诊断、删除、替换、移动沿用各自声明的契约，最终文件状态仍由完成门禁检查。
禁用完成检查的特殊运行不参与该门禁。此约束不分析任意 MCP 工具内部的数据流。

`tests/test_table_quality_eval.py` 与 `test_workspace/table_quality.py` 提供离线验收：
逐项检查样本要求的派生指标、负号、百分比单位、重复/缺失项，并列出正文中无法
映射到计算结果的小数。已知数字出现在别的句子里不代表那句话正确；仍须独立
诊断语义、整数计数、单位和真实 PPT 产物，不能把工具成功或 JSON 总额正确当成
整份报告正确。上述测试已进入普通 CI 和 `--context-cache-only` 检查。

真实评测继续只走 `run_acp_eval.py` 的多轮 ACP 入口。对照应固定相同数据、Skill、
模型配置与任务序列，封存改前/改后源码，分别报告协议完成率、产物正确率、执行
顺序和缓存命中率。增加派生数值要求时，两组必须同时更新样本；旧轮次的原始
结果保持不变，不能与新样本直接计算提升比例。
