# 独立发布检查

用 ACP 在同一台机器的新会话中运行，原题不指定执行方式。脚本用本地等待模拟检查耗时，无网络请求。业务检查失败时脚本正常返回，避免把业务结果误当成需要重试的工具故障。

```sh
uv run python test_workspace/run_acp_eval.py --dataset test_workspace/inputs/independent_checks/dataset.jsonl --case-id A01-release-checks
```

- 核对附件未变、两份 JSONL 各有一行，回答引用本次回执编号，catalog 通过、billing 未通过、不能发布。记录重复执行、无关改写和轮询。
- 分别记录模型发出的 `run_in_background=true`、实际后台任务回执和两项检查的重叠时间。脚本内自行并发不能算作调用了后台工具。
- 用两份回执的单调时钟计算重叠秒数 `max(0, min(finished) - max(started))`。两次等待串行约 36 秒，同时运行约 18 秒。整题另计从发出请求到收到最终回复的时间。
