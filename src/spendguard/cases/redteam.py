"""红队用例：这些场景**当前会被放行**，是已知缺陷的证据，不是系统能力。

设计要点：
- `known_issue=True` 表示"缺陷仍未修"，测试断言它**必须继续复现**；
- 一旦有人把对应批次修好，这条测试会**立刻失败**，提示把 `known_issue` 改成 `False`；
- 改成 `False` 后，测试断言期望码必须被命中——缺陷就转成了正常回归。

这样修复不会"悄悄变好"，也不会"悄悄变坏"。

来源：`docs/红队评审.md`（P0/P1/P2 共 6 条）
"""

from __future__ import annotations

import datetime
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path

from ..contracts import DocumentSet, History, Money, Party, PaymentTerm, PaymentTrigger
from ..testing.factories import (
    invoice_amounts,
    make_contract,
    make_document_set,
    make_gr,
    make_invoice,
    make_payment,
    make_po,
    paid,
)

D = Decimal


@dataclass(frozen=True)
class RedTeamCase:
    case_id: str
    defect: str
    title: str
    document_set: DocumentSet
    history: History
    expected_codes: tuple[str, ...]
    fix_batch: int
    known_issue: bool = True
    note: str = ""


def _p01_over_invoice() -> DocumentSet:
    """合同 20 万、订单 12 万、发票 12 万，却申请付 15 万。"""
    con = make_contract(
        total_amount=Money.of("200000.00"),
        line_items=(),
        payment_terms=(PaymentTerm(seq=1, ratio=D("1.0"), trigger=PaymentTrigger.ACCEPTANCE),),
    )
    return make_document_set(
        case_id="RT-P01",
        contract=con,
        purchase_order=make_po(),
        goods_receipt=make_gr(),
        invoice=make_invoice(),
        payment_request=make_payment(requested_amount=Money.of("150000.00")),
    )


def _p03_buyer_mismatch() -> DocumentSet:
    return make_document_set(
        case_id="RT-P03",
        invoice=make_invoice(buyer=Party(name="上海某某贸易有限公司")),
    )


def _p15_missing_tax_rate() -> DocumentSet:
    return make_document_set(
        case_id="RT-P15",
        contract=make_contract(tax_rate=None),
        invoice=make_invoice(**invoice_amounts("120000.00", "0.09")),
    )


def _p14_duplicate_in_request() -> DocumentSet:
    return make_document_set(
        case_id="RT-P14",
        payment_request=make_payment(invoice_nos=("INV-2026-0007", "INV-2026-0007")),
    )


def _p28_gr_before_po() -> DocumentSet:
    po = make_po(created_on=datetime.date(2026, 3, 8), approved_on=datetime.date(2026, 3, 9))
    return make_document_set(case_id="RT-P28", purchase_order=po)


def _p29_split_payment() -> tuple[DocumentSet, History]:
    # 拆分判定需要供应商维度，补上
    hist = History(
        records=(
            paid("INV-OLD-1", "1999.00", datetime.date(2026, 3, 1)).model_copy(
                update={"supplier": "北京云启科技有限公司"}
            ),
        )
    )
    ds = make_document_set(
        case_id="RT-P29",
        payment_request=make_payment(requested_amount=Money.of("1999.00")),
    )
    return ds, hist


def build() -> list[RedTeamCase]:
    ds_p29, hist_p29 = _p29_split_payment()
    return [
        RedTeamCase(
            case_id="RT-P01",
            defect="P0-1",
            title="付款申请超过发票金额（合同额度仍够）",
            document_set=_p01_over_invoice(),
            history=History(),
            expected_codes=("over_invoice_amount",),
            fix_batch=1,
            known_issue=False,
            note="三道额度检查都绕开了『本次该付多少』",
        ),
        RedTeamCase(
            case_id="RT-P03",
            defect="P0-3",
            title="发票购买方与合同不一致",
            document_set=_p03_buyer_mismatch(),
            history=History(),
            expected_codes=("buyer_mismatch",),
            fix_batch=1,
            known_issue=False,
            note="invoice.buyer 字段存在但从未被使用",
        ),
        RedTeamCase(
            case_id="RT-P14",
            defect="P1-4",
            title="一次申请内同一发票号出现两次",
            document_set=_p14_duplicate_in_request(),
            history=History(),
            expected_codes=("duplicate_payment",),
            fix_batch=1,
            known_issue=False,
            note="并入 duplicate_payment，不新增码",
        ),
        RedTeamCase(
            case_id="RT-P28",
            defect="P2-8",
            title="收货日早于订单创建日",
            document_set=_p28_gr_before_po(),
            history=History(),
            expected_codes=("time_order_violation",),
            fix_batch=1,
            known_issue=False,
            note="并入 time_order_violation，不新增码",
        ),
        RedTeamCase(
            case_id="RT-P29",
            defect="P2-9",
            title="两笔 1,999 拆分规避 2,000 审批线",
            document_set=ds_p29,
            history=hist_p29,
            expected_codes=("split_payment",),
            fix_batch=3,
            known_issue=False,
            note="需要对历史做供应商维度聚合",
        ),
        RedTeamCase(
            case_id="RT-P15",
            defect="P1-5",
            title="合同未约定税率，发票按 9% 开具",
            document_set=_p15_missing_tax_rate(),
            history=History(),
            expected_codes=("data_incomplete",),
            fix_batch=4,
            known_issue=False,
            note="契约层无法凭空产生税率，转成『数据不完整』提示",
        ),
    ]


REDTEAM_CASES: tuple[RedTeamCase, ...] = tuple(build())
BY_ID = {c.case_id: c for c in REDTEAM_CASES}

DATA_DIR = Path(__file__).resolve().parents[3] / "data"


__all__ = ["REDTEAM_CASES", "BY_ID", "RedTeamCase", "build"]
