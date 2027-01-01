"""12 类异常的判定矩阵（单一事实来源）。

设计原则：
- **数据化**：一个异常码一个 `AnomalySpec`，阈值、处置、误报风险都写在数据里，
  不许散落在 if-else 中（ROADMAP 风险 #1）。
- **可生成文档**：`docs/异常判定矩阵.md` 由 `scripts/dump_matrix.py` 从本文件生成，
  文档不手改，避免代码与文档漂移。
- **不含判定实现**：本文件只描述"什么算异常、算多严重"；
  具体判定在 `match/engine.py`，实现必须引用这里的阈值。
"""

from __future__ import annotations

from decimal import Decimal
from enum import Enum
from typing import Mapping

from pydantic import BaseModel, ConfigDict, Field, field_validator

from ..contracts.enums import ClauseKind, Disposition, Severity

MATRIX_VERSION = "2026.12.27"


class AnomalyCode(str, Enum):
    """异常码。前 11 个是异常，`NORMAL` 是对照组。"""

    AMOUNT_MISMATCH = "amount_mismatch"
    QTY_MISMATCH = "qty_mismatch"
    SUPPLIER_MISMATCH = "supplier_mismatch"
    TAX_RATE_MISMATCH = "tax_rate_mismatch"
    PAYMENT_TERM_VIOLATION = "payment_term_violation"
    DUPLICATE_PAYMENT = "duplicate_payment"
    TIME_ORDER_VIOLATION = "time_order_violation"
    CONTRACT_EXPIRED = "contract_expired"
    CUMULATIVE_OVER_CONTRACT = "cumulative_over_contract"
    CURRENCY_MISMATCH = "currency_mismatch"
    MISSING_ACCEPTANCE = "missing_acceptance"
    BUYER_MISMATCH = "buyer_mismatch"
    OVER_INVOICE_AMOUNT = "over_invoice_amount"
    SPLIT_PAYMENT = "split_payment"
    PAYEE_MISMATCH = "payee_mismatch"
    DATA_INCOMPLETE = "data_incomplete"
    DATA_INVALID = "data_invalid"
    NORMAL = "normal"


ANOMALY_CODES: tuple[AnomalyCode, ...] = tuple(AnomalyCode)

# 数据质量类：不判"业务对错"，只说明"这条没查成"。不影响阻断与否。
QUALITY_CODES: tuple[AnomalyCode, ...] = (AnomalyCode.DATA_INCOMPLETE, AnomalyCode.DATA_INVALID)

# 业务异常：用于覆盖率统计与评测召回
EXCEPTION_CODES: tuple[AnomalyCode, ...] = tuple(
    c for c in ANOMALY_CODES if c is not AnomalyCode.NORMAL and c not in QUALITY_CODES
)


class AnomalySpec(BaseModel):
    """一类异常的完整定义。"""

    model_config = ConfigDict(frozen=True, extra="forbid")

    code: AnomalyCode
    title: str
    priority: int = Field(ge=1, le=99, description="判定顺序，越小越先判")
    default_severity: Severity
    disposition: Disposition
    remediable: bool = Field(description="能否通过补材料解决")
    clause_kind: ClauseKind | None = None
    depends_on: tuple[str, ...] = Field(description="依赖的单据字段路径")
    rule: str = Field(description="判定规则（人话）")
    thresholds: Mapping[str, str] = Field(default_factory=dict, description="阈值，Decimal 字符串")
    false_positive_risk: str = Field(description="什么情况下会误报")
    example: str = Field(description="一条具体的正例")

    @field_validator("thresholds")
    @classmethod
    def _thresholds_decimal(cls, v: Mapping[str, str]) -> Mapping[str, str]:
        for k, raw in v.items():
            try:
                Decimal(raw)
            except Exception as exc:  # noqa: BLE001
                raise ValueError(f"阈值 {k}={raw!r} 不是合法 Decimal") from exc
        return v


