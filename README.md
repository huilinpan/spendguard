# SpendGuard · 企业付款风控与财务分析工作台

**[五分钟演示路线](docs/演示准备与恢复.md)　·　[财务助手](docs/演示财务助手.md)　·　[合同审查](docs/自主合同审查.md)　·　[表格查账](docs/表格查账与风险中心.md)　·　[流程沙箱](docs/流程沙箱与复核报告.md)**

已付 2 万元，在途 1.8 万元，再申请 12,000 元与 11,999.99 元有何区别？在本机工作台里改动一分钱，核对 5 万元审批线，再沿着付款记录查合同依据、银行流水与现金流影响。

[![财务助手在合成企业中筛查疑似拆单并按部门追问](docs/financial-assistant.png)](docs/演示财务助手.md)

**完整工作台在本机运行**，使用 3,000 笔合成付款。第一次使用时在仓库根目录运行以下命令。财务助手按规则调用只读工具，可回查原始单据。演练不会发起付款。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe scripts/interview.py --prepare
```

使用 Python 3.12。macOS 和 Linux 将后两行的解释器路径换成 `.venv/bin/python`。安装后也可在 Windows 双击 [启动SpendGuard.cmd](启动SpendGuard.cmd)。

## 在线体验五单审核与合同取证

**[打开 SpendGuard 首页 ↗](https://spendguard-115w.onrender.com/)**　·　[五单审核](https://spendguard-115w.onrender.com/ingest?book=empty)　·　[合同调查](https://spendguard-115w.onrender.com/contract-demo?case=P4-06&view=replay)　·　[架构与职责](#架构与职责)　·　[CI](https://github.com/huilinpan/spendguard/actions/workflows/ci.yml)

**订了 10 台，收了 8 台，能付全款吗？** SpendGuard 核对合同、订单、收货单、发票和付款申请，指出单据之间的差异，再结合合同条款和历史付款记录说明哪些款项需要暂缓。

[![SpendGuard 首页，点击打开五单审核与合同调查演示](docs/preview.png)](https://spendguard-115w.onrender.com/)

**15 条审核规则 · 4 个 MCP 工具**。审核台和 MCP 共用规则引擎，金额使用 Decimal 计算。Agent 负责组织工具调用和查找条款，报告列出已检查项、异常和缺失材料。

## 一键打开面试演示

Windows 在仓库根目录双击 [启动SpendGuard.cmd](启动SpendGuard.cmd)，使用现有虚拟环境。浏览器会打开[经营驾驶舱](http://127.0.0.1:8056/interview)。无需另开数据库、注册账号或配置密钥。首次启动生成合成企业，之后保留已加入的演练。用「数据中心」可恢复初始样本。

在工作台按 **Ctrl + K** 或点顶部「快速跳转」，输入“拆单”进入付款演练，输入“复核”选择风险中心或流程沙箱。投屏时可收起侧栏，点击月亮切到深色。窄屏点「全部」展开导航。

面试前先打开[演示准备](http://127.0.0.1:8056/interview#delivery)。查看十项自检，按五分钟路线依次查支出、追问助手、核对合同引文、回看样表原行，最后演示一分钱如何改变审批线判断。可下载现场付款演练的 JSON 备份、预览恢复差异和清理本次会话。原库打不开时可从备份生成独立副本。详见[演示准备与恢复](docs/演示准备与恢复.md)。

驾驶舱的现金流图可切换折线和分组柱状图。选 12 月和 11 月对照收支，点 11 月的「流水」看净流入，再选择「采购支出」，打开付款记录核实原因。返回后保留原月份、查询和页码。图中纵轴用万元，明细金额用元。

在[付款演练](http://127.0.0.1:8056/interview#lab)分别试填 12,000.00 元和 11,999.99 元，每次点「核对付款」。并排核对累计和规则，点开原始依据。再用默认 15,000.00 元申请演示[退回补件后为何仍要加签](docs/流程沙箱与复核报告.md)。选择「合同审查」可在同一服务独立上传脱敏样本。详见[演示中心使用与复验](docs/面试演示中心.md)。

在驾驶舱选部门和月份，点「问助手」带入可编辑的收支问题，确认后再发送。也可以打开[本机财务助手](http://127.0.0.1:8056/interview#assistant)，问“最近三个月有哪些疑似拆单？”，在全公司范围追问“那技术研发部呢？”。点任一成功回答的「接着问」可从该轮继续，点「独立提问」解除引用。展开右侧工具或点指标可核对来源。使用本地规则与合成数据，详见[演示财务助手](docs/演示财务助手.md)。

在[表格查账](http://127.0.0.1:8056/interview#inspection)载入合成样表，也可自行上传单一企业的脱敏 XLSX 或 CSV。点「确认并查账」，打开「疑似拆单」，点击第 2 至 4 行核查三份合同，单独查看第 5 行重复排除依据。把第 8 行的 4,000.01 元改成 4,000.00 元，再次查账，核对消失和保留的提示。查看[表格查账与风险中心说明](docs/表格查账与风险中心.md)。

在[流程沙箱](http://127.0.0.1:8056/interview#workflow)发起一笔模拟申请，按页面提示切换岗位，退回补件后把本次金额从 15,000 元改为 12,000 元。查看审批线、加签和出纳核对，导出完整办理记录。演练只在本机会话内保留，不付款、不记账。详见[流程沙箱与复核报告](docs/流程沙箱与复核报告.md)。

## 自主合同审查 · V5.5

启动面试演示后，打开[自主合同审查](http://127.0.0.1:8056/contract-review)，无需企业登录。可打开合成样本、上传文字版 PDF、DOCX、TXT 或粘贴正文。先问“验收后多久付尾款？”，再点引文回看原文。也可以查找全文、从条款目录带入问题、就风险项追问，或筛选补充协议中的内容变化。默认离线摘录，支持自选本机模型辅助排序。仅限本机合成、公开或脱敏样本。详见[操作步骤与限制](docs/自主合同审查.md)。

## 3 分钟演示

使用合成样例即可，无需上传真实单据。首次访问可能需要等待服务启动，此时可先看[分期案例记录](docs/交付验收.md)。

| 时间 | 操作 | 预期结果 |
| --- | --- | --- |
| 0:00–1:00 | 打开[五单审核](https://spendguard-115w.onrender.com/ingest?book=empty)，点「确认示例并查看报告」 | 空账本下，报告指出实收比订单少 **2 台**。 |
| 1:00–1:40 | 把对照账本切到「已付」，点「重新审核」，再点「调查这张发票」 | 同一组单据新增重复支付和累计超合同额两项异常，可追查发票的付款记录。 |
| 1:40–2:20 | 进入[分期错判复现](https://spendguard-115w.onrender.com/installment)，选在途 3 万元、申请 2 万元 | 累计到期 36,000 元，扣除在途后剩 6,000 元。本次申请超额 **14,000 元**。 |
| 2:20–3:00 | 打开[合同调查 P4-06](https://spendguard-115w.onrender.com/contract-demo?case=P4-06&view=replay)，点「运行模拟调查」 | 原合同写 24 日，补充协议改为 **15 日**。沿工具调用记录查看引用被退回、补查和重新提交的过程。 |

五单演示使用独立访客空间，不写入企业账本。合同调查按固定脚本回放，演示不请求外部模型。另可查看[模型评测](https://spendguard-115w.onrender.com/evaluation)和[离线取证实验](https://spendguard-115w.onrender.com/evidence)。

[企业工作区](docs/企业工作区.md) · [上传验证](docs/检查范围与部署验证.md) · [结构化样例](https://spendguard-115w.onrender.com/cases) · [本地运行](#本地运行)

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

macOS / Linux 使用 `.venv/bin/python` 代替 `& $py`。打开[首页](http://127.0.0.1:8080/) 复现上面的操作，或将[五份示例 TXT](examples/documents) 一起导入[批量上传](http://127.0.0.1:8080/ingest?upload=1)。执行 `python scripts/demo_installment.py` 可以在本地复核分期额度。

还可以修改收货单上的订单号，重新确认并审核。关联冲突会在组装阶段被发现，此时 15 条规则均显示未检查。

## 企业付款账本

[企业工作区](https://spendguard-115w.onrender.com/enterprise) 支持企业导入 CSV、查看历史版本、按审核日期核对合同额度、登记在途。访客载入模拟五单后可切换无账本、空账本、已付和在途四种情形。见[账本使用说明](docs/企业工作区.md#企业付款账本)。

本地 V1.1b 在企业工作区增加[供应商账户备案与授权变更](docs/企业工作区.md#供应商账户备案与授权变更)。用合成资料提交备案、登记审批凭据，再在上传五单下方分别录入合同与申请账户。审核按日期选择有效备案，显示脱敏尾号和变更依据。已备案后缺资料会暂缓，旧报告不能绕过新的备案版本。

本地 V2.0 在企业工作区增加[合同付款义务与补充协议](docs/企业工作区.md#合同付款义务与补充协议)、[企业预算管理](docs/企业工作区.md#企业预算管理预占--转承诺--释放)与[付款日历与待补事项](docs/企业工作区.md#付款日历与待补事项)。支持按真实页码离线提取付款节点、主合同与补充协议版本覆盖对照、冲突与缺证拦截、人工确认与撤销、历史日期回放，企业/部门/项目预算准入与预占/转承诺/释放，以及汇合账户风险、预算占用、在途与暂缓申请的付款日历（暂缓申请绝不计入已承诺支出）。

## 企业后台识别

在[企业工作区](https://spendguard-115w.onrender.com/enterprise)登录企业，选择自动识别并勾选「后台识别」，上传脱敏单据。可刷新后查看进度，完成后点「载入草稿」并核对。任务有效期 30 分钟。文件暂存、重试费用与恢复限制见[企业工作区](docs/企业工作区.md#后台识别)。

## FastAPI 接口

[交互文档](https://spendguard-115w.onrender.com/docs) · [OpenAPI JSON](https://spendguard-115w.onrender.com/openapi.json)。本地启动后可在同一端口访问 `/docs`。文档页面使用 Swagger UI，加载前端资源需要网络。使用模拟数据即可验证五单接口。登录状态下调用审核接口会在当前企业保存报告。

1. 在同一浏览器中执行 `POST /api/ingest/sample`，记录返回的审核日期和五个会话 ID。不要混用不同工作区的草稿。
2. 对每份草稿调用 `POST /api/ingest/confirm`。预设值可用空对象 `values` 确认，首次传 `revision=0`，修改时使用上一次成功响应的修订号。
3. 将五种单据对应的 ID 组成 `sessions`，连同 `as_of` 一起提交给 `POST /api/ingest/bundle`。核对异常、检查范围和字段来源。企业响应中的 `report_id` 可用于 `GET /api/reports/{report_id}`，访客得到 null。

本地服务运行时可在另一终端执行 `python scripts/check_deploy.py http://127.0.0.1:8080`。自检只读网页、示例和访客状态，不发送单据。访客可直接使用模拟样例。企业后台识别的任务与重试规则见[后台识别](docs/企业工作区.md#后台识别)。

