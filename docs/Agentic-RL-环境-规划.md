# Agentic RL 环境：开发规划

> 定位：**不训练模型**。把 SpendGuard 包装成一个「可交互、可验证、可复现」的 Agent 环境，
> 产出 baseline 对照与奖励设计的实证结论。
>
> 对应业界术语：**RLVR（RL with Verifiable Rewards）** 的环境侧。
> 状态：规划稿（待确认后开工）｜ 预计 6 个工作日

---

## 一、目标与非目标

### 目标

1. 提供标准 `reset / step` 接口的环境，一条用例 = 一局（episode）；
2. 用**确定性 verifier** 给奖励（不靠人打分、不靠模型当裁判）；
3. 跑通三个 baseline（随机 / 规则 / LLM），产出可复现对照表；
4. 用数据回答四个问题：稀疏奖励有多难、效率惩罚的副作用、奖励黑客长什么样、步数上限该设多少。

### 非目标（写清楚，避免被问穿）

| 不做 | 原因 |
|---|---|
| 训练 / 微调模型 | 无 GPU，小规模训练结果不可信；项目定位是环境层 |
| 追求 SOTA | 环境只有一个领域，结论不追求泛化 |
| 接入真实业务系统 | 环境必须可复现，接真实系统就不可复现了 |
| 做 RL 框架 | 用最简单的接口，让读者 10 分钟看懂 |

---

## 二、设计

### 2.1 环境接口

```python
@dataclass(frozen=True)
class Action:
    kind: Literal["tool", "final"]
    tool: str | None = None          # review_document_set / cite_clause / ...
    arguments: dict[str, Any] = field(default_factory=dict)
    conclusion: Literal["pass", "manual", "reject"] | None = None  # kind == "final" 时必填
    cited_clauses: tuple[str, ...] = ()                            # kind == "final" 时可选

@dataclass(frozen=True)
class Observation:
    case_id: str
    remaining_steps: int
    last_result: dict[str, Any] | None   # 上一步工具返回（截断到 2KB）
    called: tuple[str, ...]              # 已调用过的 (tool:args_hash)，用于检测重复
    done: bool

@dataclass(frozen=True)
class StepResult:
    observation: Observation
    reward: float
    done: bool
    info: dict[str, Any]                 # 本步判定依据，便于事后分析

class SpendGuardEnv:
    def reset(self, case_id: str | None = None) -> Observation: ...
    def step(self, action: Action) -> StepResult: ...
```

**动作空间**：复用 MCP 的 4 个工具（`review_document_set` / `cite_clause` / `list_anomaly_codes` / `normalize_money`）
+ 一个终止动作 `final`。**不新增工具**——环境的能力上限就是系统的能力上限。

**步数上限**：默认 6。理由：规则策略 2 步（审核 + 取证）即可满分，留 4 步给探索。

### 2.2 奖励函数（核心，两档可切换）

```python
reward = 结论分 + 证据分 - 步数惩罚 - 违规惩罚
```

| 项 | 取值 | 说明 |
|---|---|---|
| **结论分** | 对 +0.7 / 错 0 | `can_pay` 与 `disposition` 同时正确才算对 |
| **证据分** | 命中 gold clause +0.3 / 未命中 0 | 只在 `final` 时结算 |
| **步数惩罚** | 每步 −0.02，下限 −0.12 | 鼓励早停，但不至于让模型不敢查 |
| **违规惩罚** | 重复同一调用 −0.1；未调用 `review_document_set` 直接 `final` −0.3 | 直接针对奖励黑客 |

**两档对照**：

- `sparse`：只有结论分（0 / 0.7），用来演示"稀疏奖励有多难"；
- `shaped`：四项全开，用来演示"塑形奖励会不会被钻空子"。

> 两档不是参数，是两个独立 reward 函数，报告里并排跑。

### 2.3 为什么 verifier 不可作弊

| 性质 | 来源 |
|---|---|
| 判定标准不公开给策略 | 环境内部读取 `data/eval/w3_cases.jsonl` 的 `codes`；策略只能通过工具看到部分信息 |
| 题目不可改 | 数据集 sha256 冻结，改了 CI 会红 |
| 判定与策略无关 | 奖励由规则引擎 + 冻结标签计算，不经过 LLM |
| 重复调用可检测 | 按 `(tool, args_hash)` 去重计数 |

### 2.4 数据切分

| 集合 | 数量 | 用途 |
|---|---|---|
| train | 100 | 允许调 prompt / 调策略 |
| dev | 25 | 选超参（步数上限、惩罚权重） |
| **test** | 25 | **只跑一次**，报告里单独列 |

切分按 `case_id` 哈希固定，写进脚本常量，防止"不小心"换切分。

---

## 三、三个 baseline

| 策略 | 做法 | 预期 |
|---|---|---|
| `RandomPolicy` | 随机选工具 / 随机结论 | 成功率 ≈ 1/3（三选一） |
| `RulePolicy` | 调 `review_document_set` → 按返回的 `clause_no` 调 `cite_clause` → final | **100%，平均 2–3 步** |
| `LLMPolicy` | DeepSeek function calling，最多 6 步，强制 `final` 收尾 | 待测，预期 70–85% |

**统一指标**：成功率 / 平均步数 / 平均 token / 单局成本 / reward 均值与方差 / 失败类型分布。

