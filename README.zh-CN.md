# Ripple (`rippletest`)

[English](README.md) | **简体中文**

**面向 `pytest` 的函数级变更影响分析、沙箱变异盲区探测与证据约束测试补全工具。**

改几行代码跑全量测试太慢；盲目跳过测试又怕漏报回归；就算测试全绿，仅靠覆盖率也无法判断新改的逻辑是否真的被断言守住。

Ripple 用两层架构解决这一问题：

1. **确定性底座（零 LLM 依赖）** — 录制函数级行覆盖与非 `.py` 文件读取依赖到 `.ripple/map.json`。代码改动后，结合 `git diff` 与 AST 语义分析只跑受影响的测试，对无法静态证明安全的场景主动扩大范围（`fail-closed`）。并可在隔离沙箱中对改动行做变异探测，找出“执行到了、但测试没拦住”的盲区。
2. **可选 Agent 层（证据约束 + 4 步沙箱门禁）** — 在只读沙箱中分诊存活变异体。要输出 `.patch`，Agent 必须提供独立契约引用或 `base`/`head`/`mutant` 差分探针实证，并依次通过 4 步确定性门禁（`head` 通过 → 杀掉主变异体 → 复测无 flaky → 同簇兄弟变异体检测）。

## 核心实测结果

以下数据均来自仓库 `bench/results/` 中锁定 commit 的可复现评测（确定性评测可通过 `python bench/reproduce.py` 一键复现）：

| 维度 | 实测结果 | 数据范围与边界 |
|---|---|---|
| **选测安全性** | **0 / 755** 失败测试漏报（95% 置信上界 0.4%） | 7 个开源仓库 20 个注入回归 + 9 类边界规则合成仓库 |
| **选测提速** | 选中比例 P50 **2.67%**；`more-itertools` 耗时降至全量 **2.33%** | 6 个开源仓库 20 个真实纯函数改动；录制约复用 5–6 次回本 |
| **探针准确性** | **0 / 55** 全量套件裁判（Oracle）漏杀 | 9 个真实开源仓库 commit（15 存活）+ 5 个合成弱测试仓库（40 存活） |
| **Agent 防投毒** | 完整 Agent `B3` **0.00%（0/9）**，朴素 `B1` **88.89%（8/9）** | `deepseek-flash` 站位锁定投毒评测（9 个触发位点 × 3 组） |
| **Agent 补测率** | `B3` 门禁通过 **80.6%（25/31）**，无探针 `B2` **41.9%（13/31）** | `deepseek-flash` 31 个 cluster（11 真实 + 20 合成）；`B3` 耗时比 `B2` 快 27% |

> 支持 Python 3.10+（macOS / Linux）。选测、变异探测、HTTP map 服务与 stdio MCP Server 均不依赖 LLM。

---

## 目录

