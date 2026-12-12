# SpendGuard

[![CI](https://github.com/huilinpan/spendguard/actions/workflows/ci.yml/badge.svg)](https://github.com/huilinpan/spendguard/actions/workflows/ci.yml)

**企业支出合规 Agent：从合同到付款，做三方匹配。**

输入一套单据（合同 → 采购订单 → 收货单 → 发票 → 付款申请），输出：
**能不能付；不能付是哪一条不一致；依据合同第几条第几款；阻断还是提示。**

> 当前阶段：**W4 完成**。5 类单据契约、15 类业务异常 + 2 类数据质量、匹配引擎、取证 Agent、150 条冻结评测集、
> 半真实 holdout、零依赖审核台，**624 条测试**。
>
> **在线 Demo**：https://spendguard-115w.onrender.com （免费实例休眠后首次访问需 30–60 秒）
> **仓库**：https://github.com/huilinpan/spendguard
> **配套项目 [SpendKit](https://github.com/huilinpan/spendkit)**：把本项目的审核能力发布成标准 MCP Server（6 工具），
> Claude / Cline / Cherry Studio 可直接接入 —— **本仓库是工具的使用方，SpendKit 是工具的供给方。**
>
> 本地启动：`python scripts/serve.py --port 8080` → http://127.0.0.1:8080

## 当前进度

| 里程碑 | 状态 | 验收 |
|---|---|---|
| W1 契约层 | ✅ 完成 | 5 类单据 Pydantic schema + 引用完整性校验 |
| W1 异常矩阵 | ✅ 完成 | 15 类业务异常 + 2 类数据质量（含红队新增 4 类），文档自动生成 |
| W1 匹配引擎 | ✅ 完成 | **30/30 构造用例**、11/11 异常覆盖 |
| W2 取证 Agent | ✅ 完成 | 状态图 + 4 条治理（白名单/预算/幂等/审计），30/30 端到端 |
| W3 评测集 | ✅ 完成 | 150 条冻结集（sha 校验）+ 基线 150/150 + 误报 0/45 |
| W4 真实数据 | ✅ 完成 | 19 份真实 PDF 验证边界 + 3 份合同半真实 holdout 33/33、页码 12/12 |
| W4 产品化 | ✅ 完成 | 零依赖审核台 + 3 分钟演示脚本 + 简历问答 |
| 公网部署 / 视频 | ⬜ 待做 | 需本机录屏与部署账号 |

## 评测：三套件，三种问题

| 套件 | 测什么 | 结果 | 报告 |
|---|---|---|---|
| W3 注入集（150） | 数字对不上能不能发现 | **150/150**，误报 0/45 | `docs/W3-基线.md` |
| **真实性套件（28）** | **数字全对、事情是假的** | **28/28**，纯净 28/28 | `docs/W5-真实性套件.md` |
| 半真实 holdout（45） | 真实合同字段下是否成立 | 45/45，证据页码 12/12 | `docs/W4-半真实Holdout.md` |

> 红队评审发现：系统原本擅长"发现不一致"，不擅长"发现不该付"。
> 真实性套件就是针对后者的独立度量——**这是本项目最值钱的一组数字**。
> 六条红队缺陷已修 5 条，剩 1 条（合同缺税率）属外部依赖，见 `BACKLOG.md`。

## 目录

```
src/spendguard/
  contracts/     # 五类单据 + Money + Finding + History（不可变、强校验）
  match/         # 异常判定矩阵 + 匹配引擎（纯函数、Decimal、不调模型）
  agent/         # 状态图 + 工具治理（白名单/预算/幂等/审计）+ 措辞层
  parse/         # 真实 PDF 合同字段抽取（实验性，仅兜底）
  cases/         # 30 条构造用例 + 150 条注入评测集 + 33 条半真实 holdout
  app/           # 审核台 API + 前端
  testing/       # 单据工厂
tests/           # 624 条测试
scripts/         # 服务 / 评测 / 文档生成
docs/            # 基线、holdout、演示脚本、简历问答
app/static/      # 单页审核台（原生 JS，无构建）
```

## 快速开始

本机没有全局 Python，用 DSH 自带解释器 + 仓库已有的 `.pylibs`：

```powershell
$libs = 'C:\Users\hp\Documents\deepseek-harness\default-workspace\work\_tools\.pylibs'
$py   = 'C:\Users\hp\.dsh\dsh-runtimes\dsh-primary-runtime\dependencies\python\python.exe'
$env:PYTHONPATH = $libs

& $py -m pytest -q -p no:cacheprovider          # 624 passed
& $py scripts/serve.py --port 8080               # 审核台 http://127.0.0.1:8080
& $py scripts/run_case.py W1-C06                 # 跑一条用例，打印报告 + 审计
& $py scripts/run_case.py W1-C06 --narrate       # 追加"人话版"（有 key 才真调模型）
& $py scripts/run_case.py --all                  # 全部用例一览
& $py scripts/run_case.py --check                # CI 用：端到端校验
& $py scripts/compare_narrative.py W1-C06        # 模板版 vs 模型版对比
& $py scripts/dump_matrix.py                     # 重新生成 docs/异常判定矩阵.md
& $py scripts/dump_cases.py                      # 重新生成 docs/W1-用例覆盖表.md
& $py scripts/dump_cases.py --check              # CI 用：只校验不写文件
& $py scripts/build_w3.py                        # 重建 150 条冻结集（sha 应不变）
& $py scripts/eval_w3.py                         # 引擎基线
& $py scripts/eval_w3.py --agent                 # 完整状态图基线
```

> 换到你自己有 Python 的机器时：`pip install pydantic pytest` 后直接 `pytest` 即可，
> `pyproject.toml` 里已配置 `pythonpath = ["src"]`。

## 上传合同：从 PDF 到审核结论

```bash
PYTHONPATH=src ZHIPU_API_KEY=... python scripts/serve.py --port 8080
# 打开 http://127.0.0.1:8080/ingest
```

五单逐份上传 → AI 预填 → **人工确认**（字段标黄）→ 五单齐了自动审核。
抽取结果不自动进审核：模型给出的置信度不可信，值必须能在原文里找到，否则降级为"需确认"。
详见 [M2-接入层](docs/M2-接入层.md)。

## MCP 服务：把审核能力交给别的 Agent

同一套引擎，通过标准 MCP 协议对外暴露，Claude / Cline / Cherry Studio 等客户端可直接接入：

```bash
PYTHONPATH=src python -m spendguard.mcp                      # stdio（客户端拉起）
PYTHONPATH=src python -m spendguard.mcp --http --port 8099   # Streamable HTTP
```

| 工具 | 作用 |
|---|---|
| `review_document_set` | 跑完整五单审核，返回能否付款、逐条问题、合同依据 |
| `cite_clause` | 按条款号取原文 + 页码 |
| `list_anomaly_codes` | 异常矩阵（码 / 优先级 / 严重度 / 规则） |
| `normalize_money` | 金额归一（含中文大写） |

三个资源（用例列表 / 单条完整结果 / 异常矩阵）+ 一个提示词（标准审核流程）。

**关键点：工具背后就是本仓库的引擎**——不是另写一套演示逻辑。
`tests/test_mcp_tools.py` 里有一条测试专门断言"MCP 输出 == 审核台 API 输出"，防止两条路径漂移。

> 2026.12 合并说明：这部分能力原先是一个独立仓库 SpendKit，因为它的业务判定是本项目的精简复刻，
> 两套逻辑并存会带来口径漂移风险，故合并进来、删掉演示工具（`check_budget` / `verify_invoice`
> 底层是假数据）、并让工具直接调真引擎。

## 两条设计红线

1. **契约层不裁决业务**：金额不符、数量不符不在这里报错，交给 `match/` 产出 Finding。
   否则你分不清"数据坏了"和"业务不对"。
2. **匹配层不用 LLM**：金额、数量、税率一律纯函数 + `Decimal`（AGENTS.md #3/#4）。
   模型只在 W2 参与"阻断还是提示"的定性判断。

## 文档

- [开发契约 AGENTS.md](AGENTS.md)
- [总规划 ROADMAP.md](ROADMAP.md)
- [异常判定矩阵](docs/异常判定矩阵.md)（自动生成）
- **[最终教学文档](docs/最终教学文档.md)**（零基础：项目是什么 / 怎么造 / 怎么讲）
