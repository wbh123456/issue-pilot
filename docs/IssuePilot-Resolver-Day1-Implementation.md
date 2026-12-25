# IssuePilot Resolver · Day 1 实施设计

> 开发前设计，所有新接口、测试名和结果均为拟实现约定。依据 [Resolver v1.0 §5–7](IssuePilot-Resolver-Design.md)，对应主仓库 `e1dcc16` 与 Benchmark v4 `f7dbd4000d94dc5aab3835698dc3cb3bbd3eabc7`。以下工时沿用原计划，假设 Python 3.12、Git、Docker Linux 容器及依赖已就绪。

**今天要证明，验证器能用同一份冻结测试在原版上复现问题，接受正确补丁，并拦住通过现有测试的错误补丁。** 用例选 `issue-002`，只在公开的 `local` 视图运行。全程不需要模型密钥。

| 顺序 | 时间 | 先写的测试 | 做完这一段时能演示什么 |
|---|---:|---|---|
| D1.1 固定输入 | 2h | `test_workspace.py`，并写好 §1 正反例的预期 | 输入仓库有暂存、未暂存和未跟踪文件，仍能从同一 SHA 得到相同快照，退出后原仓库不变 |
| D1.2 收集与判定 | 3h | `test_resolver_verify.py`、`test_observer.py`、已有 Sandbox 测试 | 原版全套 pytest 退出 1 时能保留有效基线，能准确指出哪个已通过节点变成 SKIP |
| D1.3 导出与重放 | 2h | `test_replay.py` | 手写候选在干净副本判对错，正确包能在新进程中执行 `verify`，改包后拒绝 |

今天只注册 `verify`。手写测试驱动代替 Day 2 的 Controller，生产代码不识别题号。保留 `agent/loop.py`、V0–V2、旧 `solve` 和评分路径。Day 2 接入模型与 `resolve`，Day 3 接入遮蔽、`resolve-bench` 和独立评分。今天的结果不能记为 `RESOLVED`。

## 1. 先写一个能区分三种候选的测试