## 架构与职责

![从五单录入、关联校验到规则引擎与审核报告](docs/overview.png)

[访客演示](src/spendguard/app/preview_review.py)和[企业工作区](src/spendguard/app/ingest_api.py)共用审核规则，分别存储草稿和会话。[合同调查](src/spendguard/app/contract_demo.py)提供 9 个合成案例，可对照引用原文检查结论。

![从五单输入到报告及离线取证实验](docs/审核架构.svg)

| 代码入口 | 负责的工作 |
|---|---|
| [FastAPI 路由](src/spendguard/app/web.py) · [请求与响应](src/spendguard/app/http_models.py) | 保持工作区 Cookie、错误消息与上传限制。Uvicorn 从原命令启动，服务启动时初始化数据库。 |
| [上传 API](src/spendguard/app/ingest_api.py) · [组装](src/spendguard/ingest/compose.py) | 分别解析和确认五单。保留原值、文件摘要、修改记录、可确定的页码和审核日。核对关联号后构造单据集。 |
| [契约](src/spendguard/contracts/documents.py) · [账本](src/spendguard/contracts/history.py) | Pydantic 冻结模型校验输入。过滤未来和其他合同的额度记录，对同一申请的重复快照去重。 |
| [引擎](src/spendguard/match/engine.py) · [覆盖范围](src/spendguard/match/coverage.py) | 用 Decimal 计算差额。15 条业务规则分别记录是否执行、命中与限制。检查范围独立于异常码。 |
| [审核状态图](src/spendguard/agent/graph.py) · [工具治理](src/spendguard/agent/harness.py) | 受控调用匹配与取证工具，记录调用、预算和审计信息。单次运行中按工具名和参数缓存。 |
| [离线策略](src/spendguard/agents/evidence_rank.py) · [回放评分](src/spendguard/cases/evidence_eval.py) | 对比标题、BM25 和 BGE，记录输入、分数、引用、弃答与回退。实验独立于网页审核。 |
| [合同义务与预算](src/spendguard/app/obligations.py) · [日历](src/spendguard/app/calendar.py) · [往来与流水](src/spendguard/app/reconciliation.py) · [应收账龄](src/spendguard/app/receivables.py) · [七日预测](src/spendguard/app/cashflow.py) · [指标/排程/月结](src/spendguard/app/closing.py) | 覆盖 V2.0–V4 全链路：合同付款义务/补充协议、三层预算预占释放、付款日历、对账/核销/冲销、应收账龄/争议/承诺/本地草稿、七日资金预测、只读财务指标与企业 MCP、治理接管与独立复核消融、受限排程/策略治理及月结追责与凭证草稿。 |

