"""红队验证：构造"看起来该拦、实际会被放行"的单据，跑引擎看结论。

用途：给 `docs/红队评审.md` 提供可复现的证据。
这些场景**不进评测集**——它们是"已知缺陷的证据"，不是"系统的能力"。

    python scripts/redteam_probe.py
"""

from __future__ import annotations

import datetime
import sys
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from spendguard.contracts import History, Money, Party, PaymentTerm, PaymentTrigger
from spendguard.match.engine import evaluate
from spendguard.testing.factories import (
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


def judge(ds, history: History | None = None) -> list[str]:
    v = evaluate(ds, history or getattr(ds, "history", None))
    return sorted({f.code for f in v.findings})


def main() -> int:
    rows: list[tuple[str, str, str, str]] = []

    # 1) 付款申请金额 > 发票金额，但未超合同总额
    con = make_contract(
        total_amount=Money.of("200000.00"),
        line_items=(),
        payment_terms=(PaymentTerm(seq=1, ratio=D("1.0"), trigger=PaymentTrigger.ACCEPTANCE),),
    )
    ds1 = make_document_set(
        contract=con,
        purchase_order=make_po(),
        goods_receipt=make_gr(),
        invoice=make_invoice(),
        payment_request=make_payment(requested_amount=Money.of("150000.00")),
    )
    rows.append(("P0-1", "合同 20 万 / 订单 12 万 / 发票 12 万，申请付 15 万", "应拦", ", ".join(judge(ds1))))

    # 2) 发票抬头开给别的公司
    ds2 = make_document_set(invoice=make_invoice(buyer=Party(name="上海某某贸易有限公司")))
    rows.append(("P0-3", "发票购买方与合同不一致", "应拦", ", ".join(judge(ds2))))

    # 3) 合同未约定税率，发票按 9% 开
    ds3 = make_document_set(
        contract=make_contract(tax_rate=None),
        invoice=make_invoice(**invoice_amounts("120000.00", "0.09")),
    )
    rows.append(("P1-5", "合同税率缺失，发票按 9%（实际约定 13%）", "应提示", ", ".join(judge(ds3))))

    # 4) 同一张发票在同一次申请里出现两次
    ds4 = make_document_set(payment_request=make_payment(invoice_nos=("INV-2026-0007", "INV-2026-0007")))
    rows.append(("P1-4", "一次申请内同一发票号出现两次", "应拦", ", ".join(judge(ds4))))

    # 5) 先收货、后下单
    po5 = make_po(created_on=datetime.date(2026, 3, 8), approved_on=datetime.date(2026, 3, 9))
    ds5 = make_document_set(purchase_order=po5)
    rows.append(("P2-8", "收货日 03-05 早于订单创建日 03-08", "应拦", ", ".join(judge(ds5))))

    # 6) 拆分付款：历史已付 1,999，本次再申请 1,999，合计 3,998 > 2,000 审批线
    hist = History(records=(paid("INV-OLD-1", "1999.00", datetime.date(2026, 2, 1)),))
    ds6 = make_document_set(payment_request=make_payment(requested_amount=Money.of("1999.00")))
    rows.append(("P2-9", "两笔 1,999 拆分规避 2,000 审批线", "应合并判定", ", ".join(judge(ds6, hist))))

    print("| 编号 | 场景 | 应然 | 引擎实际 |")
    print("|---|---|---|---|")
    for r in rows:
        verdict = "❌ 放行" if r[3] == "normal" else "✅ 拦下"
        print(f"| {r[0]} | {r[1]} | {r[2]} | {verdict} `{r[3]}` |")

    missed = [r[0] for r in rows if r[3] == "normal"]
    print(f"\n放行 {len(missed)}/{len(rows)}：{', '.join(missed)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