[公开测试](https://github.com/wbh123456/issue-pilot-benchmark/blob/f7dbd4000d94dc5aab3835698dc3cb3bbd3eabc7/tests/test_calculator.py)的两条求和断言只要求结果不等于 10。[路由](https://github.com/wbh123456/issue-pilot-benchmark/blob/f7dbd4000d94dc5aab3835698dc3cb3bbd3eabc7/app/main.py)返回 `{"result": ...}`。[Issue 原文](../eval/dataset.json)明确给出 15，足够支持更强的断言。

在 `tests/resolver/test_replay.py` 中把下面的源码保存为字符串或读取 `.py.txt` 夹具，避免宿主 pytest 收集。只在**一次性复现副本**的 `tests/_resolver/test_repro.py` 写入该字符串。保留项目根的 [conftest.py](https://github.com/wbh123456/issue-pilot-benchmark/blob/f7dbd4000d94dc5aab3835698dc3cb3bbd3eabc7/conftest.py)，让它负责每条用例前后的状态清理。

```python
from fastapi.testclient import TestClient
from app.main import app

def test_sum_contract():
    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.get("/calc/sum", params={"start": 1, "end": 5})
        assert response.status_code == 200
        assert response.json()["result"] == 15, "sum_1_to_5"
```

目标是 `tests/_resolver/test_repro.py::test_sum_contract`，依据为原文的输入和期望值。这里 `controls=()`，已有 `test_average_basic` 由公开回归覆盖。原版必须在最后一条断言失败，并核对实际为 10。HTTP 500 导致的第一条断言失败不能充当复现证据。首日用开发者审查过的断言位置和消息标记校验，通用验证器不写死数值或题号。

固定 [app/calculator.py](https://github.com/wbh123456/issue-pilot-benchmark/blob/f7dbd4000d94dc5aab3835698dc3cb3bbd3eabc7/app/calculator.py) 的原行 `return sum(range(start, end))`。每个候选均从原版另起副本，断言原行唯一匹配。下表是预期，不能作为实测数据。

| 输入 | 1 到 5 的结果 | 两条公开求和检查 | 冻结目标 | 宿主应给的结论 |
|---|---:|---|---|---|
| 原版 B | 10 | FAIL | call 阶段 AssertionError | 可以冻结，记录原始失败 |
| 正确 P，改为 `return sum(range(start, end + 1))` | 15 | PASS | PASS | 其余门槛通过后生成 `fix.patch`，独立重放为 `REPLAY_PASS` |
| 错误 P，改为 `return sum(range(start, end + 1)) - 1` | 14 | PASS | FAIL | `FAILED / REPRO_STILL_FAILS`，保留候选，无 `fix.patch` |
| 正确求和，同时将非空 average 改为返回 `0.0` | 15 | PASS | PASS | `FAILED / NEW_REGRESSION`，指出 `tests/test_calculator.py::test_average_basic` |

第三份候选验证本地完整公开视图。将来遮蔽整个测试文件时，该回归由 Day 3 完整评分兜底。手写候选与答案只存在于 harness 测试夹具，禁止放入 benchmark、Issue 文本或模型工具目录。

## 2. D1.1 · 从提交生成独立工作区

### 2.1 先锁住 R2（约 25 分钟）

参考 [Git 夹具](../tests/test_repository.py) 用 `tmp_path` 建小仓库。提交 `app/calc.py`、`tests/test_calc.py`、`.gitignore` 后，在同一源码文件中依次写入并暂存 v2、再写未暂存 v3，另建未跟踪文件和被忽略的 `.env`。用以下断言驱动实现。

1. 调用前记录 HEAD、`git ls-files --stage -z`、`git status --porcelain=v1 -z --untracked-files=all` 和工作树文件字节摘要，排除 `.git`。只比 status 会漏掉内容被替换的情况。
2. `base` 和 `edit` 只能看到提交的 v1。改动 edit 后 base 保持 v1。向检查器注入异常，再断言上述四项完全一致，临时目录已清理，输出目录仍在。
3. 第二次运行不能看到第一次的文件。补测 `HEAD` 只解析一次、非空输出目录、输出落入输入仓库、链接逃逸、子模块、保留的复现路径已存在。所有拒绝都发生在写入相应目标前。

### 2.2 契约与配置（约 30 分钟）

新建 `resolver/__init__.py` 和 `resolver/contracts.py`。用冻结 dataclass、tuple 与显式 JSON 编解码，字典在冻结时防御性复制。先实现下面这些字段即可。表中类型供后续函数签名使用。

| 类型 | 最小内容 |
|---|---|
| `RepoProfile`、`Budget` | 原设计 §5.1 TOML 同名字段。命令保存为 argv 元组，未配 lint 为 `None` |
| `ResolveRequest` | `issue, base_sha, profile, view`。只接受已解析的提交，宿主路径单独传入 |
| `ReproSpec`、`FrozenRepro` | 前者含 `source, targets, controls, evidence`，后者绑定规范化 spec、源码字节哈希、原版目标失败的阶段、类型和断言位置。Day 1 实现独立模块模式 |
| `CheckResult` | `nodes, failures, lint, complete`，附收集清单、阶段记录、命令退出码与错误原因。复现、回归、lint 各自一份 |
| `Patch` | `data: bytes, sha256: str, paths: tuple[str, ...], tree_sha256: str`。最后一项代表编辑后的项目文件树 |
| `Verification` | `outcome, reason, delta, checks`。内部 outcome 为 `PASS / FAIL / REVIEW / ERROR`，边界处映射为宿主状态与 CLI 退出码 |

将原设计 §5.1 的 TOML 原样保存到 `profiles/benchmark.toml`。用 `tomllib` 读入并拒绝未知字段、错误类型、非正预算、绝对路径、盘符、反斜杠、`..` 和源码与测试根重叠。允许 `python_paths=["."]`。在快照中检查根目录存在。只接受与配置根对应的固定 `pytest <test_roots> -q` 和可选 `ruff check <source_roots> --output-format=json --no-cache` 模板。拒绝自定义插件、输出路径和自动修复参数。读包时走同一校验逻辑。

### 2.3 Git 与快照（约 65 分钟）

建议用 `resolver/_git.py` 集中宿主 Git 调用，再由 `resolver/workspace.py` 管理生命周期。同步把 `resolver` 纳入 [subprocess 审计](../tests/test_subprocess_audit.py)的 `_PRODUCTION_DIRS`，仅为 `resolver/_git.py` 增加一条受信任例外。该文件只提供固定操作，禁止工具传入任意 argv。旧 [eval/repository.py](../eval/repository.py) 含 reset、clean 和文本化 diff，Resolver 不依赖它。

```python
def resolve_base(repo: Path, rev: str) -> str: ...
def open_workspace(repo: Path, base_sha: str, profile: RepoProfile,
                   *, out: Path | None) -> ContextManager[Workspace]: ...

class Workspace:
    base: Path
    edit: Path
    def fresh_copy(self) -> ContextManager[Path]: ...
    def export_checked_diff(self) -> Patch: ...
    def apply_checked(self, patch: Patch) -> ContextManager[Path]: ...
```

1. 验证输入为目标仓库根，先解析真实路径，再校验 `out` 为空或不存在且位于仓库外。复验使用 `out=None`，不对已有包调用新建逻辑。临时根必须在输入仓库和运行包之外。清除会重定向 Git 的环境变量，如 `GIT_DIR`、`GIT_WORK_TREE`、`GIT_INDEX_FILE`。
2. 在输入仓库仅执行只读 Git 操作。用 `git rev-parse --verify --end-of-options <rev>^{commit}` 固定完整 SHA，再用 `git ls-tree -rz --full-tree <sha>` 列出条目，按对象 ID 用 `git cat-file blob <oid>` 读取原始字节。输入仓库不做 checkout、worktree add、reset、clean，也不复制当前磁盘文件。
3. 先验证清单再写入。只支持普通 blob 模式 `100644/100755`，拒绝链接、子模块、路径越界、大小写碰撞和宿主不能无损表示的名称。过滤凭据文件（如 `.env`、私钥）并保留过滤规则版本。预留 Day 3 在这里排除公开视图之外的文件，不能事后从 Git 历史删除。
4. 将可见文件写到 `base/`，保存按相对路径排序的 `[path, git_mode, sha256(bytes)]` 清单。以 UTF-8 紧凑 JSON 的 SHA-256 作为 `view_sha256`。复制到独立的 `edit/`，禁止硬链接。临时 Git 仅在副本内初始化，固定 `core.autocrlf=false`，强制纳入原版已跟踪但匹配 ignore 的文件，用 `git write-tree` 记录基线树 ID，无需作者信息或提交。核对临时索引与原始 blob、mode 一致，转换失真时拒绝。
5. 每次 `fresh_copy()` 都从 base 复制。Windows 上按 Git 清单保留模式，支持权限位的系统另查磁盘可执行位。所有副本按上下文释放。只有宿主写 edit，检查容器只能读一次性输入，运行包不得挂载。检查失败也先保存诊断再释放临时资源。

**本段验收**　`python -m pytest tests/resolver/test_workspace.py tests/test_subprocess_audit.py -q`。无需 Docker、真实 benchmark 或 API key。

## 3. D1.2 · 收集两版的证据并逐项比较

先把执行和判定分开。用手写的结构化结果测试判定函数，再接真实 Docker。B 代表同一公开视图的原版，P 代表把候选应用到干净 B 后的副本。

### 3.1 最小化改动现有沙箱（约 50 分钟）

| 文件 | 实现动作 | 需要锁住的行为 |
|---|---|---|
| [sandbox/image.py](../sandbox/image.py) | 保留 `image_exists()`，新增 `inspect_image(ref)` 通过 `run_docker` 解析 `Id`、`RepoDigests` | 首次由 tag 得到 ID，之后只按 ID 启动并指定 `--pull=never`。本地构建允许没有 registry digest。旧 ID 缺失时停止 |
| [sandbox/runner.py](../sandbox/runner.py) | 构造器加仅关键字参数 `workspace_read_only=False`、`results_host=None`，以及由宿主提供的检查 ID 与导入路径 | 旧分支维持一个可写 bind。新分支用 `/workspace` 只读绑定及 `/results` 独立读写绑定。保持断网、非 root、只读根与原超时清理 |
| [sandbox/Dockerfile](../sandbox/Dockerfile) 与新增 `sandbox/observer.py` | 将独立插件复制到镜像内可信 Python 导入目录，模块名 `issue_pilot_observer`，禁止依赖宿主 harness 包 | 显式加载，旧命令不自动启用。重建镜像，检查缺插件时报告错误 |
| 新增 `resolver/checks.py` | 封装 `run_regression`、`run_repro`、`run_lint`，返回结构化结果。这里只处理采集与完整性 | 每次新进程、新 ID、新空结果目录。首日每次使用新的 SandboxRunner，退出后再读文件。超时销毁容器，无宿主执行回退 |

项目从 `/workspace` 导入。把校验过的 `python_paths` 转成容器内绝对路径，用宿主固定环境传入 `PYTHONPATH`，另传随机 `RESOLVER_CHECK_ID`，不继承宿主密钥。验证模块来源时记录实际加载的项目模块路径，拒绝用镜像内同名包冒充被测模块。结果目录必须可供镜像用户 UID 1000 写入，且不能与项目、运行包重叠。真实测试写入一个探针文件验证挂载权限。

以下是基准配置对应的容器 argv 展示，每行实际用参数列表执行。回归副本没有生成的复现文件。复现副本使用显式文件路径并核对完整 node ID 集合，无需拼接外部选择器。

```text
pytest -p issue_pilot_observer -p no:cacheprovider tests -q
pytest -p issue_pilot_observer -p no:cacheprovider tests/_resolver/test_repro.py -q
ruff check app --output-format=json --no-cache --no-fix --output-file /results/ruff.json
```

**Ruff 的输出路径需要专门处理。** [现有权限检查](../harness/permissions.py)会拒绝独立的 `/results/ruff.json` 路径。将 `SandboxRunner.run()` 中通过校验之后的执行部分抽成私有方法。新增仅宿主使用的 `run_ruff_report(...)`，要求只读挂载和结果目录就绪，校验严格的 Ruff 模板并经过 `validate_command`，最后由宿主追加固定的 `--no-fix --output-file /results/ruff.json` 再执行。普通 `run()` 仍执行原策略，不向模型暴露新增方法。测试验证恶意输出路径、自定义 `--fix` 和错误挂载均不能通过。

### 3.2 Observer 与结果完整性（约 60 分钟）

1. `pytest_collectreport` 留下收集错误，`pytest_collection_finish` 保存最终 node IDs。用 `pytest_runtest_makereport` 的 hook wrapper 读取 report 与 `call.excinfo`，按 node ID 保存 setup、call、teardown 的 outcome、异常类型、断言文件和位置、摘要、`wasxfail`。保留 xfail 标记信息，避免 strict XPASS 混入普通业务断言。
2. `pytest_sessionfinish` 在 `/results` 写临时文件再原子替换为 `pytest.json`。最小示例如下，表示一条完整的失败记录。

```json
{
  "schema_version": 1, "check_id": "example-01", "finished": true, "exitstatus": 1,
  "collected": ["tests/_resolver/test_repro.py::test_sum_contract"],
  "collection_errors": [],
  "reports": [{
    "nodeid": "tests/_resolver/test_repro.py::test_sum_contract",
    "setup": {"outcome": "passed"},
    "call": {"outcome": "failed", "type": "AssertionError", "message": "sum_1_to_5", "line": 8},
    "teardown": {"outcome": "passed"}
  }]
}
```

3. 宿主只读取当前目录约定的普通文件。核对 JSON schema、执行 ID、结束标志、进程退出码、节点唯一性和阶段完整性。setup 被跳过或失败时允许没有 call。正常 setup 后缺 call、缺 teardown、未执行完收集清单、报告与退出码冲突均不得放行。只有 setup、call、teardown 全通过且未 xfail 才记 PASS。区分 FAIL、ERROR、SKIP、XFAIL、XPASS。
4. pytest 的 0 和 1 均可能给出有效数据，必须与节点结果一致。原版无测试、收集失败或环境损坏为 `ERROR`。原版正常而候选有明确新收集错误时记 `FAIL / COLLECTION_REGRESSION`，不能按节点缺报跳过。若无法证明是收集错误（容器超时、插件崩溃、JSON 缺失等）记 `ERROR`。证据不完整时永不放行。
5. Ruff 读完整的 JSON 数组，校验退出 0 对应空数组、1 对应诊断，执行错误或非法文件为 `ERROR`。将文件名限定在项目下并转成相对路径。Ruff 原生数组没有执行 ID，用独立空目录绑定本次 ID。控制台文本只用于排障，[10,000 字符截断](../harness/limits.py)不影响判定。

### 3.3 纯判定函数（约 70 分钟）

写在 `resolver/verify.py`，不要改动 [旧 verify 节点](../agent/nodes/verify.py)。先给下表每行写参数化测试。测试文件命名为 `tests/resolver/test_resolver_verify.py`，避免和现有 `tests/test_verify.py` 在 pytest 默认导入模式下重名。

```python
def validate_repro(spec: ReproSpec, before: CheckResult) -> FrozenRepro: ...
def compare_repro(proof: FrozenRepro, before: CheckResult, after: CheckResult) -> Delta: ...
def compare_regression(before: CheckResult, after: CheckResult) -> Delta: ...
def compare_lint(before: CheckResult, after: CheckResult) -> Delta: ...
```

| 输入 | 预期 | 关键断言 |
|---|---|---|
| 目标空、目标与保护重叠、缺依据、有未声明的测试 | 复现无效 | 不开放编辑，不生成候选 |
| B 只有导入错误、setup 失败、跳过、无关异常或所有目标都绿 | 不冻结 | 至少一个目标必须因已确认的业务断言在 call 阶段失败，其他目标只能是 PASS 或已确认的同类目标失败 |
| B 有有效失败，P 仍有任一目标未实际 PASS | FAIL | 返回失败 node ID、期望、实际。保护用例两版均须 PASS |
| B 与 P 节点集合不同，或任一 PASS 变 FAIL、ERROR、SKIP、XFAIL | FAIL | 输出缺失、新增、状态改变的节点，禁止用失败总数抵消 |
| 旧 FAIL 改善为 PASS 或仍是相同失败 | PASS | 指纹由阶段、异常类型、相对位置与归一化摘要构成，剔除临时根和不稳定行号，保留期望值与实际值 |
| 旧 FAIL 换了失败原因或变 SKIP | REVIEW | 保留两边证据。已有跳过类状态保持一致或改善为 PASS 可接受，出现新失败则 FAIL，其他难以解释的变化转 REVIEW |
| Ruff 旧诊断仅行号漂移，或同一诊断从 1 次变 2 次 | 前者 PASS，后者 FAIL | 按下方多重集算法计算。未配置时记录 `NOT_CONFIGURED`，已配置却缺报告为 ERROR |
| 相同输入重跑的语义结果冲突 | REVIEW | `UNSTABLE_CHECK`，展示差异，禁止挑选一次通过的结果 |

**Ruff 差分**　按 `(相对路径, 规则, 归一化消息, 源码锚点)` 建 `Counter`。锚点从各自版本取命中行文本及必要的相邻非空行，排除绝对行号。先一一消去相同项，再按前三项配对。相同规则及消息数量增加的部分一定是新增，不能被一条旧诊断重复抵消。只有位置平移且锚点能确认时才豁免。剩余同类诊断无法区分迁移和替换时交给 REVIEW。保存原始位置供人检查，整个过程禁止自动修复。

**合并规则**　每项都带 `reason` 和具体 `delta`。已确认输入非法或基础设施异常优先停止；证据齐全时，明确失败优先于需复核，全部适用项通过才能返回 PASS。例：B 的 a 失败、b 通过，P 的 a 通过、b 跳过，应明确返回 `NEW_REGRESSION` 和 b 的 `PASS → SKIP`。

**本段验收**　用 [FakeDocker](../tests/test_sandbox.py) 断言新旧挂载和固定参数。用真实容器确认写源码失败、写结果成功、两个检查互不读取旧结果、超时后容器被销毁。另造超过 10,000 字符的 stdout，检查 JSON 完整时判定正确、JSON 截断时拒绝。

## 4. D1.3 · 导出补丁并在新进程重放

### 4.1 在工作区边界检查补丁（约 40 分钟）

在 `Workspace.export_checked_diff()` 中按顺序做三项检查。不要把模型可见的 `git_diff` 字符串当作补丁。

1. **扫描整个 edit。** 排除临时 Git 元数据，先检查文件类型和链接，再比较基线清单与实际清单。必须非空且全部为已跟踪、位于源码根内的 `.py` 普通文本文件修改。拒绝新增（含被忽略文件）、删除、重命名、权限或类型变更、二进制、测试及配置的改动。用路径组件判断根，`app2` 不属于 `app`。首日编辑器不暂存文件，索引发生变化也拒绝。
2. **导出字节。** 在临时 Git 内用 `git diff --raw -z --no-renames <base_tree> --` 核对变更集合与 mode，检查 `--numstat -z` 的二进制标记。再用 `git diff --no-color --no-ext-diff --no-textconv --no-renames --full-index <base_tree> --` 取 bytes。禁止 `text=True`、截断或转换换行。存补丁 SHA-256 和 edit 完整文件树摘要。先扫描全树再筛选，避免只导出 app 时悄悄漏掉修改测试的行为。
3. **独立应用。** `apply_checked()` 从 base 创建新的临时 Git 副本，使用相同索引规则。通过 stdin 依次执行 `git apply --check --index -` 和 `git apply --index -`，不用 `--unsafe-paths`。重新比较临时索引与基线树的路径、类型、模式，再扫描磁盘。要求路径集合与候选相同，文件树摘要等于 edit 的摘要。应用后的检查以该副本为源，不把临时 `.git` 放入测试容器。导出和复验共用同一套源码范围校验。

负例至少覆盖空 diff、仅修改 tests、同时修改源码和配置、忽略文件、非法路径、模式变化、含 CRLF 的原始字节、超过工具输出上限的补丁、无法应用、应用后摘要不同。无法无损重建的候选不交付。

### 4.2 只实现一套判定逻辑（约 35 分钟）

在 `resolver/verify.py` 暴露内部 `verify_candidate` 和外部 `verify`。以下为调用顺序伪代码，省略错误转换、计时和清理。所有调用只传数据和检查执行器，不接收 Client。

```python
def verify_candidate(work, baseline, proof, patch, checks) -> Verification:
    with work.apply_checked(patch) as clean:
        after = checks.collect(clean, proof)  # 独立复现、公开回归、可选 lint
    return decide(
        compare_repro(proof, baseline.repro, after.repro),
        compare_regression(baseline.regression, after.regression),
        compare_lint(baseline.lint, after.lint),
    )

def verify(repo: Path, bundle: Path) -> Verification:
    run = load_verified_bundle(bundle)         # 先核验版本、路径、哈希、配置
    checks = open_checks(run.profile, image_id=run.image_id)
    with open_workspace(repo, run.base_sha, run.profile, out=None) as work:
        require_same_view(work, run)
        before = checks.collect(work.base, run.proof)
        require_same_proof_and_baseline(before, run)
        result = verify_candidate(work, before, run.proof, run.patch, checks)
        return reconcile_with_recorded_checks(result, run)
```

**手写驱动**　`tests/resolver/test_replay.py` 在调用生产函数之前准备 B，先跑公开回归和 lint，再跑 §1 的独立复现并冻结。之后才在 edit 替换那一行，导出完整候选，保存 `attempts/01.patch`，调用 `verify_candidate`，最后调用 `seal_bundle`。同一次生成允许复用 B。失败记录同样封存，禁止发布 `fix.patch`。Day 2 只替换提出复现与编辑的部分。

**独立复验**　换一个进程，删除临时工作区后只提供仓库和已封存运行包。按包内 SHA 重建 B，不要求当前 HEAD 恰好等于该 SHA。重新执行 B 与 P 的检查，不能信任之前写下的 PASS。配置了 lint 时正常路径共六次检查。对比节点状态、失败指纹、诊断多重集、断言位置和项目内容，排除每次都变的检查 ID、耗时和临时路径。输入一致却得到不同语义结果时转人工，输入损坏时直接报错。

### 4.3 最小运行包与 CLI（约 25 分钟）

新增 `resolver/artifacts.py`。用 `save_attempt` 写原始字节，`seal_bundle` 最后原子写 `manifest.json` 作为封存标志，`load_verified_bundle` 只接受完整的已交付包。没有清单的中断目录不能复验。先实现下表，完整报告排版与模型轨迹留给 Day 2。

| 相对路径 | 写入内容及读取约束 |
|---|---|
| `manifest.json` | `schema_version=1`、run_id、harness_sha、base_sha、view=local、过滤规则版本、view_sha256、image_id、可选 repo_digests、实际 argv、预算与耗时、冻结与首次编辑的时间、status、reason、最后候选编号、变更路径、tree_sha256、文件哈希表。手写驱动记录 model=null、model_calls=0 |
| `profile.toml` | 实际使用的原始配置字节。重读后重新构造受限命令，核对清单，禁止直接执行清单里的 argv |
| `repro/spec.json`、`repro/test_repro.py` | targets、controls、evidence、预期失败位置和类型、源码哈希与冻结源码。两者都纳入哈希，防止只替换目标列表 |
| `attempts/01.patch`、`checks.json` | 本轮候选完整字节、B/P 逐节点阶段记录、失败摘要、lint 差异、完整性与判定。早期失败时仅写已有证据和阻塞原因 |
| `fix.patch` | 仅宿主判定 `VERIFIED` 后写入，必须与通过的最后候选逐字节相同 |

哈希表覆盖除 manifest 自身外的全部必需文件。读包时按固定相对路径和编号校验，拒绝缺项、链接、路径穿越、未知版本与非 local 视图。先核验再启动容器。哈希只能检出不一致，首版仅复验自己生成或已审查的包。

在 [cli.py](../cli.py) 的 `_build_parser()` 注册 `verify --repo PATH --run PATH`，两个参数均必填。在 `main()` 单独分支延迟导入 `resolver.verify.verify`，直接返回退出码。建议输出一行摘要及包外的 `<run目录名>.replay-<新ID>/verification.json`，记录补丁哈希、原因与新检查结果。创建前校验输出路径位于原仓库和包外，绝不覆盖原包或上次复验。

| 内部结果 | 首次宿主状态 | 独立 verify 输出与退出码 | 例子 |
|---|---|---|---|
| PASS | `VERIFIED` | `REPLAY_PASS` · 0 | 同一补丁在重新构建的 B/P 上满足全部门槛 |
| FAIL | `FAILED` | `REPLAY_FAIL` · 1 | 候选不合规、无法应用或明确不满足检查 |
| REVIEW | `NEEDS_HUMAN` | `NEEDS_HUMAN` · 2 | 结果不稳定、旧失败变种或全局预算用尽 |
| ERROR | `INFRA_ERROR` | `INFRA_ERROR` · 3 | 未交付包、哈希不符、无该提交或镜像、报告损坏、命令超时 |

失败候选在 `verify_candidate` 上断言 FAIL。拿失败运行包去调用公开 `verify` 属于输入错误，不能为了演示退出码 1 给坏包伪造 `VERIFIED`。CLI 各退出码用注入的 `Verification` 单测覆盖。用 `verify` 专属参数错误处理把缺参映射为 3，保留旧命令的 argparse 行为。

从工作开始使用单调时钟，单次检查限时取 `min(command_seconds, 剩余总秒数)`。全局预算先耗尽时返回 REVIEW。独立复验另起计时，不改原有计数。现有解析器构建帮助文本会调用 [default_model()](../agent/client.py) 读取 dotenv，测试仅删除环境变量不够。单测将 `create_client` 替换为一旦调用就抛错的函数，集成测试在禁用 dotenv 加载且无密钥的子进程里验证。

### 4.4 最后一次端到端验证（约 20 分钟）

单测用临时小仓库、手写报告和假 Docker 完成。真实 v4 测试标记 `@pytest.mark.docker`，使用 [docker_preflight](../tests/conftest.py) 与固定提交。把同级仓库的检查放进 Docker 夹具，避免 pytest 收集单测时就访问该目录。

| 建议测试名 | 运行方式 | 最小断言 |
|---|---|---|
| `test_candidate_matrix` | 单测，注入 §1 三组结果 | 每组都经过生产判定函数，失败组无交付补丁 |
| `test_bundle_integrity` | 单测，每次复制一份完整包 | 分别修改 spec、冻结源码或补丁，均在启动容器前拒绝。模拟原镜像 ID 缺失，不能回退到同名 tag |
| `test_v4_candidate_matrix` | Docker，三个独立工作区 | §1 三份真实修改均被正确分类。检查原仓库前后状态、具体失败节点和原始补丁字节 |
| `test_v4_replay_without_key` | Docker，手写驱动生成正确包并退出工作区上下文 | 用 `sys.executable` 启动 CLI 两次，两个退出码均为 0，复验输出位置不同，包内所有文件摘要保持不变 |

以下命令供实现后从主仓库根执行。若缺同级仓库，先按 [README](../README.md) 准备独立 benchmark。旧 [test_dataset.py](../tests/test_dataset.py) 也依赖它。禁止用 `solve` 或 `compare` 准备工作区。

```powershell
# 快速反馈，不需要同级仓库
python -m pytest tests/resolver tests/test_subprocess_audit.py tests/test_sandbox.py tests/test_sandbox_image.py -q -m "not docker"

# 真实验收。仅核对 SHA，不改动 benchmark 工作树
git -C ../issue-pilot-benchmark rev-parse HEAD
python cli.py sandbox doctor
python cli.py sandbox build
python cli.py sandbox doctor --require-image
python -m pytest tests -q -m "not docker"
python -m pytest tests/resolver tests/test_sandbox_docker.py -q -m docker -rs
```

集成测试中实际重放的命令形如 `python cli.py verify --repo ../issue-pilot-benchmark --run <测试生成的成功包目录>`。打印该路径方便手工复查。没有 Docker、未安装 observer、缺少 v4 或测试全部跳过时，将真实验收标为待验证。

## 5. Day 1 交接清单

- [ ] R2 在正常和异常退出时都成立。连续运行没有遗留，原仓库 HEAD、索引和文件内容不变。
- [ ] B 确实因求和断言失败。编辑时间晚于冻结时间，P 与 B 使用相同复现字节。检查器不写入源码。
- [ ] 15 通过，14 被冻结测试拒绝，破坏 average 被回归拒绝。已有无关失败可保留，PASS 转 SKIP、新增 Ruff 与残缺报告均未放行。
- [ ] 正确包在无密钥新进程两次得到 `REPLAY_PASS`，只读原包，错误候选只有尝试记录。至少保留一个正确包与一个失败目录供 Day 2 调试。
- [ ] 旧命令和沙箱默认参数的测试通过。没有修改 benchmark、引入 eval 依赖或接入任何隐藏测试。

Day 2 可直接调用 `validate_repro → export_checked_diff → verify_candidate → seal_bundle`。若时间不足，先延后报告美化和额外样例，保留原仓保护、冻结证据、正反例和真实干净重放作为进入 Day 2 的条件。