## 怎样核验结果

```powershell
& $py -m pip install pytest
& $py -m pytest -o addopts= -q -rs
& $py scripts/run_case.py W1-C06
& $py scripts/check_evidence_v2.py
& $py scripts/eval_evidence_v2.py --out build/rules
```

新终端需先重新设置 `$py`。最后一条命令运行标题规则和 BM25，输出目录应为空且尚未创建。参考[完整复现步骤](docs/取证策略对照.md)加载本地模型或回放已存轨迹。单独运行旧评测脚本会重写报告，日常验收推荐 `verify_delivery.py`，临时报告不会覆盖仓库文件。

| 验证对象 | 历史验收结果 | 范围 |
|---|---|---|
| 全量测试 | 993 项通过 | 包含独立 PostgreSQL 测试库及相邻 ContractGuard 项目的 3 份 PDF，缺文件时见[复现条件](docs/交付验收.md) |
| W3 冻结注入集 | 引擎及状态图均为 150/150，正常组误报 0/45 | 异常码集合完全匹配，属于构造样本回归 |
| 真实性套件 | 目标异常命中 28/28，纯净 28/28 | 预设业务风险，核对是否额外触发一致性异常 |
| 半真实集 | 异常集合 45/45，证据页码 12/12 | 3 份合同的结构化字段配合成交易，未衡量 OCR 准确率 |
| V2 留出集 | 标题 10/24，BM25 和 BGE 各 20/24 | 6 份合成合同，综合正确含正确弃答。缺证题误引依次为 6/6、0/6、3/6 |

