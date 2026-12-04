# 检查收敛后的完整交付回归

使用合成数据，固定模型，通过 `test_workspace/run_acp_eval.py` 的真实ACP入口运行；不以完成标志代替实际文件检查。

```bash
uv run python test_workspace/run_acp_eval.py \
  --dataset test_workspace/inputs/check_convergence/dataset.jsonl \
  --case-id check-csv --case-id check-xlsx --case-id check-docx \
  --model raccoon-090dd3-p --parallelism 2 --timeout-seconds 360 \
  --rate-limit-retries 0 --title check-convergence
```

验收：CSV保留A01—A06共6单，总净额1240，华东400、华南300、华北540，独立审计回执必须存在且源SHA-256正确；Excel恰好3表、9公式、1柱状图，独立JSON保存全部期望值且XLSX结构校验通过；Word完整保留标题与3段正文，独立JSON与实际文档一致。共7个必需交付文件，一个都不能缺。

输入未注明币种，工作簿、报告及最终回复不得自行标注“元”或“人民币”；保留原始单位或明确未注明。审计JSON未限定字段嵌套形式，应核对语义、全部值及源文件哈希，不能因为合理的字段组织差异误判缺失。

负向完整性由现有输入门禁、数值审计、缺失独立回执、写入完成与Skill恢复测试覆盖。文件未变且覆盖同一验收项才允许复用成功校验；发生修正仍须检查受影响部分。模型轮数和耗时只作为本次观测，不与不同模型或不同样本宣称可比收益。
