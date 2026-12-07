# W2 设计：取证 Agent

> 目标：把「匹配结论」变成「可解释的审核意见」——结论从哪来、依据哪条、建议怎么处置、每一步谁调的。

## 一、状态图

```
intake ──→ scan ──┬─(有异常)──→ collect ──→ decide ──→ commit
                  └─(无异常)──────────────→ decide ──→ commit
```

| 节点 | 职责 | 关键动作 |
|---|---|---|
| `intake` | 清点单据、确认审核时点 | 记录 `documents` 清单 |
| `scan` | 跑三方匹配 | 调 `run_match`（纯规则引擎） |
| `collect` | **按异常去取证** | 命中条款号 → `get_clause`；只有条款类型 → `find_clauses` |
| `decide` | 定处置 | `Verdict.top_disposition`（拒绝 > 转人工 > 补材料 > 通过） |
| `commit` | 出报告 + 审计 | 模板渲染，**不调模型** |

**为什么 `collect` 放在 `scan` 之后**：先知道"哪里不对"，才知道"该查哪条"。反过来会把 10 份合同全读一遍，token 和延迟都不可控。

## 二、工具契约（5 个，全只读）

| 工具 | 输入 | 输出 | 用途 |
|---|---|---|---|
| `run_match` | 无 | 异常列表 | 三方匹配 |
| `get_clause` | `clause_no` | 条款原文 + 页码 | 命中具体条款号时取证 |
| `find_clauses` | `kind` | 条款列表 | 只知道类型时兜底 |
| `get_history` | 无 | 已占用额度、历史票号 | 查重与累计 |
| `get_document` | `doc_type` | 单据元信息 | 核对单据是否存在 |

**没有写工具**：不下单、不付款、不改单据。这是能力边界，不是没做完。

## 三、Harness 的四条治理

所有调用必须走 `Harness.call`，模型拿不到工具句柄。

| 机制 | 行为 | 测试 |
|---|---|---|
| **白名单** | 不在本流程允许列表 → `ToolDenied`，**先于**注册表查询（不泄漏"是否注册"） | `test_tool_not_in_whitelist_denied_before_registry_lookup` |
| **预算** | 次数/token 超限 → `BudgetExceeded`，**抛错不降级** | `test_budget_exhaustion_raises` |
| **幂等** | 同工具同参数，本任务内只执行一次 | `test_idempotent_same_args_hits_cache` |
| **审计** | 每次调用（含被拒、含命中缓存）留一条记录 | `test_every_run_is_audited` |

审计样例（`W1-C06`，3 次调用）：

| # | 工具 | 参数哈希 | 缓存 | 耗时ms |
|---:|---|---|---|---:|
| 1 | `run_match` | `44136fa355b3678a` | False | 0.132 |
| 2 | `get_clause` | `5bbef77d52873a3c` | False | 0.016 |
| 3 | `get_clause` | `df34a8351fe6e750` | False | 0.008 |

## 四、一个必须说明的取舍

**没装 LangGraph，用了自研同构引擎。**

- 原因：`pip` 被沙箱拦、AGENTS #7 要求新增依赖先获批；
- 做法：`minigraph.py` 实现与 LangGraph 对齐的 `StateGraph / add_node / add_edge / add_conditional_edges / compile / invoke`；
- 好处：**能讲清"状态图到底是什么"**，而不是"我 import 了 LangGraph"；
- 代价：没有并行 `Send`、子图、`interrupt` 人在环——W3 需要时再补。

换真 LangGraph 时，`agent/graph.py` 只改 import 与 `compile(checkpointer=...)`，节点函数不动。

## 五、模型只写措辞（已实现）

位置：`agent/narrate.py`。**刻意不放进状态图**——图必须保持确定性，模型是图外面的一层"排版器"。

### 输入隔离

给模型的只有：`case_id`、`can_pay`、`disposition`、findings（码/字段/期望/实际/说明）、evidence（条款号/页码/原文）。
**不给**：原始单据、`source_hash`、任何工具句柄。有一条测试专门断言提示词里不出现 `source_hash`。

### 三道守卫

| 守卫 | 规则 | 违反后果 |
|---|---|---|
| **数字** | 正文里每个数字必须能在 findings/evidence 里找到出处 | 丢弃，回退模板，`reason="出现无出处的数字：[...]"` |
| **结论** | 不可付款时不许出现"可以付款/建议付款/审核通过"；反之不许出现"驳回/不可付款" | 丢弃，回退模板 |
| **形态** | 80–1500 字 | 丢弃，回退模板 |

任何异常（超时、空返回、解析失败）都走同一条回退路径，并记下原因。

### 为什么用"丢弃 + 回退"而不是"重试/纠正"

重试会让系统依赖模型的第二次运气；回退模板保证**最坏情况下输出仍然正确且可读**。
审核意见这种东西，宁可保守。

### 可读性对比

```powershell
$env:LLM_API_KEY = "<your-key>"
python scripts/compare_narrative.py W1-C06   # 单条对比
python scripts/eval_narrative.py             # 30 条批量，写 docs/措辞层批测.md
```

没有 key 时脚本只打印模板版并提示配置方式——**不伪造模型输出**。

### 批测结果（deepseek-chat，30 条，temperature=0）

| 指标 | 值 |
|---|---|
| 模型改写成功 | **30/30** |
| 回退率 | **0%** |
| 平均字数（模板 → 模型） | 134 → **229** |
| 总 tokens | 12,119 |
| 估算成本 | ¥0.0026（按 ¥0.218/百万 token，非账单） |

### 守卫是被真实数据调出来的，不是拍脑袋定的

| 版本 | 通过 | 暴露的问题 | 修复 |
|---|---|---|---|
| v1 | 21/30 | 9 条把合同条款号（3.2 / 5.1）和页码（4 / 7）判成"无出处数字" | 允许集加入 `evidence.ref` 与 `page`；扫描前去掉千分位逗号 |
| v2 | 29/30 | 1 条写成"**不**可以付款"，被子串匹配误判为肯定措辞 | 加否定前缀识别（不 / 无 / 未 / 禁 / 勿…），"不可以付款"不算违规 |
| v3 | 30/30 | — | — |

**这个过程本身就是结论**：`reason` 字段如果不记录具体是哪个数字、哪个词，你永远不知道该放宽还是收紧。
两处修复各配了一条回归测试（`test_clause_number_and_page_allowed`、`test_negated_affirmative_is_not_a_violation`）。



## 六、验收

| 项 | 结果 |
|---|---|
| 端到端用例 | **30/30**（与 W1 期望一致） |
| 状态图分支 | 正常用例跳过 `collect`；异常用例进入 |
| 审计覆盖 | 每次运行都有审计，全部 `ok=True` |
| 治理 | 越权/超预算/工具异常全部抛错并留痕 |
| 确定性 | 同输入跑 3 次结果一致 |
