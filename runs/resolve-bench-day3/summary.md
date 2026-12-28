# resolve-bench

Mode: autonomous
Model: deepseek-v4-flash
Image: sha256:5404cb26278ef97ed6b6c374b39b678c9f6735d41967716370c7e4b09231e748
Base: f7dbd4000d94dc5aab3835698dc3cb3bbd3eabc7
Budget tokens per task: 200000
Prompt: d57e711f6aa43e2a5517dec3ff2023268ceac0ae77f359a0d51cd555156d43f9
Profile: 738904b6dd648c8b5a12b4d21ba1564c931f00224940f10a55c6fead7d86f319

## Metrics

- 有效复现（机械，待人工复核）: 3/6
- 解决率: 2/6
- 误放: 1/3
- 重放通过: 3/3
- 已交付补丁中的新增回归: 0 / 3
- 全部输入输出 tokens: 530927
- 每解一题成本: 265463
- 重试净收益: 0（改对 0，改坏 0，有编辑重试 0）

## Tasks

| task | repeat | score | reason | replay | target | gold | regressions | tokens |
|---|---:|---|---|---|---|---|---:|---:|
| issue-001 | 1 | RESOLVED | RESOLVED | REPLAY_PASS | pass | pass | 0 | 59928 |
| issue-003 | 1 | RESOLVED | RESOLVED | REPLAY_PASS | pass | pass | 0 | 35437 |
| issue-008 | 1 | UNRESOLVED | GOLD_FAILED | REPLAY_PASS | pass | fail | 0 | 146157 |
| issue-012 | 1 | UNRESOLVED | NO_CANDIDATE | - | na | na | 0 | 6364 |
| issue-015 | 1 | UNRESOLVED | NO_CANDIDATE | - | na | na | 0 | 88720 |
| issue-016 | 1 | UNRESOLVED | NO_CANDIDATE | - | na | na | 0 | 194321 |

## Acceptance

六题已完整计分。机械有效复现 3/6，人工复核仍待定，不能记成至少 5/6。
解决 2/6，目标至少 3/6：未达到。
已交付补丁重放 3/3。误放 1/3。新增回归 0/3。交付质量：未达到。
质量目标未全部达到。
第二种目录布局只说明遮蔽规则，不是真实外仓验证。
