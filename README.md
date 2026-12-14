# SpendGuard · 企业采购付款审核

[![CI](https://github.com/huilinpan/spendguard/actions/workflows/ci.yml/badge.svg)](https://github.com/huilinpan/spendguard/actions/workflows/ci.yml)

一份合同总额 120,000 元，当前只到期 36,000 元。已有 30,000 元付款在途，再申请 20,000 元，为什么要拦截？运行 `python scripts/demo_installment.py` 可看到引擎给出的剩余额度 6,000 元和超额 14,000 元。

SpendGuard 核对合同、采购订单、收货单、发票和付款申请。Python 规则引擎负责金额、数量、税率、履约条件与历史占用，审核报告逐项列出检查范围及未查原因。模型可辅助预填字段和离线取证，系统只提供审核建议。

[分期案例与复现记录](docs/交付验收.md) · [三种取证策略](docs/取证策略对照.md) · [上传验证](docs/检查范围与部署验证.md) · [仓库](https://github.com/huilinpan/spendguard)

[企业工作区](docs/企业工作区.md) · 配置 PostgreSQL 后可创建企业、登录和查看最近的五单报告。无数据库时提供访客演示。自动识别按实际处理页数预留额度，手工录入和模拟样例均不占用。

## 本地运行

在仓库根目录使用 Python 3.12。模拟五单和离线验收均无需密钥或私人单据。

```powershell
python -m venv .venv
$py = ".\.venv\Scripts\python.exe"
& $py -m pip install -r requirements.txt
& $py scripts/demo_installment.py
& $py scripts/verify_delivery.py
& $py scripts/serve.py --host 127.0.0.1 --port 8080
```

macOS / Linux 使用 `.venv/bin/python` 代替 `& $py`。打开 [审核台](http://127.0.0.1:8080/) 查看结构化样例，或进入 [五单上传](http://127.0.0.1:8080/ingest) 完成以下操作。

1. 载入模拟五单，逐份确认后点击「开始审核」。订购 10 台、实收 8 台，命中数量不符。展开「检查范围」查看 15 条规则。
2. 把实收改为 10 台，重新确认收货单并审核。数量异常消失，缺少历史账本仍需人工复核。
3. 把收货单上的订单号改成另一个值，再次确认并审核。关联冲突发生在组装阶段，15 条规则均显示未检查。

在线演示 · [审核台](https://spendguard-115w.onrender.com/) · [体验模拟五单](https://spendguard-115w.onrender.com/ingest?sample=1) · [分期错判与架构](https://spendguard-115w.onrender.com/installment) · [取证实验](https://spendguard-115w.onrender.com/evidence)。首次访问可能需要等待服务启动。请使用合成或脱敏材料。后两页展示实测记录。

## 企业付款账本

[五单审核](https://spendguard-115w.onrender.com/ingest) 支持企业导入 CSV、查看历史版本、按审核日期核对合同额度、登记在途。访客载入模拟五单后可切换无账本、空账本、已付和在途四种情形。见[账本使用说明](docs/企业工作区.md#企业付款账本)。

## 企业后台识别

在[五单审核](https://spendguard-115w.onrender.com/ingest)登录企业，选择自动识别并勾选「后台识别」，上传脱敏单据。可刷新后查看进度，完成后点「载入草稿」并核对。任务有效期 30 分钟。文件暂存、重试费用与恢复限制见[企业工作区](docs/企业工作区.md#后台识别)。

## FastAPI 接口

[交互文档](https://spendguard-115w.onrender.com/docs) · [OpenAPI JSON](https://spendguard-115w.onrender.com/openapi.json)。本地启动后可在同一端口访问 `/docs`。文档页面使用 Swagger UI，加载前端资源需要网络。使用模拟数据即可验证五单接口。登录状态下调用审核接口会在当前企业保存报告。

1. 在同一浏览器中执行 `POST /api/ingest/sample`，记录返回的审核日期和五个会话 ID。不要混用不同工作区的草稿。
2. 对每份草稿调用 `POST /api/ingest/confirm`。预设值可用空对象 `values` 确认，首次传 `revision=0`，修改时使用上一次成功响应的修订号。
3. 将五种单据对应的 ID 组成 `sessions`，连同 `as_of` 一起提交给 `POST /api/ingest/bundle`。核对异常、检查范围和字段来源。企业响应中的 `report_id` 可用于 `GET /api/reports/{report_id}`，访客得到 null。

本地服务运行时可在另一终端执行 `python scripts/check_deploy.py http://127.0.0.1:8080`。自检只读网页、示例和访客状态，不发送单据。识别请求仍按页同步执行，服务通过同步路由在线程池中处理数据库和模型调用。暂未提供持久化异步任务或失败自动重试。

## 架构与职责

![从五单输入到报告及离线取证实验](docs/审核架构.svg)

| 代码入口 | 负责的工作 |
|---|---|
| [FastAPI 路由](src/spendguard/app/web.py) · [请求与响应](src/spendguard/app/http_models.py) | 保持工作区 Cookie、错误消息与上传限制。Uvicorn 从原命令启动，服务启动时初始化数据库。 |
| [上传 API](src/spendguard/app/ingest_api.py) · [组装](src/spendguard/ingest/compose.py) | 分别解析和确认五单。保留原值、文件摘要、修改记录、可确定的页码和审核日。核对关联号后构造单据集。 |
| [契约](src/spendguard/contracts/documents.py) · [账本](src/spendguard/contracts/history.py) | Pydantic 冻结模型校验输入。过滤未来和其他合同的额度记录，对同一申请的重复快照去重。 |
| [引擎](src/spendguard/match/engine.py) · [覆盖范围](src/spendguard/match/coverage.py) | 用 Decimal 计算差额。15 条业务规则分别记录是否执行、命中与限制。检查范围独立于异常码。 |
| [审核状态图](src/spendguard/agent/graph.py) · [工具治理](src/spendguard/agent/harness.py) | 受控调用匹配与取证工具，记录调用、预算和审计信息。单次运行中按工具名和参数缓存。 |
| [离线策略](src/spendguard/agents/evidence_rank.py) · [回放评分](src/spendguard/cases/evidence_eval.py) | 对比标题、BM25 和 BGE，记录输入、分数、引用、弃答与回退。实验独立于网页审核。 |

## 怎样核验结果

```powershell
& $py -m pip install pytest
& $py -m pytest -o addopts= -q -rs
& $py scripts/run_case.py W1-C06
& $py scripts/check_evidence_v2.py
& $py scripts/eval_evidence_v2.py --out build/rules
```

新终端需先重新设置 `$py`。最后一条命令运行标题规则和 BM25，输出目录应为空且尚未创建。参考[完整复现步骤](docs/取证策略对照.md)加载本地模型或回放已存轨迹。单独运行旧评测脚本会重写报告，日常验收推荐 `verify_delivery.py`，临时报告不会覆盖仓库文件。

| 验证对象 | 本次结果 | 范围 |
|---|---|---|
| 全量测试 | 993 项通过 | 包含独立 PostgreSQL 测试库及相邻 ContractGuard 项目的 3 份 PDF，缺文件时见[复现条件](docs/交付验收.md) |
| W3 冻结注入集 | 引擎及状态图均为 150/150，正常组误报 0/45 | 异常码集合完全匹配，属于构造样本回归 |
| 真实性套件 | 目标异常命中 28/28，纯净 28/28 | 预设业务风险，核对是否额外触发一致性异常 |
| 半真实集 | 异常集合 45/45，证据页码 12/12 | 3 份合同的结构化字段配合成交易，未衡量 OCR 准确率 |
| V2 留出集 | 标题 10/24，BM25 和 BGE 各 20/24 | 6 份合成合同，综合正确含正确弃答。缺证题误引依次为 6/6、0/6、3/6 |

旧版 36 次取证请求只有 12 种输入，保留作回归。新版按合同分组。BGE 在 18 道有证题中命中 17 道，BM25 命中 14 道，两者总分相同但误引风险不同。详见[取证集设计](docs/取证集V2.md)和[逐合同结果](docs/取证策略对照.md)。

## 接入边界

- 上传只支持人民币采购。当前按总量比对，尚未逐 SKU 匹配。企业可导入完整 CSV 账本并登记在途。未核对收款账户，不向支付系统提交指令，账本不能替代银行或 ERP 的资金锁定。
- `can_pay` 表示现有发现中没有阻断项。调用方还需查看 `coverage` 和资料缺口。缺账本与已查空账本的区别见[分期规则](docs/分期额度与历史账本.md)。
- 上传合同的付款条件由人工确认。网页展示字段来源，缺少条款原文时不生成模板依据。内置样例可从结构化条款取证。详见[证据回溯](docs/五单组装与证据回溯.md)。
- PDF 最多读前 4 页。无模型时手工录入。配置 `ZHIPU_API_KEY` 或 `GLM_API_KEY` 后，选择自动识别会将单据文本或图片发送给智谱。请只使用脱敏数据。网页不会写入离线抽取缓存。草稿 30 分钟有效。

## 其他入口

MCP 模块已合入本仓库，提供 `review_document_set`、`cite_clause`、`list_anomaly_codes` 和 `normalize_money` 四个工具，另有三个资源和一个提示词。工具与审核台共用业务逻辑。

```bash
PYTHONPATH=src python -m spendguard.mcp
PYTHONPATH=src python -m spendguard.mcp --http --port 8099
```

其他资料包括[异常判定矩阵](docs/异常判定矩阵.md)、[开发约定](AGENTS.md)、[历史路线图](ROADMAP.md)和[早期教学文档](docs/最终教学文档.md)。历史阶段的数量、测试和功能范围以当时版本为准。
