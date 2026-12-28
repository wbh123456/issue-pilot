# IssuePilot Resolver · Day 2 实施设计

> 开发前设计，对应 [Resolver v1.0 §5–7](IssuePilot-Resolver-Design.md) 的 D2.1–D2.3。代码起点为主仓库 Day 1 提交 `d83d4e5`，示例使用 Benchmark v4 `f7dbd4000d94dc5aab3835698dc3cb3bbd3eabc7`。下文新增接口、测试和运行结果均为实施约定或验收预期，不是实测记录。

**今天要证明，模型只拿到 Issue 原文和公开仓库，就能先复现、再修复，并交付一份不需要模型即可复验的补丁。** 最重要的反例是 `issue-011`：如果只修好价格，公开的优惠券测试会通过，但冻结的库存检查必须拦住交付。

| 顺序 | 时间 | 先写的测试 | 完成条件 |
|---|---:|---|---|
| D2.1 共享循环 | 2h | `test_loop.py`、`test_policy.py` | V0–V2 的调用与返回契约不变；复现阶段即使收到编辑调用也不会写文件；所有阶段共用预算 |
| D2.2 复现与修复 | 3h | `test_controller.py`、`test_controller_docker.py` | 脚本模型能跑通 002；011 首轮只修价格被拒，第二轮保留首轮改动，最多重试一次 |
| D2.3 命令与交付 | 2h | `test_resolve_cli.py`，扩展 `test_replay.py` | `resolve` 能封存成功和失败记录；真实模型各跑一次 002、011，至少一份 `VERIFIED` 在新进程得到 `REPLAY_PASS` |

今天只支持 `view="local"`，公开测试可读。延续 [Day 1](IssuePilot-Resolver-Day1-Implementation.md) 的独立 pytest 模块，不实现仅引用已有测试的复现方式。保留旧 `solve`、`compare`、LangGraph 和 `verify`。遮蔽、`resolve-bench`、恢复完整测试集与独立评分留给 Day 3。今天不产生 `RESOLVED`。

## 1. 先固定能判对错的两条执行轨迹

先运行 [Day 1 的候选矩阵与无密钥重放](../tests/resolver/test_replay.py)。确认手写驱动能区分正确求和、错误求和与破坏 average 的候选，再用脚本模型替换驱动里提出测试、改源码的部分。脚本只返回 SDK 风格的消息和工具参数，不能直接写 `work.edit`、构造 `FrozenRepro` 或指定验证结果。

### 1.1 002：最短成功路径

输入为 `/calc/sum?start=1&end=5 returns 10, expected 15`。脚本依次查找路由、读取相关代码、提交带 `sum_1_to_5` 标记的独立断言。原版 B 的目标在 `call` 阶段因 `10 != 15` 失败后，宿主才开放编辑。脚本执行一次唯一替换，查看差异并提交。宿主把完整候选应用到干净 B 得到 P，调用 Day 1 验证器。

断言事件顺序为 `repro_frozen < first_edit < candidate_saved < verified < sealed`，用递增事件序号判断先后，时间戳只用于计算耗时。核对 `fix.patch` 与 `attempts/01.patch` 字节相同。再让脚本只回复“已修复”，未编辑时必须得到 `FAILED / NO_PATCH`。

### 1.2 011：证明部分修复不会被当作完成

