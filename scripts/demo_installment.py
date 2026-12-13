"""同一组输入可在 2db4919 和当前版本运行。屏幕上的判定全部来自 run_case。"""
from __future__ import annotations

import argparse
import json
import sys
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from spendguard.agent import run_case
from spendguard.contracts import Money, PaymentTerm, PaymentTrigger
from spendguard.match.engine import due_amount
from spendguard.testing.factories import make_document_set, make_history, paid, replace

CASES = (("paid", "20000"), ("in_flight", "20000"), ("paid", "6000"),
         ("paid", "6000.01"), ("paid", "6000.02"))


def review(status: str, amount: str) -> dict:
    ds = make_document_set()
    contract = replace(ds.contract, clauses=(), payment_terms=(
        PaymentTerm(seq=1, ratio=Decimal("0.3"), trigger=PaymentTrigger.ADVANCE),
        PaymentTerm(seq=2, ratio=Decimal("0.7"), trigger=PaymentTrigger.ACCEPTANCE, days_after_trigger=30),
    ))
    ds = replace(ds, contract=contract,
                 payment_request=replace(ds.payment_request, requested_amount=Money.of(amount)))
    ledger = make_history(paid("OTHER", "30000", status=status))
    result = run_case(ds, ledger)
    finding = next((f for f in result.findings if f.code == "payment_term_violation"), None)
    return {
        "as_of": ds.as_of.isoformat(), "status": status, "contract": str(contract.total_amount.amount),
        "due": str(due_amount(ds)), "committed": str(ledger.committed_amount()),
        "requested": str(ds.payment_request.requested_amount.amount),
        "codes": sorted(result.codes), "can_pay": result.can_pay,
        "remaining_from_finding": finding.expected if finding else None,
        "overage_from_finding": finding.delta if finding else None,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true", help="输出结构化结果")
    args = parser.parse_args()
    results = [review(status, amount) for status, amount in CASES]
    if args.json:
        print(json.dumps(results, ensure_ascii=False, indent=2))
        return
    first = results[0]
    print(f"审核日 {first['as_of']}　合同 {first['contract']} 元　累计到期 {first['due']} 元")
    print("首期 30%，余款在验收满 30 天后到期。以下每行都是独立申请。")
    for row in results:
        status = "已付" if row["status"] == "paid" else "在途"
        print(f"{status} {row['committed']}　申请 {row['requested']:>8}　{', '.join(row['codes'])}")
    if first["remaining_from_finding"] is not None:
        print(f"首笔发现项　剩余 {first['remaining_from_finding']} 元，超出 {first['overage_from_finding']} 元")
    print("normal 仅表示已执行的规则没有命中。演示不会发起付款。")


if __name__ == "__main__":
    main()
