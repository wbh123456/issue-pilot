# resolve-bench

Mode: autonomous
Model: deepseek-v4-flash
Image: sha256:5404cb26278ef97ed6b6c374b39b678c9f6735d41967716370c7e4b09231e748
Base: f7dbd4000d94dc5aab3835698dc3cb3bbd3eabc7
Budget tokens per task: 200000
Prompt: 907efd25a6a1551cb011b1263fbf2ae1bd92ac7b6c847307d657dd70c7692e43
Profile: 738904b6dd648c8b5a12b4d21ba1564c931f00224940f10a55c6fead7d86f319

## Metrics

- 有效复现（机械，待人工复核）: 1/1
- 解决率: 0/1
- 误放: 1/1
- 重放通过: 1/1
- 已交付补丁中的新增回归: 0 / 1
- 全部输入输出 tokens: 92987
- 每解一题成本: N/A
- 重试净收益: 0（改对 0，改坏 0，有编辑重试 0）

## Tasks

| task | repeat | score | reason | replay | target | gold | regressions | tokens |
|---|---:|---|---|---|---|---|---:|---:|
| issue-008 | 1 | UNRESOLVED | GOLD_FAILED | REPLAY_PASS | pass | fail | 0 | 92987 |

## Acceptance

这一批不是六题自主验收，不对照 5/6 与 3/6。
第二种目录布局只说明遮蔽规则，不是真实外仓验证。