[Issue 原文](../eval/dataset.json)有两个独立诉求。v4 的[公开测试](https://github.com/wbh123456/issue-pilot-benchmark/blob/f7dbd4000d94dc5aab3835698dc3cb3bbd3eabc7/tests/test_orders_coupon_refund.py)只断言金额。[路由](https://github.com/wbh123456/issue-pilot-benchmark/blob/f7dbd4000d94dc5aab3835698dc3cb3bbd3eabc7/app/main.py)把取消对应的操作命名为 `refund`，没有 `/cancel`。用两个顶层测试函数分别登录和下单，保留项目根 `conftest.py` 的逐例状态重置。

| 冻结目标 | 准备与业务断言 | 原版 B | 只修折扣 P1 | 再修库存 P2 |
|---|---|---|---|---|
| `test_coupon_once` | `POST /orders`，一个 `widget`，单价 10，数量 1，`SAVE10`；请求成功后断言 `total == 9.0` | 8.1，FAIL | PASS | PASS |
| `test_stock_restored` | `GET /inventory/widget` 记录 S；独立下单后确认 S−1；`POST /orders/{id}/refund` 成功且 `refunded` 为真，再断言库存回到 S | 仍为 S−1，FAIL | FAIL | PASS |

库存用例不要断言金额。登录、下单、扣减或退款失败时，不能把准备步骤的失败当作最终库存断言命中。每个业务断言使用独立消息标记。

脚本首轮只删除 [下单逻辑](https://github.com/wbh123456/issue-pilot-benchmark/blob/f7dbd4000d94dc5aab3835698dc3cb3bbd3eabc7/app/orders.py)中重复的折扣调用。`old_str` 要包含两次调用及相邻上下文，单行会命中两次。验证结果须为 `FAIL / REPRO_STILL_FAILS`，失败目标只剩库存。分三组断言：

1. `patch_attempts=1`：保留首轮检查和候选，退出 1，无 `fix.patch`。
2. 允许重试，脚本不再改动就提交：第二份候选哈希相同，`FAILED / NO_PROGRESS`，不再启动验证容器。
3. 允许重试，脚本在首轮源码上补齐退款后的库存恢复：第二份补丁能单独应用到 B，同时包含两处修复。两条目标、公开回归与 lint 均满足 Day 1 门槛后才交付。

这组测试证明**已冻结的两条断言**能拦住部分修复，不能证明模型一定会提出两条断言。真实运行时单独审查症状覆盖；若漏掉库存，原样记录缺口，不替模型补测试后再计成功。题号、脚本答案和上述表格仅供 harness 测试使用，不进入生产提示或 benchmark。

## 2. D2.1 · 提取共享循环，保留旧入口

### 2.1 先锁住 `run_agent`（约 35 分钟）

以 [TestV0Seam](../tests/test_graph.py) 和 [V2 测试](../tests/test_graph_v2.py) 为起点。在 `tests/resolver/test_loop.py` 中让假客户端依次返回多工具调用、非法 JSON、无工具的最终文本。每次 `create()` 时深拷贝请求；现有循环会继续向同一 `messages` 列表追加内容。

- 对比 [agent/loop.py](../agent/loop.py) 的系统提示、`Fix this issue:`、可选 `Workflow context:`、`tool_choice="auto"` 和温度。V0/V1 默认六个工具，V2 仍由调用方传入工具和检索开关。
- 固定工具顺序、`tool_call_id`、错误消息、`reporter.tool()`、`file_reads` 及 token 累计。保留 `completed`、`max_steps` 两种旧终止语义，覆盖无 usage 和到步数上限。
- 旧返回键精确为 `final_answer, termination, steps, tool_call_count, file_reads, prompt_tokens, completion_tokens, tokens, latency, trajectory, messages`。耗时只断言非负，不能给旧记录加入 Resolver 状态或客户端对象。

再在同文件提取 `run_loop`，由 `run_agent` 作为兼容包装。下列是拟议接口，`agent` 层不导入 `resolver`：

```python
def run_loop(*, client, model, messages, tool_schemas, dispatch,
             max_steps, budget=None, stop_condition=None, progress=None): ...
```

循环只负责请求模型、解析调用、追加消息、记账与按信号停止。旧包装继续绑定 `execute_tool` 和旧异常处理。新路径由 Controller 注入阶段提示、允许的 schema 和分发器。分发器返回工具文本和可选的停止信号；测试源码、候选字节等保留在宿主状态中。策略拒绝、预算耗尽和基础设施故障必须能退出循环，不能被旧的 `except Exception` 变成普通工具反馈。

### 2.2 把权限落实到每一次调用（约 50 分钟）

新增 `resolver/tools.py`。按阶段从同一张允许表生成 schema 并校验实际调用。严格检查 JSON 对象、字段集合、类型与长度，拒绝额外参数。即使模型自行构造了未展示的工具名，也不能落入[旧分发器](../agent/tools/execute.py)。

| 工具 | REPRODUCE | REPAIR | 宿主行为 |
|---|---|---|---|
| `list_files`、`read_file`、`grep_code` | B | edit | 只在 `work.entries` 的公开路径及其父目录内查找，结果使用相对路径 |
| `run_tests(selector)` | `public` 或已知公开节点 | 另允许 `frozen` 或已知冻结节点 | 调用 `CheckCollector`，返回限长摘要。未知节点和任意命令行参数均拒绝 |
| `submit_repro(source, targets, controls, evidence, markers)` | 允许 | 禁止 | 只接收独立模块内容和声明，结束本批，交由宿主在 B 验证 |
| `edit_file(path, old_str, new_str)` | 禁止 | 允许 | 冻结后仅替换 `work.edit` 中唯一匹配的一段源码 |
| `git_diff()`、`submit_patch()` | 禁止 | 允许 | 前者只供查看；后者是结束信号，不接收模型提供的 patch 或路径 |

**批内顺序。** 按响应顺序逐个检查并执行。收到有效提交信号就结束当前批，剩余调用记 `skipped_after_submit`，不得执行。下一阶段重新组装消息与工具列表，不把缺少工具回复的半截会话发回 SDK。测试同时覆盖 `[submit_repro, edit_file]`、`[edit_file, submit_repro]` 和 `[submit_patch, edit_file]`，分别断言后项跳过、首项越权失败、候选不含提交后的改动。

**文件边界。** 复用 [路径校验](../resolver/contracts.py) 和 `work.entries`。拒绝绝对路径、盘符、`..`、链接、`.git`、凭据及清单外路径。读、列目录、搜索都执行同一过滤。编辑再要求文件位于 `source_roots` 内，是已跟踪的 UTF-8 `.py` 普通文件。禁止 `content`、新建、删除、写测试或配置；`old_str` 不能为空，零次或多次匹配返回可纠正的错误且文件不变。

[旧编辑器](../agent/tools/filesystem.py)支持整文件写入，而且文本模式会转换换行。新路径按原始字节保留未修改部分及原换行，测试 LF、CRLF 和 Windows 路径。提交时仍由 `Workspace.export_checked_diff()` 复查整个工作树。空差异在预览时显示“暂无修改”，在提交时才是 `NO_PATCH`，不要把其他 `WorkspaceError` 一并吞掉。

**运行检查。** [CheckCollector](../resolver/checks.py) 当前只运行完整公开套件或完整独立模块。首版对已知 node ID 先校验归属，再执行对应整组并只展示所选节点，明确告知实际执行范围。不要把模型输入拼进 argv。探索性运行不覆盖 B 的证据，也不能代替后续干净副本验证。

### 2.3 一次运行共用一份预算（约 35 分钟）

在 `resolver/budget.py` 新增 `SharedBudget`，持有 [BudgetClock](../resolver/checks.py) 和可变用量计数；原 `Budget` 仍是不可变配置。读完 profile 即启动时钟，同一个 `clock` 传给 `CheckCollector`。不得在切换阶段、修订复现或重试时重新构造。

- [默认配置](../profiles/benchmark.toml)：24 次模型调用、100,000 tokens、总时长 900 秒、单条检查 60 秒。复现提交和候选各取 `min(配置值, 2)`，允许配置收紧到 1。
- 请求前检查剩余时间、调用数及含工具定义的输入估算，限制最大输出和请求超时。发送前记一次调用；仅新路径关闭 SDK 隐式重试，避免一次计数对应多次请求。返回后先按 usage 扣输入与输出，缺失时保守估算并标记 `estimated`，再分发工具。
- 最后一次允许的响应仍可提交候选；没有模型调用额度不妨碍宿主继续验证。若实际 token 已超限或总时间已用尽，停止后续操作，记 `NEEDS_HUMAN / BUDGET_EXHAUSTED`。单独命令超时且总时间尚有余额为 `INFRA_ERROR`。
- 测试用假时钟和固定 usage，覆盖跨阶段累计、最后一次响应、缺失 usage、模型请求超时与 Docker 超时。独立 `verify` 另起时钟，不改生成计数。

## 3. D2.2 · Controller 主流程

新增 `resolver/controller.py`，在 [contracts.py](../resolver/contracts.py) 增加 `ResolveResult`，至少返回 `status, reason, bundle_dir, candidate_sha256, counters, exit_code`。复用现有 `ResolveRequest`、`ReproSpec`、`FrozenRepro`、`CollectedChecks` 和 `Verification`。Controller 不导入 `eval`，不接受题号、目标文件列表、逐题命令或评分结果。

### 3.1 PREPARE：建立一次公开基线（约 30 分钟）

调用层用 `load_profile`、`resolve_base` 和 `open_workspace(..., out=...)` 固定输入。宿主保存原仓库路径和输出路径，模型只看 Issue、阶段、公开证据、剩余预算和工具。以下为编排示意：

```python
image_id = resolve_image_id(req.profile)
checks = CheckCollector(req.profile, image_id=image_id,
                        clock=budget.clock, work_root=work.temp_root)
reg = checks.run_regression(work.check_copy_from_base())
lint = checks.run_lint(work.check_copy_from_base())
require_usable_baseline(reg, lint, budget)
```

先区分全局超时，再拒绝报告不完整、收集错误、空套件或配置了 lint 却缺少结果。`parse_pytest_report` 对带收集错误的报告可能仍给出 `complete=True`，因此要单独看 `collection_errors`。已有用例失败、pytest 退出 1 或已有 Ruff 诊断不直接阻塞；未配置 lint 按 `NOT_CONFIGURED` 处理。预检失败时模型调用数应为零。

### 3.2 REPRODUCE：提交、验证、冻结（约 65 分钟）

提示模型先列出独立症状，再为每项给出可观察行为与公开依据。每个目标用一个普通顶层 `def test_*`，避免参数化或测试类与现有采集器的函数名核对不一致。宿主固定路径为 `tests/_resolver/test_repro.py`。下面是一份可用于脚本模型的参数示例：

```json
{
  "source": "from fastapi.testclient import TestClient\nfrom app.main import app\n\ndef test_sum_contract():\n    with TestClient(app, raise_server_exceptions=False) as c:\n        r = c.get('/calc/sum?start=1&end=5')\n        assert r.status_code == 200\n        assert r.json()['result'] == 15, 'sum_1_to_5'\n",
  "targets": ["tests/_resolver/test_repro.py::test_sum_contract"],
  "controls": [],
  "evidence": {"tests/_resolver/test_repro.py::test_sum_contract": "Issue: start=1, end=5 expected 15"},
  "markers": {"tests/_resolver/test_repro.py::test_sum_contract": {"message": "sum_1_to_5"}}
}
```

1. 每次实际处理 `submit_repro` 先扣一次提交额度，包括无效声明。校验非空源码、目标非空、ID 唯一、目标与保护用例互斥、每个声明有依据。限制 ID 为固定模块下的测试函数。禁止模型指定输出路径、命令或插件。
2. [Day 1 的 `_marker_matches`](../resolver/verify.py) 在没有 marker 时接受普通 `AssertionError`。模型入口应要求每个目标提供非空、互不重复的消息标记，宿主固定 `FailureMarker(phase="call", type="AssertionError", file="test_repro.py", message=...)`。拒绝显然无条件失败或以读取实现文本代替业务行为的测试。标记只能定位断言，不能自动证明需求理解正确。
3. 用 `checks.run_repro(work.check_copy_from_base(), spec)` 运行。生成模块只在一次性副本物化，不写入 `base`、`edit` 或原仓库。先分流预算耗尽和报告丢失等环境错误，再调用 `validate_repro(spec, before)`。声明与采集集合相同，所有保护用例 PASS，至少一个目标在指定业务断言失败，其余目标只能 PASS 或同样命中预期失败。
4. 声明错误、生成模块自身的收集错误、导入失败、setup 失败、跳过、无关异常或全部目标已通过，记为可修订的复现失败。第一次失败把原因和公开摘要发回同一阶段；第二次仍失败则 `NEEDS_HUMAN / REPRO_FAILED`。报告缺失、容器故障或预算耗尽不占用“再给一次机会”的语义，按原错误类别停止。
5. 冻结后记录源码哈希、失败指纹、事件序号和单调时间。此后 `submit_repro` 一律拒绝。复现文件不得进入回归集合。

### 3.3 REPAIR 与 VERIFY：导出、重放、最多一次重试（约 55 分钟）

修复阶段提示保留 Issue、冻结证据摘要、关键文件、最近失败和增量 diff，丢弃重复日志。模型可编辑、跑 `frozen` 或公开用例、查看差异并 `submit_patch`。无工具调用且 edit 相对基线已有合法差异时，宿主仍导出候选；没有差异则 `FAILED / NO_PATCH`。

```python
feedback, last_hash = None, None
for attempt in (1, 2):
    repair(...)
    patch = work.export_checked_diff()
    save_attempt(attempt, patch)
    if last_hash is not None and patch.sha256 == last_hash:
        return finish("FAILED", "NO_PROGRESS")
    check = verify_candidate(work, baseline, proof, patch, checks)
    if check.outcome == "PASS":
        return publish_verified(patch, proof, check)
    if check.outcome in {"REVIEW", "ERROR"}:
        return finish(...)
    if attempt == 2 or not actionable(check):
        return finish("FAILED", check.reason)
    last_hash, feedback = patch.sha256, public_delta(check)
```

可行动失败仅包括 `REPRO_STILL_FAILS`、`NEW_REGRESSION`、`NEW_LINT`、`CONTROL_FAILED` 和可纠正的 `PATCH_REJECTED`。`COLLECTION_REGRESSION`、节点集合变化、lint 歧义或不稳定结果分别按失败或待确认停止。第二轮从当前 `edit` 继续改，导出的 diff 仍相对原版；禁止把复现测试改成迁就补丁。验证必须在干净副本上进行，不能信任修复阶段的探索性 `run_tests`。

外层把预算耗尽映射为 `NEEDS_HUMAN`，越权或无补丁映射为 `FAILED`，镜像、容器、报告 I/O 故障映射为 `INFRA_ERROR`。无论成败都写最后状态，并在 `finally` 中清理工作区。对相同输入出现冲突结果时转人工。

## 4. D2.3 · `resolve`、运行包与报告

### 4.1 命令（约 25 分钟）

在 [cli.py](../cli.py) 注册：

```text
python cli.py resolve --repo PATH --base REV --issue-file PATH --profile PATH --out PATH [--model ID]
```

`--base` 可接受 `HEAD`，启动时立即解析为完整提交。`--out` 必须不存在或为空，且位于输入仓库外。只有 `resolve` 的生成阶段创建模型客户端。`verify` 继续走现有无密钥分支。`resolve` 缺参或输入错误映射为退出码 3，旧命令的 argparse 行为保持不变。

| 宿主状态 | 退出码 | 含义 |
|---|---:|---|
| `VERIFIED` | 0 | 冻结复现、公开回归、lint 与干净重放通过，已写 `fix.patch` |
| `FAILED` | 1 | 确认未通过，例如 `NO_PATCH`、`NO_PROGRESS`、`REPRO_STILL_FAILS` |
| `NEEDS_HUMAN` | 2 | 无法复现、结果需复核或预算耗尽 |
| `INFRA_ERROR` | 3 | 输入、镜像、容器或报告故障 |

### 4.2 运行包补齐 Day 1 未写的字段（约 30 分钟）

继续使用 [artifacts.py](../resolver/artifacts.py) 的 `save_attempt` 与 `seal_bundle`。Day 2 增补：

| 相对路径 | 写入内容 |
|---|---|
| `manifest.json` | 在 Day 1 字段上增加 `model`、实际用量、阶段事件、终止原因。生成阶段模型不可读该文件 |
| `trace.jsonl` | 每步工具事件、调用用量、耗时。剔除密钥 |
| `report.md` | 问题、证据、修了什么、如何复验、未覆盖边界。失败时列出最后阻塞点和可执行的下一步 |
| `attempts/01.patch`、`attempts/02.patch` | 每轮完整候选。禁止按隐藏结果挑选 |
| `fix.patch` | 仅 `VERIFIED` 写入，且与通过验证的最后一份候选逐字节相同 |

失败目录同样封存，但不写 `fix.patch`。没有清单的中断目录不能复验。独立 `verify` 仍只接受完整的 `VERIFIED` / `local` 包，通过标准与 Day 1 相同。

### 4.3 端到端验收（约 25 分钟）

单测用临时小仓库、脚本模型和假检查器。真实 v4 测试标记 `@pytest.mark.docker`。脚本模型测试不得读取 gold。真实模型运行前确认本机已配置密钥；没有密钥时，工程验收仍以脚本模型和 Docker 负例为准，真实模型结果标为待验证。

| 建议测试名 | 运行方式 | 最小断言 |
|---|---|---|
| `test_legacy_run_agent_contract` | 单测 | 旧提示、工具集合和返回键不变 |
| `test_repro_phase_cannot_edit` | 单测 | 复现阶段的 `edit_file` 在写入前失败，edit 字节不变 |
| `test_shared_budget_across_phases` | 单测 | 复现与修复累计同一计数，重试不重置 |
| `test_scripted_issue_002` | 单测或 Docker | 冻结早于首次编辑，成功包可被 `load_verified_bundle` 读取 |
| `test_scripted_issue_011_partial_fix` | Docker | 只修价格得到 `REPRO_STILL_FAILS`；补齐库存后才 `VERIFIED` |
| `test_resolve_cli_without_touching_repo` | 单测 | 原仓库 HEAD、索引和文件内容不变 |

以下命令供实现后从主仓库根执行。Windows 上若 `python` 指向商店占位程序，改用 `py -3`。禁止用 `solve` 或 `compare` 准备工作区。

```powershell
py -3 -m pytest tests/resolver tests/test_graph.py tests/test_graph_v2.py tests/test_subprocess_audit.py tests/test_sandbox.py -q -m "not docker"
py -3 -m pytest tests/resolver -q -m docker
py -3 cli.py sandbox doctor --require-image
```

真实模型演示命令形如：

```powershell
py -3 cli.py resolve --repo ../issue-pilot-benchmark --base f7dbd4000d94dc5aab3835698dc3cb3bbd3eabc7 --issue-file issue.md --profile profiles/benchmark.toml --out runs/demo-002
py -3 cli.py verify --repo ../issue-pilot-benchmark --run runs/demo-002
```

开发只使用 002 和 011。至少一题 `VERIFIED` 且独立复验通过，另一题记录失败点。没有 Docker、未安装 observer、缺少 v4、缺少模型密钥或测试全部跳过时，将对应验收标为待验证。

## 5. Day 2 交接清单

- [ ] 旧 `run_agent`、V0–V2 工具集合和返回字段保持不变。
- [ ] 复现阶段无法改文件；冻结前不能 `edit_file`；同批提交后的剩余调用未执行。
- [ ] 预算跨阶段累计。最多一次复现修订、一次修复重试。
- [ ] 脚本模型跑通 002。011 只修价格被库存检查拦住；第二轮补丁相对原版包含两处修复。
- [ ] `resolve` 不改原仓库。成功包可在无密钥新进程得到 `REPLAY_PASS`。失败包无 `fix.patch`。
- [ ] 没有修改 benchmark、引入 eval 依赖或接入隐藏测试。今天的结果不记为 `RESOLVED`。

Day 3 可在同一 Controller 上增加遮蔽视图、`resolve-bench` 和独立评分。若时间不足，先延后报告排版和真实外仓，保留阶段权限、复现冻结、原仓保护和独立重放作为进入 Day 3 的条件。