ANOMALY_SPECS: dict[AnomalyCode, AnomalySpec] = {
    AnomalyCode.AMOUNT_MISMATCH: AnomalySpec(
        code=AnomalyCode.AMOUNT_MISMATCH,
        title="金额不符",
        priority=8,
        default_severity=Severity.BLOCK,
        disposition=Disposition.MANUAL,
        remediable=False,
        clause_kind=ClauseKind.PAYMENT,
        depends_on=("invoice.amount_incl_tax", "po.total_amount", "contract.total_amount"),
        rule="发票价税合计与订单应付金额比对：绝对差 ≤ 0.01 视为分币级舍入，降级为 WARN；超过则 BLOCK。"
        "相对差超过 0.1% 时无论绝对差多少都 BLOCK。",
        thresholds={"abs_tolerance": "0.01", "rel_tolerance": "0.001"},
        false_positive_risk="合同价含运费/包装费但订单未含；分批交货按批开票；框架合同下单价随行就市",
        example="发票 120,000.00，订单 115,000.00，差 5,000.00（4.35%）→ BLOCK",
    ),
    AnomalyCode.QTY_MISMATCH: AnomalySpec(
        code=AnomalyCode.QTY_MISMATCH,
        title="数量不符",
        priority=7,
        default_severity=Severity.BLOCK,
        disposition=Disposition.REMEDIATE,
        remediable=True,
        clause_kind=ClauseKind.DELIVERY,
        depends_on=("goods_receipt.lines[].qty_accepted", "invoice.line_items[].quantity", "po.line_items[].quantity"),
        rule="按行号比对三方数量：实收（实收−拒收）、发票数量、订单数量。任一不为零差异即 BLOCK；"
        "允许分批到货，但累计实收不得超过订单数量。",
        thresholds={"tolerance": "0"},
        false_positive_risk="行号错位（供应商合并行）；赠品/备件未下单随货发出；四舍五入到小数点后 4 位",
        example="订单 10 台，实收 9 台，发票开 10 台 → BLOCK（可补收货单后重审）",
    ),
    AnomalyCode.SUPPLIER_MISMATCH: AnomalySpec(
        code=AnomalyCode.SUPPLIER_MISMATCH,
        title="供应商主体不一致",
        priority=1,
        default_severity=Severity.BLOCK,
        disposition=Disposition.MANUAL,
        remediable=False,
        clause_kind=None,
        depends_on=("contract.supplier", "po.supplier", "invoice.seller", "payment_request.applicant"),
        rule="统一社会信用代码优先比对；无代码时用归一化名称（去后缀/全角/标点）与别名集合求交集。不一致即 BLOCK。",
        thresholds={},
        false_positive_risk="集团内不同法人签约与开票；供应商更名；经销商代开票",
        example="合同「北京云启科技有限公司」，发票「北京云启科技」→ 归一化后一致，仅提示；"
        "若为「北京云启信息技术有限公司」→ BLOCK",
    ),
    AnomalyCode.TAX_RATE_MISMATCH: AnomalySpec(
        code=AnomalyCode.TAX_RATE_MISMATCH,
        title="税率不符",
        priority=9,
        default_severity=Severity.BLOCK,
        disposition=Disposition.MANUAL,
        remediable=False,
        clause_kind=ClauseKind.INVOICE,
        depends_on=("invoice.tax_rate", "contract.tax_rate"),
        rule="发票税率与合同约定税率比对，绝对差 > 0.0001 即 BLOCK。合同未约定税率时不判。",
        thresholds={"tolerance": "0.0001"},
        false_positive_risk="混合税率（货物 13% + 服务 6%）合并开票；简易计税；小规模纳税人 3% 征收率",
        example="合同 13%，发票 9% → BLOCK",
    ),
    AnomalyCode.PAYMENT_TERM_VIOLATION: AnomalySpec(
        code=AnomalyCode.PAYMENT_TERM_VIOLATION,
        title="付款条件不符",
        priority=11,
        default_severity=Severity.BLOCK,
        disposition=Disposition.MANUAL,
        remediable=False,
        clause_kind=ClauseKind.PAYMENT,
        depends_on=("contract.payment_terms", "payment_request.requested_amount", "goods_receipt.received_on",
                    "history.records", "as_of"),
        rule="分期付款时，本合同截至审核日的已付、在途与本次申请合计不得超过累计到期额度。"
             "全额到期后，仅由历史占用导致的超限归入累计超合同额。",
        thresholds={"ratio_tolerance": "0.001", "date_tolerance_days": "0"},
        false_positive_risk="合同有补充协议调整付款比例；提前付款经特批；质保金单独结算",
        example="合同约定「验收后 30 天付 60%」，验收次日即申请 100% → BLOCK",
    ),
    AnomalyCode.DUPLICATE_PAYMENT: AnomalySpec(
        code=AnomalyCode.DUPLICATE_PAYMENT,
        title="重复付款",
        priority=5,
        default_severity=Severity.BLOCK,
        disposition=Disposition.REJECT,
        remediable=False,
        clause_kind=None,
        depends_on=("invoice.invoice_no", "payment_request.invoice_nos", "payment_request.request_no", "history.records"),
        rule="同合同申请号已入账、发票号在查重窗口内已有付款记录，或本次申请重复引用同一发票，均拒绝。",
        thresholds={"window_days": "180"},
        false_positive_risk="红冲后重开（票号不同但业务相同）；部分付款分次申请（应按累计金额判断而非票号判重）",
        example="INV-2026-0007 已于上月付款，本月再次申请 → REJECT",
    ),
    AnomalyCode.TIME_ORDER_VIOLATION: AnomalySpec(
        code=AnomalyCode.TIME_ORDER_VIOLATION,
        title="时序倒置",
        priority=4,
        default_severity=Severity.BLOCK,
        disposition=Disposition.MANUAL,
        remediable=False,
        clause_kind=ClauseKind.DELIVERY,
        depends_on=("invoice.issued_on", "goods_receipt.received_on", "contract.effective_from", "document_set.as_of"),
        rule="开票日早于收货日、开票日早于合同生效日、或任一单据日期晚于审核时点 as_of，均 BLOCK。",
        thresholds={"tolerance_days": "0"},
        false_positive_risk="预付/分期开票（先票后货属合法但需合同支持）；跨月补录；时区导致的日期差 1 天",
        example="收货日 2026-11-20，开票日 2026-11-10 → BLOCK",
    ),
    AnomalyCode.CONTRACT_EXPIRED: AnomalySpec(
        code=AnomalyCode.CONTRACT_EXPIRED,
        title="合同过期或未生效",
        priority=3,
        default_severity=Severity.BLOCK,
        disposition=Disposition.MANUAL,
        remediable=False,
        clause_kind=None,
        depends_on=("contract.effective_from", "contract.effective_to", "invoice.issued_on"),
        rule="以开票日判定：早于生效日或晚于失效日（含宽限期）即 BLOCK。",
        thresholds={"grace_days": "0"},
        false_positive_risk="合同续签在途；框架协议+年度订单模式；失效日当天开票属有效",
        example="合同有效期至 2026-06-30，发票 2026-09-12 → BLOCK",
    ),
    AnomalyCode.CUMULATIVE_OVER_CONTRACT: AnomalySpec(
        code=AnomalyCode.CUMULATIVE_OVER_CONTRACT,
        title="累计超合同额",
        priority=10,
        default_severity=Severity.BLOCK,
        disposition=Disposition.MANUAL,
        remediable=False,
        clause_kind=ClauseKind.PAYMENT,
        depends_on=("contract.total_amount", "history.records", "payment_request.requested_amount", "as_of"),
        rule="本合同截至审核日已付及在途按申请号去重，与本次申请相加超过合同总额（含容差）即阻断。",
        thresholds={"abs_tolerance": "0.01"},
        false_positive_risk="补充协议增加金额；含税/不含税口径混用；合同总额未含运费",
        example="合同 120,000，已付 110,000，本次申请 20,000 → BLOCK",
    ),
    AnomalyCode.CURRENCY_MISMATCH: AnomalySpec(
        code=AnomalyCode.CURRENCY_MISMATCH,
        title="币种不一致",
        priority=2,
        default_severity=Severity.BLOCK,
        disposition=Disposition.MANUAL,
        remediable=False,
        clause_kind=None,
        depends_on=("invoice.amount_incl_tax.currency", "po.total_amount.currency", "contract.total_amount.currency"),
        rule="合同、订单、发票、付款申请的币种必须一致；不一致即 BLOCK，不做隐式汇率换算。",
        thresholds={},
        false_positive_risk="合同外币计价、发票按人民币开具（需汇率条款）；跨境业务",
        example="合同 CNY，发票 USD → BLOCK",
    ),
    AnomalyCode.MISSING_ACCEPTANCE: AnomalySpec(
        code=AnomalyCode.MISSING_ACCEPTANCE,
        title="缺少验收",
        priority=6,
        default_severity=Severity.BLOCK,
        disposition=Disposition.REMEDIATE,
        remediable=True,
        clause_kind=ClauseKind.ACCEPTANCE,
        depends_on=("contract.requires_acceptance", "goods_receipt.lines", "contract.clauses"),
        rule="合同要求验收（requires_acceptance=True 或存在 acceptance 条款），但无收货/验收记录，"
        "或验收数量不足即 BLOCK；补齐验收单后可重审。",
        thresholds={},
        false_positive_risk="服务类合同无实物收货；验收以邮件确认为准未入系统",
        example="设备类合同要求验收，系统内无收货单 → BLOCK（补收货单后可过）",
    ),
    AnomalyCode.BUYER_MISMATCH: AnomalySpec(
        code=AnomalyCode.BUYER_MISMATCH,
        title="发票购买方不一致",
        priority=12,
        default_severity=Severity.BLOCK,
        disposition=Disposition.MANUAL,
        remediable=False,
        clause_kind=None,
        depends_on=("invoice.buyer", "contract.buyer"),
        rule="发票购买方必须是合同甲方同一主体：USCC 优先，其次归一化名称与别名求交集；不一致即 BLOCK。",
        thresholds={},
        false_positive_risk="集团统一采购由下属单位收票；合同甲方为集团、发票开给子公司；代理商代采",
        example="合同买方「上海恒达制造股份有限公司」，发票抬头「上海某某贸易有限公司」→ BLOCK",
    ),
    AnomalyCode.OVER_INVOICE_AMOUNT: AnomalySpec(
        code=AnomalyCode.OVER_INVOICE_AMOUNT,
        title="付款申请超过发票金额",
        priority=13,
        default_severity=Severity.BLOCK,
        disposition=Disposition.MANUAL,
        remediable=False,
        clause_kind=ClauseKind.PAYMENT,
        depends_on=("payment_request.requested_amount", "invoice.amount_incl_tax"),
        rule="本次申请金额不得超过发票价税合计；绝对差 > 0.01 即 BLOCK。发票金额为 0 时任何申请都阻断。",
        thresholds={"abs_tolerance": "0.01"},
        false_positive_risk="一张发票分次付款（应比累计已付而非单次）；合同约定预付/定金先付；多张发票合并申请",
        example="发票价税合计 120,000，申请付款 150,000 → BLOCK",
    ),
    AnomalyCode.SPLIT_PAYMENT: AnomalySpec(
        code=AnomalyCode.SPLIT_PAYMENT,
        title="疑似拆分付款",
        priority=14,
        default_severity=Severity.BLOCK,
        disposition=Disposition.MANUAL,
        remediable=False,
        clause_kind=None,
        depends_on=(
            "payment_request.requested_amount",
            "payment_request.request_no",
            "contract.contract_no",
            "contract.total_amount.currency",
            "as_of",
            "history.available",
            "history.records[].contract_no",
            "history.records[].request_no",
            "history.records[].invoice_no",
            "history.records[].paid_on",
            "history.records[].status",
            "history.records[].amount",
            "history.records[].supplier",
            "contract.supplier",
        ),
        rule="同一供应商跨合同检查，默认从审核日前第 30 天到审核日，含两端。按合同号和申请号归并，"
        "已付优先，排除本合同本次申请。各笔均为同币种正数且低于审批线（企业示例默认 2,000 元），"
        "历史已付、在途和本次合计达到或超过审批线时暂缓并人工复核。本笔已达线则不适用。"
        "缺申请号的金额单列，仅在可能达线时提示复核。冲突记录不计入。",
        thresholds={"approval_line": "2000", "window_days": "30"},
        false_positive_risk="月结/订阅类正常分期；同一供应商不同合同的独立小额采购；账本缺供应商字段时无法聚合",
        example="历史已付 0 + 在途 1,200 + 本次 900 = 2,100 ≥ 2,000 → 暂缓，核对审批依据",
    ),
    AnomalyCode.PAYEE_MISMATCH: AnomalySpec(
        code=AnomalyCode.PAYEE_MISMATCH,
        title="收款账户与授权核对",
        priority=15,
        default_severity=Severity.BLOCK,
        disposition=Disposition.MANUAL,
        remediable=False,
        clause_kind=ClauseKind.PAYMENT,
        depends_on=("contract.payee_account", "payment_request.payee_account", "contract.contract_no",
                    "contract.supplier", "as_of", "payees.records"),
        rule="账号精确、户名归一化比对。启用备案核对时，申请必须匹配审核日有效备案。"
        "若合同与申请不同，只有明确关联本合同、原备案及新账户的已审批变更可解释差异。"
        "明确不符暂缓付款，缺资料单列并转人工。未启用备案的旧接口沿用合同与申请比对。",
        thresholds={},
        false_positive_risk="合同期内供应商正常变更账户并已备案；集团统一收付由母公司代收；账户升级换号",
        example="合同账户尾号 0001，付款申请尾号 0002 → BLOCK",
    ),
    AnomalyCode.DATA_INCOMPLETE: AnomalySpec(
        code=AnomalyCode.DATA_INCOMPLETE,
        title="数据不完整（相关检查已跳过）",
        priority=90,
        default_severity=Severity.INFO,
        disposition=Disposition.PASS,
        remediable=False,
        clause_kind=None,
        depends_on=("contract.tax_rate", "contract.payee_account", "payment_request.payee_account"),
        rule="关键字段缺失导致某项检查无法执行时，如实标出「哪一项没查」，但不阻断付款。"
        "缺失不等于异常，沉默才是风险。",
        thresholds={},
        false_positive_risk="老合同本就没有税率/账户字段；数据来自不同系统版本",
        example="合同未约定税率 → 税率一致性未校验（不影响本单通过）",
    ),
    AnomalyCode.DATA_INVALID: AnomalySpec(
        code=AnomalyCode.DATA_INVALID,
        title="单据结构非法（无法进入判定）",
        priority=91,
        default_severity=Severity.BLOCK,
        disposition=Disposition.MANUAL,
        remediable=True,
        clause_kind=None,
        depends_on=("document_set",),
        rule="单据无法通过契约校验（缺字段、类型错、引用断裂）时，转成一条可读的发现项，"
        "而不是抛异常让整条链路中断。",
        thresholds={},
        false_positive_risk="上游系统字段变更未同步；脏数据清洗不彻底",
        example="收货单的订单号与订单不一致 → 无法匹配，转人工补数据",
    ),
    AnomalyCode.NORMAL: AnomalySpec(
        code=AnomalyCode.NORMAL,
        title="正常（对照组）",
        priority=99,
        default_severity=Severity.INFO,
        disposition=Disposition.PASS,
        remediable=False,
        clause_kind=None,
        depends_on=(),
        rule="已执行的规则均未命中时输出 NORMAL，检查范围另列。",
        thresholds={},
        false_positive_risk="无（但对照组被误判为异常即为误报，是核心指标之一）",
        example="五单齐全、金额数量税率供应商一致、验收已完成 → PASS",
    ),
}


def spec(code: AnomalyCode) -> AnomalySpec:
    return ANOMALY_SPECS[code]


def by_priority() -> tuple[AnomalySpec, ...]:
    """按判定顺序返回（NORMAL 永远最后）。"""
    return tuple(sorted(ANOMALY_SPECS.values(), key=lambda s: s.priority))


def blocking_codes() -> tuple[AnomalyCode, ...]:
    return tuple(c for c, s in ANOMALY_SPECS.items() if s.default_severity is Severity.BLOCK)


__all__ = [
    "ANOMALY_CODES",
    "ANOMALY_SPECS",
    "EXCEPTION_CODES",
    "MATRIX_VERSION",
    "AnomalyCode",
    "AnomalySpec",
    "blocking_codes",
    "by_priority",
    "spec",
]