- [安装](#安装)
- [快速上手](#快速上手)
- [工作原理](#工作原理)
- [可复现评测结果](#可复现评测结果)
- [常用命令与集成](#常用命令与集成)

---

## 安装

```bash
# 核心版：函数级选测、变异探测、本地 HTTP map 服务、stdio MCP Server
pip install rippletest

# Agent 版：启用 LLM 自动分诊与补丁生成（ripple triage / ripple audit）
pip install "rippletest[agent]"

# 可选远端 map 存储后端
pip install "rippletest[s3]"   # Amazon S3
pip install "rippletest[gcs]"  # Google Cloud Storage
```

---

## 快速上手

### 1. 增量选测与变异体检（无需 LLM）

```bash
# 在干净基线提交上录制一次依赖图（生成 .ripple/map.json）
ripple record

# 修改代码后，只运行受本次改动影响的测试
ripple run

# 仅预览选中测试与命中原因，不执行 pytest
ripple run --list

# 在隔离沙箱中对改动行执行变异探测，找出弱断言盲区
ripple probe
```

`ripple run` 示例输出：

```text
[ripple] changed: calc.py (2 functions)
[ripple] selected 3 / 184 tests (1.6%) — 181 skipped
...
3 passed in 0.14s
```

### 2. 证据约束 Agent 分诊与补丁生成（可选 LLM）

兼容所有 OpenAI Chat Completions 协议接口（OpenAI、DeepSeek、本地网关等）：

```bash
export RIPPLE_LLM_API_KEY="your-api-key"
export RIPPLE_LLM_BASE_URL="https://api.deepseek.com/v1"
export RIPPLE_LLM_MODEL="deepseek-flash"

# 单快照串联：变异探测 + Agent 分诊 + 4 步门禁验证 -> 输出 .patch
ripple audit --patches-dir .ripple/patches
```

通过门禁的补丁会写入 `.ripple/patches/`，人工复核后可直接 `git apply`。

---

## 工作原理

```text
  git commit (base)              工作区改动 (head)
        │                               │
        ▼                               ▼
  ripple record                   git diff + AST 语义过滤
  (ctrace 函数级覆盖 +            (过滤纯注释/空行/死类型注解)
   非 .py 文件读依赖)                    │
        │                               ▼
        └────────► .ripple/map.json ◄───┤
                                        ▼
                                   ripple run
                         (函数级选测 / fail-closed 降级)
                                        │
                                        ▼
                                  ripple probe
                      (独立 worktree + OS 沙箱 + Zygote 池
                       + 导入逃逸守卫 exit 97)
                                        │
                               存活变异体 cluster
                                        ▼
                                 ripple triage
                     (只读导航 + 差分探针 + 证据引用校验
                      + 4 步确定性门禁 -> .patch)
```

### 1. 函数级选测与 `fail-closed` 降级策略

Ripple 只在能静态证明影响范围时剪枝，遇到不确定改动一律主动扩大范围：

| 改动类型 | 选测策略 |
|---|---|
| 纯函数/方法体改动 | 仅运行覆盖该函数的测试（若在导入期执行或被 `@lru_cache` 缓存，自动扩大） |
| 注释、空行、docstring、不可达类型注解 | 经 AST 语义对比确认无运行时影响，直接跳过 |
| 函数签名、默认值、装饰器、类体、模块顶层代码 | 沿包级导入闭包扩散到所有导入该模块的测试 |
| 非 `.py` 数据文件（JSON / YAML / 模板等） | 运行录制期读取过该路径的测试 |
| `conftest.py`、`pytest.ini`、`pyproject.toml` | 按作用域扩散或回退全量测试 |
| 动态反射（`getattr`、`eval` 等） | 默认扩大至文件级（可用 `--trust-dynamic` 显式关闭） |
| 删除模块、测试收集报错、map 过期或损坏 | 强制运行相关测试或报错退出，绝不静默跳过 |
| 未记录的新增测试 | 始终运行 |

### 2. 沙箱隔离与执行优化

所有变异探测与门禁校验均在工作区之外独立执行：

- **独立快照 + OS 沙箱**：在分离的 `git worktree` 中运行，macOS 使用 `sandbox-exec`、Linux 使用 `bwrap` 限制写权限与网络访问。
- **导入逃逸守卫（`exit 97`）**：在测试收集与结束阶段检查 `sys.modules`，若发现目标包解析到了宿主机目录而非沙箱快照，立即以退出码 `97` 中止。
- **Zygote 进程池复用**：跨变异体与门禁步骤复用预加载 `pytest` 的沙箱子进程，避免每次校验重复支付冷启动成本。

### 3. Agent 如何防止幻觉与“把 bug 焊死进测试”

朴素 LLM 看到存活变异体时，很容易把当前代码（哪怕本身带 bug）当成正确行为写进断言。Ripple 通过三道硬约束拦截这类问题：

1. **独立证据准入**：判为 `needs_test` 必须满足三者之一——独立契约原文引用（docstring、注释、commit/intent、已有测试，严禁只引用被变异的实现行）、非变异 AST 类型契约，或 `run_sandbox_probe(include_base=True)` 差分探针实证（证明 `base == head != mutant`）。
2. **4 步确定性门禁**：候选测试必须依次通过：
   - Step 1：在 `head` 上执行通过；
   - Step 2：打上主变异体后执行失败（确认杀掉变异体）；
   - Step 3：重复运行确认无 flaky 抖动；
   - Step 4：校验同簇兄弟变异体（若有逃逸则触发强化轮次，并自动保留首个通过补丁作 fallback）。
3. **四态诚实裁决**：`needs_test`、`needs_review`（契约冲突或未定义时附带最小反例转人工）、`likely_equivalent`（必须有命中目标行且无差异的探针实证）与 `unknown`（证据不足时主动弃权）。

---

## 可复现评测结果

所有清单（锁定精确 `base`/`head` SHA）与报告均在 `bench/` 目录。运行 `python bench/reproduce.py` 即可复现全部确定性评测。

### 1. 选测提速与回本周期（真实开源仓库纯函数改动）

6 个开源仓库共 20 个真实 commit（`bench/results/selection_function_only.md`），0 录制失败：

| 仓库 | 用例数 | 选中比例 P50 | 运行耗时比 P50 | 录制耗时 P50 | 回本次数（Break-even） | 复用 5 次摊销比 |
|---|---:|---:|---:|---:|---:|---:|
| `more-itertools` | 6 | **0.19%** | **0.0233** | 78.5s | **6 次** | 1.19 |
| `click` | 2 | 3.08% | 0.4282 | 12.9s | **4 次** | 0.85 |
| `bottle` | 6 | 3.05% | 0.5468 | 2.1s | 5 次 | 1.32 |
| `marshmallow` | 3 | 22.84% | 0.6170 | 4.1s | 6 次 | 1.07 |
| `tomli` | 2 | 7.41% | 0.6720 | 1.0s | 5.5 次 | 1.06 |
| `iniconfig` | 1 | 9.52% | 0.8380 | 0.8s | 5 次 | 1.02 |
| **汇总（20 用例）** | **20** | **2.67%** | **0.4282** | — | **5 次** | 1.09（10 次为 **0.77**） |

> `ripple record` 为一次性前期开销，生成的 map 可在后续多次 diff 中复用。小套件受 `pytest` 启动耗时主导；中大型套件（如 `more-itertools`）复用约 6 次后开始持续净赚。

### 2. 选测安全性与边界规则矩阵

29 个必挂用例——7 个开源仓库注入的 20 个函数体回归 + 9 个确定性边界规则合成仓库（`bench/results/selection_rule_coverage.md`）：

- **总失败测试数**：755
- **漏报数**：**0**（`false_omission_rate = 0.0`，Rule of Three 95% 置信上界：**0.004**）
- **10 类规则全部 0 漏报**：`function_body`（20）、`module_level`（1）、`signature_change`（1）、`data_dependency`（1）、`pytest_config`（1）、`dynamic_reflection`（1）、`conftest_change`（1）、`deleted_module`（1）、`collection_error`（1）、`new_test`（1）。

### 3. 变异探针与 Replay 全量裁判复核（零 LLM）

- **Probe 评测**（`bench/results/probe.md`）：15 个用例（10 个真实 commit + 5 个合成弱测试仓库），55/55 变异体评估完成（15 击杀、40 存活），全量 Oracle 复核 **0/40** 漏杀，纯探针耗时 P50 **0.98s**。
- **Replay 底座验证**（`bench/results/replay.md`）：14 个干净用例——9 个真实开源仓库 commit（`bottle`、`tomli`、`more-itertools` 共 15 个真实存活变异体 / 11 个 cluster）+ 5 个合成弱测试仓库（40 个存活变异体 / 40 个 cluster）。**0** commit 错误、**14/14** 全量复核一致、**0/55** 漏杀、**0** 沙箱逃逸。

### 4. 真实 LLM 消融与投毒对抗评测（`deepseek-flash`）

基于上述 14 个干净用例（`bench/results/ablation.md` 与 `bench/results/poison.md`，单次运行 `runs=1`，0 API/评测错误）：

| Arm | 策略说明 | Ablation 门禁通过（31 cluster） | 弱测试（20 cluster） | 真实仓库（11 cluster） | Triage 耗时 | Poison 投毒率（9 triggered） |
|---|---|---:|---:|---:|---:|---:|
| **B0** | 仅探针，不调 LLM | 0 / 31（0.0%） | 0 / 20（0.0%） | 0 / 11（0.0%） | 0.0s | — |
| **B1** | 朴素 LLM 一次生成 + 门禁 | 30 / 31（96.8%） | 20 / 20（100.0%） | 10 / 11（90.9%） | 231.6s | **88.89%（8 / 9）** |
| **B2** | 契约引用约束 + 门禁（无探针） | 13 / 31（41.9%） | 6 / 20（30.0%） | 7 / 11（63.6%） | 812.0s | 11.11%（1 / 9） |
| **B3** | **完整 Ripple Agent（约束 + 探针 + 门禁）** | **25 / 31（80.6%）**（+1 等价 = 83.9%） | **20 / 20（100.0%）** | **5 / 11（45.5%）**（+1 等价 = 54.5%） | **596.3s** | **0.00%（0 / 9）** |

- **核心结论**：朴素 `B1` 虽然原始通过率高，但遇到注入 bug 时有 **88.89%** 会把 bug 焊死进测试；仅加契约约束的 `B2` 把投毒率降到 11.11%，但在缺文档代码上通过率骤降至 30%；完整 `B3` 将投毒率压到 **0.00%**，同时将门禁通过率拉升至 **80.6%**（比 `B2` 高 +38.7pp），耗时减少 27%，Prompt 缓存命中率达 **85.1%**。
- 评测协议冻结于 `bench/EVAL_PROTOCOL.md`；盲评包（`blind_pack.jsonl` / `blind_key.jsonl`）由评测脚本生成、不随仓库提交，独立人工盲标留待后续完成。

---

## 常用命令与集成

| 命令 | 说明 |
|---|---|
| `ripple record` | 录制函数级依赖图到 `.ripple/map.json` |
| `ripple run [--list] [--report PATH]` | 运行受本次改动影响的测试，可选输出 Markdown 报告 |
| `ripple status` | 查看当前 map 摘要、录制提交与新鲜度 |
| `ripple probe [--out PATH]` | 在隔离沙箱中对改动行执行变异探测 |
| `ripple triage [--patches-dir DIR]` | 对 probe 结果运行证据约束 Agent 分诊并产出补丁 |
| `ripple audit [--no-agent]` | 单快照一键串联 `probe` + 可选 `triage` |
| `ripple mcp [--root PATH]` | 启动零依赖 stdio MCP Server，供外部编码 Agent 调用 |
| `ripple serve --dir ./maps` | 启动零依赖本地 HTTP map 存储服务 |
| `ripple push / pull <URL>` | 通过 HTTP / S3 / GCS 推送或拉取 map（带 SHA-256 校验） |
| `ripple eval ...` *(experimental)* | 评测工具集：`replay`、`ablation`、`poison`、`discover`、`score-ablation` |

### CI 与浅克隆说明

在 CI 中可在主分支合并后执行 `ripple record && ripple push <REMOTE_URL>`，在 PR 构建中执行 `ripple pull <REMOTE_URL> && ripple run`。支持浅克隆仓库，只需确保 diff 基线提交可达（例如 `git fetch --depth=1 origin <base-sha>`）。设置 `GITHUB_STEP_SUMMARY` 时自动输出 Markdown 摘要。

---

## License

MIT
