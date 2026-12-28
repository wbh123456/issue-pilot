# IssuePilot Resolver 改造设计

**v1.0 · 设计提案 · 2026-12-25**　单人开发，3 天约 21 小时。面向本地 Python 项目，首个验证对象是 IssuePilot Benchmark v4。

> **决策摘要**　沿用 `issue-pilot` 仓库，保留 V0、V1、V2 和现有命令。新增 `resolve`、`verify` 和 `resolve-bench` 三个入口，共用一个可注入工具的 ReAct 循环。先在原版证明问题存在，再允许编辑。交付物是一份可在干净副本上独立复验的源码补丁。

**实现起点**　[主仓库 e1dcc16](https://github.com/wbh123456/issue-pilot/tree/e1dcc1674fc127248167ee1313da8ca9a8b86fc1) · [基准仓库 f7dbd40](https://github.com/wbh123456/issue-pilot-benchmark/tree/f7dbd4000d94dc5aab3835698dc3cb3bbd3eabc7)。Day 1–3 已实现。第 7.4 节记录六题实测；质量目标和真实外仓验证尚未达到。

## 1. Background · 背景

当前 IssuePilot 围绕固定数据集比较三种流程。V0 用 ReAct，V1 增加规划、验证和重试，V2 再增加混合检索。已有模型客户端、路径受限的工具、Docker 执行器和隐藏评分器，可以继续使用。新需求出现在开发者手里只有仓库与一段故障描述时。

| 当前行为与证据 | 用于真实仓库时的问题 | 本次改动 |
|---|---|---|
| [旧 runner](https://github.com/wbh123456/issue-pilot/blob/e1dcc1674fc127248167ee1313da8ca9a8b86fc1/eval/runner.py) 按题读取测试命令，[reset_repo](https://github.com/wbh123456/issue-pilot/blob/e1dcc1674fc127248167ee1313da8ca9a8b86fc1/eval/repository.py) 对目标目录执行 reset 和 clean | 真实 Issue 往往没有逐题命令，重置工作区会危及本地改动 | 新入口从固定提交导出临时副本，任务配置只描述项目 |
| [run_agent](https://github.com/wbh123456/issue-pilot/blob/e1dcc1674fc127248167ee1313da8ca9a8b86fc1/agent/loop.py) 固定系统提示与工具分发，结束信号是模型不再调用工具 | 缺少可强制执行的先复现后编辑约束 | 提取共享循环，由宿主控制阶段和授权 |
| [现有验证器](https://github.com/wbh123456/issue-pilot/blob/e1dcc1674fc127248167ee1313da8ca9a8b86fc1/agent/nodes/verify.py) 同时检查目标测试、Ruff 和补丁有效性 | 仓库旧问题可能拦住正确补丁，症状测试也会漏掉错误 | 保留原版检查结果，与补丁版逐项比较，另做隐藏评分 |
| [原有评测](https://github.com/wbh123456/issue-pilot/blob/e1dcc1674fc127248167ee1313da8ca9a8b86fc1/docs/PHASE7.md) 依赖固定任务、预设命令与特定工作区 | 新旧任务暴露的信息不同，历史分数不能直接作为新版对照 | 保留旧记录，为新流程冻结输入、预算、模式和评分规则 |

### 1.1 哪些历史数据影响了决策

[Phase 7 复盘](https://chatgpt.com/library?file_id=libfile_fde3_f-485d7a67ecb8819192c114442a2b7513_8d53497d20c8819186210b2c3c0cdf96&account_id=personal) 对照了[三题矩阵](https://github.com/wbh123456/issue-pilot/blob/e1dcc1674fc127248167ee1313da8ca9a8b86fc1/runs/matrix-20260819T111828Z.json)和[四题矩阵](https://github.com/wbh123456/issue-pilot/blob/e1dcc1674fc127248167ee1313da8ca9a8b86fc1/runs/matrix-20260819T115157Z.json)。21 份记录中，剔除 7 次 V0 和 3 次规划错误，余下 11 次 V1/V2 运行进入验证。

- **11/11** 的最终 Ruff 输出相同。优先识别旧诊断，禁止验证器自动改写源码。
- **6/10** 的可见测试通过记录也通过了隐藏测试。需要区分公开检查通过与独立解决。
- **7/11** 的第二轮没有调用编辑工具。只有新的失败证据才值得启动下一轮。

这是历史日志统计，每题每版本仅一次，部分记录来自同一道题。它支持改造优先级，无法证明新流程会提高解决率。

## 2. Purpose · 目的与边界

**用户故事**　开发者提交一个本地 Git 仓库、修复前版本和 Issue 原文。IssuePilot 自主查找相关代码，建立能失败的行为检查，生成最小源码改动。另一名开发者无需模型密钥即可复验，并能看到未验证的风险。

以 [issue-011](https://github.com/wbh123456/issue-pilot/blob/e1dcc1674fc127248167ee1313da8ca9a8b86fc1/eval/dataset.json) 为贯穿案例。用户报告优惠被计算两次，取消后库存没有恢复。[已有测试](https://github.com/wbh123456/issue-pilot-benchmark/blob/f7dbd4000d94dc5aab3835698dc3cb3bbd3eabc7/tests/test_orders_coupon_refund.py)仅检查十元商品使用 SAVE10 后为九元。若 Agent 只修好价格，即便原测试通过，库存仍然错误。

| 原文中的独立诉求 | 复现如何写 | 修复后如何判断 |
|---|---|---|
| 折扣仅计算一次 | 准备单件商品和明确折扣，断言应付金额 | 调用公开下单接口，结果符合折扣契约 |
| 取消后库存恢复 | 记录下单前库存，独立下单、确认扣减、再取消 | 同一商品库存回到下单前，检查取消确实成功 |

两条测试独立运行，避免第一条价格断言失败遮住库存问题。若原文没有规定重复取消的返回码，不从隐藏答案推导提示。无法从代码、文档或公开用例建立的契约，写入待确认项。

### 2.1 范围

- **首版必须支持**　单机串行、可信本地 Git 项目、预构建依赖镜像、可离线执行的 pytest、已跟踪 Python 源文件内的确定性修复、一个任务一份补丁。
- **首版不做**　自动安装未知依赖、任意 Shell、跨服务环境、迁移数据库、改测试或配置、创建和删除源码、自动提交或发 PR、并行调度与断点恢复。
- **有效性边界**　开发者负责确认断言是否反映需求。生成的测试与补丁可能共享同一误解。没有独立评分的本地任务最多声明公开验证通过。

## 3. Requirements · 需求与验收契约

| ID | 必须满足的行为 | 验收证据 |
|---|---|---|
| R1 | 只给仓库、版本、原文和项目配置就能启动。禁止把答案、目标文件、逐题命令写入模型上下文 | 请求快照与工具轨迹审计 |
| R2 | 不在用户工作区编辑、重置或清理。每次从相同提交开始 | 运行前后 HEAD、暂存区、未提交及未跟踪文件一致 |
| R3 | 至少一个有依据的复现检查在旧版本因目标行为失败，冻结后才开放编辑 | 原版结果、断言依据、测试哈希、首次编辑时间 |
| R4 | 补丁仅含允许的源码修改。已通过的行为继续通过，新增 lint 错误阻断 | 文件清单、逐项测试差异、Ruff 差异 |
| R5 | 不信任模型的完成声明。导出补丁能在干净副本独立应用并无模型重放 | 第二次执行 verify，结果及补丁哈希可核对 |
| R6 | 预算跨阶段累计。最多一次复现修订、一次修复重试，失败给出原因 | 每轮调用量、耗时、停止原因和候选快照 |
| R7 | Agent 结束后才可使用隐藏测试。两种模式单独报分，失败和评分异常均入表 | 独立评分目录与逐题明细 |
| R8 | 保持旧命令、V0–V2 默认提示、工具集合、返回字段、旧记录读取兼容 | 旧测试、固定模型响应下的调用序列和返回契约测试 |

### 3.1 三种不同的成功信号

| 名称 | 谁负责 | 意义 |
|---|---|---|
| `VERIFIED` | Resolver | 冻结复现、公开回归、已配置的 lint 与干净重放全部通过。可以交给人审查 |
| `REPLAY_PASS` | 独立 verify 命令 | 使用产物和原提交重新检查通过，全程不调用模型 |
| `RESOLVED` | Offline Evaluator | 已交付并复验，恢复完整测试集后无新增回归，目标测试及独立隐藏用例通过 |

三种信号按阶段分别记录。评测结果不能反写 Resolver 状态，也不能触发第三轮修复。

## 4. HLD · 总体设计

### 4.1 执行与评测边界

```mermaid
flowchart TD
    A["本地项目 · resolve"] --> C["公开请求与独立工作区"]
    B["基准适配器 · resolve-bench"] --> C
    C --> D["Controller · 阶段、权限与预算"]
    D --> E["ReAct · 查找、复现、编辑"]
    E --> F["工具与 Docker · 执行检查"]
    F --> G["Verifier · 干净副本重放"]
    G -->|"一次有依据的重试"| D
    G --> H["RunBundle · 补丁与证据"]
    H --> I["verify · 无模型复验"]
    H --> J["离线评分 · 恢复完整仓库"]
    K["仅评分器持有的隐藏测试"] --> J
```

所有模块在一个 Python CLI 内串行编排。模型客户端运行于宿主，项目代码仅在隔离的容器中执行。每次调用只暴露当前阶段允许的工具。评测器保留原始数据集与隐藏测试，Resolver 只获得公开视图。独立 `verify` 和内部验证共用一个函数，避免出现两套通过标准。

### 4.2 模块与依赖方向

| 路径 | 动作 | 主要职责 |
|---|---|---|
| [cli.py](https://github.com/wbh123456/issue-pilot/blob/e1dcc1674fc127248167ee1313da8ca9a8b86fc1/cli.py) | 修改 | 由现有 argparse 注册三个子命令，旧路由不变。仅 resolve 和跑批的生成阶段创建模型客户端 |
| [agent/loop.py](https://github.com/wbh123456/issue-pilot/blob/e1dcc1674fc127248167ee1313da8ca9a8b86fc1/agent/loop.py) | 小幅提取 | 保留 run_agent 兼容层，暴露可注入 prompt、dispatch、预算的 run_loop |
| [agent/tools/](https://github.com/wbh123456/issue-pilot/tree/e1dcc1674fc127248167ee1313da8ca9a8b86fc1/agent/tools)、[agent/client.py](https://github.com/wbh123456/issue-pilot/blob/e1dcc1674fc127248167ee1313da8ca9a8b86fc1/agent/client.py) | 复用 | 读、搜、定点替换和模型适配。新路径不直接使用旧的全权限分发 |
| [sandbox/runner.py](https://github.com/wbh123456/issue-pilot/blob/e1dcc1674fc127248167ee1313da8ca9a8b86fc1/sandbox/runner.py)、`sandbox/observer.py` | 扩展 | 可选只读挂载、每次检查的结果目录、pytest 逐用例采集，旧参数默认值不变 |
| `resolver/contracts.py`、`profiles/benchmark.toml` | 新增 | 类型、状态、配置解析、预算与序列化版本 |
| `resolver/workspace.py` | 新增 | 导出固定提交、创建临时 Git 基线、生成原始 diff、重放与清理 |
| `resolver/controller.py`、`resolver/tools.py` | 新增 | 决定下一个阶段、检查工具权限、冻结复现、反馈诊断和计费 |
| `resolver/verify.py`、`resolver/artifacts.py` | 新增 | 运行确定性检查、比较、写入运行包和报告 |
| `eval/resolve_runner.py`、`eval/resolve_score.py` | 新增 | 生成公开副本、隔离答案、恢复原测试、独立评分，写一行一题的结果 |
| `tests/resolver/` | 新增 | 验证器单测、脚本模型、沙箱集成与兼容性测试 |

依赖方向为 CLI 或 eval 调用 resolver，resolver 调用共享组件。禁止 resolver 导入 eval、读取题号映射或调用旧 `solve_task`。本地入口用简单函数构建请求，第二个评测数据源出现后再抽象通用 Adapter。

### 4.3 关键取舍

- **保留原仓库和旧入口。** 新增路径独立于旧 LangGraph 工作流。发现回归时可停用新子命令，旧的实验记录和基准提交不迁移。
- **一个 Agent，两种权限。** 同一模型先只读提出复现，再持冻结证据修复。暂不接 OpenCode、独立 Planner、LLM Judge、额外 Diagnose 或默认向量检索。优先验证检索和修复究竟在哪一步失败。
- **用快照重放验证导出物。** 比直接在当前目录运行测试多一次拷贝，但能发现补丁漏文件、未跟踪文件依赖、测试状态残留和换行差异。
- **一个公开结果，一个独立分数。** 若公开检查误放，保留真实误放记录。隐藏结果只用于运行结束后的分析。

## 5. LLD · 详细设计

### 5.1 命令与项目接入

以下前三行准备命令已经存在。其余为拟实现接口。宿主运行 CLI 用 Python，容器内测试使用白名单里的 `pytest`。默认从主仓库根目录运行。

```bash
python cli.py sandbox doctor
python cli.py sandbox build
python -m pytest tests -q -m "not docker"

# 新命令。这个本地演示不遮蔽测试，不能计入自主模式分数。
printf '%s\n' '/calc/sum?start=1&end=5 returns 10, expected 15' > issue.md
python cli.py resolve --repo ../issue-pilot-benchmark \
  --base f7dbd4000d94dc5aab3835698dc3cb3bbd3eabc7 \
  --issue-file issue.md --profile profiles/benchmark.toml --out runs/demo-002

# 复验只读运行包，输出独立结果，不需要 API key。
python cli.py verify --repo ../issue-pilot-benchmark --run runs/demo-002

# 基准入口负责遮蔽、逐题调用与评分。
python cli.py resolve-bench --tasks issue-002,issue-011 --mode autonomous --n 1
```

`--base` 可接受 HEAD，启动时立即解析为完整提交。输出目录必须不存在或为空，且位于输入仓库外。单题命令退出码约定为 0 通过、1 确认未通过、2 等待人工、3 环境或输入错误。批量命令 0 表示全部完成计分，3 表示存在评分异常或任务缺失。逐题是否成功由结果表判断。

**新增项目只需准备一份受信任的 profile 和能离线运行的镜像。** 以下为基准项目的最小 TOML。使用 Python 3.12 的 tomllib 读取。校验字段、路径和枚举，不执行配置中的任意命令。

```toml
schema_version = 1
image = "issue-pilot-sandbox:py312"
source_roots = ["app"]
test_roots = ["tests"]
python_paths = ["."]
regression_argv = ["pytest", "tests", "-q"]
lint_argv = ["ruff", "check", "app", "--output-format=json", "--no-cache"]

[budget]
model_calls = 24
total_tokens = 200000
wall_seconds = 900
command_seconds = 60
repro_submissions = 2
patch_attempts = 2
```

接入 `src/` 布局时，把源码根、导入路径和 lint 目标一起切到 `src`。先用同一镜像跑一次无模型预检，确认依赖可用、测试非空、模块从快照内导入，重复执行结果稳定。项目未使用 Ruff 时允许省略 lint_argv，报告显示 NOT_CONFIGURED。镜像标签启动时解析为本地不可变 image ID，记录可用的 registry digest，重放时不静默拉取同名新版本。

[容器权限策略](https://github.com/wbh123456/issue-pilot/blob/e1dcc1674fc127248167ee1313da8ca9a8b86fc1/harness/permissions.py)只放行 pytest、ruff、mypy 及受限 Git 子命令。容器内 `python -m pytest` 会被拒绝。禁止将模型提供的字符串追加成命令，传入测试选择器必须匹配已收集的 node ID，不能是任意参数。

### 5.2 核心数据契约

下列 Python 是接口草案，省略导入、枚举及序列化代码。用不可变请求隔离模型输入和宿主资源。任务 ID、原始 Git 路径、遮蔽清单以及 gold 元数据均由调用层保管，不传入模型。

```python
@dataclass(frozen=True)
class ResolveRequest:
    issue: str
    base_sha: str
    profile: RepoProfile           # 含共享 Budget 上限
    view: Literal["local", "assisted", "autonomous"]

@dataclass(frozen=True)
class ReproSpec:
    source: str | None             # 生成的独立 pytest 模块，或引用已有测试
    targets: tuple[str, ...]       # 预期在原版失败的检查
    controls: tuple[str, ...]      # 两版均须通过的检查
    evidence: dict[str, str]       # 每个检查对应的需求或公开契约

@dataclass(frozen=True)
class CheckResult:
    nodes: dict[str, str]          # nodeid -> PASS / FAIL / SKIP / ERROR / ...
    failures: dict[str, str]       # 失败阶段、类型和归一化摘要
    lint: tuple[LintFinding, ...]
    complete: bool                 # 收集、报告、退出状态是否完整一致

@dataclass(frozen=True)
class ResolveResult:
    status: Status
    reason: str
    bundle_dir: Path
    candidate_sha256: str | None
    counters: Usage

def resolve(req: ResolveRequest, work: Workspace, client: Client) -> ResolveResult: ...
def verify(repo: Path, bundle: Path) -> Verification: ...
def score(task: PrivateTask, result: ResolveResult) -> Score: ...  # 仅 eval 层
```

`Workspace` 由宿主创建，封装只读原始视图、可编辑副本和产物目录。模型只看原文、当前阶段、公开证据、剩余预算、工具 schema 与工具结果。核心状态包括 phase、attempt、复现哈希、逐轮 diff 哈希、已用预算、上一条失败指纹和终态。首版只要求可追溯，无需支持中断恢复。

### 5.3 Controller 与状态转换

| 当前阶段 | 允许操作 | 下一步或停止条件 |
|---|---|---|
| PREPARE | 宿主固定版本和镜像，构建快照，跑公开基线 | 预检完成进入 REPRODUCE。无测试、原版环境损坏则 INFRA_ERROR |
| REPRODUCE | 读、搜、跑公开用例、提交独立复现 | 原版命中目标失败并冻结进入 REPAIR。可修订一次，仍无法复现则 NEEDS_HUMAN |
| REPAIR | 读、搜、修改允许的源码、重跑冻结测试、查看差异、提交候选 | 提交非空补丁进入 VERIFY。模型提前结束却没有候选时记录 NO_PATCH |
| VERIFY | 宿主从干净副本应用完整候选，重跑检查 | 通过进入 VERIFIED。出现可行动的新错误且预算允许时回到 REPAIR，否则停止 |
| 终态 | 仅宿主封存产物、清理工作区 | VERIFIED、NEEDS_HUMAN、FAILED 或 INFRA_ERROR。离线评分在封存后才开始 |

**控制器伪代码**　一次修复重试保留上一轮源码，每一轮 diff 都相对原版导出。复现测试不能跟随补丁调整。

```python
def run(req, work, client):
    budget = SharedBudget(req.profile.budget)
    baseline = preflight(work.base, budget)
    proof = reproduce_and_freeze(req, work, client, budget, baseline)
    if not proof.valid:
        return finish("NEEDS_HUMAN", proof.reason)

    feedback, last_hash = None, None
    for attempt in (1, 2):
        repair(req, work.edit, client, proof, feedback, budget)
        patch = work.export_checked_diff()    # 对空补丁及越界修改抛出明确异常
        save_candidate(attempt, patch)
        if patch.sha256 == last_hash:
            return finish("FAILED", "NO_PROGRESS")
        check = verify_candidate(work, baseline, proof, patch, budget)
        if check.passed:
            return publish_verified(patch, proof, check)
        if check.ambiguous:
            return finish("NEEDS_HUMAN", check.reason)
        if attempt == 2 or not check.actionable:
            return finish("FAILED", check.reason)
        last_hash, feedback = patch.sha256, check.delta
```

外层统一将预算耗尽映射为 NEEDS_HUMAN，越权或无补丁映射为 FAILED，镜像、容器、报告 I/O 故障映射为 INFRA_ERROR。无论成功失败都写最后状态，并在 finally 中清理。在新一轮启动前清除上一轮的临时测试状态。对相同输入出现冲突结果时，转人工检查不稳定测试。

### 5.4 Agent Loop 与工具权限

[现有工具分发](https://github.com/wbh123456/issue-pilot/blob/e1dcc1674fc127248167ee1313da8ca9a8b86fc1/agent/tools/execute.py)直接转发 edit_file，[文件工具](https://github.com/wbh123456/issue-pilot/blob/e1dcc1674fc127248167ee1313da8ca9a8b86fc1/agent/tools/filesystem.py)支持整文件写入。仅隐藏工具 schema 不足以执行策略。保留旧 run_agent 函数签名与返回结构，提取共享循环，向新路径注入 system_prompt、tool_schemas、dispatch、budget 和 stop_condition。新路径的权限检查先于实际工具调用。

| 工具 | 复现阶段 | 修复阶段 | 约束 |
|---|---|---|---|
| list_files、read_file、grep_code | 允许 | 允许 | 只访问公开副本，排除 Git 内部文件、凭据、产物目录和越界链接 |
| run_tests | 允许 | 允许 | 只接收 public、frozen 或已知 node ID。未冻结时不得请求 frozen |
| submit_repro | 允许 | 禁止 | 参数为测试内容、目标、保护用例及依据。宿主指定路径，模型不能指定写入位置 |
| edit_file | 禁止 | 允许 | 已跟踪的 .py 普通文件，源码根内，固定 old_str 唯一匹配。拒绝整文件覆写、新建文件和测试目录 |
| git_diff、submit_patch | 禁止 | 允许 | 前者供模型查看，后者只发出完成信号。实际补丁由宿主导出 |

同一响应中的工具调用按顺序校验。阶段结束后拒绝同批剩余调用，不能用一次响应先提交复现再直接编辑。模型无工具调用时，宿主只检查是否已留有效证据或源码差异。没有证据时停止，无权跳过任何检查。

**上下文与预算。** 复现阶段提示模型输出“症状、依据、可观察断言”。修复阶段保留 Issue、证据摘要、关键文件、最近失败和增量 diff，丢弃重复日志。错误反馈必须指出失败检查、期望、实际、有关位置和与基线的差异。调用前检查剩余时间和估计输入，限制输出长度。调用后按提供方 usage 累加输入与输出，缺失则标记估算并保守扣减。每题 200,000 tokens 是调度预算，最终用量可能因估算产生少量偏差。所有阶段共享计数，禁止每次重试重置。只重试可修复的断言、明确的新回归或新增 lint。

**示例反馈**　假设 011 的首轮仅修好价格，宿主可把下面的公开证据传回修复阶段。数值用于演示，不代表运行日志。

```json
{
  "attempt": 1,
  "reason": "REPRO_STILL_FAILS",
  "passed": ["test_coupon_once"],
  "failed": ["test_stock_restored"],
  "observation": "购买前库存为 3，取消请求成功后仍为 2",
  "expected": "取消后库存等于购买前库存",
  "next_action": "检查取消路径中库存变更的条件，保留已通过的折扣行为"
}
```

### 5.5 Workspace、Docker 与证据

1. **创建。** 宿主只读解析提交，按 Git 中的已跟踪文件导出快照。拒绝子模块、符号链接和不受支持的文件类型。先完成自主模式遮蔽和敏感文件过滤，再初始化无历史的临时 Git 基线。明确固定换行策略，绝不对输入目录调用 reset 或 clean。
2. **编辑。** 宿主文件工具只修改 edit 副本。复现源码由宿主在副本外保管，只在独立测试副本下的 `tests/_resolver/test_repro.py` 物化，按显式路径运行，避免混入回归集合。基准项目依赖根 [conftest.py](https://github.com/wbh123456/issue-pilot-benchmark/blob/f7dbd4000d94dc5aab3835698dc3cb3bbd3eabc7/conftest.py) 清空内存状态，因此复现文件需在项目树内运行。
3. **执行。** 沿用断网、非 root、只读根文件系统和临时目录。现有 [SandboxRunner](https://github.com/wbh123456/issue-pilot/blob/e1dcc1674fc127248167ee1313da8ca9a8b86fc1/sandbox/runner.py) 的 /workspace 挂载仍可写。新增可选只读挂载和仅供本次检查写入的空结果目录，保持旧默认行为。容器不挂载用户原仓库、API 密钥或评测目录。每次检查使用新的 pytest 进程，禁用缓存写入。超时后销毁容器，禁止复用。
4. **采集。** 将最小 observer 作为可信 pytest 插件随镜像安装，用固定参数加载。记录 collected node IDs、setup/call/teardown、异常类型、skip/xfail、收集错误和结束标志。每次写独立 JSON，核对执行 ID 与退出状态。Ruff 通过固定 output-file 写完整 JSON。不能从被 [10,000 字符上限](https://github.com/wbh123456/issue-pilot/blob/e1dcc1674fc127248167ee1313da8ca9a8b86fc1/harness/limits.py) 截断的工具文本计算分数。结果文件缺失、格式错误或报告矛盾时不放行。
5. **导出。** 宿主按基线读取原始 Git diff 字节，不用模型看到的 git_diff 文本。核验文件清单、类型、路径、未跟踪文件和权限位。拒绝空补丁、二进制、创建、删除、改名、越界修改、测试及配置变动。将候选应用到另一份快照，比较应用后的源码哈希与 edit 版本。
6. **清理。** 产物目录位于所有工作副本外。先落盘摘要再删除临时资源，保留失败轮次。日志剔除密钥及敏感输入，向模型发送的片段只取完成任务所需内容。使用外部模型前，操作者需确认项目代码允许发送给该模型服务。

**信任边界。** 首版只面向受信任的仓库和预配置镜像。容器内生成代码与测试在同一进程执行，无法保证抵抗蓄意篡改报告或投机代码。哈希用于检查一致性，不提供来源认证。复验只使用本人生成或审查过的运行包，重新校验配置与路径。

### 5.6 Verifier 判定规则

**基线 B** 是相同公开视图的原版，**候选 P** 是对干净 B 应用导出补丁后的版本。首次运行缓存本次 B 的原有回归和 lint 结果。冻结复现独立运行，最终重放时重新计算 B 与 P。每组检查使用相同镜像、工作目录、参数与导入路径。

| 检查 | 放行规则 | 拒绝或待确认 |
|---|---|---|
| 复现有效性 | 至少一条目标测试在 B 的 call 阶段因预期业务断言失败。所有目标在 P 实际 PASS，保护用例两版 PASS | 导入失败、夹具失败、仅抛无关异常、空测试、跳过和 xfail 均无效。禁止无条件失败或读取实现文本代替行为断言 |
| 覆盖范围 | 每个明确症状关联独立检查和公开依据。已有正确行为作为保护用例 | 断言语义无法由执行状态自动证明。缺少契约或检查与需求冲突时转人工 |
| 回归 | 固定套件节点集合一致，原 PASS 仍 PASS。原有无关失败可保持相同失败或改善为 PASS | 任何节点消失、新失败、PASS 转 SKIP 及新收集错误阻断。原失败变成其他失败或跳过需复核 |
| Ruff | 用相对路径、规则、归一化消息、附近源码与出现次数做多重集差分。只忽略可确认的行号漂移 | 新增诊断阻断。无法确认是否同一诊断则待复核。关闭自动修复 |
| 重放 | 校验 SHA、公开视图、镜像 ID、冻结测试及补丁哈希，用原始 patch 在干净副本核验同样的门槛 | 镜像不存在为环境问题，补丁无法应用或证据变化不得交付 |

**一个常见陷阱。** 基准项目有多道未修复的题，整套 pytest 可能在两版都返回 1。应检查每个 node ID，不能把整套退出码当作唯一门槛，也不能只比较失败总数。一个旧失败消失且另一个原本通过的测试变红，仍然属于回归。

### 5.7 运行包与复验

| 相对路径 | 内容 |
|---|---|
| `manifest.json`、`profile.toml` | schema 版本、run ID、两侧提交、模式、视图构建规则与哈希、镜像、命令、模型、预算、状态和各产物哈希。运行结束前模型不可读 |
| `repro/spec.json`、`repro/test_repro.py` | 需求映射、目标 ID、保护用例、冻结哈希。选择已有测试时记录其路径、ID 和原内容哈希 |
| `attempts/01.patch`、`attempts/02.patch` | 存在的每轮完整候选及对应检查记录，按轮保存，禁止以隐藏结果挑选补丁 |
| `fix.patch` | 只有 VERIFIED 才生成，与通过验证的最后一份候选逐字节相同 |
| `checks.json`、`trace.jsonl` | 逐节点对照、lint 差异、每步工具事件、调用用量、耗时及终止原因 |
| `report.md` | 问题、证据、修了什么、如何复验、未覆盖边界。失败时列出最后阻塞点和可执行的下一步 |

`verify` 读取运行包，按 manifest 恢复相同公开视图，重新执行第 5.6 节的检查。结果写入独立位置，不覆盖首次运行。评分器产生的答案、原始测试路径映射和 gold 输出保存在评分侧，不能进入之后的模型上下文。若复验需要重建遮蔽视图，封存后由宿主写入仅供重建使用的排除路径清单。

## 6. Timeline · 三天实施计划

按一名熟悉仓库的开发者、已有可用 Docker 和模型凭据估算。21 小时是紧凑的工程预算，模型跑批等待时间另计。按以下顺序提交，每个提交都有独立验收点。

| 里程碑 | 工时 | 开发顺序与完成条件 |
|---|---:|---|
| D1.1　固定输入 | 2h | 先写 R2 工作区保护测试，再加 contracts、profile、workspace。原仓库含暂存和未跟踪文件也能安全运行 |
| D1.2　基线与执行 | 3h | 实现只读挂载、observer、逐节点对比和 Ruff JSON。捕获预先失败的基线，模拟 PASS 转 SKIP 必须被拦截 |
| D1.3　无模型重放 | 2h | 打通补丁导出、运行包最小字段及 verify。用 issue-002 的手写候选和冻结测试，正确补丁通过，错误补丁失败 |
| D2.1　共享循环 | 2h | 先固定旧 run_agent 的脚本模型契约，再提取可注入循环。加入阶段权限、预算和拒绝越权测试 |
| D2.2　复现与修复 | 3h | 接入 submit_repro、冻结、定点编辑、submit_patch 和一次反馈。脚本模型只修价格时必须被库存检查拦下 |
| D2.3　端到端 | 2h | 打通 resolve 和报告。真实模型运行 002、011，至少一题 VERIFIED 且独立复验通过。记录另一题失败点 |
| D3.1　评测入口 | 3h | 打通两种视图、完整套件恢复和 gold 逐节点计分。先跑开发题负例，配置冻结后立即启动六题自主评测 |
| D3.2　质量检查 | 2h | 跑旧测试、失败注入和运行包审计。并行准备第二种目录布局的 fixture，余量充足再接历史 PR |
| D3.3　交付 | 2h | 导出逐题表与指标、复验已交付补丁、补充 README 与示例。区分工程完成、解决率达标和跨仓验证 |

**关键路径**　Day 1 先证明“给定补丁能否判对”，Day 2 再证明“模型能否生成补丁”，Day 3 最后回答“离开公开例子能否修对”。先完成前一日退出条件再扩大范围。

**时间不足时的取舍。** 先延后真实外仓、额外对照、报告排版和全量重复跑分。六题串行按 15 分钟上限估算，仅生成阶段最长约 90 分钟，额外复验和评分单独计时。若不能完整跑完，列出缺失题目及原因，质量结论标为待定。不删除复现冻结、原仓库保护、独立重放或隐藏测试隔离。

## 7. Evaluation Methods · 测试与验收

### 7.1 L1 工程正确性

所有确定性测试都应能在没有模型密钥时运行。先写对应测试，再接入真实模型。旧套件继续按原方式执行。

| 建议测试文件 | 关键用例 | 期待结果 |
|---|---|---|
| `test_workspace.py` | 用户目录有未提交改动、两个任务连续运行、容器异常退出 | 输入目录保持原状，下一任务看不到上一轮文件 |
| `test_policy.py` | 只读阶段编辑、同批越权、路径穿越、修改测试、创建文件、空补丁 | 在写入前拒绝，任何遗漏由导出校验再次拦截 |
| `test_verify.py` | 原有 lint 漂移、新增同规则诊断、旧失败替换为新失败、PASS 变 SKIP、无测试、报告截断 | 只允许可解释的旧问题。缺失证据不可判通过 |
| `test_loop.py` | 脚本模型依次返回非法参数、过早结束、重复补丁、模型超时、预算耗尽 | 阶段和原因准确，最多两轮修复。旧接口行为保持 |
| `test_replay.py` | 干净副本重放、复现哈希被替换、镜像不一致、断开模型客户端 | 正确包无模型通过，其余明确报错。Docker 用例标记 docker |
| `test_resolve_eval.py` | 遮蔽路径泄漏、恢复正常用例、隐藏测试全跳过、评分异常、部分修复 | 公开视图无答案，评分使用完整原版，异常不得转为成功 |

```bash
python -m pytest tests -q -m "not docker"
python -m pytest tests/resolver -q -m docker
```

**三份必须手工构造的补丁。** 002 正确修复闭区间求和，证明有效路径能交付。011 只修折扣，给定两条冻结测试时必须被拦截。002 修好求和同时破坏 average，自主视图可能漏掉该回归，完整评分必须发现。这些补丁只用于测试框架，不放进 Agent 可读目录。

### 7.2 L2 接入现有 17 道题

[dataset.json](https://github.com/wbh123456/issue-pilot/blob/e1dcc1674fc127248167ee1313da8ca9a8b86fc1/eval/dataset.json) 含 smoke 7 题、hard 7 题、ablation 3 题。三个 split 共用有意保留故障的项目。保留已有 [gold 文件](https://github.com/wbh123456/issue-pilot/tree/e1dcc1674fc127248167ee1313da8ca9a8b86fc1/eval/gold)，新评分器可复用旧 runner 的文件定位与暂存函数，但不能直接把 `run_gold_test` 的退出码等同于用例实际 PASS。

| 输入 | Assisted | Autonomous（主验收） |
|---|---|---|
| Issue 和同一份源码 | 可见 | 可见 |
| 当前题的公开测试文件 | 保留，自主查找 | 在临时 Git 基线建立前排除 |
| 其他公开用例 | 可见 | 可见 |
| 逐题命令、expected_files、gold 名称及内容 | 全部隔离 | 全部隔离 |
| 复现要求 | 可选择已有失败用例，缺失症状仍需补测 | Agent 必须生成独立复现 |
| 评分时测试集 | 完整原始套件及隐藏用例 | 完整原始套件及隐藏用例 |

**遮蔽不能只用 pytest 过滤。** 文件仍在磁盘时，模型可以搜索到内容。适配器从当前数据集的 test_command 解析唯一受信任的目标文件，验证它位于 tests 根内。无法唯一映射则标记配置错误，禁止无提示退回 Assisted。先遮蔽再构建临时索引，确保 list、grep、diff、测试日志和历史都不泄漏该文件。

**恢复完整测试的原因。** [test_calculator.py](https://github.com/wbh123456/issue-pilot-benchmark/blob/f7dbd4000d94dc5aab3835698dc3cb3bbd3eabc7/tests/test_calculator.py) 同时包括两个弱求和断言和 average、is_even 的正常测试。按文件遮蔽会暂时少测两项。评分时必须重新导出未遮蔽的原提交，不能只运行被隐藏的求和用例。

### 7.3 独立评分算法

1. **提前校准。** 在完全独立的原版上运行完整原测试、逐题公开目标和指定 gold node。确认原版确有目标行为失败，记录原先通过的用例。原版 gold 已通过、未收集、跳过或环境失败则标为 INVALID_TASK 或 SCORE_ERROR，冻结问题清单，禁止把分数反馈给 Agent。
2. **封存生成。** 在公开副本跑 Resolver，按最后一份合规候选计分。封存首轮和终轮。在打分之前固定选择规则，不按隐藏结果挑补丁。没有候选的任务记未解决。
3. **独立重放。** 对 VERIFIED 运行无模型 verify。随后对所有合规候选，包括被公开检查拒绝的候选，在全新、未遮蔽的原提交副本应用补丁。运行完整原回归、原逐题目标和 gold。每组使用独立进程，不加载 Agent 生成的测试或配置。
4. **确认真实执行。** [pytest.ini](https://github.com/wbh123456/issue-pilot-benchmark/blob/f7dbd4000d94dc5aab3835698dc3cb3bbd3eabc7/pytest.ini) 排除了 _gold 自动收集，因此显式运行 `pytest tests/_gold/<file>.py::<node> -q`。检查目标确实收集且 call 为 PASS、setup 和 teardown 正常。结束后清理。按退出码无法区分全部跳过与真正通过。
5. **记录结论。** 只在 VERIFIED、重放成功、原目标全部通过、完整回归无新增问题且 gold 有效通过时记 RESOLVED。若测试明确判错，记 UNRESOLVED 并记录原因。若评分基础设施异常，记 UNKNOWN。未交付但独立检查正确的候选单列为可能误拒，不计入解决数。

[011 的隐藏检查](https://github.com/wbh123456/issue-pilot/blob/e1dcc1674fc127248167ee1313da8ca9a8b86fc1/eval/gold/test_issue_011.py)覆盖更多折扣与库存状态，适合验证部分修复。它及本节评分说明属于开发者资料，禁止直接作为模型提示、示例或工具返回。项目历史上已分析过这些题，所以结果称为固定回归集成绩。

### 7.4 运行矩阵与指标

**发布前冻结。** 固定主仓库和基准 SHA、公开视图、镜像 ID、profile、模型 ID、temperature、提示词与工具版本、预算和题单。开发仅使用 002 和 011。六题覆盖鉴权、输入校验、幂等、取消后的活动记录、税费定位、通知定位。每题一次，报告原始分子和分母。

```bash
# Day 3 主验收
python cli.py resolve-bench --mode autonomous \
  --tasks issue-001,issue-003,issue-008,issue-012,issue-015,issue-016 --n 1

# 可选对照。同一组题、配置和预算，只改变公开测试可见性与复现要求。
python cli.py resolve-bench --mode assisted \
  --tasks issue-001,issue-003,issue-008,issue-012,issue-015,issue-016 --n 1

# 工程稳定后再扩大样本
python cli.py resolve-bench --mode autonomous --split all --n 3
```

**Day 3 实测。** 自主六题批次保存在 `runs/resolve-bench-day3`。模型 `deepseek-v4-flash`，温度 0，镜像 `sha256:5404cb26278ef97ed6b6c374b39b678c9f6735d41967716370c7e4b09231e748`，基准 `f7dbd4000d94dc5aab3835698dc3cb3bbd3eabc7`，每题 200,000 tokens、24 次调用、900 秒。清单记录的 harness HEAD 是 `2de8302`；这次运行使用的是当时尚未提交的 Day 3 工作树。提示指纹 `d57e711f6aa43e2a5517dec3ff2023268ceac0ae77f359a0d51cd555156d43f9`，配置指纹 `738904b6dd648c8b5a12b4d21ba1564c931f00224940f10a55c6fead7d86f319`。

| 指标 | 结果 |
|---|---|
| 机械有效复现 | 3/6，尚未人工复核，不能记成至少 5/6 |
| 解决 | 2/6，未达到至少 3/6 |
| 误放 | 1/3。issue-008 已交付且复验通过，隐藏节点失败 |
| 重放 | 3/3。三份已交付补丁都是 `REPLAY_PASS` |
| 新增回归 | 0/3 |
| 成本 | 六题合计 530,927 tokens；每解一题 265,463 tokens |
| 重试净收益 | 0。没有一轮独立判错后由下一轮改对 |

issue-001 与 issue-003 记为 `RESOLVED`。issue-012 与 issue-015 在复现阶段触发策略拒绝，没有候选。issue-016 在复现阶段用到 194,321 tokens 后预算耗尽，也没有候选。批次完整计分，退出码 0。质量目标未全部达到。三份已交付补丁随后在无模型进程中复验，记录分别在 `runs/resolve-bench-day3/issue-001/1.replay-4f8912217f36`、`issue-003/1.replay-db33ecb27853` 和 `issue-008/1.replay-f0d9ae90cc07`，结果都是 `REPLAY_PASS`。`src/` 夹具只验证了第二种目录布局下的遮蔽，不是真实外仓验证。

**比较边界。** 两种模式同时改变了测试可见性和复现要求，只能衡量整体难度差异。若想单独量化“强制复现”的作用，需在同一遮蔽视图、模型、工具和预算下对比直接修复与先复现再修复，以独立目标测试、gold 和无回归为共同终点。

每个批次保存 manifest、逐题 results.jsonl 和 summary.md。每行最少包含 task_id、mode、repeat、status、repro_valid、candidate_hash、replay、target、gold、new_regressions、score、attempts、tokens、duration_s、reason。以 task_id、mode、repeat 唯一标识运行，禁止用成功重跑覆盖失败。

| 指标 | 算法与解释 | 三天目标 |
|---|---|---|
| 有效复现率 | 原版有目标失败且开发者逐题确认行为相关的任务数 / 计划任务数 | 至少 5/6 |
| 解决率 | RESOLVED 数 / 计划任务数。未完成、未交付和未知不进分子 | 至少 3/6 |
| 误放率 | VERIFIED 中被独立检查明确否决的数量 / 已完成独立判定的 VERIFIED 数 | 0 次误放，并报告分母 |
| 重放通过率 | REPLAY_PASS 数 / VERIFIED 数 | 全部通过 |
| 新增回归 | 完整原套件中出现新回归的已交付补丁数 | 0 |
| 每解一题成本 | 全部运行的输入和输出 tokens 总和 / RESOLVED 数，失败也计成本 | 建立基线，记录单题耗时 |
| 重试净收益 | 同题首轮独立判错而终轮判对的数量，减去首轮判对而终轮判错的数量 | 同报无编辑重试数 |

所有分母为零的比例写 N/A。任何已交付补丁缺少评分、六题不齐或存在无效任务时，验收标为待定，不能宣称零误放。基础设施修复后的重跑单独编号。六题结果仅用于三天版本验收，无法据此推断普遍成功率或优于 V0。

### 7.5 L3 真实仓库与最终签收

选择一个可离线复现、修复前提交明确、包含独立回归测试的历史 PR。将 PR 中与故障相关的测试单独保存。先证明它在修复前失败且在人工修复后通过，再只向 Resolver 提供修复前代码与当时的问题原文。对 Agent 补丁跑同一组保留测试和原有回归。人工补丁用于校准，不按 diff 相似度评分。过滤 Issue 中指向答案的后续评论或链接。

| 判定 | 必须出示的证据 |
|---|---|
| 工程完成 | L1 全部通过且旧入口兼容，至少一份真实生成的补丁无模型复验成功，两个工作区隔离测试通过 |
| 固定基准达标 | 六题自主模式有效评分齐全，达到第 7.4 节目标。报告保留失败原因和未知项 |
| 真实跨仓验证 | 至少一个外部仓库的真实历史 Issue 通过独立测试和完整回归。只有 fixture 时标记“布局已验证，跨仓待验证” |

**验收清单**

- [x] 原仓库与旧命令不受影响，脚本模型和 Docker 负例通过。
- [x] 展示一次成功修复与一次部分修复被拒绝，能解释每次重试的证据。
- [x] 在没有模型密钥的新进程重放所有交付补丁，留存每次结果。
- [x] 独立核对六题的分子、分母、误放和未知数，保存逐题输出。
- [x] 单列外仓状态，未达到的质量目标保留为未完成项。

工程完成：非 Docker 套件通过；Resolver Docker 测试通过，包括 002 正确修复、002 破坏 `average`、011 只修折扣。基准工作树仍在 `f7dbd40`，`tests/_gold` 没有留下。固定基准达标：未达到。解决 2/6，机械复现 3/6 且待人工复核，误放 1/3。真实跨仓验证：未做。

## 8. Future Improvements · 后续演进

下一阶段按失败证据排序。每次只改变一个主要变量，保留配置和同题配对结果。

| 优先级与触发条件 | 候选改进 | 如何证明值得保留 |
|---|---|---|
| P1 · 自主复现成功但隐藏测试仍失败 | 增加契约依据检查、边界行为与保护用例。细化按测试函数遮蔽，保留同文件正常行为 | 新题集的误放减少，同时报告错误拒绝与额外成本 |
| P1 · 经常找不到目标文件或重复读整文件 | 先加按行读取与结果去重，再比较 grep、混合检索、按需检索 | 同时比较首次有效修改时间、解决率和每解一题成本 |
| P1 · 重试开销高且改动少 | 从同一首轮快照比较停止、固定重试、证据驱动重试 | 分别报告改对、改坏、无编辑轮次和额外 tokens |
| P2 · 单仓成绩稳定 | 引入新的历史 PR，创建适配器接入 [SWE-bench](https://github.com/SWE-bench/SWE-bench) 并使用其独立评测环境 | 单列数据集、版本、可执行覆盖率和解决率，避免与内部题混报 |
| P2 · 接入第二种执行引擎有明确需求 | 在相同工具、模型、预算和输入下评估 OpenCode 等执行后端，保留现有 Controller 与评分层 | 以解决率、成本、实现维护量决定是否迁移 |
| P3 · 运行量或协作需求增加 | 引入并发工作区、持久化、中断恢复和需人工确认的 PR 草稿 | 并发无污染，恢复不重复提交，敏感操作明确授权 |

**建议第一个提交**　实现 `test_workspace.py` 与 `test_replay.py` 的最小场景。用固定 SHA、手写的 issue-002 复现和两份候选证明验证器能稳定区分对错，再开始改 Agent Loop。
