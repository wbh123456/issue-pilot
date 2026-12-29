# resolve-bench

Mode: autonomous
Model: deepseek-v4-flash
Image: sha256:5404cb26278ef97ed6b6c374b39b678c9f6735d41967716370c7e4b09231e748
Base: f7dbd4000d94dc5aab3835698dc3cb3bbd3eabc7
Budget tokens per task: 200000
Prompt: d57e711f6aa43e2a5517dec3ff2023268ceac0ae77f359a0d51cd555156d43f9
Profile: 738904b6dd648c8b5a12b4d21ba1564c931f00224940f10a55c6fead7d86f319

## Metrics

- 有效复现（机械，待人工复核）: 1/1
- 解决率: 1/1
- 误放: 0/1
- 重放通过: 1/1
- 已交付补丁中的新增回归: 0 / 1
- 全部输入输出 tokens: 147234
- 每解一题成本: 147234
- 重试净收益: 0（改对 0，改坏 0，有编辑重试 0）

## Tasks

| task | repeat | score | reason | replay | target | gold | regressions | tokens |
|---|---:|---|---|---|---|---|---:|---:|
| issue-012 | 1 | RESOLVED | RESOLVED | REPLAY_PASS | pass | pass | 0 | 147234 |

## Acceptance

这一批不是六题自主验收，不对照 5/6 与 3/6。
第二种目录布局只说明遮蔽规则，不是真实外仓验证。