旧版 36 次取证请求只有 12 种输入，保留作回归。新版按合同分组。BGE 在 18 道有证题中命中 17 道，BM25 命中 14 道，两者总分相同但误引风险不同。详见[取证集设计](docs/取证集V2.md)和[逐合同结果](docs/取证策略对照.md)。

## 接入边界

- 上传只支持人民币采购。当前按总量比对，尚未逐 SKU 匹配。企业可导入完整 CSV 账本并登记在途。账户依据由企业自行登记，未向银行核验户名或余额，不向支付系统提交指令。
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

## 本地候选版扩展能力（V4.5–V5.4）

本地工作树保留五单审核、企业工作区与 4 个公开 MCP 工具。V5.4 仍处于离线候选验收阶段。

- **V4.5–V4.6（SG-54 至 61）** 支持分批履约核对、合同计划、付款前复查、发票生命周期、付款分配、往来对账、预算转实与退款、跨模块关账核对。
- **V5.0–V5.1（SG-62 至 69）** 支持合成人民币账套、期初试算、凭证复核过账与冲销、来源映射、总分核对、期间锁定和三张内部管理样表。
- **V5.2–V5.3（SG-70 至 77）** 支持滚动预算修订、外币敞口、周预测回测、资金调度方案对照、受控工具、问答底稿、探索性留出评测及人工接管。
- **V5.4（SG-78 至 81）** 提供驾驶舱查询对照、运行监测、超时任务恢复、离线文件交换和隔离 PostgreSQL 演练。D 至 J 批的[企业工作台](docs/企业工作区.md)提供履约、结算、核算、资金、助手和离线运维入口。可按币种预检与导出，按岗位执行恢复和清理。

详细版本兼容清单、51 表留存恢复策略、容量基线实测边界、运维命令与回退步骤见[交付验收与运维手册（V5.4）](docs/交付验收与运维手册_V5.4.md)。本版本严格限定为本地离线候选，不接入真实银行、账本、税务或外部付费模型。
