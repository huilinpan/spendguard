"""W1 构造用例集：30 条，覆盖 12 类判定结果。

分布（写死在测试里，防止有人偷偷改比例）：
    正常 8 ｜ 单异常 11（每类一条）｜ 复合 6 ｜ 边界 5

约定：
- 每条用例的期望值是**手写**的，不由引擎生成（否则就是自己给自己判卷）；
- 期望用 `codes` 集合比对，不看顺序、不看条数；
- `expected_blocking` 由业务决定，不由 severity 默认值推导。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Literal

from ..contracts import (
    DocumentSet,
    GoodsReceipt,
    History,
    Money,
    Party,
    PaymentTerm,
    PaymentTrigger,
    ReceiptLine,
)
from ..match.anomaly import AnomalyCode
from ..testing.factories import (
    invoice_amounts,
    make_contract,
    make_document_set,
    make_gr,
    make_history,
    make_invoice,
    make_payment,
    make_po,
    paid,
)

D = Decimal
DEFAULT_AS_OF = date(2026, 3, 15)
_KEEP = object()

Group = Literal["normal", "single", "composite", "boundary"]
Difficulty = Literal["easy", "medium", "hard"]


@dataclass(frozen=True)
class Case:
    case_id: str
    title: str
    group: Group
    difficulty: Difficulty
    document_set: DocumentSet
    expected_codes: frozenset[AnomalyCode]
    expected_blocking: bool
    history: History = field(default_factory=History)
    notes: str = ""


def build(
    case_id: str,
    *,
    as_of: date = DEFAULT_AS_OF,
    contract=None,
    po=None,
    gr: GoodsReceipt | None | object = _KEEP,
    invoice=None,
    pay=None,
) -> DocumentSet:
    kwargs = {
        "case_id": case_id,
        "as_of": as_of,
        "contract": contract or make_contract(),
        "purchase_order": po or make_po(),
        "invoice": invoice or make_invoice(),
        "payment_request": pay or make_payment(),
    }
    if gr is _KEEP:
        kwargs["goods_receipt"] = make_gr()
    else:
        kwargs["goods_receipt"] = gr
    return make_document_set(**kwargs)


def _service_contract(**over):
    base = dict(
        requires_acceptance=False,
        payment_terms=(PaymentTerm(seq=1, ratio=D("1.0"), trigger=PaymentTrigger.INVOICE, days_after_trigger=0),),
    )
    base.update(over)
    return make_contract(**base)


# ---------------------------------------------------------------- 正常 8


NORMAL_CASES = (
    Case(
        "W1-N01",
        "基准：五单完全一致",
        "normal",
        "easy",
        build("W1-N01"),
        frozenset({AnomalyCode.NORMAL}),
        False,
        notes="所有后续用例都以它为基线做单点变更",
    ),
    Case(
        "W1-N02",
        "供应商用别名开票（云启科技 = 北京云启科技有限公司）",
        "normal",
        "easy",
        build("W1-N02", invoice=make_invoice(seller=Party(name="云启科技"))),
        frozenset({AnomalyCode.NORMAL}),
        False,
        notes="别名命中即视为同一主体，避免把简称当错票",
    ),
    Case(
        "W1-N03",
        "供应商更名但统一社会信用代码一致",
        "normal",
        "easy",
        build(
            "W1-N03",
            invoice=make_invoice(seller=Party(name="北京云启科技有限责任公司", uscc="91110108MA01ABCD2X")),
        ),
        frozenset({AnomalyCode.NORMAL}),
        False,
        notes="USCC 优先级高于名称",
    ),
    Case(
        "W1-N04",
        "合同未约定税率，发票按 9% 开具",
        "normal",
        "easy",
        build(
            "W1-N04",
            contract=make_contract(tax_rate=None),
            invoice=make_invoice(**invoice_amounts("120000.00", "0.09")),
        ),
        frozenset({AnomalyCode.NORMAL}),
        False,
        notes="合同没约税率就不许判税率异常，否则是凭空造规则",
    ),
    Case(
        "W1-N05",
        "服务类合同无验收要求、无收货单",
        "normal",
        "easy",
        build("W1-N05", contract=_service_contract(requires_acceptance=False), gr=None),
        frozenset({AnomalyCode.NORMAL}),
        False,
        notes="按发票触发付款；缺收货单不算异常",
    ),
    Case(
        "W1-N06",
        "分批到货，累计实收等于订单数量",
        "normal",
        "medium",
        build(
            "W1-N06",
            gr=make_gr(
                lines=(
                    ReceiptLine(line_no=1, sku="SRV-2U-01", qty_ordered=D("6"), qty_received=D("6")),
                    ReceiptLine(line_no=2, sku="SRV-2U-01", qty_ordered=D("4"), qty_received=D("4")),
                )
            ),
        ),
        frozenset({AnomalyCode.NORMAL}),
        False,
        notes="按行拆开但合计一致，不应误判数量不符",
    ),
    Case(
        "W1-N07",
        "审核时点恰好等于开票日",
        "normal",
        "hard",
        build(
            "W1-N07",
            as_of=date(2026, 3, 10),
            pay=make_payment(issued_on=date(2026, 3, 10), submitted_on=date(2026, 3, 10)),
        ),
        frozenset({AnomalyCode.NORMAL}),
        False,
        notes="边界包含：as_of 当天开的票算可用证据",
    ),
    Case(
        "W1-N08",
        "合同无固定失效日（长期框架协议）",
        "normal",
        "easy",
        build("W1-N08", contract=make_contract(effective_to=None)),
        frozenset({AnomalyCode.NORMAL}),
        False,
        notes="无失效日不等于过期",
    ),
)


# ---------------------------------------------------------------- 单异常 11


SINGLE_CASES = (
    Case(
        "W1-S01",
        "供应商主体不一致",
        "single",
        "easy",
        build("W1-S01", invoice=make_invoice(seller=Party(name="北京云启信息技术有限公司"))),
        frozenset({AnomalyCode.SUPPLIER_MISMATCH}),
        True,
    ),
    Case(
        "W1-S02",
        "发票币种为 USD，合同与订单为 CNY",
        "single",
        "easy",
        build(
            "W1-S02",
            invoice=make_invoice(
                amount_excl_tax=Money.of("106194.69", "USD"),
                tax_amount=Money.of("13805.31", "USD"),
                amount_incl_tax=Money.of("120000.00", "USD"),
            ),
        ),
        frozenset({AnomalyCode.CURRENCY_MISMATCH}),
        True,
        notes="不做隐式汇率换算",
    ),
    Case(
        "W1-S03",
        "开票日晚于合同失效日",
        "single",
        "easy",
        build(
            "W1-S03",
            as_of=date(2027, 1, 10),
            invoice=make_invoice(issued_on=date(2027, 1, 5)),
            pay=make_payment(issued_on=date(2027, 1, 6), submitted_on=date(2027, 1, 6)),
        ),
        frozenset({AnomalyCode.CONTRACT_EXPIRED}),
        True,
        notes="as_of 后移到次年，避免同时触发『晚于审核时点』",
    ),
    Case(
        "W1-S04",
        "开票日早于收货日（先票后货）",
        "single",
        "easy",
        build("W1-S04", invoice=make_invoice(issued_on=date(2026, 3, 1))),
        frozenset({AnomalyCode.TIME_ORDER_VIOLATION}),
        True,
    ),
    Case(
        "W1-S05",
        "同一发票号在窗口期内已付款",
        "single",
        "easy",
        build("W1-S05", pay=make_payment(requested_amount=Money.of("60000.00"))),
        frozenset({AnomalyCode.DUPLICATE_PAYMENT}),
        True,
        history=make_history(paid("INV-2026-0007", "60000.00", date(2026, 2, 20))),
        notes="请款只报 6 万，避免同时触发累计超合同额",
    ),
    Case(
        "W1-S06",
        "合同要求验收，但系统内无验收记录",
        "single",
        "easy",
        build("W1-S06", contract=_service_contract(requires_acceptance=True), gr=None),
        frozenset({AnomalyCode.MISSING_ACCEPTANCE}),
        True,
        notes="用发票触发付款，排除付款条件干扰",
    ),
    Case(
        "W1-S07",
        "实收 9 台，订单与发票均为 10 台",
        "single",
        "easy",
        build(
            "W1-S07",
            gr=make_gr(
                lines=(ReceiptLine(line_no=1, sku="SRV-2U-01", qty_ordered=D("10"), qty_received=D("9")),)
            ),
        ),
        frozenset({AnomalyCode.QTY_MISMATCH}),
        True,
    ),
    Case(
        "W1-S08",
        "发票金额 115,000，订单 120,000",
        "single",
        "easy",
        build(
            "W1-S08",
            invoice=make_invoice(**invoice_amounts("115000.00")),
            pay=make_payment(requested_amount=Money.of("115000.00")),
        ),
        frozenset({AnomalyCode.AMOUNT_MISMATCH}),
        True,
    ),
    Case(
        "W1-S09",
        "合同税率 13%，发票按 9% 开具",
        "single",
        "easy",
        build("W1-S09", invoice=make_invoice(**invoice_amounts("120000.00", "0.09"))),
        frozenset({AnomalyCode.TAX_RATE_MISMATCH}),
        True,
        notes="发票内部金额自洽，所以只会命中税率一条",
    ),
    Case(
        "W1-S10",
        "已付 11 万，本次再申请 2 万，累计超合同额",
        "single",
        "easy",
        build("W1-S10", pay=make_payment(requested_amount=Money.of("20000.00"))),
        frozenset({AnomalyCode.CUMULATIVE_OVER_CONTRACT}),
        True,
        history=make_history(paid("INV-OLD-0001", "110000.00", date(2026, 2, 1))),
        notes="历史发票号故意不同，排除重复付款",
    ),
    Case(
        "W1-S11",
        "合同 60% 验收付 + 40% 一年后付，本次申请全额",
        "single",
        "medium",
        build(
            "W1-S11",
            contract=make_contract(
                payment_terms=(
                    PaymentTerm(seq=1, ratio=D("0.6"), trigger=PaymentTrigger.ACCEPTANCE, days_after_trigger=0),
                    PaymentTerm(seq=2, ratio=D("0.4"), trigger=PaymentTrigger.FIXED_DATE, days_after_trigger=365),
                )
            ),
        ),
        frozenset({AnomalyCode.PAYMENT_TERM_VIOLATION}),
        True,
        notes="FIXED_DATE 无锚点不计入应付额度，所以应付只有 72,000",
    ),
)


# ---------------------------------------------------------------- 复合 6


COMPOSITE_CASES = (
    Case(
        "W1-C01",
        "供应商不一致 + 币种不一致",
        "composite",
        "medium",
        build(
            "W1-C01",
            invoice=make_invoice(
                seller=Party(name="北京云启信息技术有限公司"),
                amount_excl_tax=Money.of("106194.69", "USD"),
                tax_amount=Money.of("13805.31", "USD"),
                amount_incl_tax=Money.of("120000.00", "USD"),
            ),
        ),
        frozenset({AnomalyCode.SUPPLIER_MISMATCH, AnomalyCode.CURRENCY_MISMATCH}),
        True,
    ),
    Case(
        "W1-C02",
        "合同过期 + 单据晚于审核时点",
        "composite",
        "medium",
        build("W1-C02", invoice=make_invoice(issued_on=date(2027, 1, 5))),
        frozenset({AnomalyCode.CONTRACT_EXPIRED, AnomalyCode.TIME_ORDER_VIOLATION}),
        True,
        notes="as_of 仍是 2026-03-15，所以发票同时『晚于审核时点』",
    ),
    Case(
        "W1-C03",
        "数量不足 + 金额不符",
        "composite",
        "medium",
        build(
            "W1-C03",
            gr=make_gr(
                lines=(ReceiptLine(line_no=1, sku="SRV-2U-01", qty_ordered=D("10"), qty_received=D("9")),)
            ),
            invoice=make_invoice(**invoice_amounts("115000.00")),
            pay=make_payment(requested_amount=Money.of("115000.00")),
        ),
        frozenset({AnomalyCode.QTY_MISMATCH, AnomalyCode.AMOUNT_MISMATCH}),
        True,
    ),
    Case(
        "W1-C04",
        "税率不符 + 金额不符",
        "composite",
        "medium",
        build(
            "W1-C04",
            invoice=make_invoice(**invoice_amounts("115000.00", "0.09")),
            pay=make_payment(requested_amount=Money.of("115000.00")),
        ),
        frozenset({AnomalyCode.TAX_RATE_MISMATCH, AnomalyCode.AMOUNT_MISMATCH}),
        True,
    ),
    Case(
        "W1-C05",
        "重复付款 + 累计超合同额",
        "composite",
        "medium",
        build("W1-C05"),
        frozenset({AnomalyCode.DUPLICATE_PAYMENT, AnomalyCode.CUMULATIVE_OVER_CONTRACT}),
        True,
        history=make_history(paid("INV-2026-0007", "60000.00", date(2026, 2, 20))),
        notes="6 万 + 12 万 = 18 万 > 12 万，两条同时成立",
    ),
    Case(
        "W1-C06",
        "缺验收 + 付款条件不符",
        "composite",
        "medium",
        build(
            "W1-C06",
            contract=make_contract(
                payment_terms=(
                    PaymentTerm(seq=1, ratio=D("1.0"), trigger=PaymentTrigger.ACCEPTANCE, days_after_trigger=0),
                )
            ),
            gr=None,
        ),
        frozenset({AnomalyCode.MISSING_ACCEPTANCE, AnomalyCode.PAYMENT_TERM_VIOLATION}),
        True,
        notes="没有收货单 → 验收未完成 → 应付额度为 0",
    ),
)


# ---------------------------------------------------------------- 边界 5


BOUNDARY_CASES = (
    Case(
        "W1-B01",
        "金额差 0.01（容差内）",
        "boundary",
        "hard",
        build(
            "W1-B01",
            invoice=make_invoice(**invoice_amounts("120000.01")),
            pay=make_payment(requested_amount=Money.of("120000.01")),
        ),
        frozenset({AnomalyCode.AMOUNT_MISMATCH}),
        False,
        notes="应降级为 WARN，不阻断；累计与付款条件也都在容差内",
    ),
    Case(
        "W1-B02",
        "金额差 0.02（超出容差）",
        "boundary",
        "hard",
        build("W1-B02", invoice=make_invoice(**invoice_amounts("120000.02"))),
        frozenset({AnomalyCode.AMOUNT_MISMATCH}),
        True,
        notes="请款仍报 120,000，避免累计超限把用例变成复合",
    ),
    Case(
        "W1-B03",
        "开票日恰为合同失效日当天",
        "boundary",
        "hard",
        build("W1-B03", contract=make_contract(effective_to=date(2026, 3, 10))),
        frozenset({AnomalyCode.NORMAL}),
        False,
        notes="失效日当天仍有效，只有『晚于』才算过期",
    ),
    Case(
        "W1-B04",
        "税率差恰好 0.0001（等于容差）",
        "boundary",
        "hard",
        build(
            "W1-B04",
            invoice=make_invoice(**invoice_amounts("120000.00", "0.1301")),
        ),
        frozenset({AnomalyCode.NORMAL}),
        False,
        notes="判定条件是严格大于容差，等于不判",
    ),
    Case(
        "W1-B05",
        "累计恰好等于合同额",
        "boundary",
        "hard",
        build("W1-B05", pay=make_payment(requested_amount=Money.of("80000.00"))),
        frozenset({AnomalyCode.NORMAL}),
        False,
        history=make_history(paid("INV-OLD-0002", "40000.00", date(2026, 2, 1))),
        notes="等于不算超；只有大于才算",
    ),
)


ALL_CASES: tuple[Case, ...] = NORMAL_CASES + SINGLE_CASES + COMPOSITE_CASES + BOUNDARY_CASES

BY_ID: dict[str, Case] = {c.case_id: c for c in ALL_CASES}


def get(case_id: str) -> Case:
    return BY_ID[case_id]
