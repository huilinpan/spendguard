# Harness 2.0：多角色的治理层

> 代码：`src/spendguard/agent/governance.py` ｜ 测试：`tests/test_governance.py`（27 条）
> 状态：M1 完成（2026.12.11）

---

## 一、为什么要有 2.0

原来的 `harness.py` 管的是**一次任务内**的调用：白名单、预算、幂等、审计。单角色够用。

但一旦引入 Planner / Auditor / Reviewer 三个角色，四个新问题立刻出现：

| 问题 | 单角色时的答案 | 多角色时的现实 |
|---|---|---|
| 谁能调什么工具 | 一个全局白名单 | **每个角色不同**，Reviewer 不该能跑审核 |
| 预算归谁 | 一个池子 | 三个角色共用一个池子，但**要分得清谁花的** |
| 出问题怎么停 | 没有这个概念 | 人发现问题，要能**当场按停**并接管 |
| 出错怎么查 | 审计日志 | 光有日志不够，要能**回放整局**复现 |

`governance.py` 就是补这四个。

---

## 二、四个能力

### 1. 能力令牌

```python
capabilities = CapabilitySet([
    Capability("planner",  frozenset()),                                    # 只能想，不能调
    Capability("auditor",  frozenset({"review_document_set", "cite_clause"})),
    Capability("reviewer", frozenset({"cite_clause"})),                     # 只能取证，不能判定
])

gov = Governor(registry=reg, capabilities=capabilities)
auditor = gov.issue("auditor")          # 令牌由 Governor 签发
gov.call(auditor, "review_document_set", case_id="W3-M002")
```

**约束**：
- 令牌不在 Governor 的签发表里 → `CapabilityDenied`（防伪造对象）；
- 角色无权调该工具 → `CapabilityDenied`，**且记一条审计**（`error="capability"`）；
- 被拒的调用**不计入预算**——否则攻击者可以用越权请求耗光预算。

### 2. 共享预算池

```python
PoolBudget(max_calls=24, max_tokens=20_000, max_cost_cny=Decimal("0.50"))
```

- 所有角色共用一个池：`auditor` 花掉的，`reviewer` 看得见；
- 同时**按角色记账**（`by_role`），供事后分析"谁花得多"；
- 超限抛 `PoolExhausted`，**不静默降级**——降级会让"没审完"看起来像"审完了"。

### 3. 干预

| 动作 | 效果 |
|---|---|
| `pause(reason)` | 所有调用被拒（`Paused`） |
| `resume()` | 恢复 |
| `takeover(operator)` | 人工接管，机器调用被拒（`ManualTakeover`） |
| `release(operator)` | 交还机器 |

**和"暂停键"的区别**：暂停只是停，接管是**明确宣告"这段我人来"**，它会进事件流，事后能查到是谁。

### 4. 回放

```python
gov.recorder.write_jsonl(Path("runs/W3-M002.jsonl"))
report = replay(records, registry=reg, capabilities=capabilities)
assert report.consistent          # 逐条比对结果哈希
```

- 记录：`(seq, role, tool, args, args_hash, result_hash, ok, cached, elapsed_ms)`
- 回放：同一套 handler、同一批参数，**结果哈希必须逐条一致**；
- 不一致时给出**具体是哪一条**（`mismatched=(3,)`），不是"回放失败"。

---

## 三、和旧 Harness 的分工

| | `harness.py` | `governance.py` |
|---|---|---|
| 作用域 | 一次任务内 | 多角色之间 |
| 白名单 | 全局一个 | 每角色一份 |
| 预算 | 实例独享 | 池子共享 + 分角色记账 |
| 幂等缓存 | 有 | 有，且**按角色分开**（同参数不同角色各记一次） |
| 干预 | 无 | 暂停 / 接管 / 回滚 |
| 回放 | 无 | 有 |

**为什么不合并**：现有 700 条测试依赖 `harness.py` 的行为，改它会引入回归；而且"多角色"不是加两个字段能表达的。

---

## 四、测试证据（27 条）

| 类别 | 条数 | 覆盖 |
|---|---:|---|
| 能力令牌 | 7 | 签发、伪造、未知角色、越权、拒绝留痕、不计预算 |
| 共享预算 | 7 | 跨角色共享、分角色记账、次数/token/金额上限、缓存不重复扣 |
| 干预 | 5 | 暂停/恢复、接管/释放、事件流、回滚（预算+记录+缓存） |
| 回放 | 5 | JSONL 往返、一致率 100%、行为变化可检出、失败步骤跳过、哈希稳定 |
| **接真工具** | **2** | 用真 `review_document_set` / `cite_clause` 跑通并回放 |
| 其他 | 1 | `usage()` 报告 |

> 最后两条是关键：**只在假 handler 上通过不算数**。

---

## 五、已知边界（诚实清单）

| 边界 | 说明 |
|---|---|
| 令牌不是密码学签名 | 只能防"角色拿错工具"，防不了进程内恶意构造；真要防需要 HMAC/非对称签名 |
| 暂停是全局的 | 没有做"只暂停某个角色"；三角色目前够用 |
| 回放依赖 handler 确定性 | 涉及时间、随机数、外部 API 的工具无法逐字节回放；本项目工具是纯函数，满足 |
| 回放不重放失败步骤 | 失败步骤的价值是审计，不是结果 |
| 回滚不撤销外部副作用 | 真实系统里"发出去的请求撤不回"，回滚只回滚本地状态（预算/缓存/记录） |

---

## 六、下一步

M1 的地基已经就位。M3（三角色）会直接用它：

```python
planner  = gov.issue("planner")     # 只做路由
auditor  = gov.issue("auditor")     # 判定 + 取证
reviewer = gov.issue("reviewer")    # 只能加严

decision = planner_agent(token=planner, meta=case_meta)
report   = auditor_agent(token=auditor, case_id=...)
verdict  = reviewer_agent(token=reviewer, report=report)
```

三个角色共用 `gov.budget`，任何一步越权都会被 `governance` 拦下并留痕。