---

## 四、实验设计（先写假设，再跑）

| # | 假设 | 判定标准 |
|---|---|---|
| H1 | 规则策略 100%，平均步数 ≤ 3 | 强化"环境可解"的信心 |
| H2 | `sparse` 下 LLM 成功率显著低于 `shaped` | 差值 > 10pt，跑 3 次 |
| H3 | 加效率惩罚后 LLM 平均步数下降，成功率不显著下降 | 步数 −20% 且成功率变化 ≤ 5pt |
| H4 | 存在奖励黑客：未取证直接下结论的比例 > 5% | 统计 `final` 前是否调用过 `review_document_set` |

**每个配置跑 3 次**，报告给均值与极差（沿用 `AGENTS.md` 的"任何提升必须跑 3 次"）。
**test 集只跑一次**，跑完写进报告就不再动。

---

## 五、里程碑

| 阶段 | 内容 | 产出 | 验收 |
|---|---|---|---|
| **M1**（1–2 天） | 环境骨架 + verifier + 单元测试 | `rl_env/env.py`、`verifier.py`、`test_rl_env.py` | `pytest` 通过；脚本能跑通一局并打印 reward |
| **M2**（2 天） | 三个 baseline + rollout 脚本 | `baselines.py`、`run_rollout.py` | 一张三行对照表（成功率/步数/成本） |
| **M3**（2 天） | 实验 + 报告 | `docs/Agentic-RL-环境.md`、结果 JSON | H1–H4 逐条有结论，含 reward 曲线 |
| **M4**（1 天） | 打磨 + 接线 | README 一节、CI 加一步、`make` 式命令 | CI 绿；陌生人按 README 能复现 |

**总计 6 个工作日**（不含反复调 prompt 的时间）。

---

## 六、文件结构

```
src/spendguard/rl_env/
  __init__.py
  types.py        Action / Observation / StepResult
  env.py          SpendGuardEnv（reset / step / 终止判定）
  verifier.py     结论分 / 证据分 / 惩罚
  policies.py     Random / Rule / LLM 三个策略
  runner.py       rollout 循环 + 结果落盘
scripts/
  run_rollout.py  CLI：--policy rule --reward shaped --split test --runs 3
  replay_episode.py  单局回放，打印每一步的 reward 明细
tests/
  test_rl_env.py       环境语义（reset 幂等、步数上限、非法动作）
  test_verifier.py     奖励计算（含奖励黑客用例）
docs/
  Agentic-RL-环境.md   最终报告
```

---

## 七、风险与对策

| 风险 | 对策 |
|---|---|
| LLM 调用不稳定 / 贵 | 缓存每一次 (prompt, response) 到 JSONL，重跑直接回放 |
| 结论不显著 | 提前定义"显著"（见 H 表），不显著就如实写 |
| 被质疑"没训练" | 文档开头就写明定位是环境层；`非目标` 表里也写了 |
| 被试玩坏（重复调用刷分） | 去重惩罚 + 单局步数上限 |
| 数据泄漏 | test 集切分写死；报告标明"test 只跑一次" |

---

## 八、和现有项目的关系

| 复用 | 从哪来 |
|---|---|
| 用例与标签 | `data/eval/w3_cases.jsonl`（已冻结） |
| 工具 | `src/spendguard/mcp/tools.py`（刚合并） |
| 判定 | `src/spendguard/match/engine.py` |
| 审计轨迹 | `agent/harness.py` 的 audit |
| 测试纪律 | `AGENTS.md`（三次取均值、不改口径） |

**新增代码约 800–1000 行**，其中一半是策略与脚本，核心环境不到 300 行。

---

## 九、简历与面试怎么讲

**简历一句话**：
> 把审核系统包装为 Agentic RL 环境（确定性 verifier，无人工打分），
> 用随机/规则/LLM 三个 baseline 量化稀疏奖励与奖励黑客问题。

**三个预期追问**：

| 问 | 答什么 |
|---|---|
| "你为什么不做训练？" | "没有 GPU，小规模训练结果不可信。我做的是训练的前置问题——环境和奖励，这个不需要 GPU 也能做出可信结论。" |
| "你的奖励会不会被钻空子？" | 直接给数据：未取证就下结论的比例、重复调用比例、去重惩罚前后的对比。 |
| "这和环境有什么关系？" | "环境可解（规则 100%）、有区分度（LLM 70–85%）、不可作弊（标签冻结）——这是 RL 能起作用的前提。" |

---

## 十、验收标准（DoD）

- [ ] `pytest` 全绿，且新增测试 ≥ 20 条
- [ ] `run_rollout.py --split test --runs 3` 能一条命令复现报告里的表
- [ ] 报告里每个数字都能追到 `results/*.json`
- [ ] 至少一个**奖励黑客案例**被具体描述（哪条用例、哪一步、怎么钻的空子）
- [ ] README 有 10 行以内的"怎么跑"
- [ ] 不新增第三方依赖（沿用零依赖传统；LLM 走 stdlib urllib）

---

## 十一、需要你拍板的三件事

1. **步数上限 6** 是否合适？（规则策略 2 步，留 4 步探索）
2. **结论分 0.7 / 证据分 0.3** 的配比——证据要不要给更高权重？
3. **test 集 25 条**够不够？（150 条里切 100/25/25）
